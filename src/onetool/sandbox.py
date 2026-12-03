"""One public Monty provider for exact tool calls, bounded prints and batches.

Public seam proved by P18. Upstream drafts: planning/features/done/[gateway]-v4/upstream-gaps.md.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import difflib
import json
import keyword
import logging
import math
import re
import sys
import textwrap
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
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
    MontyCrashedError,
    MontyRuntimeError,
    MontySyntaxError,
    ResourceLimits,
)

from onetool.diagnostics import event
from onetool.operations import UnknownOutcome
from onetool.results import ACTIONS
from onetool.usage import call_path

if TYPE_CHECKING:
    from onetool.gateway import Gateway

FORMATS = frozenset({"json", "json-indent", "yaml", "yaml-block", "text"})

EXECUTE_DESCRIPTION = (
    "Run Python that calls the configured MCP servers' tools as `{example}`: the server name, "
    "a dot, then the tool name; arguments by keyword, or by position in the order search "
    "shows. `await call_tool(name, arguments)` "
    "takes an exact name, and `await call_tools([...])` a batch. One `search` call first gives "
    "each tool's exact call line and what it returns; `ot.search`, `ot.help`, `ot.tools` and "
    "`ot.tool_info` do the same inside this code. A typed scalar, string or list comes back "
    'wrapped as {"result": value}. `return` selects the answer, so loop, join and filter here '
    "and return only what is needed; `print` is for diagnostics. Names persist between calls "
    "unless `reset` is true. This is Monty, a Python subset: no files, environment, network, "
    "subprocesses or third-party packages; no subclassing of built-in types, super(), method "
    "decorators, yield or del."
)


@dataclass(frozen=True)
class Unsupported:
    """One Python feature Monty lacks: a snippet that proves it, and what to write instead."""

    snippet: str
    instead: str
    marker: str | None = None  # Text in Monty's error that identifies this feature.


# Measured with pydantic-monty 1.7 through the gateway. tests/test_guidance.py runs every
# snippet and import, so this table, onetool_status, docs/learn/python.md and the generated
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
# The modules onetool_status probes. MODULES import in Monty; the rest of PROBED do not.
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


# Monty's message when ResourceLimits.max_suspensions is exhausted.
HOST_CALL_LIMIT = "suspension limit"


def advice(message: str, servers: set[str] | frozenset[str] = frozenset()) -> str:
    """One corrective sentence for a Monty error that has a known fix, else ''."""
    from onetool.preflight import call_form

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
        return "Monty implements only part of this module; use what onetool_status reports."
    # The two return-shape mistakes seen most often in real agent runs.
    if "'dict' object" in message and ("AttributeError" in message or "TypeError" in message):
        return (
            "If this dict came from a tool, its value is wrapped: a typed scalar, string or "
            'list arrives as {"result": value}, so take ["result"] first.'
        )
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


def argument_order(schema: dict[str, Any]) -> list[str]:
    """Required arguments, then optional ones, each in schema order: the call-line order."""
    properties = list(schema.get("properties", {}))
    required = set(schema.get("required", []))
    return [n for n in properties if n in required] + [n for n in properties if n not in required]


def dot_callable(server: str, member: str) -> bool:
    """Public call spelling shared by namespace exposure and discovery advertisement."""
    return (
        server.isidentifier()
        and not keyword.iskeyword(server)
        and not hasattr(builtins, server)
        and member.isidentifier()
        and not keyword.iskeyword(member)
        and not member.startswith("_")
    )


def prepare(code: str) -> str:
    """Remove one whole-submission fence and common indent, retaining source lines."""
    lines = code.splitlines()
    nonblank = [i for i, line in enumerate(lines) if line.strip()]
    if nonblank:
        first, last = nonblank[0], nonblank[-1]
        if lines[first].strip() in {"```", "```py", "```python"} and lines[last].strip() == "```":
            lines[first] = lines[last] = ""
    source = textwrap.dedent("\n".join(lines))
    if not source.strip():
        raise ToolError("Code is empty")
    return source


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


@dataclass
class Presentation:
    cap: int
    chunks: list[str] = field(default_factory=list)
    used: int = 0
    truncated: bool = False
    format: str = "json"
    value: Any = None

    def capture(self, stream: str, text: str) -> None:
        raw = text.encode("utf-8", errors="replace")
        room = max(0, self.cap - self.used - 40)
        piece = raw[:room].decode("utf-8", errors="ignore")
        self.used += len(piece.encode())
        if piece:
            self.chunks.append(piece)
        self.truncated |= len(raw) > room

    def printed(self) -> str:
        notice = "[Printed output truncated]\n" if self.truncated else ""
        return notice + "".join(self.chunks)


class CallBudgetExceeded(ToolError):
    """No further tool invocation was dispatched."""

    category = "sandbox_limit"


class Dispatch(ClassInstance):
    """A sandbox namespace whose methods resolve against the current execution.

    A persistent Monty session keeps the first object bound to a name, so a namespace must
    not close over one execution's state. Overriding call_method is Monty's public
    extension point; methods come from a ContextVar, which host callbacks inherit.
    """

    def __init__(self, name: str, methods: ContextVar[dict[str, dict[str, Any]] | None]):
        super().__init__(name, allowed_methods="all")
        self.methods = methods

    def call_method(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        method = (self.methods.get() or {}).get(self.value, {}).get(name)
        if method is None:
            raise AttributeError(f"{self.value!r} has no attribute {name!r}")
        return method(*args, **kwargs)


async def hold[T](
    manager: AbstractAsyncContextManager[T],
) -> tuple[T, Callable[[], Awaitable[None]]]:
    """Keep an async context open in its own task until released.

    Monty runs host callbacks inside the task that entered a pool or session. A context
    entered by one execution would cancel a later execution's slow tool call once the first
    execution's task ended, so the long-lived pool and session each get an owner task.
    """
    entered: asyncio.Future[T] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def owner() -> None:
        try:
            async with manager as value:
                entered.set_result(value)
                await release.wait()
        except BaseException as exc:
            if not entered.done():
                entered.set_exception(exc)

    task = asyncio.create_task(owner())

    async def close() -> None:
        release.set()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(task, return_exceptions=True)

    try:
        return await entered, close
    except BaseException:
        await close()
        raise


def monty_binary() -> str | None:
    """The bundled worker when frozen; otherwise Monty finds its own (MONTY_BIN, scripts, PATH)."""
    if not getattr(sys, "frozen", False):
        return None
    name = "monty.exe" if sys.platform == "win32" else "monty"
    # PyInstaller one-folder layout: the bundle's data directory beside the executable.
    return str(Path(sys.executable).parent / "_internal" / name)


class OneToolSandbox:
    """Owns one Monty pool for the runtime and, when enabled, one persistent Python session."""

    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.presentation: ContextVar[Presentation | None] = ContextVar(
            "presentation", default=None
        )
        self.import_cache: dict[str, bool] = {}
        self.probe_lock = asyncio.Lock()
        self.methods: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar(
            "namespace_methods", default=None
        )
        self.pool: AsyncMonty | None = None
        self.pool_close: Callable[[], Awaitable[None]] | None = None
        self.session: AsyncMontySession | None = None
        self.session_close: Callable[[], Awaitable[None]] | None = None
        self.session_started: float | None = None
        self.session_used: float | None = None
        self.session_lock = asyncio.Lock()
        self.notice: str | None = None

    def limits(self, *, persistent: bool) -> ResourceLimits:
        model = self.gateway.config.model
        limits: ResourceLimits = {
            "max_feed_duration_secs": model.execution.timeout_seconds,
            "max_memory": model.session.max_memory_bytes if persistent else 100_000_000,
        }
        if persistent:
            limits["max_suspensions"] = model.session.max_host_calls
        return limits

    async def open(self) -> AsyncMonty:
        if self.pool is None:
            pool, self.pool_close = await hold(
                AsyncMonty(
                    binary_path=monty_binary(),
                    min_processes=1,
                    # Backstop: a worker unresponsive past the deadline is killed and replaced.
                    request_timeout=self.gateway.config.model.execution.timeout_seconds + 5,
                )
            )
            self.pool = pool
        return self.pool

    async def close(self) -> None:
        await self.discard(None)
        close, self.pool_close, self.pool = self.pool_close, None, None
        if close is not None:
            await close()

    async def discard(self, reason: str | None) -> None:
        """Drop the persistent session; the next execution reports why, once."""
        close, self.session_close, self.session = self.session_close, None, None
        self.session_started = self.session_used = None
        if close is not None:
            # Record why first: a cancellation can arrive as the close finishes.
            if reason:
                self.notice = reason
            # The reason is OneTool's own fixed wording, never user text.
            event(self.gateway.logger, "session_reset", level=logging.DEBUG, kind=reason)
            await close()

    async def reset(self, reason: str) -> None:
        async with self.session_lock:
            await self.discard(reason)

    async def restart(self, reason: str) -> None:
        """Reload: discard the session and replace the pool's workers."""
        async with self.session_lock:
            had_session = self.session is not None
            await self.close()
            if had_session:
                self.notice = reason
                event(self.gateway.logger, "session_reset", level=logging.DEBUG, kind=reason)
            await self.open()

    async def current(self) -> AsyncMontySession:
        idle = self.gateway.config.model.session.idle_timeout_seconds
        if self.session_used is not None and time.monotonic() - self.session_used > idle:
            await self.discard(f"it was idle for more than {idle:g} seconds")
        session = self.session
        if session is None:
            pool = await self.open()
            entered, self.session_close = await hold(
                pool.checkout(limits=self.limits(persistent=True), script_name="submitted.py")
            )
            self.session = session = entered
            self.session_started = time.monotonic()
        self.session_used = time.monotonic()
        return session

    def session_status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "enabled": self.gateway.config.model.session.enabled,
            "active": self.session is not None,
            "age_seconds": now - self.session_started if self.session_started else None,
            "idle_seconds": now - self.session_used if self.session_used else None,
        }

    async def run(
        self,
        code: str,
        *,
        inputs: dict[str, Any] | None = None,
        external_functions: dict[str, Callable[..., Any]] | None = None,
    ) -> Any:
        from onetool.gateway import Catalog

        source = prepare(code)
        # A literal bad format is rejected before any statement can have side effects.
        try:
            tree = ast.parse(source)
        except SyntaxError:
            tree = None  # Monty's parser owns syntax diagnostics.
        for node in ast.walk(tree) if tree else ():
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "set_format"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value not in FORMATS
            ):
                raise ToolError("Unknown format; use " + ", ".join(sorted(FORMATS)))
        gateway = self.gateway
        execution = gateway.config.model.execution
        state = self.presentation.get() or Presentation(execution.max_output_bytes)
        tools: dict[str, Any] = {}
        catalog_loaded = False
        catalog_lock = asyncio.Lock()

        async def ensure_catalog() -> None:
            nonlocal catalog_loaded
            async with catalog_lock:
                if not catalog_loaded:
                    tools.update({tool.name: tool for tool in await Catalog(gateway).list_tools()})
                    catalog_loaded = True

        if tree:
            from onetool.preflight import misuses, references

            found = references(tree, set(gateway.backends))
            # Misspelled call forms name the tool they meant; a misused lookup names none.
            misused = [item["tool"] for item in misuses(tree, set(gateway.backends))]
            named = {
                node.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Name) and node.id in gateway.backends
            }
            if found or named or misused:
                # List only the servers the code names, so a call to one server does not
                # wait for every other server's catalog. Any computed or unknown name
                # needs the full catalog, for dispatch and for suggestions.
                servers = [gateway.server_of(name) if name else None for _, name, _ in found]
                if all(servers):
                    scope = {server for server in servers if server} | named
                    scope |= {
                        server for tool in misused if tool and (server := gateway.server_of(tool))
                    }
                    gateway.catalog_scope.set(
                        {
                            other
                            for other in gateway.backends
                            for server in scope
                            if other == server
                            or other.startswith(server + "_")
                            or server.startswith(other + "_")
                        }
                    )
                await ensure_catalog()
                gateway.preflight.validate(tree, tools)
        original = (external_functions or {})["call_tool"]
        pending: set[asyncio.Task[Any]] = set()
        finished = False
        count = 0

        async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
            nonlocal count
            if finished:
                raise asyncio.CancelledError
            task = asyncio.current_task()
            assert task is not None
            pending.add(task)
            try:
                if (
                    not isinstance(name, str)
                    or not isinstance(arguments, dict)
                    or not all(isinstance(key, str) for key in arguments)
                ):
                    raise ToolError(
                        "call_tool needs an exact name and string-keyed argument mapping"
                    )
                await ensure_catalog()
                if name not in tools:
                    gateway.stats.stumble(gateway.discovery.kind(name), name)
                    raise ToolError(gateway.discovery.unknown(name, tools))
                if gateway.listing.code_blocked(name):
                    gateway.stats.stumble("code_false", name)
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
                    gateway.stats.stumble("unknown_parameter", name)
                    suggestions = difflib.get_close_matches(
                        sorted(unknown)[0], list(properties), n=3
                    )
                    raise ToolError(
                        f"Unknown parameter {', '.join(sorted(unknown))} for "
                        f"{gateway.discovery.dotted(name)}; did you mean: "
                        f"{', '.join(suggestions) or 'none'}? "
                        + gateway.discovery.parameter_hint(tools[name])
                    )
                if count >= execution.max_tool_calls:
                    raise CallBudgetExceeded(
                        f"Tool call limit of {execution.max_tool_calls} reached; this call was "
                        "not dispatched. Split the work across executions, or raise "
                        "execution.max_tool_calls in the config."
                    )
                count += 1
                path = call_path.set("python")
                try:
                    return await original(name, arguments)
                finally:
                    call_path.reset(path)
            except Exception as exc:
                if not gateway.failure_context.get():
                    unavailable = any(
                        isinstance(name, str)
                        and name.startswith(backend.name + "_")
                        and backend.state != "ready"
                        for backend in gateway.backends.values()
                    )
                    gateway.note_failure(exc, fallback="unavailable" if unavailable else "config")
                raise
            finally:
                pending.discard(task)

        def method(name: str) -> Callable[..., Any]:
            async def invoke(*args: Any, **kwargs: Any) -> Any:
                if args:
                    # Positional arguments follow the call line: required, then optional.
                    order = argument_order(tools[name].parameters)
                    taken = order[: len(args)]
                    if len(args) > len(order) or set(taken) & kwargs.keys():
                        gateway.stats.stumble("argument_order", name)
                        raise ToolError(
                            f"{name} takes at most {len(order)} arguments, in this order: "
                            + ", ".join(order)
                            + "; each one once"
                        )
                    kwargs = {**dict(zip(taken, args, strict=True)), **kwargs}
                return await call_tool(name, kwargs)

            return invoke

        namespaces: dict[str, dict[str, Any]] = {}
        for name in tools:
            server = max((s for s in gateway.backends if name.startswith(s + "_")), key=len)
            member = name[len(server) + 1 :]
            if dot_callable(server, member):
                namespaces.setdefault(server, {})[member] = method(name)

        def set_format(value: str) -> None:
            if finished:
                raise asyncio.CancelledError
            if not isinstance(value, str) or value not in FORMATS:
                raise ToolError("Unknown format; use " + ", ".join(sorted(FORMATS)))
            state.format = value

        async def call_tools(calls: list[Any], *, concurrency: int = 4) -> list[dict[str, Any]]:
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
                    gateway.stats.stumble("batch_shape")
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
                await ensure_catalog()
            outcomes = [
                dict(index=i, tool=n, status="cancelled", error="Not dispatched")
                for i, (n, _) in enumerate(parsed)
            ]
            cursor = 0

            async def worker() -> None:
                nonlocal cursor
                while cursor < len(parsed):
                    i = cursor
                    cursor += 1
                    name, arguments = parsed[i]
                    if count >= execution.max_tool_calls:
                        continue
                    try:
                        value = await call_tool(name, arguments)
                        outcomes[i] = dict(index=i, tool=name, status="ok", value=value)
                    except CallBudgetExceeded:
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
                            error=gateway.redact(str(exc)),
                        )

            tasks = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(parsed)))]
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

        async def guarded_batch(calls: list[Any], *, concurrency: int = 4) -> list[dict[str, Any]]:
            if finished:
                raise asyncio.CancelledError
            task = asyncio.current_task()
            assert task is not None
            pending.add(task)
            try:
                return await call_tools(calls, concurrency=concurrency)
            finally:
                pending.discard(task)

        def result_method(action: str) -> Callable[..., Any]:
            async def invoke(*args: Any, **kwargs: Any) -> Any:
                if finished:
                    raise asyncio.CancelledError
                names = RESULT_ARGUMENTS.get(action, ("handle",))
                if len(args) > len(names) or any(key in kwargs for key in names[: len(args)]):
                    raise ToolError(
                        f"results.{action} takes "
                        + ", ".join(names)
                        + " in that order, or as keywords; each once"
                    )
                arguments = {**dict(zip(names, args, strict=False)), **kwargs}
                task = asyncio.current_task()
                assert task is not None
                pending.add(task)
                try:
                    return await gateway.results.action(action, **arguments)
                finally:
                    pending.discard(task)

            return invoke

        def lookup_method(function: Callable[..., Any]) -> Callable[..., Any]:
            async def invoke(*args: Any, **kwargs: Any) -> Any:
                if finished:
                    raise asyncio.CancelledError
                task = asyncio.current_task()
                assert task is not None
                pending.add(task)
                try:
                    return await function(*args, **kwargs)
                except (TypeError, LookupError) as exc:
                    raise ToolError(str(exc)) from None
                finally:
                    pending.discard(task)

            return invoke

        discovery = gateway.discovery

        async def status() -> dict[str, Any]:
            return await gateway.status_report()

        async def stats(period: str = "all", tool: str = "") -> dict[str, Any]:
            return await gateway.stats.read(period, discovery.resolve(tool) if tool else "")

        lookups: dict[str, Callable[..., Any]] = {
            "search": discovery.search,
            "help": discovery.help,
            "tools": discovery.tools,
            "tool_info": discovery.tool_info,
            "servers": discovery.servers,
            "status": status,
            "stats": stats,
        }
        self.methods.set(
            {
                **namespaces,
                "results": {action: result_method(action) for action in ACTIONS},
                "ot": {name: lookup_method(function) for name, function in lookups.items()},
            }
        )
        lookup: dict[str, Any] = {
            **(external_functions or {}),
            "call_tool": call_tool,
            "call_tools": guarded_batch,
            "set_format": set_format,
            "results": Dispatch("results", self.methods),
            "ot": Dispatch("ot", self.methods),
            **{name: Dispatch(name, self.methods) for name in namespaces},
        }

        async def feed() -> Any:
            if not gateway.config.model.session.enabled:
                pool = await self.open()
                async with pool.checkout(
                    limits=self.limits(persistent=False), script_name="submitted.py"
                ) as session:
                    return await session.feed_run(
                        source, inputs=inputs, external_lookup=lookup, print_callback=state.capture
                    )
            # Concurrent executions queue on the one session and share its names.
            async with self.session_lock:
                session = await self.current()
                if self.notice:
                    state.capture(
                        "stdout",
                        f"[Python session reset: {self.notice}. Earlier names are gone.]\n",
                    )
                    self.notice = None
                try:
                    return await session.feed_run(
                        source, inputs=inputs, external_lookup=lookup, print_callback=state.capture
                    )
                except MontyCrashedError:
                    await self.discard("its worker stopped")
                    raise
                except MontyRuntimeError as exc:
                    # Monty: after a time or memory limit the heap has no guarantees.
                    if isinstance(exc.exception(), TimeoutError | MemoryError | RecursionError):
                        await self.discard("an execution hit a time or memory limit")
                    elif HOST_CALL_LIMIT in str(exc.exception()):
                        # The count is for the session's life: without a discard, every
                        # later tool call in this session would fail the same way.
                        await self.discard("it reached session.max_host_calls")
                    raise
                except BaseException:
                    await self.discard("an execution was cancelled or timed out")
                    raise

        # Monty #821 can leave callbacks alive after exit. Keep native provider safety.
        # https://github.com/pydantic/monty/issues/821
        future = asyncio.ensure_future(feed())
        try:
            state.value = safe_value(await future)
            if isinstance(state.value, list) and not state.value:
                return ToolResult(content="[]")
            return state.value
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
            message = (
                exc.display() if isinstance(exc, MontyRuntimeError | MontySyntaxError) else str(exc)
            )
            fix = advice(message, set(gateway.backends))
            if fix:
                message += "\n" + fix
            elif isinstance(exc, MontyRuntimeError) and isinstance(
                exc.exception(), NameError | AttributeError
            ):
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
            return ToolResult(content=safe_value(message), is_error=True)
        finally:
            finished = True
            tasks = tuple(pending)
            for task in tasks:
                task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)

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
        printed = state.printed()
        if not printed:
            return result
        return result.model_copy(
            update={"content": [TextContent(type="text", text=printed), *result.content]}
        )

    @staticmethod
    def render(result: ToolResult, state: Presentation) -> ToolResult:
        if (
            state.format == "json"
            or result.is_error
            or (result.structured_content or {}).get("path")
        ):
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
