"""Static errors stop side effects; cached check never runs submitted statements."""

import ast
import json
from pathlib import Path

import pytest
from mcp import types as mt
from test_gateway import connected, execute, local, stdio

from onetool.discovery import did_you_mean
from onetool.preflight import bound_names, references


@pytest.mark.parametrize(
    "third",
    [
        "return await alpha.ad(a=1,b=2)",
        'return await call_tool("alpha_typo", {})',
        "return await alpha.add(wrong=1,b=2)",
        'return await call_tools([("alpha_typo",{})])',
    ],
)
async def test_static_third_call_stops_before_first_business_call(
    tmp_path: Path, third: str
) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, stderr):
        result = await execute(
            client,
            "await alpha.add(a=1,b=2)\nawait alpha.counter()\n" + third,
            raise_on_error=False,
        )
        assert result.is_error and "line 3" in str(result.content)
        assert "Preflight" in str(result.content)
        observed = [json.loads(line)["event"] for line in events.read_text().splitlines()]
        assert set(observed) <= {"start", "handshake", "list-tools"}
        assert "alpha_typo" not in stderr.read_text() and "wrong=1" not in stderr.read_text()


async def test_check_is_cached_nonexecuting_and_computed_calls_run(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):

        async def check(code: str):
            result = await client.session.send_request(
                mt.CallToolRequest(
                    params=mt.CallToolRequestParams(name="check", arguments={"code": code})
                ),
                mt.CallToolResult,
            )
            assert not result.is_error
            return result.structured_content

        first = await check("while True:\n    pass\nimport subprocess\nawait alpha.add(a=1,b=2)")
        assert not events.exists()
        assert first["catalog"]["unknown_servers"] == ["alpha"]
        assert first["warnings"] and "Provisional" in first["syntax"]
        await client.call_tool("onetool_manage_servers", {"action": "enable", "name": "alpha"})
        before = events.read_text()
        bad = await check("await alpha.add(a=1,b=2)\nreturn await alpha.typo()")
        assert not bad["valid"] and bad["errors"][0]["line"] == 2
        assert bad["catalog"]["age_seconds"]["alpha"] >= 0
        computed = 'name="alpha_add"\nargs={"a":2,"b":3}\nreturn await call_tool(name,args)'
        advisory = await check(computed)
        assert advisory["valid"] and advisory["warnings"]
        assert events.read_text() == before  # no refresh, worker or business call from check
        assert (await execute(client, computed)).data == {"value": 5}
        shadowed = 'alpha={"x":1}\nreturn alpha.get("x")'
        assert (await check(shadowed))["warnings"]
        assert (await execute(client, shadowed)).content[0].text == "1"
        syntax = await check("x =")
        assert not syntax["valid"] and syntax["errors"][0]["line"] == 1


async def test_native_syntax_failure_has_no_upstream_activity(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        result = await client.session.send_request(
            mt.CallToolRequest(
                params=mt.CallToolRequestParams(
                    name="execute",
                    arguments={"code": "x ="},
                )
            ),
            mt.CallToolResult,
        )
        assert result.is_error and (
            "line 1" in str(result.content) or "submitted.py:1" in str(result.content)
        )
        assert not events.exists()


def test_static_walk_leaves_computed_and_shadowed_names_unresolved() -> None:
    tree = ast.parse('alpha={}\nalpha.get("a")\ncall_tool(name, args)')
    calls = references(tree, {"alpha"}, bound_names(tree))
    assert len(calls) == 2 and all(name is None for _, name, _ in calls)


async def test_valid_python_is_never_reported_as_an_unknown_tool(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        # Monty itself lacks with_traceback; the point is that preflight lets it run.
        caught = await execute(
            client,
            "try:\n    1 / 0\nexcept Exception as e:\n    return e.with_traceback(None) is e",
            raise_on_error=False,
        )
        assert "Preflight" not in str(caught.content) and "Unknown tool" not in str(caught.content)
        assert "with_traceback" in str(caught.content)
        matched = await execute(
            client,
            'match {"k": "text"}:\n    case {"k": value}:\n        return value.upper()',
        )
        assert "TEXT" in str(matched.content)
        missing = await execute(client, 'return json.dumps({"a": 1})', raise_on_error=False)
        text = str(missing.content)
        assert missing.is_error and "NameError" in text and "json" in text
        assert "Unknown tool" not in text and "Preflight" not in text
        typo = await execute(client, "return await alhpa.add(a=1, b=2)", raise_on_error=False)
        assert typo.is_error and "Unknown tool alhpa_add" in str(typo.content)
        assert "alpha.add" in str(typo.content)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("return await alpha.echo()", "Missing required argument value for alpha.echo; nothing"),
        ('return await call_tool("alpha_add", {"a": 1})', "Missing required argument b for"),
        (
            'return await call_tool("onetool_reload", {})',
            "onetool_reload is an MCP tool for the client, not callable from Python",
        ),
        (
            'return await call_tool("onetool_read_results", {"action": "list"})',
            "stored results are await results.<action>(...)",
        ),
        (
            'return await gamma.echo(value="x")',
            "gamma is not a configured server; configured servers: alpha",
        ),
    ],
)
async def test_call_mistakes_are_named_and_nothing_runs(
    tmp_path: Path, code: str, expected: str
) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        result = await execute(client, code, raise_on_error=False)
    text = result.content[0].text
    assert result.is_error and expected in text and "did you mean: none" not in text
    lines = events.read_text().splitlines() if events.exists() else []
    assert {json.loads(line)["event"] for line in lines} <= {"start", "handshake", "list-tools"}


def test_no_suggestion_leaves_out_the_did_you_mean_clause() -> None:
    assert did_you_mean([]) == ""
    assert did_you_mean(["alpha.add", "alpha.echo"]) == "did you mean: alpha.add, alpha.echo? "


async def test_positional_and_spread_calls_skip_the_required_check(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        positional = await execute(client, "return await alpha.add(1, 2)")
        spread = await execute(client, 'args = {"a": 1, "b": 2}\nreturn await alpha.add(**args)')
        typed = await execute(client, 'return await alpha.add(a="x", b=1)', raise_on_error=False)
    assert positional.data == spread.data == {"value": 3}
    assert typed.is_error and "errors.pydantic.dev" not in str(typed.content)


async def test_a_name_bound_earlier_in_the_session_shadows_a_server(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, 'alpha = {"x": 1}\nreturn 1')
        assert (await execute(client, 'return alpha.get("x")')).content[0].text == "1"
        await client.call_tool("execute", {"code": "return 1", "reset": True})
        reset = await execute(client, 'return alpha.get("x")', raise_on_error=False)
    assert reset.is_error and "Unknown tool alpha.get" in reset.content[0].text


async def test_nesting_too_deep_to_parse_is_a_syntax_error(tmp_path: Path) -> None:
    deep = "return " + "(" * 5000 + "1" + ")" * 5000
    async with connected(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        checked = (await client.call_tool("check", {"code": deep})).structured_content
        ran = await execute(client, deep, raise_on_error=False)
    assert checked is not None and not checked["valid"]
    assert checked["errors"][0]["message"].startswith("Provisional syntax error")
    assert ran.is_error
