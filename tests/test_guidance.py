"""Client hints, tool allowlists, success logging and corrective guidance, via a real client."""

import json
import logging
from pathlib import Path
from typing import Any

import yaml
from test_gateway import execute, local, stdio

from onetool.config import load_config
from onetool.diagnostics import Identity, Redactor
from onetool.gateway import Gateway
from onetool.results import ACTIONS
from onetool.sandbox import MODULES, PROBED, UNSUPPORTED, lookups, utils


async def test_client_hints_and_read_only_annotations(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) >= {"search", "execute", "help", "check", "onetool_get_status"}
    assert "get_schema" not in tools
    # Only execute and search load up front; Claude Code's tool search finds the rest.
    for name, tool in tools.items():
        loaded = (tool.meta or {}).get("anthropic/alwaysLoad")
        assert loaded is (True if name in {"execute", "search"} else None), name
    for name in ["execute", "onetool_read_results"]:
        assert tools[name].meta["anthropic/maxResultSizeChars"] == 65536
    for name in ["search", "help", "check", "onetool_get_status", "onetool_read_results"]:
        assert tools[name].annotations and tools[name].annotations.read_only_hint is True, name
    for name in ["onetool_manage_servers", "onetool_manage_results"]:
        assert tools[name].annotations is None or not tools[name].annotations.read_only_hint
    assert tools["execute"].annotations is None or not tools["execute"].annotations.read_only_hint
    assert "return` selects the answer" in (tools["execute"].description or "")


async def test_client_hints_switch_off(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}, "client_hints": False}) as (client, _, _):
        tools = await client.list_tools()
    assert not any("anthropic/alwaysLoad" in (tool.meta or {}) for tool in tools)


async def test_successful_calls_are_logged_at_info(tmp_path: Path) -> None:
    log = tmp_path / "gateway.log"
    data = {"servers": {"alpha": stdio()}, "logging": {"file": str(log), "format": "json"}}
    code = 'a = await alpha.add(a=1, b=2)\nreturn await alpha.echo(value="seeded-argument-value")'
    async with local(tmp_path, data) as (client, _, _):
        await client.call_tool("execute", {"code": code})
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
    async with local(quiet, data) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=2)")
    assert "tool_completed" not in quiet_log.read_text()


async def test_help_shows_what_python_receives(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, "return await alpha.add(a=1, b=2)")  # Connect the lazy server.
        square = (await client.call_tool("help", {"query": "alpha_square"})).data
        echo = (await client.call_tool("help", {"query": "alpha_echo"})).data
        overview = (await client.call_tool("help", {})).data
        # A wrapped result arrives as its value, so help shows the value's type.
        assert square["returns"] == "integer"
        assert (await execute(client, "return await alpha.square(n=3)")).content[-1].text == "9"
        assert "returns" not in echo
        assert any(rule.startswith("return selects the answer") for rule in overview["rules"])
        assert any(rule.startswith("a tool with no declared return") for rule in overview["rules"])


async def test_subset_matches_monty_status_and_docs(tmp_path: Path) -> None:
    docs = (Path(__file__).parents[1] / "docs/learn/python.md").read_text()
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        for feature, entry in UNSUPPORTED.items():
            result = await execute(client, entry.snippet, raise_on_error=False)
            assert result.is_error, f"{feature} now works; update UNSUPPORTED and docs"
            assert feature in docs, feature
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
    assert status["sandbox"]["unsupported"] == sorted(UNSUPPORTED)
    imports = status["sandbox"]["imports"]
    assert {name for name in PROBED if imports[name]} == set(MODULES), "update MODULES and PROBED"


ERRORS = {
    "unknown tool": ('return await call_tool("alpha_ad", {})', "Find exact names with search"),
    "bad argument": (
        "return await alpha.add(a=1, c=2)",
        'Required: a, b. await ot.describe_tool("alpha.add")',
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
    "timeout": ("while True:\n    pass", "no tool call was dispatched, so no outcome is unknown"),
    "no value key": (
        'item = await alpha.counter()\nreturn item["value"]',
        "there is no `value` key",
    ),
}


async def test_errors_name_the_fix(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "execution": {"max_tool_calls": 2, "timeout_seconds": 2}}
    async with local(tmp_path, data) as (client, _, _):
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
    'return await list_tools("github")': "write await ot.list_tools(",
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
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        for code, fix in CALL_FORMS.items():
            result = await execute(client, code, raise_on_error=False)
            text = str(result.content)
            assert result.is_error and fix in text, (code, text)
            assert "nothing was run" in text, (code, text)


def test_an_optional_return_names_its_type() -> None:
    from fastmcp.tools import Tool

    from onetool.cache import return_shape

    def maybe() -> str | None:
        return None

    assert return_shape(Tool.from_function(maybe)) == "string?"


def test_every_own_function_is_described(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"version": 4, "servers": {}}))
    gateway = Gateway(load_config(path), logging.getLogger("test"), Redactor(()), Identity())
    own = gateway.own_functions
    expected = {f"ot.{name}" for name in lookups(gateway)}
    expected |= {f"ot_util.{name}" for name in utils(gateway)}
    expected |= {"helpers.list", "helpers.load"}
    expected |= {f"results.{action}" for action in ACTIONS}
    expected |= {"call_tool", "call_tools", "set_format"}
    # Read from the functions themselves, so a new one cannot be added without a description.
    assert set(own) == expected
    for name, item in own.items():
        assert item["description"] and item["call"].split("(")[0].endswith(name), name


async def test_help_and_describe_tool_describe_own_functions(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):

        async def help(query: str) -> Any:
            return (await client.call_tool("help", {"query": query})).data

        listed = await help("ot")
        assert {item["name"] for item in listed["functions"]} >= {"ot.search", "ot.parse"}
        assert all(item["name"].startswith("ot.") for item in listed["functions"])
        stored = await help("results")
        assert "await results.query(handle, expression)" in [
            item["call"] for item in stored["functions"]
        ]
        assert await help("ot.search") == {
            "name": "ot.search",
            "call": "await ot.search(query, detail='default', limit=8, read_only=False)",
            "returns": "dict[str, Any]",
            "description": "Find tools by task, as the search tool does; "
            "each hit has its exact call line.",
        }
        assert (await help("set_format"))["call"] == "set_format(value)"
        assert "concurrency=4" in (await help("call_tools"))["call"]
        grep = (await help("results.grep"))["call"]
        assert "pattern, limit=100, context=0" in grep and "pattern=None" not in grep
        # Inside Python too, by exact name; search stays a search of server tools.
        code = 'return [ot.describe_tool("results.query")["call"], ot.help("call_tools")["name"]]'
        assert json.loads((await execute(client, code)).content[-1].text) == [
            "await results.query(handle, expression)",
            "call_tools",
        ]
        found = (await client.call_tool("search", {"query": "search", "detail": "names"})).data
        assert not any(name.startswith("ot.") for name in found.get("tools", []))
        missing = await execute(client, 'return ot.describe_tool("ot.nope")', raise_on_error=False)
        assert missing.is_error and "Unknown function ot.nope" in missing.content[0].text
        assert "ot.parse" in missing.content[0].text
        overview = await help("")
        assert any('help("ot")' in rule for rule in overview["rules"])
