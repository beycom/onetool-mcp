"""The gateway over HTTP: one process per config on a fixed local port, clients that hold
only a URL and a header, who each client is, the token, and the commands around it."""

import asyncio
import hashlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from mcp import types as mt
from support import (
    FIXTURE,
    MODE,
    Served,
    config_yaml,
    connected,
    eventually,
    execute,
    free_port,
    gone,
    http_fixture,
    local,
    rewrite,
    runtime_of,
    served,
    stdio,
)

import onetool.backend
from onetool import __version__, serving
from onetool import cli as commands
from onetool.backend import answers
from onetool.config import load_config
from onetool.serving import START_SECONDS

# These tests start gateway subprocesses, which miss their start waits when they compete with
# each other on every worker; `--dist loadgroup` runs them one after another on one worker
# while the rest of the suite stays parallel.
pytestmark = pytest.mark.xdist_group("gateways")

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "raw", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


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


def fresh(directory: Path, data: dict[str, Any]) -> tuple[Path, int]:
    """A config no gateway serves yet, and the free port it names."""
    directory.mkdir(exist_ok=True)
    config, port = directory / "onetool.yaml", free_port()
    config.write_text(config_yaml(data, port))
    return config, port


def gateways(folder: Path) -> list[int]:
    """The process IDs of the gateways running for configs under `folder`."""
    listed = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    return [
        int(line.split(None, 1)[0])
        for line in listed.stdout.splitlines()
        if "onetool serve " in line and f"{folder}/" in line
    ]


def recorded(events: Path, name: str, count: int = 1) -> Any:
    """An awaitable check that the fixture server recorded `name` at least `count` times."""

    async def check() -> bool:
        return events.exists() and events.read_text().count(name) >= count

    return check


async def status_of(client: Client[Any], detail: str = "full") -> dict[str, Any]:
    result = await client.call_tool("onetool_get_status", {"detail": detail})
    return dict(result.structured_content)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_client_given_only_the_url_and_the_header_works(tmp_path: Path, mode: str) -> None:
    """On protocol 2026-07-28 and on 2025-11-25: tools, a proxied call, Python, the
    notifications an upstream server sends, and a cancelled call."""
    events = tmp_path / "events.jsonl"
    seen = {"log": 0, "changed": 0}

    class Handler(MessageHandler):
        async def on_tool_list_changed(self, message: mt.ToolListChangedNotification) -> None:
            seen["changed"] += 1

    async def on_log(message: Any) -> None:
        seen["log"] += 1

    data = {"servers": {"alpha": stdio(events, mode="proxy")}}
    async with (
        served(tmp_path, data) as gateway,
        gateway.client(mode=mode, message_handler=Handler(), log_handler=on_log) as client,
    ):
        assert {"execute", "alpha_add"} <= {tool.name for tool in await client.list_tools()}
        assert (await client.call_tool("alpha_add", {"a": 1, "b": 2})).data == {"value": 3}
        assert (await execute(client, "return await alpha.add(a=2, b=2)")).data == {"value": 4}

        await client.call_tool("alpha_notify", {})

        async def delivered() -> bool:
            return seen == {"log": 1, "changed": 1}

        await eventually(delivered)

        # Cancelling a call cancels it upstream, and the client works afterwards.
        call = asyncio.create_task(client.call_tool("alpha_delay", {"seconds": 30}))
        await eventually(recorded(events, "delay-start"))
        call.cancel()
        await eventually(recorded(events, "delay-cancelled"))
        assert (await client.call_tool("alpha_add", {"a": 2, "b": 3})).data == {"value": 5}
        status = await status_of(client)
    expected = {"auto": "2026-07-28", "legacy": "2025-11-25"}[mode]
    assert [item["protocol"] for item in status["gateway"]["clients"]] == [expected]


async def test_two_configs_in_one_folder_get_two_gateways(tmp_path: Path) -> None:
    async with (
        served(tmp_path, {"servers": {"alpha": stdio()}}, name="onetool") as main,
        served(tmp_path, {"servers": {"beta": stdio()}}, name="staging") as staging,
    ):
        assert main.process.pid != staging.process.pid and main.port != staging.port
        assert main.token != staging.token, "each config has its own token"
        async with main.client() as one, staging.client() as two:
            for client, own, other in ((one, "alpha", "beta"), (two, "beta", "alpha")):
                added = await execute(client, f"return await {own}.add(a=1, b=2)")
                assert added.data == {"value": 3}
                missing = await execute(
                    client, f"return await {other}.add(a=1, b=2)", raise_on_error=False
                )
                assert missing.is_error, f"{other} belongs to the other config's gateway"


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


async def test_two_sessions_under_one_client_id_both_hear_a_list_change(tmp_path: Path) -> None:
    """Protocol 2025-11-25: two windows of one agent share a client ID in the URL and each
    has its own MCP session; both hear a tool-list change another client causes."""
    heard = {"one": asyncio.Event(), "two": asyncio.Event()}

    def handler(name: str) -> MessageHandler:
        class Handler(MessageHandler):
            async def on_tool_list_changed(self, message: mt.ToolListChangedNotification) -> None:
                heard[name].set()

        return Handler()

    data = {"servers": {"alpha": stdio(mode="proxy")}}
    async with (
        served(tmp_path, data) as gateway,
        gateway.client("agent", mode="legacy", message_handler=handler("one")) as one,
        gateway.client("agent", mode="legacy", message_handler=handler("two")) as two,
        gateway.client("other", mode="legacy") as other,
    ):
        await one.list_tools()
        await two.list_tools()
        await other.call_tool("alpha_notify", {})
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in heard.values())), 10)


async def test_two_clients_share_one_gateway_and_keep_their_own_state(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    changed = asyncio.Event()
    for project in ("one", "two"):
        (tmp_path / project).mkdir()

    class Handler(MessageHandler):
        async def on_tool_list_changed(self, message: mt.ToolListChangedNotification) -> None:
            changed.set()

    named = mt.Implementation(name="front-one", version="1.2")
    async with served(tmp_path, {"servers": {"alpha": stdio(events)}}) as gateway:
        async with (
            gateway.client(
                "one", tmp_path / "one", message_handler=Handler(), client_info=named
            ) as first,
            gateway.client("two", tmp_path / "two") as second,
        ):
            for client in (first, second):
                result = await execute(client, "return await alpha.add(a=1, b=2)")
                assert result.structured_content == {"value": 3}

            # Stored results belong to the client that made them.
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

            clients = (await status_of(second))["gateway"]["clients"]
            assert {client["project"] for client in clients} == {"one", "two"}
            assert str(tmp_path) not in json.dumps(clients)

            # Another client's reload changes what is listed; the first client hears it, on
            # a listen stream (2026-07-28) or as a plain notification (2025-11-25).
            if MODE == "auto":
                async with first.listen(tools_list_changed=True) as changes:
                    rewrite(gateway.config, {"servers": {"alpha": stdio(events, mode="proxy")}})
                    await second.call_tool("onetool_reload", {})
                    await asyncio.wait_for(anext(aiter(changes)), 10)
            else:
                rewrite(gateway.config, {"servers": {"alpha": stdio(events, mode="proxy")}})
                await second.call_tool("onetool_reload", {})
                await asyncio.wait_for(changed.wait(), 10)
            # So does a change the upstream server announces during the other client's call.
            changed.clear()
            if MODE == "auto":
                async with first.listen(tools_list_changed=True) as changes:
                    await second.call_tool("alpha_notify", {})
                    await asyncio.wait_for(anext(aiter(changes)), 10)
            else:
                await second.call_tool("alpha_notify", {})
                await asyncio.wait_for(changed.wait(), 10)
            failed = await first.call_tool("alpha_fail", {}, raise_on_error=False)
            assert failed.is_error and "fixture deliberate error" in failed.content[0].text

        # A second gateway for the same config is refused while this one runs.
        code, _, err = await cli(gateway.config, "serve")
        assert code == 1 and f"port {gateway.port}" in err and "gateway.port" in err

    log = gateway.stderr.read_text()
    assert any("client=front-one" in line and "project=one" in line for line in log.splitlines())
    assert gateway.token not in log and str(tmp_path / "one") not in log
    usage = "".join(path.read_text() for path in (runtime_of(tmp_path) / "usage").glob("*.jsonl"))
    counted = [json.loads(line) for line in usage.splitlines()]
    assert {line["client_id"] for line in counted} == {"one", "two"}
    assert {line["client"] for line in counted} >= {"front-one"}
    assert gateway.token not in usage and str(tmp_path) not in usage


def network_address() -> str | None:
    """This machine's address on its network, or None when it has only loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # No packet is sent: only a route is chosen.
            address = str(probe.getsockname()[0])
        except OSError:
            return None
    return None if address.startswith("127.") else address


async def test_requests_are_refused_before_anything_runs(tmp_path: Path) -> None:
    """The token, Host and Origin are checked on every request, the client ID and project
    folder as parameters of the URL; nothing but loopback reaches the port."""
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}, "gateway": {"project_roots": [str(tmp_path)]}}
    async with served(tmp_path, data) as gateway:
        url, token = gateway.url(), {"Authorization": f"Bearer {gateway.token}"}
        cases: list[tuple[str, dict[str, str], int, str | None]] = [
            (url, {}, 401, None),
            (url, {"Authorization": "Bearer wrong"}, 401, None),
            # A token in the URL is not a token: it never authenticates.
            (f"{url}?access_token={gateway.token}", {}, 401, None),
            (f"{url}?token={gateway.token}", {}, 401, None),
            (url, {**token, "Origin": "https://attacker.test"}, 403, None),
            (url, {**token, "Host": "attacker.test"}, 421, None),
            (url, {**token, "Host": f"localhost:{gateway.port}"}, 200, None),
            (url, token, 200, None),
            (gateway.url("not valid!"), token, 200, "invalid client ID"),
            (gateway.url("raw", "relative/folder"), token, 200, "absolute folder"),
            (gateway.url("raw", tmp_path.parent), token, 200, "project_roots"),
            (gateway.url("raw", tmp_path), token, 200, None),
            # The old headers name nobody: an invalid value in one changes nothing.
            (url, {**token, "X-OneTool-Client": "not valid!"}, 200, None),
            (url, {**token, "X-OneTool-Project": "relative/folder"}, 200, None),
        ]
        async with httpx2.AsyncClient(timeout=10) as http:
            for address, headers, expected, error in cases:
                response = await http.post(address, json=INITIALIZE, headers={**ACCEPT, **headers})
                assert response.status_code == expected, (address, sorted(headers))
                if expected == 401:
                    assert response.headers["www-authenticate"].startswith("Bearer")
                if expected == 200:
                    assert ("-32602" in response.text) == (error is not None), response.text
                    assert error is None or error in response.text
            # No sign-in is offered, so a client never opens a browser for one.
            base = f"http://127.0.0.1:{gateway.port}/.well-known"
            for route in ("oauth-authorization-server", "oauth-protected-resource"):
                assert (await http.get(f"{base}/{route}")).status_code == 404
        if (address := network_address()) is not None:
            with pytest.raises(OSError):
                socket.create_connection((address, gateway.port), timeout=2).close()
    assert not events.exists(), "no refused request started a server"
    log = gateway.stderr.read_text()
    refused = [line for line in log.splitlines() if "request_refused" in line]
    assert {"error_category=authentication", "error_category=origin", "error_category=host"} <= {
        part.strip() for line in refused for part in line.split("|")
    }
    assert gateway.token not in log and "attacker.test" not in log


async def test_the_client_is_named_by_the_url_then_the_session_then_its_name(
    tmp_path: Path,
) -> None:
    """Each client ID gets its own instance of a `share: client` server."""
    data = {"servers": {"c": stdio(share="client")}}

    async def pid(client: Client[Any]) -> int:
        return int((await execute(client, "return await c.counter()")).data["pid"])

    async with served(tmp_path, data) as gateway:
        # An ID in the URL wins on either protocol: the same ID is the same client.
        async with (
            gateway.client("same") as one,
            gateway.client("same", mode="legacy") as two,
            gateway.client("other") as three,
        ):
            assert await pid(one) == await pid(two) != await pid(three)
        # Without one, a 2025-11-25 connection is named by its session: each its own.
        async with gateway.client(mode="legacy") as one, gateway.client(mode="legacy") as two:
            assert await pid(one) != await pid(two)
        # A 2026-07-28 client has no session, so its own name is all that tells it apart.
        named = mt.Implementation(name="agent one!", version="1")
        async with (
            gateway.client(mode="auto", client_info=named) as one,
            gateway.client(mode="auto", client_info=named) as two,
            gateway.client(mode="auto") as three,
        ):
            assert await pid(one) == await pid(two) != await pid(three)
            clients = (await status_of(one))["gateway"]["clients"]
        with pytest.raises(Exception, match="invalid client ID"):
            async with gateway.client("not valid!") as refused:
                await refused.list_tools()

    by_id = {client["id"]: client for client in clients}
    assert by_id["same"]["source"] == by_id["other"]["source"] == "url"
    assert (by_id["agent-one-"]["source"], by_id["agent-one-"]["client"]) == ("name", "agent one!")
    assert by_id["agent-one-"]["protocol"] == "2026-07-28"
    assert Counter(client["source"] for client in clients) == {"url": 2, "session": 2, "name": 2}
    held = [client for client in clients if client["source"] == "session"]
    assert all(client["protocol"] == "2025-11-25" and len(client["id"]) >= 16 for client in held)


def test_a_client_id_is_the_first_of_four_sources() -> None:
    from mcp.shared.exceptions import MCPError

    from onetool.gateway import client_identity

    assert client_identity("win-1", "abc123", "agent") == ("url", "win-1")
    assert client_identity(None, "abc123", "agent") == ("session", "abc123")
    assert client_identity(None, None, "Agent One (v2)") == ("name", "Agent-One--v2-")
    assert client_identity(None, None, "n" * 80) == ("name", "n" * 64)
    assert client_identity(None, None, None) == ("none", "url")
    for refused in ("", "not valid!", "a" * 65, "é"):
        with pytest.raises(MCPError, match="invalid client ID"):
            client_identity(refused, "abc123", "agent")


async def test_status_lists_recent_clients_and_never_the_status_command(tmp_path: Path) -> None:
    data = {"servers": {}, "gateway": {"instance_idle_seconds": 1}}
    async with served(tmp_path, data) as gateway:
        async with gateway.client("early") as early:
            await early.list_tools()

        async def listed() -> set[str]:
            code, out, _ = await cli(gateway.config, "status")
            assert code == 0
            return {client["id"] for client in json.loads(out)["gateway"]["clients"]}

        async with gateway.client("late") as late:
            await late.list_tools()

            async def dropped() -> bool:
                await late.list_tools()
                return await listed() == {"late"}

            # `early` goes once its last request is older than the idle time; the status
            # command's own requests are never listed.
            await eventually(dropped)


async def test_one_client_cannot_change_the_gateways_log_level(tmp_path: Path) -> None:
    async with (
        served(tmp_path, {"servers": {"alpha": stdio()}}) as gateway,
        # logging/setLevel exists only in the 2025-11-25 era.
        gateway.client(mode="legacy") as client,
    ):
        await client.set_logging_level("debug")
        status = await status_of(client)
    assert status["config"]["logging"]["current_level"] == "INFO"


async def test_a_client_server_without_cwd_works_in_its_own_runtime_folder(
    tmp_path: Path,
) -> None:
    server = stdio(Path("events.jsonl"), share="client")  # Written in its working folder
    work = runtime_of(tmp_path) / "work"
    async with (
        served(tmp_path, {"servers": {"c": server}}) as gateway,
        gateway.client("one") as first,
        gateway.client("two") as second,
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
    relative = Path("events.jsonl")  # Written in each instance's working folder
    script = os.path.relpath(FIXTURE.resolve(), tmp_path / "work")
    for project in ("one", "two"):
        (tmp_path / project).mkdir()
    data = {
        # Long enough that a loaded test run keeps the instances it still uses.
        "gateway": {"instance_idle_seconds": 4, "project_roots": [str(tmp_path)]},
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
    }
    code = "return [await g.counter(), await p.counter(), await c.counter()]"
    async with (
        served(tmp_path, data) as gateway,
        gateway.client("one", tmp_path / "one") as first,
        gateway.client("two", tmp_path / "two") as second,
    ):
        one = json.loads((await first.call_tool("execute", {"code": code})).content[-1].text)
        two = json.loads((await second.call_tool("execute", {"code": code})).content[-1].text)
        shared, project, client = ([a["pid"], b["pid"]] for a, b in zip(one, two, strict=True))
        assert shared[0] == shared[1]
        assert project[0] != project[1] and client[0] != client[1]
        assert (tmp_path / "one" / "events.jsonl").is_file()
        assert (tmp_path / "two" / "events.jsonl").is_file()
        assert len(list((tmp_path / "work").glob("*/events.jsonl"))) == 2

        async def instances(name: str) -> int:
            return len((await status_of(first))["servers"][name].get("instances", []))

        async def session_active() -> bool:
            return bool((await status_of(first))["sandbox"]["session"]["live"] > 0)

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

        # Project and client instances nobody uses close after gateway.instance_idle_seconds,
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
    assert "server_instance_closed" in gateway.stderr.read_text()
    assert work.is_dir() and not any(work.iterdir()), "the gateway's exit removes them too"


def launched(port: int, events: Path, **overrides: Any) -> dict[str, Any]:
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
    async with connected(tmp_path, {"servers": {"remote": launched(port, events)}}) as (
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
        connected(tmp_path, {"servers": {"remote": launched(port, events)}}) as (client, _, _),
    ):
        with pytest.raises(ToolError, match="already answers"):
            await execute(client, "return await remote.counter()")
    assert not events.exists()


async def test_a_started_server_that_never_listens_names_the_address(tmp_path: Path) -> None:
    """Some servers bind only ::1 or only 127.0.0.1: the error says where it looked."""
    port = free_port()
    server = launched(port, tmp_path / "remote.jsonl", args=["-c", "pass"])  # Exits at once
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
    server = launched(port, events)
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
    data = {"servers": {"remote": launched(port, events, share="client")}}
    code = "return await remote.counter()"
    async with served(tmp_path, data) as gateway:
        async with gateway.client("one") as first, gateway.client("two") as second:
            one = json.loads((await first.call_tool("execute", {"code": code})).content[-1].text)
            two = json.loads((await second.call_tool("execute", {"code": code})).content[-1].text)
            assert one["pid"] == two["pid"] and [one["count"], two["count"]] == [1, 2]
            assert len(pids(events, "handshake")) == 2
        gateway.process.kill()
        await gateway.process.wait()

        async def stopped() -> bool:
            return gone(one["pid"])

        await eventually(stopped)


def project_events(**overrides: Any) -> dict[str, Any]:
    """A fixture server that writes its events into the folder ${ONETOOL_PROJECT} names."""
    server = stdio(**overrides)
    server["args"] += ["--events", "${ONETOOL_PROJECT}/events.jsonl"]
    return server


async def test_the_project_folder_reference_is_each_clients_folder(tmp_path: Path) -> None:
    for project in ("one", "two"):
        (tmp_path / project).mkdir()
    code = "return await files.counter()"
    async with (
        served(tmp_path, {"servers": {"files": project_events(share="project")}}) as gateway,
        gateway.client("one", tmp_path / "one") as first,
        gateway.client("two", tmp_path / "two") as second,
    ):
        for client in (first, second):
            await client.call_tool("execute", {"code": code})
        assert (tmp_path / "one" / "events.jsonl").is_file()
        assert (tmp_path / "two" / "events.jsonl").is_file()

        # A client whose URL names no project folder gets a clear error, and nothing starts.
        async with gateway.client("bare") as bare:
            failed = await bare.call_tool("execute", {"code": code}, raise_on_error=False)
            assert failed.is_error and "onetool connect --project" in failed.content[-1].text
            status = await status_of(first)
            owners = {item["owner"] for item in status["servers"]["files"]["instances"]}
            assert owners == {"one", "two"}, "a project folder's base name, never its path"
    assert str(tmp_path / "one") not in gateway.stderr.read_text()


async def test_cli_calls_the_gateway(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with served(tmp_path, {"servers": {"alpha": stdio(events)}}) as gateway:
        config, log = gateway.config, gateway.stderr
        # Session notices go to stderr with print output; stdout holds the value alone.
        code, out, err = await cli(config, "execute", "-c", "return 1 + 1")
        assert (code, out, err) == (0, "2\n", "")
        code, out, err = await cli(config, "execute", "-c", 'print("note")\nreturn {"a": 1}')
        # The notice of the reset the command asked for is left out.
        assert (code, json.loads(out), err) == (0, {"a": 1}, "note\n")
        code, out, _ = await cli(config, "execute", stdin="return await alpha.add(a=1, b=2)")
        assert (code, json.loads(out)) == (0, {"value": 3})
        # A project folder with a space and a letter that is not ASCII reaches the gateway.
        accented = tmp_path / "projé one"
        accented.mkdir()
        code, out, err = await cli(config, "execute", "--project", str(accented), "-c", "return 2")
        assert (code, out, err) == (0, "2\n", "")
        code, out, _ = await cli(config, "status")
        listed = json.loads(out)["gateway"]["clients"]
        assert "projé one" in {client["project"] for client in listed}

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
        await eventually(recorded(events, "delay-start"))
        process.send_signal(signal.SIGINT)
        out_bytes, err_bytes = await process.communicate()
        assert (process.returncode, out_bytes) == (130, b"")
        assert b"outcome is unknown" in err_bytes
        await eventually(lambda: asyncio.sleep(0, "execution_cancelled" in log.read_text()))
        await eventually(recorded(events, "delay-cancelled"))
    assert "y" * 100 not in log.read_text() and "return" not in log.read_text()
    assert "client=onetool-cli" in log.read_text()


async def test_cli_exit_codes(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with served(tmp_path, {"servers": {"alpha": stdio(events)}}) as gateway:
        config = gateway.config
        assert await cli(config, "execute", "-c", "return 1 + 1") == (0, "2\n", "")
        assert (await cli(config, "execute", "-c", "raise ValueError('boom')"))[0] == 1
        assert (await cli(tmp_path / "missing.yaml", "execute", "-c", "1"))[0] == 2
        assert (await cli(config, "execute", "-f", str(tmp_path / "missing.py")))[0] == 2
        absent = str(tmp_path / "none")
        assert (await cli(config, "execute", "--project", absent, "-c", "1"))[0] == 2
        assert (await cli(config, "search"))[0] == 2

        # A token the gateway does not hold: the call did not run, and the message says
        # what holds the port and how to use another.
        token = runtime_of(tmp_path) / "token"
        token.write_text("not-this-gateways-token")
        for command in (("execute", "-c", "return 1"), ("status",), ("stop",)):
            code, out, err = await cli(config, *command)
            assert (code, out) == (3, "") and "did not run" in err, command
            assert f"port {gateway.port}" in err and "gateway.port" in err
            assert "not-this-gateways-token" not in err and "Traceback" not in err
        token.write_text(gateway.token)

        # The gateway dies while a call runs: its outcome is unknown, and nothing is retried.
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
        await eventually(recorded(events, "delay-start"))
        gateway.process.kill()
        out_bytes, err_bytes = await process.communicate()
        assert (process.returncode, out_bytes) == (3, b""), err_bytes
        assert b"outcome is unknown" in err_bytes
        assert events.read_text().count("delay-start") == 1

    # Nothing on the port: execute says how to start the gateway, and starts nothing.
    code, out, err = await cli(config, "execute", "-c", "return 1")
    assert (code, out) == (3, "") and "onetool start" in err
    assert not gateways(tmp_path)


async def test_a_gateway_of_another_version_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async with served(tmp_path, {"servers": {}}) as gateway:
        monkeypatch.setattr(commands, "__version__", "0.0.0")
        argv = ["onetool", "execute", "--config", str(gateway.config), "-c", "return 1"]
        monkeypatch.setattr(sys, "argv", argv)
        assert await asyncio.to_thread(commands.main) == 0
    said = capsys.readouterr()
    assert said.out == "1\n"
    assert f"the gateway runs OneTool {__version__} and this is 0.0.0" in said.err
    assert "onetool stop" in said.err and "onetool start" in said.err


def test_status_gives_up_on_a_port_that_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Something accepts the connection and never answers: status exits 3 once its wait,
    shortened here, runs out."""
    config, port = fresh(tmp_path, {"servers": {"alpha": stdio()}})
    serving.ensure_token(load_config(config).runtime)
    monkeypatch.setattr(serving, "STATUS_SECONDS", 0.5)
    monkeypatch.setattr(sys, "argv", ["onetool", "status", "--config", str(config)])
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", port))
        silent.listen()
        began = time.monotonic()
        code = commands.main()
    assert code == 3 and "did not answer" in capsys.readouterr().err
    assert time.monotonic() - began < 5


async def test_cli_lookups_need_no_gateway_and_start_nothing(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}}
    config = tmp_path / "config with spaces.yaml"
    config.write_text(config_yaml(data, free_port()))
    # No saved list yet: the lookups answer, name the server as not read, start nothing.
    code, out, _ = await cli(config, "info")
    assert code == 0 and "not read yet" in json.loads(out)["servers"]["alpha"]["allowed"]
    code, out, _ = await cli(config, "info", "alpha")
    assert code == 0 and "run onetool execute" in json.loads(out)["next_action"]
    code, out, _ = await cli(config, "search", "add")
    assert code == 0 and "not read yet" in json.loads(out)["unavailable"]["alpha"]
    code, out, _ = await cli(config, "status")
    shown = json.loads(out)
    assert code == 0 and shown["gateway"] is None and "onetool start" in shown["note"]
    assert shown["servers"]["alpha"]["state"] == "not started"
    assert not events.exists() and not gateways(tmp_path)

    # A running gateway reads and saves alpha's tools, and answers the lookups itself.
    async with served(tmp_path, data) as gateway:
        added = await cli(gateway.config, "execute", "-c", "return await alpha.add(a=1, b=2)")
        assert added[0] == 0
        code, out, _ = await cli(gateway.config, "search", "add")
        assert code == 0 and json.loads(out)["tools"][0]["name"] == "alpha_add"
    begun = events.read_text().count('"start"')
    # With the saved list and no gateway, the lookups find alpha's tools and start nothing.
    code, out, _ = await cli(config, "info", "alpha")
    assert code == 0 and "alpha_add" in str(json.loads(out)["tools"])
    code, out, _ = await cli(config, "search", "add")
    assert code == 0 and json.loads(out)["tools"][0]["name"] == "alpha_add"
    assert events.read_text().count('"start"') == begun and not gateways(tmp_path)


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


async def test_start_runs_one_gateway_in_the_background_and_stop_ends_it(tmp_path: Path) -> None:
    out = tmp_path / "closed.txt"
    config, port = fresh(tmp_path, {"servers": {"agent": closing(out)}})
    try:
        code, said, err = await cli(config, "start")
        assert (code, err) == (0, ""), err
        assert said == f"OneTool gateway started at http://127.0.0.1:{port}/mcp\n"
        # The command that started it has exited, and the gateway answers.
        first = json.loads((await cli(config, "status"))[1])["gateway"]
        assert first["url"] == f"http://127.0.0.1:{port}/mcp" and not gone(first["pid"])
        code, said, _ = await cli(config, "start")
        assert code == 0 and "already running" in said, "safe to repeat, as in a shell profile"
        assert json.loads((await cli(config, "status"))[1])["gateway"]["pid"] == first["pid"]
        assert gateways(tmp_path) == [first["pid"]]
        assert (await cli(config, "execute", "-c", "return await agent.counter()"))[0] == 0

        code, _, err = await cli(config, "stop")
        assert code == 0 and f"process {first['pid']}" in err
        assert gone(first["pid"]) and out.exists(), "stop returns after on_close has run"
        assert not await answers("127.0.0.1", port)
        code, _, err = await cli(config, "stop")
        assert code == 0 and "no gateway runs" in err
    finally:
        await cli(config, "stop")


async def test_two_starts_at_once_end_on_one_gateway(tmp_path: Path) -> None:
    config, _ = fresh(tmp_path, {"servers": {}})
    try:
        results = await asyncio.gather(cli(config, "start"), cli(config, "start"))
        assert [code for code, _, _ in results] == [0, 0], results

        async def one_runs() -> bool:  # The one that lost the port exits on its own.
            return len(gateways(tmp_path)) == 1

        await eventually(one_runs)
        assert (await cli(config, "execute", "-c", "return 1"))[:2] == (0, "1\n")
    finally:
        await cli(config, "stop")


async def test_a_port_held_by_something_else_fails_serve_and_start(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}}
    config, port = fresh(tmp_path, data)
    assert (await cli(config, "connect"))[0] == 0  # The config's token exists.
    squatter = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", port)
    async with squatter:
        for command in ("serve", "start"):
            code, out, err = await cli(config, command)
            assert (code, out) == (1, ""), command
            assert f"port {port}" in err and "gateway.port" in err, command
    # Another config's gateway on the port is something else too: it refuses this token.
    async with served(tmp_path / "other", {"servers": {}}) as other:
        config.write_text(config_yaml(data, other.port))
        for command in ("serve", "start"):
            code, out, err = await cli(config, command)
            assert (code, out) == (1, ""), command
            assert f"port {other.port}" in err and "gateway.port" in err, command
        assert "refused this config's token" in err
        assert (await cli(other.config, "execute", "-c", "return 1"))[:2] == (0, "1\n")
    assert not events.exists() and not gateways(tmp_path)


async def test_a_gateway_that_cannot_start_says_why(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    data = {"servers": {}, "logging": {"file": "file/onetool.log"}}  # Under a file
    config, _ = fresh(tmp_path, data)
    began = time.monotonic()
    code, out, err = await cli(config, "start")
    assert (code, out) == (1, "") and "gateway failed" in err
    assert time.monotonic() - began < START_SECONDS, "the early exit is seen at once"
    assert "gateway failed" in (tmp_path / "runtime" / "onetool" / "gateway-start.log").read_text()


async def test_connect_prints_what_a_client_needs_and_keeps_the_token_back(tmp_path: Path) -> None:
    config, port = fresh(tmp_path / "my configs", {"servers": {}})
    runtime = config.parent / "runtime" / "onetool"
    # Two first commands at the same moment agree on one token.
    first, second = await asyncio.gather(
        cli(config, "connect", "--show-token"), cli(config, "connect", "--show-token")
    )
    token = (runtime / "token").read_text()
    assert first[0] == second[0] == 0 and first[1] == second[1]
    assert first[1].splitlines()[1] == f"Header:  Authorization: Bearer {token}"
    assert len(token) >= 43 and stat.S_IMODE((runtime / "token").stat().st_mode) == 0o600
    assert (runtime / ".gitignore").read_text().splitlines()[-1] == "*"
    assert sorted(path.name for path in runtime.iterdir()) == [".gitignore", "token"]

    code, said, _ = await cli(config, "connect")
    url, header, export = said.splitlines()
    assert code == 0 and token not in said
    assert url == f"URL:     http://127.0.0.1:{port}/mcp"
    assert header == "Header:  Authorization: Bearer $ONETOOL_TOKEN"
    # The third line is one for a shell profile: it reads the token from its file.
    line = export.removeprefix("Token:   ")
    shell = await asyncio.create_subprocess_exec(
        "sh", "-c", f'{line}; printf %s "$ONETOOL_TOKEN"', stdout=asyncio.subprocess.PIPE
    )
    printed, _ = await shell.communicate()
    assert line.startswith("export ONETOOL_TOKEN=") and printed.decode() == token
    # It names no MCP client.
    assert not any(name in said.lower() for name in ("claude", "codex", "cursor"))

    code, _, err = await cli(config, "connect", "--client", "not valid!")
    assert code == 2 and "1 to 64 letters" in err
    code, _, err = await cli(config, "connect", "--project", str(tmp_path / "absent"))
    assert code == 2 and "does not exist" in err

    # With no gateway running, --rotate replaces the token.
    code, said, err = await cli(config, "connect", "--rotate")
    rotated = (runtime / "token").read_text()
    assert code == 0 and rotated != token and "every client needs the new value" in err
    assert token not in said + err and rotated not in said + err
    assert stat.S_IMODE((runtime / "token").stat().st_mode) == 0o600


async def test_a_url_from_connect_carries_the_client_and_the_project_folder(tmp_path: Path) -> None:
    project = tmp_path / "projé with space"
    project.mkdir()
    data = {"servers": {"files": project_events(share="project")}}
    async with served(tmp_path, data) as gateway:
        code, said, _ = await cli(
            gateway.config, "connect", "--client", "win1", "--project", str(project)
        )
        url = said.splitlines()[0].removeprefix("URL:").strip()
        assert code == 0 and url.startswith(f"{gateway.url()}?client=win1&project=/")
        assert url.isascii() and " " not in url, "percent-encoded, so nobody hand-encodes a path"
        transport = StreamableHttpTransport(
            url, headers={"Authorization": f"Bearer {gateway.token}"}
        )
        async with Client(transport, timeout=20, mode=MODE) as client:
            await client.call_tool("execute", {"code": "return await files.counter()"})
            clients = (await status_of(client))["gateway"]["clients"]
        assert (project / "events.jsonl").is_file()
        assert [(item["id"], item["project"]) for item in clients] == [("win1", project.name)]
        # --project with no folder names the current one.
        code, said, _ = await cli(gateway.config, "connect", "--project")
        assert code == 0 and said.splitlines()[0].endswith(f"?project={tmp_path.resolve()}")

        # A running gateway would keep the old token, so --rotate refuses.
        code, said, err = await cli(gateway.config, "connect", "--rotate")
        assert (code, said) == (1, "") and "onetool stop" in err
        assert (runtime_of(tmp_path) / "token").read_text() == gateway.token


def test_serve_refuses_a_token_file_other_users_can_read(tmp_path: Path) -> None:
    config, _ = fresh(tmp_path, {"servers": {}})
    command = [sys.executable, "-m", "onetool"]
    subprocess.run([*command, "connect", "--config", str(config)], check=True, capture_output=True)
    token = tmp_path / "runtime" / "onetool" / "token"
    token.chmod(0o644)
    refused = subprocess.run(
        [*command, "serve", "--config", str(config)], capture_output=True, text=True, timeout=30
    )
    assert refused.returncode == 1 and "chmod 600" in refused.stderr
    assert token.read_text() not in refused.stderr


async def test_the_token_reaches_no_log_status_result_or_upstream_server(tmp_path: Path) -> None:
    """The gateway's token stays at OneTool: an upstream server sees only the headers its
    entry configures (token passthrough, MCP authorization spec), and the value is masked
    like any secret."""
    async with http_fixture("--transport", "http") as port:
        upstream = {"url": f"http://127.0.0.1:{port}/mcp", "mode": "proxy"}
        data = {
            "servers": {"alpha": upstream},
            "logging": {"file": "gateway.log", "level": "DEBUG"},
        }
        async with served(tmp_path, data) as gateway:
            async with gateway.client() as client:
                # A restart makes the next call open the upstream connection inside a request.
                restart = {"action": "restart", "name": "alpha"}
                await client.call_tool("onetool_manage_servers", restart)
                digest = (await client.call_tool("alpha_authorization_digest", {})).data
                echoed = await execute(client, f"return {gateway.token!r}")
                status = json.dumps(await status_of(client))
            async with httpx2.AsyncClient(timeout=10) as http:
                wrong = {**ACCEPT, "Authorization": "Bearer wrong"}
                await http.post(gateway.url(), json=INITIALIZE, headers=wrong)
            shell = (await cli(gateway.config, "status", "--detail", "full"))[1]
    assert digest == hashlib.sha256(b"").hexdigest()
    log = (tmp_path / "gateway.log").read_text()
    assert "request_refused" in log and "client_connected" in log
    for text in (log, status, shell, gateway.stderr.read_text(), str(echoed.content)):
        assert gateway.token not in text
    assert "[redacted]" in str(echoed.content)


async def test_each_gateway_starts_its_server_on_its_own_port(tmp_path: Path) -> None:
    """${ONETOOL_PORT}: two gateways with one server definition never collide."""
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


async def test_on_close_runs_with_the_instances_client_id(tmp_path: Path) -> None:
    """On restart and on gateway exit, in the instance's environment, which holds the
    client's ID; logged by outcome only."""
    out = tmp_path / "closed.txt"
    digest = "return await agent.env_digests(keys=['SESSION'])"
    async with served(tmp_path, {"servers": {"agent": closing(out)}}) as gateway:
        async with gateway.client("agent-7") as client:
            first = (await execute(client, digest)).data["SESSION"]
            restart = {"action": "restart", "name": "agent"}
            await client.call_tool("onetool_manage_servers", restart)
            assert out.read_text().split() == [first]
            second = (await execute(client, digest)).data["SESSION"]
    assert first == second == hashlib.sha256(b"agent-7").hexdigest()
    assert out.read_text().split() == [first, first]
    log = gateway.stderr.read_text()
    assert log.count("server_on_close") == 2 and "outcome=success" in log


async def test_a_hung_on_close_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(onetool.backend, "ON_CLOSE_SECONDS", 0.5)
    server = stdio(on_close=["-c", "import time; time.sleep(30)"])
    async with local(tmp_path, {"servers": {"agent": server}}) as (client, _, _):
        await execute(client, "return await agent.counter()")
        restart = {"action": "restart", "name": "agent"}
        # The 30-second on_close is stopped at 0.5 s; a hang fails here instead of waiting.
        await asyncio.wait_for(client.call_tool("onetool_manage_servers", restart), 10)


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
async def test_a_signal_stops_the_gateway_cleanly(tmp_path: Path, stop: signal.Signals) -> None:
    """Servers close and `on_close` runs before the process exits, with status 0."""
    out = tmp_path / "closed.txt"
    async with served(tmp_path, {"servers": {"agent": closing(out)}}) as gateway:
        async with gateway.client() as client:
            await execute(client, "return await agent.counter()")
        assert not out.exists(), "a client that leaves closes nothing"
        gateway.process.send_signal(stop)
        assert await asyncio.wait_for(gateway.process.wait(), 30) == 0
        assert out.exists() and not await answers("127.0.0.1", gateway.port)
    assert "gateway_stopped" in gateway.stderr.read_text()


async def clients_of(gateway: Served) -> list[dict[str, Any]]:
    code, out, _ = await cli(gateway.config, "status")
    assert code == 0
    return list(json.loads(out)["gateway"]["clients"])


async def test_status_shows_what_is_connected_and_running(tmp_path: Path) -> None:
    """Two clients through real MCP clients and the shell: the gateway, its clients and
    each instance's owner, with no token or full project path."""
    out = tmp_path / "closed.txt"
    servers = {"agent": closing(out), "plain": stdio()}
    for project in ("alpha", "beta"):
        (tmp_path / project).mkdir()
    code = "return await agent.counter()"
    async with (
        served(tmp_path, {"servers": servers}) as gateway,
        gateway.client("one", tmp_path / "alpha") as first,
        gateway.client("two", tmp_path / "beta") as second,
    ):
        for client in (first, second):
            await client.call_tool("execute", {"code": code})
        status = await status_of(first)
        running = status["gateway"]
        assert set(running) == {"pid", "url", "version", "started", "clients"}
        assert running["pid"] == gateway.process.pid and running["version"] == __version__
        assert running["url"] == gateway.url() and "role" not in status
        listed = sorted(
            (item["id"], item["source"], item["project"]) for item in running["clients"]
        )
        assert listed == [("one", "url", "alpha"), ("two", "url", "beta")]
        assert all(item["client"] and item["last_request"] for item in running["clients"])
        instances = status["servers"]["agent"]["instances"]
        assert {item["owner"] for item in instances} == {"one", "two"}
        assert all(0 < item["idle_close_in_seconds"] <= 1800 for item in instances)
        assert "instances" not in status["servers"]["plain"]
        text = json.dumps(status)
        assert gateway.token not in text and str(tmp_path / "alpha") not in text

        code_, out_, _ = await cli(gateway.config, "status")
        shell = json.loads(out_)
        assert code_ == 0 and {item["id"] for item in shell["gateway"]["clients"]} == {"one", "two"}
        assert len(shell["servers"]["agent"]["instances"]) == 2
        assert gateway.token not in out_
        assert "sandbox" not in shell and "session" in shell and "role" not in shell
        code_, out_, _ = await cli(gateway.config, "status", "--detail", "full")
        full = set(json.loads(out_))
        assert code_ == 0 and "usage" in full and not {"config", "runtime", "sandbox"} & full
        code_, out_, _ = await cli(gateway.config, "info", "--detail", "full")
        setup = json.loads(out_)
        assert code_ == 0 and {"servers", "usage", "config", "runtime", "sandbox"} <= set(setup)
        assert "gateway" not in setup and "role" not in setup
        code_, out_, _ = await cli(gateway.config, "info", "agent")
        assert code_ == 0 and json.loads(out_)["server"] == "agent"

    # In process there is one client and no gateway to report.
    async with local(tmp_path / "in process", {"servers": servers}) as (client, _, _):
        await execute(client, code)
        status = await status_of(client)
        assert "gateway" not in status and "role" not in status
        assert [item.get("owner") for item in status["servers"]["agent"]["instances"]] == [None]


async def test_an_edited_config_is_a_warning_until_it_is_reloaded(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio(description="first")}}
    async with connected(tmp_path, data) as (client, config, _):

        async def warned() -> bool:
            code, out, _ = await cli(config, "status")
            assert code == 0
            return any("onetool stop" in warning for warning in json.loads(out)["warnings"])

        assert not await warned()
        rewrite(config, {"servers": {"alpha": stdio(description="second")}})
        assert await warned()
        await client.call_tool("onetool_reload", {})
        assert not await warned()


async def test_a_reload_refuses_a_gateway_setting_by_name(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, config, _):
        data = yaml.safe_load(config.read_text())
        data["gateway"]["port"] += 1
        config.write_text(yaml.safe_dump(data))
        failed = await client.call_tool("onetool_reload", {}, raise_on_error=False)
        message = str(failed.content)
        assert failed.is_error and "gateway.port" in message
        assert "onetool stop" in message and "onetool start" in message


async def test_session_less_runs_are_throwaway_and_run_side_by_side(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with served(tmp_path, {"servers": {"alpha": stdio(events)}}) as gateway:
        config = gateway.config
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


async def test_a_started_server_without_cwd_runs_in_its_runtime_folder(tmp_path: Path) -> None:
    port = free_port()
    server = launched(port, Path("events.jsonl"), share="client")  # Written in its folder
    folder = tmp_path / "runtime" / "config with spaces" / "started" / "remote"
    async with connected(tmp_path, {"servers": {"remote": server}}) as (client, _, _):
        await execute(client, "return await remote.counter()")
        assert (folder / "events.jsonl").exists() and not (tmp_path / "events.jsonl").exists()
    assert not folder.exists(), "removed when the server stops"
