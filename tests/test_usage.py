"""Usage counts, stumbles and suggestions, through a real client against the fixtures."""

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml
from test_gateway import connected, execute, stdio

SECRET = "usage-secret-value-0123"


def usage_file(directory: Path) -> Path:
    return directory / "runtime" / "stats" / "usage.jsonl"


async def test_counts_split_by_path_and_survive_a_restart(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events, mode="proxy", proxy=["add"])}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(client, "return [await alpha.add(a=1, b=2), await alpha.add(a=2, b=2)]")
        assert (await execute(client, "return await alpha.fail()", raise_on_error=False)).is_error
        await client.call_tool("alpha_add", {"a": 1, "b": 1})
        await execute(client, f'return await alpha.echo(value="{SECRET}")')
        stumble = await execute(client, "return await alpha_add(a=1, b=2)", raise_on_error=False)
        assert stumble.is_error
    text = usage_file(tmp_path).read_text()
    assert SECRET not in text and '"a": 1' not in text
    code_only = {"servers": {"alpha": stdio(events)}}
    handshakes = events.read_text().count("handshake")
    async with connected(tmp_path, code_only) as (client, _, _):
        stats = json.loads((await execute(client, "return await ot.stats()")).content[0].text)
        status = (await client.call_tool("onetool_status", {})).data["usage"]
    assert events.read_text().count("handshake") == handshakes, "reading counts connects nothing"
    add, fail = stats["tools"]["alpha_add"], stats["tools"]["alpha_fail"]
    assert (add["calls"], add["failures"], add["python"], add["direct"]) == (3, 0, 2, 1)
    assert (fail["calls"], fail["failures"]) == (1, 1) and "last_used" in fail
    assert stats["stumbles"] == {"bare_name": 1}
    assert status["tools"]["alpha_add"]["calls"] == 3


async def test_suggestions_name_the_tool_file_and_lines(tmp_path: Path) -> None:
    data = {
        "servers": {
            "alpha": stdio(),
            "beta": stdio(mode="proxy", proxy=["add", "echo"]),
        }
    }
    async with connected(tmp_path, data) as (client, config, _):
        await execute(client, "for i in range(20):\n    await alpha.add(a=i, b=1)")
        await client.call_tool("beta_add", {"a": 1, "b": 1})
        before = config.read_text()
        suggestions = (await client.call_tool("onetool_status", {})).data["usage"]["suggestions"]
        assert config.read_text() == before, "asking for suggestions changes nothing"
        by_server = {item["server"]: item for item in suggestions}
        assert len(by_server) == len(suggestions), "one suggestion per server"
        proxy = by_server["alpha"]
        assert proxy["tools"] == ["alpha_add"] and proxy["counts"] == {"alpha_add": 20}
        assert proxy["file"] == str(config)
        assert proxy["yaml"] == "servers:\n  alpha:\n    proxy: [add]"
        unlist = by_server["beta"]
        assert "beta_echo" in unlist["tools"] and "beta_add" not in unlist["tools"]
        assert unlist["yaml"] == "servers:\n  beta:\n    proxy: [add]"
        # A report for one tool still suggests from every record.
        one = await execute(client, 'return await ot.stats(tool="beta.add")')
        assert '"alpha"' in one.content[0].text
        # Apply the first suggestion from outside OneTool, then reload.
        edited = yaml.safe_load(config.read_text())
        edited["servers"]["alpha"].update(yaml.safe_load(proxy["yaml"])["servers"]["alpha"])
        config.write_text(yaml.safe_dump(edited))
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["client_reconnect_required"] is True
        assert "alpha_add" in {tool.name for tool in await client.list_tools()}


def test_a_gateway_that_cannot_start_says_why(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    config.write_text(
        yaml.safe_dump(
            {"version": 4, "servers": {}, "logging": {"file": str(blocker / "gateway.log")}}
        )
    )
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "serve", "--config", str(config)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert result.returncode != 0
    assert re.search(r"gateway failed: (NotADirectory|FileExists)Error: ", result.stderr)
    assert "not-a-directory" in result.stderr
