"""One naming pipeline per server: clean, rename, allow, curate."""

from __future__ import annotations

import builtins
import keyword
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.tools.tool_transform import ToolTransformConfig
from fastmcp.utilities.versions import VersionSpec
from mcp.types import ToolAnnotations

from onetool.diagnostics import log_event

if TYPE_CHECKING:
    from onetool.backend import Backend
    from onetool.config import ToolCuration


def snake(name: str) -> str:
    """HTTPServer -> http_server, getPage -> get_page."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def shared_prefix(names: Sequence[str]) -> str:
    """The underscore-ended prefix every name shares, when each keeps a valid remainder."""
    if len(names) < 3:
        return ""
    first, last = min(names), max(names)
    size = next((i for i, (a, b) in enumerate(zip(first, last, strict=False)) if a != b), None)
    common = first if size is None else first[:size]
    prefix = common[: common.rfind("_") + 1]
    if not prefix.strip("_") or any(not name[len(prefix) :].isidentifier() for name in names):
        return ""
    return prefix


def clean(names: Sequence[str], mode: str) -> dict[str, str]:
    """{original: clean}. Hyphens always become underscores; `clean` also snake-cases
    capitals and drops a prefix every tool shares."""
    cleaned = {name: name.replace("-", "_") for name in names}
    if mode == "clean":
        cleaned = {name: snake(value) for name, value in cleaned.items()}
        prefix = shared_prefix(list(cleaned.values()))
        cleaned = {name: value[len(prefix) :] for name, value in cleaned.items()}
    return cleaned


def pattern(text: str) -> re.Pattern[str]:
    """`*` matches any run of characters; nothing else is special."""
    return re.compile("(.*)".join(re.escape(part) for part in text.split("*")) + r"\Z")


def rename(name: str, rules: dict[str, str]) -> str:
    """The first rule in file order whose pattern matches wins; `*` in the target puts back
    what `*` matched."""
    for source, target in rules.items():
        match = pattern(source).match(name)
        if match:
            return target.replace("*", match.group(1)) if "*" in source else target
    return name


def matches(text: str, *names: str) -> bool:
    compiled = pattern(text)
    return any(compiled.match(name) for name in names)


# ToolCuration fields OneTool reads itself; the rest go to FastMCP's ToolTransformConfig.
ONETOOL_FIELDS = {"enabled", "listing", "code", "read_only", "destructive"}


def split(name: str, servers: Iterable[str]) -> tuple[str, str] | None:
    """The server and member of a full tool name: the longest of `servers` that prefixes it
    with an underscore. None when no server owns the name."""
    owners = [server for server in servers if name.startswith(server + "_")]
    if not owners:
        return None
    server = max(owners, key=len)
    return server, unprefixed(name, server)


def unprefixed(name: str, server: str) -> str:
    """A full tool name without its known server prefix."""
    return name[len(server) + 1 :]


def aliases(tools: Iterable[str], former: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """{wrong full name: tool} for `fuzzy_rename`: an earlier spelling of a tool's member,
    such as its upstream name, or the server's own prefix written again. A wrong name that
    could mean two tools, or that is itself a tool, is left out. `former` is each server's
    {earlier spelling: member}."""
    known = set(tools)
    found: dict[str, set[str]] = {}
    for name in known:
        owner = split(name, former)
        if owner is None:
            continue
        server, member = owner
        earlier = [old for old, new in former[server].items() if new == member]
        for wrong in (*earlier, f"{server}_{member}"):
            found.setdefault(f"{server}_{wrong}", set()).add(name)
    return {
        alias: next(iter(targets))
        for alias, targets in found.items()
        if len(targets) == 1 and alias not in known
    }


def curation(tools: dict[str, ToolCuration], name: str, original: str) -> tuple[str, Any]:
    """The first `tools` key whose name or pattern matches the tool, with its settings."""
    for key, item in tools.items():
        if matches(key, name, original):
            return key, item
    return "", None


class ToolNames(Transform):
    """Clean, rename, allow and curate one server's tools, and map calls back.

    Runs inside the server's own FastMCP proxy, before OneTool's namespace. A renamed
    upstream tool keeps its backend name through the public model_copy, so calls reach it.
    get_tool applies the same allow and curation step as list_tools, so a hidden or old
    name is never dispatched.
    """

    def __init__(self, backend: Backend):
        self.backend = backend
        self.original: dict[str, str] = {}  # final name -> upstream name, from the last list
        self.admitted: set[str] = set()
        self.final: dict[str, str] = {}  # upstream name -> final name, from the last list

    def record_names(self, upstream: Sequence[str]) -> dict[str, str]:
        """{upstream: final}; two tools with one final name are a configuration error."""
        config = self.backend.config
        cleaned = clean(upstream, config.naming)
        final = {name: rename(cleaned[name], config.rename) for name in upstream}
        # Earlier spellings of each tool, so a call that uses one is told the new name.
        self.backend.former = {
            old: final[name]
            for name in upstream
            for old in (name, name.replace("-", "_"), cleaned[name])
            if old != final[name]
        }
        seen: dict[str, str] = {}
        for name, new in final.items():
            if new in seen:
                raise ToolError(
                    f"{self.backend.name}: tools {seen[new]!r} and {name!r} both become {new!r}; "
                    "add a rename rule for one of them"
                )
            seen[new] = name
        # A tool the server adds can change the shared prefix and so rename tools that
        # were already there. Say so: calls written with the old names will fail.
        moved = [
            f"{self.final[name]}->{new}"
            for name, new in final.items()
            if name in self.final and self.final[name] != new
        ]
        if moved:
            log_event(
                self.backend.gateway.logger,
                "names_changed",
                level=logging.WARNING,
                server=self.backend.name,
                tool=" ".join(moved),
            )
        self.final = final
        return final

    def admit(self, tool: Tool, name: str, used: set[str]) -> Tool | None:
        """Allow, then curate, then rename. None when the tool is not allowed or disabled."""
        config = self.backend.config
        if config.allow_tools is not None:
            hits = [rule for rule in config.allow_tools if matches(rule, name, tool.name)]
            used.update(hits)
            if not hits:
                return None
        key, item = curation(config.tools, name, tool.name)
        if item is not None:
            used.add(key)
            if not item.enabled:
                return None
            tool = ToolTransformConfig.model_validate(
                item.model_dump(exclude_unset=True, exclude=ONETOOL_FIELDS)
            ).apply(tool)
            hints = {
                field: value
                for field, value in (
                    ("read_only_hint", item.read_only),
                    ("destructive_hint", item.destructive),
                )
                if value is not None
            }
            if hints:
                current = tool.annotations or ToolAnnotations()
                tool = tool.model_copy(update={"annotations": current.model_copy(update=hints)})
        return tool.model_copy(update={"name": name}) if name != tool.name else tool

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        """A list read from the server: cache it as sent, then apply the config's rules."""
        if self.backend.gateway.prompt_or_resource.get():
            return []  # FastMCP's Prefab lookup for a prompt or resource request; no list.
        self.backend.remember(tools)
        return self.apply(tools)

    def apply(self, tools: Sequence[Tool]) -> list[Tool]:
        """Naming, rename, allow and curation, on a list from the server or the cache."""
        config = self.backend.config
        final = self.record_names([tool.name for tool in tools])
        self.backend.upstream_count = len(tools)
        used: set[str] = set()
        result = [
            kept for tool in tools if (kept := self.admit(tool, final[tool.name], used)) is not None
        ]
        admitted = {tool.name for tool in result}
        previous = self.admitted if self.original else None
        if previous is not None and admitted != previous:
            # Tool names only: a wildcard can admit a tool the server added later.
            log_event(
                self.backend.gateway.logger,
                "tools_changed",
                server=self.backend.name,
                tool=" ".join(
                    [f"+{name}" for name in sorted(admitted - previous)]
                    + [f"-{name}" for name in sorted(previous - admitted)]
                ),
                outcome="changed",
            )
        self.admitted = admitted
        log_event(
            self.backend.gateway.logger,
            "names_applied",
            level=logging.DEBUG,
            server=self.backend.name,
            count=len(result),
            changed=str(sum(new != old for old, new in final.items())),
        )
        self.original = {new: old for old, new in final.items()}
        self.backend.renamed = {new: old for new, old in self.original.items() if new != old}
        self.backend.warnings = [
            f"Unknown curation target: {key}" for key in config.tools if key not in used
        ] + [
            f"allow_tools matches nothing: {rule}"
            for rule in config.allow_tools or ()
            if rule not in used
        ]
        return result

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        original = self.original.get(name)
        if original is None:
            return None
        tool = await call_next(original, version=version)
        return None if tool is None else self.admit(tool, name, set())


def dot_callable(server: str, member: str) -> bool:
    """Public call spelling shared by namespace exposure and discovery advertisement."""
    return (
        server.isidentifier()
        and not keyword.iskeyword(server)
        and not hasattr(builtins, server)
        and member.isidentifier()
        and not keyword.iskeyword(member)
        and not member.startswith("_")
    )
