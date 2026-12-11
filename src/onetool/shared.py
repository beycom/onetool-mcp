"""The shared gateway: its discovery file and lock, its bearer token, starting it in the
background, who is connected, and the attach proxy.

`onetool serve --shared` writes `runtime/<config>/gateway.json` (owner-only) and holds
`runtime/<config>/gateway.lock` while it runs; a discovery file whose lock is free is stale.
With sharing on, `onetool serve` starts that gateway when none runs, reads the file and
relays one stdio client to it; the gateway exits once no client has been connected for
`shared.gateway_idle_seconds`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from onetool import __version__
from onetool.diagnostics import log_event

# FastMCP and the MCP SDK are imported where they are used: `onetool status` and `onetool stop`
# import this module to read the discovery file, and importing FastMCP takes about 0.3 s.
if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.client.transports import StreamableHttpTransport
    from fastmcp.server.auth import TokenVerifier
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.server.providers.proxy import StatefulProxyClient
    from mcp.server.session import ServerSession
    from mcp.types import (
        CallToolRequestParams,
        CallToolResult,
        Implementation,
        InitializeRequest,
        InitializeResult,
    )
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from onetool.config import LoadedConfig

try:
    import fcntl
except ImportError:  # Windows: no lock, so a discovery file is never proved stale.
    fcntl = None  # type: ignore[assignment]

DISCOVERY = "gateway.json"
# An auto-started gateway's stderr until it serves: why it failed to start, if it did.
START_LOG = "gateway-start.log"
LOCK = "gateway.lock"
CLIENT_HEADER = "x-onetool-client"
PROJECT_HEADER = "x-onetool-project"
# Sent by an attach process: its connection is the client's presence, so its close means
# the client left. URL clients and `onetool execute` calls go by idle expiry instead.
ATTACH_HEADER = "x-onetool-attach"
# How long an attach client may have no open request before it counts as gone, so a
# reconnect keeps its instances.
DEPARTURE_GRACE = 2.0
# How long a starting client waits for the gateway it started to write its discovery file.
START_SECONDS = 10.0
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# `onetool status`: it observes only, so its requests are not activity for the idle exit.
STATUS_CLIENT = "cli-status"
# The statuses FastMCP's Host and Origin guard refuses with, and what each refuses.
REFUSALS = {421: "host", 403: "origin"}
# The `_meta` key marking `execute`'s print output, so a client such as `onetool execute` can
# tell it from the returned value.
PRINTED = "onetool/printed"
# The `_meta` key marking a session notice; its value is "requested" for the reset the
# caller asked for, else "notice".
NOTICE = "onetool/notice"
# The request `_meta` key asking for a Python session of the call's own, discarded when it
# ends: how `onetool execute` without --session starts clean and runs beside other calls.
THROWAWAY = "onetool/throwaway"


def cli_client() -> Implementation:
    """How `onetool execute`, `search` and `info` introduce themselves."""
    from mcp.types import Implementation

    return Implementation(name="onetool-cli", version=__version__)


def try_lock(lock: IO[str]) -> bool:
    """Take an exclusive lock without waiting; False while another process holds it."""
    if fcntl is None:
        return True
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def token_verifier(expected: str, logger: logging.Logger) -> TokenVerifier:
    """The check every request to a shared gateway passes: it carries the per-start token."""
    from fastmcp.server.auth import AccessToken, TokenVerifier

    class SharedToken(TokenVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            if hmac.compare_digest(token.encode(), expected.encode()):
                return AccessToken(token=token, client_id="onetool", scopes=[])
            log_event(
                logger,
                "request_refused",
                level=logging.WARNING,
                outcome="error",
                error_category="authentication",
            )
            return None

    return SharedToken()


class SharedGateway:
    """The serving side: the held lock, the listening socket and the discovery file."""

    def __init__(
        self,
        runtime: Path,
        logger: logging.Logger,
        *,
        auto_started: bool = False,
        config_hash: str = "",
    ):
        self.runtime = runtime
        self.logger = logger
        self.token = secrets.token_urlsafe(32)
        self.auth = token_verifier(self.token, logger)
        self.auto_started = auto_started
        self.started = time.time()
        self.presence = Presence(logger)
        runtime.mkdir(parents=True, exist_ok=True)
        self.lock = open(runtime / LOCK, "a")
        # An attach checking for a stale discovery file holds the lock for an instant.
        deadline = time.monotonic() + 0.2
        while not (taken := try_lock(self.lock)) and time.monotonic() < deadline:
            time.sleep(0.02)
        if not taken:
            self.lock.close()
            try:
                pid = json.loads((runtime / DISCOVERY).read_text()).get("pid")
            except (OSError, ValueError, AttributeError):
                pid = None
            raise RuntimeError(
                f"a shared gateway is already running for this config (process {pid})"
            )
        # Ours now: a discovery file here is a crashed gateway's, naming a dead URL and
        # token, and a temporary one was left by a crash mid-write.
        (runtime / DISCOVERY).unlink(missing_ok=True)
        for left in runtime.glob(".gateway-*.json"):
            left.unlink(missing_ok=True)
        # Bound and listening before the discovery file names it, so an attach never
        # finds a port that refuses the connection.
        self.socket = socket.create_server(("127.0.0.1", 0))
        port = self.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.info = {
            "url": self.url,
            "token": self.token,
            "pid": os.getpid(),
            "version": __version__,
            "started": self.started,
            "auto_started": auto_started,
        }
        self.record(config_hash)

    def record(self, config_hash: str) -> None:
        """Write the discovery file, with the hash of the config this gateway now serves."""
        self.config_hash = self.info["config"] = config_hash
        fd, name = tempfile.mkstemp(dir=self.runtime, prefix=".gateway-", suffix=".json")
        with os.fdopen(fd, "w") as stream:
            json.dump(self.info, stream)
        os.replace(name, self.runtime / DISCOVERY)

    def serve(
        self,
        app: ASGIApp,
        gateway_idle_seconds: float,
        departed: Callable[[str], Awaitable[None]],
    ) -> None:
        """Serve the app on the bound socket until a signal stops it, or until no request
        has been open for `gateway_idle_seconds`.

        FastMCP's Host and Origin guard is the app's outermost layer, so no FastMCP
        middleware sees its refusals; this wrapper does, and logs them. It also sees every
        request open and close, which is how the gateway knows who is connected.
        """
        import uvicorn  # Only the serving side needs it; `onetool execute` stays light.

        logger = self.logger
        presence = self.presence

        async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return

            async def watch(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] in REFUSALS:
                    log_event(
                        logger,
                        "request_refused",
                        level=logging.WARNING,
                        outcome="error",
                        error_category=REFUSALS[message["status"]],
                    )
                await send(message)

            # Public ASGI only: the request's headers, and the app call returning when the
            # request ends, including when the client's connection drops.
            sent = dict(scope["headers"])
            client = sent.get(CLIENT_HEADER.encode(), b"").decode("latin-1")
            caller = client if CLIENT_ID.fullmatch(client) else None
            attached = ATTACH_HEADER.encode() in sent and caller is not None
            # The status client is self-declared through a header any caller can send, so a
            # caller could skip presence accounting with it. Accepted: the shared gateway
            # serves one user on this computer.
            if caller == STATUS_CLIENT:
                await app(scope, receive, watch)
                return
            presence.opened(caller, attached)
            try:
                await app(scope, receive, watch)
            finally:
                presence.closed(caller, attached)

        config = uvicorn.Config(
            guarded, lifespan="on", log_level="critical", ws="none", timeout_graceful_shutdown=2
        )
        server = uvicorn.Server(config)

        def exit_idle() -> None:
            log_event(logger, "gateway_idle_exit")
            server.should_exit = True

        async def run() -> None:
            presence.start(gateway_idle_seconds, exit_idle, departed)
            await server.serve(sockets=[self.socket])

        asyncio.run(run())

    def close(self) -> None:
        (self.runtime / DISCOVERY).unlink(missing_ok=True)
        self.socket.close()
        self.lock.close()


class Presence:
    """Who is connected to the shared gateway, from its open requests.

    An attach process holds one request open while it is attached (the 2026-07-28 `listen`
    stream, or the 2025-11-25 GET stream), so when its count stays at zero for
    DEPARTURE_GRACE the client has gone, by exit or by kill. With no request open at all,
    the gateway exits after `gateway_idle_seconds`; any request cancels that.
    """

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.open = 0
        self.attached: dict[str, int] = {}  # Open requests per attach client
        self.requests: dict[str, int] = {}  # Open requests per client ID, attached or not
        self.leaving: dict[str, asyncio.Task[None]] = {}
        self.idle: asyncio.Task[None] | None = None
        self.idle_exit_at: float | None = None  # Wall-clock time of the idle exit
        self.gateway_idle_seconds = 0.0
        self.exit: Callable[[], None] = lambda: None
        self.departed: Callable[[str], Awaitable[None]] | None = None

    def start(
        self,
        gateway_idle_seconds: float,
        exit: Callable[[], None],
        departed: Callable[[str], Awaitable[None]],
    ) -> None:
        """Start counting, inside the serving loop; the idle timer runs from the start."""
        self.gateway_idle_seconds, self.exit, self.departed = gateway_idle_seconds, exit, departed
        self.wait_idle()

    @property
    def clients(self) -> list[str]:
        """Attach clients connected now, or within the departure grace."""
        return sorted({*self.attached, *self.leaving})

    def opened(self, client: str | None, attached: bool) -> None:
        self.open += 1
        if self.idle is not None:
            self.idle.cancel()
            self.idle = self.idle_exit_at = None
        if client is not None:
            self.requests[client] = self.requests.get(client, 0) + 1
        if client is not None and attached:
            self.attached[client] = self.attached.get(client, 0) + 1
            if (leaving := self.leaving.pop(client, None)) is not None:
                leaving.cancel()  # Back within the grace: nothing closes.

    def closed(self, client: str | None, attached: bool) -> None:
        self.open -= 1
        if client is not None:
            self.requests[client] -= 1
            if not self.requests[client]:
                del self.requests[client]
        if client is not None and attached:
            self.attached[client] -= 1
            if not self.attached[client]:
                del self.attached[client]
                self.leaving[client] = asyncio.create_task(self.depart(client))
        if not self.open:
            self.wait_idle()

    def wait_idle(self) -> None:
        if self.departed is None:
            return  # Not serving yet.
        self.idle_exit_at = time.time() + self.gateway_idle_seconds
        self.idle = asyncio.create_task(self.exit_when_idle())

    def idle_exit_in(self, caller: str | None) -> float | None:
        """Seconds to the idle exit, leaving out the asking client's own open requests: a
        `onetool status` request alone would otherwise always hold the gateway open."""
        if self.idle_exit_at is not None:
            return max(0.0, self.idle_exit_at - time.time())
        own = self.requests.get(caller, 0) if caller is not None else 0
        if self.departed is not None and self.open == own:
            return self.gateway_idle_seconds
        return None

    async def exit_when_idle(self) -> None:
        await asyncio.sleep(self.gateway_idle_seconds)
        self.exit()

    async def depart(self, client: str) -> None:
        """Close a departed client's instances after the grace. Nothing awaits this task,
        so a failure is logged here; at shutdown, closing the servers closes the rest."""
        await asyncio.sleep(DEPARTURE_GRACE)
        self.leaving.pop(client, None)
        log_event(self.logger, "client_departed")
        assert self.departed is not None
        try:
            await self.departed(client)
        except Exception as exc:
            log_event(
                self.logger,
                "client_departure_failed",
                level=logging.WARNING,
                error_category=type(exc).__name__,
            )


def discover(runtime: Path) -> dict[str, Any] | None:
    """The running shared gateway's discovery record, of any version, or None when none
    runs."""
    path = runtime / DISCOVERY
    if not path.is_file() or fcntl is None:
        return None
    with open(runtime / LOCK, "a") as lock:
        if try_lock(lock):
            return None  # Nobody holds the lock: the file is left from a crash.
    try:
        info = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def running(runtime: Path) -> bool:
    """A shared gateway holds this config's lock, whether or not its file is written yet."""
    if fcntl is None:
        return False
    with open(runtime / LOCK, "a") as lock:
        return not try_lock(lock)


class Unavailable(Exception):
    """No shared gateway of this version can be used; the caller serves privately.
    `category` says why: start, version or unsupported."""

    def __init__(self, category: str, message: str, gateway_version: str | None = None):
        super().__init__(message)
        self.category = category
        self.gateway_version = gateway_version


def launch(config: LoadedConfig) -> subprocess.Popen[bytes]:
    """Start `onetool serve --shared` for this config in the background, detached from
    this process: its own session, no terminal, logging only to its configured file."""
    # The packaged executable is OneTool itself; from source, run the module.
    command = (
        [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "onetool"]
    )
    command += ["serve", "--shared", "--auto-started", "--config", str(config.path)]
    if config.secrets_path is not None:
        command += ["--secrets", str(config.secrets_path)]
    with open(config.runtime / START_LOG, "wb") as log:
        return subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,  # Until it serves; see quiet_stderr
            cwd=config.path.parent,  # Not the starter's folder, which may be removed first
            start_new_session=True,
        )


def quiet_stderr() -> None:
    """An auto-started gateway that serves stops writing to its start-up log: it logs to
    stderr for its whole life, which would grow the file without bound."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 2)
    os.close(devnull)


STALE_CONFIG = (
    "the config changed since the gateway started; call onetool_reload, or stop the gateway "
    "with onetool stop"
)


def config_hash(config: LoadedConfig) -> str:
    """One hash of the config file, every file it includes and the secrets file."""
    digest = hashlib.sha256()
    paths = [*config.sources, *([config.secrets_path] if config.secrets_path else [])]
    for path in paths:
        digest.update(str(path).encode() + b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"\0missing")
        digest.update(b"\0")
    return digest.hexdigest()


def stale(info: dict[str, Any], config: LoadedConfig) -> bool:
    """The running gateway serves a config other than the one on disk now."""
    return info.get("config") != config_hash(config)


def ensure(config: LoadedConfig) -> dict[str, Any]:
    """The running shared gateway of this OneTool version, started when none runs.

    Several clients starting at once each launch one; the lock keeps the first and the
    rest exit, so every client attaches to the same gateway. An older gateway with no
    client connected is stopped and replaced; one with clients, or a newer one, raises
    Unavailable("version"), so two versions never take turns replacing each other. A
    gateway serving an edited config is replaced when no client is connected, and kept
    otherwise; `stale` tells the caller to warn.
    """
    if fcntl is None:
        raise Unavailable("unsupported", "a shared gateway needs file locks")
    runtime = config.runtime
    runtime.mkdir(parents=True, exist_ok=True)
    info = discover(runtime)
    if info is not None and info.get("version") != __version__:
        replace_older(runtime, info)
        info = None
    if info is not None and stale(info, config) and stop_idle(runtime, info):
        info = None
    if info is not None:
        return info
    process = launch(config)
    deadline = time.monotonic() + START_SECONDS
    exited: float | None = None
    while time.monotonic() < deadline:
        if (info := discover(runtime)) is not None:
            return info
        if exited is None and process.poll() is not None:
            exited = time.monotonic()
        # Ours exited: it failed, unless it lost a race to a gateway that writes its file
        # right after taking the lock.
        if exited is not None and (not running(runtime) or time.monotonic() - exited > 1):
            break
        time.sleep(0.05)
    raise Unavailable("start", f"the shared gateway did not start; see {runtime / START_LOG}")


def older(version: Any) -> bool:
    """`version` is an older OneTool than this one; an unreadable one is not."""
    from packaging.version import InvalidVersion, Version

    try:
        return Version(str(version)) < Version(__version__)
    except InvalidVersion:
        return False


def replace_older(runtime: Path, info: dict[str, Any]) -> None:
    """Stop an older gateway that reports no connected client, and wait for it to go."""
    old = info.get("version")
    if not older(old):
        raise Unavailable(
            "version",
            f"the shared gateway runs OneTool {old} and this is {__version__}; "
            "serving privately while it runs",
            str(old),
        )
    if not stop_idle(runtime, info):
        raise Unavailable(
            "version",
            f"the shared gateway runs OneTool {old} and this is {__version__}, and it has "
            "clients connected; serving privately until it exits",
            str(old),
        )


def stop_idle(runtime: Path, info: dict[str, Any]) -> bool:
    """Stop a gateway that reports no connected client and wait for it to go; False when
    it has clients, cannot say, or does not exit in time."""
    try:
        status = asyncio.run(call(info, "onetool_get_status", {}, "replace", ""))
        gateway = (status.structured_content or {})["gateway"]
        clients, pid = gateway["clients"], int(gateway["pid"])
    except Exception:
        return False  # It cannot say it is idle, so it is treated as busy.
    if clients:
        return False
    # The pid the live gateway gave over its token; the file's may be a crashed one's.
    return stop(runtime, pid, START_SECONDS)


def stop(runtime: Path, pid: int, seconds: float) -> bool:
    """SIGTERM the gateway and wait for it to release the lock; False if it outlives
    `seconds`. Its servers close and run `on_close` first."""
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + seconds
    while running(runtime):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def headers(
    info: dict[str, Any], client_id: str, project: str, *, attach: bool = False
) -> dict[str, str]:
    """What a client sends the shared gateway: its token, who and where it is, and whether
    its connection is its presence."""
    sent = {
        "Authorization": f"Bearer {info['token']}",
        CLIENT_HEADER: client_id,
        # A header is ASCII and a folder name need not be: percent-encoded, read by `project_of`.
        PROJECT_HEADER: quote(project),
    }
    return {**sent, ATTACH_HEADER: "1"} if attach else sent


def project_of(received: dict[str, str]) -> str | None:
    """The project folder a request's headers name, as `headers` sent it; None for none."""
    return unquote(received.get(PROJECT_HEADER, "")) or None


class Unreachable(Exception):
    """The shared gateway named in the discovery file did not answer, or the connection
    dropped; a call that may have started has an unknown outcome."""


async def call(
    info: dict[str, Any],
    tool: str,
    arguments: dict[str, Any],
    client_id: str,
    project: str,
    meta: dict[str, Any] | None = None,
) -> CallToolResult:
    """One tool call to the shared gateway, over a session of its own."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from mcp.shared.exceptions import MCPError

    transport = StreamableHttpTransport(info["url"], headers=headers(info, client_id, project))
    client = Client(transport, client_info=cli_client())
    try:
        async with client:
            return await client.call_tool_mcp(tool, arguments, meta=meta)
    except MCPError:
        raise
    except Exception as exc:
        raise Unreachable(
            f"the shared gateway at {info['url']} did not answer ({type(exc).__name__})"
        ) from exc


def attach_proxy(
    config: LoadedConfig, info: dict[str, Any], logger: logging.Logger
) -> FastMCP[Any]:
    """A stdio server relaying one client to the shared gateway over one HTTP session.

    The session opens on the client's first request that needs the gateway, declaring
    that client's name and version, and then serves every request, so the gateway's
    list-change notifications reach this client; its open `listen` stream tells the
    gateway this client is still here. Nothing is retried: when the gateway goes away, the
    request that meets it fails, and the next finds or starts a gateway and opens anew.
    """
    # Only attach needs the proxy; `onetool execute` imports this module and stays light.
    from fastmcp.client.transports import StreamableHttpTransport
    from fastmcp.server.dependencies import get_context
    from fastmcp.server.middleware import Middleware
    from fastmcp.server.providers.proxy import FastMCPProxy, StatefulProxyClient
    from fastmcp.tools import ToolResult
    from mcp.shared.subscriptions import PromptsListChanged, ResourcesListChanged

    client_id, project = secrets.token_hex(8), os.getcwd()
    found = [info]
    # The open gateway session and what closes it.
    opened: list[tuple[StatefulProxyClient[StreamableHttpTransport], AsyncExitStack]] = []
    fronts: list[ServerSession] = []
    # The stdio client's name and version, from its 2025-11-25 handshake: the proxy
    # opens the gateway session while answering that handshake.
    declared: list[Implementation] = []
    opening = asyncio.Lock()

    async def close() -> None:
        for _, scope in opened:
            with suppress(Exception):  # A gateway that went away can't hear the close.
                await scope.aclose()
        opened.clear()

    async def current() -> StatefulProxyClient[StreamableHttpTransport]:
        """The gateway session, opened on first use with the stdio client's name."""
        async with opening:
            if opened:
                if opened[0][0].is_connected():
                    return opened[0][0]
                await close()
                found.clear()
                log_event(logger, "gateway_detached", level=logging.WARNING, transport="http")
            # A restarted gateway has a new url and token, so look it up again.
            if not found:
                try:
                    again = await asyncio.to_thread(ensure, config)
                except Unavailable as exc:
                    raise RuntimeError(
                        f"the shared gateway stopped and {exc}; restart this client"
                    ) from None
                found.append(again)
            info = found[0]
            params = get_context().session.client_params
            client = declared[0] if declared else params.client_info if params else None
            # `auto` negotiates 2026-07-28 with OneTool, the era whose `listen` stream
            # carries list changes.
            backend: StatefulProxyClient[StreamableHttpTransport] = StatefulProxyClient(
                StreamableHttpTransport(
                    info["url"], headers=headers(info, client_id, project, attach=True)
                ),
                mode="auto",
                client_info=client,
            )
            scope = AsyncExitStack()
            try:
                await scope.enter_async_context(backend)
            except Exception:
                found.clear()  # The next request looks the gateway up again.
                raise
            task = asyncio.create_task(relay(backend))
            task.add_done_callback(relayed)
            scope.callback(task.cancel)
            opened.append((backend, scope))
            log_event(logger, "gateway_attached", transport="http")
            return backend

    class Front(Middleware):
        """Remember the stdio client's session, so legacy-era clients hear list changes."""

        async def on_request(
            self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
        ) -> Any:
            ctx = context.fastmcp_context
            if ctx is not None and ctx.session not in fronts:
                fronts[:] = [ctx.session]
            return await call_next(context)

        async def on_call_tool(
            self, context: MiddlewareContext[CallToolRequestParams], call_next: CallNext[Any, Any]
        ) -> Any:
            """The gateway's status, as seen from this attach process."""
            result = await call_next(context)
            data = getattr(result, "structured_content", None)
            if context.message.name != "onetool_get_status" or not isinstance(data, dict):
                return result
            here = {"pid": os.getpid(), "client_id": client_id}
            rest = {key: value for key, value in data.items() if key != "role"}
            return ToolResult(structured_content={"role": "attached", "attach": here, **rest})

        async def on_initialize(
            self,
            context: MiddlewareContext[InitializeRequest],
            call_next: CallNext[InitializeRequest, InitializeResult | None],
        ) -> InitializeResult | None:
            declared[:] = [context.message.params.client_info]
            return await call_next(context)

    async def relay(backend: StatefulProxyClient[StreamableHttpTransport]) -> None:
        async with backend.listen(
            tools_list_changed=True, prompts_list_changed=True, resources_list_changed=True
        ) as changes:
            async for change in changes:
                if isinstance(change, PromptsListChanged):
                    await proxy.notify_prompts_changed()
                    sends = [session.send_prompt_list_changed for session in fronts]
                elif isinstance(change, ResourcesListChanged):
                    await proxy.notify_resources_changed()
                    sends = [session.send_resource_list_changed for session in fronts]
                else:
                    await proxy.notify_tools_changed()
                    sends = [session.send_tool_list_changed for session in fronts]
                for send in sends:
                    with suppress(Exception):  # The client left; nothing to tell.
                        await send()

    def relayed(task: asyncio.Task[None]) -> None:
        """List changes stop with a failed relay; say so, as the session may stay open."""
        if not task.cancelled() and (exc := task.exception()) is not None:
            log_event(
                logger,
                "gateway_detached",
                level=logging.WARNING,
                transport="http",
                error_category=type(exc).__name__,
            )

    @asynccontextmanager
    async def run_lifespan(server: FastMCP[Any]) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {}
        finally:
            await close()

    # Outside the proxy's own middleware, whose handshake already needs the gateway.
    proxy = FastMCPProxy(
        client_factory=current, name="OneTool", lifespan=run_lifespan, middleware=[Front()]
    )
    return proxy
