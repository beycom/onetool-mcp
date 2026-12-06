"""A small cache of each server's tool list, so a start needs no server (fast_start).

It also keeps the server's prompts, resources and resource templates, so listing them never
starts a server. It holds the least that listing and search need, as the server sent it:
never anything from the config, results, secrets or logins. The config's rename_tools,
filter, proxy_tools and listing rules run on it at every start. Several gateway processes
may share one config folder: each write is atomic, and an unreadable or unknown-format file
is ignored.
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

FORMAT = 4  # 3: return shapes name anyOf types; 4: none when a tool declares none
# Listings kept beside the tools: the server's own MCP entries, None until first read.
LISTINGS = ("prompts", "resources", "resource_templates")


def fingerprint(server: StdioServer | HttpServer) -> str:
    """What starts the server, from the unresolved config: never env or header values."""
    parts = {
        "transport": server.transport,
        "command": getattr(server, "command", None),
        "args": getattr(server, "args", None),
        "url": getattr(server, "url", None),
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def entry(tool: Tool, returns: str | None) -> dict[str, Any]:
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
    def __init__(self, runtime: Path, server: str):
        self.path = runtime / "cache" / "tools" / f"{server}.json"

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

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    def save(
        self,
        print_: str,
        name: str | None,
        version: str | None,
        tools: list[dict[str, Any]],
        listings: dict[str, list[dict[str, Any]] | None],
        capabilities: dict[str, bool],
    ) -> None:
        """Replace the file atomically, owner-only. A failed write leaves the old file."""
        self.write(
            {
                "format": FORMAT,
                "fingerprint": print_,
                "server_name": name,
                "server_version": version,
                "saved": time.time(),
                "capabilities": capabilities,
                "tools": tools,
                **{kind: listings.get(kind) for kind in LISTINGS},
            }
        )

    def update(self, print_: str, kind: str, entries: list[dict[str, Any]]) -> None:
        """Replace one listing in a file already written for this definition."""
        data = self.load(print_)
        if data is not None:
            self.write({**data, kind: entries})

    def write(self, data: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".tools-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False)
                os.replace(temporary, self.path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass  # The cache is an optimisation; the next start reads the server instead.


def type_name(schema: dict[str, Any]) -> str:
    """An argument's type in a few characters, as FastMCP's search renders it: `string`,
    `string[]`, `integer?` for a nullable one, `any`."""
    kind = schema.get("type")
    if kind == "array":
        return type_name(schema.get("items") or {}) + "[]"
    if isinstance(kind, str):
        return kind
    if isinstance(kind, list):
        return "|".join(map(str, kind))
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        names = list(dict.fromkeys(type_name(option) for option in options))
        present = [name for name in names if name != "null"]
        return "|".join(present) + "?" if len(present) < len(names) else "|".join(names)
    return "object" if "$ref" in schema or "properties" in schema else "any"


def return_shape(tool: Tool) -> str | None:
    """What Python receives: structured content with an output schema. None when the tool
    declares nothing; help states that default once, not every hit."""
    schema = tool.output_schema
    if not schema:
        return None
    properties = schema.get("properties") or {}
    if schema.get("x-fastmcp-wrap-result"):
        return type_name(properties.get("result", {}))  # Python receives the value itself.
    if properties:
        keys = ", ".join(f"{key}: {type_name(value)}" for key, value in properties.items())
        return f"dict: {{{keys}}}"
    return "dict: structured content with keys the schema does not declare"
