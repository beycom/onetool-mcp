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

if TYPE_CHECKING:
    from onetool.gateway import Gateway


class Catalog(Provider):
    """Replaceable native providers; reject namespace collisions before deduplication."""

    def __init__(self, gateway: Gateway):
        super().__init__()
        self.gateway = gateway

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        # Native aggregate lookup also asks mounted providers about admin names.
        if name.startswith("onetool_"):
            return None
        prefix, separator, _ = name.rpartition("_")
        while separator:
            backend = self.gateway.backends.get(prefix)
            if backend is not None and backend.enabled:
                if any(
                    prefix.startswith(other.name + "_") and other.enabled
                    for other in self.gateway.backends.values()
                ):
                    return await super()._get_tool(name, version)
                return await backend.resolve(name, version)
            prefix, separator, _ = prefix.rpartition("_")
        return None

    async def _list_tools(self) -> Sequence[Tool]:
        if not self.live_request() or self.gateway.prompt_or_resource.get():
            return []
        scope = self.gateway.catalog_scope.get()
        backends = [
            backend
            for backend in self.gateway.backends.values()
            if backend.enabled and (scope is None or backend.name in scope)
        ]
        results = await asyncio.gather(
            *(backend.catalog() for backend in backends), return_exceptions=True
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
                        f"Namespace collision: {first}/{tool.name[len(first) + 1 :]} and "
                        f"{backend.name}/{tool.name[len(backend.name) + 1 :]}"
                    )
                names[tool.name] = backend.name
                tools.append(tool)
        return tools

    def live_request(self) -> bool:
        return self.gateway.catalog_allowed.get()

    async def _list_resources(self) -> Sequence[Resource]:
        return await self.aggregate(lambda provider: provider.list_resources())

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        return await self.aggregate(lambda provider: provider.list_resource_templates())

    async def _list_prompts(self) -> Sequence[Prompt]:
        return await self.aggregate(lambda provider: provider.list_prompts())

    async def aggregate[T](self, call: Callable[[Provider], Awaitable[Sequence[T]]]) -> list[T]:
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
