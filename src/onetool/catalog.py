"""The native provider over every backend; rejects namespace collisions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

from fastmcp.exceptions import ToolError
from fastmcp.prompts import Prompt
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

from onetool.names import split, unprefixed

if TYPE_CHECKING:
    from onetool.gateway import Gateway


class Catalog(Provider):
    """Replaceable native providers; reject namespace collisions before deduplication.

    Stand-in for a FastMCP gap: AggregateProvider only warns when two providers list one
    tool name, and serves one of them; OneTool refuses, naming both sources. Upgrade check:
    an AggregateProvider option that rejects duplicates."""

    def __init__(self, gateway: Gateway):
        super().__init__()
        self.gateway = gateway

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        # Native gather_listings lookup also asks mounted providers about admin names.
        if name.startswith("onetool_"):
            return None
        enabled = [name for name, backend in self.gateway.backends.items() if backend.enabled]
        found = split(name, enabled)
        if found is None:
            return None
        if split(found[0], enabled) is not None:
            return await super()._get_tool(name, version)
        return await self.gateway.backends[found[0]].resolve(name, version)

    async def _list_tools(self) -> Sequence[Tool]:
        if not self.live_request() or self.gateway.prompt_or_resource.get():
            return []
        if (tool := self.gateway.dispatching.get()) is not None:
            return [tool]  # See Execution.call_tool.
        scope = self.gateway.catalog_scope.get()
        backends = [
            backend
            for backend in self.gateway.backends.values()
            if backend.enabled and (scope is None or backend.name in scope)
        ]
        results = await asyncio.gather(
            *(backend.read_catalog() for backend in backends), return_exceptions=True
        )
        names: dict[str, str] = {}
        tools: list[Tool] = []
        for backend, result in zip(backends, results, strict=True):
            if isinstance(result, BaseException):
                continue
            for tool in result:
                if tool.name in names:
                    first = names[tool.name]
                    raise ToolError(
                        f"Namespace collision: {first}/{unprefixed(tool.name, first)} and "
                        f"{backend.name}/{unprefixed(tool.name, backend.name)}"
                    )
                names[tool.name] = backend.name
                tools.append(tool)
        return tools

    def live_request(self) -> bool:
        return self.gateway.catalog_allowed.get()

    async def _list_resources(self) -> Sequence[Resource]:
        return await self.gather_listings(lambda provider: provider.list_resources())

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        return await self.gather_listings(lambda provider: provider.list_resource_templates())

    async def _list_prompts(self) -> Sequence[Prompt]:
        return await self.gather_listings(lambda provider: provider.list_prompts())

    async def gather_listings[T](
        self, call: Callable[[Provider], Awaitable[Sequence[T]]]
    ) -> list[T]:
        if not self.live_request():
            return []
        results = await asyncio.gather(
            *(
                call(backend.provider)
                for backend in self.gateway.backends.values()
                if backend.enabled
            ),
            return_exceptions=True,
        )
        return [
            component
            for result in results
            if not isinstance(result, BaseException)
            for component in result
        ]
