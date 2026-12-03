"""Proxy mode: list chosen upstream tools to the client beside OneTool's own.

One public Provider added to the gateway server, reading each server's kept tool list.
Proved in planning/tmp/2026-12-03-proxied-tools/poc_gateway.py.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from fastmcp.server.providers import Provider
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec

from onetool.diagnostics import event
from onetool.discovery import first_sentence
from onetool.names import curation, matches

if TYPE_CHECKING:
    from onetool.gateway import Backend, Gateway

# Seconds one proxy-mode server may take to list when the client lists, at most; a server
# with a shorter timeout_seconds is waited on no longer than that.
LIST_TIMEOUT = 10


class Listed(Provider):
    def __init__(self, gateway: Gateway):
        super().__init__()
        self.gateway = gateway
        self.warnings: dict[str, str] = {}  # server -> why it was left out of the last list

    def mode(self, backend: Backend) -> str:
        """A server's own mode; a `proxy` list implies proxy mode; else the top-level mode."""
        config = backend.config
        if config.mode is not None:
            return config.mode
        return "proxy" if config.proxy is not None else self.gateway.config.model.mode

    def proxied(self) -> list[Backend]:
        return [backend for backend in self.gateway.backends.values() if self.lists(backend)]

    def lists(self, backend: Backend) -> bool:
        return backend.enabled and self.mode(backend) == "proxy"

    def why(self, backend: Backend, name: str) -> str | None:
        """Why the server lists this kept tool, or None when it does not. Copies nothing."""
        if backend.config.proxy is None:
            return "mode: proxy"
        member = name[len(backend.name) + 1 :]
        original = backend.renamed.get(member, member)
        rule = next(
            (rule for rule in backend.config.proxy if matches(rule, member, original)), None
        )
        return None if rule is None else f"proxy: {rule}"

    def reasons(self, backend: Backend) -> dict[str, str]:
        """{name: why} for each tool the server lists, from its kept list."""
        return {
            tool.name: why for tool in backend.tools or () if (why := self.why(backend, tool.name))
        }

    def listed(self, backend: Backend, name: str) -> bool:
        """A kept tool this server lists."""
        kept = any(tool.name == name for tool in backend.tools or ())
        return kept and self.why(backend, name) is not None

    def present(self, backend: Backend, tool: Tool) -> Tool:
        member = tool.name[len(backend.name) + 1 :]
        _, item = curation(backend.config.tools, member, backend.renamed.get(member, member))
        detail = (item.listing if item is not None else None) or backend.config.listing
        update: dict[str, Any] = {}
        if self.gateway.config.model.client_hints:
            update["meta"] = {**(tool.meta or {}), "anthropic/alwaysLoad": True}
        properties = tool.parameters.get("properties", {})
        if detail == "compact":
            # Words the user wrote stay whole: the tool's description and any argument's.
            written = item is not None and item.description is not None
            update["description"] = (
                tool.description if written else first_sentence(tool.description)
            )
            notes = {
                name: argument.description
                for name, argument in (item.arguments.items() if item is not None else ())
                if argument.description
            }
            update["parameters"] = {
                "type": "object",
                "properties": {
                    name: {"description": notes[name]} if name in notes else {}
                    for name in properties
                },
                "required": [n for n in tool.parameters.get("required", []) if n in properties],
            }
            update["output_schema"] = None
        elif detail == "name":
            update.update(description=None, parameters={"type": "object"}, output_schema=None)
        return tool.model_copy(update=update) if update else tool

    def detail(self, name: str) -> str | None:
        """The listed detail of a proxied tool, or None when it is not listed."""
        server = self.gateway.server_of(name)
        if server is None:
            return None
        backend = self.gateway.backends[server]
        if not self.lists(backend) or not self.listed(backend, name):
            return None
        member = name[len(server) + 1 :]
        _, item = curation(backend.config.tools, member, backend.renamed.get(member, member))
        return (item.listing if item is not None else None) or backend.config.listing

    async def bounded(self, backend: Backend) -> None:
        limit = min(LIST_TIMEOUT, backend.config.timeout_seconds)
        try:
            async with asyncio.timeout(limit):
                await backend.catalog()
            self.warnings.pop(backend.name, None)
        except Exception as exc:
            # The server's own timeout can fire first, as a recorded timeout failure.
            late = isinstance(exc, TimeoutError) or (
                (backend.failure_info or {}).get("category") == "timeout"
            )
            self.warnings[backend.name] = "left out of the tool list: " + (
                f"no answer in {limit:g}s" if late else type(exc).__name__
            )

    async def _list_tools(self) -> Sequence[Tool]:
        backends = self.proxied()
        names = {backend.name for backend in backends}
        self.warnings = {name: why for name, why in self.warnings.items() if name in names}
        await asyncio.gather(*(self.bounded(backend) for backend in backends))
        tools = []
        for backend in backends:
            chosen = [
                self.present(backend, tool)
                for tool in backend.tools or ()
                if self.why(backend, tool.name)
            ]
            event(
                self.gateway.logger,
                "listing",
                level=logging.DEBUG,
                server=backend.name,
                listed=len(chosen),
                count=len(backend.tools or ()),
            )
            tools += chosen
        return tools

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        server = self.gateway.server_of(name)
        if server is None:
            return None
        backend = self.gateway.backends[server]
        if not self.lists(backend):
            return None
        await backend.catalog()
        if not self.listed(backend, name):
            return None
        live = await backend.resolve(name, version)  # A cached entry cannot run itself.
        return None if live is None else self.present(backend, live)

    def snapshot(self) -> dict[str, dict[str, str]]:
        """What each proxy-mode server lists now, and why. Connects nothing."""
        return {backend.name: self.reasons(backend) for backend in self.proxied()}

    def names(self) -> set[str]:
        return {name for listed in self.snapshot().values() for name in listed}

    def settings(self) -> dict[str, Any]:
        """Everything in the config that decides what proxy mode lists."""
        keys = ("mode", "proxy", "listing", "tools", "allow_tools", "naming", "rename", "enabled")
        return {
            name: {key: getattr(backend.config, key) for key in keys}
            for name, backend in self.gateway.backends.items()
            if self.mode(backend) == "proxy" or backend.config.mode == "proxy"
        } | {"mode": self.gateway.config.model.mode}

    def code_blocked(self, name: str) -> bool:
        """A tool with `code: false` is called only directly by the client."""
        server = self.gateway.server_of(name)
        if server is None:
            return False
        backend = self.gateway.backends[server]
        member = name[len(server) + 1 :]
        _, item = curation(backend.config.tools, member, backend.renamed.get(member, member))
        return item is not None and not item.code
