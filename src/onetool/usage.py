"""Usage counts: one JSON line per completed upstream call or call-form mistake.

Kept at runtime/stats/usage.jsonl under the config file's folder, as V3 did. Names and
numbers only: never code, arguments, results or secret values. Aggregated on read.
"""

from __future__ import annotations

import json
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from onetool.gateway import Gateway

PERIODS = {"all": None, "day": 86400, "week": 7 * 86400, "month": 30 * 86400}
# Suggest listing a code-mode tool once Python has called it this often.
PROXY_AFTER_CALLS = 5
# Suggest unlisting a never-called listed tool once the file holds this many calls.
UNLIST_AFTER_RECORDS = 20

# Where an upstream call came from; the sandbox sets "python".
call_path: ContextVar[str] = ContextVar("call_path", default="direct")


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


class Usage:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.path = gateway.config.path.parent / "runtime" / "stats" / "usage.jsonl"
        self.warning: str | None = None

    def write(self, record: dict[str, Any]) -> None:
        """Append one record. A count that cannot be saved never fails the call."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"time": time.time(), **record}) + "\n")
            self.warning = None
        except OSError as exc:
            self.warning = f"usage counts not saved: {type(exc).__name__} at {self.path}"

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
                "path": call_path.get(),
            }
        )

    def stumble(self, kind: str, tool: str | None = None) -> None:
        self.write({"type": "stumble", "kind": kind, "tool": tool})

    def records(self, period: str = "all") -> list[dict[str, Any]]:
        if period not in PERIODS:
            raise ValueError("period must be one of: " + ", ".join(PERIODS))
        window = PERIODS[period]
        since = time.time() - window if window else 0
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        found = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue  # A torn last line from a crash.
            if isinstance(record, dict) and record.get("time", 0) >= since:
                found.append(record)
        return found

    def read(self, period: str = "all", tool: str = "") -> dict[str, Any]:
        """Counts per tool and stumbles by kind, with suggestions. Connects nothing."""
        records = self.records(period)
        tools: dict[str, dict[str, Any]] = {}
        stumbles: dict[str, int] = {}
        for record in records:
            if record.get("type") == "stumble":
                stumbles[record["kind"]] = stumbles.get(record["kind"], 0) + 1
                continue
            name = record.get("tool")
            if not isinstance(name, str) or (tool and name != tool):
                continue
            entry = tools.setdefault(
                name,
                {
                    "server": record.get("server"),
                    "original": record.get("original"),
                    "calls": 0,
                    "failures": 0,
                    "python": 0,
                    "direct": 0,
                },
            )
            entry["calls"] += 1
            entry["failures"] += record.get("outcome") != "success"
            entry["python" if record.get("path") == "python" else "direct"] += 1
            entry["last_used"] = stamp(record["time"])
            if record.get("outcome") != "success":
                kinds = entry.setdefault("failure_kinds", {})
                kinds[record.get("kind")] = kinds.get(record.get("kind"), 0) + 1
        ranked = dict(sorted(tools.items(), key=lambda item: -item[1]["calls"]))
        return {
            "file": str(self.path),
            "period": period,
            "calls": sum(entry["calls"] for entry in ranked.values()),
            "tools": ranked,
            "stumbles": stumbles,
            "suggestions": self.suggest(ranked),
        }

    def suggest(self, tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """Changes the counts argue for. Nothing is ever written to the config."""
        gateway = self.gateway
        listing = gateway.listing
        listed = listing.snapshot()
        total = sum(entry["calls"] for entry in tools.values())
        found: list[dict[str, Any]] = []
        for name, entry in tools.items():
            server = gateway.server_of(name)
            if server is None or server in listed or entry["python"] < PROXY_AFTER_CALLS:
                continue
            member = name[len(server) + 1 :]
            proxy = [*(gateway.backends[server].config.proxy or []), member]
            found.append(
                self.suggestion(
                    server,
                    name,
                    f"called {entry['python']} times from Python; listing it lets the client "
                    "call it directly",
                    entry,
                    f"mode: proxy\nproxy: [{', '.join(proxy)}]",
                )
            )
        if total >= UNLIST_AFTER_RECORDS:
            for server, names in listed.items():
                unused = [name for name in names if name not in tools]
                if not unused:
                    continue
                keep = [name[len(server) + 1 :] for name in names if name not in unused]
                lines = f"proxy: [{', '.join(keep)}]" if keep else "mode: code"
                for name in unused:
                    found.append(
                        self.suggestion(
                            server,
                            name,
                            f"listed but never called in {total} recorded calls; it costs "
                            "context on every request",
                            {"calls": 0},
                            lines,
                        )
                    )
        return found

    def suggestion(
        self, server: str, tool: str, reason: str, counts: dict[str, Any], lines: str
    ) -> dict[str, Any]:
        source = self.gateway.config.server_sources.get(server, self.gateway.config.path)
        indented = "\n".join("    " + line for line in lines.splitlines())
        return {
            "server": server,
            "tool": tool,
            "reason": reason,
            "counts": counts,
            "file": str(source),
            "yaml": f"servers:\n  {server}:\n{indented}",
            "apply": "Edit the file, then call onetool_reload and reconnect the client.",
        }

    def summary(self) -> dict[str, Any]:
        """The status section: the top ten tools, stumbles and suggestions."""
        data = self.read()
        data["tools"] = dict(list(data["tools"].items())[:10])
        return data
