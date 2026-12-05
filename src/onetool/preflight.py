"""Static catalog checks. AST inspection only; native Monty owns execution syntax."""

from __future__ import annotations

import ast
import builtins
import difflib
import logging
import textwrap
import time
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool

from onetool.backend import failure_category
from onetool.diagnostics import log_event
from onetool.discovery import did_you_mean
from onetool.names import split

if TYPE_CHECKING:
    from onetool.gateway import Gateway

HELPERS = {"call_tool", "call_tools", "set_format", "results", "ot"}


def bound_names(tree: ast.AST) -> set[str]:
    """Every name the code binds: assigned, an argument, defined, imported or caught."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            bound.update(item.asname or item.name.split(".")[0] for item in node.names)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
    return bound


LOOKUPS = (
    "search",
    "help",
    "list_tools",
    "describe_tool",
    "list_servers",
    "get_status",
    "get_usage",
)


def call_form(name: str, servers: set[str]) -> tuple[str, str | None] | None:
    """For a name models call by mistake: what to write instead, and the tool it means."""
    if name in LOOKUPS and name not in servers:
        return f"inside execute, {name} is an ot lookup: write await ot.{name}(...)", None
    if name == "server" and name not in servers:
        example = min(servers) if servers else "github"
        return (
            "`server` stands for a configured server name ("
            + ", ".join(sorted(servers))
            + f"); write await {example}.<tool>(...) without `server.`",
            None,
        )
    found = split(name, servers)
    if found:
        owner, member = found
        return f"{name} is not defined; write await {owner}.{member}(...)", name
    return None


def misuses(tree: ast.AST, servers: set[str], bound: set[str]) -> list[dict[str, Any]]:
    """Call forms models get wrong: a tool name called bare, `server.` copied literally,
    and a client tool such as search called as a Python function. `bound` is
    bound_names(tree)."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        location = {"line": node.lineno, "column": node.col_offset + 1, "misuse": True}
        parts: list[str] = []
        function: ast.AST = node.func
        while isinstance(function, ast.Attribute):
            parts.insert(0, function.attr)
            function = function.value
        if not isinstance(function, ast.Name) or function.id in bound or function.id in HELPERS:
            continue
        if not parts:
            form = call_form(function.id, servers)
            if form:
                kind = (
                    "bare_name"
                    if form[1]
                    else ("server_placeholder" if function.id == "server" else "lookup_as_function")
                )
                found.append({**location, "message": form[0], "tool": form[1], "kind": kind})
        elif function.id == "server" and "server" not in servers:
            # server.github.get_me() and server.github_get_me() both mean github_get_me.
            name = "_".join(parts)
            form = call_form(name, servers)
            tool = form[1] if form else None
            placeholder = call_form("server", servers)
            assert placeholder is not None
            message = (
                f"drop `server.`; write await {gateway_dot(tool, servers)}(...)"
                if tool
                else placeholder[0]
            )
            found.append(
                {**location, "message": message, "tool": tool, "kind": "server_placeholder"}
            )
    return found


def gateway_dot(name: str, servers: set[str]) -> str:
    found = split(name, servers)
    assert found is not None  # Called only for a name some server prefixes.
    return ".".join(found)


def references(
    tree: ast.AST, servers: set[str], bound: set[str]
) -> list[tuple[ast.Call, str | None, list[str] | None]]:
    """Names bound by submitted code (`bound`, from bound_names) conservatively make
    namespace references unresolved."""
    found: list[tuple[ast.Call, str | None, list[str] | None]] = []

    def keys(node: ast.AST | None) -> list[str] | None:
        if isinstance(node, ast.Dict) and all(
            isinstance(key, ast.Constant) and isinstance(key.value, str) for key in node.keys
        ):
            return [
                key.value
                for key in node.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            ]
        return None

    def native(node: ast.Call, name: ast.AST | None, arguments: ast.AST | None) -> None:
        literal = (
            name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None
        )
        found.append((node, literal, keys(arguments)))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name) and function.id in {"call_tool", "call_tools"}:
            if function.id in bound:
                found.append((node, None, None))
                continue
            if function.id == "call_tool":
                kwargs = {item.arg: item.value for item in node.keywords}
                native(
                    node,
                    node.args[0] if node.args else kwargs.get("name"),
                    node.args[1] if len(node.args) > 1 else kwargs.get("arguments"),
                )
            else:
                calls = (
                    node.args[0]
                    if node.args
                    else next((kw.value for kw in node.keywords if kw.arg == "calls"), None)
                )
                if not isinstance(calls, ast.List | ast.Tuple):
                    found.append((node, None, None))
                    continue
                for item in calls.elts:
                    if isinstance(item, ast.Tuple | ast.List) and len(item.elts) == 2:
                        native(node, item.elts[0], item.elts[1])
                    elif isinstance(item, ast.Dict):
                        fields = {
                            k.value: v
                            for k, v in zip(item.keys, item.values, strict=True)
                            if isinstance(k, ast.Constant) and isinstance(k.value, str)
                        }
                        native(
                            node, fields.get("tool", fields.get("name")), fields.get("arguments")
                        )
                    else:
                        found.append((node, None, None))
        elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
            server = function.value.id
            if server in servers:
                name = None if server in bound else server + "_" + function.attr
                arguments = (
                    None
                    if node.args or any(kw.arg is None for kw in node.keywords)
                    else [kw.arg for kw in node.keywords if kw.arg]
                )
                found.append((node, name, arguments))
            elif (
                server not in bound
                and server not in HELPERS
                and not hasattr(builtins, server)
                and difflib.get_close_matches(server, servers, n=1, cutoff=0.75)
            ):
                # A near-miss of a configured server is a misspelled tool call. Any other
                # name is ordinary Python, and Monty reports it with its own NameError.
                found.append((node, server + "_" + function.attr, None))
    return found


def analyze(
    tree: ast.AST,
    tools: dict[str, Tool],
    servers: set[str],
    unknown: set[str],
    earlier: set[str] | frozenset[str] = frozenset(),
) -> dict[str, list[dict[str, Any]]]:
    """`earlier`: names bound by the session's earlier executions, which shadow a server
    as a name bound in this code does."""
    bound = bound_names(tree) | earlier
    errors: list[dict[str, Any]] = misuses(tree, servers, bound)
    warnings: list[dict[str, Any]] = []
    for node, name, arguments in references(tree, servers, bound):
        location = {"line": node.lineno, "column": node.col_offset + 1}
        if name is None:
            warnings.append(
                {**location, "message": "Computed or shadowed tool reference is unresolved"}
            )
            continue
        if name not in tools:
            if any(name.startswith(server + "_") for server in unknown):
                warnings.append({**location, "message": f"Schema unknown for {name}; unresolved"})
            else:
                errors.append(
                    {
                        **location,
                        "message": f"Unknown tool {name}",
                        "tool": name,
                        "suggestions": difflib.get_close_matches(name, list(tools), n=3),
                    }
                )
            continue
        if arguments is None:
            warnings.append(
                {**location, "message": f"Computed arguments for {name} are unresolved"}
            )
            continue
        schema = tools[name].parameters
        if "properties" in schema and schema.get("additionalProperties") is False:
            for key in sorted(set(arguments) - schema["properties"].keys()):
                errors.append(
                    {
                        **location,
                        "message": f"Unknown parameter {key} for {name}",
                        "tool": name,
                        "suggestions": difflib.get_close_matches(
                            key, list(schema["properties"]), n=3
                        ),
                        "parameters": list(schema["properties"]),
                    }
                )
        absent = [key for key in schema.get("required", []) if key not in arguments]
        if absent:
            errors.append(
                {
                    **location,
                    "message": f"Missing required argument{'s' if len(absent) > 1 else ''} "
                    f"{', '.join(absent)} for {name}",
                    "tool": name,
                    "kind": "missing_argument",
                }
            )
    return {"errors": errors, "warnings": warnings}


class InvalidCall(ToolError):
    def __init__(self, message: str, category: str):
        super().__init__(message)
        self.category = category


class Preflight:
    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    def factory(self, get_catalog: Any) -> Tool:
        return Tool.from_function(self.check, name="check")

    def validate(
        self, tree: ast.AST, tools: dict[str, Tool], earlier: set[str] | frozenset[str]
    ) -> None:
        result = analyze(tree, tools, set(self.gateway.backends), set(), earlier)
        if result["errors"]:
            first = result["errors"][0]
            failure = self.gateway.failure_context.get() or {}
            category = failure.get(
                "category", failure_category(first.get("tool"), self.gateway.backends)
            )
            if "parameters" in first:
                discovery = self.gateway.discovery
                detail = (
                    f"{first['message'].replace(first['tool'], discovery.dotted(first['tool']))}; "
                    f"{did_you_mean(first['suggestions'])}"
                    + discovery.parameter_hint(tools[first["tool"]])
                )
            elif first.get("misuse") and first.get("tool"):
                name = first["tool"]
                discovery = self.gateway.discovery
                if name in tools:
                    head = first["message"].rsplit("; write", 1)[0]
                    detail = f"{head}; write {discovery.call_line(tools[name])}"
                else:
                    detail = discovery.missing(name) or first["message"]
            elif "suggestions" in first:
                detail = self.gateway.discovery.unknown(first["tool"], tools)
            elif first.get("kind") == "missing_argument":
                name = first["tool"]
                detail = first["message"].replace(name, self.gateway.discovery.dotted(name))
            else:
                detail = first["message"]
            if "kind" in first:
                kind = first["kind"]
            elif "parameters" in first:
                kind = "unknown_parameter"
            else:
                kind = self.gateway.discovery.kind(first.get("tool") or "")
            self.gateway.usage.stumble(kind, first.get("tool"))
            log_event(self.gateway.logger, "preflight_refused", level=logging.DEBUG, kind=kind)
            raise InvalidCall(
                f"Preflight line {first['line']}, column {first['column']}: {detail}; "
                "nothing was run.",
                category,
            )

    async def check(self, code: str) -> dict[str, Any]:
        """Check Python against the already-seen tool schemas without running it or connecting.

        Reports unknown tools and arguments. Syntax is checked as CPython, so it is provisional.
        """

        gateway = self.gateway
        tools: dict[str, Tool] = {}
        unknown = set()
        ages: dict[str, float | None] = {}
        collisions = []
        for name, backend in gateway.backends.items():
            ages[name] = (
                time.monotonic() - backend.observed_at if backend.observed_at is not None else None
            )
            if not backend.enabled or backend.state != "ready" or backend.tools is None:
                unknown.add(name)
            else:
                for tool in backend.tools:
                    if tool.name in tools:
                        collisions.append({"message": f"Namespace collision: {tool.name}"})
                    tools[tool.name] = tool
        # An accepted upstream name passes as the tool it means, as it would run.
        tools |= {alias: tools[tool] for alias, tool in gateway.discovery.fuzzy(tools).items()}
        try:
            tree = ast.parse(prepare(code))
            result = analyze(tree, tools, set(gateway.backends), unknown)
        except ToolError as exc:
            result = {"errors": [{"line": 1, "column": 1, "message": str(exc)}], "warnings": []}
        except (SyntaxError, RecursionError, MemoryError) as exc:
            # Nesting too deep for the parser is a syntax problem too.
            result = {
                "errors": [
                    {
                        "line": getattr(exc, "lineno", None) or 1,
                        "column": getattr(exc, "offset", None) or 1,
                        "message": "Provisional syntax error"
                        if isinstance(exc, SyntaxError)
                        else "Provisional syntax error: nested too deeply to parse",
                    }
                ],
                "warnings": [],
            }
        result["errors"].extend(collisions)
        return gateway.results.fit(
            {
                "valid": not result["errors"],
                **result,
                "syntax": "Provisional CPython inspection; native Monty parser owns execute",
                "catalog": {"age_seconds": ages, "unknown_servers": sorted(unknown)},
                "notice": "Check runs no code and does not guarantee later execution succeeds.",
            }
        )


def prepare(code: str) -> str:
    """Remove one whole-submission fence and common indent, retaining source lines."""
    lines = code.splitlines()
    nonblank = [i for i, line in enumerate(lines) if line.strip()]
    if nonblank:
        first, last = nonblank[0], nonblank[-1]
        if lines[first].strip() in {"```", "```py", "```python"} and lines[last].strip() == "```":
            lines[first] = lines[last] = ""
    source = textwrap.dedent("\n".join(lines))
    if not source.strip():
        raise ToolError("Code is empty")
    return source
