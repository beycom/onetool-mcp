"""Owned MCP fixtures. Run with --transport stdio or --transport http --port N."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool, ToolResult
from mcp import types as mt
from mcp.types import ImageContent, TextContent
from pydantic import Field


def build_server(events: Path | None = None, catalog_delay: float = 0) -> FastMCP:
    # The environment, which a server definition's fingerprint leaves out, lets a test change
    # the reported version or the tool list between starts of the same definition.
    server = FastMCP(
        "gateway-fixture",
        instructions="Fixture native usage instructions",
        version=os.environ.get("ONETOOL_FIXTURE_VERSION") or None,
    )
    if os.environ.get("ONETOOL_FIXTURE_EXTRA"):
        server.add_tool(Tool.from_function(lambda: "extra", name="extra"))
    count = 0
    # Also from the environment, so a cached list stays valid while listing turns slow.
    catalog_delay = catalog_delay or float(os.environ.get("ONETOOL_FIXTURE_CATALOG_DELAY", 0))

    def record(event: str) -> None:
        if events:
            with events.open("a") as stream:
                stream.write(
                    json.dumps({"event": event, "pid": os.getpid(), "time": time.time()}) + "\n"
                )

    class CatalogProbe(Middleware):
        async def on_request(self, context, call_next):
            if context.method in {"initialize", "server/discover"}:
                record("handshake")
            return await call_next(context)

        async def on_list_prompts(self, context, call_next):
            if os.environ.get("ONETOOL_FIXTURE_SLOW_LISTING"):
                await asyncio.sleep(30)
            return await call_next(context)

        async def on_list_tools(self, context, call_next):
            record("list-tools")
            if catalog_delay:
                await asyncio.sleep(catalog_delay)
            return await call_next(context)

    server.add_middleware(CatalogProbe())
    record("start")

    class FreeFormTool(Tool):
        async def run(self, arguments: dict[str, Any]) -> ToolResult:
            record("freeform")
            return ToolResult(content=json.dumps(arguments), structured_content=arguments)

    server.add_tool(
        FreeFormTool(name="freeform", parameters={"type": "object", "additionalProperties": True})
    )
    if os.environ.get("ONETOOL_FIXTURE_WORDING"):
        # An argument named by a Python keyword, and a description with an abbreviation
        # and words outside ASCII.
        server.add_tool(
            FreeFormTool(
                name="window",
                description="Return the rows in a range, e.g. 1 to 5, inclusive. "
                "Zählt die Größe des Bereichs.",
                parameters={
                    "type": "object",
                    "properties": {"from": {"type": "integer"}, "to": {"type": "integer"}},
                    "required": ["from", "to"],
                    "additionalProperties": False,
                },
            )
        )

    @server.tool
    def add(a: int, b: int) -> dict:
        """Add two integers."""
        record("add")
        return {"value": a + b}

    @server.tool
    def beta_add(a: int, b: int) -> dict:
        """Provide a deliberate cross-namespace collision for alpha/alpha_beta."""
        return {"value": a + b}

    @server.tool
    def echo(value: str) -> ToolResult:
        """Return literal text without a schema."""
        return ToolResult(content=[TextContent(type="text", text=value)])

    @server.tool(name="_hidden")
    def underscore(value: str) -> dict:
        record("underscore")
        return {"value": value}

    @server.tool(name="odd-tool")
    def odd_tool(value: str) -> dict:
        """An exact non-identifier tool name, with no synthesized alias."""
        return {"value": value}

    @server.tool
    def counter() -> dict:
        """Increment process-local state and report the PID."""
        nonlocal count
        record("counter")
        count += 1
        return {"count": count, "pid": os.getpid()}

    @server.tool
    def image() -> ToolResult:
        """Return one tiny PNG image."""
        png = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
            "x8AAwMCAO+jBakAAAAASUVORK5CYII="
        )
        return ToolResult(content=[ImageContent(type="image", data=png, mimeType="image/png")])

    @server.tool
    def picture(caption: str = "", mime_type: str = "image/png") -> ToolResult:
        """Return the tiny PNG under a chosen MIME type, after a caption block if given."""
        png = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
            "x8AAwMCAO+jBakAAAAASUVORK5CYII="
        )
        caption_block = [TextContent(type="text", text=caption)] if caption else []
        image = ImageContent(type="image", data=png, mimeType=mime_type)
        return ToolResult(content=[*caption_block, image])

    @server.tool
    def upload(files: list, note: str = "") -> dict:
        """Return the arguments it was sent, to show what reached the server."""
        return {"files": files, "note": note}

    @server.tool
    def fail() -> None:
        """Deliberately fail."""
        raise ToolError("fixture deliberate error")

    @server.tool
    async def delay(seconds: float = 30) -> str:
        """Block until completed or cancelled; record both outcomes."""
        record("delay-start")
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            record("delay-cancelled")
            raise
        record("delay-complete")
        return "completed"

    @server.tool
    async def progress(token: str, ctx: Context) -> dict:
        """Send caller-specific progress before and after an overlap point."""
        await ctx.report_progress(0, 1, token)
        await asyncio.sleep(0.1)
        await ctx.report_progress(1, 1, token)
        return {"token": token}

    @server.tool
    def large(size: int = 1024) -> ToolResult:
        """Return exactly size ASCII characters."""
        return ToolResult(content=[TextContent(type="text", text="x" * size)])

    @server.tool
    def append_once() -> dict:
        """Record one non-idempotent side effect."""
        record("append")
        return {"appended": True}

    @server.tool
    def append_result(size: int, error: bool = False) -> ToolResult:
        """Append once, then return a large success or error."""
        record("append")
        return ToolResult(content=[TextContent(type="text", text="x" * size)], is_error=error)

    @server.tool
    async def append_wait(seconds: float = 30) -> dict:
        """Perform one side effect, then wait so a control can interrupt the outcome."""
        record("append-wait")
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            record("append-wait-cancelled")
            raise
        return {"appended": True}

    @server.tool
    def interrupt() -> None:
        """Append once then lose the connection after dispatch."""
        record("append-interrupt")
        os._exit(17)

    @server.tool
    def fail_secret() -> None:
        """Return a configured sentinel in an error for redaction checks."""
        raise ToolError(os.environ.get("ONETOOL_FIXTURE_SECRET", "no-secret"))

    @server.tool
    def secret_resources() -> ToolResult:
        """Return the configured sentinel inside an embedded resource and a resource link."""
        secret = os.environ.get("ONETOOL_FIXTURE_SECRET", "no-secret")
        return ToolResult(
            content=[
                mt.EmbeddedResource(
                    type="resource",
                    resource=mt.TextResourceContents(
                        uri=f"fixture://doc?token={secret}", text=f"text {secret}"
                    ),
                ),
                mt.ResourceLink(
                    type="resource_link",
                    uri=f"fixture://link/{secret}",
                    name=f"link {secret}",
                    description=f"about {secret}",
                ),
            ]
        )

    @server.tool
    def header() -> str:
        """Return only the owned HTTP header for transport wiring proof."""
        from fastmcp.server.dependencies import get_http_request

        return get_http_request().headers.get("X-Fixture-Token", "absent")

    @server.tool
    def configure(
        name: Annotated[str, Field(description="The setting's name. Case matters.")],
        o1: Annotated[str, Field(description="First option. Empty keeps it.")] = "",
        o2: str = "",
        o3: str = "",
        o4: str = "",
        o5: str = "",
        o6: str = "",
        o7: str = "",
        o8: str = "",
        o9: str = "",
        o10: str = "",
    ) -> dict:
        """Configure a named setting. This second sentence is long and only full detail shows it."""
        return {"name": name}

    @server.tool
    def authorization_digest() -> str:
        """SHA-256 of the Authorization header, so tests check it without seeing it."""
        import hashlib

        from fastmcp.server.dependencies import get_http_request

        value = get_http_request().headers.get("Authorization", "")
        return hashlib.sha256(value.encode()).hexdigest()

    @server.tool
    def env_digests(keys: list[str]) -> dict:
        """Prove environment delivery without returning credential values."""
        import hashlib

        return {key: hashlib.sha256(os.environ.get(key, "").encode()).hexdigest() for key in keys}

    @server.tool
    def environment() -> dict:
        """Report environment key names and presence of the owned test sentinel."""
        return {"names": sorted(os.environ), "sentinel": "ONETOOL_TEST_PARENT_SECRET" in os.environ}

    @server.tool
    async def change_catalog(enabled: bool) -> str:
        """Add or remove a tool using public FastMCP registration APIs."""
        if enabled:
            server.add_tool(Tool.from_function(lambda: "dynamic", name="dynamic"))
        else:
            server.local_provider.remove_tool("dynamic")
        return "changed"

    @server.tool
    def square(n: int) -> int:
        """Square an integer; declares a typed result."""
        return n * n

    @server.tool
    def squares(n: int) -> list[int]:
        """Squares from 1 to n; declares a typed list."""
        return [i * i for i in range(1, n + 1)]

    @server.tool
    def upper(value: str) -> str:
        """Upper-case a string; declares a typed string."""
        return value.upper()

    @server.tool
    def boxed(value: str) -> dict:
        """Return {"result": value} as a plain object, with no wrap marker."""
        return {"result": value}

    @server.tool
    async def notify(ctx: Context) -> str:
        """Send one upstream log message and one tools/list_changed notification."""
        await ctx.info("fixture-log-notification")
        await ctx.send_notification(mt.ToolListChangedNotification())
        return "notified"

    @server.resource("fixture://value")
    def resource() -> str:
        return "fixture resource"

    @server.resource("fixture://item/{key}")
    def item(key: str) -> str:
        return f"item {key}"

    @server.prompt
    def greeting(name: str) -> str:
        return f"Hello {name}"

    if os.environ.get("ONETOOL_FIXTURE_SLOW_PROMPT"):

        @server.prompt
        async def slow() -> str:
            await asyncio.sleep(30)
            return "late"

    return server


def build_vendor(events: Path | None = None) -> FastMCP:
    """A server named its author's way: one shared prefix, capitals and a hyphen."""
    server = FastMCP("vendor-fixture")

    def record(event: str) -> None:
        if events:
            with events.open("a") as stream:
                stream.write(json.dumps({"event": event, "pid": os.getpid()}) + "\n")

    class ListProbe(Middleware):
        async def on_list_prompts(self, context, call_next):
            if os.environ.get("ONETOOL_FIXTURE_SLOW_LISTING"):
                await asyncio.sleep(30)
            return await call_next(context)

        async def on_list_tools(self, context, call_next):
            record("list-tools")
            return await call_next(context)

    server.add_middleware(ListProbe())
    read_only = mt.ToolAnnotations(readOnlyHint=True)

    def tool(name: str, annotations: mt.ToolAnnotations | None = None) -> None:
        def run(value: str = "") -> dict:
            record("call:" + name)
            return {"tool": name, "value": value}

        server.add_tool(Tool.from_function(run, name=name, annotations=annotations))

    tool("acme_getPage", read_only)
    tool("acme_get_page_children", read_only)
    tool("acme_list-items", read_only)
    tool("acme_search", read_only)
    tool("acme_delete_page", mt.ToolAnnotations(destructiveHint=True))

    @server.tool(name="acme_add_unprefixed")
    async def add_unprefixed(ctx: Context) -> str:
        """Add a tool without the shared prefix and announce it."""
        tool("other_tool")
        await ctx.send_notification(mt.ToolListChangedNotification())
        return "added"

    @server.tool(name="acme_announce")
    async def announce(ctx: Context) -> str:
        """Add a tool and tell clients the tool list changed."""
        tool("acme_get_extra", read_only)
        await ctx.send_notification(mt.ToolListChangedNotification())
        return "announced"

    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--events", type=Path)
    parser.add_argument("--stderr-text")
    parser.add_argument("--catalog-delay", type=float, default=0)
    parser.add_argument("--vendor", action="store_true")
    args = parser.parse_args()
    if args.stderr_text:
        import sys

        print(args.stderr_text, file=sys.stderr)
    server = (
        build_vendor(args.events) if args.vendor else build_server(args.events, args.catalog_delay)
    )
    if args.transport == "stdio":
        server.run(show_banner=False)
    else:
        server.run(transport="http", host="127.0.0.1", port=args.port, show_banner=False)


if __name__ == "__main__":
    main()
