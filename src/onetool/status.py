"""Status reports: the gateway, each server and the sandbox, as the admin tools show them."""

from __future__ import annotations

import logging
import os
import platform
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, cast

from onetool import __version__
from onetool.discovery import compact
from onetool.names import matches, unprefixed
from onetool.sandbox import UNSUPPORTED

if TYPE_CHECKING:
    from onetool.gateway import Gateway


class Status:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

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
            names = [
                (
                    unprefixed(tool.name, backend.name),
                    backend.renamed.get(unprefixed(tool.name, backend.name)),
                )
                for tool in backend.tools
            ]
            for rule in backend.config.proxy or ():
                if not any(matches(rule, new, old or new) for new, old in names):
                    warnings.append(f"{backend.name}: proxy matches no allowed tool: {rule}")
        return warnings

    async def status_report(self, imports: dict[str, bool] | None = None) -> dict[str, Any]:
        """The status snapshot with its usage section, which reads the usage file."""
        data = self.status_snapshot(imports)
        data["usage"] = self.gateway.protection.protect_value(await self.gateway.stats.summary())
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
                        # Open connections: one per project or client using the server.
                        "instances": sum(c.is_connected() for c in backend.clients.values()),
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

    def status_snapshot(self, imports: dict[str, bool] | None = None) -> dict[str, Any]:
        warnings = [
            f"{name}: {warning}"
            for name, backend in self.gateway.backends.items()
            for warning in backend.warnings
        ]
        warnings.extend(self.proxy_warnings())
        if self.gateway.reconnect:
            warnings.append("the listed tools changed; reconnect the client to see them")
        if self.gateway.stats.warning:
            warnings.append(self.gateway.stats.warning)
        # A server not used yet is not a problem; only a failure or a missing login is.
        troubled = [
            name
            for name, backend in self.gateway.backends.items()
            if backend.enabled and backend.state in {"error", "needs_login"}
        ]
        warnings.extend(
            f"{name}: {self.gateway.backends[name].state}; use onetool_servers status/enable"
            for name in troubled
        )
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
                    "max_memory": self.gateway.config.model.session.max_memory_bytes,
                },
            },
            "runtime": {
                "onetool": __version__,
                "fastmcp": version("fastmcp"),
                "mcp": version("mcp"),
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
        if self.gateway.shared is not None:
            data["clients"] = [
                {
                    "id": caller.id,
                    "client": caller.name,
                    "project": caller.project_name,
                    "since": datetime.fromtimestamp(caller.since, UTC).isoformat(),
                    "last_request": datetime.fromtimestamp(caller.last, UTC).isoformat(),
                }
                for caller in reversed(self.gateway.identity.callers.values())
            ]
        return cast(dict[str, Any], self.gateway.protection.protect_value(data))
