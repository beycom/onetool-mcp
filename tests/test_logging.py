"""A log a user can read (Batch 5a), through a real client against the fixtures."""

import json
import os
from pathlib import Path

import yaml
from fastmcp import Client
from test_gateway import connected, execute, plain_secrets, stdio

SECRET = "logging-secret-value-0123"


LOG = "runtime/logs/onetool.log"


def default_log(directory: Path) -> Path:
    return directory / LOG


async def test_log_file_is_readable_and_follows_a_session(tmp_path: Path) -> None:
    servers = {
        "alpha": stdio(mode="proxy", proxy_tools=["add"]),
        "down": {"command": "/missing/owned-command", "mode": "proxy"},
    }
    data = {"servers": servers, "logging": {"file": LOG}}
    async with connected(tmp_path, data) as (client, _, _):
        await client.list_tools()
        await client.call_tool("search", {"query": "add two numbers"})
        await execute(client, "return await alpha.add(a=1, b=2)")
        await client.call_tool("alpha_add", {"a": 1, "b": 1})
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["config"][
            "logging"
        ]
    log = default_log(tmp_path)
    assert status["file"] == str(log) and status["current_level"] == "INFO"
    lines = log.read_text().splitlines()
    assert all(" | " in line for line in lines), "text lines, not JSON"

    def find(name: str) -> list[str]:
        return [line for line in lines if f" | {name} |" in line or line.endswith(f" | {name}")]

    client = find("client_connected")
    assert len(client) == 1 and "client=" in client[0] and "protocol=" in client[0]
    assert any(
        "listed=alpha=1" in line and "left_out=down:" in line for line in find("tools_listed")
    )
    connected_lines = find("server_connected")
    assert any(
        "server=alpha" in line and "count=" in line and "ms" in line for line in connected_lines
    )
    assert any(
        "server=down" in line and "WARNING" in line and "error_category=" in line
        for line in connected_lines
    )
    assert (
        any("hits=" in line for line in find("search")) and "add two numbers" not in log.read_text()
    )
    assert find("execution_completed") and find("request_completed")
    assert not find("request"), "per-method request lines are DEBUG"


async def test_json_format_and_no_file_by_default(tmp_path: Path) -> None:
    data = {"servers": {}, "logging": {"file": LOG, "format": "json"}}
    async with connected(tmp_path / "json", data) as (client, _, _):
        await client.call_tool("help", {})
    records = [json.loads(line) for line in default_log(tmp_path / "json").read_text().splitlines()]
    assert records and records[0]["event"] == "gateway_started"
    async with connected(tmp_path / "off", {"servers": {}}) as (client, _, _):
        await client.call_tool("help", {})
    assert not (tmp_path / "off" / "runtime" / "logs").exists()


async def test_reload_changes_the_level(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "logging": {"file": LOG}}
    log = default_log(tmp_path)
    async with connected(tmp_path, data) as (client, config, _):
        await execute(client, "return await alpha.add(a=1, b=2)")
        assert " | DEBUG " not in log.read_text()
        config.write_text(
            yaml.safe_dump({"version": 4, **data, "logging": {"file": LOG, "level": "DEBUG"}})
        )
        await client.call_tool("onetool_reload", {})
        await execute(client, "return await alpha.add(a=1, b=2)")
        assert log.read_text().count(" | DEBUG ") > 0
        config.write_text(yaml.safe_dump({"version": 4, **data}))
        await client.call_tool("onetool_reload", {})
        debug = log.read_text().count(" | DEBUG ")
        await execute(client, "return await alpha.add(a=1, b=2)")
        assert log.read_text().count(" | DEBUG ") == debug
        config.write_text(
            yaml.safe_dump({"version": 4, **data, "logging": {"file": LOG, "format": "json"}})
        )
        refused = await client.call_tool("onetool_reload", {}, raise_on_error=False)
        assert refused.is_error and "logging.format" in str(refused.content)


async def test_environment_sets_the_level(tmp_path: Path) -> None:
    env = {**os.environ, "ONETOOL_LOG_LEVEL": "debug"}
    data = {"servers": {}, "logging": {"file": LOG}}
    async with connected(tmp_path, data, env=env) as (client, _, _):
        await client.call_tool("help", {})
    assert " | DEBUG " in default_log(tmp_path).read_text()


async def test_no_secret_reaches_the_log_at_debug(tmp_path: Path) -> None:
    env = {"ONETOOL_FIXTURE_SECRET": "${ENV_SECRET}"}
    data = {"servers": {"alpha": stdio(env=env)}, "logging": {"file": LOG, "level": "DEBUG"}}
    plain_secrets(tmp_path, ENV_SECRET="env-" + SECRET)
    async with connected(tmp_path, data) as (client, _, stderr):
        await execute(client, f'return await alpha.echo(value="arg-{SECRET}")')
        await execute(client, "return await alpha.fail_secret()", raise_on_error=False)
        await client.call_tool("search", {"query": f"query-{SECRET}"})
    for text in (default_log(tmp_path).read_text(), stderr.read_text()):
        assert SECRET not in text
        assert " | DEBUG " in text or text is stderr.read_text()


async def test_a_clients_set_level_applies_to_the_private_log(tmp_path: Path) -> None:
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "onetool.yaml"
    config.write_text(yaml.safe_dump({"version": 4, "servers": {"alpha": stdio()}}))
    with build_gateway(load_for_serve(config)) as gateway:
        # logging/setLevel exists only in the 2025-11-25 era.
        async with Client(gateway.server, timeout=20, mode="legacy") as client:
            await client.set_logging_level("debug")
            status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
    assert status["config"]["logging"]["current_level"] == "DEBUG"
