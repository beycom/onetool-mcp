"""V17–V24: owned lifecycle, result recovery, deadlines and auth boundaries."""

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

import yaml
from support import connected, eventually, execute, gone, local, rewrite, stdio


async def test_reload_restart_and_catalog_change(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {"alpha": stdio(), "beta": stdio()}}) as (
        client,
        config,
        _,
    ):
        a = (await execute(client, 'return await call_tool("alpha_counter", {})')).data
        b = (await execute(client, 'return await call_tool("beta_counter", {})')).data
        await client.call_tool("onetool_manage_servers", {"action": "restart", "name": "alpha"})
        a2 = (await execute(client, 'return await call_tool("alpha_counter", {})')).data
        b2 = (await execute(client, 'return await call_tool("beta_counter", {})')).data
        assert a2["count"] == 1 and a2["pid"] != a["pid"]
        assert b2["count"] == 2 and b2["pid"] == b["pid"]
        original = config.read_text()
        for candidate in [
            "version: 3\nservers: {}\n",
            original + "execution: {timeout_seconds: 1}\n",
        ]:
            config.write_text(candidate)
            failure = await client.call_tool("onetool_reload", {}, raise_on_error=False)
            assert failure.is_error
            assert (await execute(client, 'return await call_tool("beta_counter", {})')).data[
                "pid"
            ] == b["pid"]
        rewrite(config, {"servers": {"alpha": stdio()}})
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["revision"] == 2 and "state" in reload.data["message"].lower()
        # After a reload the reply carries the reset notice, so the value is text only.
        a3 = json.loads(
            (await execute(client, 'return await call_tool("alpha_counter", {})')).content[-1].text
        )
        assert a3["count"] == 1 and a3["pid"] != a2["pid"]
        await execute(
            client,
            'return await call_tool("alpha_change_catalog", {"enabled":true})'.replace(
                "true", "True"
            ),
        )
        # The fixture adds the tool without announcing it, so the kept list needs a refresh.
        assert "alpha_dynamic" not in str(
            (await client.call_tool("search", {"query": "dynamic"})).content
        )
        refreshed = await client.call_tool(
            "onetool_manage_servers", {"action": "refresh", "name": "alpha"}
        )
        assert refreshed.data["added"] == ["alpha_dynamic"]
        assert "alpha_dynamic" in str(
            (await client.call_tool("search", {"query": "dynamic"})).content
        )
        dynamic = await execute(client, 'return await call_tool("alpha_dynamic", {})')
        assert "dynamic" in str(dynamic.content)
        await execute(client, 'return await call_tool("alpha_change_catalog", {"enabled":False})')
        await client.call_tool("onetool_manage_servers", {"action": "refresh"})
        assert "alpha_dynamic" not in str(
            (await client.call_tool("search", {"query": "dynamic"})).content
        )
        failure = await execute(
            client, 'return await call_tool("alpha_dynamic", {})', raise_on_error=False
        )
        assert failure.is_error


async def test_large_result_and_error_are_retained_once(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    paths = []
    async with connected(
        tmp_path, {"servers": {"alpha": stdio(events)}, "execution": {"max_output_bytes": 2048}}
    ) as (client, _, _):
        for error in [False, True]:
            result = await execute(
                client,
                f'return await call_tool("alpha_append_result", {{"size":4000,"error":{error}}})',
                raise_on_error=False,
            )
            assert result.is_error == error
            receipt = result.structured_content
            assert receipt and "repeat" in receipt["message"]
            path = Path(receipt["path"])
            paths.append(path)
            raw = path.read_bytes()
            assert len(raw) == receipt["size"]
            assert hashlib.sha256(raw).hexdigest() == receipt["sha256"]
            if sys.platform != "win32":  # Windows protects these by ACL, not mode bits.
                assert path.stat().st_mode & 0o777 == 0o600
                assert path.parent.stat().st_mode & 0o777 == 0o700
            assert len(result.content[0].text.encode()) < 1024
            saved = json.loads(raw)
            assert saved["is_error"] == error
        recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
        assert recorded.count("append") == 2
    assert all(not path.exists() and not path.parent.exists() for path in paths)


async def test_execution_and_backend_deadlines_cancel_without_replay(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path,
        {
            "servers": {"alpha": stdio(events, timeout_seconds=1)},
            "execution": {"timeout_seconds": 0.6},
        },
    ) as (client, _, stderr):
        await client.call_tool("onetool_manage_servers", {"action": "enable", "name": "alpha"})
        start = time.monotonic()
        failed = await execute(client, "while True:\n    pass", raise_on_error=False)
        assert failed.is_error and time.monotonic() - start < 2
        # The time limit discarded the Python session. Rebuild it outside the timed call, so a
        # slow machine spends the next deadline on the upstream call and not on the rebuild.
        await execute(client, "return 1", raise_on_error=False)
        start = time.monotonic()
        failed = await execute(
            client, 'return await call_tool("alpha_delay", {"seconds":10})', raise_on_error=False
        )
        assert failed.is_error and time.monotonic() - start < 1.5
        assert "unknown" in str(failed.content).lower() and "replay" in str(failed.content).lower()
        assert failed.meta["onetool"]["category"] == "timeout"
        assert (await execute(client, "return 42")).content[-1].text == "42"
    recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert recorded.count("delay-start") == 1 and "delay-cancelled" in recorded
    assert "delay-complete" not in recorded
    assert "error_category=timeout" in stderr.read_text()


async def test_interrupted_side_effect_is_not_replayed(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        failed = await execute(
            client, 'return await call_tool("alpha_interrupt", {})', raise_on_error=False
        )
        assert failed.is_error and "unknown" in str(failed.content).lower()
        assert failed.meta["onetool"]["category"] == "outcome_unknown"
        assert "replay" in str(failed.content).lower()
        recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
        assert recorded.count("append-interrupt") == 1
        # Only this explicit later operation may reconnect.
        value = (await execute(client, 'return await call_tool("alpha_counter", {})')).data
        assert value["count"] == 1
        recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
        assert recorded.count("append-interrupt") == 1


async def test_environment_and_secret_errors(tmp_path: Path) -> None:
    secret = "owned-test-secret-9238"
    source = stdio(env={"ONETOOL_FIXTURE_SECRET": secret})
    source["args"] += ["--stderr-text", "unconfigured-startup-stderr-must-not-appear"]
    async with connected(
        tmp_path,
        {
            "servers": {
                "restricted": source,
                "inherited": stdio(inherit_env=True),
                "named": stdio(inherit_env=["ONETOOL_TEST_PARENT_SECRET", "ONETOOL_TEST_UNSET"]),
            },
            "logging": {"level": "DEBUG"},
        },
        env={"ONETOOL_TEST_PARENT_SECRET": "parent-sentinel", "ONETOOL_TEST_OTHER": "other"},
    ) as (client, _, stderr):
        names = {}
        for name, expected in [("restricted", False), ("inherited", True), ("named", True)]:
            result = await execute(client, f'return await call_tool("{name}_environment", {{}})')
            assert result.data["sentinel"] == expected
            names[name] = set(result.data["names"])
        # A list passes just the names that are set, beside the defaults and the server's env.
        assert names["named"] - names["restricted"] == {"ONETOOL_TEST_PARENT_SECRET"}
        assert names["restricted"] - names["named"] == {"ONETOOL_FIXTURE_SECRET"}
        # A value passed by name is masked like a secret value.
        named = await execute(
            client, 'return await named.add(a="parent-sentinel", b=1)', raise_on_error=False
        )
        assert named.is_error and "parent-sentinel" not in str(named.content)
        failure = await execute(
            client, 'return await call_tool("restricted_fail_secret", {})', raise_on_error=False
        )
        assert failure.is_error and secret not in str(failure)
        assert "redacted" in str(failure.content)
        await execute(
            client, 'return await call_tool("restricted_echo", {"value":"RESULT_PAYLOAD_SENTINEL"})'
        )
    text = stderr.read_text()
    assert all(
        token not in text
        for token in [
            secret,
            "parent-sentinel",
            "RESULT_PAYLOAD_SENTINEL",
            "unconfigured-startup-stderr-must-not-appear",
            "call_tool(",
        ]
    )


async def test_auth_storage_unavailable_does_not_break_healthy_server(tmp_path: Path) -> None:
    servers = {
        "alpha": stdio(),
        "auth": {
            "url": "http://127.0.0.1:1/mcp",
            "auth": {"type": "oauth", "scopes": ["read"]},
        },
    }
    async with connected(
        tmp_path,
        {"servers": servers},
        env={"PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"},
    ) as (client, _, _):
        assert (
            await execute(client, 'return await call_tool("alpha_add", {"a":2,"b":3})')
        ).data == {"value": 5}
        # Only code that names a server contacts it.
        await execute(client, 'return await call_tool("auth_any", {})', raise_on_error=False)
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["servers"]["auth"]["state"] == "error"
        error = status["servers"]["auth"]["last_error"]
        assert "storage unavailable" in error and "plaintext" in error


async def test_one_execution_deadline_covers_the_chain(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path,
        {
            "servers": {"alpha": stdio(events, timeout_seconds=2)},
            "execution": {"timeout_seconds": 1},
        },
    ) as (client, _, _):
        await client.call_tool("onetool_manage_servers", {"action": "enable", "name": "alpha"})
        start = time.monotonic()
        result = await execute(
            client,
            'await call_tool("alpha_delay", {"seconds":0.6})\n'
            'return await call_tool("alpha_delay", {"seconds":0.6})',
            raise_on_error=False,
        )
        assert result.is_error and time.monotonic() - start < 1.6
        assert "unknown" in str(result.content).lower()
    recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert recorded.count("delay-start") == 2
    assert recorded.count("delay-complete") == 1
    assert recorded.count("delay-cancelled") == 1


async def test_reload_drains_then_cancels_and_blocks_new_execution(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}, "execution": {"drain_seconds": 0.2}}
    async with connected(tmp_path, data) as (client, _, _):
        call = asyncio.create_task(
            execute(
                client,
                'return await call_tool("alpha_delay", {"seconds":30})',
                raise_on_error=False,
            )
        )
        for _ in range(100):
            if events.exists() and "delay-start" in events.read_text():
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("fixture call did not start")
        reload = asyncio.create_task(client.call_tool("onetool_reload", {}))
        await asyncio.sleep(0.1)
        blocked = await execute(client, "return 42", raise_on_error=False)
        assert blocked.is_error and "not dispatched" in str(blocked.content)
        await asyncio.wait_for(reload, 7)
        interrupted = await asyncio.wait_for(call, 2)
        assert interrupted.is_error and "unknown" in str(interrupted.content).lower()
        assert (await execute(client, "return 42")).content[-1].text == "42"
    recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert recorded.count("delay-start") == 1 and recorded.count("delay-cancelled") == 1


async def test_reload_gives_a_direct_proxy_call_its_drain_time(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events, mode="proxy")}, "execution": {"drain_seconds": 5}}
    async with local(tmp_path, data) as (client, _, _):
        call = asyncio.create_task(client.call_tool("alpha_delay", {"seconds": 0.5}))

        async def started() -> bool:
            return events.exists() and "delay-start" in events.read_text()

        await eventually(started)
        await client.call_tool("onetool_reload", {})
        assert not (await call).is_error
    assert "delay-complete" in events.read_text()


async def test_client_cancellation_has_no_result_and_next_request_works(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path, {"servers": {"alpha": stdio(events)}, "logging": {"level": "DEBUG"}}
    ) as (client, _, stderr):
        call = asyncio.create_task(
            execute(
                client,
                'return await call_tool("alpha_delay", {"seconds":30})',
                raise_on_error=False,
            )
        )
        for _ in range(100):
            if events.exists() and "delay-start" in events.read_text():
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("fixture call did not start")
        call.cancel()
        try:
            await call
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("client cancellation became a result")
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["last_failure"]["category"] == "cancelled"
        assert (await execute(client, "return 42")).content[-1].text == "42"
    recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert recorded.count("delay-cancelled") == 1 and "delay-complete" not in recorded
    assert "execution_cancelled" in stderr.read_text()


async def test_status_retains_redacted_error_text(tmp_path: Path) -> None:
    secret = "owned-missing-command-secret"
    async with connected(
        tmp_path,
        {
            "servers": {
                "down": {
                    "command": f"/missing/{secret}",
                    "env": {"TOKEN": secret},
                }
            }
        },
    ) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        error = status["servers"]["down"]["last_error"]
        assert "down:" in error and "No such file" in error
        assert secret not in error and "redacted" in error and len(error) <= 300


async def test_cancelled_admin_drain_reopens_execution(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    # Without a session, executions run side by side; with one they queue on it.
    data = {
        "servers": {"alpha": stdio(events)},
        "session": {"enabled": False},
        "execution": {"drain_seconds": 0.2},
    }
    async with connected(tmp_path, data) as (client, _, _):
        work = asyncio.create_task(
            execute(
                client,
                'return await call_tool("alpha_delay", {"seconds":30})',
                raise_on_error=False,
            )
        )
        for _ in range(100):
            if events.exists() and "delay-start" in events.read_text():
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("fixture did not start")
        for tool, arguments in [
            ("onetool_reload", {}),
            ("onetool_manage_servers", {"action": "restart", "name": "alpha"}),
        ]:
            admin = asyncio.create_task(client.call_tool(tool, arguments))
            await asyncio.sleep(0.1)
            admin.cancel()
            try:
                await admin
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("admin cancellation returned a result")
            assert (await execute(client, "return 42")).content[-1].text == "42"
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_session_controls_and_disk_restart(tmp_path: Path) -> None:
    events = tmp_path / "alpha-events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events), "beta": stdio()}}) as (
        client,
        config,
        _,
    ):
        first = (await execute(client, "return await alpha.counter()")).data
        beta = (await execute(client, "return await beta.counter()")).data
        original = config.read_text()
        disabled = await client.call_tool(
            "onetool_manage_servers", {"action": "disable", "name": "alpha"}
        )
        assert disabled.data["state"] == "disabled" and not disabled.data["session_enabled"]
        assert config.read_text() == original
        assert gone(first["pid"])
        assert "alpha_add" not in str((await client.call_tool("search", {"query": "add"})).content)
        assert (await execute(client, "return await beta.counter()")).data["pid"] == beta["pid"]
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "alpha"})
        enabled = await client.call_tool(
            "onetool_manage_servers", {"action": "enable", "name": "alpha"}
        )
        assert enabled.data["state"] == "ready" and enabled.data["tool_count"] > 0
        assert (await execute(client, "return await alpha.counter()")).data["count"] == 1
        data = yaml.safe_load(original)
        data["servers"]["alpha"]["env"] = {"NEW_CONFIG": "non-sensitive"}
        data["servers"]["beta"]["timeout_seconds"] = 12
        data["execution"] = {"timeout_seconds": 30}
        config.write_text(yaml.safe_dump(data))
        changed = await client.call_tool(
            "onetool_manage_servers", {"action": "restart", "name": "alpha"}
        )
        # The same rule as reload, by field.
        assert changed.data["pending_servers"] == ["beta"] and changed.data["restart_required"] == [
            "execution.timeout_seconds"
        ]
        # A reload applies logging.level, so it needs no process restart.
        del data["execution"]
        data["logging"] = {"level": "DEBUG"}
        config.write_text(yaml.safe_dump(data))
        changed = await client.call_tool(
            "onetool_manage_servers", {"action": "restart", "name": "alpha"}
        )
        assert changed.data["restart_required"] == []
        assert (await execute(client, "return await beta.counter()")).data["pid"] == beta["pid"]
        assert (await execute(client, "return await alpha.counter()")).data["pid"] != first["pid"]
        config.write_text("version: 3\nservers: {}\n")
        failure = await client.call_tool(
            "onetool_manage_servers", {"action": "restart", "name": "alpha"}, raise_on_error=False
        )
        assert failure.is_error
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "alpha"})
        config.write_text(original)
        await client.call_tool("onetool_reload", {})
        assert (await client.call_tool("help", {"query": "alpha"})).data["session_enabled"]
        unknown = await client.call_tool(
            "onetool_manage_servers", {"action": "enable", "name": "missing"}, raise_on_error=False
        )
        assert unknown.is_error and "alpha" in str(unknown.content)


async def test_disable_drains_only_target_and_preserves_unknown_outcome(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {
        "servers": {"alpha": stdio(events), "beta": stdio()},
        "execution": {"drain_seconds": 0.2},
    }
    async with connected(tmp_path, data) as (client, _, _):
        call = asyncio.create_task(
            execute(client, "return await alpha.append_wait(seconds=30)", raise_on_error=False)
        )
        for _ in range(100):
            if events.exists() and "append-wait" in events.read_text():
                break
            await asyncio.sleep(0.02)
        disable = asyncio.create_task(
            client.call_tool("onetool_manage_servers", {"action": "disable", "name": "alpha"})
        )
        await asyncio.sleep(0.05)
        assert (await execute(client, "return await beta.add(a=1,b=2)")).data == {"value": 3}
        await asyncio.wait_for(disable, 7)
        result = await asyncio.wait_for(call, 2)
        assert result.is_error and "unknown" in str(result.content).lower()
    assert (
        sum(json.loads(line)["event"] == "append-wait" for line in events.read_text().splitlines())
        == 1
    )


async def test_concurrent_controls_leave_consistent_state_and_no_processes(tmp_path: Path) -> None:
    events = tmp_path / "controls-events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events, enabled=False)}}) as (
        client,
        _,
        _,
    ):
        await asyncio.gather(
            *(
                client.call_tool("onetool_manage_servers", {"action": action, "name": "alpha"})
                for action in ["enable", "disable", "enable"]
            )
        )
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "alpha"})
        status = (await client.call_tool("help", {"query": "alpha"})).data
        assert status["state"] == "disabled" and not status["session_enabled"]
        assert "alpha_" not in str((await client.call_tool("search", {"query": "add"})).content)
    for pid in {json.loads(line)["pid"] for line in events.read_text().splitlines()}:
        assert gone(pid)


async def test_a_pending_sign_in_does_not_hold_up_a_reload(tmp_path: Path) -> None:
    """Connecting may wait minutes for a browser sign-in; reload goes on meanwhile and
    closes the backend it replaced, process included. A server that never answers
    initialize stands in for the sign-in."""
    marker = str(tmp_path)
    hang = {
        "command": sys.executable,
        "args": ["-c", "import time; time.sleep(60)", marker],
        "enabled": False,
    }

    async def running() -> bool:
        ps = await asyncio.create_subprocess_exec(
            "ps", "-axo", "command=", stdout=asyncio.subprocess.PIPE
        )
        return marker in (await ps.communicate())[0].decode()

    async def stopped() -> bool:
        return not await running()

    async with local(tmp_path, {"servers": {"slow": hang}}) as (client, _, _):
        control = {"action": "enable", "name": "slow"}
        enabling = asyncio.create_task(
            client.call_tool("onetool_manage_servers", control, raise_on_error=False)
        )
        await eventually(running)
        await asyncio.wait_for(client.call_tool("onetool_reload", {}), 5)
        await eventually(stopped)
        assert (await asyncio.wait_for(enabling, 5)).structured_content["state"] != "ready"


async def test_restarting_every_server_reports_one_removed_from_the_file(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio(), "beta": stdio()}}) as (
        client,
        config,
        _,
    ):
        data = yaml.safe_load(config.read_text())
        del data["servers"]["beta"]
        config.write_text(yaml.safe_dump(data))
        done = (await client.call_tool("onetool_manage_servers", {"action": "restart"})).data
        assert done["servers"]["alpha"]["state"] == "ready"
        assert "absent from disk config" in done["servers"]["beta"]["error"]
        # When nothing could be restarted, the call fails as one refusal.
        config.write_text("version: 3\nservers: {}\n")
        failure = await client.call_tool(
            "onetool_manage_servers", {"action": "restart"}, raise_on_error=False
        )
        assert failure.is_error


async def test_a_server_that_never_started_closes_quietly(tmp_path: Path) -> None:
    """Disable, restart and shutdown close a failed connection without raising (F40)."""
    servers = {
        "alpha": stdio(),
        "down": {"command": "/missing/owned-command"},
    }
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        for action in ["enable", "disable", "restart"]:
            await execute(client, "return await down.add(a=1, b=2)", raise_on_error=False)
            result = await client.call_tool(
                "onetool_manage_servers", {"action": action, "name": "down"}, raise_on_error=False
            )
            assert not result.is_error or "FileNotFoundError" not in str(result.content), action
        assert (await execute(client, "return await alpha.add(a=1, b=2)")).data == {"value": 3}


def test_backend_owns_its_state_transitions(tmp_path: Path) -> None:
    """disable, drain, enable, ready and the sign-in window, on one Backend, with no client."""
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "config.yaml"
    missing = {"command": str(tmp_path / "no-such-server")}
    servers = {"alpha": stdio(), "gone": missing}
    config.write_text(yaml.safe_dump({"version": 4, "servers": servers}))

    async def check() -> None:
        with build_gateway(load_for_serve(config)) as gateway:
            alpha = gateway.backends["alpha"]
            assert alpha.state == "lazy" and alpha.enabled
            alpha.ready(3)
            assert (alpha.state, alpha.tool_count, alpha.last_error) == ("ready", 3, None)
            alpha.ready()
            assert alpha.tool_count == 3, "a call leaves the tool count alone"
            with alpha.signing_in(login=True):
                assert alpha.allow_login
            try:
                with alpha.signing_in():
                    raise RuntimeError
            except RuntimeError:
                pass
            assert not alpha.allow_login, "the window closes even on failure"
            running = asyncio.create_task(asyncio.sleep(30))
            alpha.active[running] = None
            await alpha.disable(0.01)
            assert running.cancelled() and running in alpha.draining
            assert (alpha.state, alpha.enabled, alpha.accepting) == ("disabled", False, True)
            gone = gateway.backends["gone"]
            assert not await gone.enable()
            assert (gone.state, gone.enabled, gone.allow_login) == ("error", True, False)

    asyncio.run(check())


async def test_failure_category_comes_from_the_owning_server(tmp_path: Path) -> None:
    # `fix` is disabled, `fix_b` ready: a bad call to a `fix_b` tool is a config mistake.
    servers = {"fix": stdio(enabled=False), "fix_b": stdio()}
    async with local(tmp_path, {"servers": servers}) as (client, _, _):

        async def category(code: str) -> str:
            result = await execute(client, code, raise_on_error=False)
            assert result.is_error
            return str(result.meta["onetool"]["category"])

        python = 'arguments = {"a": "x"}\nreturn await call_tool("fix_b_add", arguments)'
        preflight = "return await fix_b.add(zzz=1)"
        assert await category(python) == "config"
        assert await category(preflight) == "config"
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "fix_b"})
        assert await category(python) == "unavailable"
        assert await category(preflight) == "unavailable"


async def test_status_help_and_controls(tmp_path: Path) -> None:
    servers = {"alpha": stdio(proxy_tools=["add"], include_tools=["add", "echo"]), "idle": stdio()}
    data = {"servers": servers, "session": {"max_memory_bytes": 50_000_000}}
    async with local(tmp_path, data) as (client, config, _):
        listed = {tool.name for tool in await client.list_tools()}
        assert "alpha_add" in listed, "a proxy list implies proxy mode"
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["state"] == "ok", "an unused server is not a problem"
        assert status["servers"]["idle"]["state"] == "lazy"
        assert status["sandbox"]["limits"]["max_memory_bytes"] == 50_000_000
        assert status["servers"]["alpha"]["allowed"].startswith("2 of ")
        assert "instructions" not in status["servers"]["alpha"]
        helped = (await client.call_tool("help", {"query": "alpha"})).data
        assert helped["instructions"] == "Fixture native usage instructions"
        nameless = await client.call_tool(
            "onetool_manage_servers", {"action": "enable"}, raise_on_error=False
        )
        assert nameless.is_error and 'enable needs a server name, such as name="alpha"' in str(
            nameless.content
        )
        saved = (await execute(client, 'return await results.write({"items": [1]})')).data
        bad = await client.call_tool(
            "onetool_read_results",
            {"action": "query", "handle": saved["handle"], "expression": "items[["},
            raise_on_error=False,
        )
        assert bad.is_error and "write JMESPath, such as" in str(bad.content)
        slice_bad = await execute(
            client, f'return await results.slice("{saved["handle"]}", 1, 2)', raise_on_error=False
        )
        assert "results.slice takes handle, select" in str(slice_bad.content)
        data["servers"] = {"alpha": servers["alpha"], "new": stdio()}
        config.write_text(yaml.safe_dump({"version": 4, **data}))
        reload = (await client.call_tool("onetool_reload", {})).data
        assert reload["servers"] == {"added": ["new"], "removed": ["idle"]}


async def test_a_call_during_reload_never_reopens_a_discarded_backend(tmp_path: Path) -> None:
    """The fast server drains first; a direct call to it while the slow one still drains
    is refused or waits for the new backend, and no old child outlives the reload."""
    slow_events, fast_events = tmp_path / "slow.jsonl", tmp_path / "fast.jsonl"
    data = {
        "servers": {
            "slow": stdio(slow_events, mode="proxy"),
            "fast": stdio(fast_events, mode="proxy"),
        },
        "execution": {"drain_seconds": 5},
    }

    def starts(events: Path) -> list[int]:
        lines = events.read_text().splitlines() if events.exists() else []
        return [json.loads(line)["pid"] for line in lines if json.loads(line)["event"] == "start"]

    async with local(tmp_path, data) as (client, _, _):
        await client.call_tool("fast_counter", {})
        old = starts(fast_events)[0]
        slow = asyncio.create_task(client.call_tool("slow_delay", {"seconds": 1.5}))
        await eventually(lambda: asyncio.sleep(0, "delay-start" in slow_events.read_text()))
        reload = asyncio.create_task(client.call_tool("onetool_reload", {}))
        await eventually(lambda: asyncio.sleep(0, gone(old)))  # The fast one has drained.
        during = await client.call_tool("fast_counter", {}, raise_on_error=False)
        await reload
        await slow
        if during.is_error:
            assert "not dispatched" in str(during.content)
            assert starts(fast_events) == [old], "a refused call starts no server"
        # A child the call started on the new backend may run; every older one is gone.
        children = starts(fast_events)
        assert all(gone(pid) for pid in children[: len(children) - (not during.is_error)])
