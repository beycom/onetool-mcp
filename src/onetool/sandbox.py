"""One public Monty provider for exact tool calls, bounded prints and batches.

Stand-in for a FastMCP gap: its MontySandboxProvider takes no print callback, so OneTool
runs Monty through public AsyncMonty sessions with its own capture. Monty has no
asyncio.gather(return_exceptions=True), so call_tools gives per-item outcomes. Upgrade
check: a provider print-callback option, and per-item outcomes in Monty's gather.
"""

from __future__ import annotations

import ast
import asyncio
import difflib
import inspect
import json
import keyword
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import yaml
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic_monty import (
    AsyncMonty,
    AsyncMontySession,
    ClassInstance,
    MontyRuntimeError,
    MontySyntaxError,
    ResourceLimits,
)

from onetool import images
from onetool.backend import UnknownOutcome, failure_category
from onetool.catalog import Catalog
from onetool.discovery import did_you_mean, related
from onetool.helpers import Feeds, HelperFile, available, matching, read
from onetool.helpers import folder as helper_folder
from onetool.helpers import load as load_helpers
from onetool.helpers import loads as helper_loads
from onetool.llm import NOT_CONFIGURED
from onetool.names import UTILS, dot_callable, refused_by, split
from onetool.preflight import (
    add_awaits,
    argument_order,
    async_functions,
    bound_names,
    call_form,
    misuses,
    positional_rule,
    prepare,
    references,
)
from onetool.results import ACTIONS, safe_value
from onetool.serving import NOTICE, PRINTED
from onetool.session import HOST_CALL_LIMIT, PythonSession, hold

if TYPE_CHECKING:
    from onetool.gateway import Gateway

FORMATS = frozenset({"json", "json-indent", "yaml", "yaml-block", "text"})

EXECUTE_DESCRIPTION = (
    "Run Python that calls the configured MCP servers' tools. `__ot` in the user's message "
    "means do it in one execute: send complete code unchanged; for a named tool with a request, "
    "call that tool with arguments from the request and search for no others; if it is missing, "
    "say so and call nothing else. Several `__ot` run in order, one execute each, stopping at "
    "the first failure. For a server named `foo`, write "
    "`await foo.<tool>(arg=value)`: the server name, a dot, then the tool name; arguments by "
    "keyword, or by position in the order search shows. `await call_tool(name, arguments)` "
    "takes an exact name, which is also how to choose tools from data; a tool itself is "
    "reached only by calling it. `await call_tools([...])` runs a batch. One `search` call "
    "first gives "
    "each tool's exact call line and what it returns; `ot.search`, `ot.help`, `ot.list_tools` and "
    "`ot.describe_tool` do the same inside this code. `return` selects the answer, so loop, "
    "join and filter here and return only what is needed; `print` is for diagnostics. "
    "Names persist in a session: pass the `session` name the first result gives. "
    "To look at unfamiliar data first, "
    "cap every piece you return, as in `text[:300]`: one row can be tens of kilobytes. "
    "This is Monty, a Python subset: no "
    "files, environment, network, subprocesses or third-party packages, and no `io` (csv reads "
    "a list of lines); no subclassing of built-in types, super(), method decorators, yield or "
    "del."
)


@dataclass(frozen=True)
class Unsupported:
    """One Python feature Monty lacks: a snippet that proves it, and what to write instead."""

    snippet: str
    instead: str
    marker: str | None = None  # Text in Monty's error that identifies this feature.


# Measured with pydantic-monty 1.7 through the gateway. tests/test_guidance.py runs every
# snippet and import, so this table, onetool_get_status, docs/learn/python.md and the generated
# skills/ot/reference.md stay in step with the installed Monty.
UNSUPPORTED = {
    "subclassing built-in types": Unsupported(
        "class MyError(Exception): pass",
        "Subclass only your own classes. To fail, raise a built-in such as ValueError('message').",
        "does not support subclassing",
    ),
    "super()": Unsupported(
        "class A:\n    def f(self): return 1\n"
        "class B(A):\n    def f(self): return super().f()\nreturn B().f()",
        "Call the base method directly: Base.method(self, ...).",
        "name 'super' is not defined",
    ),
    "method decorators": Unsupported(
        "class A:\n    @staticmethod\n    def f(): return 1\nreturn A.f()",
        "Use a plain method, or a module-level function.",
        "method decorators",
    ),
    "yield": Unsupported(
        "def g():\n    yield 1\nreturn list(g())",
        "Build and return a list instead of a generator.",
        "yield",
    ),
    "del": Unsupported(
        'd = {"a": 1}\ndel d["a"]\nreturn d',
        "Rebuild the value without the item, or use dict.pop() or list.pop().",
        "'del' statement",
    ),
    "dir": Unsupported("return dir([])", "Name the attributes you need."),
    "collections.OrderedDict": Unsupported(
        "from collections import OrderedDict\nreturn 1", "Use a plain dict; it keeps order."
    ),
    "files": Unsupported(
        'return open("/etc/hosts").read()',
        "Call an upstream tool that reads files, or use your own shell.",
    ),
    "environment variables": Unsupported(
        'import os\nreturn os.environ.get("HOME")',
        "Not available; pass the value in as a literal.",
    ),
}
# The modules onetool_get_status probes. MODULES import in Monty; the rest of PROBED do not.
MODULES = (
    "json re datetime math statistics collections itertools functools dataclasses typing "
    "random time base64 hashlib csv bisect copy decimal unicodedata asyncio"
).split()
PROBED = (
    MODULES
    + (
        "difflib textwrap html urllib.parse uuid operator string zoneinfo heapq enum fractions io"
    ).split()
)
# Positional arguments of each `results.<action>(...)` call inside Python.
RESULT_ARGUMENTS = {
    "write": ("value",),
    "append": ("handle", "value"),
    "query": ("handle", "expression"),
    "grep": ("handle", "pattern"),
    "slice": ("handle", "select"),
}


def advice(message: str, servers: set[str] | frozenset[str] = frozenset()) -> str:
    """One corrective sentence for a Monty error that has a known fix, else ''."""

    missing = re.search(r"NameError: name '(\w+)' is not defined", message)
    if missing and (form := call_form(missing.group(1), set(servers))):
        return form[0]
    for feature in UNSUPPORTED.values():
        if feature.marker and feature.marker in message:
            return feature.instead
    if "does not yet support" in message:
        return "Monty supports a subset of Python; docs/learn/python.md lists what works."
    if "ModuleNotFoundError" in message:
        return (
            "Modules that import: " + ", ".join(MODULES) + ". Third-party packages, files, "
            "network and subprocesses are never available."
        )
    if "ImportError" in message:
        return "Monty implements only part of this module; use what onetool_get_status reports."
    if HOST_CALL_LIMIT in message:
        return (
            "The run stopped at its limit on tool and helper calls. A name that is not "
            "defined counts each time it is looked up, even inside try/except."
        )
    if "KeyError: value" in message or "KeyError: 'value'" in message:
        return (
            "If this came from a tool whose Returns reads `value` (object), the call returns "
            "the dict itself; there is no `value` key."
        )
    return ""


@dataclass
class Presentation:
    cap: int
    chunks: list[str] = field(default_factory=list)
    # Session notices, as (kind, text): content of their own, ahead of print output.
    notices: list[tuple[str, str]] = field(default_factory=list)
    used: int = 0
    truncated: bool = False
    format: str = "json"
    value: Any = None
    # Tool calls sent upstream, so a timeout can say whether any outcome is unknown.
    dispatched: int = 0

    def capture(self, stream: str, text: str) -> None:
        if stream in {"notice", "requested"}:
            self.notices.append((stream, text))
            return
        raw = text.encode("utf-8", errors="replace")
        room = max(0, self.cap - self.used - 40)
        piece = raw[:room].decode("utf-8", errors="ignore")
        self.used += len(piece.encode())
        if piece:
            self.chunks.append(piece)
        self.truncated |= len(raw) > room

    def printed(self) -> str:
        return "".join(text for _, text in self.notices) + self.output()

    def output(self) -> str:
        notice = "[Printed output truncated]\n" if self.truncated else ""
        return notice + "".join(self.chunks)


class CallBudgetExceeded(ToolError):
    """No further tool invocation was dispatched."""

    category = "sandbox_limit"


# A namespace and member name to the callable for the current execution, or None.
Resolver = Callable[[str, str], Callable[..., Any] | None]


class Dispatch(ClassInstance):
    """A sandbox namespace whose methods resolve against the current execution.

    A persistent Monty session keeps the first object bound to a name, so a namespace must
    not close over one execution's state. Overriding call_method is Monty's public
    extension point; the current execution's resolver comes from a ContextVar, which host
    callbacks inherit.
    """

    def __init__(self, name: str, resolve: ContextVar[Resolver | None]):
        super().__init__(name, allowed_methods="all")
        self.resolve = resolve

    def call_method(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        resolve = self.resolve.get()
        method = resolve(self.value, name) if resolve is not None else None
        if method is None:
            raise AttributeError(f"{self.value!r} has no attribute {name!r}")
        return method(*args, **kwargs)


def scope_catalog(gateway: Gateway, tree: ast.AST, bound: set[str]) -> bool:
    """Whether the code names a tool or a server, so the catalog must be read for preflight.

    When every tool it names is known, the catalog is scoped to the servers it names, so a
    call to one server does not wait for every other server's catalog. Any computed or
    unknown name needs the full catalog, for dispatch and for suggestions.
    """
    configured = set(gateway.backends)
    found = references(tree, configured, bound)
    # Misspelled call forms name the tool they meant; a misused lookup names none.
    misused = [item["tool"] for item in misuses(tree, configured, bound)]
    named = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id in gateway.backends
    }
    if not (found or named or misused):
        return False
    servers = [gateway.server_of(name) if name else None for _, name, _ in found]
    if all(servers):
        scope = {server for server in servers if server} | named
        scope |= {server for tool in misused if tool and (server := gateway.server_of(tool))}
        gateway.catalog_scope.set(related(gateway, scope))
    return True


def error_message(
    gateway: Gateway, exc: Exception, tree: ast.AST | None, tools: dict[str, Any]
) -> str:
    """A failed execution's message, with advice and exact-name suggestions where they fit."""
    message = exc.display() if isinstance(exc, MontyRuntimeError | MontySyntaxError) else str(exc)
    fix = advice(message, set(gateway.backends))
    if fix:
        return message + "\n" + fix
    if not (
        isinstance(exc, MontyRuntimeError)
        and isinstance(exc.exception(), NameError | AttributeError)
    ):
        return message
    # Tool advice only when the missing name is a server or one of its members;
    # any other NameError or AttributeError keeps Python's own message.
    requested = ""
    server = ""
    for node in ast.walk(tree) if tree else ():
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            name = node.func.value.id
            if isinstance(exc.exception(), NameError) and difflib.get_close_matches(
                name, list(gateway.backends), n=1, cutoff=0.75
            ):
                requested = name
            elif name in gateway.backends and f"'{name}' has no" in message:
                requested, server = name + "_" + node.func.attr, name
    undefined = re.search(r"name '(\w+)' is not defined", message)
    if not requested and undefined and gateway.backends:
        # `gamma.echo()` with no server gamma: name the servers there are.
        name = undefined.group(1)
        if any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == name
            for node in (ast.walk(tree) if tree else ())
        ):
            servers = ", ".join(gateway.backends)
            message += f"\n{name} is not a configured server; configured servers: {servers}"
    if requested:
        candidates = list(gateway.backends) if not server else list(tools)
        suggestions = [
            gateway.discovery.dotted(item)
            for item in difflib.get_close_matches(requested, candidates, n=3)
        ]
        message += (
            "\nExact suggestions: " + ", ".join(suggestions)
            if suggestions
            else "\nNo close exact names. Use help or search."
        )
    return message


# Sessions without a worker kept only to report why they were reset.
NOTICES = 256

# How Monty shows a host call the code never awaited, as a value (pydantic/monty#172).
FUTURE = re.compile(r"<coroutine external_future\(\d+\)>")
# Monty returns a coroutine of the code's own async function as its repr.
COROUTINE = re.compile(r"<coroutine object ([\w.]+)>")


def held(value: Any) -> tuple[bool, set[str]]:
    """Whether a returned value holds a host call (a future), and the names of the code's own
    coroutines it holds. One pass, with a stack rather than recursion or a list of strings."""
    coroutines: set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "<coroutine " not in item:  # Both patterns start so; most strings stop here.
                continue
            if FUTURE.search(item):
                return True, coroutines
            if match := COROUTINE.fullmatch(item):
                coroutines.add(match.group(1))
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
    return False, coroutines


def unawaited(result: Any, calls: list[str], state: Presentation) -> Any:
    """Report host calls still running when the code ended: started without `await`, or left
    by an awaited `asyncio.gather` when another of its calls failed. Each may have run, so
    its outcome is unknown; nothing awaits or repeats it. A returned value that holds one
    was not awaited, and is no result.

    Stand-in until Monty reports unawaited futures itself (pydantic/monty#172, #821).
    """
    named = ", ".join(
        f"{name} ({count} times)" if count > 1 else name for name, count in Counter(calls).items()
    )
    # A held host call wins over a coroutine, as it may have run.
    future, coroutines = (False, set()) if isinstance(result, ToolResult) else held(result)
    if future:
        state.value = None
        return ToolResult(
            content=(
                f"The returned value holds a call made without `await` ({named or 'a host call'}); "
                "nothing it would return is shown. It may have run, so its outcome is unknown: "
                "check before running it again, with `await`."
            ),
            is_error=True,
        )
    if coroutines:
        # A coroutine runs only when awaited, so this one never ran: nothing to check.
        state.value = None
        return ToolResult(
            content=(
                f"The returned value holds {', '.join(sorted(coroutines))}(...) called "
                "without `await`, so it never ran. Write `await` before the call."
            ),
            is_error=True,
        )
    if calls:
        one = len(calls) == 1
        state.capture(
            "notice",
            f"[Unfinished: {named}. The code ended before "
            + (
                "this call finished, so OneTool stopped it; it may have run, and its outcome "
                "is unknown. Check before running it again. If it was called without `await`, "
                "add `await`.]\n"
                if one
                else "these calls finished, so OneTool stopped them; each may have run, and "
                "its outcome is unknown. Check before running one again. If one was called "
                "without `await`, add `await`.]\n"
            ),
        )
    if isinstance(result, list) and not result:
        return ToolResult(content="[]")
    return result


class Execution:
    """One execution's state: its tools, call count, pending host calls and presentation.

    Every host function Python can reach runs through `guarded`: after the execution ends
    it refuses to start, and while it runs it is cancelled when the execution settles.
    """

    def __init__(self, gateway: Gateway, state: Presentation):
        self.gateway = gateway
        self.state = state
        self.limit = gateway.config.model.execution.max_tool_calls
        self.tools: dict[str, Any] = {}
        self.aliases: dict[str, str] = {}  # accept_upstream_tool_names: {wrong name: tool}
        self.catalog_loaded = False
        self.catalog_lock = asyncio.Lock()
        self.pending: dict[asyncio.Task[Any], str] = {}
        # Calls still running when the code ended: started without `await`.
        self.unawaited: list[str] = []
        self.finished = False
        self.count = 0
        self.llm_count = 0
        self.upstream: Callable[..., Any] | None = None
        self.call = self.guarded(self.call_tool)

    async def ensure_catalog(self) -> None:
        # Stand-in for a FastMCP gap: CodeMode's call_tool lists the whole catalog before
        # every call, to find the tool by name. An execution reads the catalog once here,
        # and call_tool hands CodeMode the one tool it is about to call (gateway.dispatching).
        # Upgrade check: CodeMode resolving a known tool name through get_tool, or a
        # catalog snapshot per execution.
        async with self.catalog_lock:
            if not self.catalog_loaded:
                tools = await Catalog(self.gateway).list_tools()
                self.tools.update({tool.name: tool for tool in tools})
                self.aliases = self.gateway.discovery.fuzzy(self.tools)
                self.catalog_loaded = True

    async def load_server(self, server: str) -> None:
        """Add one server to a catalog this execution scoped to other servers. The scope is
        this execution's own set (scope_catalog), widened in place so the upstream call,
        which reads the catalog through it, finds the tool too. Code that named no server
        read no catalog; then every server's is read, as call_tool does."""
        await self.ensure_catalog()
        async with self.catalog_lock:
            scope = self.gateway.catalog_scope.get()
            if scope is None or server in scope:
                return  # Already read, or every server was.
            scope.update(related(self.gateway, {server}))
            tools = await Catalog(self.gateway).list_tools()
            self.tools.update({tool.name: tool for tool in tools})
            self.aliases = self.gateway.discovery.fuzzy(self.tools)

    def later(self, server: str, member: str) -> Callable[..., Coroutine[Any, Any, Any]]:
        """A dot call to a server whose catalog this execution has not read yet."""

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            await self.load_server(server)
            method = self.namespaces().get(server, {}).get(member)
            if method is None:
                why = self.gateway.discovery.missing(f"{server}_{member}")
                raise ToolError(why or f"{server!r} has no attribute {member!r}")
            return await method(*args, **kwargs)

        return invoke

    def guarded(
        self, function: Callable[..., Coroutine[Any, Any, Any]], label: str | None = None
    ) -> Callable[..., Coroutine[Any, Any, Any]]:
        """`label` names the call in a report; a tool call is named by its tool."""

        def invoke(*args: Any, **kwargs: Any) -> Coroutine[Any, Any, Any]:
            name = label or (
                self.gateway.discovery.dotted(args[0])
                if args and isinstance(args[0], str)
                else "call_tool"
            )
            # Called here, so a wrong argument count fails at the call, as Python reports it.
            return self.track(function(*args, **kwargs), name)

        return invoke

    async def track(self, call: Coroutine[Any, Any, Any], label: str) -> Any:
        if self.finished:
            call.close()
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        self.pending[task] = label
        try:
            return await call
        finally:
            self.pending.pop(task, None)

    async def settle(self) -> None:
        """End the execution: cancel host calls still running and wait for them.

        Monty starts a host call as its own task whether or not the code awaits it, and
        returns while one the code never awaited still runs (pydantic/monty#821), except in
        code that imports asyncio, where it waits for that call to finish. An awaited
        `asyncio.gather` whose call failed also leaves its other calls running. Either way,
        each still running is reported as unfinished, with an unknown outcome.
        """
        self.finished = True
        self.unawaited = list(self.pending.values())
        tasks = tuple(self.pending)
        for task in tasks:
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Call a tool by its exact name, as `alpha_add`, with a dict of arguments."""
        gateway = self.gateway
        try:
            if (
                not isinstance(name, str)
                or not isinstance(arguments, dict)
                or not all(isinstance(key, str) for key in arguments)
            ):
                raise ToolError("call_tool needs an exact name and string-keyed argument mapping")
            await self.ensure_catalog()
            if name not in self.tools and (server := gateway.server_of(name)) is not None:
                await self.load_server(server)  # A helper's server, out of this code's scope.
            tools = self.tools
            if name not in tools and name in self.aliases:
                name = self.renamed(name)
            if name not in tools:
                gateway.usage.stumble(gateway.discovery.kind(name), name)
                # Dot calls arrive resolved, so this name was given to call_tool or
                # call_tools: suggest the server_tool names they take.
                raise ToolError(gateway.discovery.unknown(name, tools, native=True))
            if gateway.listing.code_blocked(name):
                gateway.usage.stumble("code_false", name)
                raise ToolError(
                    f"{name} has code: false, so Python cannot call it; call the listed "
                    f"tool {name} directly from the client"
                )
            schema = tools[name].parameters
            properties = schema.get("properties", {})
            # Open/free-form schemas belong to the upstream validator (G003).
            unknown = (
                set(arguments) - properties.keys()
                if "properties" in schema and schema.get("additionalProperties") is False
                else set()
            )
            if unknown:
                gateway.usage.stumble("unknown_parameter", name)
                suggestions = difflib.get_close_matches(sorted(unknown)[0], list(properties), n=3)
                raise ToolError(
                    f"Unknown parameter {', '.join(sorted(unknown))} for "
                    f"{gateway.discovery.dotted(name)}; {did_you_mean(suggestions)}"
                    + gateway.discovery.parameter_hint(tools[name])
                )
            if self.count >= self.limit:
                raise CallBudgetExceeded(
                    f"Tool call limit of {self.limit} reached; this call was "
                    "not dispatched. Split the work across executions, or raise "
                    "execution.max_tool_calls in the config."
                )
            # Each image_ref marker becomes the image's data here, on the host, so it never
            # enters the sandbox; a marker whose image is gone stops the call unsent.
            arguments = await images.with_images(gateway, arguments)
            self.count += 1
            self.state.dispatched += 1
            assert self.upstream is not None
            path = gateway.call_path.set("python")
            dispatching = gateway.dispatching.set(tools[name])
            try:
                value = await self.upstream(name, arguments)
            finally:
                gateway.dispatching.reset(dispatching)
                gateway.call_path.reset(path)
            # Stand-in: CodeMode's call_tool returns structured content as is, so a wrapped
            # scalar, string or list would arrive as {"result": value}. FastMCP's Client
            # unwraps it for .data (client/mixins/tools.py); this follows its schema rule.
            # Its other trigger, the result's _meta.fastmcp.wrap_result, is set only beside
            # this schema marker (tools/base.py) and is not visible through CodeMode.
            schema = tools[name].output_schema or {}
            if schema.get("x-fastmcp-wrap-result") and isinstance(value, dict):
                return value.get("result")
            return value
        except Exception as exc:
            if not gateway.failure_context.get():
                gateway.note_failure(exc, fallback=failure_category(name, gateway.backends))
            raise

    def renamed(self, name: str) -> str:
        """`accept_upstream_tool_names`: the one tool a wrong name means, counted as a
        stumble and named in a notice so the next call is written right."""
        discovery, target = self.gateway.discovery, self.aliases[name]
        self.gateway.usage.stumble(discovery.kind(name), name)
        self.state.capture(
            "notice",
            f"[{discovery.dotted(name)} ran as {discovery.dotted(target)}; "
            f"write {discovery.call_line(self.tools[target])}]\n",
        )
        return target

    def checkable(self) -> dict[str, Any]:
        """The tools preflight checks calls against: an accepted upstream name is checked as
        the tool it means, arguments included."""
        return {**self.tools, **{alias: self.tools[tool] for alias, tool in self.aliases.items()}}

    def counted(self, function: Callable[..., Any], *, llm: bool = False) -> Callable[..., Any]:
        """An ot_util function: each call counts toward execution.max_tool_calls, and an
        ot_util.llm call toward llm.max_calls too."""

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            config = self.gateway.config.model.llm
            if self.count >= self.limit:
                raise CallBudgetExceeded(
                    f"Tool call limit of {self.limit} reached; this ot_util call was not run. "
                    "Split the work across executions, or raise execution.max_tool_calls."
                )
            if llm and config is not None and self.llm_count >= config.max_calls:
                raise ToolError(
                    f"llm.max_calls ({config.max_calls}) reached; this ot_util.llm call was not "
                    "sent. Put more in one call, or raise llm.max_calls."
                )
            self.count += 1
            self.llm_count += llm
            self.state.dispatched += 1
            return await function(*args, **kwargs)

        return invoke

    def positional(self, name: str) -> Callable[..., Any]:
        """A dot call: positional arguments follow the call line, required then optional."""

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            if args:
                order = argument_order(self.tools[self.aliases.get(name, name)].parameters)
                taken = order[: len(args)]
                if len(args) > len(order) or set(taken) & kwargs.keys():
                    self.gateway.usage.stumble("argument_order", name)
                    raise ToolError(
                        f"{self.gateway.discovery.dotted(name)} {positional_rule(order)}"
                    )
                kwargs = {**dict(zip(taken, args, strict=True)), **kwargs}
            return await self.call(name, kwargs)

        return invoke

    def namespaces(self) -> dict[str, dict[str, Any]]:
        """Each server's dot-callable tools, by server and member name."""
        found: dict[str, dict[str, Any]] = {}
        for name in self.tools:
            owner = split(name, self.gateway.backends)
            assert owner is not None  # Every listed tool belongs to a configured server.
            server, member = owner
            if dot_callable(server, member):
                found.setdefault(server, {})[member] = self.positional(name)
        for alias in self.aliases:
            owner = split(alias, self.gateway.backends)
            assert owner is not None
            server, member = owner
            if dot_callable(server, member):
                found.setdefault(server, {}).setdefault(member, self.positional(alias))
        return found

    def set_format(self, value: str) -> None:
        """How the answer is rendered: json, json-indent, yaml, yaml-block or text."""
        if self.finished:
            raise asyncio.CancelledError
        if not isinstance(value, str) or value not in FORMATS:
            raise ToolError("Unknown format; use " + ", ".join(sorted(FORMATS)))
        self.state.format = value

    async def call_tools(self, calls: list[Any], *, concurrency: int = 4) -> list[dict[str, Any]]:
        """Run (name, arguments) pairs in bounded batches; each item comes back in order with
        index, tool, status and value or error."""
        gateway = self.gateway
        if (
            type(concurrency) is not int
            or not 1 <= concurrency <= 16
            or not isinstance(calls, list)
        ):
            raise ToolError("calls must be a list; concurrency must be an integer from 1 to 16")
        parsed = []
        for item in calls:
            if (
                isinstance(item, dict)
                and len(item) == 2
                and set(item) <= {"tool", "name", "arguments"}
                and "arguments" in item
            ):
                name, arguments = item.get("tool", item.get("name")), item["arguments"]
            elif isinstance(item, list | tuple) and len(item) == 2:
                name, arguments = item
            else:
                gateway.usage.stumble("batch_shape")
                raise ToolError(
                    'Each call is {"tool": name, "arguments": {...}} or (name, arguments)'
                )
            if (
                not isinstance(name, str)
                or not isinstance(arguments, dict)
                or not all(isinstance(k, str) for k in arguments)
            ):
                raise ToolError("Each call needs a tool name and an argument mapping")
            parsed.append((name, arguments))
        if parsed:
            await self.ensure_catalog()
        outcomes = [
            dict(index=i, tool=n, status="cancelled", error="Not dispatched")
            for i, (n, _) in enumerate(parsed)
        ]
        cursor = 0
        skipped = f"not dispatched: execution.max_tool_calls ({self.limit}) reached"

        async def run_call_worker() -> None:
            nonlocal cursor
            while cursor < len(parsed):
                i = cursor
                cursor += 1
                name, arguments = parsed[i]
                if self.count >= self.limit:
                    outcomes[i]["error"] = skipped
                    continue
                try:
                    value = await self.call(name, arguments)
                    outcomes[i] = dict(index=i, tool=name, status="ok", value=value)
                except CallBudgetExceeded:
                    outcomes[i]["error"] = skipped
                    continue
                except asyncio.CancelledError:
                    outcomes[i] = dict(
                        index=i,
                        tool=name,
                        status="unknown",
                        error="Interrupted; outcome unknown. Do not replay.",
                    )
                    raise
                except Exception as exc:
                    cause: BaseException | None = exc
                    unknown = False
                    while cause is not None:
                        unknown |= isinstance(cause, UnknownOutcome)
                        cause = cause.__cause__
                    outcomes[i] = dict(
                        index=i,
                        tool=name,
                        status="unknown" if unknown else "error",
                        error=gateway.protection.redact(str(exc)),
                    )

        tasks = [
            asyncio.create_task(run_call_worker()) for _ in range(min(concurrency, len(parsed)))
        ]
        try:
            deadline = gateway.deadline.get()
            await asyncio.wait(
                tasks, timeout=max(0, deadline - time.monotonic() - 0.03) if deadline else None
            ) if tasks else None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)
        return outcomes

    def result_action(self, action: str) -> Callable[..., Any]:
        """`results.<action>`: the handle and its arguments by position or keyword."""

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            names = RESULT_ARGUMENTS.get(action, ("handle",))
            if len(args) > len(names) or any(key in kwargs for key in names[: len(args)]):
                raise ToolError(
                    f"results.{action} takes "
                    + ", ".join(names)
                    + " in that order, or as keywords; each once"
                )
            arguments = {**dict(zip(names, args, strict=False)), **kwargs}
            return await self.gateway.results.action(action, **arguments)

        return self.guarded(invoke, f"results.{action}")

    @staticmethod
    def lookup(function: Callable[..., Any]) -> Callable[..., Any]:
        """An `ot.<name>` lookup; a bad argument is the caller's ToolError."""

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            try:
                return await function(*args, **kwargs)
            except (TypeError, LookupError) as exc:
                raise ToolError(str(exc)) from None

        return invoke


def lookups(gateway: Gateway) -> dict[str, Callable[..., Any]]:
    """The `ot.<name>` functions; their signatures and docstrings are what help shows."""
    discovery = gateway.discovery

    async def get_status(detail: str = "summary") -> dict[str, Any]:
        """The gateway status: "summary" by default, or "full"; connects to no server."""
        if detail not in {"summary", "full"}:
            raise ValueError('detail must be "summary" or "full"')
        return await gateway.reports.status_report(detail=detail)

    async def get_usage(period: str = "all", tool: str = "") -> dict[str, Any]:
        """Usage counts per tool, call-form stumbles and suggested config changes."""
        return await gateway.usage.read(period, discovery.resolve(tool) if tool else "")

    async def parse_value(value: Any) -> Any:
        """Python data from JSON text, JSON lines or an MCP content envelope; anything else
        unchanged. Never raises, and is not a tool call."""
        return parse(value)

    return {
        "parse": parse_value,
        "search": discovery.search,
        "help": discovery.help,
        "list_tools": discovery.list_tools,
        "describe_tool": discovery.describe_tool,
        "list_servers": discovery.list_servers,
        "get_status": get_status,
        "get_usage": get_usage,
    }


def utils(gateway: Gateway) -> dict[str, Callable[..., Any]]:
    """The `ot_util.<name>` functions code may call: those the `ot_util` section allows whose
    own requirement is configured, as `llm` needs the llm section."""

    async def read_image(image: Any) -> dict[str, Any]:
        """A reference block for an image: a tool's image placeholder, a store handle, or a
        name write_image saved. Return it from execute to show the image; it holds no
        image data."""
        return await images.read_image(gateway, image)

    async def write_image(image: Any, name: str, overwrite: bool = False) -> str:
        """Save an image, given as a placeholder or handle, as runtime/<config>/images/<name>
        beside the config; returns its absolute path. png, jpeg, gif and webp only."""
        return await images.write_image(gateway, image, name, overwrite)

    async def image_ref(image: Any, as_: str = "base64") -> dict[str, str]:
        """A marker for an image that a tool argument turns into its data, as_ "base64" or
        "data_url"; pass it to a tool anywhere in its arguments. It holds no image data."""
        return await images.image_ref(gateway, image, as_)

    configured: dict[str, Callable[..., Any]] = {
        "image_ref": image_ref,
        "read_image": read_image,
        "write_image": write_image,
    }
    if gateway.config.model.llm is not None:
        configured["llm"] = gateway.llm.complete
    refused = withheld(gateway)
    return {name: item for name, item in configured.items() if f"ot_util.{name}" not in refused}


def withheld(gateway: Gateway) -> dict[str, str]:
    """{"ot_util.<name>": refusal} for each `ot_util` function code may not call: the key
    that turns it off, or the section it needs."""
    section = gateway.config.model.ot_util
    found = {}
    for name in UTILS:
        key = refused_by(name, section.include_tools, section.exclude_tools)
        if key == "exclude_tools":
            found[f"ot_util.{name}"] = f"ot_util.{name} is turned off by ot_util.exclude_tools"
        elif key == "include_tools":
            found[f"ot_util.{name}"] = (
                f"ot_util.{name} is turned off: ot_util.include_tools does not name it"
            )
        elif name == "llm" and gateway.config.model.llm is None:
            found[f"ot_util.{name}"] = NOT_CONFIGURED
    return found


def helper_functions(
    gateway: Gateway, loaded: dict[str, list[HelperFile]]
) -> dict[str, Callable[..., Any]]:
    """The `helpers.<name>` functions; `loaded` is what this code's loads read before it ran."""
    config = gateway.config.path

    async def load(pattern: str) -> dict[str, list[dict[str, Any]]]:
        """Run the helper files a `*` pattern matches, in name order, before the rest of the
        code; each file's functions with their call lines. The pattern is a literal."""
        if pattern not in loaded:
            raise ToolError(
                "helpers.load takes one literal pattern outside any function; it runs before "
                "the code"
            )
        return {file.name: file.described for file in loaded[pattern]}

    async def list_helpers(pattern: str = "") -> dict[str, Any]:
        """Helper files in helpers/ beside the config that a `*` pattern matches, with each
        function's call line and docstring's first line; loads nothing."""
        found: dict[str, Any] = {}
        for name in matching(config, pattern):
            try:
                found[name] = read(config, name, set(gateway.backends)).described
            except ToolError as exc:
                found[name] = {"error": str(exc)}
        return found or {"helpers": available(config), "folder": str(helper_folder(config))}

    return {"list": list_helpers, "load": load}


def signature_detail(name: str, function: Callable[..., Any], awaited: bool) -> dict[str, Any]:
    """One of OneTool's own Python functions, shaped like a tool's detail."""
    signature = inspect.signature(function)
    plain = signature.replace(
        parameters=[p.replace(annotation=p.empty) for p in signature.parameters.values()],
        return_annotation=signature.empty,
    )
    returns = signature.return_annotation
    return {
        "name": name,
        "call": ("await " if awaited else "") + name + str(plain),
        "returns": None if returns in (signature.empty, "None") else str(returns),
        "description": " ".join((inspect.getdoc(function) or "").split("\n\n")[0].split()),
    }


def own_functions(gateway: Gateway) -> dict[str, dict[str, Any]]:
    """OneTool's own Python functions by name, described from the code, for help and
    describe_tool: the `ot` lookups, the `results` actions and the top-level helpers."""
    functions = {
        f"{namespace}.{name}": signature_detail(f"{namespace}.{name}", function, True)
        for namespace, members in (
            ("ot", lookups(gateway)),
            ("ot_util", utils(gateway)),
            ("helpers", helper_functions(gateway, {})),
        )
        for name, function in sorted(members.items())
    }
    # A results action's keywords are onetool_read_results' arguments described for it, as
    # "grep: a regular expression".
    keywords: dict[str, list[str]] = {}
    for parameter in inspect.signature(gateway.read_results, eval_str=True).parameters.values():
        meaning = next(
            (item.description for item in getattr(parameter.annotation, "__metadata__", ())),
            None,
        )
        for part in (meaning or "").split(";"):
            action = part.split(":")[0].strip()
            if ":" in part and action in ACTIONS:
                keywords.setdefault(action, []).append(f"{parameter.name}={parameter.default!r}")
    for action, description in ACTIONS.items():
        names = RESULT_ARGUMENTS.get(action, () if action in {"list", "purge"} else ("handle",))
        named = [k for k in keywords.get(action, []) if k.split("=")[0] not in names]
        arguments = ", ".join([*names, *named])
        functions[f"results.{action}"] = {
            "name": f"results.{action}",
            "call": f"await results.{action}({arguments})",
            "description": description,
        }
    helpers: list[tuple[str, Callable[..., Any], bool]] = [
        ("call_tool", Execution.call_tool, True),
        ("call_tools", Execution.call_tools, True),
        ("set_format", Execution.set_format, False),
    ]
    for name, function, awaited in helpers:
        detail = signature_detail(name, function, awaited)
        detail["call"] = detail["call"].replace("(self, ", "(")
        functions[name] = detail
    return {name: {k: v for k, v in item.items() if v} for name, item in functions.items()}


def parse(value: Any) -> Any:
    """`ot.parse`: Python data from a text tool result, or the value unchanged; never raises.

    A JSON string is parsed; a string whose every non-blank line is JSON becomes a list; an
    MCP content envelope becomes the text of its text blocks and embedded resources first.
    """
    content = value.get("content") if isinstance(value, dict) else None
    if (
        isinstance(content, list)
        and content
        and all(isinstance(item, dict) and "type" in item for item in content)
    ):
        texts = [
            text
            for item in content
            for text in (item.get("text"), resource_text(item.get("resource")))
            if isinstance(text, str)
        ]
        if not texts:
            return value
        value = "\n".join(texts)
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        pass
    lines = [line for line in value.splitlines() if line.strip()]
    if len(lines) < 2:
        return value
    try:
        return [json.loads(line) for line in lines]
    except (ValueError, RecursionError):
        return value


def resource_text(resource: Any) -> Any:
    return resource.get("text") if isinstance(resource, dict) else None


def monty_binary() -> str | None:
    """The bundled worker when frozen; otherwise Monty finds its own (MONTY_BIN, scripts, PATH)."""
    if not getattr(sys, "frozen", False):
        return None
    name = "monty.exe" if sys.platform == "win32" else "monty"
    # PyInstaller one-folder layout: the bundle's data directory beside the executable.
    return str(Path(sys.executable).parent / "_internal" / name)


@dataclass
class Checked:
    """Code that passed every check before running: its source with missing `await`s
    added, its tree (None when only Monty can say what is wrong with it), the helper
    files it loads by pattern, and the names it binds, for its session to remember."""

    source: str
    tree: ast.Module | None
    loaded: dict[str, list[HelperFile]] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)
    # The names among them bound only by `async def`.
    functions: set[str] = field(default_factory=set)


class OneToolSandbox:
    """Owns one Monty pool for the runtime and, when enabled, one persistent Python session."""

    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.presentation: ContextVar[Presentation | None] = ContextVar(
            "presentation", default=None
        )
        self.import_cache: dict[str, bool] = {}
        self.probe_lock = asyncio.Lock()
        self.resolve: ContextVar[Resolver | None] = ContextVar("namespace_resolver", default=None)
        self.pool: AsyncMonty | None = None
        self.pool_close: Callable[[], Awaitable[None]] | None = None
        # Sessions by name, the caller's or one the gateway issued; any caller passing the
        # name reaches it, and nothing else does. A session is live while it holds a pool
        # worker; at most session.max_sessions are.
        self.sessions: dict[str, PythonSession] = {}
        # Names an execute call is using; a session can hold no worker yet while its first
        # call is still being checked, and is never forgotten then.
        self.in_use: Counter[str] = Counter()
        self.selected: ContextVar[str | None] = ContextVar("session_name", default=None)
        # A call that asked for a session of its own: run fresh, keep nothing, replace no
        # session at session.max_sessions.
        self.throwaway: ContextVar[bool] = ContextVar("throwaway", default=False)
        self.opening = asyncio.Lock()

    def limits(self, *, persistent: bool) -> ResourceLimits:
        model = self.gateway.config.model
        limits: ResourceLimits = {
            "max_feed_duration_secs": model.execution.timeout_seconds,
            "max_memory": model.session.max_memory_bytes,
        }
        if persistent:
            limits["max_suspensions"] = model.session.max_host_calls
        return limits

    async def open(self) -> AsyncMonty:
        if self.pool is None:
            settings = self.gateway.config.model
            pool, self.pool_close = await hold(
                AsyncMonty(
                    binary_path=monty_binary(),
                    min_processes=1,
                    # Each live session holds a worker; one spare serves fresh runs and probes.
                    max_processes=settings.session.max_sessions + 1,
                    # A full pool fails instead of waiting forever.
                    checkout_timeout=settings.execution.timeout_seconds,
                    # Backstop: a worker unresponsive past the deadline is killed and replaced.
                    request_timeout=settings.execution.timeout_seconds + 5,
                )
            )
            self.pool = pool
        return self.pool

    def issue(self) -> str:
        """A new session under a random name, for a call that named none."""
        name = "s-" + secrets.token_hex(3)
        while name in self.sessions:
            name = "s-" + secrets.token_hex(3)
        self.session(name, issued=True)
        return name

    @contextmanager
    def using(self, name: str | None) -> Iterator[None]:
        """Hold `name` for one execute call, so a newer session cannot forget it."""
        if name is not None:
            self.in_use[name] += 1
        try:
            yield
        finally:
            if name is not None:
                self.in_use[name] -= 1
                if not self.in_use[name]:
                    del self.in_use[name]

    def session(self, name: str, *, issued: bool = False) -> PythonSession:
        """The named session, created on first use."""
        found = self.sessions.get(name)
        if found is None:
            # Forget sessions that hold no worker and have nothing left to report, and the
            # oldest that still hold only a notice, past NOTICES: a name may never come back.
            spent = [
                key
                for key, old in self.sessions.items()
                if not (old.active or old.lock.locked() or key in self.in_use)
            ]
            noted = [key for key in spent if self.sessions[key].notice]
            for old_key in [key for key in spent if not self.sessions[key].notice] + noted[
                : max(0, len(noted) - NOTICES)
            ]:
                del self.sessions[old_key]
            found = self.sessions[name] = PythonSession(
                self.gateway.logger, self.open_session, name, issued=issued
            )
        return found

    async def expire(self, idle: float) -> None:
        """Discard sessions unused for `idle` seconds. Idle time is otherwise checked on a
        session's next use, which never comes for a client that left; its worker would hold
        its memory until replaced at session.max_sessions."""
        for session in list(self.sessions.values()):
            if session.lock.locked() or session.used is None:
                continue
            async with session.lock:
                if session.active and time.monotonic() - session.used > idle:
                    await session.discard(f"it was idle for more than {idle:g} seconds")

    async def open_session(
        self, session: PythonSession
    ) -> tuple[AsyncMontySession, Callable[[], Awaitable[None]]]:
        """A worker for `session`. At session.max_sessions live sessions, an idle one is
        discarded first: an issued session used once, oldest first, as its caller may never
        come back, else the least recently used. When every one is running, nothing runs."""
        limit = self.gateway.config.model.session.max_sessions
        async with self.opening:
            live = [s for s in self.sessions.values() if s.active and s is not session]
            if len(live) >= limit:
                idle = [s for s in live if not s.lock.locked()]
                if not idle:
                    raise ToolError(
                        f"All {limit} Python sessions are running (session.max_sessions is "
                        f"{limit}); nothing ran. Try again when one finishes, or raise "
                        "session.max_sessions."
                    )
                oldest = min(idle, key=lambda s: (not (s.issued and s.runs <= 1), s.used or 0))
                await oldest.discard(f"it was replaced; session.max_sessions is {limit}")
            pool = await self.open()
            return await hold(
                pool.checkout(limits=self.limits(persistent=True), script_name="submitted.py")
            )

    def session_status(self) -> dict[str, Any]:
        """How many sessions are live and running, never their names: a name is the only
        way into a session."""
        model = self.gateway.config.model.session
        return {
            "enabled": model.enabled,
            "live": sum(session.active for session in self.sessions.values()),
            "running": sum(session.lock.locked() for session in self.sessions.values()),
            "max_sessions": model.max_sessions,
        }

    async def close(self) -> None:
        for session in list(self.sessions.values()):
            await session.discard(None)
        close, self.pool_close, self.pool = self.pool_close, None, None
        if close is not None:
            await close()

    async def restart(self, reason: str) -> None:
        """Reload: discard every session and replace the pool's workers."""
        async with AsyncExitStack() as held:
            sessions = list(self.sessions.values())
            for session in sessions:
                await held.enter_async_context(session.lock)
            active = [session for session in sessions if session.active]
            await self.close()
            for session in active:
                session.record_reset(reason)
            await self.open()

    async def check(self, code: str, current: Execution, held: PythonSession | None) -> Checked:
        """Parse the code and refuse what cannot run, before any statement has an effect:
        a bad format, a wrong call to OneTool's own functions, and, when the code names a
        tool or server, a wrong call to a tool. Reads the helper files it loads."""
        gateway = self.gateway
        source = prepare(code)
        try:
            tree = ast.parse(source)
        except (SyntaxError, RecursionError, MemoryError):
            # Monty's parser owns syntax diagnostics, deep nesting included.
            return Checked(source, None)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "set_format"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value not in FORMATS
            ):
                raise ToolError("Unknown format; use " + ", ".join(sorted(FORMATS)))
        # Names the session's earlier executions bound shadow a server, as in Python.
        earlier = held.names if held else set()
        # The names this code binds, walked once for every check below.
        local = bound_names(tree)
        # Helper files the code loads run first, in the same session; read and checked now.
        patterns = helper_loads(tree, local | earlier)
        loaded = (
            load_helpers(gateway.config.path, patterns, set(gateway.backends)) if patterns else {}
        )
        loaded_names: set[str] = set()
        loaded_functions: set[str] = set()
        for file in (file for group in loaded.values() for file in group):
            loaded_names |= file.names
            loaded_functions = (loaded_functions - file.names) | file.functions
        bound = local | earlier | loaded_names
        gateway.preflight.validate_own(tree, bound)
        if scope_catalog(gateway, tree, bound):
            await current.ensure_catalog()
            gateway.preflight.validate(tree, current.checkable(), bound)
        source, refused = add_awaits(
            source,
            tree,
            set(gateway.backends),
            bound,
            ((held.functions if held else set()) - loaded_names) | loaded_functions,
        )
        if refused:
            gateway.preflight.refuse({**refused[0], "kind": "call_in_def"}, {})
        return Checked(
            source,
            tree,
            loaded,
            local | loaded_names,
            (loaded_functions - local) | async_functions(tree),
        )

    def lookup(
        self,
        current: Execution,
        loaded: dict[str, list[HelperFile]],
        external_functions: dict[str, Callable[..., Any]] | None,
    ) -> dict[str, Any]:
        """Every name the code can reach on the host: the call functions, and one
        namespace per server and for each of OneTool's own."""
        gateway = self.gateway
        methods = {
            **current.namespaces(),
            "results": {action: current.result_action(action) for action in ACTIONS},
            "ot": {
                name: current.guarded(current.lookup(function), f"ot.{name}")
                for name, function in lookups(gateway).items()
            },
            "ot_util": {
                name: current.guarded(
                    current.lookup(current.counted(function, llm=name == "llm")),
                    f"ot_util.{name}",
                )
                for name, function in utils(gateway).items()
            },
            "helpers": {
                name: current.guarded(current.lookup(function), f"helpers.{name}")
                for name, function in helper_functions(gateway, loaded).items()
            },
        }

        def resolve(namespace: str, member: str) -> Callable[..., Any] | None:
            # A helper kept from an earlier execution may call a server this code does not
            # name, so its catalog was not read: read that server's on first use.
            found = methods.get(namespace, {}).get(member)
            if found is None and namespace in gateway.backends:
                return current.later(namespace, member)
            return found

        self.resolve.set(resolve)
        return {
            **(external_functions or {}),
            "call_tool": current.call,
            "call_tools": current.guarded(current.call_tools, "call_tools"),
            "set_format": current.set_format,
            "results": Dispatch("results", self.resolve),
            "ot": Dispatch("ot", self.resolve),
            "ot_util": Dispatch("ot_util", self.resolve),
            "helpers": Dispatch("helpers", self.resolve),
            # Every server, not only those this code names: a kept helper may call any.
            **{name: Dispatch(name, self.resolve) for name in gateway.backends},
        }

    async def run(
        self,
        code: str,
        *,
        inputs: dict[str, Any] | None = None,
        external_functions: dict[str, Callable[..., Any]] | None = None,
    ) -> Any:
        """CodeMode's sandbox hook: check the code, run it in its session with the helper
        files it loads, and turn a failure into a result that says what to write instead."""
        gateway = self.gateway
        state = self.presentation.get() or Presentation(
            gateway.config.model.execution.max_output_bytes
        )
        current = Execution(gateway, state)
        persistent = gateway.config.model.session.enabled and not self.throwaway.get()
        selected = self.selected.get()
        held = self.session(selected) if persistent and selected else None
        checked = await self.check(code, current, held)
        files = [file for group in checked.loaded.values() for file in group]
        current.upstream = (external_functions or {})["call_tool"]
        lookup = self.lookup(current, checked.loaded, external_functions)
        # The feeds of the session this runs in, so an error names a helper file's feed.
        used = Feeds()

        async def run_in(session: AsyncMontySession, feeds: Feeds) -> Any:
            nonlocal used
            used = feeds
            for file in files:
                feeds.next(f"helpers/{file.name}.py")
                await session.feed_run(
                    file.source, external_lookup=lookup, print_callback=state.capture
                )
            feeds.next()
            return await session.feed_run(
                checked.source, inputs=inputs, external_lookup=lookup, print_callback=state.capture
            )

        async def feed() -> Any:
            if held is None:
                pool = await self.open()
                async with pool.checkout(
                    limits=self.limits(persistent=False), script_name="submitted.py"
                ) as session:
                    return await run_in(session, Feeds())
            return await held.feed(
                gateway.config.model.session.idle_seconds,
                lambda session: run_in(session, held.feeds),
                state.capture,
                checked.names,
                checked.functions,
            )

        # Monty #821 can leave callbacks alive after exit. Keep native provider safety.
        # https://github.com/pydantic/monty/issues/821
        future = asyncio.ensure_future(feed())
        result: Any
        try:
            result = state.value = safe_value(await future)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:
            if not gateway.failure_context.get():
                gateway.note_failure(
                    exc.exception()
                    if isinstance(exc, MontyRuntimeError | MontySyntaxError)
                    else exc,
                    fallback="config",
                )
            message = used.label(error_message(gateway, exc, checked.tree, current.tools))
            result = ToolResult(content=safe_value(message), is_error=True)
        finally:
            await current.settle()
        return unawaited(result, current.unawaited, state)

    async def probe_imports(self, names: list[str]) -> dict[str, bool]:
        if any(
            len(name) > 128
            or not all(
                part.isidentifier() and not keyword.iskeyword(part) for part in name.split(".")
            )
            for name in names
        ):
            raise ToolError("Import check needs a dotted module name")
        async with self.probe_lock:
            missing = [name for name in names if name not in self.import_cache]
            measured: dict[str, bool] = {}
            if missing:
                pool = await self.open()
                async with pool.checkout(limits=self.limits(persistent=False)) as session:
                    for name in missing:
                        try:
                            await session.feed_run(
                                f"import {name}", print_callback=lambda stream, text: None
                            )
                            measured[name] = True
                        except Exception:
                            measured[name] = False
                        if len(self.import_cache) < 128:
                            self.import_cache[name] = measured[name]
            return {name: self.import_cache.get(name, measured.get(name, False)) for name in names}

    @staticmethod
    def compose(result: ToolResult, state: Presentation) -> ToolResult:
        # Marked, so a client such as `onetool execute` can tell them from the value.
        marked = [
            TextContent(type="text", text=text, _meta={NOTICE: kind})
            for kind, text in state.notices
        ]
        if output := state.output():
            marked.append(TextContent(type="text", text=output, _meta={PRINTED: True}))
        if not marked:
            return result
        return result.model_copy(update={"content": [*marked, *result.content]})

    @staticmethod
    def render(result: ToolResult, state: Presentation) -> ToolResult:
        if state.format == "json" or result.is_error:
            return result
        value = state.value
        if state.format == "json-indent":
            text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
        elif state.format.startswith("yaml"):
            text = yaml.safe_dump(
                value, allow_unicode=True, default_flow_style=state.format == "yaml"
            ).strip()
        else:
            text = str(value)
        return result.model_copy(
            update={"content": [TextContent(type="text", text=state.printed() + text)]}
        )
