"""The shared gateway: one HTTP gateway process, attach clients over stdio, and refusals."""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import IO, Any

import httpx2
import pytest
import yaml
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.exceptions import ToolError
from mcp import types as mt
from test_gateway import (
    FIXTURE,
    MODE,
    config_yaml,
    connected,
    eventually,
    execute,
    free_port,
    gone,
    stdio,
)

import onetool.backend
from onetool import __version__
from onetool.backend import answers
from onetool.shared import DISCOVERY, LOCK, START_SECONDS, SharedGateway, discover, try_lock

# These tests start gateway subprocesses, which miss their start waits when they compete with
# each other on every worker; `--dist loadgroup` runs them one after another on one worker
# while the rest of the suite stays parallel.
pytestmark = pytest.mark.xdist_group("gateways")


def log_file(path: Path, mode: str = "w") -> IO[str]:
    return open(path, mode)


@asynccontextmanager
async def shared_gateway(
    config: Path,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, dict[str, Any]]]:
    log = log_file(config.parent / "shared.log")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "onetool",
        "serve",
        "--shared",
        "--config",
        str(config),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=log,
    )
    discovery = config.parent / "runtime" / config.stem / DISCOVERY

    async def written() -> bool:
        try:
            return bool(json.loads(discovery.read_text())["pid"] == process.pid)
        except (OSError, ValueError):
            return False

    try:
        await eventually(written, START_SECONDS)  # As long as a client waits
        yield process, json.loads(discovery.read_text())
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()
        log.close()
        stop_gateway(config.parent)  # One an attach process started after this one ended


def stop_gateway(folder: Path) -> None:
    """Stop the gateways a test's clients started in the background, if any still runs:
    each config's discovery file names, and any still starting, which has written none."""
    found = [discover(runtime) for runtime in (folder / "runtime").glob("*")]
    listed = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    pids = {
        int(line.split(None, 1)[0])
        for line in listed.stdout.splitlines()
        if "serve --shared" in line and f"{folder}/" in line
    } | {info["pid"] for info in found if info is not None}
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 20
    while not all(gone(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)


def attach(config: Path, project: Path, log: str) -> StdioTransport:
    project.mkdir(exist_ok=True)
    return StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config)],
        cwd=str(project),
        log_file=config.parent / log,
        # Ends with its client: one kept alive would outlive the test's gateway and start
        # its own in the background.
        keep_alive=False,
    )


async def test_two_configs_in_one_folder_get_two_gateways(tmp_path: Path) -> None:
    main, staging = tmp_path / "onetool.yaml", tmp_path / "staging.yaml"
    main.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    staging.write_text(config_yaml({"servers": {"beta": stdio()}}, shared=True))
    async with shared_gateway(main) as (_, first), shared_gateway(staging) as (_, second):
        assert first["pid"] != second["pid"] and first["url"] != second["url"]
        async with (
            Client(attach(main, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as one,
            Client(attach(staging, tmp_path / "two", "two.log"), timeout=20, mode=MODE) as two,
        ):
            for client, own, other in ((one, "alpha", "beta"), (two, "beta", "alpha")):
                added = await execute(client, f"return await {own}.add(a=1, b=2)")
                assert added.data == {"value": 3}
                missing = await execute(
                    client, f"return await {other}.add(a=1, b=2)", raise_on_error=False
                )
                assert missing.is_error, f"{other} belongs to the other config's gateway"


async def test_two_attach_clients_share_one_gateway(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    events = tmp_path / "events.jsonl"
    config.write_text(config_yaml({"servers": {"alpha": stdio(events)}}, shared=True))
    changed = asyncio.Event()

    class Handler(MessageHandler):
        async def on_tool_list_changed(self, message: mt.ToolListChangedNotification) -> None:
            changed.set()

    async with shared_gateway(config) as (process, info):
        assert info["version"] == __version__ and info["url"].startswith("http://127.0.0.1:")
        assert (tmp_path / "runtime" / "onetool" / DISCOVERY).stat().st_mode & 0o077 == 0
        one, two = (
            attach(config, tmp_path / "one", "one.log"),
            attach(config, tmp_path / "two", "two.log"),
        )
        async with (
            Client(
                one,
                timeout=20,
                mode=MODE,
                message_handler=Handler(),
                client_info=mt.Implementation(name="front-one", version="1.2"),
            ) as first,
            Client(two, timeout=20, mode=MODE) as second,
        ):
            tools = {tool.name: tool for tool in await first.list_tools()}
            assert "session" in tools["execute"].input_schema["properties"]
            for client in (first, second):
                result = await execute(client, "return await alpha.add(a=1, b=2)")
                assert result.structured_content == {"value": 3}

            stored = await execute(first, 'return await results.write("x")')
            handle = stored.structured_content["handle"]
            mine = await first.call_tool("onetool_read_results", {"action": "list"})
            theirs = await second.call_tool("onetool_read_results", {"action": "list"})
            assert [item["handle"] for item in mine.structured_content["results"]] == [handle]
            assert theirs.structured_content["results"] == []
            purged = await second.call_tool("onetool_manage_results", {"action": "purge"})
            assert purged.structured_content == {"deleted": 0}
            # A handle reads from any client: the creator handed it over.
            read = await second.call_tool(
                "onetool_read_results", {"action": "read", "handle": handle}
            )
            assert read.structured_content["handle"] == handle and not read.is_error

            await sessions(first, second)

            status = (
                await second.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            clients = status["gateway"]["clients"]
            assert {client["project"] for client in clients} == {"one", "two"}
            assert str(tmp_path) not in json.dumps(clients)

            # Another client's reload changes what is listed; the first client hears it, on
            # a listen stream (2026-07-28) or as a plain notification (2025-11-25).
            async with AsyncExitStack() as stack:
                if MODE == "auto":
                    changes = await stack.enter_async_context(first.listen(tools_list_changed=True))
                config.write_text(
                    config_yaml({"servers": {"alpha": stdio(events, mode="proxy")}}, shared=True)
                )
                await second.call_tool("onetool_reload", {})
                if MODE == "auto":
                    await asyncio.wait_for(anext(aiter(changes)), 10)
                else:
                    await asyncio.wait_for(changed.wait(), 10)

            # Proxy-mode tools, metadata, errors and cancellation pass through unchanged.
            direct = StreamableHttpTransport(
                info["url"], headers={"Authorization": f"Bearer {info['token']}"}
            )
            async with Client(direct, timeout=20, mode=MODE) as plain:
                expected = [tool.model_dump() for tool in await plain.list_tools()]
            relayed = [tool.model_dump() for tool in await first.list_tools()]
            assert relayed == expected and "alpha_add" in {tool["name"] for tool in relayed}
            failed = await first.call_tool("alpha_fail", {}, raise_on_error=False)
            assert failed.is_error and "fixture deliberate error" in failed.content[0].text
            starts = events.read_text().count("delay-start")
            call = asyncio.create_task(first.call_tool("alpha_delay", {"seconds": 30}))

            async def recorded(name: str, count: int = 1) -> bool:
                return events.read_text().count(name) >= count

            await eventually(lambda: recorded("delay-start", starts + 1))
            call.cancel()
            await eventually(lambda: recorded("delay-cancelled"))

        # A second shared gateway for the same config is refused while this one runs.
        again = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "onetool",
            "serve",
            "--shared",
            "--config",
            str(config),
            stdin=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await again.communicate()
        assert again.returncode == 1 and b"already running" in err
        assert f"process {process.pid}".encode() in err

        await refusals(info, tmp_path)

    assert not (tmp_path / "runtime" / "onetool" / DISCOVERY).exists()
    log = (tmp_path / "shared.log").read_text()
    refused = [line for line in log.splitlines() if "request_refused" in line]
    assert {"error_category=authentication", "error_category=origin", "error_category=host"} <= {
        part.strip() for line in refused for part in line.split("|")
    }
    # The attached agent is named as itself, not as the attach process's own client.
    assert any("client=front-one" in line and "project=one" in line for line in log.splitlines())
    assert info["token"] not in log and str(tmp_path / "one") not in log
    usage = "".join(
        path.read_text() for path in (tmp_path / "runtime" / "onetool" / "usage").glob("*.jsonl")
    )
    counted = [json.loads(line) for line in usage.splitlines()]
    assert len({line["client_id"] for line in counted}) == 2
    assert {line["client"] for line in counted} >= {"front-one"}
    assert info["token"] not in usage and str(tmp_path) not in usage


async def test_a_killed_gateway_leaves_a_stale_file_the_next_start_replaces(
    tmp_path: Path,
) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    async with shared_gateway(config) as (process, first):
        process.kill()
        await process.wait()
    assert (tmp_path / "runtime" / "onetool" / DISCOVERY).exists()
    async with (
        shared_gateway(config) as (_, second),
        Client(attach(config, tmp_path / "project", "attach.log"), timeout=20, mode=MODE) as client,
    ):
        assert second["token"] != first["token"]
        assert await client.call_tool("onetool_get_status", {"detail": "full"})
    assert "gateway_attached" in (tmp_path / "attach.log").read_text()


async def sessions(first: Client[Any], second: Client[Any]) -> None:
    """Clients keeping their own sessions never see each other's names; a session is
    shared only by passing its name."""

    async def run(client: Client[Any], code: str, session: str | None = None) -> Any:
        if session is None:
            result = await execute(client, code, raise_on_error=False)
        else:
            arguments = {"code": code, "session": session}
            result = await client.call_tool("execute", arguments, raise_on_error=False)
        return result.structured_content, "".join(item.text for item in result.content)

    await run(first, "x = 1")
    assert (await run(first, "return x"))[1] == "1"
    _, missing = await run(second, "return x")
    assert "NameError" in missing

    created = await run(first, "orders = [1, 2]", session="w1")
    assert "[Python session w1 created.]" in created[1]
    assert (await run(second, "return orders", session="w1"))[1] == "[1,2]"

    # A long run in one client's session does not hold up another client's.
    slow = asyncio.create_task(run(first, "await alpha.delay(seconds=3)\nreturn 1"))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    assert (await run(second, "return 2"))[1] == "2"
    assert time.monotonic() - started < 2
    assert (await slow)[1] == "1"


async def refusals(info: dict[str, Any], project: Path) -> None:
    """Token, Host, Origin and the project header are checked before anything runs."""
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "raw", "version": "1"},
        },
    }
    accept = {"Accept": "application/json, text/event-stream"}
    token = {"Authorization": f"Bearer {info['token']}"}
    async with httpx2.AsyncClient(timeout=10) as http:
        cases = [
            ({}, 401),
            ({"Authorization": "Bearer wrong"}, 401),
            ({**token, "Origin": "https://attacker.test"}, 403),
            ({**token, "Host": "attacker.test"}, 421),
            ({**token, "X-OneTool-Project": "relative/folder"}, 200),
            ({**token, "X-OneTool-Client": "not valid!"}, 200),
            ({**token, "X-OneTool-Project": str(project)}, 200),
        ]
        for headers, status in cases:
            response = await http.post(info["url"], json=initialize, headers={**accept, **headers})
            assert response.status_code == status, headers.keys()
            if (
                headers.get("X-OneTool-Project") == "relative/folder"
                or "X-OneTool-Client" in headers
            ):
                assert "error" in response.text and "-32602" in response.text


async def test_a_gateway_that_cannot_start_leaves_the_session_private(tmp_path: Path) -> None:
    """Something holds the lock and never writes a discovery file: the started gateway
    exits, and the session serves privately with one notice."""
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    (tmp_path / "runtime" / "onetool").mkdir(parents=True)
    with log_file(tmp_path / "runtime" / "onetool" / LOCK, "a") as lock:
        assert try_lock(lock)
        async with Client(
            attach(config, tmp_path / "project", "attach.log"), timeout=20, mode=MODE
        ) as client:
            result = await execute(client, "return await alpha.add(a=2, b=2)")
            assert result.structured_content == {"value": 4}
    log = (tmp_path / "attach.log").read_text()
    assert log.count("gateway_private") == 1 and "error_category=start" in log


async def test_one_client_cannot_change_the_shared_gateways_log_level(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    async with shared_gateway(config) as (_, info):
        direct = StreamableHttpTransport(
            info["url"], headers={"Authorization": f"Bearer {info['token']}"}
        )
        # logging/setLevel exists only in the 2025-11-25 era.
        async with Client(direct, timeout=20, mode="legacy") as client:
            await client.set_logging_level("debug")
            status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
    assert status["config"]["logging"]["current_level"] == "INFO"


def test_discovery_is_stale_without_its_lock(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime" / "onetool"
    runtime.mkdir(parents=True)
    (runtime / DISCOVERY).write_text(json.dumps({"url": "u", "token": "t", "version": "0.0"}))
    assert discover(runtime) is None  # Nobody holds the lock: left from a crash.
    if sys.platform == "win32":
        pytest.skip("no file locks on Windows")
    with log_file(runtime / LOCK, "a") as lock:
        assert try_lock(lock)
        assert discover(runtime) == {"url": "u", "token": "t", "version": "0.0"}


async def test_an_attach_client_reattaches_to_a_restarted_gateway(tmp_path: Path) -> None:
    """The call that meets a stopped gateway fails and is not replayed; the next starts a
    gateway again, with a new url and token, and reaches it."""
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    async with AsyncExitStack() as stack:
        stack.callback(stop_gateway, tmp_path)
        first = AsyncExitStack()
        _, info = await first.enter_async_context(shared_gateway(config))
        client = await stack.enter_async_context(
            Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE)
        )
        assert (await client.call_tool("execute", {"code": "return 1"})).content[-1].text == "1"
        await first.aclose()
        with pytest.raises(ToolError):
            await client.call_tool("execute", {"code": "return 2"})
        assert (await client.call_tool("execute", {"code": "return 3"})).content[-1].text == "3"
        again = discover(tmp_path / "runtime" / "onetool")
        assert again is not None and again["auto_started"] and again["token"] != info["token"]


def test_a_starting_gateway_waits_out_an_attach_checking_the_lock(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("no file locks on Windows")
    runtime = tmp_path / "runtime" / "onetool"
    runtime.mkdir(parents=True)
    checking = log_file(runtime / LOCK, "a")
    assert try_lock(checking)
    threading.Timer(0.05, checking.close).start()  # discover() lets go at once
    gateway = SharedGateway(runtime, logging.getLogger())
    try:
        assert discover(runtime) is not None
    finally:
        gateway.close()


async def test_a_client_server_without_cwd_works_in_its_own_runtime_folder(
    tmp_path: Path,
) -> None:
    config = tmp_path / "onetool.yaml"
    server = stdio(Path("events.jsonl"), share="client")  # Written in its working folder
    config.write_text(config_yaml({"servers": {"c": server}}, shared=True))
    work = tmp_path / "runtime" / "onetool" / "work"
    async with (
        shared_gateway(config),
        Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as first,
        Client(attach(config, tmp_path / "two", "two.log"), timeout=20, mode=MODE) as second,
    ):
        for client in (first, second):
            await execute(client, "return await c.counter()")
        assert len(list(work.glob("*/events.jsonl"))) == 2, "one folder per client"
        assert not (tmp_path / "events.jsonl").exists()
        await first.call_tool("onetool_manage_servers", {"action": "restart", "name": "c"})

        async def one_left() -> bool:  # The restarted instance's folder goes with it
            return len(list(work.iterdir())) == 1

        await eventually(one_left)


async def test_share_scopes_split_servers_by_project_and_client(tmp_path: Path) -> None:
    """`gateway`: one process; `project`: one per folder, run there; `client`: one per
    client, each in its own subfolder of `cwd`, still finding arguments relative to `cwd`.
    Controls and idle expiry close instances."""
    config = tmp_path / "onetool.yaml"
    relative = Path("events.jsonl")  # Written in each instance's working folder
    script = os.path.relpath(FIXTURE.resolve(), tmp_path / "work")
    config.write_text(
        config_yaml(
            {
                # Long enough that a loaded test run keeps the instances it still uses.
                "shared": {"instance_idle_seconds": 4, "project_roots": [str(tmp_path)]},
                "session": {"idle_seconds": 4},
                "servers": {
                    "g": stdio(share="gateway"),
                    "p": stdio(relative, share="project"),
                    "c": stdio(
                        share="client",
                        cwd=str(tmp_path / "work"),
                        args=[script, "--events", str(relative)],
                    ),
                },
            },
            shared=True,
        )
    )
    code = "return [await g.counter(), await p.counter(), await c.counter()]"
    async with (
        shared_gateway(config) as (_, info),
        Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as first,
        Client(attach(config, tmp_path / "two", "two.log"), timeout=20, mode=MODE) as second,
    ):
        one = json.loads((await first.call_tool("execute", {"code": code})).content[-1].text)
        two = json.loads((await second.call_tool("execute", {"code": code})).content[-1].text)
        gateway, project, client = ([a["pid"], b["pid"]] for a, b in zip(one, two, strict=True))
        assert gateway[0] == gateway[1]
        assert project[0] != project[1] and client[0] != client[1]
        assert (tmp_path / "one" / "events.jsonl").is_file()
        assert (tmp_path / "two" / "events.jsonl").is_file()
        assert len(list((tmp_path / "work").glob("*/events.jsonl"))) == 2

        async def instances(name: str) -> int:
            status = (
                await first.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            return len(status["servers"][name].get("instances", []))

        async def session_active() -> bool:
            status = (
                await first.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            return status["sandbox"]["session"]["live"] > 0

        assert await instances("c") == 2 and await instances("g") == 1
        # A control acts on every instance of its server; restart reconnects only the
        # caller's, so the other client's starts afresh on its next call.
        await first.call_tool("onetool_manage_servers", {"action": "restart", "name": "c"})
        assert await instances("c") == 1
        again = json.loads(
            (await second.call_tool("execute", {"code": "return await c.counter()"}))
            .content[-1]
            .text
        )
        assert again["count"] == 1 and again["pid"] != client[1]

        # Project and client instances nobody uses close after shared.instance_idle_seconds,
        # and Python sessions after session.idle_seconds, without another execution:
        # a client that goes away is never announced.
        await first.call_tool("execute", {"code": "return 0"})
        assert await session_active()

        async def expired() -> bool:
            idle = await instances("p") == 0 and await instances("c") == 0
            return idle and not await session_active()

        await eventually(expired, seconds=15)  # 4 s idle, then a sweep every 2 s
        assert await instances("g") == 1
        # Each client's working folder lives as long as its instance.
        work = tmp_path / "work"

        async def emptied() -> bool:  # Removed just after the instance count drops
            return not any(work.iterdir())

        await eventually(emptied)
        await first.call_tool("execute", {"code": "return await c.counter()"})
        assert len(list(work.iterdir())) == 1

        # A project folder outside shared.project_roots is refused.
        async with httpx2.AsyncClient(timeout=10) as http:
            response = await http.post(
                info["url"],
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "raw", "version": "1"},
                    },
                },
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {info['token']}",
                    "X-OneTool-Project": str(tmp_path.parent),
                },
            )
            assert "project_roots" in response.text
    assert "server_instance_closed" in (tmp_path / "shared.log").read_text()
    assert work.is_dir() and not any(work.iterdir()), "the gateway's exit removes them too"


def started(port: int, events: Path, **overrides: Any) -> dict[str, Any]:
    """An HTTP fixture server that OneTool starts itself."""
    return {
        "url": f"http://127.0.0.1:{port}/mcp",
        "command": sys.executable,
        "args": [str(FIXTURE), "--transport", "http", "--port", str(port), "--events", str(events)],
        **overrides,
    }


def pids(events: Path, name: str = "start") -> list[int]:
    lines = events.read_text().splitlines() if events.exists() else []
    return [json.loads(line)["pid"] for line in lines if json.loads(line)["event"] == name]


async def test_a_started_http_server_runs_on_first_use_and_stops_with_the_gateway(
    tmp_path: Path,
) -> None:
    port, events = free_port(), tmp_path / "remote.jsonl"
    async with connected(tmp_path, {"servers": {"remote": started(port, events)}}) as (
        client,
        _,
        _,
    ):
        assert not events.exists()  # Lazy: nothing started before the first call.
        first = (await execute(client, "return await remote.counter()")).data
        assert first["pid"] == pids(events)[0]

        # Killed mid-call: the call's outcome is unknown, and the next call starts it again.
        call = asyncio.create_task(execute(client, "return await remote.delay(seconds=30)"))

        async def delaying() -> bool:
            return bool(pids(events, "delay-start"))

        await eventually(delaying)
        os.kill(first["pid"], signal.SIGKILL)
        with pytest.raises(ToolError, match="outcome|Do not replay"):
            await call
        again = (await execute(client, "return await remote.counter()")).data
        assert again["count"] == 1 and again["pid"] != first["pid"]
    assert gone(again["pid"]) and not await answers("127.0.0.1", port)


def test_the_guard_ends_with_its_server_while_stdin_stays_open(tmp_path: Path) -> None:
    """Nothing of the guard outlives its server, even while its caller holds stdin open,
    so no stray reader can later signal a reused PID. Each guard process carries the
    server's arguments."""
    marker = str(tmp_path)
    command = ("/bin/sh", "-c", onetool.backend.GUARD, "guard", sys.executable, "-c", "pass")
    with subprocess.Popen((*command, marker), stdin=subprocess.PIPE) as guard:
        guard.wait(5)
        for _ in range(100):
            listed = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True)
            if marker not in listed.stdout:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("a guard process outlived its server")


async def test_a_started_http_server_refuses_a_port_already_in_use(tmp_path: Path) -> None:
    port, events = free_port(), tmp_path / "remote.jsonl"
    squatter = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", port)
    async with (
        squatter,
        connected(tmp_path, {"servers": {"remote": started(port, events)}}) as (client, _, _),
    ):
        with pytest.raises(ToolError, match="already answers"):
            await execute(client, "return await remote.counter()")
    assert not events.exists()


async def test_a_started_server_that_never_listens_names_the_address(tmp_path: Path) -> None:
    """Some servers bind only ::1 or only 127.0.0.1: the error says where it looked."""
    port = free_port()
    server = started(port, tmp_path / "remote.jsonl", args=["-c", "pass"])  # Exits at once
    async with connected(tmp_path, {"servers": {"remote": server}}) as (client, _, _):
        with pytest.raises(ToolError, match=rf"127\.0\.0\.1 port {port}; try localhost"):
            await execute(client, "return await remote.counter()")


async def test_a_call_cancelled_while_a_started_server_starts_leaves_the_next_call_working(
    tmp_path: Path,
) -> None:
    """The next call waits for the port too: a running process is not yet a listening one."""
    port, events, spawned = free_port(), tmp_path / "remote.jsonl", tmp_path / "spawned"
    slow = tmp_path / "slow.py"
    slow.write_text(
        "import runpy, sys, time\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).touch()\n"
        "time.sleep(1)\n"
        "sys.argv = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    server = started(port, events)
    server["args"] = [str(slow), str(spawned), *server["args"]]
    async with connected(tmp_path, {"servers": {"remote": server}}) as (client, _, _):
        first = asyncio.create_task(execute(client, "return await remote.counter()"))

        async def starting() -> bool:
            return spawned.exists()

        await eventually(starting)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        again = (await execute(client, "return await remote.counter()")).data
        assert again["pid"] == pids(events)[0] and len(pids(events)) == 1


async def test_one_started_server_serves_each_client_its_own_session(tmp_path: Path) -> None:
    """`share: client` on a started HTTP server: one process, one MCP session per client,
    and a gateway killed with SIGKILL leaves no server behind."""
    port, events = free_port(), tmp_path / "remote.jsonl"
    config = tmp_path / "onetool.yaml"
    config.write_text(
        config_yaml({"servers": {"remote": started(port, events, share="client")}}, shared=True)
    )
    code = "return await remote.counter()"
    async with shared_gateway(config) as (process, _):
        async with (
            Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as first,
            Client(attach(config, tmp_path / "two", "two.log"), timeout=20, mode=MODE) as second,
        ):
            one = json.loads((await first.call_tool("execute", {"code": code})).content[-1].text)
            two = json.loads((await second.call_tool("execute", {"code": code})).content[-1].text)
            assert one["pid"] == two["pid"] and [one["count"], two["count"]] == [1, 2]
            assert len(pids(events, "handshake")) == 2
            process.kill()
            await process.wait()

        async def stopped() -> bool:
            return gone(one["pid"])

        await eventually(stopped)


def project_events(**overrides: Any) -> dict[str, Any]:
    """A fixture server that writes its events into the folder ${ONETOOL_PROJECT} names."""
    server = stdio(**overrides)
    server["args"] += ["--events", "${ONETOOL_PROJECT}/events.jsonl"]
    return server


async def test_the_project_folder_reference_is_the_private_gateways_folder(
    tmp_path: Path,
) -> None:
    config, project = tmp_path / "onetool.yaml", tmp_path / "project"
    config.write_text(config_yaml({"servers": {"files": project_events()}}))
    async with Client(attach(config, project, "attach.log"), timeout=20, mode=MODE) as client:
        await client.call_tool("execute", {"code": "return await files.counter()"})
    assert (project / "events.jsonl").is_file()


async def test_the_project_folder_reference_is_each_clients_folder(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(
        config_yaml({"servers": {"files": project_events(share="project")}}, shared=True)
    )
    code = "return await files.counter()"
    async with (
        shared_gateway(config) as (_, info),
        Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as first,
        Client(attach(config, tmp_path / "two", "two.log"), timeout=20, mode=MODE) as second,
    ):
        for client in (first, second):
            await client.call_tool("execute", {"code": code})
        assert (tmp_path / "one" / "events.jsonl").is_file()
        assert (tmp_path / "two" / "events.jsonl").is_file()

        # A client that sends no project folder gets a clear error, and nothing starts.
        direct = StreamableHttpTransport(
            info["url"], headers={"Authorization": f"Bearer {info['token']}"}
        )
        async with Client(direct, timeout=20, mode=MODE) as url_client:
            failed = await url_client.call_tool("execute", {"code": code}, raise_on_error=False)
            assert failed.is_error and "project folder" in failed.content[-1].text
            status = (
                await first.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            owners = {item["owner"] for item in status["servers"]["files"]["instances"]}
            assert owners == {"one", "two"}, "a project folder's base name, never its path"
    assert str(tmp_path / "one") not in (tmp_path / "shared.log").read_text()


async def cli(
    config: Path, *args: str, stdin: str | None = None, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """`onetool ARGS --config CONFIG` as a shell agent runs it: exit code, stdout, stderr."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "onetool",
        *args,
        "--config",
        str(config),
        cwd=config.parent,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **(env or {})},
    )
    out, err = await process.communicate(stdin.encode() if stdin is not None else b"")
    assert process.returncode is not None
    return process.returncode, out.decode(), err.decode()


async def test_cli_calls_the_shared_gateway(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    events = tmp_path / "events.jsonl"
    config.write_text(config_yaml({"servers": {"alpha": stdio(events)}}, shared=True))
    async with shared_gateway(config):
        # Session notices go to stderr with print output; stdout holds the value alone.
        code, out, err = await cli(config, "execute", "-c", "return 1 + 1")
        assert (code, out, err) == (0, "2\n", "")
        code, out, err = await cli(config, "execute", "-c", 'print("note")\nreturn {"a": 1}')
        # The notice of the reset the command asked for is left out.
        assert (code, json.loads(out), err) == (0, {"a": 1}, "note\n")
        code, out, _ = await cli(config, "execute", stdin="return await alpha.add(a=1, b=2)")
        assert (code, json.loads(out)) == (0, {"value": 3})
        # A project folder whose name is not ASCII reaches the gateway intact.
        accented = tmp_path / "projé"
        accented.mkdir()
        code, out, err = await cli(config, "execute", "--project", str(accented), "-c", "return 2")
        assert (code, out, err) == (0, "2\n", "")

        # A named session keeps names across calls; without one, each call starts fresh.
        assert (await cli(config, "execute", "--session", "s1", "-c", "x = 41"))[0] == 0
        assert (await cli(config, "execute", "-c", "return x + 1", env={"ONETOOL_SESSION": "s1"}))[
            :2
        ] == (0, "42\n")
        assert (await cli(config, "execute", "-c", "y = 1"))[0] == 0
        code, out, err = await cli(config, "execute", "-c", "return y")
        assert (code, out) == (1, "") and "NameError" in err

        code, out, _ = await cli(config, "execute", "-c", 'return "y" * 100000')
        receipt = json.loads(out)
        assert code == 0 and Path(receipt["path"]).is_file()
        reading = f"return (await results.read({receipt['handle']!r}))"
        code, out, _ = await cli(config, "execute", "-c", reading)
        assert code == 0 and "yyyy" in out

        code, out, _ = await cli(config, "search", "add")
        assert code == 0 and json.loads(out)["tools"][0]["name"] == "alpha_add"
        code, out, _ = await cli(config, "info")
        assert code == 0 and "alpha" in json.loads(out)["servers"]

        # Ctrl-C cancels the execution on the gateway and reports the outcome unknown.
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "onetool",
            "execute",
            "--config",
            str(config),
            "-c",
            "return await alpha.delay(seconds=30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log = tmp_path / "shared.log"
        await eventually(lambda: asyncio.sleep(0, "delay-start" in events.read_text()))
        process.send_signal(signal.SIGINT)
        out, err = await process.communicate()
        assert (process.returncode, out) == (130, b"") and b"outcome is unknown" in err
        await eventually(lambda: asyncio.sleep(0, "execution_cancelled" in log.read_text()))
        await eventually(lambda: asyncio.sleep(0, "delay-cancelled" in events.read_text()))
    assert "y" * 100 not in log.read_text() and "return" not in log.read_text()
    assert "client=onetool-cli" in log.read_text()


async def test_cli_exit_codes(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}))
    # Sharing off: the call runs once in this process.
    code, out, err = await cli(config, "execute", "-c", "return 1 + 1")
    assert (code, out, err) == (0, "2\n", "")
    assert (await cli(config, "execute", "-c", "raise ValueError('boom')"))[0] == 1
    assert (await cli(tmp_path / "missing.yaml", "execute", "-c", "1"))[0] == 2
    assert (await cli(config, "execute", "-f", str(tmp_path / "missing.py")))[0] == 2
    assert (await cli(config, "execute", "--project", str(tmp_path / "none"), "-c", "1"))[0] == 2
    assert (await cli(config, "search"))[0] == 2

    # Sharing on, and a discovery file whose gateway holds the lock but does not answer.
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    runtime = tmp_path / "runtime" / "onetool"
    runtime.mkdir(parents=True)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    info = {"url": f"http://127.0.0.1:{port}/mcp", "token": "t", "pid": 1, "version": __version__}
    (runtime / DISCOVERY).write_text(json.dumps(info))
    with log_file(runtime / LOCK, "a") as lock:
        assert try_lock(lock)
        code, out, err = await cli(config, "execute", "-c", "return 1")
        assert (code, out) == (3, "") and "did not answer" in err
        # An older gateway that cannot say it is idle is left alone: this call runs
        # privately, and says so with both versions.
        (runtime / DISCOVERY).write_text(json.dumps({**info, "version": "0.0.0"}))
        code, _, err = await cli(config, "info")
        assert code == 0 and f"0.0.0 and this is {__version__}" in err


async def test_each_private_gateway_starts_its_server_on_its_own_port(tmp_path: Path) -> None:
    """${ONETOOL_PORT}: two private gateways with one server definition never collide."""
    server = {
        "url": "http://127.0.0.1:${ONETOOL_PORT}/mcp",
        "command": sys.executable,
        "args": [str(FIXTURE), "--transport", "http", "--port", "${ONETOOL_PORT}"],
    }
    data = {"servers": {"remote": server}}
    code = "return await remote.counter()"
    async with (
        connected(tmp_path / "one", data) as (first, _, _),
        connected(tmp_path / "two", data) as (second, _, _),
    ):
        one, two = (await execute(first, code)).data, (await execute(second, code)).data
    assert one["pid"] != two["pid"] and one["count"] == two["count"] == 1


def closing(out: Path, **overrides: Any) -> dict[str, Any]:
    """A fixture server holding the client ID in its env, whose `on_close` appends that
    ID's digest to `out`, so a test compares it with the running server's own."""
    record = (
        "import hashlib, os; open(os.environ['OUT'], 'a').write("
        "hashlib.sha256(os.environ['SESSION'].encode()).hexdigest() + '\\n')"
    )
    return stdio(
        env={"SESSION": "${ONETOOL_CLIENT}", "OUT": str(out)},
        share="client",
        on_close=["-c", record],
        **overrides,
    )


async def test_on_close_runs_with_the_instances_client_id(tmp_path: Path) -> None:
    """On restart and on gateway exit, in the instance's environment, which holds the
    private gateway's one client ID; logged by outcome only."""
    out = tmp_path / "closed.txt"
    digest = "return await agent.env_digests(keys=['SESSION'])"
    async with connected(tmp_path, {"servers": {"agent": closing(out)}}) as (client, _, stderr):
        first = (await execute(client, digest)).data["SESSION"]
        await client.call_tool("onetool_manage_servers", {"action": "restart", "name": "agent"})
        assert out.read_text().split() == [first]
        second = (await execute(client, digest)).data["SESSION"]
    assert first == second, "one client ID for the private gateway's life"
    assert out.read_text().split() == [first, first]
    log = stderr.read_text()
    assert log.count("server_on_close") == 2 and "outcome=success" in log


async def test_a_hung_on_close_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_gateway import local

    monkeypatch.setattr(onetool.backend, "ON_CLOSE_SECONDS", 0.5)
    server = stdio(on_close=["-c", "import time; time.sleep(30)"])
    async with local(tmp_path, {"servers": {"agent": server}}) as (client, _, _):
        await execute(client, "return await agent.counter()")
        restart = {"action": "restart", "name": "agent"}
        # The 30-second on_close is stopped at 0.5 s; a hang fails here instead of waiting.
        await asyncio.wait_for(client.call_tool("onetool_manage_servers", restart), 10)


async def test_plain_serve_starts_one_gateway_that_exits_when_idle(tmp_path: Path) -> None:
    """With no `shared.enabled`, two clients starting together end on one gateway that
    neither started by hand; it exits once both have left, and the next client starts
    another."""
    config = tmp_path / "onetool.yaml"
    config.write_text(
        yaml.safe_dump({"version": 4, "shared": {"gateway_idle_seconds": 1}, "servers": {}})
    )
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    try:
        async with AsyncExitStack() as stack:
            transports = [attach(config, tmp_path / name, f"{name}.log") for name in ("one", "two")]
            for transport in transports:
                # A stdio transport keeps its process after the session; the client exits.
                stack.push_async_callback(transport.close)
            first, second = await asyncio.gather(
                *(
                    stack.enter_async_context(Client(transport, timeout=20, mode=MODE))
                    for transport in transports
                )
            )
            info = json.loads(discovery.read_text())
            assert info["auto_started"]
            for client in (first, second):
                status = (
                    await client.call_tool("onetool_get_status", {"detail": "full"})
                ).structured_content
                assert status["gateway"]["pid"] == info["pid"]
            assert len(status["gateway"]["clients"]) == 2

        async def exited() -> bool:
            return gone(info["pid"]) and not discovery.exists()

        await eventually(exited, 10)
        three = attach(config, tmp_path / "three", "three.log")
        async with Client(three, timeout=20, mode=MODE) as client:
            await client.call_tool("onetool_get_status", {"detail": "full"})
            assert json.loads(discovery.read_text())["pid"] != info["pid"]
        await three.close()
    finally:
        stop_gateway(tmp_path)


# A client holding the shared gateway's connection open as an attach process does, in either
# protocol era, after one call that opens its own instance of `agent`.
HOLDER = r"""
import asyncio, sys
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

url, token, client_id, mode, project = sys.argv[1:6]
headers = {
    "Authorization": f"Bearer {token}",
    "x-onetool-client": client_id,
    "x-onetool-project": project,
    "x-onetool-attach": "1",
}


async def main():
    print("loaded", flush=True)
    await asyncio.to_thread(sys.stdin.readline)  # Connect when told
    async with Client(StreamableHttpTransport(url, headers=headers), timeout=20, mode=mode) as c:
        await c.call_tool("execute", {"code": "return await agent.counter()"})
        if mode == "auto":  # 2026-07-28: the listen stream is the open connection
            async with c.listen(tools_list_changed=True):
                print("ready", flush=True)
                await asyncio.to_thread(sys.stdin.readline)
        else:  # 2025-11-25: the GET stream is
            print("ready", flush=True)
            await asyncio.to_thread(sys.stdin.readline)


asyncio.run(main())
"""


async def holder(info: dict[str, Any], mode: str, project: Path) -> asyncio.subprocess.Process:
    """A started holder, connected."""
    process = await loaded(info, mode, project)
    await connect(process)
    return process


async def loaded(info: dict[str, Any], mode: str, project: Path) -> asyncio.subprocess.Process:
    """A holder that has imported everything and waits to be told to connect."""
    project.mkdir(exist_ok=True)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        HOLDER,
        info["url"],
        info["token"],
        "agent-one",
        mode,
        str(project),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    assert (await asyncio.wait_for(process.stdout.readline(), 30)).strip() == b"loaded"
    return process


async def connect(process: asyncio.subprocess.Process) -> None:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(b"\n")
    await process.stdin.drain()
    assert (await asyncio.wait_for(process.stdout.readline(), 30)).strip() == b"ready"


async def leave(process: asyncio.subprocess.Process, how: str) -> None:
    if how == "kill":
        process.kill()
    else:
        assert process.stdin is not None
        process.stdin.write(b"\n")
        await process.stdin.drain()
    await process.wait()


@pytest.mark.parametrize("how", ["exit", "kill"])
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_client_that_leaves_has_its_instances_closed(
    tmp_path: Path, mode: str, how: str
) -> None:
    """Its connection closing is its departure, on exit or SIGKILL, in either era: its
    `share: client` instance closes with `on_close` within seconds, not after idle expiry."""
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    async with shared_gateway(config) as (_, info):
        process = await holder(info, mode, tmp_path / "project")
        assert not out.exists()
        await leave(process, how)

        async def closed() -> bool:
            return out.exists() and len(out.read_text().split()) == 1

        await eventually(closed, 8)
    assert "kind=departed" in (tmp_path / "shared.log").read_text()


async def test_a_client_back_within_the_grace_keeps_its_instances(tmp_path: Path) -> None:
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    async with shared_gateway(config) as (_, info):
        first = await holder(info, "legacy", tmp_path / "project")
        second = await loaded(info, "legacy", tmp_path / "project")
        await leave(first, "exit")
        await connect(second)
        await asyncio.sleep(onetool.shared.DEPARTURE_GRACE + 1)
        assert not out.exists()
        await leave(second, "exit")
        await eventually(lambda: asyncio.sleep(0, out.exists()), 8)


async def test_a_gateway_stopped_in_the_departure_grace_still_runs_on_close(
    tmp_path: Path,
) -> None:
    """The departed client's instance is still open when the gateway stops; closing the
    servers runs its `on_close`, once."""
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    async with shared_gateway(config) as (process, info):
        client = await holder(info, "legacy", tmp_path / "project")
        await leave(client, "exit")
        process.terminate()  # Within DEPARTURE_GRACE of the departure.
        assert await process.wait() == 0
    assert len(out.read_text().split()) == 1
    assert "kind=departed" not in (tmp_path / "shared.log").read_text()


def age(discovery: Path) -> None:
    """Make the running gateway look like an older OneTool."""
    discovery.write_text(json.dumps({**json.loads(discovery.read_text()), "version": "0.0.0"}))


async def test_a_newer_onetool_replaces_an_older_idle_gateway(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    try:
        async with shared_gateway(config) as (old, _):
            age(discovery)
            front = attach(config, tmp_path / "one", "one.log")
            async with Client(front, timeout=20, mode=MODE) as client:
                status = (
                    await client.call_tool("onetool_get_status", {"detail": "full"})
                ).structured_content
                assert old.returncode is not None, "the old gateway was asked to stop"
                assert status["gateway"]["version"] == __version__
                assert status["gateway"]["pid"] != old.pid and status["gateway"]["auto_started"]
            await front.close()
    finally:
        stop_gateway(tmp_path)


async def test_an_older_gateway_with_clients_is_left_running(tmp_path: Path) -> None:
    """The new session serves privately, and its one notice names both versions."""
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    async with shared_gateway(config) as (old, info):
        busy = await holder(info, "auto", tmp_path / "busy")
        age(tmp_path / "runtime" / "onetool" / DISCOVERY)
        async with Client(
            attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE
        ) as client:
            status = (
                await client.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            assert status["role"] == "private" and old.returncode is None
        await leave(busy, "exit")
    log = (tmp_path / "one.log").read_text()
    assert log.count("gateway_private") == 1
    assert f"version={__version__}" in log and "gateway_version=0.0.0" in log


async def test_cli_lookups_start_no_gateway_and_no_server(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    events = tmp_path / "events.jsonl"
    config.write_text(config_yaml({"servers": {"alpha": stdio(events)}}, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    try:
        # No saved list yet: the lookups answer, name the server as not read, start nothing.
        code, out, _ = await cli(config, "info")
        assert code == 0 and "not read yet" in json.loads(out)["servers"]["alpha"]["allowed"]
        code, out, _ = await cli(config, "info", "alpha")
        assert code == 0 and "run onetool execute" in json.loads(out)["next_action"]
        code, out, _ = await cli(config, "search", "add")
        assert code == 0 and "not read yet" in json.loads(out)["unavailable"]["alpha"]
        assert not discovery.exists() and not events.exists()
        code, out, _ = await cli(config, "status")
        assert code == 0 and json.loads(out)["note"].startswith("no shared gateway runs")
        # execute still starts the gateway, which reads and saves alpha's tools.
        assert (await cli(config, "execute", "-c", "return await alpha.add(a=1, b=2)"))[0] == 0
        pid = json.loads(discovery.read_text())["pid"]
        code, out, _ = await cli(config, "info")
        assert code == 0 and json.loads(out)["gateway"]["role"] == "shared"
        assert json.loads(discovery.read_text())["pid"] == pid
    finally:
        stop_gateway(tmp_path)
    started = events.read_text().count('"start"')
    # With the saved list and no gateway, the lookups find alpha's tools and start nothing.
    code, out, _ = await cli(config, "info", "alpha")
    assert code == 0 and "alpha_add" in str(json.loads(out)["tools"])
    code, out, _ = await cli(config, "search", "add")
    assert code == 0 and json.loads(out)["tools"][0]["name"] == "alpha_add"
    assert not discovery.exists() and events.read_text().count('"start"') == started
    # Sharing off: the same lookups, in this process, start nothing either.
    config.write_text(config_yaml({"servers": {"alpha": stdio(events)}}))
    code, out, _ = await cli(config, "search", "add")
    assert code == 0 and json.loads(out)["tools"][0]["name"] == "alpha_add"
    assert events.read_text().count('"start"') == started


async def test_cli_starts_the_shared_gateway_and_reuses_it(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    try:
        assert (await cli(config, "execute", "-c", "return 1"))[:2] == (0, "1\n")
        started = json.loads(discovery.read_text())
        assert started["auto_started"]
        assert (await cli(config, "execute", "-c", "return 2"))[:2] == (0, "2\n")
        assert json.loads(discovery.read_text())["pid"] == started["pid"]
    finally:
        stop_gateway(tmp_path)


async def test_sigterm_to_a_private_gateway_runs_on_close(tmp_path: Path) -> None:
    out = tmp_path / "closed.txt"
    async with connected(tmp_path, {"servers": {"agent": closing(out)}}) as (client, _, _):
        await execute(client, "return await agent.counter()")
        pid = (await client.call_tool("onetool_get_status", {"detail": "full"})).structured_content[
            "runtime"
        ]["pid"]
        os.kill(pid, signal.SIGTERM)
        await eventually(lambda: asyncio.sleep(0, out.exists()), 10)


async def test_status_shows_what_is_connected_and_running(tmp_path: Path) -> None:
    """Two attached clients and one private gateway, through real MCP clients and the
    shell: role, gateway, clients and each instance's owner, with no token or full
    project path."""
    out = tmp_path / "closed.txt"
    servers = {"agent": closing(out), "plain": stdio()}
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": servers}, shared=True))
    code = "return await agent.counter()"
    async with (
        shared_gateway(config) as (process, info),
        Client(attach(config, tmp_path / "alpha", "alpha.log"), timeout=20, mode=MODE) as first,
        Client(attach(config, tmp_path / "beta", "beta.log"), timeout=20, mode=MODE) as second,
    ):
        for client in (first, second):
            await client.call_tool("execute", {"code": code})
        status = (
            await first.call_tool("onetool_get_status", {"detail": "full"})
        ).structured_content
        assert status["role"] == "attached" and status["attach"]["pid"] != process.pid
        mine = status["attach"]["client_id"]
        gateway = status["gateway"]
        assert gateway["pid"] == process.pid and gateway["version"] == __version__
        assert not gateway["auto_started"] and gateway["idle_exit_in_seconds"] is None
        assert {client["project"] for client in gateway["clients"]} == {"alpha", "beta"}
        instances = status["servers"]["agent"]["instances"]
        assert mine in {item["owner"] for item in instances} and len(instances) == 2
        assert all(0 < item["idle_close_in_seconds"] <= 1800 for item in instances)
        assert "instances" not in status["servers"]["plain"]
        text = json.dumps(status)

        assert info["token"] not in text and str(tmp_path / "alpha") not in text

        code_, out_, _ = await cli(config, "status")
        shell = json.loads(out_)
        assert code_ == 0 and shell["role"] == "shared" and len(shell["gateway"]["clients"]) == 2
        assert len(shell["servers"]["agent"]["instances"]) == 2
        assert info["token"] not in out_
        assert "sandbox" not in shell and "session" in shell
        code_, out_, _ = await cli(config, "status", "--detail", "full")
        full = set(json.loads(out_))
        assert code_ == 0 and "usage" in full and not {"config", "runtime", "sandbox"} & full
        code_, out_, _ = await cli(config, "info", "--detail", "full")
        setup = json.loads(out_)
        assert code_ == 0 and {"servers", "usage", "config", "runtime", "sandbox"} <= set(setup)
        code_, out_, _ = await cli(config, "info", "agent")
        assert code_ == 0 and json.loads(out_)["server"] == "agent"

    async with connected(tmp_path / "private", {"servers": servers}) as (client, _, _):
        await execute(client, code)
        status = (
            await client.call_tool("onetool_get_status", {"detail": "full"})
        ).structured_content
        assert status["role"] == "private" and "gateway" not in status
        assert [item.get("owner") for item in status["servers"]["agent"]["instances"]] == [None]
    code_, out_, _ = await cli(config, "status")
    assert code_ == 0 and json.loads(out_)["note"].startswith("no shared gateway runs")


async def test_sigterm_to_an_attach_client_is_its_departure(tmp_path: Path) -> None:
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    async with (
        shared_gateway(config),
        Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as client,
    ):
        await execute(client, "return await agent.counter()")
        status = (
            await client.call_tool("onetool_get_status", {"detail": "full"})
        ).structured_content
        os.kill(status["attach"]["pid"], signal.SIGTERM)
        await eventually(lambda: asyncio.sleep(0, out.exists()), 10)


async def test_a_newer_gateway_is_never_replaced(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    async with shared_gateway(config) as (newer, _):
        discovery.write_text(json.dumps({**json.loads(discovery.read_text()), "version": "999.0"}))
        async with Client(
            attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE
        ) as client:
            status = (
                await client.call_tool("onetool_get_status", {"detail": "full"})
            ).structured_content
            assert status["role"] == "private" and newer.returncode is None
    assert "gateway_version=999.0" in (tmp_path / "one.log").read_text()


async def test_replacing_signals_the_live_gateway_not_the_files_pid(tmp_path: Path) -> None:
    """A discovery file can name a crashed gateway's pid, now another process's."""
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    bystander = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)"
    )
    try:
        async with shared_gateway(config) as (old, _):
            stale = {**json.loads(discovery.read_text()), "version": "0.0.0", "pid": bystander.pid}
            discovery.write_text(json.dumps(stale))
            front = attach(config, tmp_path / "one", "one.log")
            async with Client(front, timeout=20, mode=MODE) as client:
                status = (
                    await client.call_tool("onetool_get_status", {"detail": "full"})
                ).structured_content
                assert status["role"] == "attached" and old.returncode is not None
            await front.close()
        assert bystander.returncode is None
    finally:
        bystander.kill()
        await bystander.wait()
        stop_gateway(tmp_path)


async def test_a_started_server_without_cwd_runs_in_its_runtime_folder(tmp_path: Path) -> None:
    port = free_port()
    server = started(port, Path("events.jsonl"), share="client")  # Written in its folder
    folder = tmp_path / "runtime" / "config with spaces" / "started" / "remote"
    async with connected(tmp_path, {"servers": {"remote": server}}) as (client, _, _):
        await execute(client, "return await remote.counter()")
        assert (folder / "events.jsonl").exists() and not (tmp_path / "events.jsonl").exists()
    assert not folder.exists(), "removed when the server stops"


async def test_status_calls_leave_the_idle_exit_where_it_was(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(
        config_yaml({"servers": {}, "shared": {"gateway_idle_seconds": 6}}, shared=True)
    )
    async with shared_gateway(config) as (process, _):

        async def left() -> float:
            code, out, _ = await cli(config, "status")
            assert code == 0
            return float(json.loads(out)["gateway"]["idle_exit_in_seconds"])

        first = await left()
        await asyncio.sleep(1)
        second = await left()
        assert second < first, (first, second)
        # execute is activity: the countdown starts again from the full period.
        assert (await cli(config, "execute", "-c", "return 1"))[0] == 0
        assert await left() > second + 0.5

        async def poll() -> None:
            while process.returncode is None:
                try:
                    await left()  # Polled faster than the idle period, it still exits.
                except (AssertionError, ValueError, KeyError, TypeError):
                    # Only the exit race may fail a status call: the gateway is going.
                    await asyncio.wait_for(process.wait(), 5)
                await asyncio.sleep(0.5)

        await asyncio.wait_for(poll(), 15)


async def test_status_from_the_shell_shows_the_idle_countdown(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}, shared=True))
    async with shared_gateway(config) as (_, info):
        code, out, _ = await cli(config, "status")
        assert code == 0 and 0 < json.loads(out)["gateway"]["idle_exit_in_seconds"] <= 600
        discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
        discovery.write_text(json.dumps({**info, "token": "not-the-token"}))
        code, out, err = await cli(config, "status")
        assert code == 3 and out == "" and "Traceback" not in err
        assert "not-the-token" not in err and "refused the status request" in err
    code, out, _ = await cli(config, "status")
    assert code == 0 and json.loads(out)["servers"] == {}


async def test_status_gives_up_on_a_gateway_that_does_not_answer(tmp_path: Path) -> None:
    """A gateway that accepts the connection and never answers: status exits 3 in time."""
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    runtime = tmp_path / "runtime" / "onetool"
    runtime.mkdir(parents=True)
    with socket.socket() as silent, (runtime / LOCK).open("a") as lock:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        assert try_lock(lock)  # Held here, so status takes the gateway as running.
        url = f"http://127.0.0.1:{silent.getsockname()[1]}/mcp"
        (runtime / DISCOVERY).write_text(json.dumps({"url": url, "token": "t", "pid": os.getpid()}))
        started = time.monotonic()
        code, out, err = await cli(config, "status")
    assert code == 3 and "did not answer" in err and "Traceback" not in err
    assert time.monotonic() - started < 20


async def test_status_without_a_gateway_says_nothing_is_started(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}, shared=True))
    code, out, _ = await cli(config, "status")
    assert code == 0 and json.loads(out)["servers"]["alpha"]["state"] == "not started"


async def test_an_edited_config_gets_a_new_idle_gateway_or_a_warning(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    data = {"servers": {"alpha": stdio(description="first")}}
    config.write_text(config_yaml(data, shared=True))
    discovery = tmp_path / "runtime" / "onetool" / DISCOVERY
    try:
        assert (await cli(config, "execute", "-c", "return 1"))[0] == 0
        first = json.loads(discovery.read_text())["pid"]
        data["servers"]["alpha"]["description"] = "second"
        config.write_text(config_yaml(data, shared=True))
        code, _, err = await cli(config, "execute", "-c", "return 1")
        second = json.loads(discovery.read_text())["pid"]
        assert code == 0 and second != first and gone(first), "no client: replaced"
        assert "config changed" not in err
        async with Client(
            attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE
        ) as client:
            await execute(client, "return await alpha.counter()")
            data["servers"]["alpha"]["description"] = "third"
            config.write_text(config_yaml(data, shared=True))
            code, _, err = await cli(config, "execute", "-c", "return 1")
            assert code == 0 and "the config changed since the gateway started" in err
            assert json.loads(discovery.read_text())["pid"] == second, "a client: kept"
            code, out, _ = await cli(config, "status")
            assert any("onetool stop" in warning for warning in json.loads(out)["warnings"])
            await client.call_tool("onetool_reload", {})
            code, out, _ = await cli(config, "status")
            assert not any("onetool stop" in w for w in json.loads(out)["warnings"])
    finally:
        stop_gateway(tmp_path)


async def test_onetool_stop_ends_the_gateway_and_runs_on_close(tmp_path: Path) -> None:
    out = tmp_path / "closed.txt"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"agent": closing(out)}}, shared=True))
    try:
        assert (await cli(config, "execute", "-c", "return await agent.counter()"))[0] == 0
        pid = json.loads((tmp_path / "runtime" / "onetool" / DISCOVERY).read_text())["pid"]
        code, _, err = await cli(config, "stop")
        assert code == 0 and f"process {pid}" in err and out.exists()
        await eventually(lambda: asyncio.sleep(0, gone(pid)))  # The lock goes just before it
        code, _, err = await cli(config, "stop")
        assert code == 0 and "no shared gateway runs" in err
    finally:
        stop_gateway(tmp_path)


async def test_a_reload_refuses_a_shared_setting_by_name(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    data: dict[str, Any] = {"servers": {}, "shared": {"gateway_idle_seconds": 600}}
    config.write_text(config_yaml(data, shared=True))
    async with (
        shared_gateway(config),
        Client(attach(config, tmp_path / "one", "one.log"), timeout=20, mode=MODE) as client,
    ):
        data["shared"]["gateway_idle_seconds"] = 60
        config.write_text(config_yaml(data, shared=True))
        failed = await client.call_tool("onetool_reload", {}, raise_on_error=False)
        message = str(failed.content)
        assert failed.is_error and "shared.gateway_idle_seconds" in message
        assert "onetool stop" in message


async def test_a_gateway_that_cannot_start_says_why_in_its_start_up_log(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    config = tmp_path / "onetool.yaml"
    data = {"servers": {}, "logging": {"file": "file/onetool.log"}}  # Under a file
    config.write_text(config_yaml(data, shared=True))
    began = time.monotonic()
    code, _, err = await cli(config, "execute", "-c", "return 1")
    log = tmp_path / "runtime" / "onetool" / "gateway-start.log"
    assert code != 0 and f"see {log}" in err
    assert time.monotonic() - began < START_SECONDS, "the early exit is seen at once"
    assert "gateway failed" in log.read_text()


def test_a_new_gateway_clears_a_crashed_ones_files(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime" / "onetool"
    runtime.mkdir(parents=True)
    stale = {"url": "http://127.0.0.1:9/mcp", "token": "dead", "pid": 1}
    (runtime / DISCOVERY).write_text(json.dumps(stale))
    (runtime / ".gateway-left.json").write_text(json.dumps(stale))
    gateway = SharedGateway(runtime, logging.getLogger("test"))
    try:
        found = discover(runtime)
        assert found is not None and found["url"] == gateway.url and found["token"] != "dead"
        assert not list(runtime.glob(".gateway-*.json"))
    finally:
        gateway.close()


async def test_session_less_runs_are_throwaway_and_run_side_by_side(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio(events)}}, shared=True))
    try:
        assert (await cli(config, "execute", "-c", "return 1"))[0] == 0  # Gateway up first
        delay = "return await alpha.delay(seconds=1)"
        results = await asyncio.gather(*(cli(config, "execute", "-c", delay) for _ in range(2)))
        assert [code for code, _, _ in results] == [0, 0]
        kinds = [json.loads(line)["event"] for line in events.read_text().splitlines()]
        delays = [kind for kind in kinds if kind.startswith("delay-")]
        assert delays[:2] == ["delay-start", "delay-start"], "both ran at once"

        assert (await cli(config, "execute", "-c", "x = 1\nreturn x"))[0] == 0
        code, _, err = await cli(config, "execute", "-c", "return x")
        assert code == 1 and "NameError" in err, "a throwaway session keeps no names"
        assert (await cli(config, "execute", "--session", "kept", "-c", "y = 2"))[0] == 0
        code, out, _ = await cli(config, "execute", "--session", "kept", "-c", "return y")
        assert code == 0 and out.strip() == "2", "a named session keeps its names"
        status = "return (await ot.get_status('full'))['sandbox']['session']"
        code, out, _ = await cli(config, "execute", "-c", status)
        assert code == 0 and json.loads(out)["live"] == 1, "only the named session is live"
    finally:
        stop_gateway(tmp_path)


async def test_a_shared_gateway_sends_no_caller_header_upstream(tmp_path: Path) -> None:
    """The shared gateway's bearer token stays at OneTool: an upstream sees only the
    headers its entry configures (token passthrough, MCP authorization spec)."""
    import hashlib

    from test_gateway import http_fixture

    async with http_fixture("--transport", "http") as port:
        config = tmp_path / "onetool.yaml"
        upstream = {"url": f"http://127.0.0.1:{port}/mcp", "mode": "proxy"}
        config.write_text(config_yaml({"servers": {"alpha": upstream}}, shared=True))
        async with shared_gateway(config) as (_, info):
            bearer = {"Authorization": f"Bearer {info['token']}"}
            transport = StreamableHttpTransport(info["url"], headers=bearer)
            async with Client(transport, timeout=20, mode=MODE) as client:
                # A restart makes the next call open the upstream connection inside a request.
                restart = {"action": "restart", "name": "alpha"}
                await client.call_tool("onetool_manage_servers", restart)
                digest = (await client.call_tool("alpha_authorization_digest", {})).data
    assert digest == hashlib.sha256(b"").hexdigest()
