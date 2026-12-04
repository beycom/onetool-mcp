"""Memory of 1 to N agent sessions: direct servers, a private OneTool each, or one shared.

Run through `bench.py --memory --sessions 1,2,4,8`. The bench process plays the agents,
one MCP client per session, and its own memory is left out: the agent is the same in every
set-up. Everything it starts is measured as process trees from `ps`, split into OneTool,
upstream servers and browsers. Remote HTTP servers cost no local memory and are not started.

- direct: each session starts every local server itself, as an agent without OneTool does;
  a started HTTP server gets its own process and port per session.
- private: one `onetool serve` per session.
- shared: one `onetool serve --shared` and one `onetool serve --attach` per session.

Two states per cell: idle (connected, tools listed, nothing called) and in use (every local
server started, and each call in the calls file made once per session). Only counts and MiB
are printed and saved.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from mcp.client.stdio import get_default_environment

from onetool.config import HttpServer, LoadedConfig, StdioServer, load_config

SETUPS = ("direct", "private", "shared")
BROWSER = re.compile(r"chrom|headless_shell|Google Chrome|firefox|webkit", re.IGNORECASE)
ONETOOL = re.compile(r"-m onetool |/onetool serve|/monty ")  # With its Python workers
# A login or OAuth flow must never start during a run: it would mean a real account was used.
AUTH = re.compile(r"needs_login|login_|oauth|authoriz", re.IGNORECASE)
MIB = 1024 * 1024

# The fixture servers' calls: one per server, the same in every set-up.
FIXTURE_CALLS: dict[str, Any] = {
    "alpha": {
        "direct": {"tool": "add", "arguments": {"a": 1, "b": 2}},
        "onetool": "alpha.add(a=1, b=2)",
    },
    "beta": {
        "direct": {"tool": "add", "arguments": {"a": 1, "b": 2}},
        "onetool": "beta.add(a=1, b=2)",
    },
}


def processes() -> dict[int, tuple[int, int, str]]:
    """Every process: pid → (parent pid, RSS in KiB, command line)."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,rss=,command="], capture_output=True, text=True, check=True
    ).stdout
    table = {}
    for line in out.splitlines():
        pid, ppid, rss, command = line.split(None, 3)
        table[int(pid)] = (int(ppid), int(rss), command)
    return table


def name(command: str) -> str:
    return command.split()[0].rsplit("/", 1)[-1]


class Watch:
    """The processes one cell starts: its own descendants, and new processes that left its
    tree (a server's daemon, such as agent-browser's) when their command names a configured
    server, with their descendants. Other new processes on the machine are not counted."""

    def __init__(self, servers: frozenset[str]):
        self.servers = servers
        self.before = set(processes())
        self.seen: dict[int, tuple[str, str]] = {}  # pid → (command, its parent's command)
        self.daemons: dict[int, str] = {}  # Detached servers the cell started: pid → command

    def ours(self, command: str) -> bool:
        return any(server in command for server in self.servers)

    def tree(self) -> dict[str, int]:
        """RSS in MiB by kind; remembers each process and its parent for leftovers."""
        table = processes()
        children: dict[int, list[int]] = {}
        for pid, (ppid, _, _) in table.items():
            children.setdefault(ppid, []).append(pid)

        def below(roots: list[int]) -> set[int]:
            found, stack = set(roots), list(roots)
            while stack:
                for pid in children.get(stack.pop(), []):
                    found.add(pid)
                    stack.append(pid)
            return found

        found = below([os.getpid()]) - {os.getpid()}
        roots = [
            pid
            for pid, (ppid, _, command) in table.items()
            if ppid == 1 and pid not in self.before and self.ours(command)
        ]
        self.daemons.update({pid: table[pid][2] for pid in roots})
        detached = below(roots) - found
        sizes = {"onetool": 0, "servers": 0, "browsers": 0, "detached": 0}
        for pid in found | detached:
            ppid, rss, command = table[pid]
            if command.startswith("ps -axo"):
                continue  # This probe
            parent = table[ppid][2] if ppid in table else ""
            self.seen.setdefault(pid, (command, parent))
            # A browser counts as one wherever it runs; "detached" is a daemon's own part.
            kind = (
                "browsers"
                if BROWSER.search(command)
                else "detached"
                if pid in detached
                else "onetool"
                if ONETOOL.search(command)
                else "servers"
            )
            sizes[kind] += rss
        sizes = {kind: round(kib / 1024) for kind, kib in sizes.items()}
        sizes["total"] = sum(sizes.values())
        return sizes

    async def settled(self) -> dict[str, int]:
        """Sample every 0.5 s until the total moves less than 2 % over 2 s; at most 10 s."""
        samples = [self.tree()]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            samples.append(self.tree())
            window = [s["total"] for s in samples[-5:]]
            if len(window) == 5 and max(window) - min(window) <= 0.02 * max(window):
                break
        return samples[-1]

    def stop_daemons(self) -> list[str]:
        """End the server daemons the cell started, such as agent-browser's, which outlive
        their client by design; the next cell must not inherit them."""
        table = processes()
        stopped = []
        for pid, command in self.daemons.items():
            if pid in table and table[pid][2] == command:
                os.kill(pid, signal.SIGTERM)
                stopped.append(name(command))
        return sorted(stopped)

    async def leftovers(self) -> list[str]:
        """The cell's processes still running 10 s after it closed, each with the command
        that started it."""
        deadline = time.monotonic() + 10
        while True:
            table = processes()
            alive = [
                f"{name(command)} (from {name(parent) if parent else '?'})"
                for pid, (command, parent) in self.seen.items()
                if pid in table and table[pid][2] == command
            ]
            if not alive or time.monotonic() > deadline:
                return sorted(alive)
            await asyncio.sleep(0.5)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def environment(server: StdioServer | HttpServer) -> dict[str, str]:
    inherited = dict(os.environ) if server.inherit_env else {}
    return {**get_default_environment(), **inherited, **server.env}


def local(server: StdioServer | HttpServer) -> bool:
    return isinstance(server, StdioServer) or server.command is not None


async def spawn(
    command: str, args: list[str], cwd: str | None, env: dict[str, str] | None
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        command,
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            process.kill()
            await process.wait()


def listening(port: int) -> bool:
    """Something accepts at localhost:port, over IPv4 or IPv6."""
    try:
        socket.create_connection(("localhost", port), timeout=0.5).close()
    except OSError:
        return False
    return True


@asynccontextmanager
async def started(server: HttpServer) -> AsyncIterator[str]:
    """One process of a started HTTP server on a port of its own: its url."""
    assert server.command is not None
    old = str(server.url.split(":")[-1].split("/")[0])
    port = str(free_port())
    args = [arg.replace(old, port) for arg in server.args]
    process = await spawn(server.command, args, server.cwd, environment(server))
    try:
        deadline = time.monotonic() + server.timeout_seconds
        while not listening(int(port)):
            if process.returncode is not None or time.monotonic() > deadline:
                raise SystemExit("a started server did not listen")
            await asyncio.sleep(0.1)
        yield server.url.replace(f":{old}", f":{port}", 1)
    finally:
        await stop(process)


async def direct(stack: AsyncExitStack, loaded: LoadedConfig) -> dict[str, Client[Any]]:
    """One session's own connection to each local server."""
    clients: dict[str, Client[Any]] = {}
    for name in loaded.model.servers:
        server = loaded.resolve_server(name, str(loaded.path.parent))
        if not server.enabled or not local(server):
            continue
        if isinstance(server, StdioServer):
            transport: Any = StdioTransport(
                server.command,
                server.args,
                env=environment(server),
                cwd=server.cwd,
                keep_alive=False,  # The process ends with its session
            )
        else:
            transport = StreamableHttpTransport(await stack.enter_async_context(started(server)))
        clients[name] = await stack.enter_async_context(Client(transport, timeout=120))
        await clients[name].list_tools()
    return clients


def own_ports(config: Path, session: int) -> Path:
    """A copy of the config whose started HTTP servers listen on ports of their own: private
    gateways each start their own, and one config's fixed port admits one gateway."""
    copied = yaml.safe_load(config.read_text())
    started = [
        s for s in copied["servers"].values() if s.get("transport") == "http" and s.get("command")
    ]
    if not started:
        return config
    for server in started:
        old, port = server["url"].split(":")[-1].split("/")[0], str(free_port())
        server["url"] = server["url"].replace(f":{old}", f":{port}", 1)
        server["args"] = [arg.replace(old, port) for arg in server.get("args", [])]
    path = config.with_name(f"onetool-{session}.yaml")
    path.write_text(yaml.safe_dump(copied, sort_keys=False))
    return path


async def onetool(stack: AsyncExitStack, config: Path, mode: str) -> Client[Any]:
    args = [
        "-m",
        "onetool",
        "serve",
        *(["--attach"] if mode == "attach" else []),
        "--config",
        str(config),
    ]
    transport = StdioTransport(
        sys.executable,
        args,
        cwd=str(config.parent),
        log_file=config.parent / f"{mode}.log",
        keep_alive=False,  # The process ends with its session
    )
    client: Client[Any] = await stack.enter_async_context(Client(transport, timeout=120))
    await client.list_tools()
    return client


async def shared_gateway(stack: AsyncExitStack, config: Path) -> None:
    # It logs to the copy's logging.file, beside the other gateways.
    args = ["-m", "onetool", "serve", "--shared", "--config", str(config)]
    process = await spawn(sys.executable, args, str(config.parent), None)
    stack.push_async_callback(stop, process)
    discovery = config.parent / "runtime" / "gateway.json"
    for _ in range(300):
        if discovery.is_file():
            return
        await asyncio.sleep(0.1)
    raise SystemExit("the shared gateway did not start")


def text(value: Any, session: int) -> Any:
    """The calls file's values, with {session} as this session's number."""
    return json.loads(json.dumps(value).replace("{session}", str(session)))


async def use(
    setup: str, client: Any, loaded: LoadedConfig, calls: dict[str, Any], session: int
) -> None:
    """Start every local server, then make each call once."""
    if setup == "direct":
        for name, call in calls.items():
            if name in client:
                step = text(call["direct"], session)
                await client[name].call_tool(step["tool"], step.get("arguments") or {})
        return
    names = [n for n, s in loaded.model.servers.items() if s.enabled and local(s)]
    for name in names:
        await client.call_tool("onetool_servers", {"action": "refresh", "name": name})
    lines = [
        f"await {text(call['onetool'], session)}" for name, call in calls.items() if name in names
    ]
    if lines:
        await client.call_tool("execute", {"code": "\n".join(lines) + "\nreturn 0"})


async def cell(
    setup: str, count: int, config: Path, loaded: LoadedConfig, calls: dict[str, Any]
) -> dict[str, Any]:
    watch = Watch(servers(loaded))
    async with AsyncExitStack() as stack:
        if setup == "shared":
            await shared_gateway(stack, config)
        sessions: list[Any] = []
        for number in range(count):
            if setup == "direct":
                sessions.append(await direct(stack, loaded))
            elif setup == "shared":
                sessions.append(await onetool(stack, config, "attach"))
            else:
                sessions.append(await onetool(stack, own_ports(config, number), "serve"))
        idle = await watch.settled()
        for number, client in enumerate(sessions):
            await use(setup, client, loaded, calls, number)
        busy = await watch.settled()
    # A process the cell started that outlived it: a server's daemon, or a leak.
    daemons = watch.stop_daemons()
    return {
        "idle": idle,
        "in_use": busy,
        "daemons_stopped": daemons,
        "left_running": await watch.leftovers(),
    }


def servers(loaded: LoadedConfig) -> frozenset[str]:
    """What names each local server's process in `ps`: its command, or its script."""
    generic = {"python", "python3", "node", "uv", "uvx", "npx", "sh", "bash"}
    found = set()
    for server in loaded.model.servers.values():
        if isinstance(server, StdioServer) or server.command is not None:
            assert server.command is not None
            for part in (server.command, *server.args):
                if name(part) not in generic and ("/" in part or part == server.command):
                    found.add(name(part))
    return frozenset(found)


def variant_config(
    config: Path, folder: Path, http: list[str], shares: dict[str, str] | None = None
) -> Path:
    """The bench's copy: logs to its own folder; servers named in --http run as started HTTP
    servers, one process with an MCP session per client, on a port of their own; --share
    sets a server's share scope."""
    from bench import variant  # The bench's own copy rules, so both runs agree.

    source = yaml.safe_load(config.read_text())
    copied = variant(source, config.parent, "code")
    copied["logging"] = {"level": "INFO", "file": str(folder / "onetool.log")}
    for server in copied["servers"].values():
        # A `client`-shared server runs in a subfolder of cwd per client on a shared
        # gateway, so a script path relative to cwd would not resolve there.
        if server.get("cwd"):
            base = Path(server["cwd"])
            server["args"] = [
                str(base / arg) if (base / arg).is_file() else arg for arg in server.get("args", [])
            ]
    for name in http:
        server = copied["servers"][name]
        port = free_port()
        server.update(
            transport="http",
            url=f"http://localhost:{port}/mcp",  # As the docs say: some bind ::1 only
            share="client",
            args=[*server.get("args", []), "--port", str(port)],
        )
    for name, scope in (shares or {}).items():
        copied["servers"][name]["share"] = scope
    path = folder / "onetool.yaml"
    path.write_text(yaml.safe_dump(copied, sort_keys=False))
    return path


def projected(results: dict[str, Any], counts: list[int], target: int) -> dict[str, Any]:
    """Totals at `target` sessions, from the two largest measured counts: what one more
    session adds, times the sessions still to come. Marked as projected, not measured."""
    low, high = sorted(counts)[-2:]
    found: dict[str, Any] = {}
    for setup in SETUPS:
        found[setup] = {}
        for state in ("idle", "in_use"):
            at = {c: results[setup][str(c)][state] for c in (low, high)}
            step = {k: (at[high][k] - at[low][k]) / (high - low) for k in at[high]}
            found[setup][state] = {k: round(at[high][k] + step[k] * (target - high)) for k in step}
    return found


def table(results: dict[str, Any], counts: list[int], projection: dict[int, Any]) -> str:
    lines = [
        "| State | Sessions | " + " | ".join(SETUPS) + " | Saving vs direct |",
        "|---|---|---|---|---|---|",
    ]
    for state in ("idle", "in_use"):
        rows = [(str(c), {s: results[s][str(c)] for s in SETUPS}) for c in counts]
        rows += [(f"{t} (projected)", found) for t, found in projection.items()]
        for label, found in rows:
            row = [found[s][state] for s in SETUPS]
            cells = [f"{r['total']} MiB (browsers {r['browsers']})" for r in row]
            saving = row[0]["total"] - row[2]["total"]
            lines.append(f"| {state} | {label} | " + " | ".join(cells) + f" | {saving} MiB |")
    return "\n".join(lines)


def run(
    config: Path,
    secrets: Path | None,
    counts: list[int],
    calls_file: Path | None,
    http: list[str],
    shares: dict[str, str],
    folder: Path,
    runs: int = 1,
    project: tuple[int, ...] = (),
) -> dict[str, Any]:
    path = variant_config(config, folder, http, shares)
    loaded = load_config(path, secrets_path=secrets)
    calls = (
        yaml.safe_load(calls_file.read_text())
        if calls_file
        else FIXTURE_CALLS
        if "alpha" in loaded.model.servers
        else {}
    )
    results: dict[str, Any] = {setup: {} for setup in SETUPS}
    for setup in SETUPS:
        for count in counts:
            began = time.monotonic()
            samples = []
            for _ in range(runs):
                shutil.rmtree(folder / "runtime", ignore_errors=True)
                samples.append(asyncio.run(cell(setup, count, path, loaded, calls)))
            # The run whose in-use total is the median, so its rows stay consistent.
            samples.sort(key=lambda sample: sample["in_use"]["total"])
            results[setup][str(count)] = samples[len(samples) // 2] | {
                "runs": runs,
                "left_running": sorted({n for sample in samples for n in sample["left_running"]}),
                "seconds": round(time.monotonic() - began, 1),
            }
            print(f"{setup} × {count}: {results[setup][str(count)]}", file=sys.stderr)
    logs = [p for p in folder.glob("*.log") if p.is_file()]
    auth = sum(len(AUTH.findall(p.read_text(errors="replace"))) for p in logs)
    if auth:
        raise SystemExit(f"a login or auth event was logged ({auth} lines); the run is void")
    projection = {t: projected(results, counts, t) for t in project if t not in counts}
    shared = results["shared"]
    attach = None
    if len(counts) > 1:
        low, high = min(counts), max(counts)
        attach = round(
            (shared[str(high)]["idle"]["total"] - shared[str(low)]["idle"]["total"]) / (high - low)
        )
    return {
        "sessions": counts,
        "servers": {
            name: ("local" if local(s) else "remote, not started")
            for name, s in loaded.model.servers.items()
            if s.enabled
        },
        "http": http,
        "share": shares,
        "calls": sorted(calls),
        "results": results,
        "attach_mib_per_session": attach,
        "projected": projection,
        "table": table(results, counts, projection),
    }
