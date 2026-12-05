"""Clean names, rename rules, wildcard allow lists, kept tool lists and the ot namespace."""

import json
from pathlib import Path
from typing import Any

from test_gateway import eventually, execute, local, stdio

from onetool.names import aliases, clean, rename, shared_prefix, split, unprefixed


def vendor(events: Path | None = None, **overrides: Any) -> dict[str, Any]:
    server = stdio(events, **overrides)
    server["args"] = [*server["args"], "--vendor"]
    return server


def calls(events: Path) -> list[str]:
    return [json.loads(line)["event"] for line in events.read_text().splitlines()]


def dispatched(events: Path) -> list[str]:
    return [event for event in calls(events) if event.startswith("call:")]


def test_clean_rules() -> None:
    names = ["acme_getPage", "acme_list-items", "acme_HTTPStatus"]
    assert clean(names, "clean") == {
        "acme_getPage": "get_page",
        "acme_list-items": "list_items",
        "acme_HTTPStatus": "http_status",
    }
    assert clean(names, "as_is")["acme_list-items"] == "acme_list_items"
    # Two tools keep their verb; a remainder that is not a Python name keeps the prefix.
    assert shared_prefix(["get_weather", "get_forecast"]) == ""
    assert shared_prefix(["x_a", "x_b", "x_1"]) == ""
    assert rename("get_page_children", {"get_page_*": "page_*", "get_*": "x_*"}) == "page_children"
    assert rename("tree", {"get_*": "x_*", "tree": "outline"}) == "outline"


async def test_default_names_are_clean_and_as_is_only_fixes_hyphens(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    servers = {"acme": vendor(events), "raw": vendor(naming="as_is")}
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        found = (
            await client.call_tool("search", {"query": "page", "detail": "names", "limit": 20})
        ).data
        assert {"acme_get_page", "acme_get_page_children", "raw_acme_getPage"} <= set(
            found["tools"]
        )
        assert (await execute(client, 'return await acme.list_items(value="v")')).data == {
            "tool": "acme_list-items",
            "value": "v",
        }
        assert (await execute(client, "return await raw.acme_list_items()")).data["tool"] == (
            "acme_list-items"
        )
        status = await client.call_tool("onetool_get_status", {})
        assert "renamed" not in status.data["servers"]["acme"], "renames are in the detail"
        detail = await client.call_tool("onetool_servers", {"action": "describe", "name": "acme"})
        assert detail.data["renamed"]["get_page"] == "acme_getPage"
        overview = (await client.call_tool("help", {})).structured_content
        # Compact JSON bytes: 1,225 before the overview left out renames and status detail.
        assert len(json.dumps(overview, separators=(",", ":"))) <= 800
        python = await execute(client, 'return await ot.describe_tool("acme.get_page")')
        assert python.data["original_name"] == "acme_getPage"
        assert python.data["call"] == "await acme.get_page()"


async def test_rename_rules_and_old_names_are_refused(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    server = vendor(events, rename={"get_page_*": "page_*", "search": "find"})
    async with local(tmp_path, {"servers": {"acme": server}}) as (client, _, _):
        assert (await execute(client, "return await acme.find()")).data["tool"] == "acme_search"
        names = (await client.call_tool("help", {"query": "acme", "detail": "names"})).data
        assert {"acme_page_children", "acme_find", "acme_get_page"} <= set(names["tools"])
        assert (await execute(client, "return await acme.find()")).data["tool"] == "acme_search"
        before = dispatched(events)
        for code in [
            "return await acme.search()",
            'return await call_tool("acme_search", {})',
            "return await acme.get_page_children()",
        ]:
            refused = await execute(client, code, raise_on_error=False)
            assert refused.is_error and "is now named" in str(refused.content), code
        direct = await client.call_tool("acme_search", {}, raise_on_error=False)
        assert direct.is_error
        assert dispatched(events) == before, "an old name never reaches the server"


def test_fuzzy_aliases_name_exactly_one_tool() -> None:
    former = {"acme": {"acme_search": "search", "acme_getPage": "get_page"}, "gh": {}}
    tools = ["acme_search", "acme_get_page", "gh_get_me"]
    assert aliases(tools, former) == {
        "acme_acme_search": "acme_search",  # The upstream name, or the prefix written again
        "acme_acme_getPage": "acme_get_page",
        "acme_acme_get_page": "acme_get_page",
        "gh_gh_get_me": "gh_get_me",
    }
    # One wrong name for two tools is left out, and so is a wrong name that is a tool.
    clash = {"acme": {"acme_find": "lookup"}}
    assert "acme_acme_find" not in aliases(["acme_find", "acme_lookup"], clash)
    assert aliases(["acme_acme_x", "acme_x"], {"acme": {}}) == {"acme_acme_acme_x": "acme_acme_x"}


async def test_fuzzy_rename_runs_the_one_tool_a_wrong_name_means(tmp_path: Path) -> None:
    """`fuzzy_rename: true`: the upstream name, as a dot call or through call_tool, runs that
    tool once and says what to write; an unknown name still runs nothing."""
    events = tmp_path / "events.jsonl"
    data = {"fuzzy_rename": True, "servers": {"acme": vendor(events)}}
    async with local(tmp_path, data) as (client, _, _):
        for code in [
            "return await acme.acme_search()",
            'return await call_tool("acme_acme_search", {})',
        ]:
            before = len(dispatched(events)) if events.exists() else 0
            ran = await execute(client, code)
            assert ran.data["tool"] == "acme_search", code
            assert dispatched(events)[before:] == ["call:acme_search"], "it ran once"
            assert "write await acme.search()" in ran.content[0].text
        checked = (await client.call_tool("check", {"code": code})).data
        assert not checked["errors"]
        before = dispatched(events)
        for code in ["return await acme.acme_nothing()", "return await acme.acme_search(x=1)"]:
            refused = await execute(client, code, raise_on_error=False)
            assert refused.is_error and "nothing was run" in str(refused.content), code
        assert dispatched(events) == before


async def test_names_that_collide_fail_with_both_originals(tmp_path: Path) -> None:
    server = vendor(rename={"search": "get_page"})
    async with local(tmp_path, {"servers": {"acme": server}}) as (client, _, _):
        result = await execute(client, "return await acme.get_page()", raise_on_error=False)
        text = str(result.content) + str(
            (await client.call_tool("onetool_get_status", {})).data["servers"]["acme"]
        )
        assert result.is_error
        assert "acme_getPage" in text and "acme_search" in text


async def test_wildcard_allow_tools_and_no_dispatch_when_hidden(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    server = vendor(events, allow_tools=["get_*", "acme_announce", "nothing_*"])
    log = tmp_path / "gateway.log"
    servers = {"acme": server, "alpha": stdio(allow_tools=["add"])}
    data = {"servers": servers, "logging": {"file": str(log), "format": "json"}}
    async with local(tmp_path, data) as (client, _, _):
        # allow_tools hides tools only: a server's resources and prompts stay visible.
        await execute(client, "return await alpha.add(a=1, b=2)")
        assert [str(r.uri) for r in await client.list_resources()] == ["fixture://alpha/value"]
        assert [p.name for p in await client.list_prompts()] == ["alpha_greeting"]
        names = await execute(client, 'return await ot.list_tools("acme.*", "names")')
        assert json.loads(names.content[0].text) == [
            "acme_announce",
            "acme_get_page",
            "acme_get_page_children",
        ]
        # A bare server name gives that server's tools; a name that is neither still gives [].
        bare = await execute(client, 'return await ot.list_tools("acme", "names")')
        assert bare.content[0].text == names.content[0].text
        missing = await execute(client, 'return await ot.list_tools("acm", "names")')
        assert json.loads(missing.content[0].text) == []
        for code in [
            "return await acme.delete_page()",
            'return await call_tool("acme_delete_page", {})',
            'return await call_tool("acme_acme_delete_page", {})',
        ]:
            assert (await execute(client, code, raise_on_error=False)).is_error, code
        assert (await client.call_tool("acme_delete_page", {}, raise_on_error=False)).is_error
        assert "call:acme_delete_page" not in calls(events)
        # A tool the server adds later that matches a pattern is exposed after its notice.
        await execute(client, "return await acme.announce()")

        async def exposed() -> bool:
            extra = await execute(client, "return await acme.get_extra()", raise_on_error=False)
            return not extra.is_error and extra.data["tool"] == "acme_get_extra"

        await eventually(exposed)
        status = (await client.call_tool("onetool_get_status", {})).data
        assert "acme: allow_tools matches nothing: nothing_*" in status["warnings"]
    changes = [json.loads(line) for line in log.read_text().splitlines() if "tools_changed" in line]
    assert [(item["server"], item["tool"]) for item in changes] == [("acme", "+get_extra")]


async def test_search_reads_each_server_once_until_told(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"acme": vendor(events)}}) as (client, _, _):
        await client.call_tool("search", {"query": "page"})
        await client.call_tool("search", {"query": "items"})
        assert calls(events).count("list-tools") == 1
        await execute(client, "return await acme.announce()")

        async def found() -> bool:
            hits = await client.call_tool("search", {"query": "extra", "detail": "names"})
            return hits.data.get("tools") == ["acme_get_extra"]

        await eventually(found)
        assert calls(events).count("list-tools") == 2
        for action in [{"action": "refresh"}, {"action": "enable", "name": "acme"}]:
            await client.call_tool("onetool_servers", action)
        assert calls(events).count("list-tools") == 4


async def test_marks_search_filter_and_server_lines(tmp_path: Path) -> None:
    servers = {
        "acme": vendor(description="Pages, read and delete"),
        "off": stdio(enabled=False, description="Never listed"),
    }
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        assert "- acme: Pages, read and delete" in client.instructions
        assert "Never listed" not in client.instructions
        assert "await acme.<tool>(arg=value)" in client.instructions
        assert "server.tool" not in client.instructions
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "await acme.<tool>(arg=value)" in (tools["execute"].description or "")
        hits = (await client.call_tool("search", {"query": "page"})).data["tools"]
        marks = {hit["name"]: hit.get("marks", []) for hit in hits}
        assert marks["acme_delete_page"] == ["destructive"]
        assert marks["acme_get_page"] == ["read_only"]
        assert all(hit["call"].startswith("await acme.") for hit in hits)
        read_only = (
            await client.call_tool(
                "search", {"query": "page", "read_only": True, "detail": "names"}
            )
        ).data["tools"]
        assert "acme_delete_page" not in read_only and "acme_get_page" in read_only
        line = (await client.call_tool("search", {"query": "delete", "detail": "signatures"})).data
        assert line["tools"][0].startswith("await acme.delete_page(value=None) ->")
        assert "[destructive]" in line["tools"][0]


async def test_ot_namespace_matches_the_client_tools(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"acme": vendor()}}) as (client, _, _):
        searched = (await client.call_tool("search", {"query": "page children"})).data
        python = await execute(client, 'return await ot.search("page children")')
        assert python.data == searched
        helped = (await client.call_tool("help", {"query": "acme_search"})).data
        assert (await execute(client, 'return await ot.help("acme_search")')).data == helped
        servers = await execute(client, 'return await ot.list_servers("ac*")')
        assert list(servers.data) == ["acme"]
        status = await execute(client, 'return (await ot.get_status())["state"]')
        assert status.content[0].text == "ok"
        missing = await execute(
            client, 'return await ot.describe_tool("acme.nope")', raise_on_error=False
        )
        assert missing.is_error and "ot.list_tools()" in str(missing.content)
        listed = await execute(
            client, 'return {"names": [t["name"] for t in await ot.list_tools("acme")]}'
        )
        assert "acme_get_page" in listed.data["names"]
        # The noun names are gone, with no aliases.
        for old in ["tools", "servers", "tool_info", "status", "stats"]:
            gone = await execute(client, f"return await ot.{old}()", raise_on_error=False)
            assert gone.is_error, old
        for tool, arguments in [
            ("onetool_status", {}),
            ("onetool_servers", {"action": "status", "name": "acme"}),
            ("onetool_results", {"action": "toc", "handle": "x"}),
        ]:
            assert (await client.call_tool(tool, arguments, raise_on_error=False)).is_error


async def test_a_tool_on_an_unavailable_server_names_the_state(tmp_path: Path) -> None:
    servers = {
        "alpha": stdio(),
        "down": {"transport": "stdio", "command": "/missing/owned-command"},
        "off": stdio(enabled=False),
    }
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        for server in ["down", "off"]:
            code = f"return await {server}.add(a=1, b=2)"
            result = await execute(client, code, raise_on_error=False)
            text = str(result.content)
            assert result.is_error and f"Server {server} is" in text, text
            assert f'onetool_servers(action="enable", name="{server}")' in text


async def test_positional_arguments_follow_the_call_line(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        assert (await execute(client, "return await alpha.add(1, 2)")).data == {"value": 3}
        assert (await execute(client, "return await alpha.add(1, b=5)")).data == {"value": 6}
        for code in ["return await alpha.add(1, 2, 3)", "return await alpha.add(1, a=2)"]:
            refused = await execute(client, code, raise_on_error=False)
            assert refused.is_error and "in this order: a, b" in str(refused.content), code


async def test_batch_entries_accept_name(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        result = await execute(
            client,
            'return await call_tools([{"name": "alpha_add", "arguments": {"a": 1, "b": 2}}])',
        )
        assert json.loads(result.content[0].text)[0]["value"] == {"value": 3}


def test_split_takes_the_longest_server_that_prefixes_the_name() -> None:
    assert split("a_b_add", {"a", "a_b"}) == ("a_b", "add")
    assert split("a_bx_add", {"a", "a_b"}) == ("a", "bx_add")
    # A disabled server is left out by the caller, so its tools fall to the shorter name.
    assert split("a_b_add", {"a"}) == ("a", "b_add")
    for unowned in ["a", "a_b", "zz_add", "onetool_get_status", ""]:
        assert split(unowned, {"a_b", "b"}) is None, unowned
    assert split("a_", {"a"}) == ("a", "")
    assert split("a_1bad", {"a"}) == ("a", "1bad")
    assert unprefixed("a_b_add", "a_b") == "add"


async def test_a_new_prefix_breaking_tool_is_logged(tmp_path: Path) -> None:
    """A tool without the shared prefix renames the others, and says so."""
    data = {
        "servers": {"acme": vendor()},
        "logging": {"file": "runtime/logs/onetool.log", "format": "json"},
    }
    async with local(tmp_path, data) as (client, _, _):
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
