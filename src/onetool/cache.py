"""A small cache of each server's tool list, so a start needs no server (fast_start).

It holds the least that listing and search need, as the server sent it: never anything from
the config, results, secrets or logins. The config's naming, allow, proxy and listing rules
run on it at every start. Several gateway processes may share one config folder: each write
is atomic, and an unreadable or unknown-format file is ignored.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.tools import Tool
from mcp.types import ToolAnnotations

if TYPE_CHECKING:
    from onetool.config import HttpServer, StdioServer

FORMAT = 1


def fingerprint(server: StdioServer | HttpServer) -> str:
    """What starts the server, from the unresolved config: never env or header values."""
    parts = {
        "transport": server.transport,
        "command": getattr(server, "command", None),
        "args": getattr(server, "args", None),
        "url": getattr(server, "url", None),
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def entry(tool: Tool, returns: str) -> dict[str, Any]:
    hints = tool.annotations
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.parameters,
        "read_only": bool(hints and hints.read_only_hint),
        "destructive": bool(hints and hints.destructive_hint),
        "tags": sorted(tool.tags),
        "returns": returns,
    }


def tool(item: dict[str, Any]) -> Tool:
    read_only, destructive = bool(item.get("read_only")), bool(item.get("destructive"))
    return Tool(
        name=item["name"],
        description=item.get("description"),
        parameters=item.get("parameters") or {"type": "object"},
        annotations=ToolAnnotations(
            read_only_hint=read_only or None, destructive_hint=destructive or None
        )
        if read_only or destructive
        else None,
        tags=set(item.get("tags") or ()),
    )


class ToolCache:
    def __init__(self, folder: Path, server: str):
        self.path = folder / "runtime" / "cache" / "tools" / f"{server}.json"

    def load(self, print_: str) -> dict[str, Any] | None:
        """The cached list if it was written for this definition, else None."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            return None
        if data.get("fingerprint") != print_ or not isinstance(data.get("tools"), list):
            return None
        return data

    def save(
        self, print_: str, name: str | None, version: str | None, tools: list[dict[str, Any]]
    ) -> None:
        """Replace the file atomically, owner-only. A failed write leaves the old file."""
        data = {
            "format": FORMAT,
            "fingerprint": print_,
            "server_name": name,
            "server_version": version,
            "saved": time.time(),
            "tools": tools,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".tools-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    if hasattr(os, "fchmod"):
                        os.fchmod(stream.fileno(), 0o600)
                    json.dump(data, stream, ensure_ascii=False)
                os.replace(temporary, self.path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass  # The cache is an optimisation; the next start reads the server instead.
