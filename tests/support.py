"""What the tests share: the fixture servers' config entries, a served or in-memory
gateway with its client, and the waits. Tests import these; no test file imports
another."""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import yaml
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.client.stdio import get_default_environment

FIXTURE = Path(__file__).parent / "fixtures/fixture_server.py"
# One place picks the MCP protocol era for every real-client test:
# "auto" negotiates 2026-07-28 against OneTool, "legacy" pins the 2025-11-25 handshake.
MODE: Any = os.environ.get("ONETOOL_TEST_MODE", "auto")


def runtime_of(directory: Path, config: str = "config with spaces") -> Path:
    """The runtime folder of a config in `directory`: runtime/<config file stem>/."""
    return directory / "runtime" / config


def config_yaml(data: dict[str, Any], port: int | None = None) -> str:
    """A test config; with `port`, a gateway's own, so no test binds the default port."""
    gateway = {**data.get("gateway", {}), **({"port": port} if port else {})}
    document = {"version": 4, **data, **({"gateway": gateway} if gateway else {})}
    return yaml.safe_dump(document, sort_keys=False)


def rewrite(config: Path, data: dict[str, Any]) -> None:
    """Replace a served config, keeping the port its gateway listens on: a changed
    `gateway.port` is a restart, which a reload refuses."""
    port = (yaml.safe_load(config.read_text()).get("gateway") or {}).get("port")
    config.write_text(config_yaml(data, port))


def stdio(events: Path | None = None, **overrides: Any) -> dict[str, Any]:
    args = [str(FIXTURE.resolve())]
    if events:
        args += ["--events", str(events)]
    return {"command": sys.executable, "args": args, **overrides}


LISTENING = "OneTool gateway listening on"


@dataclass
class Served:
    """A gateway a test started: where it listens and what a client needs to reach it."""

    port: int
    token: str
    config: Path
    stderr: Path
    process: asyncio.subprocess.Process

    def url(self, client: str | None = None, project: Path | str | None = None) -> str:
        """The gateway's URL, with the client ID and project folder a test names."""
        query = {"client": client, "project": project and str(project)}
        named = {key: value for key, value in query.items() if value}
        base = f"http://127.0.0.1:{self.port}/mcp"
        return f"{base}?{urlencode(named, safe='/', quote_via=quote)}" if named else base

    def client(
        self,
        client: str | None = None,
        project: Path | str | None = None,
        *,
        mode: Any = MODE,
        **options: Any,
    ) -> Client[Any]:
        """A client holding what any MCP client is given: the URL and the header."""
        headers = {"Authorization": f"Bearer {self.token}"}
        transport = StreamableHttpTransport(self.url(client, project), headers=headers)
        return Client(transport, timeout=20, mode=mode, **options)


async def stopped(process: asyncio.subprocess.Process, seconds: float = 30) -> int:
    """SIGTERM a gateway and wait for its exit, so its servers have closed."""
    if process.returncode is None:
        process.terminate()
    try:
        return await asyncio.wait_for(process.wait(), seconds)
    except TimeoutError:
        process.kill()
        return await process.wait()


@asynccontextmanager
async def served(
    directory: Path,
    data: dict[str, Any] | str,
    env: dict[str, str] | None = None,
    *,
    name: str = "config with spaces",
    secrets: Path | None = None,
) -> AsyncIterator[Served]:
    """`onetool serve` for a config in `directory`, on a free port, listening before this
    yields; stopped on exit. `data` is the config, or the text of one with no `gateway`
    section. The environment is the small one an MCP client gives a server it launches,
    plus `env`."""
    directory.mkdir(exist_ok=True)
    config = directory / f"{name}.yaml"
    stderr = directory / "stderr.log"
    for attempt in range(5):
        # Another test can take a free port between choosing and binding: choose again.
        port = free_port()
        config.write_text(
            f"{data}\ngateway:\n  port: {port}\n"
            if isinstance(data, str)
            else config_yaml(data, port)
        )
        with stderr.open("ab") as log:
            before = log.tell()  # An earlier gateway of the test wrote here too.
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "onetool",
                "serve",
                "--config",
                str(config),
                *(["--secrets", str(secrets)] if secrets else []),
                env={**get_default_environment(), **(env or {})},
                stdout=subprocess.DEVNULL,
                stderr=log,
            )
        # Its own line, by its port: gateways started side by side can share this file.
        listening = f"{LISTENING} http://127.0.0.1:{port}/mcp"
        while listening not in (said := stderr.read_text()[before:]) and process.returncode is None:
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), 0.02)
        if listening in said:
            break
        assert "is in use" in said and attempt < 4, f"the gateway did not start: {said}"
    try:
        token = (runtime_of(directory, name) / "token").read_text()
        yield Served(port, token, config, stderr, process)
    finally:
        await stopped(process)


@contextmanager
def started(directory: Path, data: dict[str, Any]) -> Iterator[Path]:
    """A background gateway for a config in `directory`, as `onetool start` runs it;
    stopped with `onetool stop`. Yields the config, for the commands a test runs."""
    config = directory / "onetool.yaml"
    command = [sys.executable, "-m", "onetool"]
    for attempt in range(5):
        config.write_text(config_yaml(data, free_port()))
        begun = subprocess.run(
            [*command, "start", "--config", str(config)], capture_output=True, text=True
        )
        if begun.returncode == 0:
            break
        assert "in use" in begun.stderr and attempt < 4, begun.stderr
    try:
        yield config
    finally:
        subprocess.run([*command, "stop", "--config", str(config)], check=True, timeout=60)


@asynccontextmanager
async def connected(
    directory: Path, data: dict[str, Any], env: dict[str, str] | None = None
) -> AsyncIterator[tuple[Client[Any], Path, Path]]:
    """One client of a gateway started for the test, connected as any MCP client is."""
    async with served(directory, data, env) as gateway, gateway.client() as client:
        yield client, gateway.config, gateway.stderr


@asynccontextmanager
async def local(
    directory: Path, data: dict[str, Any]
) -> AsyncIterator[tuple[Client[Any], Path, None]]:
    """The gateway `onetool serve` builds, reached in process instead of over HTTP.

    Same config loading, log sinks and redaction; only the transport differs. For contracts
    that do not depend on the gateway process: its start-up, exit, signals, stdout, stderr
    and environment stay with connected().
    """
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    directory.mkdir(exist_ok=True)
    config = directory / "config with spaces.yaml"
    config.write_text(config_yaml(data))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, timeout=20, mode=MODE) as client:
            yield client, config, None


def plain_secrets(directory: Path, **values: str) -> None:
    """A plain secrets.yaml beside connected()'s config, which serve reads: with the
    config's env, the only source of ${NAME}."""
    directory.mkdir(exist_ok=True)
    (directory / "secrets.yaml").write_text(yaml.safe_dump(values))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def http_fixture(*args: str, script: Path = FIXTURE) -> AsyncIterator[int]:
    """A fixture server over HTTP on a free loopback port, listening before this yields
    its port; stopped on exit."""
    port = free_port()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        "--port",
        str(port),
        *args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 0.1)
                writer.close()
                await writer.wait_closed()
                break
            except (OSError, TimeoutError):
                assert process.returncode is None, "the HTTP fixture exited"
                await asyncio.sleep(0.05)
        else:
            raise AssertionError("the HTTP fixture did not start")
        yield port
    finally:
        process.terminate()
        await asyncio.wait_for(process.wait(), 5)


def gone(pid: int) -> bool:
    """True when no process has this PID. Never signals on Windows, where kill terminates."""
    if sys.platform == "win32":
        import subprocess

        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        )
        return str(pid) not in listed.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# The session each test client keeps, as an agent keeps the name its first result gave.
KEPT: weakref.WeakKeyDictionary[Client[Any], str | None] = weakref.WeakKeyDictionary()


async def execute(client: Client[Any], code: str, *, reset: bool = False, **kwargs: Any) -> Any:
    """Run code as an agent that keeps its session: the client's first call opens one, and
    later calls pass its issued name. With sessions off there is no name to keep."""
    if client not in KEPT:
        opened = await client.call_tool("execute", {"code": "pass"})
        text = "".join(getattr(item, "text", "") for item in opened.content)
        issued = re.search(r'pass session="([^"]+)"', text)
        KEPT[client] = issued[1] if issued else None
    session = KEPT[client]
    arguments: dict[str, Any] = {"code": code}
    if session is not None:
        arguments["session"] = session
    if reset:
        arguments["reset"] = True
    return await client.call_tool("execute", arguments, **kwargs)


async def eventually(check: Any, seconds: float = 5) -> Any:
    """Await `check()` until it returns a true value, polling every 50 ms for up to `seconds`;
    for side effects that land in another process, instead of a fixed sleep."""
    for _ in range(int(seconds / 0.05)):
        if value := await check():
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"condition not reached in {seconds:g} s")


def vendor(events: Path | None = None, **overrides: Any) -> dict[str, Any]:
    """The vendor fixture, with the one rule that drops its `acme_` prefix unless overridden."""
    server = stdio(events, **{"rename_tools": {"acme_*": "*"}, **overrides})
    server["args"] = [*server["args"], "--vendor"]
    return server


def calls(events: Path) -> list[str]:
    return [json.loads(line)["event"] for line in events.read_text().splitlines()]


def dispatched(events: Path) -> list[str]:
    return [event for event in calls(events) if event.startswith("call:")]
