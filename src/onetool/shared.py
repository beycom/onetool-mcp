"""The shared gateway: its discovery file and lock, its bearer token, and the attach proxy.

`onetool serve --shared` writes `runtime/gateway.json` (owner-only) and holds
`runtime/gateway.lock` while it runs; a discovery file whose lock is free is stale.
`onetool serve --attach` reads it and relays one stdio client to that gateway.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import IO, Any

from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import FastMCPProxy, StatefulProxyClient
from mcp.server.session import ServerSession
from mcp.shared.subscriptions import PromptsListChanged, ResourcesListChanged

from onetool import __version__
from onetool.diagnostics import event

try:
    import fcntl
except ImportError:  # Windows: no lock, so a discovery file is never proved stale.
    fcntl = None  # type: ignore[assignment]

DISCOVERY = "gateway.json"
LOCK = "gateway.lock"
CLIENT_HEADER = "x-onetool-client"
PROJECT_HEADER = "x-onetool-project"
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def held(lock: IO[str]) -> bool:
    """Take an exclusive lock without waiting; False while another process holds it."""
    if fcntl is None:
        return True
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class SharedToken(TokenVerifier):
    """The per-start bearer token every request to a shared gateway must carry."""

    def __init__(self, logger: logging.Logger) -> None:
        super().__init__()
        self.logger = logger
        self.token = secrets.token_urlsafe(32)

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self.token.encode()):
            return AccessToken(token=token, client_id="onetool", scopes=[])
        event(
            self.logger,
            "request_refused",
            level=logging.WARNING,
            outcome="error",
            error_category="authentication",
        )
        return None


class SharedGateway:
    """The serving side: the held lock, the listening socket and the discovery file."""

    def __init__(self, runtime: Path, logger: logging.Logger):
        self.runtime = runtime
        self.auth = SharedToken(logger)
        runtime.mkdir(parents=True, exist_ok=True)
        self.lock = open(runtime / LOCK, "a")
        if not held(self.lock):
            self.lock.close()
            try:
                pid = json.loads((runtime / DISCOVERY).read_text()).get("pid")
            except (OSError, ValueError, AttributeError):
                pid = None
            raise RuntimeError(
                f"a shared gateway is already running for this config (process {pid})"
            )
        # Bound and listening before the discovery file names it, so an attach never
        # finds a port that refuses the connection.
        self.socket = socket.create_server(("127.0.0.1", 0))
        port = self.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        info = {
            "url": self.url,
            "token": self.auth.token,
            "pid": os.getpid(),
            "version": __version__,
            "started": time.time(),
        }
        fd, name = tempfile.mkstemp(dir=runtime, prefix=".gateway-", suffix=".json")
        with os.fdopen(fd, "w") as stream:
            json.dump(info, stream)
        os.replace(name, runtime / DISCOVERY)

    def close(self) -> None:
        (self.runtime / DISCOVERY).unlink(missing_ok=True)
        self.socket.close()
        self.lock.close()


def discover(runtime: Path) -> dict[str, Any] | None:
    """The running shared gateway's discovery record, or None when none runs."""
    path = runtime / DISCOVERY
    if not path.is_file() or fcntl is None:
        return None
    with open(runtime / LOCK, "a") as lock:
        if held(lock):
            return None  # Nobody holds the lock: the file is left from a crash.
    try:
        info = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    if info.get("version") != __version__:
        raise RuntimeError(
            f"the shared gateway runs OneTool {info.get('version')} and this is {__version__}; "
            "stop the shared gateway and start it again"
        )
    return info


def attach_proxy(info: dict[str, Any], logger: logging.Logger) -> FastMCP[Any]:
    """A stdio server relaying one client to the shared gateway over one HTTP session.

    One connected backend client serves every request, so the gateway's list-change
    notifications reach this client; nothing is retried.
    """
    headers = {
        "Authorization": f"Bearer {info['token']}",
        "X-OneTool-Client": secrets.token_hex(8),
        "X-OneTool-Project": os.getcwd(),
    }
    # `auto` negotiates 2026-07-28 with OneTool, the era whose `listen` stream carries
    # list changes.
    backend: StatefulProxyClient[StreamableHttpTransport] = StatefulProxyClient(
        StreamableHttpTransport(info["url"], headers=headers), mode="auto"
    )
    fronts: list[ServerSession] = []

    class Front(Middleware):
        """Remember the stdio client's session, so legacy-era clients hear list changes."""

        async def on_request(
            self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
        ) -> Any:
            ctx = context.fastmcp_context
            if ctx is not None and ctx.session not in fronts:
                fronts[:] = [ctx.session]
            return await call_next(context)

    async def relay() -> None:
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

    @asynccontextmanager
    async def lifespan(server: FastMCP[Any]) -> AsyncIterator[dict[str, Any]]:
        async with backend:
            event(logger, "gateway_attached", transport="http")
            task = asyncio.create_task(relay())
            try:
                yield {}
            finally:
                task.cancel()

    proxy = FastMCPProxy(client_factory=lambda: backend, name="OneTool", lifespan=lifespan)
    proxy.add_middleware(Front())
    return proxy
