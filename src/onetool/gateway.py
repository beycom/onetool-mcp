"""One process, native proxy providers and CodeMode. No execution engine.

The small catalog and lifecycle stand-ins correspond to the upstream gap drafts in
planning/features/done/[gateway]-v4/upstream-gaps.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Annotated, Any, cast

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.experimental.transforms.code_mode import CodeMode
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms import Transform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.tool_transform import forward
from mcp import types as mt
from pydantic import Field

from onetool import __version__
from onetool.backend import (
    Backend,
)
from onetool.catalog import Catalog
from onetool.config import LoadedConfig
from onetool.diagnostics import (
    Identity,
    Redactor,
    event,
    failure_details,
    log_level,
    logging_context,
    span,
)
from onetool.discovery import Discovery, compact
from onetool.listing import Listed
from onetool.names import matches
from onetool.operations import SERVER_ACTIONS, Operations
from onetool.preflight import Preflight
from onetool.results import ACTIONS, ResultFiles, encoded
from onetool.sandbox import (
    EXECUTE_DESCRIPTION,
    PROBED,
    UNSUPPORTED,
    OneToolSandbox,
    Presentation,
)
from onetool.usage import Usage

# Words in an upstream error that mean the arguments were wrong.
ARGUMENT_ERROR = re.compile(
    r"argument|parameter|required|missing|validation|invalid|unexpected|field", re.IGNORECASE
)
READ_ONLY = {"search", "help", "check", "onetool_status"}
LARGE_RESULTS = {"execute", "onetool_results"}


def client_hints(config: LoadedConfig, name: str) -> dict[str, Any]:
    """Claude Code hints: load OneTool's few tools eagerly; keep bounded results inline."""
    if not config.model.client_hints:
        return {}
    meta: dict[str, Any] = {"anthropic/alwaysLoad": True}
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
            tool.model_copy(
                update={
                    "description": texts[tool.name].replace("{example}", self.gateway.example())
                }
            )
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

    def with_reset(self, tool: Tool) -> Tool:
        """Add `reset` to execute's arguments; GatewayCalls acts on it before the call."""
        if self.execute is None or self.execute[0] is not tool:

            async def execute(
                code: Annotated[str, Field(description="Python async code to run")],
                reset: Annotated[
                    bool,
                    Field(description="Discard the persistent Python session before running"),
                ] = False,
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
        if tool.name == "execute" and self.gateway.config.model.session.enabled:
            tool = self.with_reset(tool)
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
        name = (
            context.message.get("name", "")
            if isinstance(context.message, dict)
            else getattr(context.message, "name", "")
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
        gateway.note_client(context)
        if context.method == "logging/setLevel":
            gateway.set_log_level(getattr(context.message, "level", None))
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
            event(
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
        with span(self.gateway.logger, "tools_listed") as fields:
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
                try:
                    result = await call_next(context)
                except ToolError as exc:
                    raise ToolError(
                        gateway.with_arguments(context.message.name, str(exc))
                    ) from None
                if result.is_error:
                    text = "\n".join(
                        block.text for block in result.content if isinstance(block, mt.TextContent)
                    )
                    extended = gateway.with_arguments(context.message.name, text)
                    if extended != text:
                        result = result.model_copy(
                            update={"content": [mt.TextContent(type="text", text=extended)]}
                        )
                event(
                    gateway.logger,
                    "request_completed",
                    request_id=request_id,
                    tool=context.message.name,
                    outcome="error" if result.is_error else "success",
                    duration=time.monotonic() - start,
                )
                return gateway.protect_result(gateway.sanitize_error(result))
            if (context.message.arguments or {}).get("reset") is True:
                await gateway.sandbox.reset("reset was requested")
            deadline = time.monotonic() + gateway.config.model.execution.timeout_seconds
            deadline_token = gateway.deadline.set(deadline)
            scope_token = gateway.catalog_scope.set(None)
            presentation = Presentation(gateway.config.model.execution.max_output_bytes)
            presentation_token = gateway.sandbox.presentation.set(presentation)
            try:
                async with gateway.operations.execution(), asyncio.timeout_at(deadline):
                    result = await call_next(context)
            except TimeoutError:
                gateway.note_failure(TimeoutError())
                event(
                    gateway.logger,
                    "execution_timeout",
                    level=logging.WARNING,
                    request_id=request_id,
                    tool="execute",
                    outcome="unknown",
                    error_category="timeout",
                )
                result = ToolResult(
                    content=(
                        "Execution timed out; dispatched call outcomes are unknown. Do not replay."
                    ),
                    is_error=True,
                )
            except asyncio.CancelledError:
                gateway.note_failure(asyncio.CancelledError())
                event(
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
                result = ToolResult(content=gateway.redact(str(exc)), is_error=True)
            finally:
                gateway.deadline.reset(deadline_token)
                gateway.catalog_scope.reset(scope_token)
                gateway.sandbox.presentation.reset(presentation_token)
            event(
                gateway.logger,
                "execution_completed",
                request_id=request_id,
                tool="execute",
                duration=time.monotonic() - start,
                outcome="error" if result.is_error else "success",
            )
            if result.is_error and gateway.failure_context.get():
                result = result.model_copy(
                    update={
                        "meta": {**(result.meta or {}), "onetool": gateway.failure_context.get()}
                    }
                )
            result = gateway.sandbox.compose(gateway.sanitize_error(result), presentation)
            result = gateway.protect_result(result)
            presentation.value = gateway.protect_value(presentation.value)
            bounded = gateway.results.bound(result, native=presentation.value)
            if bounded is not result:
                return bounded  # Reuse the first receipt/error; never retain the same result twice.
            rendered = gateway.sandbox.render(bounded, presentation)
            if rendered is not bounded:  # New text from printed output; the rest is protected.
                rendered = gateway.protect_result(rendered)
            if presentation.format != "json" and len(encoded(rendered)) > gateway.results.cap:
                return gateway.results.bound(result, force=True, native=presentation.value)
            return rendered
        finally:
            gateway.request_id.reset(token)
            gateway.failure_context.reset(failure_token)


class Gateway:
    def __init__(self, config: LoadedConfig, logger: logging.Logger, redact: Redactor):
        self.config = config
        self.logger = logger
        self.redact = redact
        self.protector = Redactor(())  # Secrets-file values, kept out of every result.
        self.start_time = datetime.now(UTC).isoformat()
        self.revision = 1
        self.deadline: ContextVar[float | None] = ContextVar("execution_deadline", default=None)
        self.request_id: ContextVar[str] = ContextVar("request_id", default="-")
        self.failure_context: ContextVar[dict[str, str] | None] = ContextVar(
            "failure_context", default=None
        )
        self.last_failure: dict[str, str] | None = None
        self.reconnect = False  # A re-read changed what the client lists
        self.client: tuple[str, str, str] | None = None
        self.catalog_allowed: ContextVar[bool] = ContextVar("catalog_allowed", default=False)
        # A prompt or resource request: FastMCP lists tools for it too, to build Prefab
        # renderer resources. Those lists read no server, so the request starts none.
        self.prompt_or_resource: ContextVar[bool] = ContextVar("prompt_or_resource", default=False)
        # The servers one execution's code names; None lists every enabled server.
        self.catalog_scope: ContextVar[set[str] | None] = ContextVar("catalog_scope", default=None)
        self.results = ResultFiles(
            logger,
            config.model.execution.max_output_bytes,
            config.path.parent / "runtime" / "results",
            protect=self.protect_value,
        )
        self.operations = Operations(self)
        self.stats = Usage(self)
        self.backends = self.build_backends(config)
        self.sandbox = OneToolSandbox(self)

        self.discovery = Discovery(self)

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
                    execute_description=EXECUTE_DESCRIPTION.replace("{example}", self.example()),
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
            lifespan=self.lifespan,
            middleware=[GatewayCalls(self)],
        )
        self.server.provider_error_strategy = "raise"
        self.server.mount(code)
        self.server.add_transform(Descriptions(self))
        self.listing = Listed(self)
        self.server.add_provider(self.listing)
        admin: list[tuple[Callable[..., Any], str]] = [
            (self.status, "onetool_status"),
            (self.reload, "onetool_reload"),
            (self.servers, "onetool_servers"),
            (self.result_action, "onetool_results"),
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
        owners = [name for name in self.backends if tool.startswith(name + "_")]
        return max(owners, key=len) if owners else None

    def note_failure(self, exc: BaseException, *, fallback: str = "unavailable") -> dict[str, str]:
        data = failure_details(exc, fallback=fallback)
        self.last_failure = data
        context = self.failure_context.get()
        if context is not None:
            context.update(data)
        return data

    def variable_snapshots(self) -> list[Any]:
        snapshots = [self.config.variables]
        snapshots.extend(
            backend.loaded_config.variables for backend in getattr(self, "backends", {}).values()
        )
        return [snapshot for snapshot in snapshots if snapshot is not None]

    def refresh_redaction(self) -> None:
        values = set(self.config.secret_values)
        for snapshot in self.variable_snapshots():
            values.update(snapshot.masks)
        self.redact.values = tuple(sorted(values, key=len, reverse=True))

    def protect_value(self, value: Any) -> Any:
        protected = {
            secret for snapshot in self.variable_snapshots() for secret in snapshot.protected
        }
        if not protected:
            return value
        redact = self.protector
        redact.values = tuple(sorted(protected, key=len, reverse=True))  # Recompiles on change.

        def clean(item: Any) -> Any:
            if isinstance(item, str):
                return redact(item)
            if isinstance(item, list):
                return [clean(part) for part in item]
            if isinstance(item, dict):
                handle = item.get("handle")
                owned = isinstance(handle, str) and handle in self.results.entries
                return {
                    clean(key): (
                        part if owned and key in {"handle", "path", "sha256"} else clean(part)
                    )
                    for key, part in item.items()
                }
            return item

        return clean(value)

    def protect_result(self, result: ToolResult) -> ToolResult:
        return result.model_copy(
            update={
                "content": [
                    block.model_copy(update={"text": self.protect_value(block.text)})
                    if isinstance(block, mt.TextContent)
                    else block
                    for block in result.content
                ],
                "structured_content": self.protect_value(result.structured_content),
                "meta": self.protect_value(result.meta),
            }
        )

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

    def note_client(self, context: MiddlewareContext[Any]) -> None:
        """Log the client once: its name, version and protocol, from public request state."""
        ctx = context.fastmcp_context
        params = ctx.session.client_params if ctx is not None else None
        if params is None:
            return
        client = (params.client_info.name, params.client_info.version, params.protocol_version)
        if client != self.client:
            self.client = client
            for handler in self.logger.handlers:
                for item in handler.filters:
                    if isinstance(item, Identity):
                        item.client = client[0]
            event(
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
        event(self.logger, "log_level_changed", log_level=name, kind="client")

    def apply_log_level(self) -> None:
        name = log_level(self.config)
        if logging.getLevelName(self.logger.level) != name:
            self.logger.setLevel(name)
            event(self.logger, "log_level_changed", log_level=name, kind="config")

    async def announce_list_change(self) -> None:
        """Tell the client its tool list changed, on either protocol era where possible."""
        await self.server.notify_tools_changed()
        try:
            await get_context().send_notification(mt.ToolListChangedNotification())
        except RuntimeError:
            pass  # No request in flight, so only listen streams hear it.

    def proxy_warnings(self) -> list[str]:
        proxied = self.listing.proxied()
        # A server disabled, removed or switched to code mode since it was left out is not.
        current = {backend.name for backend in proxied}
        warnings = [
            f"{name}: {text}" for name, text in self.listing.warnings.items() if name in current
        ]
        for backend in proxied:
            if backend.tools is None:
                continue
            names = [
                (
                    tool.name[len(backend.name) + 1 :],
                    backend.renamed.get(tool.name[len(backend.name) + 1 :]),
                )
                for tool in backend.tools
            ]
            for rule in backend.config.proxy or ():
                if not any(matches(rule, new, old or new) for new, old in names):
                    warnings.append(f"{backend.name}: proxy matches no allowed tool: {rule}")
        return warnings

    def example(self) -> str:
        """A call line with a real configured server name, never the word `server`."""
        names = [name for name, backend in self.backends.items() if backend.enabled]
        return f"await {names[0] if names else 'github'}.<tool>(arg=value)"

    def usage(self) -> str:
        return (
            f"{self.example()}, with the server name, a dot and the tool name as search shows "
            "it; await call_tool(exact_name, arguments) for names that are not Python names"
        )

    def instructions(self) -> str:
        text = self.config.model.instructions.replace("{example}", self.example())
        lines = [
            f"- {name}: {server.description}" if server.description else f"- {name}"
            for name, server in self.config.model.servers.items()
            if server.enabled
        ]
        if lines:
            text += "\n\nServers:\n" + "\n".join(lines)
        sections = [
            f"## {name}\n{server.instructions}"
            for name, server in self.config.model.servers.items()
            if server.enabled and server.instructions
        ]
        return cast(
            str,
            self.protect_value(
                text
                + ("\n\nMCP Server Instructions\n\n" + "\n\n".join(sections) if sections else "")
            ),
        )

    def build_backends(self, config: LoadedConfig) -> dict[str, Backend]:
        return {name: Backend(self, name, server) for name, server in config.model.servers.items()}

    @asynccontextmanager
    async def lifespan(self, server: FastMCP[Any]) -> AsyncIterator[None]:
        event(
            self.logger,
            "gateway_started",
            count=len(self.backends),
            log_level=log_level(self.config),
        )
        self.results.sweep()
        await self.sandbox.open()
        try:
            yield
        finally:
            self.operations.accepting = False
            try:
                async with asyncio.timeout(5):
                    await self.close_backends()
            finally:
                await self.sandbox.close()
                self.results.close()
                event(self.logger, "gateway_stopped")

    async def close_backends(self) -> None:
        await asyncio.gather(*(backend.close() for backend in self.backends.values()))

    def sanitize_error(self, result: ToolResult) -> ToolResult:
        if not result.is_error:
            return result

        # Error text can contain configured credential values supplied by a backend.
        def clean(value: Any) -> Any:
            if isinstance(value, str):
                return self.redact(value)
            if isinstance(value, list):
                return [clean(item) for item in value]
            if isinstance(value, dict):
                return {self.redact(key): clean(item) for key, item in value.items()}
            return value

        content = [
            block.model_copy(update={"text": self.redact(block.text)})
            if isinstance(block, mt.TextContent)
            else block
            for block in result.content
        ]
        return result.model_copy(
            update={
                "content": content,
                "structured_content": clean(result.structured_content),
                "meta": clean(result.meta),
            }
        )

    async def status(
        self,
        check: Annotated[
            str | None, Field(description="A module name to test importing in the sandbox")
        ] = None,
    ) -> dict[str, Any]:
        """Gateway and server state, last failure, sandbox limits and which modules import.

        Connects to no server.
        """
        imports = await self.sandbox.probe_imports([check] if check else PROBED)
        return await self.status_report(imports)

    async def status_report(self, imports: dict[str, bool] | None = None) -> dict[str, Any]:
        """The status snapshot with its usage section, which reads the usage file."""
        data = self.status_snapshot(imports)
        data["usage"] = self.protect_value(await self.stats.summary())
        return data

    def server_detail(self, name: str) -> dict[str, Any]:
        """One server's status with its instructions, which overviews leave out."""
        backend = self.backends[name]
        return cast(
            dict[str, Any],
            self.protect_value(
                {
                    "server": name,
                    **self.server_status(name),
                    "renamed": backend.renamed or None,
                    "instructions": backend.native_instructions,
                    "instructions_truncated": backend.instructions_truncated or None,
                    "configured_instructions": backend.config.instructions,
                }
            ),
        )

    def server_status(self, name: str) -> dict[str, Any]:
        """One server's state, with empty fields left out. Its renames are in its detail."""
        backend = self.backends[name]
        listed = self.listing.reasons(backend) if self.listing.lists(backend) else None
        return cast(
            dict[str, Any],
            self.protect_value(
                compact(
                    {
                        "transport": backend.config.transport,
                        "configured_enabled": backend.config.enabled,
                        "session_enabled": backend.enabled,
                        "state": backend.state,
                        "tool_count": backend.tool_count,
                        "allowed": f"{len(backend.tools)} of {backend.upstream_count}"
                        if backend.tools is not None and backend.upstream_count is not None
                        else None,
                        "last_error": backend.last_error,
                        "description": backend.config.description,
                        "source": backend.config.source,
                        "warnings": backend.warnings,
                        "mode": self.listing.mode(backend),
                        "fast_start": backend.fast_start,
                        **backend.source,
                        "listed": listed,
                        "failure": backend.failure_info,
                    }
                )
            ),
        )

    def status_snapshot(self, imports: dict[str, bool] | None = None) -> dict[str, Any]:
        warnings = [
            f"{name}: {warning}"
            for name, backend in self.backends.items()
            for warning in backend.warnings
        ]
        warnings.extend(self.proxy_warnings())
        if self.reconnect:
            warnings.append("the listed tools changed; reconnect the client to see them")
        if self.stats.warning:
            warnings.append(self.stats.warning)
        # A server not used yet is not a problem; only a failure or a missing login is.
        troubled = [
            name
            for name, backend in self.backends.items()
            if backend.enabled and backend.state in {"error", "needs_login"}
        ]
        warnings.extend(
            f"{name}: {self.backends[name].state}; use onetool_servers status/enable"
            for name in troubled
        )
        data = {
            "state": "degraded" if troubled else "ok",
            "warnings": warnings,
            "last_failure": self.last_failure,
            "sandbox": {
                "session": self.sandbox.session_status(),
                "imports": imports or dict(self.sandbox.import_cache),
                "unsupported": sorted(UNSUPPORTED),
                "limits": {
                    **self.config.model.execution.model_dump(),
                    "max_memory": self.config.model.session.max_memory_bytes,
                },
            },
            "runtime": {
                "onetool": __version__,
                "fastmcp": version("fastmcp"),
                "mcp": version("mcp"),
                "python": platform.python_version(),
                "os": platform.system(),
                "architecture": platform.machine(),
                "mode": "frozen" if getattr(sys, "frozen", False) else "source",
                "executable": sys.executable,
                "config": str(self.config.path),
                "pid": os.getpid(),
                "start_time": self.start_time,
                "config_revision": self.revision,
            },
            "servers": {name: self.server_status(name) for name in self.backends},
            "config": {
                "execution": self.config.model.execution.model_dump(),
                "logging": {
                    **self.config.model.logging.model_dump(),
                    "current_level": logging.getLevelName(self.logger.getEffectiveLevel()),
                },
                "server_timeouts": {
                    name: backend.config.timeout_seconds for name, backend in self.backends.items()
                },
                "environment": self.config.redacted_env(),
                "sources": [str(source) for source in self.config.sources],
                # Only servers defined in an included file; the rest are in `config`.
                "server_sources": {
                    name: str(source)
                    for name, source in self.config.server_sources.items()
                    if source != self.config.path
                },
                "secrets_file": str(self.config.secrets_path) if self.config.secrets_path else None,
            },
        }
        return cast(dict[str, Any], self.protect_value(data))

    async def reload(self) -> dict[str, object]:
        """Reread the config file, then reset every server and the Python session.

        logging.level applies at once; changed execution, session, client_hints, logging.file
        or logging.format settings need a process restart.
        """
        return await self.operations.reload()

    async def result_action(
        self,
        action: Annotated[str, Field(json_schema_extra={"enum": list(ACTIONS)})],
        handle: str | None = None,
        *,
        value: Annotated[Any, Field(description="write, append: what to store")] = None,
        source: Annotated[str | None, Field(description="write: a label for the result")] = None,
        offset: int = 0,
        limit: int = 100,
        tail: bool = False,
        pattern: Annotated[str | None, Field(description="grep: a regular expression")] = None,
        context: Annotated[int, Field(description="grep: lines around each match")] = 0,
        case_sensitive: bool = False,
        timeout_seconds: float = 1,
        expression: Annotated[str | None, Field(description="query: a JMESPath expression")] = None,
        select: Annotated[
            str | None, Field(description='slice: "N:M" lines, "#N" section, or heading text')
        ] = None,
    ) -> dict[str, Any]:
        """Read, search or manage results stored by this gateway process, by handle.

        A result over the inline cap arrives as a receipt with a handle; never rerun the call
        that produced it.
        """
        data = await self.results.action(
            action,
            handle,
            value=value,
            source=source,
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

        return self.results.fit(cast(dict[str, Any], self.protect_value(data)))

    async def servers(
        self,
        action: Annotated[str, Field(json_schema_extra={"enum": list(SERVER_ACTIONS)})],
        name: Annotated[str | None, Field(description="Server name; not needed for list")] = None,
    ) -> dict[str, Any]:
        """List servers or show one's status; enable, disable, restart or refresh one.

        Disable and restart interrupt that server's running calls. Refresh rereads a server's
        tool list, or every server's with no name. The config file is not edited.
        """
        return await self.operations.servers(action, name)


@contextmanager
def built(config: LoadedConfig) -> Iterator[Gateway]:
    """The gateway as `onetool serve` builds it, with its log sinks, ready for a transport."""
    with logging_context(config) as (logger, redact):
        yield Gateway(config, logger, redact)


def serve(config: LoadedConfig) -> None:
    with built(config) as gateway:
        gateway.server.run(transport="stdio", show_banner=False, log_level="CRITICAL")
