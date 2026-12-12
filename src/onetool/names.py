"""One naming pipeline per server: rename, clean, filter, curate."""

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


def clean(name: str) -> str:
    """The name to call: hyphens become underscores and capitals snake case."""
    return snake(name.replace("-", "_"))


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
ONETOOL_FIELDS = {"listing", "code", "read_only", "destructive"}
# OneTool's own namespaces in Python: `ot.*`, `ot_util.*`, `results.*` and `helpers.*`.
NAMESPACES = ("ot", "ot_util", "results", "helpers")
# `ot_util.*`: escapes from the sandbox, mainly for helper files, each one allowed or
# refused by the `ot_util` section's include_tools and exclude_tools.
UTILS = ("image_ref", "llm", "read_image", "write_image")
# What ot_util.image_ref turns an image into: its base64, or a data: URL.
IMAGE_REF_FORMATS = ("base64", "data_url")


def refused_by(name: str, include: list[str] | None, exclude: list[str] | None) -> str | None:
    """The key that refuses `name`, by a server's include_tools and exclude_tools rules: any
    exclude match, or no include match when include_tools is set. None when allowed."""
    if any(matches(rule, name) for rule in exclude or ()):
        return "exclude_tools"
    if include is not None and not any(matches(rule, name) for rule in include):
        return "include_tools"
    return None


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
    """{wrong full name: tool} for `accept_upstream_tool_names`: a tool's upstream name in
    its cleaned spelling, or the server's own prefix written again. A wrong name that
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


def curation(tools: dict[str, ToolCuration], name: str) -> tuple[str, Any]:
    """The first `tools` key whose name or pattern matches the tool, with its settings."""
    for key, item in tools.items():
        if matches(key, name):
            return key, item
    return "", None


class ToolNames(Transform):
    """Rename, clean, filter and curate one server's tools, and map calls back.

    Runs inside the server's own FastMCP proxy, before OneTool's namespace. A renamed
    upstream tool keeps its backend name through the public model_copy, so calls reach it.
    get_tool applies the same filter and curation step as list_tools, so a hidden or old
    name is never dispatched. A tool's name depends only on its own published name and the
    config, never on the server's other tools.
    """

    def __init__(self, backend: Backend):
        self.backend = backend
        self.original: dict[str, str] = {}  # final name -> upstream name, from the last list
        self.admitted: set[str] = set()
        # final name -> the server's tool and what `admit` made of it, so a call does not
        # filter, curate and rename its tool again. Emptied by every list.
        self.kept: dict[str, tuple[Tool, Tool | None]] = {}

    def record_names(self, upstream: Sequence[str]) -> dict[str, str]:
        """{upstream: final}: rename by the published name, then clean."""
        rules = self.backend.config.rename_tools
        final = {name: clean(rename(name, rules)) for name in upstream}
        # Earlier spellings of each tool, so a call that uses one is told the new name.
        self.backend.former = {
            old: final[name]
            for name in upstream
            for old in (name, clean(name))
            if old != final[name]
        }
        return final

    def admit(self, tool: Tool, name: str, used: set[str]) -> Tool | None:
        """Include, exclude, then curate and rename. None when a filter hides the tool."""
        config = self.backend.config
        included = [rule for rule in config.include_tools or () if matches(rule, name)]
        excluded = [rule for rule in config.exclude_tools or () if matches(rule, name)]
        used.update(included + excluded)
        if excluded or (config.include_tools is not None and not included):
            return None
        key, item = curation(config.tools, name)
        if item is not None:
            used.add(key)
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
        """Rename, clean, filter and curate, on a list from the server or the cache."""
        config = self.backend.config
        self.kept.clear()
        final = self.record_names([tool.name for tool in tools])
        self.backend.upstream_count = len(tools)
        used: set[str] = set()
        kept = {tool.name: self.admit(tool, final[tool.name], used) for tool in tools}
        result = [tool for tool in kept.values() if tool is not None]
        # Only tools that pass the filters can collide: excluding the name fixes it.
        seen: dict[str, str] = {}
        for name, tool in kept.items():
            if tool is None:
                continue
            if tool.name in seen:
                raise ToolError(
                    f"{self.backend.name}: tools {seen[tool.name]!r} and {name!r} both become "
                    f"{tool.name!r}; add a rename_tools rule for one of them"
                )
            seen[tool.name] = name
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
        self.original = {final: upstream for final, upstream in seen.items()}
        self.backend.renamed = {new: old for new, old in self.original.items() if new != old}
        unmatched = [
            ("rename_tools", rule)
            for rule in config.rename_tools
            if not any(matches(rule, tool.name) for tool in tools)
        ]
        unmatched += [
            (key, rule)
            for key in ("include_tools", "exclude_tools")
            for rule in getattr(config, key) or ()
            if rule not in used
        ]
        self.backend.warnings = [
            f"Unknown curation target: {key}" for key in config.tools if key not in used
        ] + [f"{key} matches nothing: {rule}" for key, rule in unmatched]
        return result

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        original = self.original.get(name)
        if original is None:
            return None
        tool = await call_next(original, version=version)
        if tool is None:
            return None
        kept = self.kept.get(name)
        if kept is None or kept[0] is not tool:
            kept = self.kept[name] = (tool, self.admit(tool, name, set()))
        return kept[1]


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
