"""Images in Python: stored as files, shown when code returns them, saved by name.

Stand-in for a FastMCP gap: CodeMode's `_unwrap_tool_result` turns every non-text block into
its repr, base64 included. On the Python path OneTool takes image blocks out first, keeps their
bytes in the result store and gives Python a placeholder. Upgrade check: delete `placeholders`
when CodeMode projects non-text content itself.

Python never holds image bytes. `ot_util.read_image` gives a reference block, and the bytes
are read only when `execute` returns it, as a real MCP image. `ot_util.write_image` copies a
stored image into `runtime/<config>/images/`, the sandbox's only file write.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent

from onetool.names import IMAGE_REF_FORMATS as REF_FORMATS
from onetool.results import IMAGE_TYPES, ResultFiles, encoded, sniffed

if TYPE_CHECKING:
    from onetool.gateway import Gateway

# A marker image_ref returns: replaced by the image's data in a tool's arguments, on the host.
MARKER = "$onetool_image"
# A read_image block: what code returns to show an image. It holds no image data.
BLOCK_KEYS = {"type", "mimeType", "bytes"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


async def placeholders(results: ResultFiles, result: ToolResult, source: str) -> ToolResult:
    """A tool's result for Python with each image block stored and replaced by its
    placeholder. Text stays text; a single image is its placeholder, and several blocks
    are {"content": [...]} in order. Structured content wins, as in CodeMode."""
    if result.structured_content is not None or not any(
        isinstance(block, ImageContent) for block in result.content
    ):
        return result
    parts: list[Any] = []
    for block in result.content:
        if isinstance(block, ImageContent):
            try:
                data = base64.b64decode(block.data, validate=True)
            except (binascii.Error, ValueError):
                parts.append({"type": "image", "mimeType": block.mime_type, "error": "not base64"})
                continue
            parts.append(await results.store_image(data, block.mime_type, source))
        elif isinstance(block, TextContent):
            parts.append(block.text)
        else:
            parts.append(str(block))  # What CodeMode gives for any other block.
    value = parts[0] if len(parts) == 1 else {"content": parts}
    return ToolResult(
        content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structured_content=value,
        is_error=result.is_error,
        meta=result.meta,
    )


def folder(gateway: Gateway) -> Path:
    """OneTool's own images folder: runtime/<config>/images, git-ignored with runtime."""
    return gateway.config.runtime / "images"


def named(gateway: Gateway, name: Any) -> Path:
    """A relative name inside the images folder; never `..`, an absolute path, or a
    symlink anywhere along the way."""
    parts = name.split("/") if isinstance(name, str) else []
    if not parts or not all(NAME.fullmatch(part) for part in parts):
        raise ToolError(
            "an image name is relative, such as shots/home.png: letters, digits, . _ - and /, "
            "with no .. and no leading /"
        )
    base = folder(gateway)
    if any(base.joinpath(*parts[:depth]).is_symlink() for depth in range(len(parts) + 1)):
        raise ToolError("the images folder path holds a symlink; nothing was read or written")
    return base.joinpath(*parts)


def source_of(gateway: Gateway, image: Any) -> tuple[Path, str, dict[str, Any]]:
    """The file, MIME type and reference of an image given as a placeholder, a read_image
    block, a store handle, or a name write_image saved. Nothing else on disk is read."""
    results = gateway.results
    if isinstance(image, dict) and image.get("type") == "image":
        reference = image.get("handle", image.get("name"))
        handle = "handle" in image
    else:
        reference = image
        handle = isinstance(image, str) and (
            image in results.entries or image in results.tombstones
        )
    if not isinstance(reference, str):
        raise ToolError(
            "read_image and write_image take an image placeholder, a store handle, or a "
            "name write_image saved"
        )
    if handle:
        entry = results.image(reference)  # An evicted or deleted handle says which.
        return entry.path, entry.format, {"handle": reference}
    path = named(gateway, reference)
    mime = None
    if path.is_file():
        with path.open("rb") as stream:  # The first bytes name the format; not the whole file.
            mime = sniffed(stream.read(16))
    if mime is None:
        raise ToolError(f"no image named {reference} in the images folder")
    return path, mime, {"name": reference}


async def read_image(gateway: Gateway, image: Any) -> dict[str, Any]:
    """A reference block for a stored image: return it from execute to show the image."""
    path, mime, reference = source_of(gateway, image)
    size = (await asyncio.to_thread(path.stat)).st_size
    return {"type": "image", "mimeType": mime, "bytes": size, **reference}


async def write_image(gateway: Gateway, image: Any, name: str, overwrite: bool = False) -> str:
    """Save an image under a name in runtime/<config>/images/; return its absolute path."""
    path, declared, _ = source_of(gateway, image)
    target = named(gateway, name)
    limit = gateway.config.model.ot_util.max_images_bytes

    def write() -> str:
        data = path.read_bytes()
        mime = sniffed(data)
        if mime is None:
            raise ToolError("only png, jpeg, gif and webp images are written; nothing was written")
        if mime != declared:
            raise ToolError(f"the bytes are {mime}, not {declared}; nothing was written")
        if target.suffix.lower() not in IMAGE_TYPES[mime]:
            raise ToolError(
                f"the bytes are {mime}, so the name ends in {' or '.join(IMAGE_TYPES[mime])}"
            )
        base = folder(gateway)
        used = sum(
            (Path(root) / file).lstat().st_size
            for root, _, files in os.walk(base)
            for file in files
            if Path(root, file) != target
        )
        if used + len(data) > limit:
            raise ToolError(
                f"the images folder holds {used:,} bytes; this {len(data):,}-byte image would "
                f"pass ot_util.max_images_bytes ({limit:,}). Delete files there or raise it"
            )
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if any(step.is_symlink() for step in [base, *target.parents] if step.is_relative_to(base)):
            raise ToolError("the images folder path holds a symlink; nothing was written")
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_TRUNC if overwrite else os.O_EXCL)
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError:
            raise ToolError(f"{name} exists; pass overwrite=True to replace it") from None
        except OSError:
            raise ToolError(f"{name} could not be written; nothing was written") from None
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        return str(target)

    return await asyncio.to_thread(write)


async def image_ref(gateway: Gateway, image: Any, as_: str = "base64") -> dict[str, str]:
    """A marker for an image, replaced by its data where code passes it as a tool argument."""
    if as_ not in REF_FORMATS:
        raise ToolError('as_ is "base64" or "data_url"')
    _, _, reference = source_of(gateway, image)
    return {MARKER: reference.get("handle") or reference["name"], "as": as_}


async def with_images(gateway: Gateway, arguments: dict[str, Any]) -> dict[str, Any]:
    """A tool's arguments with each image_ref marker, at any depth, replaced by the image's
    data. A marker whose image is gone fails the call before anything is sent."""

    async def replaced(item: Any) -> Any:
        if isinstance(item, dict):
            if set(item) == {MARKER, "as"} and item["as"] in REF_FORMATS:
                try:
                    path, mime, _ = source_of(gateway, item[MARKER])
                except ToolError as exc:
                    raise ToolError(f"image {item[MARKER]}: {exc}; nothing was sent") from None
                data = base64.b64encode(await asyncio.to_thread(path.read_bytes)).decode()
                return f"data:{mime};base64,{data}" if item["as"] == "data_url" else data
            return {key: await replaced(value) for key, value in item.items()}
        if isinstance(item, list):
            return [await replaced(value) for value in item]
        return item

    if MARKER not in json.dumps(arguments, default=str):
        return arguments
    return {key: await replaced(value) for key, value in arguments.items()}


def blocks(value: Any) -> list[dict[str, Any]]:
    """The read_image blocks a returned value holds, at any depth, in order."""
    found: list[dict[str, Any]] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            keys = set(item)
            if item.get("type") == "image" and keys in (
                BLOCK_KEYS | {"handle"},
                BLOCK_KEYS | {"name"},
            ):
                found.append(item)
            else:
                stack.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            stack.extend(reversed(item))
    return found


async def attach(gateway: Gateway, result: ToolResult, value: Any) -> ToolResult:
    """The reply with each returned read_image block sent as a real MCP image. One over
    ot_util.max_image_bytes, or past execution.max_output_bytes, stays named instead."""
    found = blocks(value) if not result.is_error else []
    if not found:
        return result
    cap = gateway.config.model.execution.max_output_bytes
    largest = gateway.config.model.ot_util.max_image_bytes
    content = list(result.content)
    used = len(encoded(result))
    left = []
    for block in found:
        try:
            path, mime, reference = source_of(gateway, block)
        except ToolError as exc:
            left.append(f"{block.get('handle') or block.get('name')}: {exc}")
            continue
        label = reference.get("handle") or reference.get("name")
        size = (await asyncio.to_thread(path.stat)).st_size
        cost = 4 * -(-size // 3) + 64
        if size > largest:
            left.append(
                f"{label}: {size:,} bytes, over ot_util.max_image_bytes ({largest:,}); open {path}"
            )
        elif used + cost > cap:
            left.append(
                f"{label}: past execution.max_output_bytes ({cap:,}); return it in another "
                f"call or open {path}"
            )
        else:
            data = await asyncio.to_thread(path.read_bytes)
            content.append(
                ImageContent(type="image", data=base64.b64encode(data).decode(), mime_type=mime)
            )
            used += cost
    if left:
        content.append(
            TextContent(type="text", text="[Images not shown: " + "; ".join(left) + ".]")
        )
    return result.model_copy(update={"content": content})
