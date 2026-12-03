"""One process, native proxy providers and CodeMode. No execution engine.

The small catalog and lifecycle stand-ins correspond to the upstream gap drafts in
planning/features/done/[gateway]-v4/upstream-gaps.md.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import math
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
from pathlib import Path
from typing import Annotated, Any, cast

import anyio
from fastmcp import FastMCP
from fastmcp.client.auth import OAuth
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.experimental.transforms.code_mode import CodeMode
from fastmcp.mcp_config import MCPConfig
from fastmcp.prompts import Prompt
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers import FastMCPProvider, Provider
from fastmcp.server.providers.proxy import (
    ProxyPrompt,
    ProxyProvider,
    ProxyResource,
    ProxyTemplate,
    StatefulProxyClient,
)
from fastmcp.server.transforms import Namespace, Transform
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.tool_transform import forward
from fastmcp.utilities.versions import VersionSpec
from key_value.aio.stores.keyring import KeyringStore
from mcp import types as mt
from mcp.shared.exceptions import MCPError
from pydantic import Field

from onetool import __version__
from onetool.cache import LISTINGS, ToolCache, fingerprint
from onetool.cache import entry as cache_entry
from onetool.cache import tool as cached_tool
from onetool.config import BasicAuth, HttpServer, LoadedConfig, StdioServer
from onetool.diagnostics import (
    Identity,
    Redactor,
    event,
    failure_details,
    log_level,
    logging_context,
    span,
)
from onetool.discovery import compact
from onetool.listing import Listed
from onetool.names import ToolNames, matches
from onetool.operations import SERVER_ACTIONS, Operations, UnknownOutcome
from onetool.results import ACTIONS, ResultFiles, encoded
from onetool.sandbox import (
    EXECUTE_DESCRIPTION,
    PROBED,
    UNSUPPORTED,
    OneToolSandbox,
    Presentation,
)
from onetool.secrets import secure_keyring
from onetool.usage import Usage, stamp


def interruption(exc: BaseException) -> str | None:
    """Upstream wraps transport exceptions in ToolError; inspect typed causes only."""
    seen: set[int] = set()
    while id(exc) not in seen:
        seen.add(id(exc))
        if (
            isinstance(exc, TimeoutError)
            or isinstance(exc, MCPError)
            and exc.code == mt.REQUEST_TIMEOUT
        ):
            return "timeout"
        if (
            isinstance(exc, ConnectionError)
            or isinstance(exc, MCPError)
            and exc.code == mt.CONNECTION_CLOSED
        ):
            return "connection_lost"
        cause = exc.__cause__ or exc.__context__
        if cause is None:
            return None
        exc = cause
    return None


class StorageUnavailable(ToolError):
    """A safe authentication error, with no credential or upstream payload."""

    category = "authentication"


def oauth_storage(name: str) -> KeyringStore:
    """Check system storage before OAuth can turn a failed read into a new login."""
    import keyring

    try:
        backend = keyring.get_keyring()
        if not secure_keyring(backend):
            raise RuntimeError("no supported secure keyring")
        # KeyringStore swallows read errors. Probe availability without any token write.
        keyring.get_password("onetool-mcp", "storage-availability-check")
    except Exception:
        raise StorageUnavailable(
            f"{name}: OAuth token storage unavailable; configure a system keyring. "
            "No plaintext fallback."
        ) from None
    return KeyringStore(service_name="onetool-mcp")


# Seconds an explicit enable, restart or refresh may spend on a browser login.
LOGIN_SECONDS = 300


class NeedsLogin(ToolError):
    category = "authentication"


class LoginGuard(OAuth):
    """FastMCP's OAuth, with its public browser hook refused unless a login was asked for.

    Search, help and listing never open a browser; an explicit enable does (F16).
    """

    backend: Backend

    async def redirect_handler(self, authorization_url: str) -> None:
        if not self.backend.allow_login:
            event(
                self.backend.gateway.logger,
                "login_refused",
                level=logging.DEBUG,
                server=self.backend.name,
            )
            raise NeedsLogin(self.backend.login_message())
        await super().redirect_handler(authorization_url)


class MetadataClient(StatefulProxyClient[Any]):
    """Observe public metadata while connected; P21 proves context lifetime."""

    observe: Callable[[Any], None]

    async def __aenter__(self) -> Any:
        client = await super().__aenter__()  # type: ignore[no-untyped-call]  # Public upstream hook lacks annotations.
        self.observe(client)
        return client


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


class BackendServer(FastMCP[Any]):
    """FastMCP's proxy forwards an upstream tools/list_changed and then calls this public
    hook; OneTool also forgets the server's kept tool list, so the next use reads it again."""

    backend: Backend

    async def notify_tools_changed(self) -> None:
        self.backend.forget_tools()
        await super().notify_tools_changed()


class CachedProxyProvider(ProxyProvider):
    """A server's prompts, resources and templates from the fast-start cache until it is
    connected, so a listing never starts a server. Fetching or reading one connects it."""

    def __init__(self, backend: Backend):
        # The provider's cache follows OneTool's own list: every list re-reads the server,
        # and calls resolve against the last list, so a call does not re-list.
        super().__init__(backend.get_client, cache_ttl=math.inf)
        self.backend = backend

    async def _list_tools(self) -> Sequence[Tool]:
        # Stand-in for an upstream FastMCP gap: resources/list also lists every tool, to
        # build Prefab renderer resources, which would start the server. Upstream issue
        # draft: planning [gateway]-prompt-listing-starts-servers evidence.
        if self.backend.gateway.prompt_or_resource.get():
            return []
        return await super()._list_tools()

    async def _list_prompts(self) -> Sequence[Prompt]:
        return await self.listing(
            "prompts",
            super()._list_prompts,
            lambda item: ProxyPrompt.from_mcp_prompt(
                self.client_factory, mt.Prompt.model_validate(item), identity=self.identity
            ),
            lambda prompt: prompt.to_mcp_prompt(),
        )

    async def _list_resources(self) -> Sequence[Resource]:
        return await self.listing(
            "resources",
            super()._list_resources,
            lambda item: ProxyResource.from_mcp_resource(
                self.client_factory, mt.Resource.model_validate(item), identity=self.identity
            ),
            lambda resource: resource.to_mcp_resource(),
        )

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        return await self.listing(
            "resource_templates",
            super()._list_resource_templates,
            lambda item: ProxyTemplate.from_mcp_template(
                self.client_factory,
                mt.ResourceTemplate.model_validate(item),
                identity=self.identity,
            ),
            lambda template: template.to_mcp_template(),
        )

    async def listing[T](
        self,
        kind: str,
        live: Callable[[], Awaitable[Sequence[T]]],
        build: Callable[[dict[str, Any]], T],
        wire: Callable[[T], Any],
    ) -> Sequence[T]:
        backend = self.backend
        if backend.connected or not backend.fast_start:
            items = await live()
            backend.listed(
                kind, [wire(item).model_dump(mode="json", by_alias=True) for item in items]
            )
            return items
        return [build(item) for item in backend.cached_listing(kind) or ()]


class Backend:
    def __init__(
        self,
        gateway: Gateway,
        name: str,
        config: StdioServer | HttpServer,
        loaded_config: LoadedConfig | None = None,
    ):
        self.gateway = gateway
        self.name = name
        self.config = config
        self.loaded_config = loaded_config or gateway.config
        self.state = "lazy" if config.enabled else "disabled"
        self.session_enabled: bool | None = None
        self.accepting = True
        self.active: set[asyncio.Task[Any]] = set()
        self.draining: set[asyncio.Task[Any]] = set()
        self.tool_count: int | None = None
        self.last_error: str | None = None
        self.failure_info: dict[str, str] | None = None
        self.native_instructions: str | None = None
        self.instructions_truncated = False
        self.warnings: list[str] = []
        # The server's tools after naming and curation, read once and kept until a refresh.
        self.tools: list[Tool] | None = None
        self.renamed: dict[str, str] = {}  # new name -> the server's own name
        self.upstream_count: int | None = None  # tools the server offers, before allow_tools
        self.former: dict[str, str] = {}  # any earlier spelling -> new name
        self.observed_at: float | None = None
        self.listing = asyncio.Lock()
        self.allow_login = False  # Only an explicit enable, restart or refresh signs in.
        self.cache = ToolCache(self.loaded_config.path.parent, name)
        self.cached: dict[str, Any] | None = None  # The cache the kept list came from, if any
        self.returns: dict[str, str] = {}  # Return shapes of cached tools, by full name
        self.checks: set[asyncio.Task[Any]] = set()
        # Until a re-read is asked for (refresh, enable, restart, a change notice), the
        # first list may come from the cache.
        self.use_cache = True
        self.source: dict[str, str] = {}
        self.observed_once = False
        self.oauth: LoginGuard | None = None
        self.capabilities: dict[str, bool] = {}
        if name in self.loaded_config.server_errors:
            self.state = "error"
            self.last_error = self.loaded_config.server_errors[name]
        self.client: StatefulProxyClient[Any] | None = None
        # Prompts, resources and templates last read from the server, by cache key.
        self.listings: dict[str, list[dict[str, Any]]] = {}
        proxy = BackendServer(
            name,
            providers=[CachedProxyProvider(self)],
            middleware=[BackendCalls(self)],
        )
        proxy.backend = self
        proxy.provider_error_strategy = "raise"
        self.names = ToolNames(self)
        proxy.add_transform(self.names)
        if config.include_tags is not None:
            proxy.enable(tags=set(config.include_tags), only=True)
        if config.exclude_tags is not None:
            proxy.disable(tags=set(config.exclude_tags))
        self.provider = FastMCPProvider(proxy).wrap_transform(Namespace(name))

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected()

    @property
    def enabled(self) -> bool:
        return self.config.enabled if self.session_enabled is None else self.session_enabled

    def get_client(self) -> Any:
        if self.client is None:
            config = self.loaded_config.resolve_server(self.name)
            self.config = config
            self.gateway.refresh_redaction()
            if isinstance(config, StdioServer):
                env = {**os.environ, **config.env} if config.inherit_env else config.env
                target: dict[str, Any] = {
                    "transport": "stdio",
                    "command": config.command,
                    "args": config.args,
                    "cwd": config.cwd,
                    "env": env,
                }
            else:
                target = {"transport": "http", "url": config.url, "headers": config.headers}
                if isinstance(config.auth, BasicAuth):
                    target["headers"] = {**config.headers, "Authorization": config.auth.header()}
                elif config.auth:
                    oauth = LoginGuard(
                        mcp_url=config.url,
                        scopes=config.auth.scopes,
                        token_storage=oauth_storage(self.name),
                    )
                    oauth.backend = self
                    self.oauth = target["auth"] = oauth
            # Public canonical conversion, with the one unsupported config option applied
            # through the public transport. P10 proves both stderr and OAuth wiring.
            transport = (
                MCPConfig.from_dict({"mcpServers": {self.name: target}})
                .mcpServers[self.name]
                .to_transport()
            )
            if isinstance(transport, StdioTransport):
                # A backend can print secrets or payloads. Do not retain raw startup stderr.
                transport.log_file = Path(os.devnull)
            client = MetadataClient(transport, timeout=config.timeout_seconds, mode="auto")
            client.observe = self.observe_metadata
            self.client = client
        # Stand-in for an upstream FastMCP gap: new_stateful() keys sessions by the front
        # connection, which changes per request on 2026-07-28 connections, so an HTTP
        # upstream re-handshaked on every request and lost its session state. OneTool serves
        # one client per process, so the persistent client itself is the one session.
        # Upstream issue draft: planning [tooling]-test-both-protocol-eras evidence.
        return self.client

    def observe_metadata(self, client: Any) -> None:
        # An open connection is ready, whatever opened it.
        self.state, self.last_error = "ready", None
        raw = self.gateway.redact(client.instructions or "").encode("utf-8", errors="replace")
        self.instructions_truncated = len(raw) > 8192
        self.native_instructions = (
            raw[:8150].decode("utf-8", errors="ignore") + "\n[Instructions truncated]"
            if self.instructions_truncated
            else raw.decode() or None
        )

        capabilities = client.server_capabilities
        if capabilities is not None:
            self.capabilities = {
                "resources": bool(capabilities.resources),
                "prompts": bool(capabilities.prompts),
            }

    def forget_tools(self) -> None:
        self.use_cache = False
        self.tools = None
        self.observed_at = None

    def login_message(self) -> str:
        return (
            f"{self.name} needs a browser login; "
            f'onetool_servers(action="enable", name="{self.name}") starts it'
        )

    async def needs_login(self) -> bool:
        """An OAuth server with no stored login, read without starting a flow."""
        config = self.config
        if not isinstance(config, HttpServer) or config.auth is None or config.auth.type != "oauth":
            return False
        if self.allow_login:
            return False
        if self.client is None:
            self.get_client()
        assert self.oauth is not None
        return await self.oauth.token_storage_adapter.get_tokens() is None

    @property
    def fast_start(self) -> bool:
        own = self.config.fast_start
        return self.gateway.config.model.fast_start if own is None else own

    def fingerprint(self) -> str:
        return fingerprint(self.loaded_config.templates.get(self.name, self.config))

    def from_cache(self) -> list[Tool] | None:
        """The kept list built from the cache, with the config's rules applied fresh."""
        data = self.cache.load(self.fingerprint())
        if data is None:
            return None
        raw = [cached_tool(item) for item in data["tools"]]
        tags = self.config.include_tags, self.config.exclude_tags
        kept = [
            tool
            for tool in self.names.apply(raw)
            if (tags[0] is None or tool.tags & set(tags[0]))
            and not (tags[1] is not None and tool.tags & set(tags[1]))
        ]
        final = self.names.final
        self.returns = {
            f"{self.name}_{final[item['name']]}": item["returns"]
            for item in data["tools"]
            if item["name"] in final
        }
        self.cached = data
        self.source = {"tools_from": "cache", "cache_saved": stamp(data.get("saved") or 0)}
        event(self.gateway.logger, "tools_from_cache", server=self.name, count=len(kept))
        return [tool.model_copy(update={"name": f"{self.name}_{tool.name}"}) for tool in kept]

    def remember(self, tools: Sequence[Tool]) -> None:
        """Cache a list read from the server, as sent, with the fewest fields."""
        if not self.fast_start:
            return
        from onetool.discovery import return_shape

        info = self.client.server_info if self.client is not None else None
        self.cache.save(
            self.fingerprint(),
            info.name if info else None,
            info.version if info else None,
            [cache_entry(tool, return_shape(tool)) for tool in tools],
            {kind: self.listings.get(kind) for kind in LISTINGS},
            self.capabilities,
        )

    def listed(self, kind: str, entries: list[dict[str, Any]]) -> None:
        """Keep a listing read from the server, and cache it beside the tools."""
        self.listings[kind] = entries
        if self.fast_start:
            self.cache.update(self.fingerprint(), kind, entries)

    def cached_listing(self, kind: str) -> list[dict[str, Any]] | None:
        """A listing for a server that is not connected: kept, else cached, else None."""
        if kind in self.listings:
            return self.listings[kind]
        data = self.cache.load(self.fingerprint())
        return data.get(kind) if data else None

    async def read_listings(self) -> None:
        """Read the prompts, resources and templates the server offers, to cache them."""
        kinds = [
            call
            for capability, call in (
                ("prompts", self.provider.list_prompts),
                ("resources", self.provider.list_resources),
                ("resources", self.provider.list_resource_templates),
            )
            if self.capabilities.get(capability)
        ]
        token = self.gateway.prompt_or_resource.set(True)
        try:
            await asyncio.gather(*(call() for call in kinds), return_exceptions=True)
        finally:
            self.gateway.prompt_or_resource.reset(token)

    async def verify(self) -> None:
        """After the first connect on a cached list: re-read now if the server's version
        changed, otherwise once in the background, to catch a change without a new version."""
        cached, self.cached = self.cached, None
        if cached is None:
            return
        info = self.client.server_info if self.client is not None else None
        if info is None or info.version != cached.get("server_version"):
            await self.reread(cached, "version")
            return
        task = asyncio.create_task(self.reread(cached, "background"))
        self.checks.add(task)
        task.add_done_callback(self.checks.discard)

    async def reread(self, cached: dict[str, Any], reason: str) -> None:
        """Read the server's list again, re-cache it and log what changed."""
        before = {item["name"]: item for item in cached["tools"]}
        listed = self.gateway.listing.names()
        self.forget_tools()
        try:
            await self.catalog()
        except Exception:
            return  # The failure is already recorded on the server's state.
        after = self.cache.load(self.fingerprint())
        now = {item["name"]: item for item in (after or {}).get("tools", [])}
        changed = (
            [f"+{name}" for name in sorted(set(now) - set(before))]
            + [f"-{name}" for name in sorted(set(before) - set(now))]
            + [f"~{name}" for name in sorted(set(now) & set(before)) if now[name] != before[name]]
        )
        if changed:
            event(
                self.gateway.logger,
                "tools_recached",
                level=logging.WARNING,
                server=self.name,
                kind=reason,
                tool=" ".join(changed),
            )
        if self.gateway.listing.names() != listed:
            self.gateway.reconnect = True
            event(
                self.gateway.logger,
                "client_reconnect_required",
                level=logging.WARNING,
                server=self.name,
            )

    async def resolve(self, name: str, version: Any = None) -> Tool | None:
        """The live tool behind a listed name, connecting the server if needed.

        On the first connect after a start from the cache, the server's version decides
        whether its list is read again before this call goes ahead.
        """
        listed = {tool.name for tool in await self.catalog()}  # Names map back from it.
        tool = await self.provider.get_tool(name, version)
        if self.cached is not None:
            await self.verify()
            tool = await self.provider.get_tool(name, version)
        if tool is None and name in listed:
            current = [item.name for item in self.tools or ()]
            near = [
                self.gateway.discovery.dotted(item)
                for item in difflib.get_close_matches(name, current, n=3)
            ]
            raise ToolError(
                f"{self.gateway.discovery.dotted(name)} is no longer offered by {self.name}; "
                f"nearest current tools: {', '.join(near) or 'none'}. Nothing was sent."
            )
        return tool

    async def catalog(self) -> list[Tool]:
        """The kept tool list; reads the server only when it has not been read since a refresh."""
        async with self.listing:
            if self.tools is None and self.fast_start and self.use_cache:
                self.tools = self.from_cache()
                if self.tools is not None:
                    self.observed_at = time.monotonic()
                    return self.tools
            if self.tools is None:
                try:
                    login = await self.needs_login()
                except Exception as exc:
                    self.failure(exc)  # Such as keyring storage that is unavailable.
                    raise
                if login:
                    self.state, self.last_error = "needs_login", self.login_message()
                    event(self.gateway.logger, "server_needs_login", server=self.name)
                    raise NeedsLogin(self.login_message())
            if self.tools is None:
                name = "tools_reread" if self.observed_once else "server_connected"
                with span(
                    self.gateway.logger, name, server=self.name, transport=self.config.transport
                ) as fields:
                    self.cached, self.returns = None, {}
                    self.tools = list(await self.provider.list_tools())
                    self.source = {"tools_from": "server"}
                    fields["count"] = len(self.tools)
                if self.fast_start:
                    await self.read_listings()
                self.observed_once = True
                self.observed_at = time.monotonic()
            return self.tools

    async def drop_connection(self) -> None:
        """Forget a lost connection so the next explicit operation reconnects; never replays."""
        await self.close_client()

    async def close_client(self) -> None:
        """Close the connection, if any, without raising: a server that failed to start or
        lost its connection has nothing left to close cleanly."""
        client, self.client = self.client, None
        if client is not None:
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(2):
                        await client.close()  # type: ignore[no-untyped-call]  # Public, unannotated.
                except Exception as exc:
                    event(
                        self.gateway.logger,
                        "server_close_failed",
                        level=logging.DEBUG,
                        server=self.name,
                        error_category=type(exc).__name__,
                    )

    async def close(self) -> None:
        # A background re-read left running would reconnect this discarded backend.
        checks = tuple(self.checks)
        for task in checks:
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*checks, return_exceptions=True)
        await self.close_client()
        self.state = "lazy" if self.config.enabled else "disabled"
        self.tool_count = None
        self.last_error = None
        self.forget_tools()
        self.renamed.clear()
        self.former.clear()
        self.native_instructions = None
        self.capabilities.clear()
        self.listings.clear()
        self.warnings.clear()

    def failure(self, exc: Exception) -> None:
        self.state = "error"
        self.last_error = self.gateway.redact(f"{self.name}: {type(exc).__name__}: {exc}")[:300]
        self.failure_info = self.gateway.note_failure(exc)


class BackendCalls(Middleware):
    def __init__(self, backend: Backend):
        self.backend = backend

    def timeout(self) -> float:
        timeout = self.backend.config.timeout_seconds
        if self.backend.allow_login:
            timeout = max(timeout, LOGIN_SECONDS)
        deadline = self.backend.gateway.deadline.get()
        return min(timeout, max(0, deadline - time.monotonic())) if deadline else timeout

    def count(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        start: float,
        outcome: str,
        kind: str | None,
    ) -> None:
        backend = self.backend
        member = context.message.name
        backend.gateway.stats.call(
            backend.name,
            member,
            backend.renamed.get(member, member),
            outcome,
            kind,
            time.monotonic() - start,
        )

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        backend = self.backend
        try:
            async with asyncio.timeout(self.timeout()):
                tools = await call_next(context)
            backend.state, backend.last_error, backend.tool_count = "ready", None, len(tools)
            return tools
        except Exception as exc:
            backend.failure(exc)
            event(
                backend.gateway.logger,
                "catalog_unavailable",
                level=logging.WARNING,
                server=backend.name,
                error_category=type(exc).__name__,
                outcome="unavailable",
            )
            raise ToolError(f"{backend.name}: catalog unavailable ({type(exc).__name__})") from None

    async def bounded(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """A prompt or resource request within the server's timeout. One that fails and
        leaves no open connection marks the server failed, as a failed catalog read does."""
        backend = self.backend
        try:
            async with asyncio.timeout(self.timeout()):
                return await call_next(context)
        except Exception as exc:
            if isinstance(exc, TimeoutError) or not backend.connected:
                backend.failure(exc)
                event(
                    backend.gateway.logger,
                    "catalog_unavailable",
                    level=logging.WARNING,
                    server=backend.name,
                    error_category=type(exc).__name__,
                    outcome="unavailable",
                )
            raise

    on_list_prompts = on_get_prompt = bounded
    on_list_resources = on_list_resource_templates = on_read_resource = bounded

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        backend = self.backend
        gateway = backend.gateway
        start = time.monotonic()
        fields: dict[str, Any] = {
            "request_id": gateway.request_id.get(),
            "server": backend.name,
            "tool": context.message.name,
        }
        if not backend.enabled or not backend.accepting:
            raise ToolError(f"{backend.name}: server is disabled or changing; not dispatched")
        task = asyncio.current_task()
        assert task is not None
        backend.active.add(task)
        try:
            async with asyncio.timeout(self.timeout()):
                result = await call_next(context)
            backend.state, backend.last_error = "ready", None
            event(
                gateway.logger,
                "tool_completed",
                **fields,
                duration=time.monotonic() - start,
                outcome="error" if result.is_error else "success",
            )
            self.count(
                context,
                start,
                "error" if result.is_error else "success",
                "tool_error" if result.is_error else None,
            )
            if result.is_error:
                return gateway.sanitize_error(result)
            return result
        except TimeoutError as exc:
            backend.failure(exc)
            event(
                gateway.logger,
                "tool_timeout",
                level=logging.WARNING,
                **fields,
                duration=time.monotonic() - start,
                outcome="unknown",
                error_category="timeout",
            )
            self.count(context, start, "unknown", "timeout")
            raise UnknownOutcome(
                f"{backend.name}/{context.message.name}: timeout; "
                "dispatched outcome unknown. Do not replay.",
                category="timeout",
            ) from None
        except asyncio.CancelledError:
            event(
                gateway.logger,
                "tool_cancelled",
                level=logging.WARNING,
                **fields,
                duration=time.monotonic() - start,
                outcome="unknown",
                error_category="cancelled",
            )
            if task in backend.draining:
                gateway.note_failure(UnknownOutcome("Interrupted dispatched call"))
                task.uncancel()
                raise UnknownOutcome(
                    f"{backend.name}: dispatched outcome unknown. Do not replay."
                ) from None
            raise
        except ToolError as exc:
            category = interruption(exc)
            if category:
                backend.failure(exc)
                if category == "connection_lost":
                    await backend.drop_connection()
                gateway.note_failure(
                    UnknownOutcome(
                        "Interrupted dispatched call",
                        category="timeout" if category == "timeout" else "outcome_unknown",
                    )
                )
                event(
                    gateway.logger,
                    "tool_interrupted",
                    level=logging.WARNING,
                    **fields,
                    duration=time.monotonic() - start,
                    outcome="unknown",
                    error_category=category,
                )
                self.count(context, start, "unknown", category)
                raise UnknownOutcome(
                    f"{backend.name}/{context.message.name}: {category}; "
                    "dispatched outcome unknown. Do not replay."
                ) from None
            event(
                gateway.logger,
                "tool_failed",
                level=logging.WARNING,
                **fields,
                duration=time.monotonic() - start,
                outcome="error",
                error_category="tool_error",
            )
            self.count(context, start, "error", "tool_error")
            raise ToolError(gateway.redact(str(exc))) from None
        except Exception as exc:
            backend.failure(exc)
            gateway.note_failure(UnknownOutcome("Interrupted dispatched call"))
            event(
                gateway.logger,
                "tool_interrupted",
                level=logging.WARNING,
                **fields,
                duration=time.monotonic() - start,
                outcome="unknown",
                error_category=type(exc).__name__,
            )
            self.count(context, start, "unknown", "interrupted")
            raise UnknownOutcome(
                f"{backend.name}/{context.message.name}: interrupted ({type(exc).__name__}); "
                "dispatched outcome unknown. Do not replay."
            ) from None
        finally:
            backend.active.discard(task)
            backend.draining.discard(task)


class Catalog(Provider):
    """Replaceable native providers; reject namespace collisions before deduplication."""

    def __init__(self, gateway: Gateway):
        super().__init__()
        self.gateway = gateway

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        # Native aggregate lookup also asks mounted providers about admin names.
        if name.startswith("onetool_"):
            return None
        prefix, separator, _ = name.rpartition("_")
        while separator:
            backend = self.gateway.backends.get(prefix)
            if backend is not None and backend.enabled:
                if any(
                    prefix.startswith(other.name + "_") and other.enabled
                    for other in self.gateway.backends.values()
                ):
                    return await super()._get_tool(name, version)
                return await backend.resolve(name, version)
            prefix, separator, _ = prefix.rpartition("_")
        return None

    async def _list_tools(self) -> Sequence[Tool]:
        if not self.live_request() or self.gateway.prompt_or_resource.get():
            return []
        scope = self.gateway.catalog_scope.get()
        backends = [
            backend
            for backend in self.gateway.backends.values()
            if backend.enabled and (scope is None or backend.name in scope)
        ]
        results = await asyncio.gather(
            *(backend.catalog() for backend in backends), return_exceptions=True
        )
        names: dict[str, str] = {}
        tools: list[Tool] = []
        for backend, result in zip(backends, results, strict=True):
            if isinstance(result, BaseException):
                continue
            for tool in result:
                if tool.name in names:
                    first = names[tool.name]
                    raise ToolError(
                        f"Namespace collision: {first}/{tool.name[len(first) + 1 :]} and "
                        f"{backend.name}/{tool.name[len(backend.name) + 1 :]}"
                    )
                names[tool.name] = backend.name
                tools.append(tool)
        return tools

    def live_request(self) -> bool:
        return self.gateway.catalog_allowed.get()

    async def _list_resources(self) -> Sequence[Resource]:
        return await self.aggregate(lambda provider: provider.list_resources())

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        return await self.aggregate(lambda provider: provider.list_resource_templates())

    async def _list_prompts(self) -> Sequence[Prompt]:
        return await self.aggregate(lambda provider: provider.list_prompts())

    async def aggregate[T](self, call: Callable[[Provider], Awaitable[Sequence[T]]]) -> list[T]:
        if not self.live_request():
            return []
        results = await asyncio.gather(
            *(
                call(backend.provider)
                for backend in self.gateway.backends.values()
                if backend.enabled
            ),
            return_exceptions=True,
        )
        return [
            component
            for result in results
            if not isinstance(result, BaseException)
            for component in result
        ]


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
        from onetool.discovery import Discovery

        self.discovery = Discovery(self)
        from onetool.preflight import Preflight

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
