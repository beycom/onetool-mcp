"""Static errors stop side effects; cached check never runs submitted statements."""

import ast
import json
from pathlib import Path

import pytest
from mcp import types as mt
from test_gateway import connected, execute, local, stdio

from onetool.discovery import did_you_mean
from onetool.preflight import (
    add_awaits,
    async_functions,
    bound_names,
    own_misuses,
    prepare,
    references,
)

THIRD_CALLS = [
    "return await alpha.ad(a=1,b=2)",
    'return await call_tool("alpha_typo", {})',
    "return await alpha.add(wrong=1,b=2)",
    'return await call_tools([("alpha_typo",{})])',
]


async def test_static_third_call_stops_before_first_business_call(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, stderr):
        for third in THIRD_CALLS:
            result = await execute(
                client,
                "await alpha.add(a=1,b=2)\nawait alpha.counter()\n" + third,
                raise_on_error=False,
            )
            assert result.is_error and "line 3" in str(result.content), third
            assert "Preflight" in str(result.content), third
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
        assert result.is_error and result.content[-1].text == (
            'Traceback (most recent call last):\n  File "<python-input-0>", line 1\n'
            "    x =\n       ~\nSyntaxError: Expected an expression"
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


CALL_MISTAKES = [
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
]


async def test_call_mistakes_are_named_and_nothing_runs(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        for code, expected in CALL_MISTAKES:
            result = await execute(client, code, raise_on_error=False)
            text = result.content[0].text
            assert result.is_error and expected in text, (code, text)
            assert "did you mean: none" not in text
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
        await execute(client, "return 1", reset=True)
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


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # Rule 1: no await anywhere; every call is awaited where it stands.
        ('ot.help("confluence page")', '(await ot.help("confluence page"))'),
        ("x = alpha.add(a=2, b=3)", "x = (await alpha.add(a=2, b=3))"),
        ('alpha.add(a=2, b=3)["value"]', '(await alpha.add(a=2, b=3))["value"]'),
        ("[alpha.add(a=n, b=1) for n in ids]", "[(await alpha.add(a=n, b=1)) for n in ids]"),
        ('docs_for("fastmcp", "code mode")', '(await docs_for("fastmcp", "code mode"))'),
        ("call_tool('alpha_add', {})", "(await call_tool('alpha_add', {}))"),
        (
            "for n in ids:\n    if n:\n        results.read(h)",
            "for n in ids:\n    if n:\n        (await results.read(h))",
        ),
        ("é = 1; x = alpha.add(a=é,\n  b=1)", "é = 1; x = (await alpha.add(a=é,\n  b=1))"),
        # Rule 2: code that awaits; only a bare statement or a top-level return is awaited.
        ("alpha.add(a=1)\nawait beta.add(a=1)", "(await alpha.add(a=1))\nawait beta.add(a=1)"),
        ("import asyncio\nreturn alpha.add(a=1)", "import asyncio\nreturn (await alpha.add(a=1))"),
        (
            "async def f():\n    alpha.add(a=1)\n    return alpha.add(a=2)",
            "async def f():\n    (await alpha.add(a=1))\n    return alpha.add(a=2)",
        ),
        # Left as written.
        ("task = alpha.add(a=1)\nreturn await task", None),
        ("first = await asyncio.gather(alpha.add(a=1), beta.add(a=2))", None),
        ("return await alpha.add(a=1)", None),
        ("alpha = 1\nalpha.add(a=1)", None),  # A rebound server name is not a tool.
        ("unknown.add(a=1)\nprint(len([]))\nset_format('yaml')", None),
    ],
)
def test_add_awaits(code: str, expected: str | None) -> None:
    servers, tree = {"alpha", "beta"}, ast.parse(code)
    source, refused = add_awaits(code, tree, servers, bound_names(tree), {"docs_for"})
    assert refused == [] and source == (code if expected is None else expected)


def test_add_awaits_refuses_a_call_inside_a_def_and_tracks_async_functions() -> None:
    code = "x = 1\ndef f():\n    return alpha.add(a=1)\ng = lambda: ot.help()"
    tree = ast.parse(code)
    _, refused = add_awaits(code, tree, {"alpha"}, bound_names(tree), set())
    assert [(item["line"], item["column"]) for item in refused] == [(3, 12), (4, 13)]
    # A saved function's name bound again by this code is not awaited.
    code = "docs_for = len\ndocs_for([])"
    tree = ast.parse(code)
    assert add_awaits(code, tree, set(), bound_names(tree), {"docs_for"})[0] == code
    tree = ast.parse("async def a(): pass\nasync def b(): pass\nb = 1\ndef c(): pass")
    assert async_functions(tree) == {"a"}


def test_defaults_and_decorators_run_where_the_def_stands() -> None:
    """A default, keyword default, annotation or decorator runs in the enclosing scope, so
    its call is awaited there; only the body is inside the function."""
    code = (
        "@deco(alpha.add(a=0, b=0))\n"
        "def f(x=alpha.add(a=1, b=2), *, y=alpha.add(a=3, b=4)) -> alpha.add(a=5, b=6):\n"
        "    return alpha.add(a=7, b=8)\n"
        "g = lambda z=alpha.add(a=9, b=9): z"
    )
    tree = ast.parse(code)
    source, refused = add_awaits(code, tree, {"alpha"}, bound_names(tree), set())
    assert [item["line"] for item in refused] == [3]  # The body's call alone.
    assert source.count("(await alpha.add(") == 5


def test_prepare_keeps_a_line_of_spaces_inside_a_string() -> None:
    assert prepare('x = """a\n   \nb"""\nreturn x') == 'x = """a\n   \nb"""\nreturn x'
    assert prepare('    x = """a\n      \n    b"""\n    return x') == 'x = """a\n  \nb"""\nreturn x'
    assert prepare("\tif x:\n\t\treturn 1\n\n\treturn 2") == "if x:\n\treturn 1\n\nreturn 2"


def test_prepare_splits_only_on_python_line_ends() -> None:
    code = 'x = "a\u2028b\x0cc\x85d"\r\nreturn len(x)'
    assert prepare(code) == 'x = "a\u2028b\x0cc\x85d"\nreturn len(x)'


async def test_call_tool_suggestions_use_the_server_tool_form(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        code = 'return await call_tool("alpha.add", {"a": 5, "b": 5})'
        failed = await execute(client, code, raise_on_error=False)
        text = failed.content[0].text
        assert failed.is_error and "did you mean: alpha_add" in text and "alpha.add," not in text
        dotted = await execute(client, "return await alpha.ad(a=1, b=2)", raise_on_error=False)
        assert "did you mean: alpha.add" in dotted.content[0].text


OWN = {"ot.search", "ot.help", "results.read", "results.query", "helpers.load"}
OWN |= {"call_tool", "call_tools", "set_format"}


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ('ot.serch("add")', 'Unknown ot.serch; did you mean: ot.search? help("ot") lists them'),
        ('results.reed("x")', "Unknown results.reed; did you mean: results.read,"),
        ('helpers.lod("web")', "Unknown helpers.lod; did you mean: helpers.load?"),
        ('set_formt("yaml")', "Unknown function set_formt; did you mean: set_format?"),
        ("call_tol('alpha_add', {})", "Unknown function call_tol; did you mean: call_tool?"),
        ("dir(alpha)", 'dir() is not available; ot.list_tools("alpha") lists its tools'),
        ("alpha.add.__doc__", "alpha.add is a tool: call it, as await alpha.add(...)."),
        ("f = alpha.add", 'ot.describe_tool("alpha.add") describes it'),
        # The original slip is still refused; the message names the form that works from data.
        ("return alpha.add", 'keep their names: await call_tool("alpha_add", {...})'),
    ],
)
def test_own_name_mistakes(code: str, message: str) -> None:
    tree = ast.parse(code)
    found = own_misuses(tree, {"alpha"}, bound_names(tree), OWN)
    assert len(found) == 1 and message in found[0]["message"], found


@pytest.mark.parametrize(
    "code",
    [
        "ot = 1\not.serch",
        "def set_formt(x):\n    return x\nset_formt(1)",
        "dir(other)",
        "alpha.add(a=1)",
        "import asyncio\nawait asyncio.gather(alpha.add(a=1), ot.search('x'))",
        "len([1])",
    ],
)
def test_own_names_left_alone(code: str) -> None:
    tree = ast.parse(code)
    assert own_misuses(tree, {"alpha"}, bound_names(tree), OWN) == []
    # A name an earlier execution bound shadows the same way.
    assert own_misuses(ast.parse("ot.serch"), {"alpha"}, {"ot"}, OWN) == []


async def test_an_own_name_typo_stops_the_run_before_any_call(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        code = 'x = alpha.add(a=1, b=2)\not.serch("y")'
        refused = await execute(client, code, raise_on_error=False)
        text = refused.content[0].text
        assert refused.is_error and "Preflight line 2" in text and "ot.search" in text, text
        calls = events.read_text().splitlines() if events.exists() else []
        assert not any(json.loads(line)["event"] == "add" for line in calls)
        checked = (await client.call_tool("check", {"code": code})).data
        assert not checked["valid"] and "Unknown ot.serch" in checked["errors"][0]["message"]


async def test_too_many_positional_arguments_stop_the_run(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        for call in ["alpha.add(1, 2, 3)", "alpha.add(1, a=2)"]:
            code = f"x = alpha.add(a=1, b=1)\n{call}"
            refused = await execute(client, code, raise_on_error=False)
            text = refused.content[0].text
            assert refused.is_error and "Preflight line 2" in text, text
            assert "alpha.add takes at most 2 arguments, in this order: a, b" in text
            assert "nothing was run" in text
            checked = (await client.call_tool("check", {"code": code})).data
            assert not checked["valid"] and "alpha.add takes at most" in str(checked["errors"])
        calls = events.read_text().splitlines() if events.exists() else []
        assert not any(json.loads(line)["event"] == "add" for line in calls)
        # Positional arguments that fit still run, and count toward the required ones.
        assert (await execute(client, "return alpha.add(2, b=3)")).data == {"value": 5}
        missing = await execute(client, "return alpha.add(2)", raise_on_error=False)
        assert missing.is_error and "Missing required argument b for alpha.add" in str(
            missing.content
        )
        # A computed call still reaches the runtime check, under the dotted name.
        spread = await execute(
            client, "args = [1, 2, 3]\nreturn alpha.add(*args)", raise_on_error=False
        )
        assert "alpha.add takes at most 2 arguments" in spread.content[0].text


async def test_a_computed_call_tool_name_suggests_call_tool_names(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        code = 'name = "alpha.add"\nreturn await call_tool(name, {"a": 1, "b": 2})'
        failed = await execute(client, code, raise_on_error=False)
        text = failed.content[0].text
        assert failed.is_error and "did you mean: alpha_add" in text, text
        batch = 'name = "alpha.add"\nreturn await call_tools([(name, {"a": 1, "b": 2})])'
        item = json.loads((await execute(client, batch)).content[-1].text)[0]
        assert "did you mean: alpha_add" in item["error"], item


async def test_a_default_argument_calls_its_tool_once(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        code = "def f(x=alpha.add(a=1, b=2)):\n    return x\nreturn f()"
        assert json.loads((await execute(client, code)).content[-1].text) == {"value": 3}
        text = await execute(client, 'x = "a\u2028b"\nreturn len(x)')
        assert text.content[-1].text == "3"
    added = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert added.count("add") == 1


async def test_review_refusals_are_counted_and_worded(tmp_path: Path) -> None:
    """A call inside a def counts as a stumble; a tool without parameters says so."""
    (tmp_path / "helpers").mkdir()
    (tmp_path / "helpers/latin.py").write_bytes(b"NAME = '\xe9'\n")  # Not UTF-8.
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, "kept = 1")
        refused = await execute(
            client, "def f():\n    return alpha.add(a=1, b=2)\nreturn f()", raise_on_error=False
        )
        assert refused.is_error and "cannot be awaited there" in refused.content[0].text
        counter = await execute(client, "return alpha.counter(1)", raise_on_error=False)
        assert "alpha.counter takes no positional arguments" in counter.content[0].text
        latin = await execute(client, 'helpers.load("latin")', raise_on_error=False)
        assert "helpers/latin.py cannot be read; nothing was run" in latin.content[0].text
        # The session survives the refused load.
        assert (await execute(client, "return kept")).content[-1].text == "1"
        usage = json.loads((await execute(client, "return ot.get_usage()")).content[-1].text)
    assert usage["stumbles"].get("call_in_def") == 1
