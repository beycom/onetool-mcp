"""Review polish (Batch 5c), through the command line or a real client.

Items covered elsewhere: 6 and 7 in test_guidance/test_preflight/test_sandbox, 8 in
test_setup, 10 in test_cli, 12 in test_usage, 17 in test_config.
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from test_gateway import connected, eventually, execute, stdio
from test_names import vendor
from test_setup import onetool

from onetool.config import ConfigError, load_config


def write(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump({"version": 4, **data}))
    return path


@pytest.mark.parametrize(
    "server,hint",
    [
        ({"transport": "stdio", "command": "x", "allow_tool": []}, "did you mean allow_tools?"),
        ({"transport": "stdio", "command": "x", "naming": "lower"}, "use 'clean' or 'as_is'"),
        ({"command": "x"}, "write transport: stdio or transport: http"),
    ],
)
def test_config_errors_say_what_to_write(tmp_path: Path, server: dict, hint: str) -> None:
    config = write(tmp_path / "c.yaml", {"servers": {"a": server}})
    with pytest.raises(ConfigError, match=re.escape(hint)):
        load_config(config)


def test_shared_and_stats_keys_get_a_hint(tmp_path: Path) -> None:
    for data, hint in (
        ({"shared": {"idle_timeout": 5}}, "did you mean idle_timeout_seconds?"),
        ({"stats": {"retention": 5}}, "did you mean retention_days?"),
    ):
        with pytest.raises(ConfigError, match=re.escape(hint)):
            load_config(write(tmp_path / "c.yaml", data))


def test_check_config_prints_the_hint(tmp_path: Path) -> None:
    config = write(tmp_path / "c.yaml", {"servers": {"a": {"command": "x"}}})
    result = onetool("check-config", "--config", str(config), cwd=tmp_path)
    assert result.returncode == 2
    assert "write transport: stdio or transport: http" in result.stderr


def test_code_false_needs_a_listing(tmp_path: Path) -> None:
    server = {**stdio(), "tools": {"add": {"code": False}}}
    with pytest.raises(ConfigError, match="code: false needs the server in proxy mode"):
        load_config(write(tmp_path / "c.yaml", {"servers": {"a": server}}))
    load_config(write(tmp_path / "ok.yaml", {"servers": {"a": {**server, "proxy": ["add"]}}}))


def test_check_config_warns_about_settings_without_effect(tmp_path: Path) -> None:
    servers = {"quiet": {**stdio(), "listing": "full"}, "said": stdio(description="Arithmetic")}
    config = write(tmp_path / "c.yaml", {"servers": servers})
    result = onetool("check-config", "--config", str(config), cwd=tmp_path)
    assert result.returncode == 0
    assert "Warning: servers.quiet: no description" in result.stderr
    assert "Warning: servers.quiet.listing: has no effect outside proxy mode" in result.stderr
    assert "servers.said" not in result.stderr.split("Warning:", 1)[-1]


async def test_status_help_and_controls(tmp_path: Path) -> None:
    servers = {"alpha": stdio(proxy=["add"], allow_tools=["add", "echo"]), "idle": stdio()}
    data = {"servers": servers, "session": {"max_memory_bytes": 50_000_000}}
    async with connected(tmp_path, data) as (client, config, _):
        listed = {tool.name for tool in await client.list_tools()}
        assert "alpha_add" in listed, "a proxy list implies proxy mode"
        status = (await client.call_tool("onetool_status", {})).data
        assert status["state"] == "ok", "an unused server is not a problem"
        assert status["servers"]["idle"]["state"] == "lazy"
        assert status["sandbox"]["limits"]["max_memory"] == 50_000_000
        assert status["servers"]["alpha"]["allowed"].startswith("2 of ")
        assert "instructions" not in status["servers"]["alpha"]
        helped = (await client.call_tool("help", {"query": "alpha"})).data
        assert helped["instructions"] == "Fixture native usage instructions"
        nameless = await client.call_tool(
            "onetool_servers", {"action": "enable"}, raise_on_error=False
        )
        assert nameless.is_error and 'enable needs a server name, such as name="alpha"' in str(
            nameless.content
        )
        saved = (await execute(client, 'return await results.write({"items": [1]})')).data
        bad = await client.call_tool(
            "onetool_results",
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


async def test_a_new_prefix_breaking_tool_is_logged(tmp_path: Path) -> None:
    """Item 16: a tool without the shared prefix renames the others, and says so."""
    data = {
        "servers": {"acme": vendor()},
        "logging": {"file": "runtime/logs/onetool.log", "format": "json"},
    }
    async with connected(tmp_path, data) as (client, _, _):
        assert (await execute(client, "return await acme.search()")).data["tool"] == "acme_search"
        await execute(client, "return await acme.add_unprefixed()")

        async def renamed() -> bool:
            result = await execute(client, "return await acme.acme_search()", raise_on_error=False)
            return not result.is_error and result.data["tool"] == "acme_search"

        await eventually(renamed)
    log = tmp_path / "runtime" / "logs" / "onetool.log"
    changes = [json.loads(line) for line in log.read_text().splitlines() if "names_changed" in line]
    assert changes and changes[0]["severity"] == "WARNING"
    assert "search->acme_search" in changes[0]["tool"]
