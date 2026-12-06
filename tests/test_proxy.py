"""Proxy mode: chosen upstream tools listed beside OneTool's own, through a real client."""

import json
from pathlib import Path
from typing import Any

from mcp import types as mt
from test_gateway import connected, execute, stdio
from test_names import dispatched, vendor

OWN = {"search", "help", "check", "execute"}


def upstream(tools: list[Any]) -> dict[str, Any]:
    return {
        tool.name: tool
        for tool in tools
        if tool.name not in OWN and not tool.name.startswith("onetool_")
    }


async def test_proxy_lists_chosen_tools_compactly_and_calls_them(tmp_path: Path) -> None:
    alpha = stdio(mode="proxy", proxy_tools=["add", "ech*", "image", "nothing_*"])
    async with connected(tmp_path, {"servers": {"alpha": alpha, "beta": stdio()}}) as (
        client,
        _,
        _,
    ):
        listed = upstream(await client.list_tools())
        assert set(listed) == {"alpha_add", "alpha_echo", "alpha_image"}
        add = listed["alpha_add"]
        assert add.description == "Add two integers."
        assert add.input_schema == {
            "type": "object",
            "properties": {"a": {}, "b": {}},
            "required": ["a", "b"],
        }
        assert add.meta and add.meta["anthropic/alwaysLoad"] is True
        assert (await client.call_tool("alpha_add", {"a": 1, "b": 2})).data == {"value": 3}
        image = await client.call_tool("alpha_image", {})
        assert any(isinstance(block, mt.ImageContent) for block in image.content)
        # The same tools stay callable from Python, as does every other allowed tool.
        assert (await execute(client, "return await alpha.add(a=2, b=2)")).data == {"value": 4}
        assert (await execute(client, "return await alpha.square(n=3)")).content[-1].text == "9"
        wrong = await client.call_tool("alpha_add", {"a": 1}, raise_on_error=False)
        assert wrong.is_error and 'Arguments of alpha_add: {"' in str(wrong.content)
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["servers"]["alpha"]["mode"] == "proxy"
        assert status["servers"]["alpha"]["listed"]["alpha_echo"] == "proxy_tools: ech*"
        assert "alpha: proxy_tools matches no kept tool: nothing_*" in status["warnings"]


async def test_top_level_mode_detail_and_allow_list(tmp_path: Path) -> None:
    alpha = stdio(
        include_tools=["add", "echo", "square"],
        proxy_tools=["add", "echo", "square", "counter"],
        listing="name",
        tools={"add": {"listing": "full"}, "echo": {"listing": "compact"}},
    )
    data = {"mode": "proxy", "servers": {"alpha": alpha, "beta": stdio(mode="code")}}
    async with connected(tmp_path, data) as (client, _, _):
        listed = upstream(await client.list_tools())
        assert set(listed) == {"alpha_add", "alpha_echo", "alpha_square"}
        assert listed["alpha_add"].input_schema["properties"]["a"]["type"] == "integer"
        assert listed["alpha_square"].description is None
        assert listed["alpha_square"].input_schema == {"type": "object"}
        assert listed["alpha_echo"].input_schema["properties"] == {"value": {}}
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert "alpha: proxy_tools matches no kept tool: counter" in status["warnings"]


async def test_code_false_keeps_a_tool_out_of_python(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    acme = vendor(
        events, mode="proxy", proxy_tools=["delete_page"], tools={"delete_*": {"code": False}}
    )
    async with connected(tmp_path, {"servers": {"acme": acme}}) as (client, _, _):
        assert "acme_delete_page" in upstream(await client.list_tools())
        refused = await execute(client, "return await acme.delete_page()", raise_on_error=False)
        assert refused.is_error and "code: false" in str(refused.content)
        assert dispatched(events) == []
        direct = await client.call_tool("acme_delete_page", {})
        assert json.loads(direct.content[0].text)["tool"] == "acme_delete_page"
        assert dispatched(events) == ["call:acme_delete_page"]


async def test_marks_can_be_overridden(tmp_path: Path) -> None:
    acme = vendor(
        mode="proxy",
        proxy_tools=["search", "delete_page"],
        tools={"search": {"read_only": False}, "delete_page": {"destructive": False}},
    )
    async with connected(tmp_path, {"servers": {"acme": acme}}) as (client, _, _):
        listed = upstream(await client.list_tools())
        assert listed["acme_search"].annotations.read_only_hint is False
        assert listed["acme_delete_page"].annotations.destructive_hint is False


async def test_a_slow_server_is_left_out_of_the_list(tmp_path: Path) -> None:
    slow = stdio(mode="proxy", proxy_tools=["add"], timeout_seconds=1)
    slow["args"] += ["--catalog-delay", "3"]
    servers = {"slow": slow, "alpha": stdio(mode="proxy", proxy_tools=["add"])}
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        listed = upstream(await client.list_tools())
        assert set(listed) == {"alpha_add"}
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert "slow: left out of the tool list: no answer in 1s" in status["warnings"]
        await client.call_tool("onetool_manage_servers", {"action": "disable", "name": "slow"})
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert not any(warning.startswith("slow:") for warning in status["warnings"])


async def test_changes_to_the_listed_set_ask_for_a_reconnect(tmp_path: Path) -> None:
    import yaml

    alpha = stdio(mode="proxy", proxy_tools=["add"])
    async with connected(tmp_path, {"servers": {"alpha": alpha}}) as (client, config, _):
        assert "alpha_add" in upstream(await client.list_tools())
        status = await client.call_tool("help", {"query": "alpha"})
        assert "client_reconnect_required" not in status.data
        off = await client.call_tool(
            "onetool_manage_servers", {"action": "disable", "name": "alpha"}
        )
        assert off.data["client_reconnect_required"] is True
        assert upstream(await client.list_tools()) == {}
        on = await client.call_tool("onetool_manage_servers", {"action": "enable", "name": "alpha"})
        assert on.data["client_reconnect_required"] is True
        data = yaml.safe_load(config.read_text())
        data["servers"]["alpha"]["proxy_tools"] = ["add", "echo"]
        config.write_text(yaml.safe_dump(data))
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["client_reconnect_required"] is True
        assert set(upstream(await client.list_tools())) == {"alpha_add", "alpha_echo"}
