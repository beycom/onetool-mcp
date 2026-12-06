"""The user's own descriptions everywhere, and smaller search hits (Batch 5b)."""

import json
from pathlib import Path

from test_gateway import execute, local, stdio
from test_names import vendor

WRITTEN = "Find pages by plain words. Never pass a regular expression."


async def test_written_descriptions_reach_every_view(tmp_path: Path) -> None:
    acme = vendor(
        description="Wiki pages",
        mode="proxy",
        proxy_tools=["search"],
        tools={
            "search": {
                "description": WRITTEN,
                "arguments": {"value": {"description": "Plain words only"}},
            }
        },
    )
    async with local(tmp_path, {"servers": {"acme": acme}}) as (client, _, _):
        listed = {tool.name: tool for tool in await client.list_tools()}["acme_search"]
        assert listed.description == WRITTEN
        assert listed.input_schema["properties"]["value"] == {"description": "Plain words only"}
        hit = (await client.call_tool("search", {"query": "find pages"})).data["tools"][0]
        assert hit["name"] == "acme_search" and hit["description"] == WRITTEN
        assert hit["arguments"] == {"value": "Plain words only"}
        helped = (await client.call_tool("help", {"query": "acme.search"})).data
        assert helped["description"] == WRITTEN
        info = await execute(client, 'return await ot.describe_tool("acme.search")')
        assert info.data["description"] == WRITTEN


async def test_a_hit_is_small_and_the_reply_is_bounded(tmp_path: Path) -> None:
    servers = {"alpha": stdio(description="Arithmetic helpers"), "acme": vendor()}
    async with local(tmp_path, {"servers": servers}) as (client, _, _):
        hit = (await client.call_tool("search", {"query": "configure setting"})).data["tools"][0]
        assert hit["call"] == "await alpha.configure(name=...)"
        assert hit["optional"] == "o1, o2, o3, +7 more"
        assert hit["description"] == "Configure a named setting."
        line = (
            await client.call_tool("search", {"query": "configure", "detail": "signatures"})
        ).data["tools"][0]
        assert line.startswith("await alpha.configure(name, o1=None, o2=None, o3=None, +7 more)")
        assert line.endswith("# Configure a named setting.")
        wide = (
            await client.call_tool(
                "search",
                {"query": "value name a b n o1 seconds size token", "limit": 50, "detail": "full"},
            )
        ).data
        assert "matched" not in wide and "more matched" in wide["more"]
        assert len(json.dumps(wide["tools"])) <= 4000 or len(wide["tools"]) == 1


async def test_argument_detail_full_shows_what_each_argument_means(tmp_path: Path) -> None:
    """`argument_detail: full`: every argument with its type, required or default, and
    the server's first sentence; a description the user wrote wins."""
    alpha = stdio(tools={"configure": {"arguments": {"o2": {"description": "Written."}}}})
    data = {"argument_detail": "full", "servers": {"alpha": alpha}}
    async with local(tmp_path, data) as (client, _, _):
        hit = (await client.call_tool("search", {"query": "configure setting"})).data["tools"][0]
        assert "optional" not in hit
        assert hit["arguments"]["name"] == "string, required: The setting's name."
        assert hit["arguments"]["o1"] == 'string, default "": First option.'
        assert hit["arguments"]["o2"] == 'string, default "": Written.'
        assert list(hit["arguments"]) == ["name", *(f"o{i}" for i in range(1, 11))]
        listed = (await client.call_tool("help", {"query": "alpha"})).data["tools"]
        configure = next(item for item in listed if item["name"] == "alpha_configure")
        assert configure["arguments"] == hit["arguments"]  # The server listing too


async def test_search_reads_server_descriptions_and_plurals(tmp_path: Path) -> None:
    alpha = stdio(
        description="Arithmetic helpers", tools={"echo": {"description": "Echo an issue."}}
    )
    async with local(tmp_path, {"servers": {"alpha": alpha}}) as (client, _, _):
        arithmetic = (
            await client.call_tool("search", {"query": "arithmetic", "detail": "names"})
        ).data
        assert "alpha_add" in arithmetic["tools"]
        issues = (await client.call_tool("search", {"query": "issues", "detail": "names"})).data
        assert issues["tools"][0] == "alpha_echo"


RECORDS = (
    "return [{'sha': str(n) * 40, 'author': {'login': 'dev', 'avatar_url': 'u' * 300},"
    " 'message': 'm' * 600} for n in range(100)]"
)


async def test_a_structured_receipt_carries_its_outline(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        records = (await execute(client, RECORDS)).data
        keyed = (await execute(client, "return {'items': ['x' * 1000] * 60, 'total': 60}")).data
        text = (await execute(client, 'return "x" * 100000')).data
    assert records["outline"] == [
        {"key": "[array]", "type": "list", "size": 100},
        {"key": "[*].sha", "type": "str"},
        {"key": "[*].author", "type": "dict", "size": 2},
        {"key": "[*].message", "type": "str"},
    ]
    assert len(records["preview"].encode()) <= 512 and "outline" in records["message"]
    assert [entry["key"] for entry in keyed["outline"]] == ["items", "total"]
    assert "outline" not in text and len(text["preview"].encode()) > 512


async def test_a_stored_preview_is_at_most_two_kilobytes(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        receipt = (await execute(client, 'return "x" * 100000')).data
    assert receipt["handle"] and len(receipt["preview"].encode()) <= 2048
