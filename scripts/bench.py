"""Measure what OneTool costs a client: listing size, start time, reply sizes, call overhead.

Not part of `just check`. With no --config it measures the fixture servers, which needs no
network or secrets. With --config it measures copies of that config in a temporary folder in
two forms: every server in code mode, and every tool listed in full (what a client would load
if it connected each server directly). Start times and replies are measured in code mode.
Each measured gateway is a `onetool serve` on a free port, reached by URL as an agent does.

Secrets stay where they are: the copies keep their ${NAME} references and the gateway reads
the original secrets file by path. Only counts, sizes and times are printed and saved, to
build/bench/.

--tokens also asks the claude CLI how many input tokens each listing adds to a request, which
spends a little model usage. --memory measures the gateway's peak memory while it passes one
20 MiB result from the fixture, as a stdio and as an HTTP upstream server; it needs about
1.5 GB free.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import resource
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import mcp.types as mt
import yaml
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "examples/fixtures.yaml"
FIXTURE = ROOT / "tests/fixtures/fixture_server.py"
PATH = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
ENV = {**os.environ, "PATH": PATH, "ONETOOL_LOG_LEVEL": "WARNING"}
KINDS = ("code", "full")
# Calls made and thrown away before timing any: the first ones run up to twice as slow while
# the server connects and the interpreter warms up, which is start-up, not the cost of a call.
WARM_UP = 30


def variant(source: dict[str, Any], base: Path, kind: str) -> dict[str, Any]:
    """A copy of the config that runs from another folder, in one of the KINDS."""
    if "include" in source:
        raise SystemExit("bench does not follow include; point --config at one whole file")
    config = copy.deepcopy(source)
    config.get("logging", {}).pop("file", None)
    for server in (config.get("servers") or {}).values():
        if "cwd" in server:
            server["cwd"] = os.path.normpath(base / server["cwd"])
        command = server.get("command", "")
        if "/" in command or "\\" in command:
            server["command"] = os.path.normpath(base / command)
        for key in ("mode", "proxy", "listing"):
            server.pop(key, None)
        for tool in (server.get("tools") or {}).values():
            for key in ("listing", "code"):
                (tool or {}).pop(key, None)
        if kind == "full":
            server["mode"], server["listing"] = "proxy", "full"
    config["mode"] = "code" if kind == "code" else "proxy"
    # A port of its own, so a run never meets the owner's gateway or another copy's.
    config["gateway"] = {**(config.get("gateway") or {}), "port": free_port()}
    return config


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Served:
    """One `onetool serve` for a config: its URL and token, as `onetool connect` gives them."""

    def __init__(self, config: Path):
        self.port = int(yaml.safe_load(config.read_text())["gateway"]["port"])
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.token_file = config.parent / "runtime" / config.stem / "token"

    @property
    def token(self) -> str:
        return self.token_file.read_text().strip()

    def client(self, client: str | None = None) -> Client[Any]:
        url = self.url + (f"?client={client}" if client else "")
        headers = {"Authorization": f"Bearer {self.token}"}
        return Client(StreamableHttpTransport(url, headers=headers), timeout=120)


@asynccontextmanager
async def served(config: Path, secrets: Path | None) -> AsyncIterator[Served]:
    """Run the gateway until the block ends; its port accepts when the block starts."""
    command = [sys.executable, "-m", "onetool", "serve", "--config", str(config)]
    command += ["--secrets", str(secrets)] if secrets else []
    quiet = asyncio.subprocess.DEVNULL
    process = await asyncio.create_subprocess_exec(
        *command, env=ENV, cwd=config.parent, stdin=quiet, stdout=quiet, stderr=quiet
    )
    gateway = Served(config)
    try:
        while True:
            if process.returncode is not None:
                raise SystemExit(f"the gateway for {config} did not start")
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", gateway.port)) == 0:
                    break
            await asyncio.sleep(0.01)
        yield gateway
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 30)
            except TimeoutError:
                process.kill()
                await process.wait()


@asynccontextmanager
async def gateway(config: Path, secrets: Path | None) -> AsyncIterator[Client[Any]]:
    async with served(config, secrets) as running, running.client() as client:
        yield client


async def call(client: Client[Any], name: str, arguments: dict[str, Any]) -> tuple[float, int]:
    """One raw tools/call: its time in ms and the bytes of text the client receives.

    The SDK's call_tool lists tools again after each call to check output schemas; a raw
    request keeps that extra round trip out of the timing.
    """
    start = time.perf_counter()
    result = await client.session.send_request(
        mt.CallToolRequest(params=mt.CallToolRequestParams(name=name, arguments=arguments)),
        mt.CallToolResult,
    )
    elapsed = (time.perf_counter() - start) * 1000
    if result.is_error:
        raise SystemExit(f"{name} failed: {result.content}")
    return elapsed, sum(len(c.text.encode()) for c in result.content if c.type == "text")


async def start(config: Path, secrets: Path | None, query: str) -> dict[str, Any]:
    """Start a gateway and list its tools, search once, then connect a second client to the
    running gateway and list again: what an agent waits for when the gateway already runs."""
    began = time.perf_counter()
    async with served(config, secrets) as running:
        async with running.client() as client:
            listing = await client.list_tools_mcp()
            ready = (time.perf_counter() - began) * 1000
            search_ms, search_bytes = await call(client, "search", {"query": query})
        began = time.perf_counter()
        async with running.client() as client:
            await client.list_tools_mcp()
            connect = (time.perf_counter() - began) * 1000
        return {
            "ready_ms": ready,
            "connect_ms": connect,
            "search_ms": search_ms,
            "search_bytes": search_bytes,
            "tools": len(listing.tools),
            "listing_bytes": len(listing.model_dump_json(by_alias=True, exclude_none=True)),
        }


def median(samples: list[float]) -> float:
    return round(statistics.median(samples), 1)


async def calls(config: Path, kind: str, runs: int) -> dict[str, Any]:
    """Fixture call overhead: one call through execute, ten chained in one execute, a direct
    call to a listed tool, and the receipt that stands in for a 1 MB result."""
    chain = "t = 0\nfor n in range(10):\n    t = (await alpha.add(a=t, b=n))['value']\nreturn t"
    async with gateway(config, None) as client:
        if kind == "full":
            for _ in range(WARM_UP):
                await call(client, "alpha_add", {"a": 1, "b": 2})
            direct = [(await call(client, "alpha_add", {"a": 1, "b": 2}))[0] for _ in range(runs)]
            return {"direct_call_ms": median(direct)}
        code = {"code": "return await alpha.add(a=1, b=2)"}
        for _ in range(WARM_UP):
            await call(client, "execute", code)
        one = [(await call(client, "execute", code))[0] for _ in range(runs)]
        ten = [(await call(client, "execute", {"code": chain}))[0] for _ in range(runs)]
        _, receipt = await call(
            client, "execute", {"code": "return await alpha.large(size=1_000_000)"}
        )
        return {
            "execute_one_call_ms": median(one),
            "execute_ten_calls_ms": median(ten),
            "large_result_bytes": 1_000_000,
            "receipt_bytes": receipt,
        }


def tokens(config: Path | None, secrets: Path | None, folder: Path) -> int:
    """Input tokens of a one-word claude -p request, with every tool loaded up front."""

    def ask(servers: dict[str, Any], env: dict[str, str]) -> int:
        mcp = folder / f"mcp-{config.parent.name if config else 'none'}.json"
        mcp.write_text(json.dumps({"mcpServers": servers}))
        command = ["claude", "-p", "Reply with the word OK.", "--model", "haiku"]
        command += ["--mcp-config", str(mcp), "--strict-mcp-config", "--output-format", "json"]
        done = subprocess.run(
            command, cwd=folder, env=env, capture_output=True, text=True, timeout=300, check=True
        )
        usage = json.loads(done.stdout)["usage"]
        keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        return sum(int(usage.get(key, 0)) for key in keys)

    env = {**ENV, "ENABLE_TOOL_SEARCH": "false"}
    if config is None:
        return ask({}, env)

    async def run() -> int:
        async with served(config, secrets) as running:
            # The entry `onetool connect` describes: the token comes from the environment.
            header = {"Authorization": "Bearer ${ONETOOL_BENCH_TOKEN}"}
            entry = {"type": "http", "url": running.url, "headers": header}
            environment = {**env, "ONETOOL_BENCH_TOKEN": running.token}
            return await asyncio.to_thread(ask, {"ot": entry}, environment)

    return asyncio.run(run())


MIB = 1 << 20


def probe(url: str, size: int) -> None:
    """--probe: one gateway passes one `size`-byte result; print the peak RSS of this
    process's children in MiB. Run in its own process so earlier gateways don't count."""
    server: dict[str, Any] = {"url": url}
    if url == "stdio":
        server = {"command": sys.executable, "args": [str(FIXTURE)]}
    with tempfile.TemporaryDirectory() as temporary:
        config = Path(temporary) / "onetool.yaml"
        own = {"version": 4, "gateway": {"port": free_port()}, "servers": {"alpha": server}}
        config.write_text(yaml.safe_dump(own))
        code = {"code": f"return len(await alpha.large(size={size}))"}

        async def run() -> None:
            async with gateway(config, None) as client:
                await call(client, "execute", code)

        asyncio.run(run())
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss  # Bytes on macOS, KiB on Linux
    print(round(peak / (MIB if sys.platform == "darwin" else 1024)))


def memory(size: int) -> dict[str, int]:
    """Peak gateway RSS in MiB with no large result, then with one from a stdio and from an
    HTTP upstream server. The HTTP fixture runs from this process, so its own memory stays
    out of the probe."""

    def run(url: str, size: int) -> int:
        command = [sys.executable, __file__, "--probe", url, str(size)]
        done = subprocess.run(command, env=ENV, capture_output=True, text=True, check=True)
        return int(done.stdout.split()[-1])

    port = free_port()
    command = [sys.executable, str(FIXTURE), "--transport", "http", "--port", str(port)]
    fixture = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        return {
            "result_mib": size // MIB,
            "stdio_no_result_mib": run("stdio", 0),
            "stdio_mib": run("stdio", size),
            "http_mib": run(f"http://127.0.0.1:{port}/mcp", size),
        }
    finally:
        fixture.terminate()
        fixture.wait()


async def measure(paths: dict[str, Path], secrets: Path | None, runs: int, query: str) -> Any:
    report: dict[str, Any] = {}
    cold, warm = [], []
    for _ in range(runs):
        shutil.rmtree(paths["code"].parent / "runtime", ignore_errors=True)
        cold.append(await start(paths["code"], secrets, query))
    for _ in range(runs):
        warm.append(await start(paths["code"], secrets, query))
    report["start"] = {
        "cold_ready_ms": median([r["ready_ms"] for r in cold]),
        "cold_first_search_ms": median([r["search_ms"] for r in cold]),
        "warm_ready_ms": median([r["ready_ms"] for r in warm]),
        "connect_ms": median([r["connect_ms"] for r in warm]),
        "warm_first_search_ms": median([r["search_ms"] for r in warm]),
        "search_reply_bytes": warm[-1]["search_bytes"],
    }
    full = await start(paths["full"], secrets, query)
    report["listing"] = {
        kind: {"tools": result["tools"], "bytes": result["listing_bytes"]}
        for kind, result in (("code", warm[-1]), ("full", full))
    }
    async with gateway(paths["code"], secrets) as client:
        report["replies"] = {
            "help_bytes": (await call(client, "help", {}))[1],
            "status_bytes": (await call(client, "onetool_get_status", {}))[1],
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=FIXTURES)
    parser.add_argument("--secrets", type=Path, help="default: secrets.yaml beside the config")
    parser.add_argument("--runs", type=int, default=3, help="starts of each kind (default 3)")
    parser.add_argument("--query", default="add", help="the search to time (default: add)")
    parser.add_argument("--tokens", action="store_true", help="count tokens with claude -p")
    parser.add_argument("--memory", action="store_true", help="peak RSS with a 20 MiB result")
    parser.add_argument(
        "--sessions", help="with --memory: compare direct servers and one gateway, e.g. 1,2,8"
    )
    parser.add_argument("--calls", type=Path, help="with --sessions: the calls to make per session")
    parser.add_argument(
        "--http", action="append", default=[], help="with --sessions: run this server over HTTP"
    )
    parser.add_argument(
        "--share", action="append", default=[], help="with --sessions: NAME=gateway|project|client"
    )
    parser.add_argument("--label", help="with --sessions: names the saved file")
    parser.add_argument(
        "--project",
        type=int,
        action="append",
        default=[],
        help="with --sessions: also project the totals at this many sessions",
    )
    parser.add_argument("--probe", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.probe:
        return probe(args.probe[0], int(args.probe[1]))
    config = args.config.resolve()
    secrets = args.secrets or (config.parent / "secrets.yaml")
    secrets = secrets if secrets.is_file() else None
    if args.memory and args.sessions:
        return sessions(config, secrets, args)
    source = yaml.safe_load(config.read_text())
    servers = source.get("servers") or {}
    report: dict[str, Any] = {
        "servers": sum(1 for s in servers.values() if s.get("enabled", True)),
        "runs": args.runs,
        "python": sys.version.split()[0],
        "platform": sys.platform,
    }
    with tempfile.TemporaryDirectory() as temporary:
        paths = {}
        for kind in KINDS:
            folder = Path(temporary) / kind
            folder.mkdir()
            paths[kind] = folder / "onetool.yaml"
            text = yaml.safe_dump(variant(source, config.parent, kind), sort_keys=False)
            paths[kind].write_text(text)
        report |= asyncio.run(measure(paths, secrets, args.runs, args.query))
        if config == FIXTURES:
            report["calls"] = asyncio.run(calls(paths["code"], "code", args.runs * 5))
            report["calls"] |= asyncio.run(calls(paths["full"], "full", args.runs * 5))
        if args.memory:
            report["memory"] = memory(20 * MIB)
        if args.tokens:
            baseline = tokens(None, None, Path(temporary))
            report["tokens"] = {
                kind: tokens(paths[kind], secrets, Path(temporary)) - baseline for kind in KINDS
            }
    out = ROOT / "build/bench" / ("fixtures.json" if config == FIXTURES else "config.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    print(f"saved {out.relative_to(ROOT)}", file=sys.stderr)


def sessions(config: Path, secrets: Path | None, args: argparse.Namespace) -> None:
    """The memory of 1 to N agent sessions in each set-up; see bench_sessions."""
    from bench_sessions import run

    counts = [int(part) for part in args.sessions.split(",")]
    shares = dict(item.split("=", 1) for item in args.share)
    with tempfile.TemporaryDirectory() as temporary:
        report = run(
            config,
            secrets,
            counts,
            args.calls,
            args.http,
            shares,
            Path(temporary),
            args.runs,
            tuple(args.project),
        )
    report |= {"python": sys.version.split()[0], "platform": sys.platform}
    name = "fixtures" if config == FIXTURES else "config"
    suffix = f"-{args.label}" if args.label else ""
    out = ROOT / "build/bench" / f"sessions-{name}{suffix}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(report.pop("table"))
    print(f"saved {out.relative_to(ROOT)}", file=sys.stderr)


if __name__ == "__main__":
    main()
