"""Images through execute, by a real MCP client against the fixture server: placeholders,
ot_util.read_image blocks sent back as MCP images, and ot_util.write_image's safety rules."""

import base64
import json
from pathlib import Path
from typing import Any

import mcp.types as mt
from test_gateway import execute, local, runtime_of, stdio

PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jBakAAAAASUVORK5CYII="
)
PNG = base64.b64decode(PNG_B64)


def servers(**top: Any) -> dict[str, Any]:
    return {"servers": {"alpha": stdio()}, **top}


async def value(client: Any, code: str) -> Any:
    result = await execute(client, code)
    assert not result.is_error, result.content
    text = next(block.text for block in result.content if isinstance(block, mt.TextContent))
    try:
        return json.loads(text)
    except ValueError:
        return text


async def refusal(client: Any, code: str) -> str:
    result = await execute(client, code, raise_on_error=False)
    assert result.is_error, result.content
    return str(result.content[0].text)


def images(result: Any) -> list[mt.ImageContent]:
    return [block for block in result.content if isinstance(block, mt.ImageContent)]


async def test_a_tool_image_reaches_python_as_a_stored_file(tmp_path: Path) -> None:
    async with local(tmp_path, servers()) as (client, _, _):
        shot = await value(client, "return await alpha.image()")
        assert set(shot) == {"type", "mimeType", "bytes", "handle", "path", "see"}
        assert (shot["type"], shot["mimeType"], shot["bytes"]) == ("image", "image/png", len(PNG))
        path = Path(shot["path"])
        assert path.suffix == ".png" and path.read_bytes() == PNG
        assert path.is_relative_to(runtime_of(tmp_path) / "results")
        # Text blocks stay text, in order, beside the image's placeholder.
        both = await value(client, 'return await alpha.picture(caption="A tiny picture")')
        assert both["content"][0] == "A tiny picture"
        assert both["content"][1]["type"] == "image"
        whole = await execute(client, "return await alpha.image()")
        assert PNG_B64 not in json.dumps([block.model_dump() for block in whole.content])
        text = await refusal(client, f'return await results.read("{shot["handle"]}")')
        assert "An image, not text: open its path with your file reader" in text
        await value(client, f'return await results.delete("{shot["handle"]}")')
        assert not path.exists()
        other = Path((await value(client, "return await alpha.image()"))["path"])
        await value(client, "return await results.purge()")
        assert not other.exists()


async def test_a_direct_proxy_call_keeps_its_image(tmp_path: Path) -> None:
    alpha = stdio(mode="proxy", proxy_tools=["image"])
    async with local(tmp_path, {"servers": {"alpha": alpha}}) as (client, _, _):
        direct = await client.call_tool("alpha_image", {})
    assert [block.data for block in images(direct)] == [PNG_B64]


async def test_a_returned_read_image_block_is_sent_as_an_mcp_image(tmp_path: Path) -> None:
    async with local(tmp_path, servers()) as (client, _, _):
        top = await execute(
            client, "shot = await alpha.image()\nreturn await ot_util.read_image(shot)"
        )
        block = json.loads(top.content[0].text)
        assert set(block) == {"type", "mimeType", "bytes", "handle"}
        assert [(i.data, i.mime_type) for i in images(top)] == [(PNG_B64, "image/png")]
        nested = await execute(
            client,
            "shot = await alpha.image()\n"
            'return {"shots": [await ot_util.read_image(shot["handle"])], "n": 1}',
        )
        assert len(images(nested)) == 1
        # A block that is only returned data, never read_image's, is not expanded.
        plain = await execute(client, "return await alpha.image()")
        assert images(plain) == []


async def test_images_past_a_limit_stay_named(tmp_path: Path) -> None:
    small = servers(ot_util={"max_image_bytes": 10})
    async with local(tmp_path / "per-image", small) as (client, _, _):
        result = await execute(client, "return await ot_util.read_image(await alpha.image())")
    assert images(result) == []
    assert "over ot_util.max_image_bytes (10)" in result.content[-1].text
    capped = servers(execution={"max_output_bytes": 1024})
    async with local(tmp_path / "per-reply", capped) as (client, _, _):
        result = await execute(
            client, 'return ["x" * 900, await ot_util.read_image(await alpha.image())]'
        )
    assert images(result) == []
    assert "past execution.max_output_bytes (1,024)" in result.content[-1].text


async def test_read_image_reads_only_its_own_images(tmp_path: Path) -> None:
    async with local(tmp_path, servers()) as (client, _, _):
        for image in ("/etc/hosts", "../secrets.yaml", "a/../../b.png"):
            text = await refusal(client, f"return await ot_util.read_image({image!r})")
            assert "an image name is relative" in text
        missing = await refusal(client, 'return await ot_util.read_image("missing.png")')
        assert "no image named missing.png in the images folder" in missing
        assert "unknown handle" in await refusal(
            client, 'return await ot_util.read_image({"type": "image", "handle": "0123abcd4567"})'
        )


async def test_write_image_saves_only_into_the_images_folder(tmp_path: Path) -> None:
    async with local(tmp_path, servers()) as (client, _, _):
        saved = await value(
            client, 'return await ot_util.write_image(await alpha.image(), "shots/home.png")'
        )
        target = runtime_of(tmp_path) / "images" / "shots" / "home.png"
        assert saved == str(target) and target.read_bytes() == PNG
        # A saved image outlives its store handle and reads back by name.
        await value(client, "return await results.purge()")
        again = await execute(client, 'return await ot_util.read_image("shots/home.png")')
        assert [i.data for i in images(again)] == [PNG_B64]
        exists = await refusal(
            client, 'return await ot_util.write_image(await alpha.image(), "shots/home.png")'
        )
        assert "shots/home.png exists; pass overwrite=True" in exists
        await value(
            client,
            'return await ot_util.write_image(await alpha.image(), "shots/home.png", '
            "overwrite=True)",
        )
        for name in ("../escape.png", "/tmp/abs.png", "a/../../b.png", ".hidden.png"):
            text = await refusal(
                client, f"return await ot_util.write_image(await alpha.image(), {name!r})"
            )
            assert "an image name is relative" in text
        wrong = await refusal(
            client, 'return await ot_util.write_image(await alpha.image(), "photo.jpg")'
        )
        assert "the bytes are image/png, so the name ends in .png" in wrong
        mislabelled = await refusal(
            client,
            'shot = await alpha.picture(mime_type="image/jpeg")\n'
            'return await ot_util.write_image(shot, "x.png")',
        )
        assert "the bytes are image/png, not image/jpeg; nothing was written" in mislabelled
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".png") == []


async def test_write_image_never_follows_a_symlink_out(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    async with local(tmp_path / "gw", servers()) as (client, _, _):
        images_folder = runtime_of(tmp_path / "gw") / "images"
        images_folder.mkdir(parents=True)
        (images_folder / "link").symlink_to(outside)
        (images_folder / "final.png").symlink_to(outside / "final.png")
        for name in ("link/x.png", "final.png"):
            text = await refusal(
                client, f"return await ot_util.write_image(await alpha.image(), {name!r})"
            )
            assert "symlink" in text
    assert list(outside.iterdir()) == []


async def test_the_images_folder_has_a_total_cap(tmp_path: Path) -> None:
    async with local(tmp_path, servers(ot_util={"max_images_bytes": 100})) as (client, _, _):
        await value(client, 'return await ot_util.write_image(await alpha.image(), "a.png")')
        text = await refusal(
            client, 'return await ot_util.write_image(await alpha.image(), "b.png")'
        )
    assert f"holds {len(PNG)} bytes" in text and "ot_util.max_images_bytes (100)" in text
    assert not (runtime_of(tmp_path) / "images" / "b.png").exists()


async def test_image_calls_count_toward_the_call_limit(tmp_path: Path) -> None:
    async with local(tmp_path, servers(execution={"max_tool_calls": 2})) as (client, _, _):
        text = await refusal(
            client,
            "shot = await alpha.image()\n"
            "await ot_util.read_image(shot)\n"
            "return await ot_util.read_image(shot)",
        )
    assert "Tool call limit of 2 reached; this ot_util call was not run" in text


async def test_logs_and_usage_hold_no_image_data_or_names(tmp_path: Path) -> None:
    settings = servers(logging={"level": "DEBUG", "file": "onetool.log"})
    async with local(tmp_path, settings) as (client, _, _):
        await execute(
            client,
            "shot = await alpha.image()\n"
            'await ot_util.write_image(shot, "secret-name-71.png")\n'
            "return await ot_util.read_image(shot)",
        )
    records = (tmp_path / "onetool.log").read_text()
    records += "".join(path.read_text() for path in tmp_path.rglob("usage/*.jsonl"))
    assert PNG_B64[:40] not in records and "secret-name-71" not in records


async def test_image_ref_sends_image_data_only_in_tool_arguments(tmp_path: Path) -> None:
    async with local(tmp_path, servers()) as (client, _, _):
        await value(client, 'await ot_util.write_image(await alpha.image(), "saved.png")')
        marker = await value(
            client, 'return await ot_util.image_ref(await alpha.image(), as_="data_url")'
        )
        assert set(marker) == {"$onetool_image", "as"} and marker["as"] == "data_url"
        # Several markers, at any depth, from a placeholder, a handle and a saved name.
        sent = await value(
            client,
            "shot = await alpha.image()\n"
            "return await alpha.upload(files=[\n"
            '    {"raw": await ot_util.image_ref(shot)},\n'
            '    {"url": await ot_util.image_ref(shot["handle"], "data_url")},\n'
            '    await ot_util.image_ref("saved.png"),\n'
            '], note="kept")',
        )
        assert sent == {
            "files": [
                {"raw": PNG_B64},
                {"url": f"data:image/png;base64,{PNG_B64}"},
                PNG_B64,
            ],
            "note": "kept",
        }
        gone = await refusal(
            client,
            "shot = await alpha.image()\n"
            "marker = await ot_util.image_ref(shot)\n"
            'await results.delete(shot["handle"])\n'
            "return await alpha.upload(files=[marker])",
        )
        assert "nothing was sent" in gone and PNG_B64[:40] not in gone
        refused = await execute(
            client, 'return await ot_util.image_ref("saved.png", as_="hex")', raise_on_error=False
        )
        assert refused.is_error and 'as_ is "base64" or "data_url"' in refused.content[0].text
        for image in ([1], "/etc/hosts"):
            text = await refusal(client, f"return await ot_util.image_ref({image!r})")
            assert "placeholder" in text or "an image name is relative" in text
