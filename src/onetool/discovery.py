"""One compact help surface over observed/native catalog metadata."""

from __future__ import annotations

import asyncio
import difflib
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastmcp.tools import Tool
from pydantic import Field

from onetool.sandbox import dot_callable

if TYPE_CHECKING:
    from onetool.gateway import Gateway


def compact(value: Any) -> Any:
    """Drop nulls and empty containers, so help costs the reader no tokens for nothing."""
    if isinstance(value, dict):
        cleaned = {key: compact(item) for key, item in value.items()}
        return {key: item for key, item in cleaned.items() if item not in (None, [], {}, "")}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


class Discovery:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    def factory(self, get_catalog: Any) -> Tool:
        return Tool.from_function(self.help, name="help")

    async def help(
        self,
        query: Annotated[
            str | None,
            Field(description="Empty for the overview; a server name, a tool name, or words"),
        ] = None,
        detail: Literal["names", "default", "signatures", "full"] = "default",
    ) -> dict[str, Any]:
        """Show servers, state and rules; or one server's tools; or one tool with what it returns.

        Other words list matching servers and tools. Use detail="signatures" for compact call
        forms with return shapes. Never calls a tool or connects a server.
        """
        gateway = self.gateway
        for backend in gateway.backends.values():
            if backend.enabled and backend.state == "ready":
                try:
                    backend.observe_tools(await backend.provider.list_tools())
                except Exception:
                    pass  # Middleware retains the safe availability error.
        tools = {
            tool.name: tool
            for backend in gateway.backends.values()
            if backend.enabled
            for tool in backend.observed_tools
            if backend.state == "ready"
        }
        servers = gateway.status_snapshot()["servers"]
        if not query:
            data = {
                "servers": servers,
                "usage": ("await server.tool(**kwargs) or await call_tool(exact_name, arguments)"),
                "rules": [
                    "return selects the answer; print is for diagnostics, captured and bounded",
                    "help(tool) shows what Python receives from each tool",
                    "Python here is the Monty subset; onetool_status lists what is unsupported",
                    "never replay a call whose outcome is unknown",
                ],
                "admin": ["onetool_status", "onetool_servers", "onetool_reload", "onetool_results"],
                "hint": "Enable a lazy server for discovery; inspect get_schema before calling.",
            }
        elif query in tools:
            tool = tools[query]
            data = self.tool_detail(tool, detail)
        elif query in servers:
            backend = gateway.backends[query]
            data = {
                "server": query,
                **servers[query],
                "configured_instructions": backend.config.instructions,
                "tools": [
                    self.tool_detail(tool, detail)
                    for tool in backend.observed_tools
                    if backend.state == "ready"
                ],
            }
            if backend.state == "ready":
                try:
                    resources, prompts = await asyncio.gather(
                        backend.provider.list_resources()
                        if backend.capabilities.get("resources")
                        else self.empty(),
                        backend.provider.list_prompts()
                        if backend.capabilities.get("prompts")
                        else self.empty(),
                    )
                    data["resources"] = [str(resource.uri) for resource in resources]
                    data["prompts"] = [prompt.name for prompt in prompts]
                except Exception:
                    data["capability_warning"] = "Resource/prompt metadata unavailable"
            else:
                data["next_action"] = f'Use onetool_servers(action="enable", name="{query}")'
        else:
            lowered = query.casefold()
            close = set(difflib.get_close_matches(query, list(tools) + list(servers), n=5))
            server_matches = [
                name
                for name, info in servers.items()
                if name in close
                or lowered in name.casefold()
                or lowered in (info.get("description") or "").casefold()
            ]
            tool_matches = [
                tool
                for name, tool in tools.items()
                if name in close
                or lowered in name.casefold()
                or lowered in (tool.description or "").casefold()
            ]
            data = {
                "servers": {name: servers[name] for name in sorted(server_matches)},
                "tools": [
                    self.tool_detail(tool, detail)
                    for tool in sorted(tool_matches, key=lambda t: t.name)
                ],
            }
        data = compact(data)
        if not data:
            data = {
                "message": "Nothing matches. Call help with no query to see the servers, "
                "or search to find tools by task."
            }
        return gateway.results.fit(data)

    @staticmethod
    async def empty() -> list[Any]:
        return []

    def tool_detail(self, tool: Tool, detail: str) -> dict[str, Any]:
        if detail == "names":
            return {"name": tool.name}
        server = max(
            (name for name in self.gateway.backends if tool.name.startswith(name + "_")), key=len
        )
        member = tool.name[len(server) + 1 :]
        properties = tool.parameters.get("properties", {})
        required = set(tool.parameters.get("required", []))
        # Required parameters first, so the signature is valid Python; call with keywords.
        params = [name for name in properties if name in required] + [
            name + "=" + repr(schema.get("default", None))
            for name, schema in properties.items()
            if name not in required
        ]
        dotted = dot_callable(server, member)
        signature = (
            f"{server}.{member}(" + ", ".join(params) + ")"
            if dotted
            else f"call_tool({tool.name!r}, arguments)"
        )
        returns = self.return_shape(tool)
        data: dict[str, Any] = {
            "name": tool.name,
            "signature": signature,
            "returns": returns,
            "description": tool.description,
        }
        if detail == "signatures":
            line = (tool.description or "").split("\n")[0]
            shape = returns.partition(": ")[2] if returns.startswith("dict: {") else returns[:4]
            return {"signature": f"{signature} -> {shape.rstrip(':')}  # {line}"}
        if detail == "full":
            data["parameters"] = tool.parameters
            if tool.output_schema:
                data["output_schema"] = tool.output_schema
            data["call_tool"] = f'await call_tool("{tool.name}", arguments)'
        return data

    @staticmethod
    def return_shape(tool: Tool) -> str:
        """What Python receives: structured content with an output schema, otherwise text."""
        schema = tool.output_schema
        if not schema:
            return "str: the tool's text output; parse JSON yourself if it is JSON"

        def kind(item: dict[str, Any]) -> str:
            value = item.get("type")
            if value == "array":
                return kind(item.get("items") or {}) + "[]"
            return "|".join(value) if isinstance(value, list) else str(value or "any")

        properties = schema.get("properties") or {}
        if schema.get("x-fastmcp-wrap-result"):
            return f'dict: {{"result": {kind(properties.get("result", {}))}}}'
        if properties:
            keys = ", ".join(f"{key}: {kind(value)}" for key, value in properties.items())
            return f"dict: {{{keys}}}"
        return "dict: structured content with keys the schema does not declare"
