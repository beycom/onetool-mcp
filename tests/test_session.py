"""One runtime Monty pool and persistent Python sessions by name, through a real MCP client."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic_monty import AsyncMonty, MontyRuntimeError
from test_gateway import connected, eventually, execute, gone, stdio

from onetool.session import PythonSession, hold


def monty_workers(gateway_pid: int) -> list[int]:
    """Live `monty` worker processes that are children of the gateway."""
    if sys.platform == "win32":
        pytest.skip("process tree inspection uses ps")
    listed = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, text=True, check=True
    )
    workers = []
    for line in listed.stdout.splitlines():
        pid, ppid, command = line.split(None, 2)
        if int(ppid) == gateway_pid and Path(command).name.startswith("monty"):
            workers.append(int(pid))
    return workers


async def test_names_persist_and_every_discard_is_reported(tmp_path: Path) -> None:
    config = {
        "servers": {"alpha": stdio()},
        "execution": {"timeout_seconds": 2},
        "session": {"max_memory_bytes": 5_000_000},
    }
    async with connected(tmp_path, config) as (client, path, _):
        await execute(client, "x = 41")
        assert (await execute(client, 'return {"v": x + 1}')).data == {"v": 42}
        await execute(client, "def double(v):\n    return v * 2")
        assert (await execute(client, 'return {"v": double(21)}')).data == {"v": 42}
        # A syntax error runs nothing, so the session and its names are kept.
        assert (await execute(client, "return (", raise_on_error=False)).is_error
        kept = await execute(client, 'return {"v": x + 1}')
        assert kept.data == {"v": 42} and "reset" not in str(kept.content)

        reset = await execute(client, "return 1", reset=True)
        assert "reset was requested" in str(reset.content)
        missing = await execute(client, "return x", raise_on_error=False)
        assert missing.is_error and "NameError" in str(missing.content)

        await execute(client, "y = 1")
        limited = await execute(client, "while True:\n    pass", raise_on_error=False)
        assert limited.is_error
        after = await execute(client, 'return {"v": 2}')
        assert "cancelled or timed out" in str(after.content)
        assert after.content[-1].text == '{"v":2}'

        await execute(client, "y = 1")
        grown = "a = []\nwhile True:\n    a.append('x' * 100000)"
        assert (await execute(client, grown, raise_on_error=False)).is_error
        after = await execute(client, 'return {"v": 3}')
        assert "time or memory limit" in str(after.content) and after.content[-1].text == '{"v":3}'

        await execute(client, "z = 1")
        await client.call_tool("onetool_reload", {})
        reloaded = await execute(client, "return 3")
        assert "the config was reloaded" in str(reloaded.content)

        await execute(client, "w = 1")
        await client.call_tool("onetool_manage_servers", {"action": "restart", "name": "alpha"})
        restarted = await execute(client, "return w + 3")
        assert restarted.content[-1].text == "4" and "reset" not in str(restarted.content)
        everything = await client.call_tool("onetool_manage_servers", {"action": "restart"})
        assert set(everything.data["servers"]) == {"alpha"}
        assert (await execute(client, "return w")).content[-1].text == "1"

        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["sandbox"][
            "session"
        ]
        assert status == {"enabled": True, "live": 1, "running": 0, "max_sessions": 16}
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "reset" in tools["execute"].input_schema["properties"]


async def test_concurrent_executions_queue_and_share_names(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=1)")  # Connect first.
        first = asyncio.create_task(
            execute(client, "shared = 7\nreturn await alpha.delay(seconds=0.5)")
        )

        async def waiting() -> bool:  # The first execution holds the session meanwhile.
            return "delay-start" in events.read_text()

        await eventually(waiting)
        second = await execute(client, 'return {"v": shared * 6}')
        await first
        assert second.data == {"v": 42}


async def test_disabled_session_keeps_each_execution_fresh(tmp_path: Path) -> None:
    data = {"servers": {}, "session": {"enabled": False}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(client, "x = 41")
        missing = await execute(client, "return x + 1", raise_on_error=False)
        assert missing.is_error and "NameError" in str(missing.content)
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "reset" not in tools["execute"].input_schema["properties"]


async def test_pool_is_reused_replaced_and_cleaned_up(tmp_path: Path) -> None:
    data = {"servers": {}, "session": {"enabled": False}}
    async with connected(tmp_path, data) as (client, _, _):
        pid = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["runtime"][
            "pid"
        ]
        await execute(client, "return 1")
        before = monty_workers(pid)
        for value in range(5):
            assert (await execute(client, f'return {{"v": {value}}}')).data == {"v": value}
        assert monty_workers(pid) == before, "a warm execute must not start a new worker"
        os.kill(before[0], 9)
        # The pool reaps the killed worker when it next serves an execution.
        assert (await execute(client, 'return {"v": 6}')).data == {"v": 6}
        assert gone(before[0])
        await client.call_tool("onetool_reload", {})

        async def one_worker() -> bool:
            return len(monty_workers(pid)) == 1

        await eventually(one_worker)
        workers = monty_workers(pid)

    async def all_gone() -> bool:
        return all(gone(worker) for worker in workers)

    await eventually(all_gone)
    assert gone(pid)


def test_session_settings_are_validated(tmp_path: Path) -> None:
    from onetool.config import ConfigError, load_config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"version": 4, "servers": {}, "session": {"max_host_calls": 0}}))
    with pytest.raises(ConfigError, match="session.max_host_calls"):
        load_config(path)


async def test_later_executions_reach_new_and_slow_tools(tmp_path: Path) -> None:
    """A persistent session keeps the first namespace object; calls must still dispatch."""
    async with connected(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=1)")
        slow = await execute(client, "return await alpha.delay(seconds=0.3)")
        assert "completed" in str(slow.content)
        await execute(client, "return await alpha.change_catalog(enabled=True)")
        await client.call_tool("onetool_manage_servers", {"action": "refresh", "name": "alpha"})
        assert "dynamic" in str((await execute(client, "return await alpha.dynamic()")).content)
        saved = await execute(client, 'return await results.write({"k": 1})')
        read = await execute(client, f'return await results.query("{saved.data["handle"]}", "k")')
        assert read.data["value"] == 1
        handle = saved.data["handle"]
        outline = await execute(client, f'return await results.outline("{handle}")')
        assert outline.data["sections"]
        described = await execute(client, f'return await results.describe("{handle}")')
        assert described.data["format"] == "json"


async def test_kept_helpers_reach_servers_the_current_code_does_not_name(tmp_path: Path) -> None:
    events = tmp_path / "beta.jsonl"
    servers = {"alpha": stdio(), "beta": stdio(events), "gamma": stdio()}
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        await execute(client, "async def rd(a):\n    return await alpha.add(a=a, b=1)")
        await execute(
            client, "async def ct(a):\n    return await call_tool('alpha_add', {'a': a, 'b': 1})"
        )
        await execute(client, "async def dead():\n    return await gamma.add(a=1, b=1)")
        assert (await execute(client, "return await rd(1)")).data == {"value": 2}
        assert (await execute(client, "return await ct(2)")).data == {"value": 3}
        # Code that names only beta is scoped to beta, and its helpers still reach alpha.
        both = "b = await beta.add(a=1, b=1)\nreturn [b, await rd(3), await ct(4)]"
        result = await execute(client, both)
        assert json.loads(result.content[0].text) == [{"value": 2}, {"value": 4}, {"value": 5}]
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "gamma"})
        dead = await execute(client, "return await dead()", raise_on_error=False)
        assert dead.is_error and "disabled" in str(dead.content)
        assert "has no attribute" not in str(dead.content)


async def test_host_call_cap_discards_the_session(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "session": {"max_host_calls": 6}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(client, "kept = 1")
        # An undefined name is looked up on the host each time, even inside try/except.
        burn = "for i in range(20):\n    try:\n        nope.x\n    except Exception:\n        pass"
        capped = await execute(client, burn, raise_on_error=False)
        assert capped.is_error and "even inside try/except" in str(capped.content)
        after = await execute(client, "return (await alpha.add(a=1, b=2))['value']")
        assert "it reached session.max_host_calls" in str(after.content)
        assert after.content[-1].text == "3"
        gone_name = await execute(client, "return kept", raise_on_error=False)
        assert gone_name.is_error and "NameError" in str(gone_name.content)


def test_python_session_discard_rules() -> None:
    """A Python error keeps the session; a time limit, a cancellation or idle time drops it,
    and the next execution is told why, once."""

    async def scenario() -> None:
        async with AsyncMonty(min_processes=1) as pool:

            async def opener(_: PythonSession) -> Any:
                limits = {"max_feed_duration_secs": 0.5, "max_memory": 100_000_000}
                return await hold(pool.checkout(limits=limits, script_name="submitted.py"))

            session = PythonSession(logging.getLogger("test.session"), opener, "t")
            printed: list[str] = []

            def capture(stream: str, text: str) -> None:
                printed.append(text)

            async def feed(code: str, idle: float = 60) -> object:
                return await session.feed(
                    idle, lambda handle: handle.feed_run(code), capture, set(), set()
                )

            await feed("x = 1")
            assert printed == ["[Python session t created.]\n"]
            printed.clear()
            with pytest.raises(MontyRuntimeError):
                await feed("raise ValueError('kept')")
            assert await feed("x") == 1 and session.active and not printed
            with pytest.raises(MontyRuntimeError):
                await feed("while True:\n    pass")
            assert not session.active
            with pytest.raises(MontyRuntimeError):
                await feed("x")  # The names went with the session.
            assert printed == [
                "[Python session t reset: an execution hit a time or memory limit. "
                "Earlier names are gone.]\n"
            ]
            task = asyncio.create_task(feed("y = 2\nwhile True:\n    pass"))
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert session.notice == "an execution was cancelled or timed out"

            async def broken(_: object) -> object:
                raise RuntimeError("not Monty's")

            with pytest.raises(RuntimeError):
                await session.feed(60, broken, capture, set(), set())
            assert session.notice == "an execution failed with RuntimeError"
            await feed("z = 3")
            await asyncio.sleep(0.05)
            with pytest.raises(MontyRuntimeError):
                await feed("z", idle=0.01)  # Idle past the limit: a fresh session.
            assert "idle for more than 0.01 seconds" in printed[-1]
            assert session.active
            await session.discard(None)
            assert not session.active and session.started is None and session.used is None

    asyncio.run(scenario())


async def named(client: Any, code: str, session: str, **kwargs: Any) -> Any:
    return await client.call_tool("execute", {"code": code, "session": session}, **kwargs)


async def test_named_sessions_share_names_by_name_and_report_once(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        await execute(client, "x = 'own'")
        created = await named(client, "x = 'w1'\nreturn 1", "w1")
        assert created.content[0].text.startswith("[Python session w1 created.]")
        again = await named(client, "return x", "w1")
        assert again.content[-1].text == "w1" and "created" not in str(again.content)
        assert (await execute(client, "return x")).content[-1].text == "own"

        # Reset discards only the session the call runs in, and says so once.
        reset = await client.call_tool(
            "execute", {"code": "return 2", "session": "w1", "reset": True}
        )
        assert "[Python session w1 reset: reset was requested." in str(reset.content)
        assert (await named(client, "return 3", "w1")).content[-1].text == "3"
        assert (await execute(client, "return x")).content[-1].text == "own"

        for bad in ("default", "two words", "x" * 33, ""):
            refused = await named(client, "x = 'changed'", bad, raise_on_error=False)
            assert refused.is_error and "session must be" in str(refused.content)
        assert (await execute(client, "return x")).content[-1].text == "own"

        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["sandbox"][
            "session"
        ]
        # Counts only: a session's name is the only way in, so status never shows one.
        assert status == {"enabled": True, "live": 2, "running": 0, "max_sessions": 16}
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "session" in tools["execute"].input_schema["properties"]


async def test_max_sessions_replaces_the_least_recently_used_idle_session(
    tmp_path: Path,
) -> None:
    data = {"servers": {"alpha": stdio()}, "session": {"max_sessions": 2}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(client, "v = 'own'")
        await named(client, "v = 'a'", "a")
        await execute(client, "return v")  # The caller's session is now the newer one.
        await named(client, "v = 'b'", "b")  # Replaces "a", the least recently used.
        assert (await execute(client, "return v")).content[-1].text == "own"
        replaced = await named(client, "return 1", "a", raise_on_error=False)
        assert "[Python session a reset: it was replaced; session.max_sessions is 2." in str(
            replaced.content
        )
        pid = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["runtime"][
            "pid"
        ]
        assert len(monty_workers(pid)) <= 3  # Two sessions and one spare.

        # Every live session running: a new one fails, naming the cap, and nothing runs.
        await execute(client, "await alpha.delay(seconds=0)")  # Connect alpha first.
        busy_own = asyncio.create_task(execute(client, "await alpha.delay(seconds=2)"))
        busy_a = asyncio.create_task(named(client, "await alpha.delay(seconds=2)", "a"))
        await asyncio.sleep(0.5)
        full = await named(client, "v = 'c'", "c", raise_on_error=False)
        assert full.is_error and "session.max_sessions is 2" in str(full.content)
        await asyncio.gather(busy_own, busy_a)
        created = await named(client, "return 4", "c")
        assert created.content[0].text.startswith("[Python session c created.]")


async def test_replaced_named_sessions_are_forgotten_past_a_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named session replaced at max_sessions keeps only its notice, and only the newest
    NOTICES of those are kept: a shell agent may use many names once each."""
    from fastmcp import Client

    from onetool import sandbox
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    monkeypatch.setattr(sandbox, "NOTICES", 2)
    config = tmp_path / "onetool.yaml"
    data = {"version": 4, "servers": {}, "session": {"max_sessions": 1}}
    config.write_text(yaml.safe_dump(data))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, timeout=20) as client:
            for index in range(6):
                await named(client, "v = 1", f"s{index}")
            noted = [name for name, s in gateway.sandbox.sessions.items() if s.notice]
            # Each new session forgets all but the newest NOTICES first; s5 then replaced s4.
            assert noted == ["s2", "s3", "s4"]
            # The newest replaced session still reports why.
            replaced = await named(client, "return 1", "s4")
            assert "[Python session s4 reset: it was replaced" in str(replaced.content)


ISSUED = re.compile(
    r'^\[Python session (s-[0-9a-f]{6}) created; pass session="\1" to keep these names\.\]\n$'
)


async def unnamed(client: Any, code: str, **kwargs: Any) -> tuple[str, Any]:
    """A call that names no session: the issued name from its first line, and the result."""
    result = await client.call_tool("execute", {"code": code}, **kwargs)
    issued = ISSUED.match(result.content[0].text)
    assert issued, result.content
    return issued[1], result


async def test_callers_that_name_no_session_never_share_names(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "execution": {"timeout_seconds": 2}}
    async with connected(tmp_path, data) as (client, _, _):
        # Two callers on one connection, as an agent and its subagent are.
        parent, first = await unnamed(client, "x = 'parent'\nreturn 1")
        assert len(first.content[0].text.encode()) == 80  # One short line, once.
        child, _ = await unnamed(client, "x = 'child'\nreturn 2")
        assert parent != child
        assert (await named(client, "return x", parent)).content[-1].text == "parent"
        assert (await named(client, "return x", child)).content[-1].text == "child"
        _, fresh = await unnamed(client, "return x", raise_on_error=False)
        assert fresh.is_error and "NameError" in str(fresh.content)

        # The issued name is the way in: passing it again reaches the same names.
        again = await named(client, "return x", parent)
        assert again.content[-1].text == "parent" and "created" not in str(again.content)

        # A reset without a session has nothing to reset: the call runs in a new session.
        reset = await client.call_tool("execute", {"code": "return 3", "reset": True})
        assert ISSUED.match(reset.content[0].text) and "reset" not in str(reset.content)

        # A reset, limit or timeout in one session leaves the others' names.
        await named(client, "return 1", child, raise_on_error=False)
        await client.call_tool("execute", {"code": "return 4", "session": child, "reset": True})
        assert (await named(client, "return x", parent)).content[-1].text == "parent"
        await named(client, "while True:\n    pass", child, raise_on_error=False)
        assert (await named(client, "return x", parent)).content[-1].text == "parent"

        # An unknown or expired name gets a new session that says so, never another's.
        unknown = await named(client, "return x", "s-000000", raise_on_error=False)
        assert unknown.content[0].text == "[Python session s-000000 created.]\n"
        assert unknown.is_error and "NameError" in str(unknown.content)


def test_a_session_whose_first_call_is_still_checked_is_kept(tmp_path: Path) -> None:
    """Each new session forgets sessions holding no worker; one an execute call is still
    checking holds none yet, and is kept."""
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "onetool.yaml"
    config.write_text(yaml.safe_dump({"version": 4, "servers": {}}))
    with build_gateway(load_for_serve(config)) as gateway:
        sandbox = gateway.sandbox
        first = sandbox.issue()
        with sandbox.using(first):
            sandbox.issue()  # A parallel caller's new session.
            assert sandbox.sessions[first].issued
        sandbox.issue()
        assert first not in sandbox.sessions, "forgotten once no call holds it"


async def test_a_slow_session_never_delays_another(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        slow_name, _ = await unnamed(client, "await alpha.delay(seconds=0)")

        def started() -> int:
            lines = events.read_text().splitlines()
            return sum(json.loads(line)["event"] == "delay-start" for line in lines)

        slow = asyncio.create_task(named(client, "await alpha.delay(seconds=5)", slow_name))
        await eventually(lambda: asyncio.sleep(0, started() == 2))
        _, quick = await unnamed(client, "return 2")
        assert quick.content[-1].text == "2" and not slow.done()
        await slow


async def test_single_use_sessions_are_replaced_before_a_kept_one(tmp_path: Path) -> None:
    data = {"servers": {}, "session": {"max_sessions": 3}}
    async with connected(tmp_path, data) as (client, _, _):
        kept, _ = await unnamed(client, "v = 'kept'")
        await named(client, "v = v + '!'", kept)  # Used again: no longer single-use.
        # Twenty single calls leave `kept` the least recently used, yet it stays.
        for index in range(20):
            await unnamed(client, f"return {index}")
        assert (await named(client, "return v", kept)).content[-1].text == "kept!"
