"""Prompts the user can override (Part 9): instructions and OneTool's own tool descriptions."""

import shutil
from pathlib import Path

import pytest
import yaml
from test_gateway import local, stdio

from onetool.config import ConfigError, GatewayConfig, load_config

PROMPTS = Path(__file__).parents[1] / "examples" / "prompts.yaml"


async def listing(directory: Path, data: dict) -> tuple[str, dict[str, str | None], list[str]]:
    async with local(directory, data) as (client, _, _):
        tools = {tool.name: tool.description for tool in await client.list_tools()}
        rules = (await client.call_tool("help", {})).data["rules"]
        return client.instructions or "", tools, rules


async def test_examples_prompts_equal_the_built_ins(tmp_path: Path) -> None:
    servers = {"alpha": stdio(description="Fixture")}
    built_in = await listing(tmp_path / "plain", {"servers": servers})
    (tmp_path / "included").mkdir()
    shutil.copyfile(PROMPTS, tmp_path / "included" / "prompts.yaml")
    included = await listing(
        tmp_path / "included", {"include": ["prompts.yaml"], "servers": servers}
    )
    assert included == built_in, "examples/prompts.yaml drifted from the built-in texts"
    assert set(yaml.safe_load(PROMPTS.read_text())["descriptions"]) <= set(built_in[1])


async def test_overrides_reach_the_client_and_reload_reports_them(tmp_path: Path) -> None:
    data = {
        "instructions": "Mine: call {example}.",
        "help_rules": ["mine"],
        "descriptions": {"execute": 'Run code; {"result": value}.', "onetool_get_status": "State."},
        "servers": {"alpha": stdio(description="Fixture arithmetic")},
    }
    async with local(tmp_path, data) as (client, config, _):
        assert client.instructions.startswith("Mine: call {example}.")  # Sent as written.
        assert "- alpha: Fixture arithmetic" in client.instructions
        tools = {tool.name: tool.description for tool in await client.list_tools()}
        assert tools["execute"] == 'Run code; {"result": value}.'
        assert tools["onetool_get_status"] == "State."
        assert (await client.call_tool("help", {})).data["rules"] == ["mine"]
        data["descriptions"]["execute"] = "Changed."
        config.write_text(yaml.safe_dump({"version": 4, **data}))
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["client_reconnect_required"] is True
        tools = {tool.name: tool.description for tool in await client.list_tools()}
        assert tools["execute"] == "Changed."


@pytest.mark.parametrize("name", ["run", "onetool_servers", "onetool_results"])
def test_an_unknown_tool_under_descriptions_fails(tmp_path: Path, name: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"version": 4, "servers": {}, "descriptions": {name: "x"}}))
    with pytest.raises(ConfigError, match="descriptions"):
        load_config(path)


def test_built_in_instructions_leave_room_for_the_server_list() -> None:
    """Claude Code cuts instructions at 4,096 characters; the server list shares that room."""
    instructions = GatewayConfig(version=4, servers={}).instructions
    assert len(instructions) <= 1000, len(instructions)
    assert "skill" not in instructions


async def test_the_call_example_is_fixed_and_disabled_servers_are_named(tmp_path: Path) -> None:
    configs = {
        "mixed": {
            "on": stdio(description="Fixture arithmetic"),
            "off": stdio(enabled=False, description="Never listed", instructions="Hidden."),
            "spare": stdio(enabled=False),
        },
        "all-disabled": {"off": stdio(enabled=False), "spare": stdio(enabled=False)},
        "none": {},
    }
    texts = {}
    for name, servers in configs.items():
        async with local(tmp_path / name, {"servers": servers}) as (client, _, _):
            tools = {tool.name: tool.description for tool in await client.list_tools()}
            usage = (await client.call_tool("help", {})).data["usage"]
            instructions = client.instructions or ""
            texts[name] = (instructions.split("\n\n")[0], tools["execute"], usage)
            for text in texts[name]:
                assert "foo" in text.split("await foo.<tool>(arg=value)")[0]
            if name == "mixed":
                assert "- on: Fixture arithmetic" in instructions
                assert instructions.endswith("\n\nDisabled: off, spare")
                assert "Never listed" not in instructions and "Hidden." not in instructions
            if name == "all-disabled":
                assert "Servers:" not in instructions
                assert instructions.endswith("\n\nDisabled: off, spare")
            if name == "none":
                assert "Disabled:" not in instructions and "Servers:" not in instructions
                nameless = await client.call_tool(
                    "onetool_manage_servers", {"action": "enable"}, raise_on_error=False
                )
                assert 'such as name="foo"' in str(nameless.content)
                placeholder = await client.call_tool(
                    "check", {"code": "return await server.add(a=1)"}, raise_on_error=False
                )
                assert "write await foo.<tool>(...)" in str(placeholder.content)
    assert texts["mixed"] == texts["all-disabled"] == texts["none"]
