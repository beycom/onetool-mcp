"""One process, native proxy providers and CodeMode. No execution engine.

Each stand-in for an upstream gap carries a comment naming the gap and what to check on
an upgrade; dev-guides/project/architecture.md lists them.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
import secrets
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.experimental.transforms.code_mode import CodeMode
from fastmcp.server.dependencies import get_context, get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms import Transform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.tool_transform import forward
from mcp import types as mt
from mcp.shared.exceptions import MCPError
from pydantic import Field

from onetool import __version__, images
from onetool.backend import ON_CLOSE_SECONDS, Backend
from onetool.catalog import Catalog
from onetool.config import LoadedConfig
from onetool.diagnostics import (
    Caller,
    Identity,
    Redactor,
    configure_logging,
    failure_details,
    log_event,
    log_level,
    log_span,
)
from onetool.discovery import Discovery
from onetool.helpers import summary as helper_summary
from onetool.listing import Listed
from onetool.llm import Llm
from onetool.names import split
from onetool.operations import SERVER_ACTIONS, Operations
from onetool.preflight import Preflight
from onetool.protection import Protection
from onetool.results import MANAGE_ACTIONS, READ_ACTIONS, ResultFiles, encoded
from onetool.sandbox import (
    EXECUTE_DESCRIPTION,
    PROBED,
    OneToolSandbox,
    Presentation,
    own_functions,
    withheld,
)
from onetool.session import REQUESTED, SESSION_NAME, session_name
from onetool.shared import (
    CLIENT_HEADER,
    CLIENT_ID,
    PROJECT_HEADER,
    STALE_CONFIG,
    THROWAWAY,
    SharedGateway,
    Unavailable,
    attach_proxy,
    cli_client,
    config_hash,
    ensure,
    quiet_stderr,
    stale,
)
from onetool.status import Status
from onetool.usage import Usage

# Words in an upstream error that mean the arguments were wrong.
ARGUMENT_ERROR = re.compile(
    r"argument|parameter|required|missing|validation|invalid|unexpected|field", re.IGNORECASE
)
READ_ONLY = {"search", "help", "check", "onetool_get_status", "onetool_read_results"}
LARGE_RESULTS = {"execute", "onetool_read_results"}
# The tools CodeMode synthesizes, the only ones ClientHints changes: upstream tools pass
# through it on every execute (CodeMode's own catalog reads), and never reach the client.
CODE_TOOLS = {"execute", "search", "help", "check"}


# Loaded up front in Claude Code; the rest wait behind its tool search until first used.
ALWAYS_LOADED = {"execute", "search"}


def client_hints(config: LoadedConfig, name: str) -> dict[str, Any]:
    """Claude Code hints: load execute and search eagerly; keep bounded results inline."""
    if not config.model.client_hints:
        return {}
    meta: dict[str, Any] = {"anthropic/alwaysLoad": True} if name in ALWAYS_LOADED else {}
    if name in LARGE_RESULTS:
        meta["anthropic/maxResultSizeChars"] = min(config.model.execution.max_output_bytes, 500_000)
    return meta


class Descriptions(Transform):
    """The config's `descriptions` replace OneTool's own tool descriptions on every list."""

    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        texts = self.gateway.config.model.descriptions
        return [
            tool.model_copy(update={"description": texts[tool.name]})
            if tool.name in texts
            else tool
            for tool in tools
        ]


class ClientHints(Transform):
    """Client hints and read-only annotations on the tools CodeMode synthesizes."""

    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.execute: tuple[Tool, Tool] | None = None

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self.decorate(tool) for tool in tools]

    def with_session(self, tool: Tool) -> Tool:
        """Add `reset` and `session` to execute's arguments; GatewayCalls acts on them."""
        if self.execute is None or self.execute[0] is not tool:

            async def execute(
                code: Annotated[str, Field(description="Python async code to run")],
                reset: Annotated[
                    bool,
                    Field(description="Discard the persistent Python session before running"),
                ] = False,
                session: Annotated[
                    str | None,
                    Field(
                        description="Keep your names: pass the session name your first "
                        "result gave. Without it, a call runs in a new session",
                        pattern=SESSION_NAME,
                    ),
                ] = None,
            ) -> Any:
                return await forward(code=code)

            self.execute = (tool, Tool.from_tool(tool, transform_fn=execute))
        return self.execute[1]

    async def get_tool(
        self, name: str, call_next: Callable[..., Awaitable[Tool | None]], *, version: Any = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return self.decorate(tool) if tool is not None else None

    def decorate(self, tool: Tool) -> Tool:
        if tool.name not in CODE_TOOLS:
            return tool
        if tool.name == "execute" and self.gateway.config.model.session.enabled:
            tool = self.with_session(tool)
        meta = client_hints(self.gateway.config, tool.name)
        update: dict[str, Any] = {}
        if meta:
            update["meta"] = {**(tool.meta or {}), **meta}
        if tool.name in READ_ONLY:
            update["annotations"] = mt.ToolAnnotations(read_only_hint=True)
        return tool.model_copy(update=update) if update else tool


class GatewayCalls(Middleware):
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    async def on_request(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        message = context.message
        name = (
            message.get("name", "") if isinstance(message, dict) else getattr(message, "name", "")
        )
        # OneTool's own tools/list is fixed (CodeMode replaces the catalog), so listing it
        # never needs, or connects, an upstream catalog.
        allowed = context.method in {
            "tools/call",
            "resources/list",
            "resources/templates/list",
            "resources/read",
            "prompts/list",
            "prompts/get",
        } and not str(name).startswith("onetool_")
        gateway = self.gateway
        caller = gateway.identity.caller.set(gateway.caller(context))
        gateway.note_client(context)
        # One client's level must not change a shared gateway's log for everyone.
        if context.method == "logging/setLevel" and gateway.shared is None:
            gateway.set_log_level(
                message.get("level")
                if isinstance(message, dict)
                else getattr(message, "level", None)
            )
        token = gateway.catalog_allowed.set(allowed)
        listing_token = gateway.prompt_or_resource.set(
            str(context.method).startswith(("prompts/", "resources/"))
        )
        start = time.monotonic()
        outcome = "error"
        try:
            result = await call_next(context)
            outcome = "success"
            return result
        finally:
            gateway.catalog_allowed.reset(token)
            gateway.prompt_or_resource.reset(listing_token)
            gateway.identity.caller.reset(caller)
            log_event(
                gateway.logger,
                "request",
                level=logging.DEBUG,
                method=context.method,
                tool=str(name) or None,
                duration=time.monotonic() - start,
                outcome=outcome,
            )

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        listing = self.gateway.listing
        with log_span(self.gateway.logger, "tools_listed") as fields:
            tools = await call_next(context)
            listed = listing.snapshot()
            fields.update(
                count=len(tools),
                listed=",".join(f"{name}={len(items)}" for name, items in listed.items()) or None,
                left_out=",".join(f"{name}:{why}" for name, why in listing.warnings.items())
                or None,
            )
        return tools

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        gateway = self.gateway
        request_id = context.fastmcp_context.request_id if context.fastmcp_context else "-"
        token = gateway.request_id.set(request_id)
        failure_token = gateway.failure_context.set({})
        start = time.monotonic()
        try:
            if context.message.name != "execute":
                return await self.tool(context, call_next, request_id, start)
            return await self.execute(context, call_next, request_id, start)
        finally:
            gateway.request_id.reset(token)
            gateway.failure_context.reset(failure_token)

    async def tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        request_id: str,
        start: float,
    ) -> ToolResult:
        """An admin or listed tool: argument hints on an error, then protection."""
        gateway = self.gateway
        try:
            result = await call_next(context)
        except ToolError as exc:
            raise ToolError(gateway.with_arguments(context.message.name, str(exc))) from None
        if result.is_error:
            text = "\n".join(
                block.text for block in result.content if isinstance(block, mt.TextContent)
            )
            extended = gateway.with_arguments(context.message.name, text)
            if extended != text:
                result = result.model_copy(
                    update={"content": [mt.TextContent(type="text", text=extended)]}
                )
        log_event(
            gateway.logger,
            "request_completed",
            request_id=request_id,
            tool=context.message.name,
            outcome="error" if result.is_error else "success",
            duration=time.monotonic() - start,
        )
        return gateway.protection.protect_result(gateway.protection.sanitize_error(result))

    async def execute(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        request_id: str,
        start: float,
    ) -> ToolResult:
        """Python execution: its deadline, presentation, interruptions and stored result."""
        gateway = self.gateway
        arguments = context.message.arguments or {}
        name = session_name(arguments.get("session"))
        # FastMCP keeps the request's _meta on the request context, not on the message.
        ctx = context.fastmcp_context
        meta = ctx.request_context.meta if ctx is not None and ctx.request_context else None
        throwaway = bool((meta or {}).get(THROWAWAY)) and name is None
        if name is not None and arguments.get("reset") is True:
            await gateway.sandbox.session(name).reset(REQUESTED)
        if name is None and not throwaway and gateway.config.model.session.enabled:
            # A call that names no session gets a new one under an issued name, so callers
            # on one connection, such as an agent and its subagents, never share names.
            name = gateway.sandbox.issue()
        deadline = time.monotonic() + gateway.config.model.execution.timeout_seconds
        deadline_token = gateway.deadline.set(deadline)
        scope_token = gateway.catalog_scope.set(None)
        presentation = Presentation(gateway.config.model.execution.max_output_bytes)
        presentation_token = gateway.sandbox.presentation.set(presentation)
        session_token = gateway.sandbox.selected.set(name)
        throwaway_token = gateway.sandbox.throwaway.set(throwaway)
        try:
            with gateway.sandbox.using(name):
                async with gateway.operations.track_execution(), asyncio.timeout_at(deadline):
                    result = await call_next(context)
        except TimeoutError:
            gateway.note_failure(TimeoutError())
            log_event(
                gateway.logger,
                "execution_timeout",
                level=logging.WARNING,
                request_id=request_id,
                tool="execute",
                outcome="unknown",
                error_category="timeout",
            )
            seconds = gateway.config.model.execution.timeout_seconds
            calls = presentation.dispatched
            result = ToolResult(
                content=f"Execution timed out after {seconds:g} seconds (execution."
                "timeout_seconds); "
                + (
                    "no tool call was dispatched, so no outcome is unknown."
                    if not calls
                    else f"{calls} tool call{'s were' if calls > 1 else ' was'} dispatched; "
                    "their outcomes are unknown. Do not replay."
                ),
                is_error=True,
            )
        except asyncio.CancelledError:
            gateway.note_failure(asyncio.CancelledError())
            log_event(
                gateway.logger,
                "execution_cancelled",
                level=logging.WARNING,
                request_id=request_id,
                tool="execute",
                outcome="unknown",
                error_category="cancelled",
            )
            task = asyncio.current_task()
            if task in gateway.operations.draining:
                gateway.operations.draining.discard(task)
                assert task is not None
                task.uncancel()
                raise ToolError(
                    "Execution cancelled; dispatched call outcomes are unknown. Do not replay."
                ) from None
            raise
        except ToolError as exc:
            gateway.note_failure(exc, fallback="config")
            result = ToolResult(content=gateway.protection.redact(str(exc)), is_error=True)
        finally:
            gateway.deadline.reset(deadline_token)
            gateway.catalog_scope.reset(scope_token)
            gateway.sandbox.presentation.reset(presentation_token)
            gateway.sandbox.selected.reset(session_token)
            gateway.sandbox.throwaway.reset(throwaway_token)
        log_event(
            gateway.logger,
            "execution_completed",
            request_id=request_id,
            tool="execute",
            duration=time.monotonic() - start,
            outcome="error" if result.is_error else "success",
        )
        if result.is_error and gateway.failure_context.get():
            result = result.model_copy(
                update={"meta": {**(result.meta or {}), "onetool": gateway.failure_context.get()}}
            )
        result = gateway.sandbox.compose(gateway.protection.sanitize_error(result), presentation)
        result = gateway.protection.protect_result(result)
        presentation.value = gateway.protection.protect_value(presentation.value)
        # Each read_image block the value returns goes out as a real MCP image, after the text.
        return await images.attach(
            gateway, await self.reply(result, presentation), presentation.value
        )

    async def reply(self, result: ToolResult, presentation: Presentation) -> ToolResult:
        """The execute reply's text, bounded: inline, or a receipt for the stored result."""
        gateway = self.gateway
        # With prints, notices or a chosen format the reply is text only: a client may show
        # structured content alone (Claude Code does), taking the text for a copy of it.
        # A stored result keeps its structured content for queries.
        sent = (
            result.model_copy(update={"structured_content": None})
            if presentation.format != "json" or presentation.notices or presentation.output()
            else result
        )
        if sent is result:
            bounded = await gateway.results.store_result(result, native=presentation.value)
            if bounded is not result:
                return bounded  # The receipt or error; the result is encoded only once.
        elif len(encoded(sent)) > gateway.results.cap:
            return await gateway.results.store_result(result, force=True, native=presentation.value)
        rendered = gateway.sandbox.render(sent, presentation)
        if rendered is not sent:  # New text from printed output; the rest is protected.
            rendered = gateway.protection.protect_result(rendered)
        if presentation.format != "json" and len(encoded(rendered)) > gateway.results.cap:
            return await gateway.results.store_result(result, force=True, native=presentation.value)
        return rendered


class Gateway:
    def __init__(
        self,
        config: LoadedConfig,
        logger: logging.Logger,
        redact: Redactor,
        identity: Identity,
        shared: SharedGateway | None = None,
        *,
        lookup_only: bool = False,
    ):
        self.config = config
        self.shared = shared  # Serving many clients over HTTP, not one over stdio
        # A CLI lookup with no gateway running: answer from saved tool lists, connect nothing.
        self.lookup_only = lookup_only
        self.folder = os.getcwd()  # The folder OneTool started in: a private gateway's project
        # A private gateway's ${ONETOOL_CLIENT}: one ID for its one client, made at start.
        self.client_id = secrets.token_hex(8)
        self.logger = logger
        self.protection = Protection(self, redact)
        self.identity = identity  # The client, for log lines and usage records
        self.start_time = datetime.now(UTC).isoformat()
        self.revision = 1
        self.deadline: ContextVar[float | None] = ContextVar("execution_deadline", default=None)
        # How an upstream call was made: "python" inside execute, else "direct".
        self.call_path: ContextVar[str] = ContextVar("call_path", default="direct")
        self.request_id: ContextVar[str] = ContextVar("request_id", default="-")
        self.failure_context: ContextVar[dict[str, str] | None] = ContextVar(
            "failure_context", default=None
        )
        self.last_failure: dict[str, str] | None = None
        self.reconnect = False  # A re-read changed what the client lists
        self.catalog_allowed: ContextVar[bool] = ContextVar("catalog_allowed", default=False)
        # A prompt or resource request: FastMCP lists tools for it too, to build Prefab
        # renderer resources. Those lists read no server, so the request starts none.
        self.prompt_or_resource: ContextVar[bool] = ContextVar("prompt_or_resource", default=False)
        # A background read of a server's listings, only to cache them: its failure is not
        # the server's.
        self.caching: ContextVar[bool] = ContextVar("caching", default=False)
        # The servers one execution's code names; None lists every enabled server.
        self.catalog_scope: ContextVar[set[str] | None] = ContextVar("catalog_scope", default=None)
        self.results = ResultFiles(
            logger,
            config.model.execution.max_output_bytes,
            config.runtime / "results",
            protect=self.protection.protect_value,
            owner=identity.caller_id,
        )
        self.operations = Operations(self)
        self.usage = Usage(self)
        self.backends = self.build_backends(config)
        self.protection.refresh()
        self.sandbox = OneToolSandbox(self)
        self.reports = Status(self)

        self.discovery = Discovery(self)
        self.llm = Llm(self)
        # OneTool's own Python functions, by the config that decides which ot_util functions
        # code may call: a reload can add or remove one.
        self.described: dict[tuple[str, ...], dict[str, dict[str, Any]]] = {}

        self.preflight = Preflight(self)
        execution = config.model.execution
        code = FastMCP(
            "tools",
            providers=[Catalog(self)],
            transforms=[
                CodeMode(
                    sandbox_provider=self.sandbox,
                    discovery_tools=[
                        self.discovery.search_factory,
                        self.discovery.help_factory,
                        self.preflight.factory,
                    ],
                    execute_description=EXECUTE_DESCRIPTION,
                    max_tool_calls=execution.max_tool_calls,
                    wall_clock_timeout_secs=execution.timeout_seconds,
                ),
                ClientHints(self),
            ],
        )
        code.provider_error_strategy = "raise"
        self.server = FastMCP(
            "OneTool",
            version=__version__,
            instructions=self.instructions(),
            lifespan=self.run_lifespan,
            middleware=[GatewayCalls(self)],
            auth=shared.auth if shared is not None else None,
        )
        self.server.provider_error_strategy = "raise"
        self.server.mount(code)
        self.server.add_transform(Descriptions(self))
        self.listing = Listed(self)
        self.server.add_provider(self.listing)
        admin: list[tuple[Callable[..., Any], str]] = [
            (self.get_status, "onetool_get_status"),
            (self.reload, "onetool_reload"),
            (self.manage_servers, "onetool_manage_servers"),
            (self.read_results, "onetool_read_results"),
            (self.manage_results, "onetool_manage_results"),
        ]
        for function, name in admin:
            self.server.tool(
                function,
                name=name,
                meta=client_hints(config, name) or None,
                annotations=mt.ToolAnnotations(read_only_hint=True) if name in READ_ONLY else None,
            )

    def server_of(self, tool: str) -> str | None:
        """The configured server whose namespace prefixes this tool name, longest first."""
        found = split(tool, self.backends)
        return found[0] if found else None

    def note_failure(self, exc: BaseException, *, fallback: str = "unavailable") -> dict[str, str]:
        data = failure_details(exc, fallback=fallback)
        self.last_failure = data
        context = self.failure_context.get()
        if context is not None:
            context.update(data)
        return data

    def with_arguments(self, name: str, error: str) -> str:
        """A compact or name-only listed tool's argument error carries its full arguments."""
        if self.listing.detail(name) not in {"compact", "name"} or not ARGUMENT_ERROR.search(error):
            return error
        tool = next(
            (
                tool
                for tool in self.backends[self.server_of(name) or ""].tools or ()
                if tool.name == name
            ),
            None,
        )
        if tool is None:
            return error
        return f"{error}\nArguments of {name}: {json.dumps(tool.parameters, separators=(',', ':'))}"

    def caller(self, context: MiddlewareContext[Any]) -> Caller | None:
        """A shared gateway's caller, from the request's client and project headers."""
        if self.shared is None:
            return None
        headers = get_http_headers(include={CLIENT_HEADER, PROJECT_HEADER})
        client_id = headers.get(CLIENT_HEADER, "url")
        project = headers.get(PROJECT_HEADER) or None
        if not CLIENT_ID.fullmatch(client_id):
            raise MCPError(mt.INVALID_PARAMS, "invalid client ID")
        if project is not None and not (os.path.isabs(project) and os.path.isdir(project)):
            raise MCPError(
                mt.INVALID_PARAMS, "the project folder must be an existing absolute folder"
            )
        roots = self.config.model.shared.project_roots
        if project is not None and roots is not None:
            folder = Path(project).resolve()
            if not any(folder.is_relative_to(Path(root).resolve()) for root in roots):
                raise MCPError(
                    mt.INVALID_PARAMS, "the project folder is outside shared.project_roots"
                )
        ctx = context.fastmcp_context
        params = ctx.session.client_params if ctx is not None else None
        name = params.client_info.name if params is not None else None
        return self.identity.enter(client_id, project, name, time.time())

    def note_client(self, context: MiddlewareContext[Any]) -> None:
        """Log the client once: its name, version and protocol, from public request state."""
        ctx = context.fastmcp_context
        params = ctx.session.client_params if ctx is not None else None
        if params is None or self.shared is not None:
            return
        client = (params.client_info.name, params.client_info.version, params.protocol_version)
        if client != self.identity.client:
            self.identity.client = client
            log_event(
                self.logger,
                "client_connected",
                client=client[0],
                client_version=client[1],
                protocol=client[2],
            )

    def set_log_level(self, level: Any) -> None:
        """Honour the client's logging/setLevel for OneTool's own log, at run time."""
        names = {"debug": "DEBUG", "info": "INFO", "notice": "INFO", "warning": "WARNING"}
        name = names.get(str(level), "ERROR")
        self.logger.setLevel(name)
        log_event(self.logger, "log_level_changed", log_level=name, kind="client")

    def apply_log_level(self) -> None:
        name = log_level(self.config)
        if logging.getLevelName(self.logger.level) != name:
            self.logger.setLevel(name)
            log_event(self.logger, "log_level_changed", log_level=name, kind="config")

    async def announce_list_change(self) -> None:
        """Tell the client its tool list changed, on either protocol era where possible."""
        await self.server.notify_tools_changed()
        try:
            await get_context().send_notification(mt.ToolListChangedNotification())
        except RuntimeError:
            pass  # No request in flight, so only listen streams hear it.

    def call_form(self) -> str:
        return (
            "for a server named foo: await foo.<tool>(arg=value), with the server name, a dot "
            "and the tool name as search shows it; await call_tool(exact_name, arguments) for "
            "names that are not Python names"
        )

    def instructions(self) -> str:
        servers = self.config.model.servers
        text = self.config.model.instructions
        lines = [
            f"- {name}: {server.description}" if server.description else f"- {name}"
            for name, server in servers.items()
            if server.enabled
        ]
        if lines:
            text += "\n\nServers:\n" + "\n".join(lines)
        if disabled := [name for name, server in servers.items() if not server.enabled]:
            text += "\n\nDisabled: " + ", ".join(disabled)
        if listed := helper_summary(self.config.path, set(servers)):
            text += "\n\n" + listed
        sections = [
            f"## {name}\n{server.instructions}"
            for name, server in servers.items()
            if server.enabled and server.instructions
        ]
        return cast(
            str,
            self.protection.protect_value(
                text
                + ("\n\nMCP Server Instructions\n\n" + "\n\n".join(sections) if sections else "")
            ),
        )

    def build_backends(self, config: LoadedConfig) -> dict[str, Backend]:
        return {name: Backend(self, name, server) for name, server in config.model.servers.items()}

    @asynccontextmanager
    async def run_lifespan(self, server: FastMCP[Any]) -> AsyncIterator[None]:
        log_event(
            self.logger,
            "gateway_started",
            count=len(self.backends),
            log_level=log_level(self.config),
        )
        self.results.sweep()
        await self.sandbox.open()
        # any_llm imported in the background now, so the first ot_util.llm call rarely waits.
        warm = (
            asyncio.create_task(asyncio.to_thread(importlib.import_module, "any_llm"))
            if self.config.model.llm is not None
            else None
        )
        expiry = asyncio.create_task(self.expire_instances()) if self.shared else None
        try:
            yield
        finally:
            if expiry is not None:
                expiry.cancel()
            if warm is not None:
                await asyncio.gather(warm, return_exceptions=True)
            self.operations.accepting = False
            try:
                # Room for an instance's `on_close` command after its connection closes.
                async with asyncio.timeout(5 + ON_CLOSE_SECONDS):
                    await self.close_backends()
            finally:
                await self.sandbox.close()
                self.results.close()
                log_event(self.logger, "gateway_stopped")

    async def expire_instances(self) -> None:
        """Close the project and client instances of servers, and the Python sessions, no
        client has used lately."""
        while True:
            idle = self.config.model.shared.instance_idle_seconds
            await asyncio.sleep(min(60, idle / 2))
            # One failure must not end expiry for the gateway's life; the next round retries.
            try:
                for backend in list(self.backends.values()):
                    await backend.expire(idle)
                await self.sandbox.expire(self.config.model.session.idle_seconds)
            except Exception as exc:
                log_event(
                    self.logger,
                    "expiry_failed",
                    level=logging.WARNING,
                    error_category=type(exc).__name__,
                )

    async def close_backends(self) -> None:
        await asyncio.gather(*(backend.close() for backend in self.backends.values()))

    async def client_left(self, client_id: str) -> None:
        """An attach client's connection closed: its `share: client` instances close now,
        running `on_close`. Its Python session stays until session idle expiry."""
        await asyncio.gather(*(backend.depart(client_id) for backend in self.backends.values()))

    async def get_status(
        self,
        check: Annotated[
            str | None, Field(description="A module name to test importing in the sandbox")
        ] = None,
        detail: Annotated[
            Literal["summary", "full"],
            Field(
                description="summary: role, clients, server states, session and last failure; "
                "full adds sandbox limits and imports, versions, config and usage"
            ),
        ] = "summary",
    ) -> dict[str, Any]:
        """Role, shared gateway and clients, server state and instances, last failure and
        the Python session; detail="full" adds limits, imports, versions, config and usage.

        Connects to no server.
        """
        probe = [check] if check else PROBED if detail == "full" else []
        imports = await self.sandbox.probe_imports(probe) if probe else None
        return await self.reports.status_report(imports, detail)

    async def reload(self) -> dict[str, object]:
        """Reread the config file, then reset every server and the Python session.

        logging.level applies at once; changed execution, session, client_hints, logging.file
        or logging.format settings need a process restart.
        """
        return await self.operations.reload()

    @property
    def own_functions(self) -> dict[str, dict[str, Any]]:
        """OneTool's own Python functions, described from the code; help and describe_tool."""
        key = tuple(sorted(self.withheld))
        if key not in self.described:
            self.described[key] = own_functions(self)
        return self.described[key]

    @property
    def withheld(self) -> dict[str, str]:
        """Each ot_util function code may not call, with why: preflight refuses it by name."""
        return withheld(self)

    async def read_results(
        self,
        action: Annotated[str, Field(json_schema_extra={"enum": list(READ_ACTIONS)})],
        handle: Annotated[
            str | None, Field(description="The receipt's handle; not needed for list")
        ] = None,
        *,
        offset: Annotated[int, Field(description="read: lines to skip")] = 0,
        limit: Annotated[int, Field(description="read: lines; grep: matches; 1 to 500")] = 100,
        tail: Annotated[bool, Field(description="read: count lines from the end")] = False,
        pattern: Annotated[str | None, Field(description="grep: a regular expression")] = None,
        context: Annotated[int, Field(description="grep: lines around each match")] = 0,
        case_sensitive: Annotated[bool, Field(description="grep: match case exactly")] = False,
        timeout_seconds: Annotated[
            float, Field(description="grep: stop a slow pattern after this many seconds")
        ] = 1,
        expression: Annotated[str | None, Field(description="query: a JMESPath expression")] = None,
        select: Annotated[
            str | None, Field(description='slice: "N:M" lines, "#N" section, or heading text')
        ] = None,
    ) -> dict[str, Any]:
        """Read or search results stored by this gateway process, by handle.

        A result over the inline cap arrives as a receipt with a handle; never rerun the call
        that produced it.
        """
        if action not in READ_ACTIONS:
            raise ToolError("Unknown action; use " + ", ".join(READ_ACTIONS))
        data = await self.results.action(
            action,
            handle,
            offset=offset,
            limit=limit,
            tail=tail,
            pattern=pattern,
            context=context,
            case_sensitive=case_sensitive,
            timeout_seconds=timeout_seconds,
            expression=expression,
            select=select,
        )
        return self.results.fit(cast(dict[str, Any], self.protection.protect_value(data)))

    async def manage_results(
        self,
        action: Annotated[str, Field(json_schema_extra={"enum": list(MANAGE_ACTIONS)})],
        handle: Annotated[
            str | None, Field(description="The result to delete; not needed for purge")
        ] = None,
    ) -> dict[str, Any]:
        """Delete one stored result, or purge every result of this client."""
        if action not in MANAGE_ACTIONS:
            raise ToolError("Unknown action; use " + ", ".join(MANAGE_ACTIONS))
        return await self.results.action(action, handle)

    async def manage_servers(
        self,
        action: Annotated[str, Field(json_schema_extra={"enum": list(SERVER_ACTIONS)})],
        name: Annotated[
            str | None,
            Field(description="Server name; refresh and restart take every server without one"),
        ] = None,
    ) -> dict[str, Any]:
        """Enable, disable, restart or refresh a server.

        Disable and restart interrupt that server's running calls. Refresh rereads a server's
        tool list, or every server's with no name. The config file is not edited. help and
        onetool_get_status show a server's state and detail.
        """
        return await self.operations.manage_servers(action, name)


@contextmanager
def build_gateway(
    config: LoadedConfig, stderr_level: int = logging.NOTSET, *, lookup_only: bool = False
) -> Iterator[Gateway]:
    """The gateway as `onetool serve` builds it, with its log sinks, ready for a transport."""
    with configure_logging(config, stderr_level) as (logger, redact, identity):
        yield Gateway(config, logger, redact, identity, lookup_only=lookup_only)


def stop_on_sigterm() -> None:
    """Turn SIGTERM into KeyboardInterrupt, so a "please stop" runs the same shutdown as
    Ctrl-C: servers close and `on_close` runs."""

    def stop(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)


def serve(config: LoadedConfig, notice: Unavailable | None = None) -> None:
    """A private gateway for one stdio client; `notice` says why it is not shared."""
    stop_on_sigterm()
    with build_gateway(config) as gateway:
        if notice is not None:
            log_event(
                gateway.logger,
                "gateway_private",
                level=logging.WARNING,
                transport="stdio",
                error_category=notice.category,
                version=__version__,
                gateway_version=notice.gateway_version,
            )
        gateway.server.run(transport="stdio", show_banner=False, log_level="CRITICAL")


def serve_shared(config: LoadedConfig, *, auto_started: bool = False) -> None:
    """Serve every client over Streamable HTTP on 127.0.0.1, behind a per-start token,
    until stopped or idle for `shared.gateway_idle_seconds`."""
    # uvicorn shuts down gracefully on SIGTERM, then raises it again; as an exception
    # instead of the default exit, this cleanup still runs.
    stop_on_sigterm()
    with configure_logging(config) as (logger, redact, identity):
        shared = SharedGateway(
            config.runtime, logger, auto_started=auto_started, config_hash=config_hash(config)
        )
        try:
            gateway = Gateway(config, logger, redact, identity, shared)
            log_event(
                logger,
                "gateway_shared",
                transport="http",
                kind="auto_started" if auto_started else "started",
            )
            if auto_started:
                quiet_stderr()
            shared.serve(
                gateway.server.http_app(transport="http", host_origin_protection=True),
                config.model.shared.gateway_idle_seconds,
                gateway.client_left,
            )
        finally:
            shared.close()


def serve_attached(config: LoadedConfig) -> None:
    """Relay this stdio client to the shared gateway, starting one when none runs; serve
    it privately, with one notice, when that fails."""
    try:
        info = ensure(config)
    except Unavailable as exc:
        serve(config, exc)
        return
    stop_on_sigterm()
    with configure_logging(config) as (logger, _, _):
        if stale(info, config):
            log_event(logger, "gateway_config_stale", level=logging.WARNING, detail=STALE_CONFIG)
        attach_proxy(config, info, logger).run(
            transport="stdio", show_banner=False, log_level="CRITICAL"
        )


async def call_once(
    config: LoadedConfig,
    tool: str,
    arguments: dict[str, Any],
    *,
    lookup_only: bool = False,
    throwaway: bool = False,
) -> mt.CallToolResult:
    """One tool call to a private gateway in this process, for `onetool execute` when no
    shared gateway runs; it pays the full start-up. A lookup (`search`, `info`) starts
    nothing and answers from the saved tool lists."""
    # Only warnings and errors on stderr: the shell caller reads it beside the result.
    with build_gateway(config, logging.WARNING, lookup_only=lookup_only) as gateway:
        log_event(gateway.logger, "gateway_private", transport="memory")
        async with Client(gateway.server, client_info=cli_client()) as client:
            meta = {THROWAWAY: True} if throwaway else None
            result: mt.CallToolResult = await client.call_tool_mcp(tool, arguments, meta=meta)
            return result
