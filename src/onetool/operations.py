"""Small lifecycle glue proved in P5; upstream owns connections and processes.

Replacement uses documented Provider extension points. Gap draft:
planning/features/ready/[gateway]-v4/pocs/upstream-gaps.md#collision-rejection-and-whole-composition-replacement
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import anyio
from fastmcp.exceptions import ToolError

from onetool.config import ConfigError, load_config
from onetool.diagnostics import event

if TYPE_CHECKING:
    from onetool.gateway import Gateway


# Every onetool_servers action.
SERVER_ACTIONS = {
    "list": "Every configured server with its state; connects to nothing",
    "status": "One server's state, tool count and last sanitized error; connects to nothing",
    "enable": "Connect a server now for this session and report its tool count",
    "disable": "Remove a server from discovery for this session and close it",
    "restart": "Reread one server's definition from disk and reconnect it, or every enabled "
    "server with no name; the Python session is kept",
    "refresh": "Read one server's tool list again, or every enabled server's with no name",
}


class UnknownOutcome(ToolError):
    """A dispatched operation was interrupted; automatic replay is forbidden."""

    def __init__(self, message: str, *, category: str = "outcome_unknown"):
        super().__init__(message)
        self.category = category


class Operations:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.accepting = True
        self.active: set[asyncio.Task[object]] = set()
        self.draining: set[asyncio.Task[object]] = set()
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def execution(self) -> AsyncIterator[None]:
        if not self.accepting:
            raise ToolError("Gateway changing; call was not dispatched")
        task = asyncio.current_task()
        assert task is not None
        self.active.add(task)
        try:
            yield
        finally:
            self.active.discard(task)

    async def drain(self) -> None:
        self.accepting = False
        tasks = self.active - {asyncio.current_task()}
        if tasks:
            _, pending = await asyncio.wait(
                tasks, timeout=self.gateway.config.model.execution.drain_seconds
            )
            for task in pending:
                if task.cancel("Dispatched call outcome unknown; do not replay"):
                    self.draining.add(task)
            try:
                await asyncio.gather(*pending, return_exceptions=True)
            finally:
                self.draining.difference_update(pending)

    async def reload(self) -> dict[str, object]:
        async with self.lock:
            gateway = self.gateway
            try:
                candidate = load_config(
                    gateway.config.path, secrets_path=gateway.config.secrets_path, defer_errors=True
                )
            except ConfigError as exc:
                raise ToolError(str(exc)) from None
            restart = restart_only(gateway.config.model, candidate.model)
            if restart:
                raise ToolError(
                    "These settings need a gateway process restart, not a reload: "
                    + ", ".join(restart)
                    + ". Nothing was changed."
                )
            old, new = gateway.config.model.servers, candidate.model.servers
            changes = {
                "added": sorted(set(new) - set(old)),
                "removed": sorted(set(old) - set(new)),
                "changed": sorted(name for name in set(old) & set(new) if old[name] != new[name]),
                "errors": sorted(candidate.server_errors),
            }
            try:
                old_instructions = gateway.instructions()
                old_descriptions = gateway.config.model.descriptions
                old_listing = gateway.listing.settings()
                await self.drain()
                await gateway.close_backends()
                gateway.config = candidate
                gateway.redact.values = candidate.secret_values
                gateway.backends = gateway.build_backends(candidate)
                gateway.server.instructions = gateway.instructions()
                gateway.revision += 1
                await gateway.sandbox.restart("the config was reloaded")
            finally:
                self.accepting = True
            gateway.apply_log_level()
            gateway.stats.prune()  # A lower retention_days applies at once.
            event(
                gateway.logger,
                "config_reloaded",
                outcome="success",
                changed=" ".join(
                    f"{sign}{name}"
                    for sign, key in (("+", "added"), ("-", "removed"), ("~", "changed"))
                    for name in changes[key]
                )
                or None,
            )
            if old_listing != gateway.listing.settings():
                await gateway.announce_list_change()
            return {
                "revision": gateway.revision,
                "servers": {key: names for key, names in changes.items() if names},
                "client_reconnect_required": old_instructions != gateway.instructions()
                or old_descriptions != gateway.config.model.descriptions
                or old_listing != gateway.listing.settings(),
                "message": (
                    "All upstream state was reset. Connections are lazy. "
                    "Interrupted calls have unknown outcomes; do not replay."
                ),
            }

    async def servers(self, action: str, name: str | None) -> dict[str, Any]:
        """Run one action; say when what the client lists changed, and tell the client."""
        before = self.gateway.listing.names()
        result = await self.act(action, name)
        if self.gateway.listing.names() != before:
            result["client_reconnect_required"] = True
            await self.gateway.announce_list_change()
        return result

    async def act(self, action: str, name: str | None) -> dict[str, Any]:
        gateway = self.gateway
        if action not in SERVER_ACTIONS:
            raise ToolError("action must be one of: " + ", ".join(SERVER_ACTIONS))
        if action == "list":
            return {"servers": {n: gateway.server_status(n) for n in gateway.backends}}
        if action == "refresh" and name is None:
            # Concurrently: one slow or dead server must not hold up the others' re-read.
            names = [n for n, backend in gateway.backends.items() if backend.enabled]
            found = await asyncio.gather(*(self.refresh(n, login=False) for n in names))
            return {"servers": dict(zip(names, found, strict=True))}
        if action == "restart" and name is None:
            names = [n for n, backend in gateway.backends.items() if backend.enabled]
            return {"servers": {n: await self.act("restart", n) for n in names}}
        if action == "refresh" and name in gateway.backends:
            return {"server": name, **await self.refresh(name)}
        if name not in gateway.backends:
            if name is None:
                example = next(iter(gateway.backends), "github")
                raise ToolError(f'{action} needs a server name, such as name="{example}"')
            raise ToolError("Unknown server; configured names: " + ", ".join(gateway.backends))
        assert name is not None
        if action == "status":
            return gateway.server_detail(name)
        # Serialize controls with whole-composition reload; other-server calls continue.
        async with self.lock:
            backend = gateway.backends[name]
            candidate = None
            if action == "restart":
                from onetool.gateway import Backend

                try:
                    candidate = load_config(
                        gateway.config.path,
                        secrets_path=gateway.config.secrets_path,
                        defer_errors=True,
                    )
                except ConfigError as exc:
                    raise ToolError(str(exc)) from None
                if name not in candidate.model.servers:
                    raise ToolError("Server absent from disk config; use reload to apply removals")
            if action == "disable":
                backend.session_enabled = False
            if action in {"disable", "restart"}:
                backend.accepting = False
                try:
                    tasks = set(backend.active)
                    if tasks:
                        _, pending = await asyncio.wait(
                            tasks, timeout=gateway.config.model.execution.drain_seconds
                        )
                        for task in pending:
                            if task.cancel():
                                backend.draining.add(task)
                        with anyio.CancelScope(shield=True):
                            await asyncio.gather(*pending, return_exceptions=True)
                finally:
                    with anyio.CancelScope(shield=True):
                        await backend.close()
                    backend.accepting = True
            details: dict[str, Any] = {}
            if candidate is not None:
                pending_names = [
                    n
                    for n in set(candidate.model.servers) | set(gateway.config.model.servers)
                    if n != name
                    and candidate.model.servers.get(n) != gateway.config.model.servers.get(n)
                ]
                restart_required = [
                    key
                    for key in ("execution", "session", "logging", "client_hints")
                    if getattr(candidate.model, key) != getattr(gateway.config.model, key)
                ]
                configs = {**gateway.config.model.servers, name: candidate.model.servers[name]}
                secrets = tuple(
                    sorted(
                        set(gateway.config.secret_values + candidate.secret_values),
                        key=len,
                        reverse=True,
                    )
                )
                gateway.config = replace(
                    gateway.config,
                    model=gateway.config.model.model_copy(update={"servers": configs}),
                    secret_values=secrets,
                    env_names=gateway.config.env_names | candidate.env_names,
                    variables=candidate.variables,
                    sources=candidate.sources,
                    server_sources={
                        **gateway.config.server_sources,
                        name: candidate.server_sources[name],
                    },
                    templates={**gateway.config.templates, name: candidate.templates[name]},
                    server_errors={
                        n: message for n, message in candidate.server_errors.items() if n == name
                    },
                )
                gateway.redact.values = secrets
                backend = Backend(gateway, name, candidate.model.servers[name], candidate)
                gateway.backends[name] = backend
                details = {
                    "pending_servers": sorted(pending_names),
                    "restart_required": restart_required,
                    "message": (
                        "Named server refreshed; reload applies other definitions. "
                        "Interrupted outcomes are unknown; do not replay."
                    ),
                }
            if action in {"enable", "restart"}:
                backend.session_enabled = True
                if backend.state != "ready":
                    backend.state = "connecting"
                backend.forget_tools()
                backend.allow_login = True  # An explicit enable or restart may sign in.
                try:
                    await backend.catalog()
                except Exception:
                    details["error_category"] = "unavailable"
                finally:
                    backend.allow_login = False
            else:
                backend.state = "disabled"
            return {"server": name, **gateway.server_status(name), **details}

    async def refresh(self, name: str, *, login: bool = True) -> dict[str, Any]:
        """Read one enabled server's tools again; connects it if needed. A named refresh may
        start a browser login; refreshing every server never does."""
        backend = self.gateway.backends[name]
        if not backend.enabled:
            raise ToolError(f"{name} is disabled; enable it first")
        before = {tool.name for tool in backend.tools or ()}
        backend.forget_tools()
        backend.allow_login = login
        try:
            after = {tool.name for tool in await backend.catalog()}
        except Exception:
            return {**self.gateway.server_status(name), "error_category": "unavailable"}
        finally:
            backend.allow_login = False
        return {
            **self.gateway.server_status(name),
            "added": sorted(after - before),
            "removed": sorted(before - after) if before else [],
        }


def restart_only(old: Any, new: Any) -> list[str]:
    """Changed settings a reload cannot apply, by name. logging.level is applied by reload."""
    changed = [
        key
        for key in ("execution", "session", "client_hints")
        if getattr(old, key) != getattr(new, key)
    ]
    for key in ("file", "format"):
        if getattr(old.logging, key) != getattr(new.logging, key):
            changed.append(f"logging.{key}")
    sections = {"execution", "session"}
    detailed = []
    for key in changed:
        if key in sections:
            before, after = getattr(old, key).model_dump(), getattr(new, key).model_dump()
            detailed += [f"{key}.{field}" for field in before if before[field] != after[field]]
        else:
            detailed.append(key)
    return detailed
