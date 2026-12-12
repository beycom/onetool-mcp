"""Payload-free operational logging and configured-secret redaction."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, cast

from onetool.config import ConfigError, LoadedConfig

try:
    import fcntl
except ImportError:  # Windows: one writer per log file is assumed there.
    fcntl = None  # type: ignore[assignment]


class Redactor:
    def __init__(self, values: tuple[str, ...]):
        self.values = values
        self._previous: tuple[str, ...] | None = None
        self._pattern: re.Pattern[str] | None = None
        self._secrets: tuple[str, ...] = ()

    def __call__(self, value: str) -> str:
        if not self.values:
            return value
        if self.values != self._previous:
            self._secrets = tuple(secret for secret in self.values if secret)
            masks = {*self._secrets, "[redacted]"}
            self._pattern = re.compile(
                "|".join(re.escape(s) for s in sorted(masks, key=len, reverse=True))
            )
            self._previous = self.values
        # Most text holds no secret, and a substring search finds that out several times
        # faster than the pattern does: measured on 12 MiB, 6 ms against 65 ms with two
        # secrets, and 228 ms against 3.3 s with two hundred.
        if not any(secret in value for secret in self._secrets):
            return value
        assert self._pattern is not None
        return self._pattern.sub("[redacted]", value)


# The only record fields that reach a log sink: identifiers, counts, categories, timings.
# Never code, arguments, results, header values or env values, at any level.
FIELDS = (
    "pid",
    "client",
    "client_id",
    "project",
    "request_id",
    "client_version",
    "protocol",
    "method",
    "server",
    "tool",
    "transport",
    "count",
    "listed",
    "left_out",
    "hits",
    "size",
    "kind",
    "changed",
    "log_level",
    "duration",
    "outcome",
    "error_category",
    "version",
    "gateway_version",
)
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class EventFormatter(logging.Formatter):
    """Only approved record fields reach a sink, redacted, with an 8 KiB cap.

    `text` is one readable line, `time | LEVEL | event | key=value | ...`; `json` is one
    JSON object per line.
    """

    def __init__(self, redact: Redactor, style: str = "json"):
        super().__init__()
        self.redact = redact
        self.style = style

    def fields(self, record: logging.LogRecord) -> dict[str, Any]:
        # Redact each value before serialization; redacting the serialized line could
        # remove JSON syntax and break every record that follows.
        def clean(value: Any) -> Any:
            return self.redact(value) if isinstance(value, str) else value

        found = {name: clean(getattr(record, name)) for name in FIELDS if hasattr(record, name)}
        return {name: value for name, value in found.items() if value not in (None, "-", "")}

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, UTC)
        name = self.redact(record.getMessage())
        fields = self.fields(record)
        if self.style == "text":
            parts = [
                stamp.strftime("%Y-%m-%d %H:%M:%S.") + f"{stamp.microsecond // 1000:03d}",
                f"{record.levelname:<7}",
                name,
            ]
            for key, value in fields.items():
                if key == "duration" and isinstance(value, int | float):
                    value = f"{value * 1000:.0f}ms"
                parts.append(f"{key}={value}")
            text = " | ".join(parts)
            encoded = text.encode()
            if len(encoded) > 8192:
                text = encoded[:8150].decode(errors="ignore") + " | [line truncated]"
            return text
        event: dict[str, Any] = {
            "timestamp": stamp.isoformat(),
            "severity": record.levelname,
            "event": name,
            "request_id": "-",
            "server": "-",
            "tool": "-",
            "duration": None,
            "outcome": "-",
            "error_category": None,
            **fields,
        }
        text = json.dumps(event, ensure_ascii=False, default=str)
        if len(text.encode()) > 8192:
            # Retain valid JSON even for a pathological external log record.
            event = {key: str(value)[:128] for key, value in event.items()}
            event["event"] = "message_too_large"
            text = json.dumps(event, ensure_ascii=True, default=str)
        return text


@dataclass
class Caller:
    """One client of the gateway, as its requests name it."""

    id: str
    source: str  # Where the ID came from: url, session, name or none
    project: str | None
    name: str | None
    protocol: str | None
    since: float
    last: float

    @property
    def project_name(self) -> str | None:
        """Only the project folder's base name is ever logged or reported."""
        return Path(self.project).name if self.project else None


class Identity(logging.Filter):
    """Every record names its process and, once known, its client, so several gateway
    processes sharing one log can be told apart. The one owner of the client identity:
    the caller of each request to the HTTP gateway; in process, the one client's name,
    version and protocol."""

    def __init__(self) -> None:
        super().__init__()
        self.client: tuple[str, str, str] | None = None
        self.caller: ContextVar[Caller | None] = ContextVar("caller", default=None)
        # Recent callers of the gateway, least recently seen first, for status.
        self.callers: OrderedDict[str, Caller] = OrderedDict()

    def enter(
        self,
        client_id: str,
        source: str,
        project: str | None,
        name: str | None,
        protocol: str | None,
        now: float,
    ) -> Caller:
        caller = self.callers.pop(client_id, None)
        if caller is None:
            caller = Caller(client_id, source, project, name, protocol, now, now)
        caller.project, caller.last = project, now
        caller.name, caller.protocol = name or caller.name, protocol or caller.protocol
        self.callers[client_id] = caller
        while len(self.callers) > 256:
            self.callers.popitem(last=False)
        return caller

    def caller_id(self) -> str | None:
        caller = self.caller.get()
        return caller.id if caller is not None else None

    def filter(self, record: logging.LogRecord) -> bool:
        record.pid = os.getpid()
        caller = self.caller.get()
        if caller is not None:
            record.client_id = caller.id
            record.project = caller.project_name
            if caller.name is not None and not hasattr(record, "client"):
                record.client = caller.name
        elif self.client is not None and not hasattr(record, "client"):
            record.client = self.client[0]
        return True


class SharedFileHandler(logging.FileHandler):
    """A log file several gateway processes append to and rotate safely.

    Each line is one append; an exclusive lock on `<file>.lock` (fcntl.flock) covers the
    size check and rotation, and every process reopens the file when another rotated it.
    RotatingFileHandler is not safe across processes.
    """

    def __init__(self, path: str, max_bytes: int, backups: int):
        super().__init__(path, mode="a", encoding="utf-8")
        self.max_bytes, self.backups = max_bytes, backups
        # Opened once; logging's handler lock keeps one emit at a time on it.
        self.lock_file: IO[str] | None = open(path + ".lock", "a") if fcntl is not None else None
        self.checked = 0.0  # Monotonic time of the last look for another process's rotation

    def emit(self, record: logging.LogRecord) -> None:
        if self.lock_file is None:
            super().emit(record)
            return
        # The lock and the look at the file's name only when this process may have to
        # rotate, and once a second for a rotation by another: every record is written
        # on the event loop that serves every client. A line written in the second after
        # another process rotated lands in the file it renamed, and none is lost.
        now = time.monotonic()
        if self.stream is None or self.stream.tell() >= self.max_bytes or now - self.checked >= 1:
            self.checked = now
            fcntl.flock(self.lock_file, fcntl.LOCK_EX)
            try:
                self.reopen_if_moved()
                if self.stream is not None and self.stream.tell() >= self.max_bytes:
                    self.rotate()
            finally:
                fcntl.flock(self.lock_file, fcntl.LOCK_UN)
        super().emit(record)

    def close(self) -> None:
        if self.lock_file is not None:
            self.lock_file.close()
            self.lock_file = None
        super().close()

    def reopen_if_moved(self) -> None:
        try:
            moved = self.stream is None or (
                os.stat(self.baseFilename).st_ino != os.fstat(self.stream.fileno()).st_ino
            )
        except (OSError, ValueError):
            moved = True
        if moved:
            if self.stream is not None:
                self.stream.close()
            self.stream = self._open()

    def rotate(self) -> None:
        if self.stream is not None:
            self.stream.close()
        for number in range(self.backups - 1, 0, -1):
            source = f"{self.baseFilename}.{number}"
            if os.path.exists(source):
                os.replace(source, f"{self.baseFilename}.{number + 1}")
        os.replace(self.baseFilename, self.baseFilename + ".1")
        self.stream = self._open()


def log_level(config: LoadedConfig) -> str:
    """ONETOOL_LOG_LEVEL overrides the config, so detail can be turned on from outside."""
    override = os.environ.get("ONETOOL_LOG_LEVEL", "").upper()
    return override if override in LEVELS else config.model.logging.level


@contextmanager
def configure_logging(
    config: LoadedConfig, stderr_level: int = logging.NOTSET
) -> Iterator[tuple[logging.Logger, Redactor, Identity]]:
    """Own sinks once; suppress upstream payload/wire/debug traces and raw stderr."""
    redact = Redactor(config.secret_values)
    logger = logging.getLogger("onetool")
    names = ("fastmcp", "mcp", "httpx2", "httpcore2", "pydantic_monty")
    saved = [
        (item, item.level, item.propagate, item.handlers[:])
        for item in [logger, *(logging.getLogger(name) for name in names)]
    ]
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setFormatter(EventFormatter(redact, "text"))
    stderr.setLevel(stderr_level)
    handlers: list[logging.Handler] = [stderr]
    try:
        settings = config.model.logging
        if settings.file:
            Path(settings.file).parent.mkdir(parents=True, exist_ok=True)
            file = SharedFileHandler(settings.file, 10 * 1024 * 1024, 3)
            file.setFormatter(EventFormatter(redact, settings.format))
            handlers.append(file)
        for item, _, _, _ in saved:
            item.handlers = []
            item.propagate = False
            item.setLevel(logging.CRITICAL + 1)
        identity = Identity()
        for handler in handlers:
            handler.addFilter(identity)
        logger.handlers = handlers
        logger.setLevel(log_level(config))
        yield logger, redact, identity
    finally:
        for handler in handlers:
            handler.close()
        for item, level, propagate, original in saved:
            item.setLevel(level)
            item.propagate = propagate
            item.handlers = original


def log_event(
    logger: logging.Logger, name: str, *, level: int = logging.INFO, **fields: Any
) -> None:
    """Call sites supply identifiers/categories only, never exception or payload text."""
    logger.log(level, name, extra=fields)


@contextmanager
def log_span(
    logger: logging.Logger, name: str, *, level: int = logging.INFO, **fields: Any
) -> Iterator[dict[str, Any]]:
    """One record for one operation, on exit, with its duration and outcome.

    The caller may add approved fields to the yielded dict. A failure is recorded at
    WARNING with its category, and re-raised.
    """
    start = time.monotonic()
    try:
        yield fields
    except BaseException as exc:
        log_event(
            logger,
            name,
            level=max(level, logging.WARNING),
            **{
                **fields,
                "duration": time.monotonic() - start,
                "outcome": "error",
                "error_category": failure_details(exc)["category"],
            },
        )
        raise
    log_event(
        logger,
        name,
        level=level,
        **{"outcome": "success", **fields, "duration": time.monotonic() - start},
    )


# Failure categories and what to do next; recovery instructions never imply replay.
NEXT_ACTIONS = {
    "unavailable": "Check executable/endpoint availability, then enable the server.",
    "authentication": "Check the configured credentials and secure keyring; enable when ready.",
    "timeout": (
        "Check target state for dispatched calls; review timeout limits before a new operation."
    ),
    "cancelled": "Inspect target state for dispatched calls. Do not replay.",
    "outcome_unknown": "Verify target state before another operation. Do not replay.",
    "sandbox_limit": "Reduce work or review execution limits before a new operation.",
    "config": "Validate config and exact tool/schema names before a new operation.",
}


def failure_details(exc: BaseException, *, fallback: str = "unavailable") -> dict[str, str]:
    """Classify typed causes only; recovery instructions never imply replay. The nearest
    typed exception names the category: the raised one, then its explicit cause, then the
    one it was raised while handling, unless `from None` hid that."""
    category = fallback
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        found = typed_category(current)
        if found is not None:
            category = found
            break
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return {"category": category, "next_action": NEXT_ACTIONS[category]}


def typed_category(exc: BaseException) -> str | None:
    declared = getattr(exc, "category", None)
    if declared in NEXT_ACTIONS:
        return cast(str, declared)
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, MemoryError | RecursionError):
        return "sandbox_limit"
    if isinstance(exc, ConfigError):
        return "config"
    return None
