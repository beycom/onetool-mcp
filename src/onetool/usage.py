"""Usage counts: one JSON line per completed upstream call or call-form mistake.

One file per UTC day, runtime/<config>/usage/usage-YYYY-MM-DD.jsonl under the config file's folder,
kept for `usage.retention_days`. Names and numbers only: never code, arguments, results or
secret values. Aggregated on read, off the event loop: a finished day is totalled once per
process, so a read parses only today's file and any finished day that changed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError

from onetool.names import unprefixed

if TYPE_CHECKING:
    from onetool.gateway import Gateway

PERIODS = ("day", "week", "all")
# A stumble's tool name is code's own text: only a name-like one is written, so a pasted
# value never reaches the file. Any other is counted under OTHER_NAME.
RECORDED_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
OTHER_NAME = "(other name)"
# The same rule for the model ot_util.llm(model=...) names, in the forms providers write,
# such as vendor/model:free.
RECORDED_MODEL = re.compile(r"[A-Za-z0-9_.:/@-]{1,128}")
# Suggest listing a code-mode tool once Python has called it this often.
PROXY_AFTER_CALLS = 5
# Suggest unlisting a never-called listed tool once the retained files hold this many calls.
UNLIST_AFTER_RECORDS = 20
DAY_FILE = re.compile(r"usage-(\d{4}-\d{2}-\d{2})\.jsonl")


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def utc_day(seconds: float) -> date:
    return datetime.fromtimestamp(seconds, UTC).date()


# An ot_util.llm record's token counts; the cache counts are part of the input count.
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class Tally:
    """Counts from some records: per tool, and stumbles by kind. Holds no records."""

    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    stumbles: dict[str, int] = field(default_factory=dict)
    llm: dict[str, dict[str, Any]] = field(default_factory=dict)  # ot_util.llm calls, by model

    def add(self, record: dict[str, Any]) -> None:
        if record.get("type") == "llm":
            entry = self.llm.setdefault(
                str(record.get("model")),
                dict.fromkeys(("calls", "failures", *TOKENS), 0),
            )
            entry["calls"] += 1
            entry["failures"] += record.get("outcome") != "success"
            for token in TOKENS:
                entry[token] += int(record.get(token) or 0)
            return
        if record.get("type") == "stumble":
            kind = str(record.get("kind"))
            self.stumbles[kind] = self.stumbles.get(kind, 0) + 1
            return
        name = record.get("tool")
        if record.get("type") != "call" or not isinstance(name, str):
            return
        entry = self.tools.setdefault(
            name,
            {
                "server": record.get("server"),
                "original": record.get("original"),
                "calls": 0,
                "failures": 0,
                "python": 0,
                "direct": 0,
                "last": 0.0,
            },
        )
        entry["calls"] += 1
        entry["failures"] += record.get("outcome") != "success"
        entry["python" if record.get("path") == "python" else "direct"] += 1
        entry["last"] = max(entry["last"], float(record.get("time") or 0))
        if record.get("outcome") != "success":
            kinds = entry.setdefault("failure_kinds", {})
            kinds[record.get("kind")] = kinds.get(record.get("kind"), 0) + 1

    def merge(self, other: Tally) -> None:
        for model, counted in other.llm.items():
            totals = self.llm.setdefault(model, dict.fromkeys(counted, 0))
            for key, count in counted.items():
                totals[key] += count
        for kind, count in other.stumbles.items():
            self.stumbles[kind] = self.stumbles.get(kind, 0) + count
        for name, theirs in other.tools.items():
            mine = self.tools.get(name)
            if mine is None:
                # A copy: merging never changes a cached day's counts.
                self.tools[name] = {**theirs}
                if "failure_kinds" in theirs:
                    self.tools[name]["failure_kinds"] = dict(theirs["failure_kinds"])
                continue
            for key in ("calls", "failures", "python", "direct"):
                mine[key] += theirs[key]
            mine["last"] = max(mine["last"], theirs["last"])
            for kind, count in theirs.get("failure_kinds", {}).items():
                kinds = mine.setdefault("failure_kinds", {})
                kinds[kind] = kinds.get(kind, 0) + count

    def report(self) -> dict[str, dict[str, Any]]:
        """Per tool, most called first, with `last_used` as a time stamp."""
        tools = {
            name: {
                **{key: value for key, value in entry.items() if key != "last"},
                "last_used": stamp(entry["last"]),
            }
            for name, entry in self.tools.items()
        }
        return dict(sorted(tools.items(), key=lambda item: -item[1]["calls"]))


def tally(path: Path, since: float = 0) -> Tally | None:
    """Stream one day file into counts, skipping a torn line; None when it cannot be read."""
    found = Tally()
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                # A torn last line from a crash, or one edited by hand, is skipped.
                try:
                    record = json.loads(line)
                    if isinstance(record, dict) and float(record.get("time") or 0) >= since:
                        found.add(record)
                except (ValueError, TypeError, AttributeError):
                    continue
    except (OSError, UnicodeError):
        return None
    return found


def flow(items: list[str]) -> str:
    """A YAML flow list with each item quoted: a pattern such as `*_search` is otherwise
    an alias to YAML. JSON strings are YAML strings."""
    return "[" + ", ".join(json.dumps(item) for item in items) + "]"


class Usage:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.folder = gateway.config.runtime / "usage"
        self.warning: str | None = None
        self.pruned: date | None = None  # The UTC day this process last deleted old files
        # Finished days, totalled once: path -> (mtime_ns, size, counts). Bounded by the
        # retained days; entries outside the window are dropped on every read.
        self.finished: dict[Path, tuple[int, int, Tally]] = {}
        self.reading = asyncio.Lock()
        # Today's file, kept open: a record is one write, not a folder check, an open and
        # a close on the event loop that serves every client.
        self.day: date | None = None
        self.stream: IO[str] | None = None

    @property
    def settings(self) -> Any:
        return self.gateway.config.model.usage

    def day_file(self, day: date) -> Path:
        return self.folder / f"usage-{day.isoformat()}.jsonl"

    def write(self, record: dict[str, Any]) -> None:
        """Append one record to today's file. A count that cannot be saved never fails the call.

        One short line per append, so several gateway processes can share the folder.
        """
        if not self.settings.enabled:
            self.warning = None
            return
        client = self.gateway.identity.client
        now = time.time()
        record = {"time": now, **record, "client": client[0] if client else None}
        caller = self.gateway.identity.caller.get()
        if caller is not None:
            record.update(client=caller.name, client_id=caller.id)
        day = utc_day(now)
        path = self.day_file(day)
        try:
            if self.stream is None or day != self.day:
                self.close()
                self.folder.mkdir(parents=True, exist_ok=True)
                # Line-buffered: each record reaches the file as its one append.
                self.stream, self.day = path.open("a", encoding="utf-8", buffering=1), day
            self.stream.write(json.dumps(record) + "\n")
            self.warning = None
        except OSError as exc:
            self.close()  # The next record opens the file again.
            self.warning = f"usage counts not saved: {type(exc).__name__} at {path}"
        if day != self.pruned:
            self.prune(day)

    def close(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            with suppress(OSError):
                stream.close()

    def prune(self, today: date | None = None) -> None:
        """Delete day files older than the retention window. Other names are never touched;
        a file another process already deleted, or one that cannot be deleted, is skipped."""
        if not self.settings.enabled:
            return
        today = today or utc_day(time.time())
        self.pruned = today
        oldest = today - timedelta(days=self.settings.retention_days - 1)
        try:
            names = os.listdir(self.folder)
        except OSError:
            return
        for name in names:
            match = DAY_FILE.fullmatch(name)
            try:
                if match and date.fromisoformat(match.group(1)) < oldest:
                    (self.folder / name).unlink(missing_ok=True)
            except (OSError, ValueError):
                continue

    def call(
        self, server: str, tool: str, original: str, outcome: str, kind: str | None, duration: float
    ) -> None:
        self.write(
            {
                "type": "call",
                "server": server,
                "tool": f"{server}_{tool}",
                "original": original,
                "outcome": outcome,
                "kind": kind,
                "duration": round(duration, 3),
                "path": self.gateway.call_path.get(),
            }
        )

    def llm(
        self,
        model: str,
        outcome: str,
        kind: str | None,
        duration: float,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
    ) -> None:
        """One ot_util.llm call: its model, outcome and tokens; never the prompt, data or reply."""
        if not RECORDED_MODEL.fullmatch(model):
            model = OTHER_NAME
        self.write(
            {
                "type": "llm",
                "model": model,
                "outcome": outcome,
                "kind": kind,
                "duration": round(duration, 3),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read_tokens,
                "cache_write_tokens": cache_write_tokens,
            }
        )

    def stumble(self, kind: str, tool: str | None = None) -> None:
        if tool is not None and not RECORDED_NAME.fullmatch(tool):
            tool = OTHER_NAME
        self.write({"type": "stumble", "kind": kind, "tool": tool})

    def load_finished_day(
        self, path: Path, kept: dict[Path, tuple[int, int, Tally]]
    ) -> Tally | None:
        """A finished day's counts, parsed again only when its mtime or size changed."""
        try:
            info = path.stat()
        except OSError:
            return None
        key = (info.st_mtime_ns, info.st_size)
        cached = self.finished.get(path)
        counts = cached[2] if cached is not None and cached[:2] == key else tally(path)
        if counts is not None:
            kept[path] = (*key, counts)
        return counts

    def collect(self, period: str) -> tuple[Tally, Tally, list[date], int]:
        """(counts for the period, counts for every retained day, days read for the period,
        days the retained files span). Opens only the files the window and period need, and
        forgets the totals of days that left the window. Runs in a thread."""
        now = time.time()
        today = utc_day(now)
        parts: dict[date, Tally] = {}
        kept: dict[Path, tuple[int, int, Tally]] = {}
        for back in range(self.settings.retention_days):
            day = today - timedelta(days=back)
            path = self.day_file(day)
            counts = tally(path) if back == 0 else self.load_finished_day(path, kept)
            if counts is not None:
                parts[day] = counts
        self.finished = kept
        every = Tally()
        for counts in parts.values():
            every.merge(counts)
        span = (today - min(parts)).days + 1 if parts else 0
        if period == "all":
            return every, every, sorted(parts), span
        result = Tally()
        if period == "week":
            chosen = sorted(day for day in parts if day > today - timedelta(days=7))
            for day in chosen:
                result.merge(parts[day])
            return result, every, chosen, span
        # The last 24 hours: all of today, and the tail of yesterday's file.
        chosen = sorted(day for day in parts if day >= today - timedelta(days=1))
        for day in chosen:
            tail = parts[day] if day == today else tally(self.day_file(day), since=now - 86400)
            if tail is not None:
                result.merge(tail)
        return result, every, chosen, span

    async def read(self, period: str = "all", tool: str = "") -> dict[str, Any]:
        """Counts per tool and stumbles by kind, with suggestions. Connects nothing.

        Suggestions always come from every retained record, whatever the period or tool.
        """
        if not self.settings.enabled:
            raise ToolError(
                f"Usage counts are off: usage.enabled is false in {self.gateway.config.path}"
            )
        if period not in PERIODS:
            raise ValueError("period must be one of: " + ", ".join(PERIODS))
        async with self.reading:  # One read at a time shares the finished-day totals.
            counts, every, days, span = await asyncio.to_thread(self.collect, period)
        tools = counts.report()
        shown = {name: entry for name, entry in tools.items() if not tool or name == tool}
        return {
            "period": period,
            "retention_days": self.settings.retention_days,
            "since": datetime.combine(days[0], datetime.min.time(), UTC).isoformat()
            if days
            else None,
            "files": [str(self.day_file(day)) for day in days],
            "calls": sum(entry["calls"] for entry in shown.values()),
            "tools": shown,
            "stumbles": counts.stumbles,
            "llm": counts.llm,
            "suggestions": self.suggest(every.report(), span),
        }

    def suggest(self, tools: dict[str, dict[str, Any]], days: int) -> list[dict[str, Any]]:
        """Changes the counts argue for, one per server. Nothing is written to the config."""
        gateway = self.gateway
        listed = gateway.listing.snapshot()
        total = sum(entry["calls"] for entry in tools.values())
        busy: dict[str, dict[str, int]] = {}
        for name, entry in tools.items():
            server = gateway.server_of(name)
            if server is not None and server not in listed and entry["python"] >= PROXY_AFTER_CALLS:
                busy.setdefault(server, {})[name] = entry["python"]
        found: list[dict[str, Any]] = []
        for server, counts in busy.items():
            members = [unprefixed(name, server) for name in counts]
            proxy = [*(gateway.backends[server].config.proxy_tools or []), *members]
            found.append(
                self.suggestion(
                    server,
                    list(counts),
                    "called often from Python; listing them lets the client call them directly",
                    counts,
                    f"proxy_tools: {flow(proxy)}",
                )
            )
        if total >= UNLIST_AFTER_RECORDS:
            for server, names in listed.items():
                unused = [name for name in names if name not in tools]
                if not unused:
                    continue
                keep = [unprefixed(name, server) for name in names if name not in unused]
                found.append(
                    self.suggestion(
                        server,
                        unused,
                        f"listed but never called in {total} recorded calls over {days} "
                        f"day{'s' if days != 1 else ''}; each costs context on every request",
                        dict.fromkeys(unused, 0),
                        f"proxy_tools: {flow(keep)}" if keep else "mode: code",
                    )
                )
        return found

    def suggestion(
        self, server: str, tools: list[str], reason: str, counts: dict[str, Any], lines: str
    ) -> dict[str, Any]:
        source = self.gateway.config.server_sources.get(server, self.gateway.config.path)
        indented = "\n".join("    " + line for line in lines.splitlines())
        return {
            "server": server,
            "tools": tools,
            "reason": reason,
            "counts": counts,
            "file": str(source),
            "yaml": f"servers:\n  {server}:\n{indented}",
            "apply": "Edit the file, then call onetool_reload and reconnect the client.",
        }

    async def summary(self) -> dict[str, Any]:
        """The status section: the top ten tools, stumbles and suggestions."""
        if not self.settings.enabled:
            return {"enabled": False}
        data = await self.read()
        data["tools"] = dict(list(data["tools"].items())[:10])
        return data
