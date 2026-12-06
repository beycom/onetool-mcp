"""Help and discovery over the kept tool lists, through a real client."""

import json
from pathlib import Path

from mcp import types as mt
from test_gateway import connected, execute, local, stdio


async def test_curated_instructions_schemas_filters_and_native_metadata(tmp_path: Path) -> None:
    data = {
        "instructions": "Owner gateway guidance",
        "servers": {
            "alpha": {
                **stdio(),
                "description": "Arithmetic",
                "instructions": "Owner alpha guidance",
                "tools": {
                    "add": {
                        "description": "Curated addition",
                        "tags": ["approved"],
                        "arguments": {"b": {"hide": True, "default": 7}, "a": {"examples": [2]}},
                    },
                    "missing": {"description": "Unused"},
                },
                "exclude_tools": ["counter"],
                "include_tags": ["approved"],
            },
            "beta": stdio(),
        },
    }
    async with local(tmp_path, data) as (client, _, _):
        assert "Owner gateway guidance" in client.instructions and "## alpha" in client.instructions
        assert "## beta" not in client.instructions
        assert "- alpha: Arithmetic\n- beta" in client.instructions
        schema = await client.call_tool("search", {"query": "addition", "detail": "full"})
        assert "Curated addition" in str(schema.content)
        assert (await execute(client, "return await alpha.add(a=2)")).data == {"value": 9}
        override = await execute(client, "return await alpha.add(a=2,b=100)", raise_on_error=False)
        assert override.is_error
        disabled = await execute(client, "return await alpha.counter()", raise_on_error=False)
        assert disabled.is_error
        state = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["servers"][
            "alpha"
        ]
        assert "instructions" not in state, "overviews leave server instructions out"
        alpha = await client.call_tool("help", {"query": "alpha"})
        assert alpha.data["instructions"] == "Fixture native usage instructions"
        assert state["warnings"] == ["Unknown curation target: missing"]
        assert (await execute(client, 'return await beta.echo(value="007")')).content[
            0
        ].text == "007"


async def test_help_is_lazy_grouped_and_fresh(tmp_path: Path) -> None:
    disabled_events = tmp_path / "disabled.jsonl"
    lazy_events = tmp_path / "lazy.jsonl"
    async with local(
        tmp_path,
        {
            "servers": {
                "alpha": stdio(lazy_events),
                "down": {"command": "/missing/owned-command"},
                "disabled": stdio(disabled_events, enabled=False),
            }
        },
    ) as (client, _, _):
        first = await client.session.send_request(
            mt.CallToolRequest(params=mt.CallToolRequestParams(name="help", arguments={})),
            mt.CallToolResult,
        )
        assert not first.is_error and not lazy_events.exists() and not disabled_events.exists()
        await client.call_tool("search", {"query": "add"})
        overview = (await client.call_tool("help", {})).data
        assert overview["servers"]["down"]["state"] == "error"
        detail = (await client.call_tool("help", {"query": "alpha", "detail": "signatures"})).data
        assert any(line.startswith("await alpha.add(a, b) ->") for line in detail["tools"])
        grouped = (await client.call_tool("help", {"query": "arithmetci"})).data
        assert "Nothing matches" in grouped["message"]
        grouped = (await client.call_tool("help", {"query": "add"})).data
        assert any(tool["name"] == "alpha_add" for tool in grouped["tools"])
        await execute(client, "return await alpha.change_catalog(enabled=True)")
        await client.call_tool("onetool_manage_servers", {"action": "refresh", "name": "alpha"})
        fresh = (await client.call_tool("help", {"query": "alpha_dynamic", "detail": "full"})).data
        assert fresh["name"] == "alpha_dynamic"
        assert not disabled_events.exists()


async def test_help_and_namespaces_share_dot_callability(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events), "len": stdio()}}) as (
        client,
        _,
        _,
    ):
        await client.call_tool("search", {"query": "hidden"})
        for name in ["alpha__hidden", "len_add"]:
            help_result = (await client.call_tool("help", {"query": name, "detail": "full"})).data
            assert help_result["call"].startswith("await call_tool(")
        failed = await execute(
            client, 'return await alpha._hidden(value="not-dispatched")', raise_on_error=False
        )
        assert failed.is_error
        assert '"event": "underscore"' not in events.read_text()
        native = await execute(client, 'return await call_tool("alpha__hidden", {"value":"works"})')
        assert native.data == {"value": "works"}
        assert (
            sum(
                json.loads(line)["event"] == "underscore"
                for line in events.read_text().splitlines()
            )
            == 1
        )
        assert (await execute(client, 'return await call_tool("len_add", {"a":1,"b":2})')).data == {
            "value": 3
        }


async def test_search_hits_are_short_and_their_call_lines_run(tmp_path: Path) -> None:
    servers = {"alpha": stdio(env={"ONETOOL_FIXTURE_WORDING": "1"}), "beta": stdio()}
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        overview = (await client.call_tool("help", {})).structured_content
        found = (await client.call_tool("search", {"query": "rows in a range"})).structured_content
        native = (await client.call_tool("search", {"query": "größe"})).structured_content
        window = next(hit for hit in found["tools"] if hit["name"] == "alpha_window")
        ran = await execute(client, "return " + window["call"].replace("...", "2"))
    assert overview["servers"]["beta"]["allowed"] == "not connected yet"
    assert any("no declared return" in rule for rule in overview["rules"])
    assert window["call"] == 'await call_tool("alpha_window", {"from": ..., "to": ...})'
    assert window["description"] == "Return the rows in a range, e.g. 1 to 5, inclusive."
    assert "returns" not in window and "matched" not in found
    assert native["tools"][0]["name"] == "alpha_window"
    assert ran.structured_content == {"from": 2, "to": 2}


async def test_help_reads_what_the_servers_tool_no_longer_does(tmp_path: Path) -> None:
    servers = {
        "alpha": stdio(instructions="Configured alpha usage"),
        "alpha_add": stdio(enabled=False),
    }
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=2)")
        detail = (await client.call_tool("help", {"query": "alpha"})).data
        assert detail["state"] == "ready" and detail["tool_count"] > 0
        assert detail["instructions"] == "Fixture native usage instructions"
        assert detail["configured_instructions"] == "Configured alpha usage"
        names = (await client.call_tool("help", {"query": "alpha", "detail": "names"})).data
        assert names["state"] == "ready" and all(isinstance(t, str) for t in names["tools"])
        # A tool named like a server: help gives the server; the tool's dotted form, the tool.
        clash = (await client.call_tool("help", {"query": "alpha_add"})).data
        assert clash["server"] == "alpha_add" and clash["state"] == "disabled"
        tool = (await client.call_tool("help", {"query": "alpha.add"})).data
        assert tool["call"].startswith("await alpha.add(")
        for action in ["list", "describe"]:
            gone = await client.call_tool(
                "onetool_manage_servers", {"action": action, "name": "alpha"}, raise_on_error=False
            )
            assert gone.is_error and "enable, disable, restart, refresh" in str(gone.content)


async def test_describe_tool_reads_an_unread_server_and_names_an_unavailable_one(
    tmp_path: Path,
) -> None:
    beta_events = tmp_path / "beta.jsonl"
    servers = {
        "alpha": stdio(),
        "beta": stdio(beta_events),
        "off": stdio(enabled=False),
        "broken": {"command": str(tmp_path / "no-such-server")},
    }
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        described = await execute(client, 'return await ot.describe_tool("alpha.add")')
        assert not described.is_error and "alpha.add" in described.content[-1].text
        assert not beta_events.exists(), "only the owning server is read"
        await execute(client, 'return await ot.describe_tool("beta.add")')
        assert beta_events.exists()
        for name, state in [("off.add", "disabled"), ("broken.add", "Server broken is")]:
            failed = await execute(
                client, f'return await ot.describe_tool("{name}")', raise_on_error=False
            )
            text = failed.content[-1].text
            assert failed.is_error and state in text and "Unknown tool" not in text, text
