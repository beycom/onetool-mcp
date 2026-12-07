"""OneTool-owned sandbox behavior through the real gateway/fixture protocol."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml
from fastmcp.exceptions import ToolError
from test_gateway import connected, eventually, execute, local, stdio

from onetool.preflight import prepare
from onetool.results import safe_value
from onetool.sandbox import Execution, Presentation, parse


def test_prepare_retains_lines_and_inner_fences() -> None:
    assert prepare('```python\n    x = "```"\n    return x\n```') == '\nx = "```"\nreturn x\n'
    with pytest.raises(ToolError, match="empty"):
        prepare("```py\n\n```")
    # A leading __ot, then a fence or inline backticks, as a user types them.
    assert prepare("__ot return 1") == "return 1"
    assert prepare("__ot x = 1\nreturn x") == "x = 1\nreturn x"
    assert prepare("__ot\n```python\nx = 1\nreturn x\n```") == "\n\nx = 1\nreturn x\n"
    assert prepare("  __ot\nx = 1\nreturn x") == "\nx = 1\nreturn x"
    assert prepare("__ot `return 1`") == "return 1"
    assert prepare("`return 1`") == "return 1"
    assert prepare("__onetool return 1") == "__onetool return 1"
    assert prepare("__ot\n```sh\nls\n```") == "\n```sh\nls\n```"
    for empty in ["__ot", "__ot\n```python\n```"]:
        with pytest.raises(ToolError, match="empty"):
            prepare(empty)
    assert safe_value({"nan": float("nan"), "set": {1}, "surrogate": "\ud800"}) == {
        "nan": "nan",
        "set": "{1}",
        "surrogate": "?",
    }


def test_execution_guard_settles_host_calls() -> None:
    """Every host function runs through one guard: a call still running when the execution
    settles is cancelled, and no call starts after it."""

    async def scenario() -> None:
        config = SimpleNamespace(model=SimpleNamespace(execution=SimpleNamespace(max_tool_calls=5)))
        current = Execution(cast(Any, SimpleNamespace(config=config)), Presentation(1024))
        started = asyncio.Event()

        async def slow() -> None:
            started.set()
            await asyncio.sleep(60)

        task = asyncio.create_task(current.guarded(slow, "slow")())
        await started.wait()
        assert len(current.pending) == 1
        await current.settle()
        assert task.cancelled() and not current.pending and current.unawaited == ["slow"]
        with pytest.raises(TypeError):
            current.guarded(slow)(1)  # A wrong argument count fails at the call.
        with pytest.raises(asyncio.CancelledError):
            await current.guarded(slow)()
        with pytest.raises(asyncio.CancelledError):
            current.set_format("json")

    asyncio.run(scenario())


async def test_a_call_without_await_is_reported_never_repeated(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):

        def runs(event: str) -> int:
            return [json.loads(line)["event"] for line in events.read_text().splitlines()].count(
                event
            )

        awaited = await execute(client, "return await alpha.add(a=1, b=2)")
        assert [item.text for item in awaited.content] == ['{"value":3}']
        added = runs("add")

        # In code that uses await or async, a call assigned and never awaited keeps the
        # report: the value comes back, with the call named.
        marker = "async def unused():\n    pass\n"
        result = await execute(client, marker + "x = alpha.add(a=1, b=2)\nreturn 1")
        notice, value = (item.text for item in result.content)
        assert value == "1" and not result.is_error
        assert "Unfinished: alpha.add" in notice and "outcome is unknown" in notice
        # A call inside a returned list or dict is no result.
        code = marker + "return [alpha.add(a=1, b=2), {'k': alpha.add(a=3, b=4)}]"
        returned = await execute(client, code, raise_on_error=False)
        text = returned.content[0].text
        assert returned.is_error and "alpha.add" in text and "outcome is unknown" in text
        assert "external_future" not in text
        # OneTool never repeats one: none ran more than the code started.
        await asyncio.sleep(0.3)
        assert runs("add") - added <= 3

        # One that reached the server is cancelled with the run, not left running.
        code = "x = alpha.delay(seconds=30)\nawait alpha.add(a=1, b=1)\nreturn 1"
        slow = await execute(client, code)
        assert "Unfinished: alpha.delay" in slow.content[0].text
        await eventually(
            lambda: asyncio.sleep(0, runs("delay-start") == 1 == runs("delay-cancelled"))
        )

        # A failed gather leaves its other calls running: awaited, yet unfinished.
        code = "import asyncio\nreturn await asyncio.gather(alpha.delay(seconds=2), alpha.fail())"
        failed = await execute(client, code, raise_on_error=False)
        text = "\n".join(item.text for item in failed.content)
        assert failed.is_error and "fixture deliberate error" in text, text
        assert "Unfinished: alpha.delay" in text and "outcome is unknown" in text
        assert "Not awaited" not in text
        await eventually(lambda: asyncio.sleep(0, runs("delay-cancelled") == 2))


async def test_calls_run_without_await(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):

        def runs() -> int:
            if not events.exists():
                return 0
            return [json.loads(line)["event"] for line in events.read_text().splitlines()].count(
                "add"
            )

        async def value(code: str) -> Any:
            result = await execute(client, code)
            assert not result.is_error and "Unfinished" not in str(result.content), code
            return json.loads(result.content[-1].text)

        # Rule 1: no await anywhere, so every call is awaited in order, each run once.
        chain = 'x = alpha.add(a=2, b=3)\ny = alpha.add(a=x["value"], b=1)\nreturn y'
        assert await value(chain) == {"value": 6} and runs() == 2
        assert await value("[alpha.add(a=n, b=1)['value'] for n in [1, 2]]") == [2, 3]
        assert await value("alpha.add(a=1, b=1)") == {"value": 2}
        # A call inside a def cannot be awaited there: refused, nothing run.
        refused = await execute(
            client, "def f():\n    return alpha.add(a=1, b=2)\nreturn 1", raise_on_error=False
        )
        text = refused.content[0].text
        assert refused.is_error and "Preflight line 2" in text and "async def" in text
        assert runs() == 5
        # An error on a rewritten line names that line of the submitted code.
        failed = await execute(
            client, "a = 1\nb = alpha.add(a=1, b=2)['missing']", raise_on_error=False
        )
        assert failed.is_error and "line 2" in failed.content[0].text

        # A coroutine of the code's own function reaching the answer never ran: an error.
        await execute(client, "async def adds():\n    return await alpha.add(a=1, b=1)")
        before = runs()
        for code in ["a2 = adds\nreturn a2()", "a2 = adds\nreturn {'k': [a2()]}"]:
            held = await execute(client, code, raise_on_error=False)
            text = held.content[0].text
            assert held.is_error and "adds(...)" in text and "never ran" in text, text
        assert runs() == before
        # A saved async def is called without await; rebound to a plain function, it is not.
        await execute(
            client, "async def twice(n):\n    return (await alpha.add(a=n, b=n))['value']"
        )
        assert await value("return twice(4)") == 8
        await execute(client, "def twice(n):\n    return n")
        assert await value("return twice(3)") == 3

        # Rule 2: with await elsewhere, only a bare statement call is awaited.
        before = runs()
        assert await value("alpha.add(a=1, b=1)\nreturn await alpha.add(a=2, b=2)") == {"value": 4}
        assert runs() - before == 2
        gather = (
            "import asyncio\n"
            "first, second = await asyncio.gather(alpha.add(a=1, b=2), alpha.add(a=3, b=4))\n"
            "return [first, second]"
        )
        assert await value(gather) == [{"value": 3}, {"value": 7}]
        assert await value("task = alpha.add(a=1, b=2)\nreturn await task") == {"value": 3}

        checked = await client.call_tool("check", {"code": chain})
        assert checked.data["valid"] is True
        checked = await client.call_tool("check", {"code": "f = lambda: alpha.add(a=1, b=2)"})
        assert checked.data["valid"] is False and "async def" in str(checked.data["errors"])


async def test_wrapped_results_arrive_as_their_value(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):

        async def value(code: str) -> Any:
            result = await execute(client, code)
            assert not result.is_error, result.content
            return json.loads(result.content[-1].text)

        # A typed scalar, list or string is the value itself, as FastMCP's Client .data gives.
        code = (
            "n = alpha.square(n=3)\n"
            "return [n + 1, alpha.squares(n=3), alpha.upper(value='a'), type(n).__name__]"
        )
        assert await value(code) == [10, [1, 4, 9], "A", "int"]
        batch = await value('return call_tools([("alpha_square", {"n": 4})])')
        assert batch[0]["status"] == "ok" and batch[0]["value"] == 16
        # A plain object that happens to hold one "result" key has no marker: unchanged.
        assert await value('return alpha.boxed(value="x")') == {"result": "x"}
        # An error stays an error.
        failed = await execute(client, "return alpha.fail()", raise_on_error=False)
        assert failed.is_error
        # Discovery shows the value's type, not a wrapper.
        shown = await value('return [ot.describe_tool("alpha.squares")["returns"]]')
        assert shown == ["integer[]"]


def test_parse_rules() -> None:
    envelope = {
        "content": [
            {"type": "text", "text": '{"a": 1}'},
            {"type": "resource", "resource": {"uri": "file:///x", "text": '{"b": 2}'}},
            {"type": "image", "data": "AAAA"},
        ]
    }
    cases: list[tuple[Any, Any]] = [
        ('{"a": 1}', {"a": 1}),
        ("[1, 2]", [1, 2]),
        ('{"a": 1}\n\n{"a": 2}\n', [{"a": 1}, {"a": 2}]),
        ('{"a": 1}\nnot json', '{"a": 1}\nnot json'),
        ({"content": [{"type": "text", "text": "[3]"}]}, [3]),
        (envelope, [{"a": 1}, {"b": 2}]),
        ({"content": [{"type": "image", "data": "AAAA"}]}, None),
        ({"content": [{"text": "1"}]}, None),
        ({"content": []}, None),
        ({"a": 1}, None),
        ("plain words", None),
        ("", None),
        (None, None),
        ("[" * 100_000, None),
    ]
    for value, expected in cases:
        assert parse(value) == (value if expected is None else expected), value


async def test_ot_parse_is_a_local_helper(tmp_path: Path) -> None:
    data = {"execution": {"max_tool_calls": 5}, "servers": {"alpha": stdio()}}
    async with local(tmp_path, data) as (client, _, _):
        code = "return ot.parse(alpha.echo(value='{\"a\": 1}'))"
        assert json.loads((await execute(client, code)).content[-1].text) == {"a": 1}
        # Not a tool call: far more parses than max_tool_calls allows tool calls.
        code = "return sum(len(ot.parse('[1, 2]')) for _ in range(150))"
        assert (await execute(client, code)).content[-1].text == "300"
        # A 1 MB JSON-lines string parses in one call.
        code = (
            "line = '{\"id\": 1, \"title\": \"' + 'x' * 80 + '\"}'\n"
            "rows = ot.parse('\\n'.join([line] * 10500))\n"
            "return [len(rows), rows[-1]['id']]"
        )
        assert json.loads((await execute(client, code)).content[-1].text) == [10500, 1]


async def test_ot_prefix_runs_the_typed_code(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):

        def runs() -> int:
            if not events.exists():
                return 0
            return [json.loads(line)["event"] for line in events.read_text().splitlines()].count(
                "add"
            )

        for code in [
            "__ot alpha.add(a=2, b=3)",
            "__ot\n```python\nx = alpha.add(a=2, b=3)\nreturn x\n```",
            "__ot\nx = alpha.add(a=2, b=3)\nreturn x",
            "__ot x = alpha.add(a=2, b=3)\nreturn x",
            "__ot `alpha.add(a=2, b=3)`",
        ]:
            before = runs()
            result = await execute(client, code)
            assert json.loads(result.content[-1].text) == {"value": 5}, code
            assert runs() - before == 1, code
            checked = await client.call_tool("check", {"code": code})
            assert checked.data["valid"] is True, code
        failed = await execute(
            client,
            "__ot\n```python\nx = 1\ny = alpha.add(a=1, b=2)['missing']\n```",
            raise_on_error=False,
        )
        assert failed.is_error and "line 4" in failed.content[0].text
        before = runs()
        for code in ["__onetool alpha.add(a=1, b=2)", "__ot\n```sh\nalpha.add(a=1, b=2)\n```"]:
            refused = await execute(client, code, raise_on_error=False)
            assert refused.is_error, code
        assert runs() == before
        empty = await execute(client, "__ot", raise_on_error=False)
        assert empty.is_error and "Code is empty" in empty.content[0].text
        described = {tool.name: tool.description for tool in await client.list_tools()}
        assert "`__ot` in the user's message" in str(described["execute"])


async def test_dot_calls_preparation_names_and_print_hygiene(tmp_path: Path) -> None:
    log = tmp_path / "gateway.log"
    events = {name: tmp_path / f"{name}.jsonl" for name in ("alpha", "beta")}
    async with connected(
        tmp_path,
        {
            "servers": {name: stdio(path) for name, path in events.items()},
            "logging": {"file": str(log)},
        },
    ) as (client, _, stderr):
        chain = 'a = await alpha.add(a=2,b=3)\nreturn await beta.add(a=a["value"],b=4)'
        dot = await execute(client, chain)
        native = await execute(
            client,
            'a = await call_tool("alpha_add", {"a":2,"b":3})\n'
            'return await call_tool("beta_add", {"a":a["value"],"b":4})',
        )
        assert dot.data == native.data == {"value": 9}
        # Each chain has exactly one add on each fixture, without fuzzy dispatch.
        for path in events.values():
            assert [json.loads(line)["event"] for line in path.read_text().splitlines()].count(
                "add"
            ) == 2
        assert (await execute(client, "```py\n    return await alpha.add(a=1,b=2)\n```")).data == {
            "value": 3
        }
        # Hyphens become underscores; the old name is refused and names the new one.
        assert (await execute(client, 'return await alpha.odd_tool(value="clean")')).data == {
            "value": "clean"
        }
        old = await execute(
            client, 'return await call_tool("alpha_odd-tool", {"value":"x"})', raise_on_error=False
        )
        assert old.is_error and "await alpha.odd_tool(" in str(old.content)
        for code in [
            "await alhpa.add(a=1,b=2)",
            "await alpha.ad(a=1,b=2)",
            "await alpha.add(aa=1,b=2)",
        ]:
            failure = await execute(client, code, raise_on_error=False)
            assert failure.is_error and (
                "alpha" in str(failure.content) or "parameter" in str(failure.content)
            )
        outputs = {}

        async def capture(token: str) -> None:
            value = await execute(
                client, f'print("{token}")\nawait alpha.delay(seconds=0.05)\nreturn {{"value":1}}'
            )
            text = "".join(c.text for c in value.content)
            assert token in text
            outputs[token] = text

        await asyncio.gather(capture("unique-first-print"), capture("unique-second-print"))
        assert (
            "unique-second-print" not in outputs["unique-first-print"]
            and "unique-first-print" not in outputs["unique-second-print"]
        )
        sentinel = '{"jsonrpc":"2.0","id":"printed-sentinel","method":"bad"}'
        result = await execute(client, f"print({sentinel!r})\nreturn 42")
        assert sentinel in str(result.content)
        failed = await execute(
            client, 'print("before-error-sentinel")\nreturn 1/0', raise_on_error=False
        )
        assert failed.is_error and "before-error-sentinel" in str(failed.content)
        assert (await execute(client, "return 42")).content[-1].text == "42"
    for path in [stderr, log]:
        text = path.read_text()
        assert all(
            token not in text
            for token in [
                "unique-first-print",
                "unique-second-print",
                "printed-sentinel",
                "before-error-sentinel",
            ]
        )


async def test_formats_render_the_value(tmp_path: Path) -> None:
    value = {"name": "café", "items": [1, 2]}
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        for format in ["json", "json-indent", "yaml", "yaml-block", "text"]:
            result = await execute(client, f'set_format("{format}")\nreturn {value!r}')
            # Only the default format keeps structured content; the others are text only.
            assert result.data == (value if format == "json" else None), format
            if format != "text":
                decoder = yaml.safe_load if format.startswith("yaml") else json.loads
                assert decoder(result.content[0].text) == value, format


async def test_dict_answer_with_extras_is_text_only(tmp_path: Path) -> None:
    # A client may show structured content alone; prints, notices and format must not be lost.
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        plain = await execute(client, 'return {"a": 1}')
        assert plain.structured_content == {"a": 1} and plain.content[-1].text == '{"a":1}'
        listed = await execute(client, 'return [{"a": 1}]')
        assert listed.structured_content is None and listed.content[-1].text == '[{"a":1}]'
        printed = await execute(client, 'print("note one")\nreturn {"a": 1}')
        assert printed.structured_content is None
        assert [block.text for block in printed.content] == ["note one\n", '{"a":1}']
        formatted = await execute(client, 'set_format("yaml-block")\nreturn {"a": 1, "b": [1]}')
        assert formatted.structured_content is None
        assert formatted.content[0].text == "a: 1\nb:\n- 1"
        for arguments, notice in [
            ({"session": "probe"}, "[Python session probe created.]"),
            ({"session": "probe", "reset": True}, "[Python session probe reset"),
        ]:
            noticed = await client.call_tool("execute", {"code": 'return {"a": 1}', **arguments})
            assert noticed.structured_content is None
            assert noticed.content[0].text.startswith(notice)
            assert noticed.content[-1].text == '{"a":1}'
        stored = await execute(client, 'print("p")\nreturn {"large": "x" * 300_000}')
        assert {"handle", "path"} <= set(stored.structured_content)
        saved = json.loads(Path(stored.structured_content["path"]).read_text())
        assert saved["structured_content"] == {"large": "x" * 300_000}


async def test_batch_partial_order_budget_and_shape(tmp_path: Path) -> None:
    async with local(
        tmp_path, {"servers": {"alpha": stdio()}, "execution": {"max_tool_calls": 60}}
    ) as (client, _, _):
        result = await execute(
            client,
            'return await call_tools([("alpha_delay",{"seconds":0.05}),'
            '("alpha_fail",{}),("alpha_add",{"a":2,"b":3})], concurrency=2)',
        )
        data = json.loads(result.content[0].text)
        assert [x["status"] for x in data] == ["ok", "error", "ok"]
        assert [x["index"] for x in data] == [0, 1, 2] and data[2]["value"] == {"value": 5}
        many = await execute(
            client,
            'return await call_tools([("alpha_counter",{}) for x in range(60)], concurrency=4)',
        )
        assert all(x["status"] == "ok" for x in json.loads(many.content[0].text))
        invalid = await execute(
            client,
            'return await call_tools([("alpha_counter",{}),{"bad":1}])',
            raise_on_error=False,
        )
        assert invalid.is_error
        next_counter = await execute(client, "return await alpha.counter()")
        assert next_counter.data["count"] == 61
    async with local(
        tmp_path / "limited", {"servers": {"alpha": stdio()}, "execution": {"max_tool_calls": 2}}
    ) as (client, _, _):
        result = await execute(
            client,
            'return await call_tools([("alpha_counter",{}) for x in range(4)], concurrency=4)',
        )
        assert [x["status"] for x in json.loads(result.content[0].text)] == [
            "ok",
            "ok",
            "cancelled",
            "cancelled",
        ]


async def test_shadowing_helpers_and_source_locations(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"len": stdio(), "alpha": stdio()}}) as (
        client,
        _,
        _,
    ):
        assert (await execute(client, 'return await call_tool("len_add", {"a":1,"b":2})')).data == {
            "value": 3
        }
        failure = await execute(client, "return await len.add(a=1,b=2)", raise_on_error=False)
        assert failure.is_error
        failure = await execute(
            client, "alpha=1\nreturn await alpha.add(a=1,b=2)", raise_on_error=False
        )
        assert failure.is_error
        failure = await execute(
            client, "```python\n    value=1\n    return 1/0\n```", raise_on_error=False
        )
        assert failure.is_error and "line 3" in str(failure.content)
        for code, text in [
            ("42", "42"),
            ("return None", ""),
            ("x=1", ""),
            ("if True:\n    42", ""),
            ("def f():\n    return 42\nreturn f()", "42"),
        ]:
            result = await execute(client, code)
            assert not result.is_error
            if text:
                assert result.content[0].text == text


async def test_print_cap_and_stored_native_value(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}, "execution": {"max_output_bytes": 1024}}) as (
        client,
        _,
        _,
    ):
        result = await execute(client, 'print("x"*3000)')
        text = str(result.content)
        if result.structured_content and "path" in result.structured_content:
            saved = json.loads(Path(result.structured_content["path"]).read_text())
            text = str(saved["content"])
        assert "truncated" in text.lower()
        result = await execute(client, 'set_format("yaml-block")\nreturn {"large":"x"*3000}')
        data = json.loads(Path(result.data["path"]).read_text())
        assert data["structured_content"] == {"large": "x" * 3000}
        assert json.loads(data["content"][0]["text"]) == data["structured_content"]
        failed = await execute(
            client, 'set_format("invalid")\nprint("should-not-run")', raise_on_error=False
        )
        assert failed.is_error and "should-not-run" not in str(failed.content)


async def test_batch_deadline_keeps_order_and_unknowns(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(
        tmp_path, {"servers": {"alpha": stdio(events)}, "execution": {"timeout_seconds": 3}}
    ) as (client, _, _):
        # Warm the catalog before the deadline proof; three seconds survives a loaded machine.
        await client.call_tool("search", {"query": "append_wait"})
        result = await execute(
            client,
            'return await call_tools([("alpha_append_wait",{"seconds":30}) '
            "for x in range(3)], concurrency=1)",
        )
        assert not result.is_error, result
        outcomes = json.loads(result.content[0].text)
        assert [item["status"] for item in outcomes] == ["unknown", "cancelled", "cancelled"]
        assert (await execute(client, "return 42")).content[-1].text == "42"
    recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
    assert recorded.count("append-wait") == 1 and recorded.count("append-wait-cancelled") == 1


async def test_batch_concurrency_bounds(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        for concurrency in [1, 4, 16]:
            before = len(events.read_text().splitlines()) if events.exists() else 0
            result = await execute(
                client,
                'return await call_tools([("alpha_delay",{"seconds":0.03}) '
                f"for x in range(16)], concurrency={concurrency})",
            )
            assert not result.is_error
            running = peak = 0
            for line in events.read_text().splitlines()[before:]:
                event = json.loads(line)["event"]
                running += 1 if event == "delay-start" else -1 if event == "delay-complete" else 0
                peak = max(peak, running)
            assert running == 0 and peak <= concurrency and peak > 0


async def test_dot_client_cancellation_and_next_request(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        task = asyncio.create_task(execute(client, "return await alpha.delay(seconds=30)"))
        for _ in range(100):
            if events.exists() and "delay-start" in events.read_text():
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        after = await execute(client, "return await alpha.add(a=2,b=3)")
        assert "reset" in after.content[0].text and json.loads(after.content[-1].text) == {
            "value": 5
        }
    assert "delay-cancelled" in events.read_text()


async def test_freeform_schema_delegates_arguments(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        result = await execute(
            client, 'return await alpha.freeform(extra=1, nested={"key":"value"})'
        )
        assert result.data == {"extra": 1, "nested": {"key": "value"}}


async def test_empty_batch_is_lazy_and_errors_do_not_dispatch_suggestions(tmp_path: Path) -> None:
    from mcp import types as mt

    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events)}}) as (client, _, _):
        result = await client.session.send_request(
            mt.CallToolRequest(
                params=mt.CallToolRequestParams(
                    name="execute", arguments={"code": "return await call_tools([])"}
                )
            ),
            mt.CallToolResult,
        )
        assert not result.is_error and result.content[0].text == "[]"
        assert not events.exists()
        failure = await execute(client, "return await alpha.ad(a=1,b=2)", raise_on_error=False)
        assert failure.is_error and "alpha.add" in str(failure.content)
        assert '"event": "add"' not in events.read_text()


async def test_batch_secret_error_and_transport_unknown(tmp_path: Path) -> None:
    secret = "batch-owned-error-secret"
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path, {"servers": {"alpha": stdio(events, env={"ONETOOL_FIXTURE_SECRET": secret})}}
    ) as (client, _, stderr):
        result = await execute(
            client,
            'return await call_tools([("alpha_fail_secret",{}),'
            '("alpha_interrupt",{})], concurrency=1)',
        )
        assert not result.is_error, result
        outcomes = json.loads(result.content[0].text)
        assert [x["status"] for x in outcomes] == ["error", "unknown"]
        assert secret not in str(result.content)
    assert secret not in stderr.read_text()
    assert (
        sum(
            json.loads(line)["event"] == "append-interrupt"
            for line in events.read_text().splitlines()
        )
        == 1
    )


async def test_all_dispatch_paths_check_catalog_collisions(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with local(tmp_path, {"servers": {"alpha": stdio(events), "alpha_beta": stdio()}}) as (
        client,
        _,
        _,
    ):
        for code in [
            "return await alpha.add(a=1,b=2)",
            'return await call_tool("alpha_add", {"a":1,"b":2})',
            'return await call_tools([("alpha_add",{"a":1,"b":2})])',
        ]:
            result = await execute(client, code, raise_on_error=False)
            text = str(result.content)
            assert "collision" in text.lower(), code
            assert "alpha/beta_add" in text and "alpha_beta/add" in text, code
        assert '"event": "add"' not in events.read_text()


async def test_formatted_expansion_uses_native_result_file(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}, "execution": {"max_output_bytes": 1024}}) as (
        client,
        _,
        _,
    ):
        result = await execute(
            client, 'set_format("json-indent")\nreturn {"items":[{"value":x} for x in range(60)]}'
        )
        assert "path" in result.data, result
        saved = json.loads(Path(result.data["path"]).read_text())
        assert saved["structured_content"] == {"items": [{"value": x} for x in range(60)]}


async def test_final_unsupported_values_render_without_tags(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        result = await execute(
            client,
            'set_format("yaml-block")\nreturn {"set":{1,2},"nan":float("nan"),"inf":float("inf")}',
        )
        assert not result.is_error
        data = yaml.safe_load(result.content[0].text)
        assert data["nan"] == "nan" and data["inf"] == "inf" and data["set"] == "{1, 2}"
        assert "!!python" not in result.content[0].text


async def test_dot_cpu_deadline_stops_and_recovers(tmp_path: Path) -> None:
    async with local(
        tmp_path, {"servers": {"alpha": stdio()}, "execution": {"timeout_seconds": 0.4}}
    ) as (client, _, _):
        await client.call_tool("search", {"query": "add"})
        failed = await execute(
            client, "await alpha.add(a=1,b=2)\nwhile True: pass", raise_on_error=False
        )
        assert failed.is_error
        assert (await execute(client, "return 42")).content[-1].text == "42"


async def test_cancellation_joins_pending_catalog_callback(tmp_path: Path) -> None:
    events = tmp_path / "pending-catalog.jsonl"
    alpha = stdio(events)
    alpha["args"] += ["--catalog-delay", "0.4"]
    async with local(tmp_path, {"servers": {"alpha": alpha}}) as (client, _, _):
        task = asyncio.create_task(
            execute(client, 'return await call_tool("alpha_append_once", {})')
        )
        for _ in range(100):
            if events.exists() and "list-tools" in events.read_text():
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("fixture catalog did not start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.5)
        assert (await execute(client, "return 42")).content[-1].text == "42"
        assert '"event": "append"' not in events.read_text()


async def test_batch_bound_across_servers(tmp_path: Path) -> None:
    paths = {name: tmp_path / f"{name}.jsonl" for name in ("alpha", "beta")}
    async with local(
        tmp_path, {"servers": {name: stdio(path) for name, path in paths.items()}}
    ) as (client, _, _):
        result = await execute(
            client,
            'return await call_tools([(server+"_delay",{"seconds":0.03}) '
            'for server in ["alpha","beta"]*8], concurrency=4)',
        )
        assert not result.is_error
    records = sorted(
        (json.loads(line) for path in paths.values() for line in path.read_text().splitlines()),
        key=lambda row: row["time"],
    )
    running = peak = 0
    for row in records:
        running += (
            1 if row["event"] == "delay-start" else -1 if row["event"] == "delay-complete" else 0
        )
        peak = max(peak, running)
    assert running == 0 and 0 < peak <= 4


async def test_a_timeout_says_whether_any_call_was_dispatched(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "execution": {"timeout_seconds": 1}}
    async with connected(tmp_path, data) as (client, _, _):
        await client.call_tool("search", {"query": "add"})  # Start the server first.
        spin = await execute(client, "while True:\n    pass", raise_on_error=False)
        waited = await execute(
            client,
            "await alpha.add(a=1, b=1)\nawait alpha.delay(seconds=30)",
            raise_on_error=False,
        )
    assert spin.is_error and "no tool call was dispatched" in spin.content[0].text
    assert "unknown" not in spin.content[0].text.split("dispatched")[0]
    # The session's reset notice for the spin comes first; the error follows.
    assert waited.is_error and "2 tool calls were dispatched" in waited.content[-1].text
    assert "timed out after 1 seconds" in waited.content[-1].text


async def test_a_batch_names_the_limit_it_stopped_at(tmp_path: Path) -> None:
    data = {"servers": {"alpha": stdio()}, "execution": {"max_tool_calls": 2}}
    code = 'return await call_tools([("alpha_add", {"a": i, "b": 1}) for i in range(3)])'
    async with connected(tmp_path, data) as (client, _, _):
        batch = json.loads((await execute(client, code)).content[0].text)
    assert [item["status"] for item in batch] == ["ok", "ok", "cancelled"]
    assert batch[2]["error"] == "not dispatched: execution.max_tool_calls (2) reached"


async def test_the_memory_limit_applies_without_sessions(tmp_path: Path) -> None:
    data = {
        "servers": {},
        "session": {"enabled": False, "max_memory_bytes": 5_000_000},
    }
    async with connected(tmp_path, data) as (client, _, _):
        big = await execute(client, "x = [0] * 5_000_000\nreturn len(x)", raise_on_error=False)
    assert big.is_error and "MemoryError" in big.content[0].text
