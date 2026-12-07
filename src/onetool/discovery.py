"""Search, help and the `ot` lookups, over the tool lists each server keeps in memory."""

from __future__ import annotations

import asyncio
import difflib
import json
import keyword
import math
import re
import time
from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from fastmcp.tools import Tool
from pydantic import Field

from onetool.backend import NOT_READ
from onetool.cache import return_shape, type_name
from onetool.catalog import Catalog
from onetool.config import OWN_TOOLS
from onetool.diagnostics import log_event
from onetool.names import (
    NAMESPACES,
    aliases,
    dot_callable,
    matches,
    snake,
    split,
    unprefixed,
)

if TYPE_CHECKING:
    from onetool.backend import Backend
    from onetool.gateway import Gateway

Detail = Literal["names", "signatures", "default", "full"]
DETAIL_HELP = (
    "names; signatures (one line each); default (call line, returns, description, marks); "
    "full (adds the argument schema and the server's own name)"
)


def server_overview(status: dict[str, Any], lookup_only: bool = False) -> dict[str, Any]:
    """The overview fields help shows; a server never connected and not cached has no
    tool count yet, and says so."""
    found = {key: status[key] for key in OVERVIEW if key in status}
    if "allowed" not in found and status.get("state") == "lazy":
        found["allowed"] = NOT_READ if lookup_only else "not connected yet"
    return found


def did_you_mean(suggestions: list[str]) -> str:
    """The "did you mean" clause with its trailing space, or nothing without a suggestion."""
    return f"did you mean: {', '.join(suggestions)}? " if suggestions else ""


def compact(value: Any) -> Any:
    """Drop nulls and empty containers, so help costs the reader no tokens for nothing."""
    if isinstance(value, dict):
        cleaned = {key: compact(item) for key, item in value.items()}
        return {key: item for key, item in cleaned.items() if item not in (None, [], {}, "")}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


# What the help overview shows of each server: enough to choose one and see trouble.
OVERVIEW = ("state", "mode", "description", "allowed", "last_error", "warnings", "failure")

# Optional arguments a compact hit names before it says how many more there are.
OPTIONAL_SHOWN = 3
# About how many characters a whole search reply may take; the best hits that fit are kept.
SEARCH_BUDGET = 4000


def singular(word: str) -> str:
    """issues -> issue, libraries -> library; enough for tool search, not a stemmer."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(text: str) -> list[str]:
    """Letters and digits in any script, so a query matches text in its own language."""
    return [singular(word) for word in re.findall(r"[^\W_]+", snake(text))]


# A full stop after one of these does not end a sentence.
ABBREVIATIONS = r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)"


def first_sentence(text: str | None) -> str:
    line = (text or "").strip().split("\n")[0]
    match = re.search(ABBREVIATIONS + r"[.!?](\s|$)", line)
    return line[: match.start() + 1] if match else line


def summary(tool: Tool, item: Any) -> str | None:
    """A description the user wrote (`item`, the tool's curation) is whole; a server's is
    cut to one sentence."""
    written = item is not None and item.description is not None
    return tool.description if written else first_sentence(tool.description)


def written_notes(item: Any, properties: dict[str, Any]) -> dict[str, str]:
    """The argument descriptions the user wrote, for these arguments."""
    return {
        name: argument.description
        for name, argument in (item.arguments.items() if item is not None else ())
        if argument.description and name in properties
    }


def argument_line(schema: dict[str, Any], required: bool, meaning: str | None) -> str:
    """`string, one of "a"/"b", required: What it means.` for one argument."""
    parts = [type_name(schema)]
    enum = schema.get("enum")
    if isinstance(enum, list) and 0 < len(enum) <= 8:
        parts.append("one of " + "/".join(json.dumps(value, default=str) for value in enum))
    if required:
        parts.append("required")
    elif schema.get("default") is not None:
        parts.append("default " + json.dumps(schema["default"], default=str))
    head = ", ".join(parts)
    return f"{head}: {meaning}" if meaning else head


def document(tool: Tool, context: str) -> list[str]:
    """The words search ranks a tool by: name, description, argument names and the
    server's own description."""
    return words(
        " ".join(
            [tool.name, tool.description or "", *tool.parameters.get("properties", {}), context]
        )
    )


def rank(tools: list[Tool], documents: list[list[str]], query: str) -> list[Tool]:
    """BM25 over each tool's document.

    Stand-in for a FastMCP gap: its BM25 index is private and its Search renderer cannot
    carry a call line. Upgrade check: a public search index, or a Search renderer that
    takes extra fields per hit.
    """
    if not documents:
        return []
    average = sum(map(len, documents)) / len(documents) or 1
    frequency = Counter(word for document in documents for word in set(document))
    terms = set(words(query))
    scores = []
    for tool, text in zip(tools, documents, strict=True):
        counts = Counter(text)
        score = 0.0
        for word in terms:
            if counts[word]:
                idf = math.log(
                    1 + (len(documents) - frequency[word] + 0.5) / (frequency[word] + 0.5)
                )
                tf = counts[word] * 2.5 / (counts[word] + 1.5 * (0.25 + 0.75 * len(text) / average))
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


def related(gateway: Gateway, scope: set[str]) -> set[str]:
    """The servers in scope and those whose names prefix theirs or extend them, so a tool
    name splits to the same server inside the scope as outside it."""
    return {
        other
        for other in gateway.backends
        for server in scope
        if other == server or other.startswith(server + "_") or server.startswith(other + "_")
    }


class Discovery:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        # Each listed tool's search words, by tool object: lists are kept, so a tool object
        # stands for its text. Only the last search's tools are kept.
        self.documents: dict[int, tuple[Tool, str, list[str]]] = {}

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

    async def read_all_tools(self, scope: set[str] | None = None) -> dict[str, Tool]:
        """Every enabled server's tools; reads a server only if it has never been read, and
        with `scope`, only the servers it names (see related)."""

        gateway = self.gateway
        token = gateway.catalog_scope.set(scope)
        try:
            await Catalog(gateway).list_tools()
        finally:
            gateway.catalog_scope.reset(token)
        return self.known()

    def unavailable(self) -> dict[str, str]:
        lookup_only = self.gateway.lookup_only
        return {
            name: NOT_READ if lookup_only and backend.state == "lazy" else backend.state
            for name, backend in self.gateway.backends.items()
            if backend.enabled and backend.tools is None
        }

    def call_line(self, tool: Tool) -> str:
        server = self.owner(tool.name).name
        member = unprefixed(tool.name, server)
        properties = tool.parameters.get("properties", {})
        required = [name for name in tool.parameters.get("required", []) if name in properties]
        # An argument such as `from` or `page-size` cannot be a keyword argument.
        if dot_callable(server, member) and all(
            name.isidentifier() and not keyword.iskeyword(name) for name in required
        ):
            return f"await {server}.{member}(" + ", ".join(f"{n}=..." for n in required) + ")"
        arguments = "{" + ", ".join(f'"{n}": ...' for n in required) + "}"
        return f'await call_tool("{tool.name}", {arguments})'

    def curated(self, tool: Tool) -> Any:
        """The user's `tools` entry for this tool, if any."""
        backend = self.owner(tool.name)
        member = unprefixed(tool.name, backend.name)
        return backend.curation(member)[1]

    def tool_detail(self, tool: Tool, detail: str) -> Any:
        if detail == "names":
            return tool.name
        backend = self.owner(tool.name)
        item = self.curated(tool)
        call = self.call_line(tool)
        returns = backend.returns.get(tool.name) or return_shape(tool)
        properties = tool.parameters.get("properties", {})
        required = set(tool.parameters.get("required", []))
        optional = [name for name in properties if name not in required]
        shown = optional[:OPTIONAL_SHOWN]
        more = f"+{len(optional) - len(shown)} more" if len(optional) > len(shown) else None
        brief = summary(tool, item)
        if detail == "signatures":
            head = call.rsplit("(", 1)[0]
            arguments = [n for n in properties if n in required] + [f"{n}=None" for n in shown]
            arguments += [more] if more else []
            flags = "".join(f" [{mark}]" for mark in marks(tool))
            arrow = f" -> {returns}" if returns else ""
            return f"{head}({', '.join(arguments)}){arrow}{flags}  # {brief}"
        if detail == "full":
            member = unprefixed(tool.name, backend.name)
            return compact(
                {
                    "name": tool.name,
                    "call": call,
                    "returns": returns,
                    "description": tool.description,
                    "marks": marks(tool),
                    "server": backend.name,
                    "original_name": backend.renamed.get(member),
                    "parameters": tool.parameters,
                    "output_schema": tool.output_schema,
                }
            )
        notes = written_notes(item, properties)
        if self.gateway.config.model.argument_detail == "full":
            # Every argument with its meaning; a description the user wrote wins.
            notes = {
                name: argument_line(
                    schema,
                    name in required,
                    notes.get(name) or first_sentence(schema.get("description")),
                )
                for name, schema in properties.items()
            }
            shown, more = [], None
        return compact(
            {
                "name": tool.name,
                "call": call,
                "optional": ", ".join([*shown, *([more] if more else [])]) or None,
                "arguments": notes,
                "returns": returns,
                "description": brief,
                "marks": marks(tool),
            }
        )

    def missing(self, name: str) -> str | None:
        """Why a tool of a configured server does not resolve: its state, or a rename. One
        of OneTool's own MCP tools is for the client, not for Python."""
        if name in OWN_TOOLS and name.startswith("onetool_"):
            instead = {
                "onetool_read_results": "; stored results are await results.<action>(...)",
                "onetool_manage_results": "; stored results are await results.<action>(...)",
                "onetool_get_status": "; write await ot.get_status()",
            }
            return f"{name} is an MCP tool for the client, not callable from Python" + instead.get(
                name, ""
            )
        server = self.gateway.server_of(name)
        if server is None:
            return None
        backend = self.gateway.backends[server]
        member = unprefixed(name, server)
        enable = f'onetool_manage_servers(action="enable", name="{server}")'
        if not backend.enabled:
            return f"Server {server} is disabled for this session; {enable} turns it on"
        if backend.tools is None:
            reason = f" ({backend.last_error})" if backend.last_error else ""
            return (
                f"Server {server} is {backend.state}{reason}; its tools are unknown. "
                f"Check onetool_get_status, then {enable}"
            )
        new = backend.former.get(member)
        if new is not None:
            return f"{name} is named {server}_{new} here; call it as await {server}.{new}(...)"
        return None

    def dotted(self, name: str) -> str:
        """A full tool name in the form the model writes: server.tool."""
        server = self.gateway.server_of(name)
        if server is None:
            return name
        member = unprefixed(name, server)
        return f"{server}.{member}" if dot_callable(server, member) else name

    def parameter_hint(self, tool: Tool) -> str:
        required = [n for n in tool.parameters.get("required", [])]
        return (
            f"Required: {', '.join(required) or 'none'}. "
            f'await ot.describe_tool("{self.dotted(tool.name)}") shows every argument and its type'
        )

    def kind(self, name: str) -> str:
        """The stumble kind for a tool name that does not resolve."""
        server = self.gateway.server_of(name)
        if server is not None:
            backend = self.gateway.backends[server]
            if not backend.enabled or backend.tools is None:
                return "server_unavailable"
            if unprefixed(name, server) in backend.former:
                return "renamed"
        return "unknown_tool"

    def unknown(self, name: str, tools: dict[str, Any], native: bool = False) -> str:
        """Why a tool name does not resolve, and what to write instead. `native`: the name was
        given to call_tool or call_tools, so suggestions take that `server_tool` form."""
        close = difflib.get_close_matches(name, list(tools), n=3)
        suggestions = close if native else [self.dotted(s) for s in close]
        return self.missing(name) or (
            f"Unknown tool {self.dotted(name)}; {did_you_mean(suggestions)}"
            "Find exact names with search or await ot.search(words)"
        )

    def texts(self, tools: list[Tool]) -> list[list[str]]:
        """Each tool's search words, reusing the last search's for an unchanged tool."""
        kept: dict[int, tuple[Tool, str, list[str]]] = {}
        for tool in tools:
            context = self.owner(tool.name).config.description or ""
            entry = self.documents.get(id(tool))
            if entry is None or entry[0] is not tool or entry[1] != context:
                entry = (tool, context, document(tool, context))
            kept[id(tool)] = entry
        self.documents = kept
        return [kept[id(tool)][2] for tool in tools]

    async def search(
        self, query: str, detail: str = "default", limit: int = 8, read_only: bool = False
    ) -> dict[str, Any]:
        """Find tools by task, as the search tool does; each hit has its exact call line."""
        start = time.monotonic()
        tools = list((await self.read_all_tools()).values())
        if read_only:
            tools = [tool for tool in tools if "read_only" in marks(tool)]
        hits = rank(tools, self.texts(tools), query)
        # Hit count and time only: a query can hold private words.
        log_event(
            self.gateway.logger,
            "search",
            hits=len(hits),
            count=len(tools),
            duration=time.monotonic() - start,
        )
        # The best hits that fit the budget; always at least one.
        shown: list[Any] = []
        size = 0
        for tool in hits[: max(limit, 0)]:
            entry = self.tool_detail(tool, detail)
            cost = len(json.dumps(entry, ensure_ascii=False))
            if shown and size + cost > SEARCH_BUDGET:
                break
            shown.append(entry)
            size += cost
        data: dict[str, Any] = {
            "tools": shown,
            "of": len(tools),
            "unavailable": self.unavailable(),
        }
        if len(shown) < min(len(hits), max(limit, 0)):
            data["more"] = (
                f"{len(hits) - len(shown)} more matched. Narrow with more words, "
                'read_only=true or detail="names", or look one up with help(name).'
            )
        if not hits:
            data["hint"] = "No match. Try other words, or help() for the servers."
        return cast(dict[str, Any], compact(data))

    async def help(self, query: str | None = None, detail: str = "default") -> dict[str, Any]:
        """Servers, state and rules; or one server's tools; or one tool or function in detail."""
        gateway = self.gateway
        # A CLI lookup has nothing in memory: load the saved lists, which connects nothing.
        tools = await self.read_all_tools() if gateway.lookup_only else self.known()

        def overview() -> dict[str, dict[str, Any]]:
            """Every server's overview fields; built only where help shows servers."""
            return {
                name: server_overview(gateway.reports.server_status(name), gateway.lookup_only)
                for name in gateway.backends
            }

        if not query:
            data: dict[str, Any] = {
                # Where this runs; onetool_get_status has the full connected and running view.
                "gateway": None
                if gateway.shared is None
                else {"role": "shared", "clients": len(gateway.shared.presence.clients)},
                "servers": overview(),
                "usage": gateway.call_form(),
                "rules": gateway.config.model.help_rules,
                "admin": [
                    "onetool_get_status",
                    "onetool_manage_servers",
                    "onetool_reload",
                    "onetool_read_results",
                    "onetool_manage_results",
                ],
            }
        elif query in gateway.backends:
            # Before tools: a tool whose name is also a server name is still reachable by its
            # dotted form, and the server by no other name.
            backend = gateway.backends[query]
            data = {
                **gateway.reports.server_detail(query),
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
            if backend.tools is None and gateway.lookup_only and backend.enabled:
                data["next_action"] = NOT_READ
            elif backend.tools is None and backend.enabled:
                data["next_action"] = (
                    "tools not read yet; search, or a call to the server, reads them"
                )
            elif backend.tools is None:
                data["next_action"] = f'onetool_manage_servers(action="enable", name="{query}")'
        elif query in NAMESPACES:
            # OneTool's own Python functions; the names are reserved, so no server has them.
            data = {
                "functions": [
                    name if detail == "names" else item
                    for name, item in gateway.own_functions.items()
                    if name.startswith(query + ".")
                ]
            }
        elif query in gateway.own_functions:
            data = gateway.own_functions[query]
        elif (name := self.resolve(query)) in tools:
            data = self.tool_detail(tools[name], detail)
        else:
            lowered = query.casefold()
            servers = overview()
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

    def fuzzy(self, tools: Iterable[str]) -> dict[str, str]:
        """`accept_upstream_tool_names`' {wrong name: tool} for these tools; empty when off."""
        if not self.gateway.config.model.accept_upstream_tool_names:
            return {}
        return aliases(tools, {name: b.former for name, b in self.gateway.backends.items()})

    def resolve(self, name: str) -> str:
        """`gh.get_me` and `gh_get_me` name the same tool."""
        server, dot, member = name.partition(".")
        return f"{server}_{member}" if dot and server in self.gateway.backends else name

    async def list_tools(self, pattern: str = "", detail: str = "default") -> list[Any]:
        """Tools whose name matches a `*` pattern, as `gh_*` or `gh.get_*`; a bare server
        name, as `gh`, gives that server's tools."""
        found = sorted((await self.read_all_tools()).items())
        servers = self.gateway.backends
        if pattern in servers:
            found = [
                (name, tool)
                for name, tool in found
                if (split(name, servers) or ("",))[0] == pattern
            ]
        elif pattern:
            found = [(name, tool) for name, tool in found if matches(self.resolve(pattern), name)]
        return [self.tool_detail(tool, detail) for _, tool in found]

    async def describe_tool(self, name: str) -> dict[str, Any]:
        """One tool, or one of OneTool's own functions such as ot.search, in full detail."""
        own = self.gateway.own_functions
        if name in own:
            return own[name]
        if name in (withheld := self.gateway.withheld):
            raise LookupError(withheld[name])
        if name.partition(".")[0] in NAMESPACES:
            close = difflib.get_close_matches(name, list(own), n=3)
            raise LookupError(
                f'Unknown function {name}; {did_you_mean(close)}help("ot") lists them'
            )
        resolved = self.resolve(name)
        tool = self.known().get(resolved)
        server = self.gateway.server_of(resolved)
        if tool is None and server is not None:
            # Only the owning server is read if it was not; one that cannot be read (a
            # login, a failure) is named with its state rather than called unknown.
            tool = (await self.read_all_tools(related(self.gateway, {server}))).get(resolved)
        if tool is None:
            raise LookupError(
                self.missing(resolved)
                or f"Unknown tool {name}; "
                "await ot.list_tools() or await ot.search(words) finds names"
            )
        return cast(dict[str, Any], self.tool_detail(tool, "full"))

    async def list_servers(self, pattern: str = "") -> dict[str, Any]:
        """Servers whose name matches a `*` pattern, with their state and tool counts."""
        servers = {name: self.gateway.reports.server_status(name) for name in self.gateway.backends}
        return {
            name: info for name, info in servers.items() if not pattern or matches(pattern, name)
        }

    @staticmethod
    async def empty() -> list[Any]:
        return []
