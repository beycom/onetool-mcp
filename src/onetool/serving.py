"""The gateway's HTTP side: its token file, its listening socket, starting it in the
background, and the calls the CLI makes to it.

`onetool serve` listens on `127.0.0.1:<gateway.port>` and accepts only requests carrying
the token in `runtime/<config>/token`, a file readable by its owner alone. The port is the
lock: a second gateway for the config cannot bind it. Nothing here keeps a process ID or a
discovery file; a command that needs the running gateway asks it, over the token.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import http.client
import logging
import os
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from onetool import __version__
from onetool.diagnostics import log_event

# FastMCP and the MCP SDK are imported where they are used: `onetool status` and `onetool stop`
# import this module to look for a gateway, and importing FastMCP takes about 0.3 s.
if TYPE_CHECKING:
    from fastmcp.server.auth import TokenVerifier
    from mcp.types import CallToolResult, Implementation
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from onetool.config import LoadedConfig

TOKEN = "token"
# A background gateway's stderr until it serves: why it failed to start, if it did.
START_LOG = "gateway-start.log"
# How long `onetool start` waits for the gateway it started to answer.
START_SECONDS = 15.0
# A status call reads state and connects no server, so it answers at once or not at all.
STATUS_SECONDS = 10.0
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# `onetool status`, `start` and `stop`: they observe only, so status does not list them.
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


def address(config: LoadedConfig, client: str | None = None, project: str | None = None) -> str:
    """The URL an MCP client is given; the client ID and project folder, when it names
    them, are parameters of the URL, percent-encoded."""
    url = f"http://127.0.0.1:{config.model.gateway.port}/mcp"
    query = {"client": client, "project": project}
    named = {key: value for key, value in query.items() if value}
    return f"{url}?{urlencode(named, safe='/', quote_via=quote)}" if named else url


def cli_client() -> Implementation:
    """How `onetool execute`, `search` and `info` introduce themselves."""
    from mcp.types import Implementation

    return Implementation(name="onetool-cli", version=__version__)


def read_token(runtime: Path) -> str | None:
    """The config's token, or None when no command has made one yet."""
    try:
        return (runtime / TOKEN).read_text().strip() or None
    except OSError:
        return None


def ensure_token(runtime: Path) -> str:
    """The config's token, made on first use: 32 random bytes in a file only its owner can
    read. The runtime folder ignores itself in git, so a config kept in a repository
    cannot commit its token."""
    runtime.mkdir(parents=True, exist_ok=True)
    with suppress(FileExistsError), open(runtime / ".gitignore", "x") as ignore:
        ignore.write("# Written by OneTool: nothing in this folder belongs in git.\n*\n")
    if (token := read_token(runtime)) is not None:
        return token
    fd, name = tempfile.mkstemp(dir=runtime, prefix=".token-")  # Created owner-only
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32))
        # A link fails where a rename would overwrite, so two first commands agree on one.
        with suppress(FileExistsError):
            os.link(name, runtime / TOKEN)
    finally:
        os.unlink(name)
    token = read_token(runtime)
    if token is None:
        raise OSError(f"cannot read the token file {runtime / TOKEN}")
    return token


def rotate_token(runtime: Path) -> None:
    """Replace the token. A running gateway keeps the old one, so the caller checks none
    runs first."""
    ensure_token(runtime)
    fd, name = tempfile.mkstemp(dir=runtime, prefix=".token-")
    with os.fdopen(fd, "w") as stream:
        stream.write(secrets.token_urlsafe(32))
    os.replace(name, runtime / TOKEN)


def token_verifier(expected: str, logger: logging.Logger) -> TokenVerifier:
    """The check every request to the gateway passes: it carries the config's token."""
    from fastmcp.server.auth import AccessToken, TokenVerifier

    class GatewayToken(TokenVerifier):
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

    return GatewayToken()


class PortInUse(Exception):
    """The config's port is taken, or what answers on it is not this config's gateway."""


class Refused(PortInUse):
    """The gateway on the port refused this config's token, so the call did not run."""

    def __init__(self, config: LoadedConfig):
        super().__init__(
            f"the gateway on port {config.model.gateway.port} refused this config's token, "
            "so the call did not run: another config's gateway holds the port, or the token "
            "file changed since this config's gateway started (its log names its process). "
            "gateway.port sets a different port"
        )


class Unreachable(Exception):
    """The gateway did not answer, or the connection dropped; a call that may have started
    has an unknown outcome."""


class Unavailable(Exception):
    """The gateway could not be started or stopped; the message says why."""


class Listener:
    """The serving side: the token check, the bound socket and the config being served."""

    def __init__(self, config: LoadedConfig, logger: logging.Logger):
        self.logger = logger
        self.token = ensure_token(config.runtime)
        path = config.runtime / TOKEN
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise PermissionError(
                f"{path} can be read by other users; run chmod 600 on it, or delete it "
                "and give every client the new token"
            )
        self.auth = token_verifier(self.token, logger)
        self.started = time.time()
        self.url = address(config)
        self.config_hash = config_hash(config)
        port = config.model.gateway.port
        try:
            # Bound before anything else starts: the port is this config's lock.
            self.socket = socket.create_server(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            raise PortInUse(
                f"port {port} on 127.0.0.1 is in use: by this config's gateway if onetool "
                "status shows one, else by another program. gateway.port sets a different port"
            ) from None

    def serve(self, app: ASGIApp) -> None:
        """Serve the app on the bound socket until a signal stops it.

        FastMCP's Host and Origin guard is the app's outermost layer, so no FastMCP
        middleware sees its refusals; this wrapper does, and logs them.
        """
        import uvicorn  # Only the serving side needs it; `onetool execute` stays light.

        logger = self.logger

        async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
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

            await app(scope, receive, watch if scope["type"] == "http" else send)

        # log_config=None: uvicorn's default logging setup closes every handler already
        # installed, which would end the log file's lock and with it its rotation.
        config = uvicorn.Config(
            guarded,
            lifespan="on",
            log_config=None,
            log_level="critical",
            ws="none",
            timeout_graceful_shutdown=2,
        )
        asyncio.run(uvicorn.Server(config).serve(sockets=[self.socket]))

    def close(self) -> None:
        self.socket.close()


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


def answering(config: LoadedConfig) -> bool:
    """Something accepts connections on the config's port. A gateway binds the port before
    it is ready, so a request to one that is still starting waits; it is not refused."""
    try:
        socket.create_connection(("127.0.0.1", config.model.gateway.port), timeout=1).close()
    except OSError:
        return False
    return True


def refuses(config: LoadedConfig, token: str) -> bool:
    """Whether what listens on the port answers 401 to this config's token. Asked with
    one plain request after a call fails: the MCP client reports every HTTP error alike,
    without its status."""
    connection = http.client.HTTPConnection("127.0.0.1", config.model.gateway.port, timeout=5)
    try:
        connection.request("GET", "/mcp", headers={"Authorization": f"Bearer {token}"})
        return connection.getresponse().status == 401
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


async def call(
    config: LoadedConfig,
    tool: str,
    arguments: dict[str, Any],
    client_id: str,
    project: str = "",
    meta: dict[str, Any] | None = None,
) -> tuple[CallToolResult, str | None]:
    """One tool call to the config's gateway, and the gateway's OneTool version.

    The client ID and project folder go in the URL, as any client's do; the token goes in
    the Authorization header and nowhere else.
    """
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from mcp.shared.exceptions import MCPError

    token = read_token(config.runtime)
    if token is None:  # No command of this config made one, so the gateway is not its own.
        raise Refused(config)
    transport = StreamableHttpTransport(
        address(config, client_id, project), headers={"Authorization": f"Bearer {token}"}
    )
    client = Client(transport, client_info=cli_client())
    try:
        async with client:
            served = client.server_info
            result = await client.call_tool_mcp(tool, arguments, meta=meta)
            return result, served.version if served is not None else None
    except Exception as exc:
        if await asyncio.to_thread(refuses, config, token):
            raise Refused(config) from exc
        if isinstance(exc, MCPError):
            raise
        raise Unreachable(
            f"the gateway at {address(config)} did not answer ({type(exc).__name__})"
        ) from exc


def gateway_of(config: LoadedConfig) -> dict[str, Any] | None:
    """This config's running gateway, as it describes itself: its process ID, URL, version
    and clients. None when nothing listens on the port; PortInUse when what listens there
    is not this config's gateway."""
    if not answering(config):
        return None
    request = call(config, "onetool_get_status", {}, STATUS_CLIENT)
    try:
        result, _ = asyncio.run(asyncio.wait_for(request, STATUS_SECONDS))
        return dict((result.structured_content or {})["gateway"])
    except Refused:
        raise
    except Exception:
        raise PortInUse(
            f"what listens on port {config.model.gateway.port} does not answer as this "
            "config's gateway; stop it, or set gateway.port to another port"
        ) from None


def launch(config: LoadedConfig) -> subprocess.Popen[bytes]:
    """Start `onetool serve` for this config in the background, detached from this
    process: its own session, no terminal, logging only to its configured file."""
    # The packaged executable is OneTool itself; from source, run the module.
    command = (
        [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "onetool"]
    )
    command += ["serve", "--background", "--config", str(config.path)]
    if config.secrets_path is not None:
        command += ["--secrets", str(config.secrets_path)]
    config.runtime.mkdir(parents=True, exist_ok=True)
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
    """A background gateway that serves stops writing to its start-up log: it logs to
    stderr for its whole life, which would grow the file without bound."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 2)
    os.close(devnull)


def start(config: LoadedConfig) -> bool:
    """Run this config's gateway in the background and wait until it answers; False when
    it was already running.

    Several commands starting at once each launch one; the port keeps the first and the
    rest exit, so every command ends on the same gateway.
    """
    if gateway_of(config) is not None:
        return False
    process = launch(config)
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        exited = process.poll() is not None
        if answering(config):
            # Waits until it is ready; raises when it is not this config's gateway.
            gateway_of(config)
            return True
        if exited:
            break
        time.sleep(0.05)
    log = config.runtime / START_LOG
    with suppress(OSError):
        lines = log.read_text(errors="replace").strip().splitlines()
        if lines:
            raise Unavailable(f"the gateway did not start: {lines[-1]}")
    raise Unavailable(f"the gateway did not start; see {log}")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop(config: LoadedConfig, seconds: float) -> int | None:
    """SIGTERM this config's gateway and wait for it to exit, so its servers have closed
    and run `on_close`; its process ID, or None when none runs."""
    found = gateway_of(config)
    if found is None:
        return None
    # The process ID the live gateway gave over its token: never a stale file's.
    pid = int(found["pid"])
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() > deadline:
            raise Unavailable(
                f"the gateway (process {pid}) did not exit within {seconds:g} seconds"
            )
        time.sleep(0.05)
    return pid
