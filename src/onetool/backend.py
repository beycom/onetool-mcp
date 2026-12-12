"""One upstream server: its connection, kept tool list, login and call middleware."""

from __future__ import annotations

import asyncio
import difflib
import logging
import math
import os
import shutil
import signal
import socket
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import urlsplit

import anyio
from fastmcp import FastMCP
from fastmcp.client.auth import OAuth
from fastmcp.client.oauth_callback import OAuthCallbackResult, create_oauth_callback_server
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.mcp_config import MCPConfig
from fastmcp.prompts import Prompt
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers import FastMCPProvider
from fastmcp.server.providers.proxy import (
    ProxyPrompt,
    ProxyProvider,
    ProxyResource,
    ProxyTemplate,
    StatefulProxyClient,
)
from fastmcp.server.transforms import Namespace
from fastmcp.tools import Tool, ToolResult
from key_value.aio.stores.keyring import KeyringStore
from mcp import types as mt
from mcp.client.stdio import get_default_environment
from mcp.shared.auth import AuthorizationCodeResult
from mcp.shared.exceptions import MCPError

from onetool import images
from onetool.cache import LISTINGS, ToolCache, fingerprint, return_shape
from onetool.cache import entry as cache_entry
from onetool.cache import tool as cached_tool
from onetool.config import BasicAuth, HttpServer, LoadedConfig, StdioServer
from onetool.diagnostics import (
    log_event,
    log_span,
)
from onetool.names import ToolNames, curation, split
from onetool.secrets import secure_keyring
from onetool.usage import stamp

if TYPE_CHECKING:
    import httpx2
    from mcp.shared.auth import OAuthToken

    from onetool.gateway import Gateway


class UnknownOutcome(ToolError):
    """A dispatched operation was interrupted; automatic replay is forbidden."""

    def __init__(self, message: str, *, category: str = "outcome_unknown"):
        super().__init__(message)
        self.category = category


async def drain(
    tasks: set[asyncio.Task[Any]],
    seconds: float,
    draining: set[asyncio.Task[Any]],
    message: str | None = None,
    *,
    shield: bool = False,
) -> None:
    """Let running calls finish for `seconds`, then cancel the rest and wait for them,
    shielded from the caller's cancellation when `shield`. A cancelled call is added to
    `draining`: its outcome is unknown and is never replayed."""
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=seconds)
    for task in pending:
        if task.cancel(message):
            draining.add(task)
    with anyio.CancelScope(shield=shield):
        await asyncio.gather(*pending, return_exceptions=True)


# A server's state as status reports it.
State = Literal["lazy", "disabled", "error", "ready", "connecting", "needs_login"]


class Outcome(NamedTuple):
    """How one cause of an unknown outcome is logged, counted and reported. Never replayed."""

    event: str
    category: str  # The log line's error_category
    kind: str | None  # The usage record's failure kind; None when the call is not counted
    detail: str | None  # Named in the error after server/tool; None names the server only
    error: str = "outcome_unknown"  # The UnknownOutcome's category


OUTCOMES = {
    # The call's own deadline, or the server's timeout_seconds.
    "deadline": Outcome("tool_timeout", "timeout", "timeout", "timeout", "timeout"),
    # Interruptions the upstream reported (see interruption()).
    "timeout": Outcome("tool_interrupted", "timeout", "timeout", "timeout"),
    "connection_lost": Outcome(
        "tool_interrupted", "connection_lost", "connection_lost", "connection_lost"
    ),
    # A reload, disable or restart cancelled the call after its drain time.
    "drained": Outcome("tool_cancelled", "cancelled", None, None),
    # The client cancelled: the cancellation propagates, so no error is built.
    "cancelled": Outcome("tool_cancelled", "cancelled", None, None),
}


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


def failure_category(tool: object, backends: Mapping[str, Backend]) -> str:
    """`unavailable` when the server that owns a failed call's tool is not ready, else
    `config`, also for a name no server owns."""
    owner = split(tool, backends) if isinstance(tool, str) else None
    if owner is not None and backends[owner[0]].state != "ready":
        return "unavailable"
    return "config"


class StorageUnavailable(ToolError):
    """A safe authentication error, with no credential or upstream payload."""

    category = "authentication"


def oauth_storage(name: str) -> KeyringStore:
    """The server entry's own login store, after checking system storage, before OAuth can
    turn a failed read into a new login.

    FastMCP keys a stored login by URL alone, so two entries for one server need two
    stores: one keyring service per entry name keeps their logins apart.
    """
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
    return KeyringStore(service_name=f"onetool-mcp/{name}")


def child_env(config: StdioServer | HttpServer) -> dict[str, str]:
    """A started server's environment beyond the SDK defaults: what `inherit_env` passes
    from OneTool's own (all of it, or the listed names that are set), then its `env`."""
    inherited = config.inherit_env
    if inherited is True:
        return {**os.environ, **config.env}
    passed = {name: os.environ[name] for name in inherited or () if name in os.environ}
    return {**passed, **config.env}


class Closer(NamedTuple):
    """How to run a server's `on_close` for one instance: its command, arguments,
    environment beyond the SDK defaults, and working folder."""

    argv: list[str]
    env: dict[str, str]
    cwd: str | None


# Seconds an `on_close` command may run before it is killed.
ON_CLOSE_SECONDS = 10


async def run_on_close(closer: Closer) -> str:
    """Run one `on_close` command, without a shell; its outcome only, never its output."""
    try:
        process = await asyncio.create_subprocess_exec(
            *closer.argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=closer.cwd,
            env={**get_default_environment(), **closer.env},
            start_new_session=True,  # Its own group, so a timeout ends all of it
        )
    except OSError:
        return "failure"
    try:
        async with asyncio.timeout(ON_CLOSE_SECONDS):
            code = await process.wait()
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        return "timeout"
    return "success" if code == 0 else "failure"


# Seconds an explicit enable, restart or refresh waits for the browser approval; the call
# gets LOGIN_GRACE more for registration and the token exchange around it.
LOGIN_SECONDS = 300
LOGIN_GRACE = 30
# The OAuth callback listener's host, as FastMCP's default; OneTool passes it explicitly.
CALLBACK_HOST = "localhost"
# A CLI lookup with no gateway running reads only saved tool lists; this server has none.
NOT_READ = "tools not read yet; run onetool execute, or connect a client, to read them"


class NeedsLogin(ToolError):
    category = "authentication"


class LoginGuard(OAuth):
    """FastMCP's OAuth, with its public browser hook refused unless a login was asked for.

    Search, help and listing never open a browser; an explicit enable does (F16).

    Stand-in for an MCP SDK gap: every OneTool process shares the stored logins, but the
    SDK's OAuth refreshes from the copy it read at start, so a refresh token another
    process rotated would be sent again and rejected; `adopt_stored` re-reads first.
    Upgrade check: delete it when the SDK re-reads its token storage before a refresh.
    """

    backend: Backend

    async def adopt_stored(self) -> OAuthToken | None:
        """Before a refresh, take the tokens another process stored since; returns the
        tokens this attempt starts from."""
        context = self.context
        async with context.lock:
            current = context.current_tokens
            if current is not None and not context.is_token_valid():
                stored = await self.token_storage_adapter.get_tokens()
                if stored is not None and stored.access_token != current.access_token:
                    context.current_tokens = stored
                    expiry = await self.token_storage_adapter.get_token_expiry()
                    if expiry is None:
                        context.update_token_expiry(stored)
                    else:
                        context.token_expiry_time = expiry
            return context.current_tokens

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        for attempt in range(2):
            tokens = await self.adopt_stored()
            try:
                async with aclosing(super().async_auth_flow(request)) as flow:
                    response = None
                    while True:
                        try:
                            sent = await flow.asend(response)  # type: ignore[arg-type]
                        except StopAsyncIteration:
                            return
                        response = yield sent
            except NeedsLogin:
                # Two processes refreshed at once and this one lost. The server refused the
                # request (401) before running it, so it is sent once more with the login
                # the other process stored.
                stored = await self.token_storage_adapter.get_tokens()
                if attempt or stored is None or stored == tokens:
                    raise

    async def redirect_handler(self, authorization_url: str) -> None:
        if not self.backend.allow_login:
            log_event(
                self.backend.gateway.logger,
                "login_refused",
                level=logging.DEBUG,
                server=self.backend.name,
            )
            raise NeedsLogin(self.backend.login_message())
        await super().redirect_handler(authorization_url)

    async def callback_handler(self) -> AuthorizationCodeResult:
        """Wait for the browser approval on the callback listener, then always close it.

        Stand-in for a FastMCP gap: its callback_handler stops the listener with
        `should_exit` and a 0.1 s sleep in a `finally`, which a cancellation interrupts, so
        the port stays bound and the next login cannot start. Both OneTool's call deadline
        and a caller that went away cancel it. This one waits for the shutdown, shielded.
        Upgrade check: delete it when FastMCP's callback_handler finishes the listener's
        shutdown under cancellation."""
        result, ready = OAuthCallbackResult(), anyio.Event()
        server = create_oauth_callback_server(
            port=self.redirect_port,
            host=CALLBACK_HOST,
            server_url=self.mcp_url,
            result_container=result,
            result_ready=ready,
        )

        async def serve() -> None:
            try:
                await server.serve()
            except SystemExit:  # uvicorn exits when it cannot bind its port.
                raise OSError(
                    f"{self.backend.name}: the login's callback port {self.redirect_port} is in use"
                ) from None

        serving = asyncio.create_task(serve())
        approved = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait(
                {serving, approved}, timeout=LOGIN_SECONDS, return_when="FIRST_COMPLETED"
            )
            if not ready.is_set():
                if serving.done():
                    serving.result()  # The listener could not start.
                raise NeedsLogin(
                    f"{self.backend.name}: the browser login was not approved within "
                    f"{LOGIN_SECONDS:g} seconds; "
                    f'onetool_manage_servers(action="enable", name="{self.backend.name}") '
                    "starts a new one"
                )
            if result.error or result.code is None:
                raise result.error or NeedsLogin(f"{self.backend.name}: the login sent no code")
            return AuthorizationCodeResult(code=result.code, state=result.state, iss=result.iss)
        finally:
            approved.cancel()
            server.should_exit = True
            with anyio.CancelScope(shield=True):
                await asyncio.wait({serving}, timeout=5)  # Closes the listener first.
            serving.cancel()


class MetadataClient(StatefulProxyClient[Any]):
    """Observe public metadata while connected; P21 proves context lifetime."""

    observe: Callable[[Any], None]
    # Runs before each connect: starts a server OneTool owns, if it is not running.
    before: Callable[[], Awaitable[None]] | None = None
    # The session last observed. Only a new handshake is news: entering a connection
    # that is already open, perhaps one a request just timed out on, says nothing new.
    observed: Any = None

    async def __aenter__(self) -> Any:
        if self.before is not None:
            await self.before()
        client = await super().__aenter__()  # type: ignore[no-untyped-call]  # Public upstream hook lacks annotations.
        if client.session is not self.observed:
            self.observed = client.session
            self.observe(client)
        return client


# The guard owns a started server and exits with it, so a server that dies is seen at once.
# A reader on its stdin, which only the gateway holds, stops the server when the pipe
# closes: when the gateway exits, even by SIGKILL.
GUARD = (
    'trap \'kill "$child" "$reader" 2>/dev/null\' EXIT; exec 3<&0; '
    '"$@" </dev/null 3<&- & child=$!; '
    # A background job's stdin is /dev/null unless redirected, so hand it the pipe as fd 3.
    # The reader uses the builtin read, so ending it at exit leaves no child behind.
    '{ while read -r _; do :; done; kill "$child" 2>/dev/null; } <&3 & reader=$!; '
    'wait "$child"'
)


async def answers(host: str, port: int) -> bool:
    """Something accepts a TCP connection at this address."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 0.5)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


class StartedServer:
    """A local HTTP server OneTool starts on first connect and stops with the backend.

    Stand-in for a FastMCP gap: no transport starts a local process and reaches it over
    HTTP. One process serves every instance of the server; each instance is its own MCP
    session. Upgrade check: delete it when an HTTP transport or MCPConfig entry can own
    a command's process, starting it before the first connect and stopping it after.
    """

    def __init__(self, backend: Backend):
        self.backend = backend
        self.process: asyncio.subprocess.Process | None = None
        # Whether the process has answered on its port: a call cancelled while it starts
        # leaves it running but not yet listening, and the next call waits for the port too.
        self.listening = False
        self.lock = asyncio.Lock()
        self.chosen: int | None = None
        # With no cwd, the process runs in runtime/<config>/started/<server>/, so the files
        # it writes stay in the runtime folder; removed when it stops.
        self.folder: Path | None = None

    def port(self) -> int:
        """${ONETOOL_PORT}: a free loopback port, chosen once, so every instance's url and
        the process's args agree, and two gateways with one config never collide."""
        if self.chosen is None:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                self.chosen = int(probe.getsockname()[1])
        return self.chosen

    async def ensure(self, config: HttpServer) -> None:
        assert config.command is not None
        url = urlsplit(config.url)
        host, port = url.hostname or "localhost", url.port or 80
        async with self.lock:
            logger, name = self.backend.gateway.logger, self.backend.name
            if self.process is not None and self.process.returncode is not None:
                log_event(logger, "server_process_exited", level=logging.WARNING, server=name)
                await self.stop()
            if self.process is None:
                # OneTool talks only to a process it started, never to whatever holds the port.
                if await answers(host, port):
                    raise ToolError(
                        f"{name}: port {port} already answers, before OneTool started the "
                        "server; stop what listens there or change the port"
                    )
                env = child_env(config)
                cwd = config.cwd
                if cwd is None:
                    self.folder = self.backend.loaded_config.runtime / "started" / name
                    self.folder.mkdir(parents=True, exist_ok=True)
                    cwd = str(self.folder)
                self.process = await asyncio.create_subprocess_exec(
                    "/bin/sh",
                    *("-c", GUARD, "guard", config.command, *config.args),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=cwd,
                    env={**get_default_environment(), **env},
                    start_new_session=True,  # Its own group, so a stuck stop can end it all
                )
                log_event(logger, "server_process_started", server=name)
            elif self.listening:
                # The guard exits with its server, so a running guard means a running server.
                return
            process = self.process
            deadline = time.monotonic() + config.timeout_seconds
            while not await answers(host, port):
                if process.returncode is not None or time.monotonic() > deadline:
                    await self.stop()
                    # Some servers bind only one of IPv4 and IPv6; `localhost` tries both.
                    hint = (
                        ""
                        if host == "localhost"
                        else "; try localhost in url, which also tries IPv6"
                    )
                    raise ToolError(
                        f"{name}: the started server did not listen at {host} port {port}{hint}"
                    )
                await asyncio.sleep(0.1)
            self.listening = True

    async def stop(self) -> None:
        """Close the guard's stdin, so it stops the server; end the group if it hangs."""
        process, self.process = self.process, None
        self.listening = False
        if process is None:
            return
        assert process.stdin is not None
        process.stdin.close()  # Even after the guard exited: its stdin reader ends too
        if process.returncode is None:
            try:
                async with asyncio.timeout(3):
                    await process.wait()
            except TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            log_event(
                self.backend.gateway.logger, "server_process_stopped", server=self.backend.name
            )
        folder, self.folder = self.folder, None
        if folder is not None:
            await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)


class BackendServer(FastMCP[Any]):
    """FastMCP's proxy forwards an upstream tools/list_changed and then calls this public
    hook; OneTool also forgets the server's kept tool list, so the next use reads it again,
    and tells the gateway's other clients: this server's own notice reaches only the
    request in flight, because it sits behind the catalog, not attached to the gateway."""

    backend: Backend

    async def notify_tools_changed(self) -> None:
        self.backend.forget_tools()
        await super().notify_tools_changed()
        await self.backend.gateway.server.notify_tools_changed()
        await self.backend.gateway.notify_sessions()


class CachedProxyProvider(ProxyProvider):
    """A server's prompts, resources and templates from the fast-start cache until it is
    connected, so a listing never starts a server. Fetching or reading one connects it."""

    def __init__(self, backend: Backend):
        # The provider's cache follows OneTool's own list: every list re-reads the server,
        # and calls resolve against the last list, so a call does not re-list.
        super().__init__(backend.get_client, cache_ttl=math.inf)
        self.backend = backend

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


@dataclass
class Instance:
    """One connection to a server: the gateway's own, or one project's or one client's."""

    client: StatefulProxyClient[Any]
    opened: float  # Wall-clock time it started
    used: float  # Monotonic time of its last use
    # A `client` instance's own working folder, removed when the instance closes.
    folder: Path | None = None
    # Its `on_close` command, run when it closes normally.
    closer: Closer | None = None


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
        self.state: State = "lazy" if config.enabled else "disabled"
        self.session_enabled: bool | None = None
        self.accepting = True
        # Running calls, each with the instance it runs on.
        self.active: dict[asyncio.Task[Any], str | None] = {}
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
        self.upstream_count: int | None = None  # tools the server offers, before the filters
        self.former: dict[str, str] = {}  # any earlier spelling -> new name
        self.observed_at: float | None = None
        self.listing = asyncio.Lock()
        # Only an explicit enable, restart or refresh signs in. A count, not a flag: a call
        # its caller abandoned may still be unwinding when the retry starts its login.
        self.logins = 0
        self.cache = ToolCache(self.loaded_config.runtime, name)
        self.cached: dict[str, Any] | None = None  # The cache the kept list came from, if any
        self.returns: dict[str, str | None] = {}  # Return shapes of cached tools, by full name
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
        # One connection per instance: keyed None for the gateway's own, else by the caller's
        # project folder or client ID, as the server's `share` says.
        self.instances: dict[str | None, Instance] = {}
        self.started = StartedServer(self)
        self.on_close_outcome: str | None = None  # The last one's: success, failure, timeout
        # Prompts, resources and templates last read from the server, by cache key.
        self.listings: dict[str, list[dict[str, Any]]] = {}
        self.unlisted: set[str] = set()  # Kinds the cache file was read for and had none of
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

    def instance(self) -> str | None:
        """The calling client's instance of this server."""
        caller = self.gateway.identity.caller.get()
        if caller is None or self.config.share == "gateway":
            return None
        return caller.project if self.config.share == "project" else caller.id

    @property
    def client(self) -> StatefulProxyClient[Any] | None:
        found = self.instances.get(self.instance())
        return found.client if found is not None else None

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected()

    @property
    def enabled(self) -> bool:
        return self.config.enabled if self.session_enabled is None else self.session_enabled

    def get_client(self) -> Any:
        """The calling client's connection to this server, made on first use."""
        key = self.instance()
        found = self.instances.get(key)
        if found is None:
            found = self.instances[key] = self.open_instance(key)
        # Stand-in for a FastMCP gap: new_stateful() keys sessions by the front connection,
        # which changes per request on 2026-07-28 connections, so an HTTP upstream
        # re-handshaked on every request and lost its session state. OneTool keys its own
        # persistent clients by instance instead. Upgrade check: delete it when
        # new_stateful() keeps one upstream session per client across 2026-07-28 requests.
        found.used = time.monotonic()
        return found.client

    def open_instance(self, key: str | None) -> Instance:
        """One instance, not yet connected: its definition resolved for the caller, its
        transport and its client."""
        # ${ONETOOL_PROJECT}: the caller's project folder, which its URL names; without
        # a listener, the folder OneTool started in.
        caller = self.gateway.identity.caller.get()
        started = isinstance(self.config, HttpServer) and self.config.command is not None
        config = self.loaded_config.resolve_server(
            self.name,
            project=caller.project if caller is not None else self.gateway.folder,
            client=caller.id if caller is not None else self.gateway.client_id,
            port=self.started.port() if started else None,
        )
        self.config = config
        self.gateway.protection.refresh()
        folder, closer = None, None
        if isinstance(config, StdioServer):
            target, folder, closer = self.stdio_target(config, key)
        else:
            target = self.http_target(config)
        # Public canonical conversion, with the one unsupported config option applied
        # through the public transport. P10 proves both stderr and OAuth wiring.
        transport = (
            MCPConfig.from_dict({"mcpServers": {self.name: target}})
            .mcpServers[self.name]
            .to_transport()
        )
        if isinstance(transport, StdioTransport):
            # A backend can print secrets or payloads. Do not retain raw startup stderr.
            # Stand-in for a FastMCP gap: config conversion takes no stderr sink, so the
            # public transport attribute is set after it. Upgrade check: a log_file
            # option on StdioMCPServer.
            transport.log_file = Path(os.devnull)
        # A proxy client forwards the caller's HTTP headers by default, Authorization
        # included. An upstream gets only its own entry's headers and login: the MCP
        # authorization spec forbids passing a token on, and the gateway's bearer token
        # must never leave OneTool.
        client = MetadataClient(
            transport,
            timeout=config.timeout_seconds,
            mode="auto",
            forward_incoming_headers=False,
        )
        client.observe = self.observe_metadata
        if isinstance(config, HttpServer) and config.command is not None:
            client.before = partial(self.started.ensure, config)
        return Instance(client, time.time(), time.monotonic(), folder, closer)

    def stdio_target(
        self, config: StdioServer, key: str | None
    ) -> tuple[dict[str, Any], Path | None, Closer | None]:
        """A started server's MCPConfig entry, with the instance's own working folder and
        `on_close` command when it has them."""
        env = child_env(config)
        cwd, args = config.cwd, config.args
        folder = None
        if key is not None and config.share == "project" and cwd is None:
            cwd = key  # The client's project folder
        elif key is not None and config.share == "client":
            # Each client's own subfolder of `cwd`, or of runtime/<config>/work without
            # one, so instances never write over each other.
            base = Path(cwd) if cwd is not None else self.loaded_config.runtime / "work"
            folder = base / key
            folder.mkdir(parents=True, exist_ok=True)
            if cwd is not None:
                # An argument naming a file or folder in `cwd` still names it there.
                args = [
                    str(Path(cwd, arg)) if arg and Path(cwd, arg).exists() else arg for arg in args
                ]
            cwd = str(folder)
        target = {
            "transport": "stdio",
            "command": config.command,
            "args": args,
            "cwd": cwd,
            "env": env,
        }
        closer = (
            Closer([config.command, *config.on_close], env, cwd)
            if config.on_close is not None
            else None
        )
        return target, folder, closer

    def http_target(self, config: HttpServer) -> dict[str, Any]:
        """An HTTP server's MCPConfig entry, with its Basic header or its OAuth login."""
        target: dict[str, Any] = {"transport": "http", "url": config.url, "headers": config.headers}
        if isinstance(config.auth, BasicAuth):
            target["headers"] = {**config.headers, "Authorization": config.auth.header()}
        elif config.auth:
            oauth = LoginGuard(
                mcp_url=config.url,
                scopes=config.auth.scopes,
                token_storage=oauth_storage(self.name),
                callback_host=CALLBACK_HOST,
            )
            oauth.backend = self
            self.oauth = target["auth"] = oauth
        return target

    def observe_metadata(self, client: Any) -> None:
        self.ready()  # An open connection is ready, whatever opened it.
        raw = self.gateway.protection.redact(client.instructions or "").encode(
            "utf-8", errors="replace"
        )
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
            f'onetool_manage_servers(action="enable", name="{self.name}") starts it'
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

    def curation(self, member: str) -> tuple[str, Any]:
        """The config's `tools` entry for one of this server's tools, by its final name."""
        return curation(self.config.tools, member)

    def load_cached_tools(self) -> list[Tool] | None:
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
        final = {upstream: name for name, upstream in self.names.original.items()}
        self.returns = {
            f"{self.name}_{final[item['name']]}": item["returns"]
            for item in data["tools"]
            if item["name"] in final
        }
        self.cached = data
        self.source = {"tools_from": "cache", "cache_saved": stamp(data.get("saved") or 0)}
        log_event(self.gateway.logger, "tools_from_cache", server=self.name, count=len(kept))
        return [tool.model_copy(update={"name": f"{self.name}_{tool.name}"}) for tool in kept]

    def remember(self, tools: Sequence[Tool]) -> None:
        """Cache a list read from the server, as sent, with the fewest fields."""
        if not self.fast_start:
            return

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
        """Keep a listing read from the server, and cache it beside the tools if changed."""
        if self.listings.get(kind) == entries:
            return
        self.listings[kind] = entries
        if self.fast_start:
            self.cache.update(self.fingerprint(), kind, entries)

    def cached_listing(self, kind: str) -> list[dict[str, Any]] | None:
        """A listing for a server that is not connected: kept, else cached (and kept),
        else None."""
        if kind not in self.listings and kind not in self.unlisted:
            data = self.cache.load(self.fingerprint())
            if data and data.get(kind) is not None:
                self.listings[kind] = data[kind]
            else:
                self.unlisted.add(kind)  # Not read again for every list a client asks for.
        return self.listings.get(kind)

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
        self.gateway.prompt_or_resource.set(True)  # This task's own context.
        self.gateway.caching.set(True)
        await asyncio.gather(*(call() for call in kinds), return_exceptions=True)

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
            await self.read_catalog()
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
            log_event(
                self.gateway.logger,
                "tools_recached",
                level=logging.WARNING,
                server=self.name,
                kind=reason,
                tool=" ".join(changed),
            )
        if self.gateway.listing.names() != listed:
            self.gateway.reconnect = True
            log_event(
                self.gateway.logger,
                "client_reconnect_required",
                level=logging.WARNING,
                server=self.name,
            )

    def refuse_while_changing(self) -> None:
        if not self.enabled or not self.accepting:
            raise ToolError(f"{self.name}: server is disabled or changing; not dispatched")

    async def resolve(self, name: str, version: Any = None) -> Tool | None:
        """The live tool behind a listed name, connecting the server if needed.

        On the first connect after a start from the cache, the server's version decides
        whether its list is read again before this call goes ahead.
        """
        # A draining server, or one a reload is about to discard, has closed: reading its
        # tools here would start it again only to stop it, and fail the call half way.
        self.refuse_while_changing()
        listed = await self.read_catalog()  # Names map back from it.
        tool = await self.provider.get_tool(name, version)
        if self.cached is not None:
            await self.verify()
            tool = await self.provider.get_tool(name, version)
        if tool is None and any(item.name == name for item in listed):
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

    async def read_catalog(self) -> list[Tool]:
        """The kept tool list; reads the server only when it has not been read since a refresh.

        A fresh read also reads the server's listings, to cache them, in the background
        after the lock is released: no catalog read waits on them, and close() cancels them.
        """
        fresh = False
        async with self.listing:
            if self.tools is None and self.fast_start and self.use_cache:
                self.tools = self.load_cached_tools()
                if self.tools is not None:
                    self.observed_at = time.monotonic()
                    return self.tools
            if self.tools is None and self.gateway.lookup_only:
                raise ToolError(f"{self.name}: {NOT_READ}")
            if self.tools is None:
                try:
                    login = await self.needs_login()
                except Exception as exc:
                    self.failure(exc)  # Such as keyring storage that is unavailable.
                    raise
                if login:
                    self.state, self.last_error = "needs_login", self.login_message()
                    log_event(self.gateway.logger, "server_needs_login", server=self.name)
                    raise NeedsLogin(self.login_message())
            if self.tools is None:
                name = "tools_reread" if self.observed_once else "server_connected"
                with log_span(
                    self.gateway.logger, name, server=self.name, transport=self.config.transport
                ) as fields:
                    self.cached, self.returns = None, {}
                    self.tools = list(await self.provider.list_tools())
                    self.source = {"tools_from": "server"}
                    fields["count"] = len(self.tools)
                fresh = True
                self.observed_once = True
                self.observed_at = time.monotonic()
            tools = self.tools
        if fresh and self.fast_start:
            task = asyncio.create_task(self.read_listings())
            self.checks.add(task)
            task.add_done_callback(self.checks.discard)
        return tools

    def ready(self, count: int | None = None) -> None:
        """The server answered; `count` is its tool count when it listed its tools."""
        self.state, self.last_error = "ready", None
        if count is not None:
            self.tool_count = count

    @property
    def allow_login(self) -> bool:
        return self.logins > 0

    @contextmanager
    def signing_in(self, login: bool = True) -> Iterator[None]:
        """Only an explicit enable, restart or refresh may start a browser login."""
        self.logins += login
        try:
            yield
        finally:
            self.logins -= login

    async def drain(self, seconds: float, *, reopen: bool = True) -> None:
        """Stop new calls, let running ones finish for `seconds`, cancel the rest (their
        outcome is unknown), then close the connection. Without `reopen` it keeps refusing
        calls: reload is about to discard it."""
        self.accepting = False
        try:
            await drain(set(self.active), seconds, self.draining, shield=True)
        finally:
            with anyio.CancelScope(shield=True):
                await self.close()
            self.accepting = reopen

    async def disable(self, seconds: float) -> None:
        """Turn the server off for this session, after draining its calls."""
        self.session_enabled = False
        await self.drain(seconds)
        self.state = "disabled"

    async def enable(self) -> bool:
        """Turn the server on for this session and read its tools, signing in if needed.
        False when the read failed; the failure is on the server's state."""
        self.session_enabled = True
        if self.state != "ready":
            self.state = "connecting"
        self.forget_tools()

        async def read() -> None:
            with self.signing_in():
                await self.read_catalog()

        # A reload or restart may discard this backend during a minutes-long sign-in;
        # close() then cancels the read, and with it the connection.
        task = asyncio.create_task(read())
        self.checks.add(task)
        task.add_done_callback(self.checks.discard)
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not task.cancelled() or (current is not None and current.cancelling()):
                raise
            return False
        except Exception:
            return False
        return True

    async def expire(self, idle: float) -> None:
        """Close project and client instances unused for `idle` seconds: the only way they
        end before the gateway does, as a client that leaves says nothing. No instance
        closes while a call runs on it."""
        now = time.monotonic()
        busy = set(self.active.values())
        stale = [
            key
            for key, instance in self.instances.items()
            if key is not None and key not in busy and now - instance.used > idle
        ]
        for key in stale:
            await self.close_instance(key)
            log_event(self.gateway.logger, "server_instance_closed", server=self.name, kind="idle")

    async def close_client(self) -> None:
        """Close the calling client's instance."""
        await self.close_instance(self.instance())

    async def close_instance(self, key: str | None) -> None:
        """Close one instance's connection, without raising: a server that failed to start
        or lost its connection has nothing left to close cleanly."""
        instance = self.instances.pop(key, None)
        if instance is None:
            return
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(2):
                    await instance.client.close()  # type: ignore[no-untyped-call]  # Public, unannotated.
            except Exception as exc:
                log_event(
                    self.gateway.logger,
                    "server_close_failed",
                    level=logging.DEBUG,
                    server=self.name,
                    error_category=type(exc).__name__,
                )
            if instance.closer is not None:
                # After the connection, before the folder goes, in the instance's
                # environment; the outcome alone is logged, never arguments or values.
                self.on_close_outcome = await run_on_close(instance.closer)
                log_event(
                    self.gateway.logger,
                    "server_on_close",
                    server=self.name,
                    outcome=self.on_close_outcome,
                )
            # The client's own subfolder, never the cwd itself; left alone when the same
            # client reopened its instance while this one closed, so it is in use again.
            reopened = self.instances.get(key)
            if instance.folder is not None and (
                reopened is None or reopened.folder != instance.folder
            ):
                await asyncio.to_thread(shutil.rmtree, instance.folder, ignore_errors=True)

    async def close(self) -> None:
        # A background re-read left running would reconnect this discarded backend.
        checks = tuple(self.checks)
        for task in checks:
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*checks, return_exceptions=True)
        # At once: shutdown's cap must not run out on a few hung instances.
        await asyncio.gather(*(self.close_instance(key) for key in tuple(self.instances)))
        with anyio.CancelScope(shield=True):
            await self.started.stop()
        self.state = "lazy" if self.config.enabled else "disabled"
        self.tool_count = None
        self.last_error = None
        self.forget_tools()
        self.renamed.clear()
        self.former.clear()
        self.native_instructions = None
        self.capabilities.clear()
        self.listings.clear()
        self.unlisted.clear()
        self.warnings.clear()

    def failure(self, exc: Exception) -> None:
        self.state = "error"
        self.last_error = self.gateway.protection.redact(
            f"{self.name}: {type(exc).__name__}: {exc}"
        )[:300]
        self.failure_info = self.gateway.note_failure(exc)


class BackendCalls(Middleware):
    def __init__(self, backend: Backend):
        self.backend = backend

    def timeout(self) -> float:
        timeout = self.backend.config.timeout_seconds
        if self.backend.allow_login:
            timeout = max(timeout, LOGIN_SECONDS + LOGIN_GRACE)
        deadline = self.backend.gateway.deadline.get()
        return min(timeout, max(0, deadline - time.monotonic())) if deadline else timeout

    def record_call(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        start: float,
        outcome: str,
        kind: str | None,
    ) -> None:
        backend = self.backend
        member = context.message.name
        backend.gateway.usage.call(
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
            backend.ready(len(tools))
            return tools
        except Exception as exc:
            backend.failure(exc)
            log_event(
                backend.gateway.logger,
                "catalog_unavailable",
                level=logging.WARNING,
                server=backend.name,
                error_category=type(exc).__name__,
                outcome="unavailable",
            )
            raise ToolError(f"{backend.name}: catalog unavailable ({type(exc).__name__})") from None

    async def bounded(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """A prompt or resource request within the server's timeout. One that times out, or
        fails and leaves no open connection, marks the server failed, as a failed catalog
        read does; a background read to cache the listings never does. The upstream client's
        own request timeout is the same length, so either timer may fire first."""
        backend = self.backend
        try:
            async with asyncio.timeout(self.timeout()):
                return await call_next(context)
        except Exception as exc:
            if backend.gateway.caching.get():
                raise
            if interruption(exc) == "timeout" or not backend.connected:
                backend.failure(exc)
                log_event(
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

    def settle(
        self,
        outcome: Outcome,
        context: MiddlewareContext[mt.CallToolRequestParams],
        start: float,
        fields: dict[str, Any],
    ) -> UnknownOutcome:
        """Log and count a dispatched call whose outcome is unknown, and build its error."""
        backend = self.backend
        log_event(
            backend.gateway.logger,
            outcome.event,
            level=logging.WARNING,
            **fields,
            duration=time.monotonic() - start,
            outcome="unknown",
            error_category=outcome.category,
        )
        if outcome.kind is not None:
            self.record_call(context, start, "unknown", outcome.kind)
        where = (
            f"{backend.name}:"
            if outcome.detail is None
            else f"{backend.name}/{context.message.name}: {outcome.detail};"
        )
        return UnknownOutcome(
            f"{where} dispatched outcome unknown. Do not replay.", category=outcome.error
        )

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
        backend.refuse_while_changing()
        task = asyncio.current_task()
        assert task is not None
        key = backend.active[task] = backend.instance()
        try:
            async with asyncio.timeout(self.timeout()):
                result = await call_next(context)
            backend.ready()
            log_event(
                gateway.logger,
                "tool_completed",
                **fields,
                duration=time.monotonic() - start,
                outcome="error" if result.is_error else "success",
            )
            self.record_call(
                context,
                start,
                "error" if result.is_error else "success",
                "tool_error" if result.is_error else None,
            )
            if result.is_error:
                return gateway.protection.sanitize_error(result)
            if gateway.call_path.get() == "python":
                # Stand-in: CodeMode would turn an image block into its base64 repr.
                source = f"{backend.name}.{context.message.name}"
                return await images.placeholders(gateway.results, result, source)
            return result
        except TimeoutError as exc:
            backend.failure(exc)
            raise self.settle(OUTCOMES["deadline"], context, start, fields) from None
        except asyncio.CancelledError:
            if task in backend.draining:
                gateway.note_failure(UnknownOutcome("Interrupted dispatched call"))
                task.uncancel()
                raise self.settle(OUTCOMES["drained"], context, start, fields) from None
            self.settle(OUTCOMES["cancelled"], context, start, fields)
            raise
        except ToolError as exc:
            category = interruption(exc)
            if category:
                backend.failure(exc)
                if category == "connection_lost":
                    await backend.close_client()  # The next call reconnects; never a replay.
                gateway.note_failure(
                    UnknownOutcome(
                        "Interrupted dispatched call",
                        category="timeout" if category == "timeout" else "outcome_unknown",
                    )
                )
                raise self.settle(OUTCOMES[category], context, start, fields) from None
            log_event(
                gateway.logger,
                "tool_failed",
                level=logging.WARNING,
                **fields,
                duration=time.monotonic() - start,
                outcome="error",
                error_category="tool_error",
            )
            self.record_call(context, start, "error", "tool_error")
            raise ToolError(gateway.protection.redact(str(exc))) from None
        except Exception as exc:
            backend.failure(exc)
            gateway.note_failure(UnknownOutcome("Interrupted dispatched call"))
            name = type(exc).__name__
            outcome = Outcome("tool_interrupted", name, "interrupted", f"interrupted ({name})")
            raise self.settle(outcome, context, start, fields) from None
        finally:
            backend.active.pop(task, None)
            backend.draining.discard(task)
            if (instance := backend.instances.get(key)) is not None:
                instance.used = time.monotonic()  # Idle time counts from the call's end.
