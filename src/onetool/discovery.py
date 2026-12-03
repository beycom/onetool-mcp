"""Search, help and the `ot` lookups, over the tool lists each server keeps in memory."""

from __future__ import annotations

import asyncio
import difflib
import math
import re
import time
from collections import Counter
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from fastmcp.tools import Tool
from pydantic import Field

from onetool.diagnostics import event
from onetool.names import matches, snake
from onetool.sandbox import dot_callable

if TYPE_CHECKING:
    from onetool.gateway import Backend, Gateway

Detail = Literal["names", "signatures", "default", "full"]
DETAIL_HELP = (
    "names; signatures (one line each); default (call line, returns, description, marks); "
    "full (adds the argument schema and the server's own name)"
)


def compact(value: Any) -> Any:
    """Drop nulls and empty containers, so help costs the reader no tokens for nothing."""
    if isinstance(value, dict):
        cleaned = {key: compact(item) for key, item in value.items()}
        return {key: item for key, item in cleaned.items() if item not in (None, [], {}, "")}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", snake(text))


def rank(tools: list[Tool], query: str) -> list[Tool]:
    """BM25 over name, description and argument names.

    Stand-in: FastMCP's BM25 index is private and its Search renderer cannot carry a call
    line. Upstream gap: planning [gateway]-proxied-tools evidence.md, search.
    """
    documents = [
        words(" ".join([tool.name, tool.description or "", *tool.parameters.get("properties", {})]))
        for tool in tools
    ]
    if not documents:
        return []
    average = sum(map(len, documents)) / len(documents) or 1
    frequency = Counter(word for document in documents for word in set(document))
    scores = []
    for tool, document in zip(tools, documents, strict=True):
        counts = Counter(document)
        score = 0.0
        for word in set(words(query)):
            if counts[word]:
                idf = math.log(
                    1 + (len(documents) - frequency[word] + 0.5) / (frequency[word] + 0.5)
                )
                tf = (
                    counts[word]
                    * 2.5
                    / (counts[word] + 1.5 * (0.25 + 0.75 * len(document) / average))
                )
                score += idf * tf
        if score > 0:
            scores.append((score, tool))
    scores.sort(key=lambda item: -item[0])
    return [tool for _, tool in scores]


def marks(tool: Tool) -> list[str]:
    hints = tool.annotations
    if hints is None:
        return []
    return [
        mark
        for mark, value in (
            ("read_only", hints.read_only_hint),
            ("destructive", hints.destructive_hint),
        )
        if value
    ]


def return_shape(tool: Tool) -> str:
    """What Python receives: structured content with an output schema."""
    schema = tool.output_schema
    if not schema:
        return "not declared: a dict when the tool sends structured content, otherwise text"

    def kind(item: dict[str, Any]) -> str:
        value = item.get("type")
        if value == "array":
            return kind(item.get("items") or {}) + "[]"
        return "|".join(value) if isinstance(value, list) else str(value or "any")

    properties = schema.get("properties") or {}
    if schema.get("x-fastmcp-wrap-result"):
        return f'dict: {{"result": {kind(properties.get("result", {}))}}}'
    if properties:
        keys = ", ".join(f"{key}: {kind(value)}" for key, value in properties.items())
        return f"dict: {{{keys}}}"
    return "dict: structured content with keys the schema does not declare"


class Discovery:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    # Client tools, synthesized by CodeMode beside execute.

    def search_factory(self, get_catalog: Any) -> Tool:
        async def search(
            query: Annotated[str, Field(description="What the tool should do, in words")],
            detail: Annotated[Detail, Field(description=DETAIL_HELP)] = "default",
            limit: Annotated[int, Field(ge=1, le=50)] = 8,
            read_only: Annotated[bool, Field(description="Only tools marked read-only")] = False,
        ) -> dict[str, Any]:
            """Find tools by task. Each hit carries the exact line to write in execute."""
            return self.gateway.results.fit(await self.search(query, detail, limit, read_only))

        return Tool.from_function(search, name="search")

    def help_factory(self, get_catalog: Any) -> Tool:
        async def help(
            query: Annotated[
                str | None,
                Field(description="Empty for the overview; a server name, a tool name, or words"),
            ] = None,
            detail: Annotated[Detail, Field(description=DETAIL_HELP)] = "default",
        ) -> dict[str, Any]:
            """Show servers, state and rules; or one server's tools; or one tool in detail.

            Other words list matching servers and tools. Never calls a tool or connects a server.
            """
            return self.gateway.results.fit(await self.help(query, detail))

        return Tool.from_function(help, name="help")

    # Shared by the client tools and the `ot` namespace in Python.

    def owner(self, name: str) -> Backend:
        server = self.gateway.server_of(name)
        assert server is not None
        return self.gateway.backends[server]

    def known(self) -> dict[str, Tool]:
        """Every kept tool of an enabled server. Connects nothing."""
        return {
            tool.name: tool
            for backend in self.gateway.backends.values()
            if backend.enabled
            for tool in backend.tools or ()
        }

    async def everything(self) -> dict[str, Tool]:
        """Every enabled server's tools; reads a server only if it has never been read."""
        from onetool.gateway import Catalog

        gateway = self.gateway
        token = gateway.catalog_scope.set(None)
        try:
            await Catalog(gateway).list_tools()
        finally:
            gateway.catalog_scope.reset(token)
        return self.known()

    def unavailable(self) -> dict[str, str]:
        return {
            name: backend.state
            for name, backend in self.gateway.backends.items()
            if backend.enabled and backend.tools is None
        }

    def call_line(self, tool: Tool) -> str:
        server = self.owner(tool.name).name
        member = tool.name[len(server) + 1 :]
        properties = tool.parameters.get("properties", {})
        required = [name for name in tool.parameters.get("required", []) if name in properties]
        if dot_callable(server, member):
            return f"await {server}.{member}(" + ", ".join(f"{n}=..." for n in required) + ")"
        arguments = "{" + ", ".join(f'"{n}": ...' for n in required) + "}"
        return f'await call_tool("{tool.name}", {arguments})'

    def tool_detail(self, tool: Tool, detail: str) -> Any:
        if detail == "names":
            return tool.name
        backend = self.owner(tool.name)
        call = self.call_line(tool)
        returns = return_shape(tool)
        line = (tool.description or "").strip().split("\n")[0]
        if detail == "signatures":
            properties = tool.parameters.get("properties", {})
            required = set(tool.parameters.get("required", []))
            optional = [f"{n}=None" for n in properties if n not in required]
            head = call.rsplit("(", 1)[0]
            arguments = [n for n in properties if n in required] + optional
            flags = "".join(f" [{mark}]" for mark in marks(tool))
            return f"{head}({', '.join(arguments)}) -> {returns}{flags}  # {line}"
        data: dict[str, Any] = {
            "name": tool.name,
            "call": call,
            "returns": returns,
            "description": tool.description,
            "marks": marks(tool),
        }
        if detail == "full":
            member = tool.name[len(backend.name) + 1 :]
            data["server"] = backend.name
            data["original_name"] = backend.renamed.get(member)
            data["parameters"] = tool.parameters
            data["output_schema"] = tool.output_schema
        return compact(data)

    def missing(self, name: str) -> str | None:
        """Why a tool of a configured server does not resolve: its state, or a rename."""
        server = self.gateway.server_of(name)
        if server is None:
            return None
        backend = self.gateway.backends[server]
        member = name[len(server) + 1 :]
        enable = f'onetool_servers(action="enable", name="{server}")'
        if not backend.enabled:
            return f"Server {server} is disabled for this session; {enable} turns it on"
        if backend.tools is None:
            reason = f" ({backend.last_error})" if backend.last_error else ""
            return (
                f"Server {server} is {backend.state}{reason}; its tools are unknown. "
                f"Check onetool_status, then {enable}"
            )
        new = backend.former.get(member)
        if new is not None:
            return f"{name} is now named {server}_{new}; call it as await {server}.{new}(...)"
        return None

    def kind(self, name: str) -> str:
        """The stumble kind for a tool name that does not resolve."""
        server = self.gateway.server_of(name)
        if server is not None:
            backend = self.gateway.backends[server]
            if not backend.enabled or backend.tools is None:
                return "server_unavailable"
            if name[len(server) + 1 :] in backend.former:
                return "renamed"
        return "unknown_tool"

    def unknown(self, name: str, tools: dict[str, Any]) -> str:
        """Why a tool name does not resolve, and what to write instead."""
        suggestions = difflib.get_close_matches(name, list(tools), n=3)
        return self.missing(name) or (
            f"Unknown tool {name}; exact suggestions: {suggestions}. "
            "Find exact names with search or ot.search(words)"
        )

    async def search(
        self, query: str, detail: str = "default", limit: int = 8, read_only: bool = False
    ) -> dict[str, Any]:
        start = time.monotonic()
        tools = list((await self.everything()).values())
        if read_only:
            tools = [tool for tool in tools if "read_only" in marks(tool)]
        hits = rank(tools, query)
        # Hit count and time only: a query can hold private words.
        event(
            self.gateway.logger,
            "search",
            hits=len(hits),
            count=len(tools),
            duration=time.monotonic() - start,
        )
        data: dict[str, Any] = {
            "tools": [self.tool_detail(tool, detail) for tool in hits[: max(limit, 0)]],
            "matched": len(hits),
            "of": len(tools),
            "unavailable": self.unavailable(),
        }
        if not hits:
            data["hint"] = "No match. Try other words, or help() for the servers."
        return cast(dict[str, Any], compact(data))

    async def help(self, query: str | None = None, detail: str = "default") -> dict[str, Any]:
        gateway = self.gateway
        tools = self.known()
        servers = gateway.status_snapshot()["servers"]
        if not query:
            data: dict[str, Any] = {
                "servers": servers,
                "usage": gateway.usage(),
                "rules": [
                    "return selects the answer; print is for diagnostics, captured and bounded",
                    "ot.search, ot.help, ot.tools, ot.tool_info, ot.servers and ot.status "
                    "work inside execute too",
                    "Python here is the Monty subset; onetool_status lists what is unsupported",
                    "never replay a call whose outcome is unknown",
                ],
                "admin": ["onetool_status", "onetool_servers", "onetool_reload", "onetool_results"],
            }
        elif (name := self.resolve(query)) in tools:
            data = self.tool_detail(tools[name], detail)
        elif query in servers:
            backend = gateway.backends[query]
            data = {
                "server": query,
                **servers[query],
                "configured_instructions": backend.config.instructions,
                "tools": [self.tool_detail(tool, detail) for tool in backend.tools or ()],
            }
            if backend.state == "ready":
                try:
                    resources, prompts = await asyncio.gather(
                        backend.provider.list_resources()
                        if backend.capabilities.get("resources")
                        else self.empty(),
                        backend.provider.list_prompts()
                        if backend.capabilities.get("prompts")
                        else self.empty(),
                    )
                    data["resources"] = [str(resource.uri) for resource in resources]
                    data["prompts"] = [prompt.name for prompt in prompts]
                except Exception:
                    data["capability_warning"] = "Resource/prompt metadata unavailable"
            if backend.tools is None:
                data["next_action"] = f'onetool_servers(action="enable", name="{query}")'
        else:
            lowered = query.casefold()
            close = set(difflib.get_close_matches(query, list(tools) + list(servers), n=5))
            data = {
                "servers": {
                    name: servers[name]
                    for name, info in sorted(servers.items())
                    if name in close
                    or lowered in name.casefold()
                    or lowered in (info.get("description") or "").casefold()
                },
                "tools": [
                    self.tool_detail(tool, detail)
                    for name, tool in sorted(tools.items())
                    if name in close
                    or lowered in name.casefold()
                    or lowered in (tool.description or "").casefold()
                ],
            }
        data = compact(data)
        if not data:
            data = {
                "message": "Nothing matches. Call help with no query to see the servers, "
                "or search to find tools by task."
            }
        return data

    def resolve(self, name: str) -> str:
        """`gh.get_me` and `gh_get_me` name the same tool."""
        server, dot, member = name.partition(".")
        return f"{server}_{member}" if dot and server in self.gateway.backends else name

    async def tools(self, pattern: str = "", detail: str = "default") -> list[Any]:
        """Tools whose name matches a `*` pattern, as `gh_*` or `gh.get_*`."""
        found = sorted((await self.everything()).items())
        if pattern:
            found = [(name, tool) for name, tool in found if matches(self.resolve(pattern), name)]
        return [self.tool_detail(tool, detail) for _, tool in found]

    async def tool_info(self, name: str) -> dict[str, Any]:
        tool = self.known().get(self.resolve(name))
        if tool is None:
            raise LookupError(f"Unknown tool {name}; ot.tools() or ot.search(words) finds names")
        return cast(dict[str, Any], self.tool_detail(tool, "full"))

    async def servers(self, pattern: str = "") -> dict[str, Any]:
        servers = self.gateway.status_snapshot()["servers"]
        return {
            name: info for name, info in servers.items() if not pattern or matches(pattern, name)
        }

    @staticmethod
    async def empty() -> list[Any]:
        return []
