"""Gateway-owned contracts through a real MCP stdio client and owned fixtures."""

import asyncio
import json
import logging
import os
import re
import socket
import subprocess
import sys
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp import types as mt

FIXTURE = Path(__file__).parent / "fixtures/fixture_server.py"
# One place picks the MCP protocol era for every real-client test:
# "auto" negotiates 2026-07-28 against OneTool, "legacy" pins the 2025-11-25 handshake.
MODE: Any = os.environ.get("ONETOOL_TEST_MODE", "auto")


def runtime_of(directory: Path, config: str = "config with spaces") -> Path:
    """The runtime folder of a config in `directory`: runtime/<config file stem>/."""
    return directory / "runtime" / config


def config_yaml(data: dict[str, Any], *, shared: bool = False) -> str:
    """A test config with sharing pinned: off unless the test shares, so no test starts a
    background gateway it did not ask for. A `shared.enabled` in `data` wins."""
    pinned = {"enabled": shared, **data.get("shared", {})}
    return yaml.safe_dump({"version": 4, **data, "shared": pinned}, sort_keys=False)


def stdio(events: Path | None = None, **overrides: Any) -> dict[str, Any]:
    args = [str(FIXTURE.resolve())]
    if events:
        args += ["--events", str(events)]
    return {"command": sys.executable, "args": args, **overrides}


@asynccontextmanager
async def connected(
    directory: Path, data: dict[str, Any], env: dict[str, str] | None = None
) -> AsyncIterator[tuple[Client[Any], Path, Path]]:
    directory.mkdir(exist_ok=True)
    config = directory / "config with spaces.yaml"
    config.write_text(config_yaml(data))
    stderr = directory / "stderr.log"
    transport = StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config)],
        env=env,
        log_file=stderr,
    )
    try:
        async with Client(transport, timeout=20, mode=MODE) as client:
            yield client, config, stderr
    finally:
        await transport.close()


@asynccontextmanager
async def local(
    directory: Path, data: dict[str, Any]
) -> AsyncIterator[tuple[Client[Any], Path, None]]:
    """The gateway `onetool serve` builds, reached in process instead of over stdio.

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


async def test_status_summary_is_the_default_and_full_keeps_the_report(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {"alpha": stdio(), "beta": stdio()}}) as (
        client,
        _,
        _,
    ):
        summary = (await client.call_tool("onetool_get_status", {})).structured_content
        full = (await client.call_tool("onetool_get_status", {"detail": "full"})).structured_content
        checked = await client.call_tool("onetool_get_status", {"check": "json"})
        lookups = await execute(
            client, 'return [sorted(await ot.get_status()), "usage" in await ot.get_status("full")]'
        )
    assert summary is not None and full is not None
    assert set(summary) == {"role", "state", "warnings", "last_failure", "servers", "session"}
    assert summary["servers"]["alpha"] == {"share": "gateway", "state": "lazy"}
    assert {"sandbox", "runtime", "config", "usage"} <= set(full)
    assert len(json.dumps(summary)) * 4 < len(json.dumps(full))
    assert checked.structured_content["imports"] == {"json": True}
    assert json.loads(lookups.content[0].text) == [sorted(summary), True]


async def test_status_is_lazy_and_secret_free(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path,
        {
            "servers": {
                "fixture": stdio(events, env={"TOKEN": "private-sentinel"}),
                "down": {"command": "/does-not-exist-onetool-fixture"},
            }
        },
    ) as (client, _, stderr):
        result = await client.session.send_request(
            mt.CallToolRequest(
                params=mt.CallToolRequestParams(
                    name="onetool_get_status", arguments={"detail": "full"}
                )
            ),
            mt.CallToolResult,
        )
        assert not events.exists()
        assert result.structured_content["servers"]["fixture"]["state"] == "lazy"
        assert result.structured_content["servers"]["down"]["state"] == "lazy"
        assert "private-sentinel" not in str(result)
        assert "TOKEN" not in result.structured_content["servers"]["fixture"]
    assert "private-sentinel" not in stderr.read_text()


async def test_native_contract_chain_projection_and_callbacks(tmp_path: Path) -> None:
    async with connected(
        tmp_path,
        {
            "servers": {"alpha": stdio(), "beta": stdio()},
            "logging": {"file": "runtime/logs/onetool.log", "level": "DEBUG", "format": "json"},
        },
    ) as (client, _, stderr):
        tools = await client.list_tools()
        code_tools = [
            {"name": tool.name, "input_schema": tool.input_schema}
            for tool in tools
            if not tool.name.startswith("onetool_")
        ]
        assert code_tools == json.loads((FIXTURE.parent / "code_mode_tools.json").read_text())
        result = await execute(
            client,
            'a = await call_tool("alpha_add", {"a":2,"b":3})\n'
            'b = await call_tool("beta_add", {"a":4,"b":5})\n'
            'return await call_tool("alpha_add", {"a":a["value"],"b":b["value"]})',
        )
        assert result.data == {"value": 14}
        result = await execute(client, 'return await call_tool("alpha_echo", {"value":"007"})')
        assert result.content[0].text == "007"
        result = await execute(
            client,
            "values = []\n"
            "for x in [1,2,3]:\n"
            "    if x > 1:\n"
            "        values.append(x * 2)\n"
            'return {"values":values}',
        )
        assert result.data == {"values": [4, 6]}
        await execute(client, "saved = 123\nreturn saved")
        persisted = await execute(client, 'return {"saved": saved}')  # Session is on by default.
        assert persisted.data == {"saved": 123}
        failure = await execute(
            client, 'return await call_tool("alpha_fail", {})', raise_on_error=False
        )
        assert failure.is_error and "fixture deliberate error" in str(failure.content)
        counters = [
            (await execute(client, 'return await call_tool("alpha_counter", {})')).data
            for _ in range(3)
        ]
        assert [value["count"] for value in counters] == [1, 2, 3]
        assert len({value["pid"] for value in counters}) == 1
        seen: dict[str, list[str | None]] = {"first": [], "second": []}

        async def invoke(token: str) -> None:
            async def progress(progress: float, total: float | None, message: str | None) -> None:
                seen[token].append(message)

            result = await execute(
                client,
                f'return await call_tool("alpha_progress", {{"token":"{token}"}})',
                progress_handler=progress,
            )
            assert result.data == {"token": token}

        await asyncio.gather(invoke("first"), invoke("second"))
        assert seen == {"first": ["first", "first"], "second": ["second", "second"]}
        assert (await client.read_resource("fixture://alpha/value"))[0].text == "fixture resource"
        assert (await client.get_prompt("alpha_greeting", {"name": "Ada"})).messages[
            0
        ].content.text == "Hello Ada"
    log = tmp_path / "runtime" / "logs" / "onetool.log"
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert all(len(json.dumps(record).encode()) <= 8192 for record in records)
    for text in (log.read_text(), stderr.read_text()):
        assert not any('"a":2' in line or "saved = 123" in line for line in text.splitlines())
    calls = [
        record
        for record in records
        if record["event"] == "tool_completed" and record["tool"] == "progress"
    ]
    assert len(calls) == 2 and len({record["request_id"] for record in calls}) == 2


async def test_availability(tmp_path: Path) -> None:
    async with connected(
        tmp_path,
        {
            "servers": {
                "alpha": stdio(),
                "down": {"command": "/does-not-exist-onetool-fixture"},
            }
        },
    ) as (client, _, _):
        result = await execute(client, 'return await call_tool("alpha_add", {"a":2,"b":3})')
        assert result.data == {"value": 5}
        failure = await execute(
            client, 'return await call_tool("down_add", {})', raise_on_error=False
        )
        assert failure.is_error and "down" in str(failure.content)
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        down = status["servers"]["down"]
        # Status alone diagnoses it: what failed, and the action that recovers it.
        assert down["state"] == "error" and down["failure"]["category"] == "unavailable"
        assert "enable" in down["failure"]["next_action"]
        assert status["servers"]["alpha"]["state"] == "ready"


async def test_loopback_http_upstream(tmp_path: Path) -> None:
    """Headers from variables, masked in the log, and one upstream session across
    requests on either protocol era (FastMCP stand-in)."""
    events = tmp_path / "remote.jsonl"
    async with http_fixture("--transport", "http", "--events", str(events)) as port:
        servers = {
            "remote": {
                "url": f"http://127.0.0.1:{port}/mcp",
                "headers": {"X-Fixture-Token": "${HTTP_TOKEN}"},
            }
        }
        plain_secrets(tmp_path, HTTP_TOKEN="owned-header-secret")
        async with connected(tmp_path, {"servers": servers}) as (client, _, stderr):
            for _ in range(3):
                assert (await execute(client, "return await remote.add(a=4, b=5)")).data == {
                    "value": 9
                }
            # The header arrived; a secrets-file value is kept out of every result.
            header = await execute(client, 'return await call_tool("remote_header", {})')
            assert header.content[-1].text == "[redacted]"
        assert "owned-header-secret" not in stderr.read_text()
    handshakes = [line for line in events.read_text().splitlines() if "handshake" in line]
    assert len(handshakes) == 1


async def test_each_server_is_listed_once_and_kept(tmp_path: Path) -> None:
    events = tmp_path / "beta.jsonl"
    beta = stdio(events)
    beta["args"] += ["--catalog-delay", "0.05"]
    async with connected(tmp_path, {"servers": {"alpha": stdio(), "beta": beta}}) as (client, _, _):
        # The never-taken branch names beta, so this execution's catalog includes it.
        code = (
            "if False:\n    await beta.counter()\nvalues = []\nfor x in [1,2,3]:\n"
            '    item = await call_tool("alpha_counter", {})\n'
            '    values.append(item["count"])\nreturn {"values":values}'
        )
        for expected, lists in [([1, 2, 3], 1), ([4, 5, 6], 1)]:
            result = await client.session.send_request(
                mt.CallToolRequest(
                    params=mt.CallToolRequestParams(name="execute", arguments={"code": code})
                ),
                mt.CallToolResult,
            )
            # Each call names no session, so each runs in a new one and says so first.
            assert json.loads(result.content[-1].text) == {"values": expected}
            observed = [json.loads(line)["event"] for line in events.read_text().splitlines()]
            assert observed.count("list-tools") == lists


async def test_native_call_rejects_namespaced_collision(tmp_path: Path) -> None:
    parent_events = tmp_path / "parent.jsonl"
    async with connected(
        tmp_path, {"servers": {"alpha": stdio(parent_events), "alpha_beta": stdio()}}
    ) as (client, _, _):
        result = await client.session.send_request(
            mt.CallToolRequest(
                params=mt.CallToolRequestParams(name="alpha_beta_add", arguments={"a": 2, "b": 3})
            ),
            mt.CallToolResult,
        )
        assert result.is_error
        text = str(result.content)
        assert "collision" in text.lower() and "alpha/beta_add" in text and "alpha_beta/add" in text


async def test_upstream_notifications_reach_the_client_on_every_request(tmp_path: Path) -> None:
    """Upstream logs and tools/list_changed are forwarded on every request, on both eras.

    With FastMCP's per-connection client, a 2026-07-28 front connection got a new upstream
    session per request and lost these after the first; one persistent session keeps them.
    """
    from fastmcp.client.messages import MessageHandler

    seen = {"log": 0, "changed": 0}

    class Handler(MessageHandler):
        async def on_tool_list_changed(self, message: mt.ToolListChangedNotification) -> None:
            seen["changed"] += 1

    async def on_log(message: Any) -> None:
        seen["log"] += 1

    config = tmp_path / "config.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}))
    transport = StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config)],
        log_file=tmp_path / "stderr.log",
    )
    try:
        async with Client(
            transport, timeout=20, mode=MODE, message_handler=Handler(), log_handler=on_log
        ) as client:
            for request in range(1, 3):
                await client.call_tool("alpha_notify", {})

                async def delivered(count: int = request) -> bool:
                    return seen == {"log": count, "changed": count}

                await eventually(delivered)
    finally:
        await transport.close()


async def test_execute_lists_only_the_servers_its_code_names(tmp_path: Path) -> None:
    alpha_events, beta_events = tmp_path / "alpha.jsonl", tmp_path / "beta.jsonl"
    servers = {"alpha": stdio(alpha_events), "beta": stdio(beta_events)}
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        await execute(client, "a = await alpha.add(a=1, b=2)\nreturn await beta.add(a=1, b=2)")

        def listings(path: Path) -> int:
            return sum("list-tools" in line for line in path.read_text().splitlines())

        beta_before = listings(beta_events)
        for _ in range(3):
            assert (await execute(client, "return await alpha.add(a=1, b=2)")).data == {"value": 3}
        assert listings(beta_events) == beta_before, "alpha-only code must not list beta"
        alpha_before = listings(alpha_events)
        computed = 'name = "beta" + "_add"\nreturn await call_tool(name, {"a": 1, "b": 2})'
        assert (await execute(client, computed)).data == {"value": 3}
        assert listings(alpha_events) == alpha_before, "a kept list is not read again"


async def test_code_mode_tools_list_is_unchanged(tmp_path: Path) -> None:
    """With every server in code mode, the client sees exactly OneTool's own tools."""
    data = {"servers": {"alpha": stdio(description="Fixture")}}
    async with connected(tmp_path, data) as (client, _, _):
        result = await client.session.list_tools()
    listed = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in result.tools]
    pinned = json.loads((FIXTURE.parent / "tools_list_code_mode.json").read_text())
    assert json.dumps(listed, sort_keys=True) == json.dumps(pinned, sort_keys=True)


async def test_status_imports_and_failures_are_lazy_and_cached(tmp_path: Path) -> None:
    events = tmp_path / "upstream.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events, enabled=False)}}) as (
        client,
        _,
        _,
    ):

        async def status(check: str):
            result = await client.session.send_request(
                mt.CallToolRequest(
                    params=mt.CallToolRequestParams(
                        name="onetool_get_status",
                        arguments={"check": check, "detail": "full"},
                    )
                ),
                mt.CallToolResult,
            )
            return result.structured_content

        first = await status("json")
        missing = await status("uuid")
        again = await status("json")
        assert first["sandbox"]["imports"] == again["sandbox"]["imports"] == {"json": True}
        assert missing["sandbox"]["imports"] == {"uuid": False}
        assert not events.exists()
        assert first["config"]["sources"] and first["sandbox"]["limits"]["max_tool_calls"] == 100
        unavailable = await execute(
            client, 'return await call_tool("alpha_add", {})', raise_on_error=False
        )
        assert unavailable.meta["onetool"]["category"] == "unavailable"
        bad_config = await execute(client, "return undefined_name", raise_on_error=False)
        assert bad_config.meta["onetool"]["category"] == "config"
        assert all(result.meta["onetool"]["next_action"] for result in [unavailable, bad_config])
        assert not events.exists()


async def test_sandbox_limit_has_distinct_recovery(tmp_path: Path) -> None:
    async with connected(
        tmp_path,
        {
            "servers": {"alpha": stdio()},
            "execution": {"max_tool_calls": 1},
        },
    ) as (client, _, _):
        result = await execute(
            client,
            "await alpha.add(a=1,b=2)\nreturn await alpha.add(a=2,b=3)",
            raise_on_error=False,
        )
        assert result.is_error and result.meta["onetool"]["category"] == "sandbox_limit"
        assert "Reduce" in result.meta["onetool"]["next_action"]


def test_each_unknown_outcome_is_logged_counted_and_never_replayed() -> None:
    import logging
    from types import SimpleNamespace

    from fastmcp.server.middleware import MiddlewareContext

    from onetool.backend import OUTCOMES, BackendCalls, Outcome

    events: list[logging.LogRecord] = []
    logger = logging.getLogger("test.outcomes")
    logger.addHandler(handler := logging.Handler())
    handler.emit = events.append  # type: ignore[method-assign]
    counted: list[tuple[Any, ...]] = []
    usage = SimpleNamespace(call=lambda *a: counted.append(a))
    gateway = SimpleNamespace(logger=logger, usage=usage)
    backend = SimpleNamespace(name="alpha", gateway=gateway, renamed={})
    calls = BackendCalls(backend)  # type: ignore[arg-type]
    context = MiddlewareContext(message=mt.CallToolRequestParams(name="add", arguments={}))
    expected = {
        "deadline": ("alpha/add: timeout;", "timeout", "timeout"),
        "timeout": ("alpha/add: timeout;", "outcome_unknown", "timeout"),
        "connection_lost": ("alpha/add: connection_lost;", "outcome_unknown", "connection_lost"),
        "drained": ("alpha:", "outcome_unknown", None),
        "cancelled": ("alpha:", "outcome_unknown", None),
    }
    assert set(OUTCOMES) == set(expected)
    other = Outcome("tool_interrupted", "RuntimeError", "interrupted", "interrupted (RuntimeError)")
    for cause, outcome in [*OUTCOMES.items(), ("other", other)]:
        events.clear()
        counted.clear()
        error = calls.settle(outcome, context, 0.0, {"server": "alpha", "tool": "add"})
        where, category, kind = expected.get(
            cause, ("alpha/add: interrupted (RuntimeError);", "outcome_unknown", "interrupted")
        )
        assert str(error) == f"{where} dispatched outcome unknown. Do not replay."
        assert error.category == category
        assert [record.getMessage() for record in events] == [outcome.event]
        assert events[0].outcome == "unknown"
        assert [call[3:5] for call in counted] == ([("unknown", kind)] if kind else [])


def test_instance_expiry_survives_a_failure_and_runs_again() -> None:
    """One failing round is logged and the loop goes on: idle instances still close."""
    from types import SimpleNamespace

    from onetool.gateway import Gateway

    rounds: list[str] = []

    async def expire(idle: float) -> None:
        rounds.append("backend")
        if len(rounds) == 1:
            raise OSError("one bad round")

    async def sessions(idle: float) -> None:
        rounds.append("sessions")

    model = SimpleNamespace(
        shared=SimpleNamespace(instance_idle_seconds=0.02),
        session=SimpleNamespace(idle_seconds=60),
    )
    fake = SimpleNamespace(
        config=SimpleNamespace(model=model),
        backends={"alpha": SimpleNamespace(expire=expire)},
        sandbox=SimpleNamespace(expire=sessions),
        logger=logging.getLogger("test.expiry"),
    )

    async def scenario() -> None:
        loop = asyncio.create_task(Gateway.expire_instances(fake))  # type: ignore[arg-type]
        await eventually(lambda: asyncio.sleep(0, rounds.count("sessions") >= 2))
        loop.cancel()

    asyncio.run(scenario())
    assert rounds[:2] == ["backend", "backend"]


async def test_an_unread_server_is_read_by_search_and_a_disabled_one_enabled(
    tmp_path: Path,
) -> None:
    servers = {"alpha": stdio(), "beta": stdio(enabled=False)}
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        alpha = (await client.call_tool("help", {"query": "alpha"})).structured_content
        beta = (await client.call_tool("help", {"query": "beta"})).structured_content
    assert alpha["next_action"] == "tools not read yet; search, or a call to the server, reads them"
    assert beta["next_action"] == 'onetool_manage_servers(action="enable", name="beta")'
