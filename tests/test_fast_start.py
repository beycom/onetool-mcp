"""Fast start (Batch 5d): tool lists from a small cache, version checks, a shared folder."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp.shared.exceptions import MCPError
from support import (
    MODE,
    connected,
    eventually,
    execute,
    local,
    plain_secrets,
    rewrite,
    runtime_of,
    served,
    stdio,
)

from onetool.backend import BackendCalls
from onetool.cache import FORMAT

SECRET = "cache-secret-value-0123"


def cache_file(directory: Path, server: str = "alpha", config: str = "config with spaces") -> Path:
    return runtime_of(directory, config) / "cache" / "tools" / f"{server}.json"


def started(events: Path) -> int:
    if not events.exists():
        return 0
    return sum(json.loads(line)["event"] == "start" for line in events.read_text().splitlines())


LOG = {"file": "runtime/logs/onetool.log"}


def log(directory: Path) -> str:
    return (directory / "runtime" / "logs" / "onetool.log").read_text()


async def run(directory: Path, data: dict, code: str | None = None, **secrets: str) -> None:
    if secrets:
        plain_secrets(directory, **secrets)
    async with connected(directory, {"logging": LOG, **data}) as (client, _, _):
        await client.list_tools()
        await client.call_tool("search", {"query": "add"})
        if code:
            await execute(client, code, raise_on_error=False)


async def test_second_start_needs_no_server_and_the_cache_holds_little(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {
        "servers": {
            "alpha": stdio(events, proxy_tools=["add"], env={"ONETOOL_FIXTURE_SECRET": "${KEY}"})
        }
    }
    await run(tmp_path, data, f'return await alpha.echo(value="{SECRET}")', KEY="env-" + SECRET)
    stored = json.loads(cache_file(tmp_path).read_text())
    assert set(stored) == {
        "format",
        "fingerprint",
        "server_name",
        "server_version",
        "saved",
        "capabilities",
        "tools",
        "prompts",
        "resources",
        "resource_templates",
    }
    assert set(stored["tools"][0]) == {
        "name",
        "description",
        "parameters",
        "read_only",
        "destructive",
        "tags",
        "returns",
    }
    assert SECRET not in cache_file(tmp_path).read_text()
    assert oct(cache_file(tmp_path).stat().st_mode & 0o777) == "0o600"
    before = started(events)
    async with connected(tmp_path, data, env={**os.environ, "KEY": "x" * 8}) as (client, _, _):
        assert "alpha_add" in {tool.name for tool in await client.list_tools()}
        found = (await client.call_tool("search", {"query": "add", "detail": "names"})).data
        assert "alpha_add" in found["tools"]
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["servers"][
            "alpha"
        ]
        assert status["tools_from"] == "cache" and status["cache_saved"]
        assert started(events) == before, "no upstream process started"
        assert (await client.call_tool("alpha_add", {"a": 1, "b": 2})).data == {"value": 3}
    assert started(events) == before + 1


async def listings(client: Any) -> list[Any]:
    return [
        [item.model_dump(mode="json") for item in await client.list_prompts()],
        [item.model_dump(mode="json") for item in await client.list_resources()],
        [item.model_dump(mode="json") for item in await client.list_resource_templates()],
    ]


async def state(client: Any) -> str:
    status = await client.call_tool("help", {"query": "alpha"})
    return status.data["state"]


async def test_listings_come_from_the_cache_and_start_no_server(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}, "logging": LOG}
    async with connected(tmp_path, data) as (client, _, _):
        assert await listings(client) == [[], [], []], "a lazy server with no cache file"
        assert started(events) == 0
        await client.call_tool("search", {"query": "add"})
        live = await listings(client)
    assert [len(kind) for kind in live] == [1, 1, 1]
    stored = json.loads(cache_file(tmp_path).read_text())
    assert stored["format"] == FORMAT
    assert stored["capabilities"] == {"resources": True, "prompts": True}
    before = started(events)
    async with connected(tmp_path, data) as (client, _, _):
        assert await listings(client) == live
        assert started(events) == before, "listing started no server"
        assert await state(client) == "lazy"
        prompt = await client.get_prompt("alpha_greeting", {"name": "Ada"})
        assert prompt.messages[0].content.text == "Hello Ada"
        assert started(events) == before + 1
        assert await state(client) == "ready"
    async with connected(tmp_path, data) as (client, _, _):
        read = await client.read_resource("fixture://alpha/item/x")
        assert read[0].text == "item x"
        assert await state(client) == "ready"
    async with connected(tmp_path, data) as (client, _, _):
        read = await client.read_resource("fixture://alpha/value")
        assert read[0].text == "fixture resource"
    assert started(events) == before + 3


async def test_a_format_1_cache_is_read_again(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}}
    await run(tmp_path, data)
    stored = json.loads(cache_file(tmp_path).read_text())
    cache_file(tmp_path).write_text(json.dumps({**stored, "format": 1}))
    count = started(events)
    await run(tmp_path, data)
    assert started(events) == count + 1
    assert json.loads(cache_file(tmp_path).read_text())["format"] == FORMAT


async def test_the_upstream_clients_own_timeout_marks_the_server_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both timers are the server's timeout_seconds; make the upstream client's fire first.
    timeout = BackendCalls.timeout
    monkeypatch.setattr(BackendCalls, "timeout", lambda self: timeout(self) + 1)
    alpha = stdio(env={"ONETOOL_FIXTURE_SLOW_PROMPT": "1"}, timeout_seconds=1)
    data = {"servers": {"alpha": alpha}, "logging": LOG, "fast_start": False}
    async with local(tmp_path, data) as (client, _, _):
        with pytest.raises(MCPError, match="prompts/get' timed out"):
            await asyncio.wait_for(client.get_prompt("alpha_slow"), 10)
        assert await state(client) == "error"


async def test_a_prompt_request_is_bounded_by_the_server_timeout(tmp_path: Path) -> None:
    alpha = stdio(env={"ONETOOL_FIXTURE_SLOW_PROMPT": "1"}, timeout_seconds=1)
    data = {"servers": {"alpha": alpha}, "logging": LOG, "fast_start": False}
    async with connected(tmp_path, data) as (client, _, _):
        with pytest.raises(MCPError):
            await asyncio.wait_for(client.get_prompt("alpha_slow"), 10)
        assert await state(client) == "error"
    assert "catalog_unavailable" in log(tmp_path)


async def test_a_slow_listing_neither_holds_the_catalog_nor_fails_the_server(
    tmp_path: Path,
) -> None:
    """Listings are read after the tool list, to cache them; one that times out leaves
    the server ready."""
    from fastmcp import Client

    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    alpha = stdio(env={"ONETOOL_FIXTURE_SLOW_LISTING": "1"}, timeout_seconds=1)
    config = tmp_path / "onetool.yaml"
    config.write_text(yaml.safe_dump({"version": 4, "servers": {"alpha": alpha}}))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, timeout=20, mode=MODE) as client:
            enabled = await client.call_tool(
                "onetool_manage_servers", {"action": "enable", "name": "alpha"}
            )
            assert enabled.data["state"] == "ready"
            backend = gateway.backends["alpha"]
            assert backend.checks, "the listing read runs on after the tool list"
            await asyncio.gather(*backend.checks)
            assert backend.state == "ready"


async def test_an_unchanged_listing_leaves_the_cache_file_alone(tmp_path: Path) -> None:
    from fastmcp import Client

    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "onetool.yaml"
    config.write_text(yaml.safe_dump({"version": 4, "servers": {"alpha": stdio()}}))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, timeout=20, mode=MODE) as client:
            await client.call_tool("onetool_manage_servers", {"action": "enable", "name": "alpha"})
            await asyncio.gather(*gateway.backends["alpha"].checks)
            saved = cache_file(tmp_path, config="onetool").stat().st_mtime_ns
            assert [prompt.name for prompt in await client.list_prompts()] == ["alpha_greeting"]
            assert cache_file(tmp_path, config="onetool").stat().st_mtime_ns == saved


async def test_reentering_an_open_connection_keeps_a_failure(tmp_path: Path) -> None:
    """A request that enters the server's open connection after a failure (here, a second
    prompt listing that waited on the same connect) does not mark the server ready again;
    only a new handshake or a successful catalog read or call does."""
    from fastmcp import Client

    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "onetool.yaml"
    config.write_text(yaml.safe_dump({"version": 4, "servers": {"alpha": stdio()}}))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, timeout=20, mode=MODE) as client:
            await execute(client, "return await alpha.add(a=1, b=2)")
            backend = gateway.backends["alpha"]
            assert backend.state == "ready" and backend.connected
            backend.failure(TimeoutError())
            await client.list_prompts()
            assert backend.state == "error"


async def test_a_changed_definition_discards_the_cache(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    alpha = stdio(events)
    await run(tmp_path, {"servers": {"alpha": alpha}})
    count = started(events)
    alpha["args"] += ["--catalog-delay", "0"]
    await run(tmp_path, {"servers": {"alpha": alpha}})
    assert started(events) == count + 1, "a changed argument discards the cache"


async def test_reload_reads_a_changed_server_afresh_and_keeps_an_unchanged_ones_cache(
    tmp_path: Path,
) -> None:
    """The fingerprint leaves env out: an env edit that changes the tools must not be served
    from the old saved list (a READ_ONLY_MODE-style switch)."""
    data: dict[str, Any] = {
        "servers": {"alpha": stdio(include_tools=["add"]), "beta": stdio()},
        "logging": LOG,
    }
    await run(tmp_path, data)
    async with connected(tmp_path, data) as (client, config, _):
        await client.call_tool("search", {"query": "add"})
        alpha = data["servers"]["alpha"]
        alpha["env"], alpha["include_tools"] = {"ONETOOL_FIXTURE_EXTRA": "1"}, ["add", "extra"]
        rewrite(config, data)
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["servers"]["changed"] == ["alpha"]
        await client.call_tool("search", {"query": "add"})
        beta = (await client.call_tool("help", {"query": "beta"})).data
        assert beta["tools_from"] == "cache"
        detail = (await client.call_tool("help", {"query": "alpha"})).data
        assert detail["tools_from"] == "server" and "matches nothing" not in str(detail)
        assert (await execute(client, "return await alpha.extra()")).content[0].text == "extra"


@pytest.mark.parametrize("where", ["top level", "server"])
async def test_fast_start_off_reads_the_server(tmp_path: Path, where: str) -> None:
    events = tmp_path / "events.jsonl"
    alpha = stdio(events)
    await run(tmp_path, {"servers": {"alpha": alpha}})
    count = started(events)
    data = (
        {"servers": {"alpha": alpha}, "fast_start": False}
        if where == "top level"
        else {"servers": {"alpha": {**alpha, "fast_start": False}}}
    )
    await run(tmp_path, data)
    assert started(events) == count + 1


async def test_a_new_version_rereads_before_the_call(tmp_path: Path) -> None:
    data = {
        "servers": {"alpha": stdio(env={"ONETOOL_FIXTURE_VERSION": "1.0.0"})},
        "logging": LOG,
    }
    await run(tmp_path, data)
    data["servers"]["alpha"]["env"] = {
        "ONETOOL_FIXTURE_VERSION": "2.0.0",
        "ONETOOL_FIXTURE_EXTRA": "1",
    }
    async with connected(tmp_path, data) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        assert (await execute(client, "return await alpha.add(a=1, b=1)")).data == {"value": 2}
        assert (await execute(client, "return await alpha.extra()")).content[0].text == "extra"
    lines = [line for line in log(tmp_path).splitlines() if "tools_recached" in line]
    assert len(lines) == 1 and "kind=version" in lines[0] and "tool=+extra" in lines[0]
    assert json.loads(cache_file(tmp_path).read_text())["server_version"] == "2.0.0"


async def test_a_change_without_a_new_version_is_caught_in_the_background(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "logging": LOG}
    await run(tmp_path, data)
    data["servers"]["alpha"]["env"] = {"ONETOOL_FIXTURE_EXTRA": "1"}
    async with connected(tmp_path, data) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        await execute(client, "return await alpha.add(a=1, b=1)")

        async def recached() -> bool:
            return "kind=background" in log(tmp_path)

        await eventually(recached)
    assert "tool=+extra" in log(tmp_path)
    assert "extra" in {
        item["name"] for item in json.loads(cache_file(tmp_path).read_text())["tools"]
    }


async def test_closing_a_server_stops_its_background_reread(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events)}}
    await run(tmp_path, data)
    data["servers"]["alpha"]["env"] = {"ONETOOL_FIXTURE_CATALOG_DELAY": "1"}
    async with connected(tmp_path, data) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        await execute(client, "return await alpha.add(a=1, b=1)")  # Starts the re-read.
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "alpha"})
        handshakes = events.read_text().count("handshake")
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["last_failure"] is None, "an interrupted re-read is not a failure"
        assert status["servers"]["alpha"]["state"] == "disabled"
    assert events.read_text().count("handshake") == handshakes, "nothing reconnected"


async def test_a_cached_tool_the_server_dropped_says_so(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio(env={"ONETOOL_FIXTURE_EXTRA": "1"})}}
    await run(tmp_path, data)
    data["servers"]["alpha"]["env"] = {}
    async with connected(tmp_path, data) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        gone = await execute(client, "return await alpha.extra()", raise_on_error=False)
    assert gone.is_error and "alpha.extra is no longer offered by alpha" in str(gone.content)


async def test_tightening_include_tools_hides_a_cached_tool_without_a_server(
    tmp_path: Path,
) -> None:
    events = tmp_path / "events.jsonl"
    await run(tmp_path, {"servers": {"alpha": stdio(events)}})
    count = started(events)
    data = {"servers": {"alpha": stdio(events, include_tools=["echo"])}}
    async with connected(tmp_path, data) as (client, _, _):
        found = (await client.call_tool("search", {"query": "add", "detail": "names"})).data
        assert "alpha_add" not in str(found)
    assert started(events) == count


async def test_three_gateways_in_one_folder_share_one_log(tmp_path: Path) -> None:
    """Three configs in one folder are three gateways; each keeps its own cache and usage
    counts, and all three append to, and rotate, the one log file they name."""
    folder = tmp_path / "shared"
    folder.mkdir()
    logs = folder / "runtime" / "logs"
    logs.mkdir(parents=True)
    # Fill the log to just under its rotation size, so the run forces one rotation.
    (logs / "onetool.log").write_text("x" * (10 * 1024 * 1024 - 2000) + "\n")
    data = {"servers": {"alpha": stdio(proxy_tools=["add"]), "beta": stdio()}, "logging": LOG}

    async def agent(index: int) -> None:
        async with (
            served(folder, data, name=f"config {index}") as gateway,
            gateway.client() as client,
        ):
            for number in range(5):
                await client.call_tool("alpha_add", {"a": index, "b": number})
                await execute(client, f"return await beta.add(a={index}, b={number})")
            await client.call_tool("onetool_manage_servers", {"action": "refresh"})

    await asyncio.gather(*(agent(index) for index in range(3)))
    for index in range(3):
        name = f"config {index}"
        for server in ("alpha", "beta"):
            assert json.loads(cache_file(folder, server, name).read_text())["tools"]
        days = sorted((runtime_of(folder, name) / "usage").glob("usage-*.jsonl"))
        records = [json.loads(line) for day in days for line in day.read_text().splitlines()]
        assert sum(record.get("type") == "call" for record in records) == 10
        assert all(record["client"] for record in records if record.get("type") == "call")
    assert (logs / "onetool.log.1").exists(), "the run rotated the log once"
    lines = (logs / "onetool.log").read_text().splitlines()
    pids = {line.split(" | pid=")[1].split(" |")[0] for line in lines if " | pid=" in line}
    assert len(pids) == 3 and all(line.count(" | ") >= 2 and " | pid=" in line for line in lines)
