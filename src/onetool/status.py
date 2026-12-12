"""Status reports: the gateway, each server and the sandbox, as the admin tools show them."""

from __future__ import annotations

import logging
import os
import platform
import sys
import time
from datetime import UTC, datetime
from functools import cached_property
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from fastmcp.client.transports import StreamableHttpTransport

from onetool import __version__
from onetool.config import HttpServer
from onetool.discovery import compact
from onetool.names import UTILS, matches, unprefixed
from onetool.sandbox import UNSUPPORTED
from onetool.serving import STATUS_CLIENT, config_hash

STALE_CONFIG = (
    "the config changed since the gateway started; call onetool_reload, or restart the "
    "gateway with onetool stop, then onetool start"
)
# The status summary: what is connected and what is running. `full` adds sandbox limits,
# runtime versions, config settings and usage.
SUMMARY = ("gateway", "state", "warnings", "last_failure", "servers", "llm")
SERVER_SUMMARY = ("share", "state", "instances", "last_on_close", "last_error")

if TYPE_CHECKING:
    from onetool.backend import Backend
    from onetool.gateway import Gateway


class Status:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    @cached_property
    def versions(self) -> dict[str, str]:
        # Read once, on the first report: each lookup parses a package's metadata file,
        # and they were most of the time a status summary took.
        return {name: version(name) for name in ("fastmcp", "mcp")}

    def proxy_warnings(self) -> list[str]:
        proxied = self.gateway.listing.proxied()
        # A server disabled, removed or switched to code mode since it was left out is not.
        current = {backend.name for backend in proxied}
        warnings = [
            f"{name}: {text}"
            for name, text in self.gateway.listing.warnings.items()
            if name in current
        ]
        for backend in proxied:
            if backend.tools is None:
                continue
            names = [unprefixed(tool.name, backend.name) for tool in backend.tools]
            for rule in backend.config.proxy_tools or ():
                if not any(matches(rule, name) for name in names):
                    warnings.append(f"{backend.name}: proxy_tools matches no kept tool: {rule}")
        return warnings

    async def status_report(
        self, imports: dict[str, bool] | None = None, detail: str = "summary"
    ) -> dict[str, Any]:
        """The summary: what is connected and running. Full: the whole snapshot with its
        usage section, which reads the usage file."""
        data = self.status_snapshot(imports)
        if detail == "summary":
            view = {key: data[key] for key in SUMMARY if key in data}
            view["servers"] = {
                name: {key: server[key] for key in SERVER_SUMMARY if key in server}
                for name, server in data["servers"].items()
            }
            view["session"] = data["sandbox"]["session"]
            if imports:
                view["imports"] = imports
            return view
        data["usage"] = self.gateway.protection.protect_value(await self.gateway.usage.summary())
        return data

    def server_detail(self, name: str) -> dict[str, Any]:
        """One server's status with its instructions, which overviews leave out."""
        backend = self.gateway.backends[name]
        return cast(
            dict[str, Any],
            self.gateway.protection.protect_value(
                {
                    "server": name,
                    **self.server_status(name),
                    "renamed": backend.renamed or None,
                    "instructions": backend.native_instructions,
                    "instructions_truncated": backend.instructions_truncated or None,
                    "configured_instructions": backend.config.instructions,
                }
            ),
        )

    def server_status(self, name: str) -> dict[str, Any]:
        """One server's state, with empty fields left out. Its renames are in its detail."""
        backend = self.gateway.backends[name]
        listed = (
            self.gateway.listing.reasons(backend) if self.gateway.listing.lists(backend) else None
        )
        return cast(
            dict[str, Any],
            self.gateway.protection.protect_value(
                compact(
                    {
                        "transport": backend.config.transport,
                        "share": backend.config.share,
                        # One per project or client using the server.
                        "instances": self.instances(backend),
                        "last_on_close": backend.on_close_outcome,
                        "configured_enabled": backend.config.enabled,
                        "session_enabled": backend.enabled,
                        "state": backend.state,
                        "tool_count": backend.tool_count,
                        "allowed": f"{len(backend.tools)} of {backend.upstream_count}"
                        if backend.tools is not None and backend.upstream_count is not None
                        else None,
                        "last_error": backend.last_error,
                        "description": backend.config.description,
                        "source": backend.config.source,
                        "warnings": backend.warnings,
                        "mode": self.gateway.listing.mode(backend),
                        "fast_start": backend.fast_start,
                        **backend.source,
                        "listed": listed,
                        "failure": backend.failure_info,
                    }
                )
            ),
        )

    def instances(self, backend: Backend) -> list[dict[str, Any]]:
        """Each open instance: whose it is, what runs it, and when it closes if idle. Only
        a project folder's base name is shown, and only the start of an MCP session ID.

        A stdio server's process ID is not shown: FastMCP's stdio transport keeps it
        private."""
        expires = self.gateway.listener is not None
        idle = self.gateway.config.model.gateway.instance_idle_seconds
        now, clock = time.time(), time.monotonic()
        started = backend.started.process
        listed = []
        for key, instance in backend.instances.items():
            client, used = instance.client, instance.used
            if not client.is_connected():
                continue
            owner = Path(key).name if key and backend.config.share == "project" else key
            transport = client.transport
            session = (
                transport.get_session_id()
                if isinstance(transport, StreamableHttpTransport)
                else None
            )
            listed.append(
                {
                    "owner": owner,
                    "pid": started.pid if started is not None else None,
                    "port": urlsplit(backend.config.url).port
                    if isinstance(backend.config, HttpServer) and started is not None
                    else None,
                    "session": session[:8] if session else None,
                    "started": stamp(instance.opened),
                    "last_used": stamp(now - (clock - used)),
                    "idle_close_in_seconds": max(0, round(idle - (clock - used)))
                    if expires and key is not None
                    else None,
                }
            )
        return listed

    def status_snapshot(self, imports: dict[str, bool] | None = None) -> dict[str, Any]:
        warnings = [
            f"{name}: {warning}"
            for name, backend in self.gateway.backends.items()
            for warning in backend.warnings
        ]
        warnings.extend(self.proxy_warnings())
        section = self.gateway.config.model.ot_util
        warnings.extend(
            f"ot_util: {key} matches nothing: {rule}"
            for key in ("include_tools", "exclude_tools")
            for rule in getattr(section, key) or ()
            if not matches(rule, *UTILS)
        )
        if self.gateway.reconnect:
            warnings.append("the listed tools changed; reconnect the client to see them")
        if self.gateway.usage.warning:
            warnings.append(self.gateway.usage.warning)
        listener = self.gateway.listener
        if listener is not None and listener.config_hash != config_hash(self.gateway.config):
            warnings.append(STALE_CONFIG)
        # A server not used yet is not a problem; only a failure or a missing login is.
        troubled = [
            name
            for name, backend in self.gateway.backends.items()
            if backend.enabled and backend.state in {"error", "needs_login"}
        ]
        warnings.extend(
            f"{name}: {self.gateway.backends[name].state}; "
            f'onetool_manage_servers(action="enable", name="{name}") retries it'
            for name in troubled
        )
        llm = self.gateway.config.model.llm
        data: dict[str, Any] = {
            "state": "degraded" if troubled else "ok",
            "warnings": warnings,
            "last_failure": self.gateway.last_failure,
            "sandbox": {
                "session": self.gateway.sandbox.session_status(),
                "imports": imports or dict(self.gateway.sandbox.import_cache),
                "unsupported": sorted(UNSUPPORTED),
                "limits": {
                    **self.gateway.config.model.execution.model_dump(),
                    "max_memory_bytes": self.gateway.config.model.session.max_memory_bytes,
                },
            },
            "runtime": {
                "onetool": __version__,
                **self.versions,
                "python": platform.python_version(),
                "os": platform.system(),
                "architecture": platform.machine(),
                "mode": "frozen" if getattr(sys, "frozen", False) else "source",
                "executable": sys.executable,
                "config": str(self.gateway.config.path),
                "pid": os.getpid(),
                "start_time": self.gateway.start_time,
                "config_revision": self.gateway.revision,
            },
            "servers": {name: self.server_status(name) for name in self.gateway.backends},
            "config": {
                "execution": self.gateway.config.model.execution.model_dump(),
                "logging": {
                    **self.gateway.config.model.logging.model_dump(),
                    "current_level": logging.getLevelName(self.gateway.logger.getEffectiveLevel()),
                },
                "server_timeouts": {
                    name: backend.config.timeout_seconds
                    for name, backend in self.gateway.backends.items()
                },
                "environment": self.gateway.config.redacted_env(),
                "sources": [str(source) for source in self.gateway.config.sources],
                # Only servers defined in an included file; the rest are in `config`.
                "server_sources": {
                    name: str(source)
                    for name, source in self.gateway.config.server_sources.items()
                    if source != self.gateway.config.path
                },
                "secrets_file": str(self.gateway.config.secrets_path)
                if self.gateway.config.secrets_path
                else None,
            },
        }
        if llm is not None:
            # The model ot_util.llm asks; never its key.
            data["llm"] = {
                "type": llm.type,
                "model": llm.model,
                **({"thinking": llm.thinking} if llm.thinking else {}),
                **({"base_url_host": urlsplit(llm.base_url).hostname} if llm.base_url else {}),
            }
        # What is connected and what runs comes first; limits and settings follow.
        running = {"gateway": self.gateway_status()} if self.gateway.listener is not None else {}
        first = ("state", "warnings", "last_failure", "servers")
        data = {**running, **{key: data[key] for key in first}, **data}
        return cast(dict[str, Any], self.gateway.protection.protect_value(data))

    def gateway_status(self) -> dict[str, Any]:
        """Where the gateway runs, and each client whose last request was within
        `gateway.instance_idle_seconds`: a client that leaves says nothing, so recent
        requests are what "connected" means. `onetool status` itself is not listed."""
        listener = self.gateway.listener
        assert listener is not None
        recent = time.time() - self.gateway.config.model.gateway.instance_idle_seconds
        return {
            "pid": os.getpid(),
            "url": listener.url,
            "version": __version__,
            "started": stamp(listener.started),
            "clients": [
                {
                    "id": caller.id,
                    "source": caller.source,
                    "client": caller.name,
                    "protocol": caller.protocol,
                    "project": caller.project_name,
                    "since": stamp(caller.since),
                    "last_request": stamp(caller.last),
                }
                for caller in self.gateway.identity.callers.values()
                if caller.id != STATUS_CLIENT and caller.last >= recent
            ],
        }


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()
