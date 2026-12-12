"""Stored results: disk retention, handles, paging, queries and recovery."""

import asyncio
import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from support import connected, execute, local, runtime_of, stdio

from onetool import results
from onetool.results import ResultFiles, encoded, exceeds


async def write(client: Any, value: Any) -> Any:
    """Store a value as a model does: results.write is Python only, not an MCP action."""
    return await execute(client, f"return await results.write({value!r})")


def test_exact_inline_boundary_and_directory_eviction(tmp_path: Path) -> None:
    result = ToolResult(content="small")
    files = ResultFiles(logging.getLogger("test.results"), len(encoded(result)), tmp_path)
    assert asyncio.run(files.store_result(result)) is result
    assert files.directory is None
    files.cap = 1024
    files.directory_limit = 6000
    one = asyncio.run(files.store_result(ToolResult(content="a" * 3500)))
    first = Path(one.structured_content["path"])
    two = asyncio.run(files.store_result(ToolResult(content="b" * 3500, is_error=True)))
    second = Path(two.structured_content["path"])
    assert not first.exists() and second.exists()
    assert len(encoded(one)) <= files.cap and len(encoded(two)) <= files.cap
    assert two.is_error
    assert json.loads(second.read_text())["is_error"] is True
    files.close()
    assert not second.parent.exists()


def test_a_result_is_encoded_as_compact_utf8_json() -> None:
    result = ToolResult(content='héllo "q"\n', structured_content={"n": [1, 2.5, None, True]})
    raw = encoded(result)
    assert json.loads(raw) == result.model_dump(mode="json")
    # What the stored file and its size are made of: no padding, and text as itself.
    assert b": " not in raw and b", " not in raw and "héllo".encode() in raw


def test_exceeds_measures_a_result_without_encoding_a_long_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large result is encoded on the event loop every client shares: once to be stored,
    not once more to learn that it is large."""
    escaped = ToolResult(content='"' * 40)  # Each character takes two bytes encoded.
    size = len(encoded(escaped))
    assert size > 40 + len(encoded(ToolResult(content="")))
    assert exceeds(escaped, size - 1) and not exceeds(escaped, size)
    monkeypatch.setattr(results, "encoded", lambda result: pytest.fail("encoded a long result"))
    assert exceeds(ToolResult(content="x" * 2000), 1024)


def test_a_receipt_trimmed_of_its_outline_does_not_mention_one(tmp_path: Path) -> None:
    files = ResultFiles(logging.getLogger("test.results"), 1024, tmp_path)
    records = [{"name": "x" * 40, "size": n} for n in range(200)]
    trimmed = []
    for cap in range(400, 1200, 20):
        files.cap = cap
        result = ToolResult(content=json.dumps(records), structured_content={"items": records})
        receipt = asyncio.run(files.store_result(result)).structured_content
        if "outline" not in receipt and "message" in receipt:
            trimmed.append(receipt["message"])
    files.close()
    assert trimmed and not any("outline" in message for message in trimmed)


def test_hard_limit_does_not_retain_or_invite_replay(tmp_path: Path) -> None:
    files = ResultFiles(logging.getLogger("test.results"), 1024, tmp_path)
    result = asyncio.run(files.store_result(ToolResult(content="x" * (16 * 1024 * 1024))))
    assert result.is_error and files.directory is None
    assert "Do not replay" in result.content[0].text


def test_inline_fit_stops_rendering_before_full_fanout_and_keeps_error_flag(
    tmp_path: Path,
) -> None:
    calls = 0

    class RenderProbe:
        def __str__(self):
            nonlocal calls
            calls += 1
            return "x" * 2000

    store = ResultFiles(logging.getLogger("test.results"), 1024, tmp_path)
    result = store.fit({"is_error": True, "value": [RenderProbe()] * 10000})
    assert result["truncated"] and result["is_error"]
    assert calls == 1  # Traversal stops at the budget; repeated references aren't all rendered.
    assert len(encoded(ToolResult(content=result, structured_content=result))) <= 1024


async def test_cancelled_query_keeps_worker_slot_until_real_completion(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import threading
    import time

    import yaml
    from fastmcp import Client
    from support import execute, stdio

    from onetool.config import load_config
    from onetool.diagnostics import Identity, Redactor
    from onetool.gateway import Gateway

    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 4,
                "servers": {"alpha": stdio()},
                "execution": {"timeout_seconds": 0.15},
            }
        )
    )
    gateway = Gateway(
        load_config(path), logging.getLogger("test.results"), Redactor(()), Identity()
    )
    saved = await gateway.results.action("write", value={"value": 2})
    original = gateway.results.query
    started = threading.Event()
    release = threading.Event()
    calls = []

    def delayed(handle, expression):
        calls.append(handle)
        started.set()
        assert release.wait(3)
        return original(handle, expression)

    monkeypatch.setattr(gateway.results, "query", delayed)
    try:
        async with Client(gateway.server) as client:
            begin = time.monotonic()
            first = await execute(
                client,
                f'return await results.query("{saved["handle"]}", "value")',
                raise_on_error=False,
            )
            assert started.is_set() and first.is_error
            assert time.monotonic() - begin < 0.8
            next_query = asyncio.create_task(
                client.call_tool(
                    "onetool_read_results",
                    {
                        "action": "query",
                        "handle": saved["handle"],
                        "expression": "value",
                    },
                )
            )
            await asyncio.sleep(0.03)
            assert len(calls) == 1 and not next_query.done()
            release.set()
            result = await asyncio.wait_for(next_query, 2)
            assert result.data["value"] == 2 and len(calls) == 2
    finally:
        release.set()
        gateway.results.close()


async def test_result_handles_recover_once_and_share_python_store(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    async with connected(
        tmp_path, {"servers": {"alpha": stdio(events)}, "execution": {"max_output_bytes": 2048}}
    ) as (client, _, _):
        result = await execute(
            client,
            "value = await alpha.append_once()\n"
            'return await results.write(value, source="fixture")',
        )
        handle = result.data["handle"]
        for action, options in [
            ("read", {}),
            ("grep", {"pattern": "appended"}),
            ("slice", {"select": "1:3"}),
            ("outline", {}),
            ("query", {"expression": "appended"}),
        ]:
            recovered = await client.call_tool(
                "onetool_read_results", {"action": action, "handle": handle, **options}
            )
            assert not recovered.is_error, recovered
        assert recovered.data["value"] is True
        again = await execute(client, f'return await results.query("{handle}", "appended")')
        assert again.data["value"] is True
        error = await execute(
            client, "return await alpha.append_result(size=3000,error=True)", raise_on_error=False
        )
        assert error.is_error and error.structured_content["handle"]
        inspected = (
            await client.call_tool(
                "onetool_read_results",
                {"action": "describe", "handle": error.structured_content["handle"]},
            )
        ).data
        assert inspected["is_error"]
        await client.call_tool("onetool_manage_results", {"action": "delete", "handle": handle})
        deleted = await client.call_tool(
            "onetool_read_results", {"action": "read", "handle": handle}, raise_on_error=False
        )
        assert deleted.is_error and "Handle deleted" in str(deleted.content)
        crafted = await client.call_tool(
            "onetool_read_results",
            {"action": "read", "handle": "../../private-file"},
            raise_on_error=False,
        )
        assert crafted.is_error and "unknown handle" in str(crafted.content)
    assert (
        sum(json.loads(line)["event"] == "append" for line in events.read_text().splitlines()) == 2
    )


async def test_result_paging_sections_and_typed_queries(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}, "execution": {"max_output_bytes": 2048}}) as (
        client,
        _,
        _,
    ):
        value = "# First\nαβ\n## Child\nneedle\n# Second\n" + "😀" * 700
        handle = (await write(client, value)).data["handle"]
        outline = (
            await client.call_tool("onetool_read_results", {"action": "outline", "handle": handle})
        ).data["sections"]
        assert [x["title"] for x in outline] == ["First", "Child", "Second"]
        page = (
            await client.call_tool(
                "onetool_read_results",
                {"action": "read", "handle": handle, "offset": 1, "limit": 1},
            )
        ).data
        assert page["text"] == "αβ"
        tail = (
            await client.call_tool(
                "onetool_read_results",
                {"action": "read", "handle": handle, "tail": True, "limit": 1},
            )
        ).data
        # The last line, 700 emoji, is over the 2,048-byte cap: the reply is a cut preview.
        assert {k: v for k, v in tail.items() if k != "preview"} == {
            "truncated": True,
            "message": "Narrow the selection or page limit; do not repeat the upstream call.",
            "is_error": False,
        }
        assert tail["preview"].startswith(f'{{"handle": "{handle}", "text": "😀😀')
        section = (
            await client.call_tool(
                "onetool_read_results", {"action": "slice", "handle": handle, "select": "#2"}
            )
        ).data
        assert "needle" in section["text"] and "# Second" not in section["text"]
        grep = (
            await client.call_tool(
                "onetool_read_results",
                {"action": "grep", "handle": handle, "pattern": "NEEDLE", "context": 1},
            )
        ).data
        assert grep["matches"] == [4]
        for value in [{"items": [1, 2]}, "items: [1, 2]\n"]:
            stored = (await write(client, value)).data
            queried = (
                await client.call_tool(
                    "onetool_read_results",
                    {"action": "query", "handle": stored["handle"], "expression": "items[1]"},
                )
            ).data
            assert queried["value"] == 2
        failed = await client.call_tool(
            "onetool_read_results",
            {"action": "query", "handle": handle, "expression": "["},
            raise_on_error=False,
        )
        assert failed.is_error
        appended = await execute(client, f'return await results.append("{handle}", "last line")')
        assert appended.data["handle"] == handle
        last = (
            await client.call_tool(
                "onetool_read_results",
                {"action": "read", "handle": handle, "tail": True, "limit": 1},
            )
        ).data
        assert last["text"] == "last line"


def test_bounded_handle_index_and_tombstones(tmp_path: Path) -> None:
    """Needs no gateway, so it stays in the quick tier."""

    async def scenario() -> None:
        import logging

        store = ResultFiles(logging.getLogger("store-test"), 2048, tmp_path)
        store.handle_limit = 2
        store.tombstone_limit = 1
        try:
            first = await store.action("write", value={"first": 1})
            await store.action("write", value={"second": 2})
            await store.action("write", value={"third": 3})
            with pytest.raises(ToolError, match="Handle evicted to make room: .* 4096 results"):
                await store.action("read", first["handle"])
            await store.action("write", value={"fourth": 4})
            with pytest.raises(ToolError, match="unknown handle"):
                await store.action("read", first["handle"])
            assert len(store.entries) == 2 and len(store.tombstones) == 1
            assert len(list(store.directory.iterdir())) == 2
        finally:
            store.close()

    asyncio.run(scenario())


def test_clients_share_the_limits_and_evict_their_own_first(tmp_path: Path) -> None:
    """A shared gateway's clients share the process's limits. The caller's own oldest result
    makes room first, then the oldest of any client, so one that left frees its share."""

    async def scenario() -> None:
        caller = ["a"]
        store = ResultFiles(
            logging.getLogger("store-test"), 2048, tmp_path, owner=lambda: caller[0]
        )
        store.handle_limit = 2
        try:
            mine = await store.action("write", value="a1")
            caller[0] = "b"
            theirs = await store.action("write", value="b1")
            newer = await store.action("write", value="b2")  # Evicts b's own b1, not a1.
            assert mine["handle"] in store.entries and theirs["handle"] not in store.entries
            listed = await store.action("list")
            assert [item["handle"] for item in listed["results"]] == [newer["handle"]]
            assert (await store.action("read", mine["handle"]))["text"] == "a1"
            caller[0] = "c"  # A client with nothing stored takes the oldest of any client.
            third = await store.action("write", value="c1")
            assert list(store.entries) == [newer["handle"], third["handle"]]
            caller[0] = "b"
            assert await store.action("purge") == {"deleted": 1}
            assert list(store.entries) == [third["handle"]]
        finally:
            store.close()

    asyncio.run(scenario())


def test_the_total_is_the_size_of_the_indexed_files(tmp_path: Path) -> None:
    """Write, evict, delete, append and purge keep the total equal to the files on disk."""

    async def scenario() -> None:
        store = ResultFiles(logging.getLogger("store-test"), 2048, tmp_path)

        def on_disk() -> int:
            return sum(path.stat().st_size for path in store.directory.iterdir())

        try:
            handles = [
                (await store.action("write", value="x" * (600 + i)))["handle"] for i in range(3)
            ]
            store.directory_limit = store.total + 100
            await store.action("write", value="y" * 600)  # Evicts the oldest by the folder budget.
            assert store.total == on_disk() and handles[0] not in store.entries
            await store.action("delete", handles[1])
            await store.action("append", handles[2], value="more")
            assert list(store.entries)[-1] == handles[2]  # The appended file is now the newest.
            assert store.total == on_disk() == sum(e.size for e in store.entries.values())
            await store.action("purge")
            assert store.total == on_disk() == 0
            reasons = dict(store.tombstones)
            assert reasons.pop(handles[0]) == "evicted"
            assert set(reasons.values()) == {"deleted"} and handles[1] in reasons
        finally:
            store.close()

    asyncio.run(scenario())


async def test_regex_timeout_is_safe_and_loop_stays_responsive(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        handle = (await write(client, "a" * 10000 + "!")).data["handle"]
        work = asyncio.create_task(
            client.call_tool(
                "onetool_read_results",
                {"action": "grep", "handle": handle, "pattern": "(a+)+$", "timeout_seconds": 0.01},
                raise_on_error=False,
            )
        )
        status = await client.call_tool("onetool_get_status", {"detail": "full"})
        assert not status.is_error
        timeout = await work
        assert timeout.is_error and "timed out" in str(timeout.content)
        assert "(a+)+$" not in str(timeout.content) and "a" * 100 not in str(timeout.content)
        oversized = await client.call_tool(
            "onetool_read_results",
            {"action": "grep", "handle": handle, "pattern": "a" * 1025},
            raise_on_error=False,
        )
        assert oversized.is_error


async def test_large_output_lives_beside_the_config_until_exit(tmp_path: Path) -> None:
    results = runtime_of(tmp_path) / "results"
    crashed = results / "1-dead"
    crashed.mkdir(parents=True)
    (crashed / "left.json").write_text("{}")
    async with connected(tmp_path, {"servers": {}, "execution": {"max_output_bytes": 1024}}) as (
        client,
        _,
        _,
    ):
        assert not crashed.exists(), "a start sweeps what a crashed process left"
        result = await execute(client, 'set_format("yaml-block")\nreturn {"value":"x"*3000}')
        path = Path(result.data["path"])
        assert path.parent.parent == results.resolve() or path.parent.parent == results
        assert len(list(path.parent.iterdir())) == 1
    assert list(results.iterdir()) == [], "an orderly exit removes the folder and its lock"


async def test_a_stored_file_reads_with_shell_tools_the_documented_way(tmp_path: Path) -> None:
    """python.md: the file is the MCP result; `.content[0].text | fromjson` is the value and
    `.content[0].text` a text value. The documented jq filters run when jq is installed."""
    rows = [{"number": n, "draft": n % 2 == 0, "title": "t" * 100} for n in range(800)]

    def jq(*args: str) -> str:
        return subprocess.run(["jq", *args], capture_output=True, text=True, check=True).stdout

    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        listed = await execute(client, f"return {rows!r}")
        text = await execute(client, "return 'line\\n' * 20000")
        receipts = [json.loads(result.content[-1].text) for result in (listed, text)]
        files = [json.loads(Path(receipt["path"]).read_text()) for receipt in receipts]
        assert json.loads(files[0]["content"][0]["text"]) == rows
        assert files[1]["content"][0]["text"] == "line\n" * 20000
        if shutil.which("jq") is not None:  # The files go when the gateway stops.
            listed_path, text_path = (receipt["path"] for receipt in receipts)
            assert json.loads(jq(".content[0].text | fromjson", listed_path)) == rows
            drafts = ".content[0].text | fromjson | .[] | select(.draft == false) | .number"
            assert jq(drafts, listed_path).split() == [str(n) for n in range(1, 800, 2)]
            assert jq("-r", ".content[0].text", text_path) == "line\n" * 20000 + "\n"


def test_a_sweep_keeps_a_live_process_folder(tmp_path: Path) -> None:
    live = ResultFiles(logging.getLogger("test.results"), 16, tmp_path)
    asyncio.run(live.store_result(ToolResult(content="x" * 64)))
    assert live.directory is not None
    ResultFiles(logging.getLogger("test.results"), 16, tmp_path).sweep()
    assert live.directory.exists()
    live.close()


async def test_result_response_cap_empty_invalid_and_process_expiry(tmp_path: Path) -> None:
    cap = 1024
    async with connected(tmp_path, {"servers": {}, "execution": {"max_output_bytes": cap}}) as (
        client,
        _,
        _,
    ):
        saved = await write(client, "界" * 500)
        handle = saved.data["handle"]
        for action in ["read", "describe"]:
            page = await client.call_tool(
                "onetool_read_results", {"action": action, "handle": handle}
            )
            from fastmcp.tools import ToolResult

            from onetool.results import encoded

            assert len(encoded(ToolResult(content=page.data, structured_content=page.data))) <= cap
        empty = (await write(client, "")).data
        read = await client.call_tool(
            "onetool_read_results", {"action": "read", "handle": empty["handle"]}
        )
        assert read.data["text"] == ""
        no_match = await client.call_tool(
            "onetool_read_results",
            {
                "action": "grep",
                "handle": empty["handle"],
                "pattern": "absent",
            },
        )
        assert no_match.data["matches"] == []
        structured = (await write(client, {"v": 1})).data
        invalid = await client.call_tool(
            "onetool_read_results",
            {
                "action": "query",
                "handle": structured["handle"],
                "expression": "[",
            },
            raise_on_error=False,
        )
        assert invalid.is_error and "Invalid query" in str(invalid.content)
        missing = await client.call_tool(
            "onetool_read_results",
            {
                "action": "slice",
                "handle": handle,
                "select": "missing heading",
            },
            raise_on_error=False,
        )
        assert missing.is_error and "not found" in str(missing.content)
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        stale = await client.call_tool(
            "onetool_read_results",
            {
                "action": "read",
                "handle": handle,
            },
            raise_on_error=False,
        )
        assert stale.is_error and "unknown handle" in str(stale.content)


async def test_markdown_section_number_is_not_a_heading_substring(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        stored = (await write(client, "# Reference #2\nfirst\n# Actual second\nsecond")).data
        selected = (
            await client.call_tool(
                "onetool_read_results",
                {
                    "action": "slice",
                    "handle": stored["handle"],
                    "select": "#2",
                },
            )
        ).data
        assert selected["text"] == "# Actual second\nsecond"


def test_a_large_write_leaves_other_callers_running(tmp_path: Path) -> None:
    """Preparing a write, YAML detection included, runs off the event loop."""

    async def scenario() -> None:
        caller = ["a"]
        store = ResultFiles(
            logging.getLogger("store-test"), 2048, tmp_path, owner=lambda: caller[0]
        )
        try:
            small = await store.action("write", value="small")
            # About 0.9 MiB of YAML: under the scan limit, and seconds of pure-Python scanning.
            text = "".join(f"k{i}: value\n" for i in range(70000))
            large = asyncio.create_task(store.action("write", value=text))
            await asyncio.sleep(0.2)
            caller[0] = "b"
            assert (await store.action("read", small["handle"]))["text"] == "small"
            assert not large.done()
            assert (await large)["handle"] in store.entries
        finally:
            store.close()

    asyncio.run(scenario())


def test_text_reads_back_intact_and_append_keeps_the_owner(tmp_path: Path) -> None:
    async def scenario() -> None:
        caller = ["a"]
        store = ResultFiles(
            logging.getLogger("store-test"), 2048, tmp_path, owner=lambda: caller[0]
        )
        try:
            saved = await store.action("write", value="Grüße — 你好")
            assert (await store.action("read", saved["handle"]))["text"] == "Grüße — 你好"
            caller[0] = "b"
            await store.action("append", saved["handle"], value="ünd mehr")
            assert (await store.action("list"))["results"] == []
            caller[0] = "a"
            listed = (await store.action("list"))["results"]
            assert [item["handle"] for item in listed] == [saved["handle"]]
            await store.action("delete", saved["handle"])
            with pytest.raises(ToolError, match="Handle deleted .* Do not rerun the call"):
                await store.action("read", saved["handle"])
        finally:
            store.close()

    asyncio.run(scenario())


async def test_results_actions_split_by_risk_and_all_stay_in_python(tmp_path: Path) -> None:
    async with connected(tmp_path, {"servers": {}}) as (client, _, _):
        tools = {tool.name: tool for tool in await client.list_tools()}
        schema = {
            name: tools[name].input_schema["properties"]
            for name in ["onetool_read_results", "onetool_manage_results"]
        }
        read, manage = schema["onetool_read_results"], schema["onetool_manage_results"]
        assert read["action"]["enum"] == [
            "read", "grep", "slice", "outline", "query", "list", "describe"
        ]  # fmt: skip
        assert manage["action"]["enum"] == ["delete", "purge"]
        assert set(manage) == {"action", "handle"} and not {"value", "source"} & set(read)
        handle = (await write(client, "first")).data["handle"]
        appended = await execute(client, f'return await results.append("{handle}", "second")')
        assert appended.data["handle"] == handle
        code = (
            f'h = "{handle}"\n'
            "return {'read': await results.read(h), 'grep': await results.grep(h, 'sec'), "
            "'slice': await results.slice(h, '1:2'), 'outline': await results.outline(h), "
            "'describe': await results.describe(h), 'list': await results.list()}"
        )
        back = (await execute(client, code)).data
        assert back["read"]["text"] == "first\nsecond" and back["grep"]["matches"] == [2]
        assert back["describe"]["lines"] == 2 and back["list"]["results"][0]["handle"] == handle
        stored = (await write(client, {"items": [1, 2]})).data["handle"]
        queried = await execute(client, f'return await results.query("{stored}", "items[1]")')
        assert queried.data["value"] == 2
        for tool, action, owned in [
            ("onetool_read_results", "delete", "read, grep"),
            ("onetool_read_results", "write", "read, grep"),
            ("onetool_manage_results", "read", "delete, purge"),
            ("onetool_manage_results", "append", "delete, purge"),
        ]:
            wrong = await client.call_tool(
                tool, {"action": action, "handle": handle}, raise_on_error=False
            )
            assert wrong.is_error and owned in str(wrong.content), (tool, action)
            assert ("purge" in str(wrong.content)) is (tool == "onetool_manage_results")
        await client.call_tool("onetool_manage_results", {"action": "delete", "handle": handle})
        gone = await client.call_tool(
            "onetool_read_results", {"action": "read", "handle": handle}, raise_on_error=False
        )
        assert gone.is_error and "Handle deleted" in str(gone.content)
        purged = await execute(client, "return await results.purge()")
        assert purged.data == {"deleted": 1}


async def test_outline_of_a_list_of_records_shows_the_first_records_keys(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        code = (
            'rows = [{"sha": "a1", "files": ["x", "y"], "stats": {"add": 1}} for _ in range(100)]\n'
            "saved = await results.write(rows)\n"
            'return await results.outline(saved["handle"])'
        )
        outline = json.loads((await execute(client, code)).content[-1].text)["sections"]
        assert outline == [
            {"key": "[array]", "type": "list", "size": 100},
            {"key": "[*].sha", "type": "str"},
            {"key": "[*].files", "type": "list", "size": 2},
            {"key": "[*].stats", "type": "dict", "size": 1},
        ]
