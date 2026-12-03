"""Client hints, tool allowlists, success logging and corrective guidance, via a real client."""

import json
from pathlib import Path

from test_gateway import connected, execute, stdio

from onetool.sandbox import MODULES, PROBED, UNSUPPORTED


async def test_client_hints_and_read_only_annotations(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) >= {"search", "execute", "help", "check", "onetool_status"}
    assert "get_schema" not in tools
    for name, tool in tools.items():
        assert (tool.meta or {}).get("anthropic/alwaysLoad") is True, name
    for name in ["execute", "onetool_results"]:
        assert tools[name].meta["anthropic/maxResultSizeChars"] == 65536
    for name in ["search", "help", "check", "onetool_status"]:
        assert tools[name].annotations and tools[name].annotations.read_only_hint is True, name
    assert tools["execute"].annotations is None or not tools["execute"].annotations.read_only_hint
    assert "return` selects the answer" in (tools["execute"].description or "")


async def test_client_hints_switch_off(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}, "client_hints": False}) as (client, _, _):
        tools = await client.list_tools()
    assert not any("anthropic/alwaysLoad" in (tool.meta or {}) for tool in tools)


async def test_allow_tools_exposes_only_named_tools(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    server = stdio(events, allow_tools=["add", "echo", "change_catalog", "not_offered"])
    async with connected(tmp_path, {"servers": {"alpha": server}}) as (client, _, _):
        assert (await execute(client, "return await alpha.add(a=1, b=2)")).data == {"value": 3}
        detail = (await client.call_tool("help", {"query": "alpha", "detail": "names"})).data
        assert sorted(detail["tools"]) == [
            "alpha_add",
            "alpha_change_catalog",
            "alpha_echo",
        ]
        for code in [
            "return await alpha.append_once()",
            'return await call_tool("alpha_append_once", {})',
        ]:
            refused = await execute(client, code, raise_on_error=False)
            assert refused.is_error and "append_once" in str(refused.content)
        direct = await client.call_tool("alpha_append_once", {}, raise_on_error=False)
        assert direct.is_error
        await execute(client, "return await alpha.change_catalog(enabled=True)")
        detail = (await client.call_tool("help", {"query": "alpha", "detail": "names"})).data
        assert "alpha_dynamic" not in str(detail)
        assert [str(r.uri) for r in await client.list_resources()] == ["fixture://alpha/value"]
        assert [p.name for p in await client.list_prompts()] == ["alpha_greeting"]
        status = (await client.call_tool("onetool_status", {})).data
        assert "alpha: allow_tools matches nothing: not_offered" in status["warnings"]
    assert "append" not in events.read_text().replace("list-tools", "")


async def test_successful_calls_are_logged_at_info(tmp_path: Path) -> None:
    log = tmp_path / "gateway.log"
    data = {"servers": {"alpha": stdio()}, "logging": {"file": str(log), "format": "json"}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(
            client,
            'a = await alpha.add(a=1, b=2)\nreturn await alpha.echo(value="seeded-argument-value")',
        )
    records = [json.loads(line) for line in log.read_text().splitlines()]
    tools = [r for r in records if r["event"] == "tool_completed"]
    executions = [r for r in records if r["event"] == "execution_completed"]
    assert len(tools) == 2 and len(executions) == 1
    assert {r["severity"] for r in tools + executions} == {"INFO"}
    assert {r["request_id"] for r in tools} == {executions[0]["request_id"]}
    assert "seeded-argument-value" not in log.read_text()

    quiet = tmp_path / "quiet"
    quiet_log = tmp_path / "quiet.log"
    data = {"servers": {"alpha": stdio()}, "logging": {"file": str(quiet_log), "level": "WARNING"}}
    async with connected(quiet, data) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=2)")
    assert "tool_completed" not in quiet_log.read_text()


async def test_help_shows_what_python_receives(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=2)")  # Connect the lazy server.
        square = (await client.call_tool("help", {"query": "alpha_square"})).data
        echo = (await client.call_tool("help", {"query": "alpha_echo"})).data
        overview = (await client.call_tool("help", {})).data
        assert square["returns"] == 'dict: {"result": integer}'
        assert (await execute(client, "return await alpha.square(n=3)")).data == {"result": 9}
        assert echo["returns"].startswith("not declared")
        assert not echo["returns"].startswith("str")
        assert any(rule.startswith("return selects the answer") for rule in overview["rules"])


async def test_subset_matches_monty_status_and_docs(tmp_path: Path) -> None:
    docs = (Path(__file__).parents[1] / "docs/python.md").read_text()
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        for feature, entry in UNSUPPORTED.items():
            result = await execute(client, entry.snippet, raise_on_error=False)
            assert result.is_error, f"{feature} now works; update UNSUPPORTED and docs"
            assert feature in docs, feature
        status = (await client.call_tool("onetool_status", {})).data
    assert status["sandbox"]["unsupported"] == sorted(UNSUPPORTED)
    imports = status["sandbox"]["imports"]
    assert {name for name in PROBED if imports[name]} == set(MODULES), "update MODULES and PROBED"


ERRORS = {
    "unknown tool": ('return await call_tool("alpha_ad", {})', "Find exact names with search"),
    "bad argument": (
        "return await alpha.add(a=1, c=2)",
        'Required: a, b. ot.tool_info("alpha.add")',
    ),
    "built-in subclass": ("class E(Exception): pass", "Subclass only your own classes"),
    "super": (
        "class A:\n    def f(self): return 1\n"
        "class B(A):\n    def f(self): return super().f()\nB().f()",
        "Call the base method directly",
    ),
    "decorator": ("class A:\n    @property\n    def p(self): return 1", "Use a plain method"),
    "generator": ("def g():\n    yield 1", "Build and return a list"),
    "del": ("d = {1: 2}\ndel d[1]", "dict.pop()"),
    "module": ("import textwrap", "Modules that import: json"),
    "partial module": ("from collections import OrderedDict", "Monty implements only part"),
    "budget": (
        "for i in range(3):\n    await alpha.add(a=1, b=i)",
        "Tool call limit of 2 reached; this call was not dispatched",
    ),
    "timeout": ("while True:\n    pass", "outcomes are unknown. Do not replay"),
    "wrapped result": (
        "n = await alpha.square(n=3)\nreturn n.bit_length()",
        'take ["result"] first',
    ),
    "no value key": (
        'item = await alpha.counter()\nreturn item["value"]',
        "there is no `value` key",
    ),
}


async def test_errors_name_the_fix(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "execution": {"max_tool_calls": 2, "timeout_seconds": 2}}
    async with connected(tmp_path, data) as (client, _, _):
        # Start the server outside the 2-second execution deadline the cases share.
        await client.call_tool("search", {"query": "add"})
        for case, (code, fix) in ERRORS.items():
            result = await execute(client, code, raise_on_error=False)
            assert result.is_error and fix in str(result.content), (case, str(result.content))
        plain = await execute(client, "return dir([])", raise_on_error=False)
        text = str(plain.content)
        assert "NameError" in text and "dir" in text
        assert "search" not in text and "suggestions" not in text


# Call forms real models wrote (navigator G005), verbatim, with what the error must say.
CALL_FORMS = {
    'r = await github_get_latest_release(owner="modelcontextprotocol", repo="python-sdk")': (
        "await github.get_latest_release("
    ),
    "return await server.github.get_me()": "drop `server.`; write await github.get_me(",
    "return await server.github_get_me()": "drop `server.`; write await github.get_me(",
    'tools = await search("github release")': "await ot.search(",
    'return await context7_resolve_library_id(query="x", libraryName="y")': (
        "await context7.resolve_library_id("
    ),
    "result = await server.planetscale.planetscale_list_organizations()": (
        "await planetscale.planetscale_list_organizations("
    ),
    "return await github_add(a=1, b=2)": "write await github.add(a=..., b=...)",
    "return await server.add(a=1, b=2)": "`server` stands for a configured server name",
}


async def test_call_form_mistakes_state_the_right_form(tmp_path: Path) -> None:
    servers = {"github": stdio(), "context7": stdio(), "planetscale": stdio()}
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        for code, fix in CALL_FORMS.items():
            result = await execute(client, code, raise_on_error=False)
            text = str(result.content)
            assert result.is_error and fix in text, (code, text)
            assert "nothing was run" in text, (code, text)
