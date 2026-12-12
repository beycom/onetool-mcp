"""Bound final output with recoverable private files, never by re-executing."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import IO, Any, cast

import jmespath
import regex
import yaml
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic_core import to_json

from onetool.diagnostics import log_event

try:
    import fcntl
except ImportError:  # Windows: no lock, so no sweep; an orderly exit still cleans up.
    fcntl = None  # type: ignore[assignment]


def try_lock(lock: IO[str]) -> bool:
    """Take an exclusive lock without waiting; False while another process holds it."""
    if fcntl is None:
        return True
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


# Every results action, callable inside Python as `await results.<action>(...)`. The MCP
# tools split them by risk: MANAGE_ACTIONS on onetool_manage_results, PYTHON_ONLY_ACTIONS
# nowhere, and every other action on onetool_read_results.
ACTIONS = {
    "write": "Store a value and return a receipt with its handle",
    "read": "Lines of a stored result: offset, limit (default 100, at most 500) or tail",
    "grep": "Lines matching a regular expression, with optional context lines",
    "slice": 'Lines "N:M", Markdown section "#N", or the section whose heading contains the text',
    "outline": (
        "Markdown headings, or the keys, types and sizes of structured data "
        "or of a list's first record"
    ),
    "query": "A JMESPath expression over stored JSON or YAML",
    "append": "Add text to a stored result, keeping its handle",
    "list": "Every handle of this client, with format and source",
    "describe": "Format, size, line count and error flag of one result",
    "delete": "Remove one result",
    "purge": "Remove every result of this client",
}
MANAGE_ACTIONS = ("delete", "purge")
PYTHON_ONLY_ACTIONS = ("write", "append")
READ_ACTIONS = tuple(a for a in ACTIONS if a not in MANAGE_ACTIONS + PYTHON_ONLY_ACTIONS)


def has_heading(text: str) -> bool:
    """Whether any line is a Markdown heading. A line can only be one if it starts with
    `#`, and a substring search rules that out far faster than the pattern scans a large
    result: measured on 12 MiB of text, 12 ms against 81 ms."""
    if not (text.startswith("#") or "\n#" in text):
        return False
    return re.search(r"(?m)^#{1,6} ", text) is not None


def encoded(result: ToolResult) -> bytes:
    # pydantic's serializer rather than json.dumps: a result is encoded on the event loop
    # that serves every client, and on 12 MiB of text this takes 5 ms against 23 ms. The
    # bytes are the same, but for a small float's exponent (1e-7, not 1e-07).
    return to_json(result.model_dump(mode="json"))


def exceeds(result: ToolResult, limit: int) -> bool:
    """Whether the encoded result is over `limit` bytes. Text longer than the limit settles
    it, so a large result is not encoded once to be measured and again to be stored."""
    text = sum(len(block.text) for block in result.content if isinstance(block, TextContent))
    return text > limit or len(encoded(result)) > limit


def save(fd: int, raw: bytes) -> None:
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)


def limited_json(value: Any, limit: int) -> bytearray:
    """Encode at most limit+1 bytes, without copying/traversing an amplified answer."""
    raw = bytearray()
    for chunk in json.JSONEncoder(ensure_ascii=False, default=str).iterencode(value):
        remaining = limit + 1 - len(raw)
        # A single escaped string chunk can be large; encode only its bounded prefix.
        raw.extend(chunk[:remaining].encode("utf-8", errors="replace")[:remaining])
        if len(raw) > limit:
            break
    return raw


def preview_bytes(value: Any) -> bytes:
    """The start of a returned value as the receipt previews it: text as it is, anything
    else as JSON, never more than PREVIEW_BYTES."""
    if isinstance(value, str):
        return value[:PREVIEW_BYTES].encode("utf-8")
    return bytes(limited_json(value, PREVIEW_BYTES))


@dataclass(frozen=True)
class ResultEntry:
    path: Path
    size: int
    kind: str
    format: str
    source: str | None
    is_error: bool
    created: float
    owner: str | None


# Image types OneTool writes, by MIME type: the extensions each may have, first preferred.
IMAGE_TYPES = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/gif": (".gif",),
    "image/webp": (".webp",),
}


def image_suffix(mime_type: str) -> str:
    """The extension a stored image's file gets; an unlisted type keeps a neutral one."""
    return IMAGE_TYPES.get(mime_type, (".img",))[0]


def sniffed(data: bytes) -> str | None:
    """The image type the bytes' own signature names, if it is one OneTool writes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# Text longer than this is never scanned for YAML: the pure-Python scanner is slow.
YAML_SCAN_BYTES = 1024 * 1024

# Why a handle has no entry, by its tombstone's reason.
GONE = {
    "evicted": "Handle evicted to make room: a gateway process keeps at most 4096 results and "
    "256 MiB, removing the caller's oldest first, then the oldest of any client. Its file "
    "was removed with it; a copy saved elsewhere still reads. Do not rerun the call.",
    "deleted": "Handle deleted by results delete or purge, and its file with it. A copy "
    "saved elsewhere still reads. Do not rerun the call.",
}

# A stored result's preview: enough to see its shape, never most of the inline cap. Beside an
# outline, which shows the shape already, the preview is shorter.
PREVIEW_BYTES = 2048
OUTLINED_PREVIEW_BYTES = 512
# A receipt's outline: the first entries of what results.outline returns.
RECEIPT_OUTLINE_ENTRIES = 40


def shape(value: Any, limit: int = 500) -> list[dict[str, Any]]:
    """Keys, types and sizes of a dict, or of a list and its first record; else nothing.

    At most `limit` keys are read, so a huge dict is never copied whole.
    """

    def fields(record: dict[Any, Any], prefix: str = "") -> list[dict[str, Any]]:
        return [
            {
                "key": prefix + str(key),
                "type": type(item).__name__,
                **({"size": len(item)} if isinstance(item, dict | list) else {}),
            }
            for key, item in islice(record.items(), limit)
        ]

    if isinstance(value, list):
        # A list of records also shows the first record's keys, so a query can be written
        # without reading the raw lines first.
        first = value[0] if value and isinstance(value[0], dict) else {}
        return [{"key": "[array]", "type": "list", "size": len(value)}, *fields(first, "[*].")]
    return fields(value) if isinstance(value, dict) else []


class ResultFiles:
    """Large results, as files under runtime/<config>/results beside the config.

    Each process writes to its own `<pid>-<token>/` folder and holds `<pid>-<token>.lock`
    while it runs, so a later start can delete what a crashed process left behind.
    """

    def __init__(
        self,
        logger: logging.Logger,
        cap: int,
        folder: Path,
        *,
        protect: Callable[[Any], Any] | None = None,
        owner: Callable[[], str | None] = lambda: None,
    ):
        self.folder = folder
        # The calling client: list, purge and the budget act on its own
        # results, while a handle reads from any client.
        self.owner = owner
        self.lock: IO[str] | None = None
        self.protect = protect or (lambda value: value)
        self.worker_lock = asyncio.Lock()
        self.logger = logger
        self.cap = cap
        self.hard_limit = 16 * 1024 * 1024
        self.directory_limit = 256 * 1024 * 1024
        self.directory: Path | None = None
        self.handle_limit = 4096
        self.tombstone_limit = 1024
        # The one index, oldest first; `total` is the size of its files, kept by `_add` and
        # `_remove`. A tombstone records why a handle no longer has an entry.
        self.entries: OrderedDict[str, ResultEntry] = OrderedDict()
        self.total = 0
        self.tombstones: OrderedDict[str, str] = OrderedDict()
        # The last stored result read, parsed: paging one result parses its file once.
        # Files never change; append gives the handle a new entry.
        self.last: tuple[ResultEntry, dict[str, Any], str] | None = None

    def close(self) -> None:
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
        if self.lock is not None:
            Path(self.lock.name).unlink(missing_ok=True)
            self.lock.close()
            self.lock = None
        self.entries.clear()
        self.tombstones.clear()
        self.last = None
        self.total = 0
        self.directory = None

    def sweep(self) -> None:
        """Delete the folders of processes that are gone; a live process holds its lock."""
        if fcntl is None or not self.folder.is_dir():
            return
        names = {entry.name.removesuffix(".lock") for entry in self.folder.iterdir()}
        swept = 0
        for name in names:
            try:
                with open(self.folder / f"{name}.lock", "a") as lock:
                    if not try_lock(lock):
                        continue
                    shutil.rmtree(self.folder / name, ignore_errors=True)
                    Path(lock.name).unlink(missing_ok=True)
                    swept += 1
            except OSError:
                continue
        if swept:
            log_event(self.logger, "results_swept", count=swept)

    def open_directory(self) -> Path:
        # The lock comes first, so a sweep never sees this folder unlocked.
        self.folder.mkdir(parents=True, exist_ok=True)
        self.folder.chmod(0o700)
        name = f"{os.getpid()}-{secrets.token_hex(4)}"
        lock = open(self.folder / f"{name}.lock", "w")
        try_lock(lock)
        self.lock = lock
        directory = self.folder / name
        directory.mkdir(mode=0o700)
        return directory

    async def store_result(
        self,
        result: ToolResult,
        *,
        force: bool = False,
        native: Any = None,
        source: str | None = None,
        format: str | None = None,
    ) -> ToolResult:
        raw = encoded(result)
        if len(raw) <= self.cap and not force:
            return result
        if len(raw) > self.hard_limit:
            return ToolResult(
                content=(
                    "Execution may have completed. Result exceeds 16 MiB and was not retained. "
                    "Do not replay the call."
                ),
                is_error=True,
            )
        try:
            path = await self._place(raw, ".json")
        except OSError:
            return ToolResult(
                content=(
                    "Execution completed, but the result file could not be written. "
                    "Do not replay the call."
                ),
                is_error=True,
            )
        handle = self._new_handle()
        kind = type(native).__name__
        detected = format or (
            "json"
            if isinstance(native, dict | list)
            else "markdown"
            if isinstance(native, str) and has_heading(native)
            else "text"
        )
        source = (
            source.encode("utf-8", errors="replace")[:1024].decode("utf-8", errors="ignore")
            if source
            else None
        )
        self._add(
            handle,
            ResultEntry(
                path, len(raw), kind, detected, source, result.is_error, time.time(), self.owner()
            ),
        )
        plain = (
            "Completed; do not repeat the call. Read it with onetool_read_results, "
            "results.read(handle) or your file tools."
        )
        receipt: dict[str, Any] = {
            "handle": handle,
            "path": str(path),
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "message": plain,
        }
        # Structured data carries its outline, so a query needs no second round trip.
        structured = native if isinstance(native, dict | list) else result.structured_content
        outline = shape(structured, RECEIPT_OUTLINE_ENTRIES)[:RECEIPT_OUTLINE_ENTRIES]
        if outline:
            receipt["outline"] = outline
            receipt["message"] = (
                "Completed; do not repeat the call. The outline shows its shape; read it with "
                "onetool_read_results, results.query(handle, expression) or your file tools."
            )
        # Serialized JSON escaping and the receipt itself count toward the inline cap. A deep
        # config folder makes the path long; at a small cap, the outline, then the hash and
        # message go first.
        bounded = self.receipt(receipt, "", result.is_error)
        while receipt.get("outline") and len(encoded(bounded)) > self.cap:
            receipt["outline"] = receipt["outline"][: len(receipt["outline"]) // 2]
            if not receipt["outline"]:
                del receipt["outline"]
                receipt["message"] = plain
            bounded = self.receipt(receipt, "", result.is_error)
        for optional in ("sha256", "message"):
            if len(encoded(bounded)) <= self.cap:
                break
            del receipt[optional]
            bounded = self.receipt(receipt, "", result.is_error)
        # The preview shows the returned value, not the MCP envelope around it with its
        # print output and notices; a server's own result has only the envelope.
        shown = raw if native is None else preview_bytes(native)
        limit = OUTLINED_PREVIEW_BYTES if "outline" in receipt else PREVIEW_BYTES
        low, high = 0, min(len(shown), self.cap, limit)
        while low <= high:
            middle = (low + high) // 2
            candidate = self.receipt(
                receipt, shown[:middle].decode("utf-8", errors="ignore"), result.is_error
            )
            if len(encoded(candidate)) <= self.cap:
                bounded = candidate
                low = middle + 1
            else:
                high = middle - 1
        log_event(self.logger, "result_saved", outcome="error" if result.is_error else "success")
        return bounded

    async def _place(self, raw: bytes, suffix: str) -> Path:
        """A new private file in this process's folder holding `raw`, after evicting the
        oldest results to make room."""
        if self.directory is None:
            self.directory = self.open_directory()
        # The limits are the process's. The caller's own oldest results make room first,
        # then the oldest of any client, so one that left frees its share in time.
        owner = self.owner()
        mine = [handle for handle, entry in self.entries.items() if entry.owner == owner]
        others = [handle for handle, entry in self.entries.items() if entry.owner != owner]
        for oldest in mine + others:
            if (
                self.total + len(raw) <= self.directory_limit
                and len(self.entries) < self.handle_limit
            ):
                break
            self._remove(oldest, "evicted")
            log_event(self.logger, "result_evicted")
        fd, name = tempfile.mkstemp(suffix=suffix, dir=self.directory)
        path = Path(name)
        # Written off the event loop; its size counts against the limit meanwhile, so
        # concurrent writes cannot all claim the same room.
        self.total += len(raw)
        try:
            await asyncio.to_thread(save, fd, raw)
        except BaseException:
            # Only on failure or cancellation; one unlink, no data.
            path.unlink(missing_ok=True)  # noqa: ASYNC240
            raise
        finally:
            self.total -= len(raw)
        return path

    def _new_handle(self) -> str:
        handle = secrets.token_hex(6)
        while handle in self.entries or handle in self.tombstones:
            handle = secrets.token_hex(6)
        return handle

    async def store_image(self, data: bytes, mime_type: str, source: str | None) -> dict[str, Any]:
        """An image a tool returned, stored as a file with its type's extension; its
        placeholder for Python. Any size within the store's total; never resized."""
        if len(data) > self.directory_limit:
            raise ToolError(
                f"Image of {len(data):,} bytes is over the result store's "
                f"{self.directory_limit:,}; not retained. Do not replay the call."
            )
        try:
            path = await self._place(data, image_suffix(mime_type))
        except OSError:
            raise ToolError(
                "The image file could not be written. Do not replay the call."
            ) from None
        handle = self._new_handle()
        self._add(
            handle,
            ResultEntry(
                path, len(data), "image", mime_type, source, False, time.time(), self.owner()
            ),
        )
        return {
            "type": "image",
            "mimeType": mime_type,
            "bytes": len(data),
            "handle": handle,
            "path": str(path),
            "see": "open path with your file reader",
        }

    def image(self, handle: str) -> ResultEntry:
        """A stored image's entry; any other handle is the caller's error."""
        entry = self._entry(handle)
        if entry.kind != "image":
            raise ToolError(f"{handle} is not an image")
        return entry

    @staticmethod
    def receipt(fields: dict[str, Any], preview: str, is_error: bool) -> ToolResult:
        data = {**fields, "preview": preview}
        return ToolResult(
            content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))],
            structured_content=data,
            is_error=is_error,
        )

    def _add(self, handle: str, entry: ResultEntry) -> None:
        self.entries[handle] = entry
        self.total += entry.size

    def _remove(self, handle: str, reason: str) -> None:
        """Delete a handle's file and entry, and record why in its tombstone."""
        entry = self.entries.pop(handle)
        entry.path.unlink(missing_ok=True)
        if self.last is not None and self.last[0] is entry:
            self.last = None
        self.total -= entry.size
        self.tombstones[handle] = reason
        while len(self.tombstones) > self.tombstone_limit:
            self.tombstones.popitem(last=False)

    def _entry(self, handle: str | None) -> ResultEntry:
        if handle in self.entries:
            assert handle is not None
            return self.entries[handle]
        reason = self.tombstones.get(handle or "")
        raise ToolError(
            GONE.get(reason, f"{reason} handle")
            if reason
            else "unknown handle (expired or never issued)"
        )

    def _snapshot(self, handle: str | None) -> tuple[ResultEntry, dict[str, Any], str]:
        entry = self._entry(handle)
        if entry.kind == "image":
            raise ToolError(
                "An image, not text: open its path with your file reader, or return "
                "await ot_util.read_image(handle) to show it"
            )
        if self.last is not None and self.last[0] is entry:
            return self.last
        try:
            envelope = json.loads(entry.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ToolError("Stored result unavailable") from None
        text = "\n".join(block["text"] for block in envelope["content"] if block["type"] == "text")
        self.last = (entry, envelope, text)
        return self.last

    def fit(self, data: dict[str, Any]) -> dict[str, Any]:
        # JMESPath can repeat references: never normalize/serialize an unbounded answer.
        try:
            raw = limited_json(data, self.cap)
            if len(raw) <= self.cap:
                data = json.loads(raw, parse_constant=str)
                if len(encoded(ToolResult(content=data, structured_content=data))) <= self.cap:
                    return data
                if "handle" in data and "path" in data:
                    while data.get("preview"):
                        data["preview"] = data["preview"][: len(data["preview"]) // 2]
                        if (
                            len(encoded(ToolResult(content=data, structured_content=data)))
                            <= self.cap
                        ):
                            return data
        except (TypeError, ValueError, RecursionError):
            return {"truncated": True, "message": "Result cannot be encoded; narrow the selection."}
        preview = bytes(raw[: self.cap // 4]).decode("utf-8", errors="ignore")
        clipped = {
            "truncated": True,
            "preview": preview,
            "message": "Narrow the selection or page limit; do not repeat the upstream call.",
            **{key: data[key] for key in ("is_error", "valid") if type(data.get(key)) is bool},
        }
        while len(encoded(ToolResult(content=clipped, structured_content=clipped))) > self.cap:
            preview = preview[: len(preview) // 2]
            clipped["preview"] = preview
        return clipped

    @staticmethod
    def _typed(entry: ResultEntry, envelope: dict[str, Any]) -> Any:
        value = envelope.get("structured_content")
        if value is not None:
            if entry.kind == "list" and set(value) == {"result"}:
                return value["result"]
            return value
        if entry.kind == "list":
            # Provenance identifies the native renderer's selected list, not arbitrary text.
            return json.loads(envelope["content"][-1]["text"])
        raise ToolError("No structured value; use read or grep")

    @staticmethod
    def _line(line: str) -> str:
        line = line.rstrip("\n\r")
        return line if len(line) <= 500 else line[:500] + f"[+{len(line) - 500} chars]"

    @staticmethod
    def _prepare_value(value: Any) -> tuple[Any, str, str]:

        value = safe_value(value)
        if isinstance(value, dict | list):
            return value, json.dumps(value, ensure_ascii=False, indent=2), "json"
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict | list):
                    parsed = safe_value(parsed)
                    return parsed, json.dumps(parsed, ensure_ascii=False, indent=2), "json"
            except (ValueError, RecursionError):
                pass
            if has_heading(value):
                return value, value, "markdown"
            # Explicit write requests format detection; auto-offloaded MCP text is never parsed.
            if len(value) > YAML_SCAN_BYTES:
                return value, value, "text"
            try:
                if not any(
                    isinstance(token, yaml.tokens.AliasToken | yaml.tokens.AnchorToken)
                    for token in yaml.scan(value)
                ):
                    parsed = yaml.safe_load(value)
                    if isinstance(parsed, dict | list):
                        return safe_value(parsed), value, "yaml"
            except (yaml.YAMLError, RecursionError):
                pass
            return value, value, "text"
        return value, json.dumps(value, ensure_ascii=False), "text"

    def _prepare(self, value: Any, source: str | None) -> tuple[Any, str, str, str | None]:
        """A value to write, checked, masked and formatted: up to 16 MiB of work, so it
        runs off the event loop."""
        try:
            raw = limited_json(value, self.hard_limit)
            if len(raw) > self.hard_limit:
                raise ToolError(
                    "Result exceeds 16 MiB; not retained. Do not replay an upstream call."
                )
            value = json.loads(raw, parse_constant=str)
        except (TypeError, ValueError, RecursionError):
            raise ToolError("Result cannot be retained; do not replay an upstream call") from None
        native, text, format = self._prepare_value(self.protect(value))
        return native, text, format, self.protect(source)

    async def _write(
        self, value: Any, source: str | None, *, is_error: bool = False
    ) -> dict[str, Any]:
        native, text, format, source = await asyncio.to_thread(self._prepare, value, source)
        structured = (
            native
            if isinstance(native, dict)
            else {"result": native}
            if isinstance(native, list)
            else None
        )
        result = await self.store_result(
            ToolResult(content=text, structured_content=structured, is_error=is_error),
            force=True,
            native=native,
            source=source,
            format=format,
        )
        if not result.structured_content or "handle" not in result.structured_content:
            raise ToolError("Result could not be retained; do not repeat an upstream call")
        return self.fit(result.structured_content)

    def _delete(self, handle: str) -> None:
        self._entry(handle)  # An unknown or tombstoned handle is the caller's error.
        self._remove(handle, "deleted")

    def _outline(
        self, entry: ResultEntry, envelope: dict[str, Any], text: str
    ) -> list[dict[str, Any]]:
        if entry.format == "markdown":
            headings: list[dict[str, Any]] = []
            for number, line in enumerate(io.StringIO(text), 1):
                match = re.match(r"^(#{1,6})\s+(.+)", line)
                if match:
                    headings.append(
                        {
                            "section": len(headings) + 1,
                            "line": number,
                            "level": len(match[1]),
                            "title": match[2].strip(),
                        }
                    )
                    if len(headings) >= 500:
                        break
            return headings
        try:
            return shape(self._typed(entry, envelope))
        except ToolError:
            return []

    def _grep(
        self,
        text: str,
        pattern: str,
        context: int,
        limit: int,
        case_sensitive: bool,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_seconds
        compiled = regex.compile(pattern, flags=0 if case_sensitive else regex.IGNORECASE)
        before: deque[tuple[int, str]] = deque(maxlen=context)
        selected: dict[int, str] = {}
        matches = []
        after = 0
        used = 0
        truncated = False
        for number, line in enumerate(io.StringIO(text), 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if compiled.search(line, timeout=remaining):
                matches.append(number)
                for i, prior in before:
                    selected[i] = self._line(prior)
                selected[number] = self._line(line)
                after = context
            elif after:
                selected[number] = self._line(line)
                after -= 1
            before.append((number, line))
            used += len(line.encode()) if number in selected else 0
            if len(matches) >= limit or used >= self.cap // 2:
                truncated = True
                break
        output = []
        previous = 0
        for number, line in sorted(selected.items()):
            if previous and number > previous + 1:
                output.append("---")
            output.append(f"{number}: {line}")
            previous = number
        return {"matches": matches, "text": "\n".join(output), "truncated": truncated}

    async def run_worker[T](self, work: Callable[[], T]) -> T:
        """Run file reads and scans off the event loop, one at a time."""
        await self.worker_lock.acquire()
        try:
            future = asyncio.create_task(asyncio.to_thread(work))
        except BaseException:
            self.worker_lock.release()
            raise

        def release_worker(task: asyncio.Task[T]) -> None:
            self.worker_lock.release()
            if not task.cancelled():
                task.exception()  # Consume failures even when the caller has already cancelled.

        future.add_done_callback(release_worker)
        return await asyncio.shield(future)  # Cancel caller promptly; worker retains the lock.

    def query(self, handle: str | None, expression: str | None) -> dict[str, Any]:
        if not isinstance(expression, str) or len(expression.encode()) > 4096:
            raise ToolError("query needs an expression of at most 4 KiB")
        entry, envelope, _ = self._snapshot(handle)
        native = self._typed(entry, envelope)
        try:
            answer = jmespath.search(expression, native)
        except (jmespath.exceptions.JMESPathError, RecursionError):
            raise ToolError(
                "Invalid query expression; write JMESPath, such as items[0].name or "
                "items[?count > `1`].name"
            ) from None
        return self.fit({"handle": handle, "value": answer, "is_error": entry.is_error})

    def search(
        self,
        handle: str | None,
        pattern: str | None,
        context: int,
        limit: int,
        case_sensitive: bool,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        if not isinstance(pattern, str) or len(pattern.encode()) > 1024:
            raise ToolError("grep needs a pattern of at most 1 KiB")
        if type(context) is not int or not 0 <= context <= 50:
            raise ToolError("context must be 0 through 50")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not 0 < timeout_seconds <= 1
        ):
            raise ToolError("grep timeout must be greater than zero and at most 1 second")
        _, _, text = self._snapshot(handle)
        try:
            data = self._grep(text, pattern, context, limit, case_sensitive, timeout_seconds)
        except TimeoutError:
            raise ToolError("Result search timed out; narrow the search") from None
        except regex.error:
            raise ToolError(
                "Invalid search pattern; write a Python regular expression, such as error|warn"
            ) from None
        return self.fit({"handle": handle, **data})

    async def action(
        self,
        action: str,
        handle: str | None = None,
        *,
        value: Any = None,
        source: str | None = None,
        offset: int = 0,
        limit: int = 100,
        tail: bool = False,
        pattern: str | None = None,
        context: int = 0,
        case_sensitive: bool = False,
        timeout_seconds: float = 1,
        expression: str | None = None,
        select: str | None = None,
    ) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or offset < 0:
            raise ToolError("offset must be nonnegative; limit must be 1 through 500")
        if action == "list":
            return self.fit(
                {
                    "results": [
                        {
                            "handle": h,
                            "format": e.format,
                            "source": e.source,
                            "is_error": e.is_error,
                        }
                        for h, e in self.entries.items()
                        if e.owner == self.owner()
                    ]
                }
            )
        if action == "write":
            return await self._write(value, source)
        if action == "purge":
            owner = self.owner()
            mine = [handle for handle, entry in self.entries.items() if entry.owner == owner]
            for each in mine:
                self._remove(each, "deleted")
            return {"deleted": len(mine)}
        if action == "query":
            return await self.run_worker(lambda: self.query(handle, expression))
        if action == "grep":
            return await self.run_worker(
                lambda: self.search(
                    handle,
                    pattern,
                    context,
                    limit,
                    case_sensitive,
                    timeout_seconds,
                )
            )
        if action == "delete":
            self._delete(cast(str, handle))
            return {"deleted": handle}
        if action == "append":
            if not isinstance(value, str):
                raise ToolError("append value must be text")
            entry, _, text = await self.run_worker(lambda: self._snapshot(handle))
            self._entry(handle)  # Deleted or evicted during the read: never bring it back.
            assert handle is not None
            receipt = await self._write(
                text + "\n" + value, source or entry.source, is_error=entry.is_error
            )
            temporary = receipt["handle"]
            # The new file takes the old handle; the old file goes.
            # The handle stays its first owner's, whoever appends to it.
            new_entry = replace(self.entries.pop(temporary), owner=entry.owner)
            self.total -= new_entry.size
            if handle in self.entries:
                self._delete(handle)
            self.tombstones.pop(handle, None)
            self._add(handle, new_entry)
            return self.fit({**receipt, "handle": handle})
        if action not in {"describe", "outline", "slice", "read"}:
            raise ToolError("Unknown results action; use " + ", ".join(ACTIONS))
        return await self.run_worker(lambda: self.view(action, handle, offset, limit, tail, select))

    def view(
        self,
        action: str,
        handle: str | None,
        offset: int,
        limit: int,
        tail: bool,
        select: str | None,
    ) -> dict[str, Any]:
        """describe, outline, slice and read: they only read the stored file."""
        entry, envelope, text = self._snapshot(handle)
        if action == "describe":
            return self.fit(
                {
                    "handle": handle,
                    "format": entry.format,
                    "source": entry.source,
                    "is_error": entry.is_error,
                    "size": entry.path.stat().st_size,
                    "lines": text.count("\n") + bool(text and not text.endswith("\n")),
                }
            )
        if action == "outline":
            return self.fit({"handle": handle, "sections": self._outline(entry, envelope, text)})
        start, end = offset + 1, offset + limit
        if action == "slice":
            if not isinstance(select, str):
                raise ToolError(
                    'slice needs select= "10:20" (lines), "#2" (a Markdown section) or heading text'
                )
            if re.fullmatch(r"\d+:\d+", select):
                start, end = map(int, select.split(":"))
                if start < 1 or end < start:
                    raise ToolError('Invalid line range; write "N:M" with 1 <= N <= M')
            else:
                headings = self._outline(entry, envelope, text)
                found = next(
                    (
                        i
                        for i, h in enumerate(headings)
                        if (
                            select == "#" + str(i + 1)
                            if re.fullmatch(r"#\d+", select)
                            else select.casefold() in h.get("title", "").casefold()
                        )
                    ),
                    None,
                )
                if found is None or entry.format != "markdown":
                    raise ToolError("Markdown section not found")
                start = headings[found]["line"]
                end = next(
                    (
                        h["line"] - 1
                        for h in headings[found + 1 :]
                        if h["level"] <= headings[found]["level"]
                    ),
                    text.count("\n") + 1,
                )
        lines: list[str] | deque[str] = deque(maxlen=limit) if tail else []
        for number, line in enumerate(io.StringIO(text), 1):
            if tail or start <= number <= end:
                lines.append(self._line(line))
            if not tail and (number >= end or len(lines) >= 500):
                break
        return self.fit({"handle": handle, "text": "\n".join(lines), "is_error": entry.is_error})


def safe_value(value: Any) -> Any:
    """JSON-safe final values without non-finite numbers, Python tags or surrogates."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode()
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(safe_value(key)): safe_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [safe_value(item) for item in value]
    return str(value)
