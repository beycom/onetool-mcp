"""Small lifecycle glue; upstream owns connections and processes.

Stand-in for a FastMCP gap: there is no public way to replace a server's providers in
one step, so reload and restart swap the backends behind the Catalog provider, which
serves them through documented Provider methods. Upgrade check: a public atomic
remove-or-replace provider API.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anyio
from fastmcp.exceptions import ToolError

from onetool.backend import Backend, drain
from onetool.config import ConfigError, LoadedConfig, load_config
from onetool.diagnostics import failure_details, log_event
from onetool.serving import config_hash

if TYPE_CHECKING:
    from onetool.gateway import Gateway


# Every onetool_manage_servers action; each changes state. A server's state and detail are
# read with help and onetool_get_status.
SERVER_ACTIONS = {
    "enable": "Connect a server now for this session and report its tool count",
    "disable": "Remove a server from discovery for this session and close it",
    "restart": "Reread one server's definition from disk and reconnect it, or every enabled "
    "server with no name; the Python session is kept",
    "refresh": "Read one server's tool list again, or every enabled server's with no name",
}


class Operations:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway
        self.accepting = True
        self.active: set[asyncio.Task[object]] = set()
        self.draining: set[asyncio.Task[object]] = set()
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def track_execution(self) -> AsyncIterator[None]:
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
        seconds = self.gateway.config.model.execution.drain_seconds
        try:
            await drain(
                tasks, seconds, self.draining, "Dispatched call outcome unknown; do not replay"
            )
        finally:
            self.draining.difference_update(tasks)

    async def load_candidate(self) -> LoadedConfig:
        """The config on disk, with per-server errors deferred; a whole-file error is the
        caller's ToolError."""
        config = self.gateway.config
        try:
            return load_config(config.path, secrets_path=config.secrets_path, defer_errors=True)
        except ConfigError as exc:
            raise ToolError(f"Invalid config: {exc}") from None

    async def reload(self) -> dict[str, object]:
        async with self.lock:
            gateway = self.gateway
            candidate = await self.load_candidate()
            restart = restart_only(gateway.config.model, candidate.model)
            if restart:
                raise ToolError(
                    "These settings need a gateway process restart, not a reload: "
                    + ", ".join(restart)
                    + ". Nothing was changed. Restart the gateway with onetool stop, then "
                    "onetool start."
                )
            old, new = gateway.config.model.servers, candidate.model.servers
            changes = {
                "added": sorted(set(new) - set(old)),
                "removed": sorted(set(old) - set(new)),
                "changed": sorted(name for name in set(old) & set(new) if old[name] != new[name]),
                "errors": sorted(candidate.server_errors),
            }
            try:
                # What clients were given; instructions() reads every helper file.
                old_instructions = gateway.server.instructions
                old_descriptions = gateway.config.model.descriptions
                old_listing = gateway.listing.settings()
                await self.drain()
                # Direct proxy-mode calls get the same grace. A drained backend keeps
                # refusing calls until the swap, so none reopens one that is discarded.
                seconds = gateway.config.model.execution.drain_seconds
                retired = gateway.backends
                try:
                    await asyncio.gather(
                        *(b.drain(seconds, reopen=False) for b in retired.values())
                    )
                except BaseException:
                    for backend in retired.values():
                        backend.accepting = True
                    raise
                gateway.config = candidate
                gateway.backends = gateway.build_backends(candidate)
                # The fingerprint leaves env and headers out, so a changed entry's saved
                # list may be stale: read those servers afresh, here and in the next process.
                for name in changes["changed"]:
                    gateway.backends[name].cache.delete()
                # A read that is not a call, such as a search's tool list, may still have
                # connected one; close each again, so no child or session outlives the swap.
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(*(b.close() for b in retired.values()))
                gateway.protection.refresh()
                instructions = gateway.server.instructions = gateway.instructions()
                gateway.revision += 1
                await gateway.sandbox.restart("the config was reloaded")
            finally:
                self.accepting = True
            gateway.apply_log_level()
            gateway.usage.prune()  # A lower retention_days applies at once.
            if gateway.listener is not None:  # Status compares the file with this.
                gateway.listener.config_hash = config_hash(candidate)
            log_event(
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
                "client_reconnect_required": old_instructions != instructions
                or old_descriptions != gateway.config.model.descriptions
                or old_listing != gateway.listing.settings(),
                "message": (
                    "All upstream state was reset. Connections are lazy. "
                    "Interrupted calls have unknown outcomes; do not replay."
                ),
            }

    async def manage_servers(self, action: str, name: str | None) -> dict[str, Any]:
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
        every = {"refresh": self.refresh_all, "restart": self.restart_all}
        if name is None and action in every:
            return {"servers": await every[action]()}
        if name not in gateway.backends:
            if name is None:
                example = next(iter(gateway.backends), "foo")
                raise ToolError(f'{action} needs a server name, such as name="{example}"')
            raise ToolError("Unknown server; configured names: " + ", ".join(gateway.backends))
        one = {
            "refresh": self.refresh_one,
            "enable": self.enable,
            "disable": self.disable,
            "restart": self.restart,
        }
        return await one[action](name)

    async def refresh_all(self) -> dict[str, Any]:
        # Concurrently: one slow or dead server must not hold up the others' re-read.
        names = [n for n, backend in self.gateway.backends.items() if backend.enabled]
        found = await asyncio.gather(*(self.refresh(n, login=False) for n in names))
        return dict(zip(names, found, strict=True))

    async def restart_all(self) -> dict[str, Any]:
        names = [n for n, backend in self.gateway.backends.items() if backend.enabled]
        found: dict[str, Any] = {}
        for name in names:
            # One refusal, such as a server removed from the file, must not hide the servers
            # already restarted, or stop the rest.
            try:
                found[name] = await self.restart(name)
            except ToolError as exc:
                found[name] = {"error": str(exc)}
        if found and all("error" in report for report in found.values()):
            raise ToolError(next(iter(found.values()))["error"])  # Nothing was restarted.
        return found

    async def refresh_one(self, name: str) -> dict[str, Any]:
        return {"server": name, **await self.refresh(name)}

    def report(self, name: str, details: dict[str, Any]) -> dict[str, Any]:
        return {"server": name, **self.gateway.reports.server_status(name), **details}

    # Server controls are serialized with whole-composition reload; other servers' calls go on.
    # Connecting, which may wait minutes for a browser sign-in, runs outside the lock: a
    # reload, restart or disable meanwhile closes the backend, which cancels the connect.

    async def enable(self, name: str) -> dict[str, Any]:
        backend = self.gateway.backends[name]
        ok = await backend.enable()
        return self.report(name, {} if ok else {"error_category": self.category(backend)})

    async def disable(self, name: str) -> dict[str, Any]:
        async with self.lock:
            seconds = self.gateway.config.model.execution.drain_seconds
            await self.gateway.backends[name].disable(seconds)
            return self.report(name, {})

    async def restart(self, name: str) -> dict[str, Any]:
        """Re-read one server's definition from disk and start it again."""
        async with self.lock:
            gateway = self.gateway
            candidate = await self.load_candidate()
            if name not in candidate.model.servers:
                raise ToolError("Server absent from disk config; use reload to apply removals")
            await gateway.backends[name].drain(gateway.config.model.execution.drain_seconds)
            pending_names = [
                n
                for n in set(candidate.model.servers) | set(gateway.config.model.servers)
                if n != name
                and candidate.model.servers.get(n) != gateway.config.model.servers.get(n)
            ]
            restart_required = restart_only(gateway.config.model, candidate.model)
            gateway.config = gateway.config.with_server(name, candidate)
            backend = Backend(gateway, name, candidate.model.servers[name], candidate)
            gateway.backends[name] = backend
            # Config values and every live server's masks, including secrets another
            # server decrypted when it connected (B3).
            gateway.protection.refresh()
            details: dict[str, Any] = {
                "pending_servers": sorted(pending_names),
                "restart_required": restart_required,
                "message": (
                    "Named server refreshed; reload applies other definitions. "
                    "Interrupted outcomes are unknown; do not replay."
                ),
            }
        if not await backend.enable():
            details["error_category"] = self.category(backend)
        return self.report(name, details)

    @staticmethod
    def category(backend: Backend, exc: Exception | None = None) -> str:
        """Why a server's read failed: the failure recorded on the server, else what the
        exception itself says, else `unavailable`."""
        if backend.state == "needs_login":
            return "authentication"
        if backend.state == "error" and backend.failure_info:
            return backend.failure_info["category"]
        return failure_details(exc)["category"] if exc is not None else "unavailable"

    async def refresh(self, name: str, *, login: bool = True) -> dict[str, Any]:
        """Read one enabled server's tools again; connects it if needed. A named refresh may
        start a browser login; refreshing every server never does."""
        backend = self.gateway.backends[name]
        if not backend.enabled:
            raise ToolError(f"{name} is disabled; enable it first")
        before = {tool.name for tool in backend.tools or ()}
        backend.forget_tools()
        try:
            with backend.signing_in(login):
                after = {tool.name for tool in await backend.read_catalog()}
        except Exception as exc:
            return {
                **self.gateway.reports.server_status(name),
                "error_category": self.category(backend, exc),
            }
        return {
            **self.gateway.reports.server_status(name),
            "added": sorted(after - before),
            "removed": sorted(before - after) if before else [],
        }


def restart_only(old: Any, new: Any) -> list[str]:
    """Changed settings a reload cannot apply, by name. logging.level is applied by reload."""
    keys = ("execution", "session", "gateway", "client_hints")
    changed = [key for key in keys if getattr(old, key) != getattr(new, key)]
    for key in ("file", "format"):
        if getattr(old.logging, key) != getattr(new.logging, key):
            changed.append(f"logging.{key}")
    sections = {"execution", "session", "gateway"}
    detailed = []
    for key in changed:
        if key in sections:
            before, after = getattr(old, key).model_dump(), getattr(new, key).model_dump()
            detailed += [f"{key}.{field}" for field in before if before[field] != after[field]]
        else:
            detailed.append(key)
    return detailed
