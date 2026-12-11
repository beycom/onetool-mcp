"""Static catalog checks. AST inspection only; native Monty owns execution syntax."""

from __future__ import annotations

import ast
import builtins
import difflib
import logging
import os
import re
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NoReturn

from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool

from onetool.backend import failure_category
from onetool.diagnostics import log_event
from onetool.discovery import did_you_mean
from onetool.names import IMAGE_REF_FORMATS, NAMESPACES, split

if TYPE_CHECKING:
    from onetool.gateway import Gateway

HELPERS = {"call_tool", "call_tools", "set_format", "results", "ot", "ot_util", "helpers"}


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


def async_functions(tree: ast.Module) -> set[str]:
    """Names the code binds with a top-level `async def` and nothing else."""
    defined = {node.name for node in tree.body if isinstance(node, ast.AsyncFunctionDef)}
    rest = [node for node in tree.body if not isinstance(node, ast.AsyncFunctionDef)]
    return defined - bound_names(ast.Module(body=rest, type_ignores=[]))


def tool_call(node: ast.Call, servers: set[str], bound: set[str]) -> bool:
    """`server.tool(...)`, `ot.*`, `results.*`, `helpers.*`, `call_tool` or `call_tools`, not
    rebound."""
    function = node.func
    if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
        name = function.value.id
        return name not in bound and (name in servers or name in NAMESPACES)
    return (
        isinstance(function, ast.Name)
        and function.id in {"call_tool", "call_tools"}
        and function.id not in bound
    )


def add_awaits(
    source: str, tree: ast.Module, servers: set[str], bound: set[str], saved: set[str]
) -> tuple[str, list[dict[str, Any]]]:
    """The source with `(await ...)` around the tool calls and saved async functions that
    need it, and the calls it refuses. Nothing has run, so this is not a replay.

    Code with no `await`, async block or `asyncio` awaits every such call where it stands
    and refuses one inside a `def` or `lambda`. Other code awaits only a statement that is
    just a call, or a top-level `return` of one. `bound`: names this code and earlier
    executions bind; `saved`: earlier executions' `async def` names. Text is inserted
    within lines, so error line numbers still match the submitted code."""
    local = bound_names(tree)

    def target(node: ast.AST | None) -> bool:
        if not isinstance(node, ast.Call):
            return False
        function = node.func
        if isinstance(function, ast.Name) and function.id in saved and function.id not in local:
            return True
        return tool_call(node, servers, bound)

    plain = not any(
        isinstance(node, ast.Await | ast.AsyncFunctionDef | ast.AsyncFor | ast.AsyncWith)
        or (isinstance(node, ast.comprehension) and node.is_async)
        or (isinstance(node, ast.Name) and node.id == "asyncio")
        for node in ast.walk(tree)
    )
    calls: list[ast.Call] = []
    refused: list[dict[str, Any]] = []
    stack: list[tuple[ast.AST, str]] = [(tree, "module")]
    while stack:
        node, scope = stack.pop()
        if plain and isinstance(node, ast.Call) and target(node):
            if scope == "sync":
                refused.append(
                    {
                        "line": node.lineno,
                        "column": node.col_offset + 1,
                        "message": "a call inside a def or lambda cannot be awaited there; "
                        "write async def and await",
                    }
                )
            else:
                calls.append(node)
        elif not plain and isinstance(node, ast.Expr | ast.Return) and target(node.value):
            if scope == "module" or (isinstance(node, ast.Expr) and scope == "async"):
                assert isinstance(node.value, ast.Call)
                calls.append(node.value)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            # Only the body runs in the function; defaults, decorators and annotations run
            # where the def or lambda stands.
            body = node.body if isinstance(node.body, list) else [node.body]
            inner = "async" if isinstance(node, ast.AsyncFunctionDef) else "sync"
            stack.extend((child, inner) for child in body)
            outside = [child for child in ast.iter_child_nodes(node) if child not in body]
            stack.extend((child, scope) for child in outside)
            continue
        stack.extend((child, scope) for child in ast.iter_child_nodes(node))
    # AST columns are UTF-8 byte offsets; insert from the end so earlier offsets hold.
    lines = [line.encode() for line in source.split("\n")]
    edits = [(call.lineno, call.col_offset, b"(await ") for call in calls]
    edits += [(call.end_lineno or call.lineno, call.end_col_offset or 0, b")") for call in calls]
    for line, column, text in sorted(edits, reverse=True):
        lines[line - 1] = lines[line - 1][:column] + text + lines[line - 1][column:]
    return b"\n".join(lines).decode(), sorted(refused, key=lambda item: item["line"])


LOOKUPS = (
    "search",
    "help",
    "list_tools",
    "describe_tool",
    "list_servers",
    "get_status",
    "get_usage",
)


def argument_order(schema: dict[str, Any]) -> list[str]:
    """Required arguments, then optional ones, each in schema order: the call-line order."""
    properties = list(schema.get("properties", {}))
    required = set(schema.get("required", []))
    return [n for n in properties if n in required] + [n for n in properties if n not in required]


def call_form(name: str, servers: set[str]) -> tuple[str, str | None] | None:
    """For a name models call by mistake: what to write instead, and the tool it means."""
    if name in LOOKUPS and name not in servers:
        return f"inside execute, {name} is an ot lookup: write await ot.{name}(...)", None
    if name == "server" and name not in servers:
        example = min(servers) if servers else "foo"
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


def positional_rule(order: list[str]) -> str:
    """What a dot call's positional arguments may be, after the tool's name."""
    if not order:
        return "takes no positional arguments"
    return f"takes at most {len(order)} arguments, in this order: {', '.join(order)}; each one once"


TOP_LEVEL = ("call_tool", "call_tools", "set_format")


def bad_image_ref(node: ast.AST, bound: set[str]) -> bool:
    """An ot_util.image_ref call whose as_, keyword or second argument, is a literal it
    refuses."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and (node.func.value.id, node.func.attr) == ("ot_util", "image_ref")
        and "ot_util" not in bound
    ):
        return False
    given = [kw.value for kw in node.keywords if kw.arg == "as_"] + node.args[1:2]
    return any(
        isinstance(arg, ast.Constant) and arg.value not in IMAGE_REF_FORMATS for arg in given
    )


def own_misuses(
    tree: ast.AST,
    servers: set[str],
    bound: set[str],
    own: set[str],
    withheld: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Mistakes with OneTool's own names, found without the catalog: a member of `ot`,
    `ot_util`, `results` or `helpers` that does not exist, a misspelt top-level helper,
    `dir(server)`, and a tool named without a call. `own`: OneTool's function names;
    `withheld`: {name: refusal} for the ot_util functions code may not call; `bound`
    shadows."""
    withheld = withheld or {}
    found = []
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute | ast.Call):
            continue
        location = {"line": node.lineno, "column": node.col_offset + 1, "misuse": True}
        if bad_image_ref(node, bound):
            found.append(
                {
                    **location,
                    "message": 'ot_util.image_ref as_ is "base64" or "data_url"',
                    "kind": "own_name",
                }
            )
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner, member = node.value.id, node.attr
            if owner in bound:
                continue
            if f"{owner}.{member}" in withheld:
                found.append(
                    {**location, "message": withheld[f"{owner}.{member}"], "kind": "own_name"}
                )
            elif owner in NAMESPACES and f"{owner}.{member}" not in own:
                # Every namespace's names, so a function that moved, as ot.llm to
                # ot_util.llm, is named.
                close = difflib.get_close_matches(f"{owner}.{member}", [*own, *withheld], n=3)
                found.append(
                    {
                        **location,
                        "message": f"Unknown {owner}.{member}; {did_you_mean(close)}"
                        f'help("{owner}") lists them',
                        "kind": "own_name",
                    }
                )
            elif owner in servers and id(node) not in called:
                found.append(
                    {
                        **location,
                        "message": f"{owner}.{member} is a tool: call it, as "
                        f"await {owner}.{member}(...). To choose tools from data, keep "
                        f'their names: await call_tool("{owner}_{member}", {{...}}). '
                        f'ot.describe_tool("{owner}.{member}") describes it',
                        "kind": "uncalled_tool",
                    }
                )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in bound or name in own or hasattr(builtins, name) and name != "dir":
                continue
            if name == "dir" and node.args and isinstance(node.args[0], ast.Name):
                server = node.args[0].id
                if server in servers and server not in bound:
                    found.append(
                        {
                            **location,
                            "message": f'dir() is not available; ot.list_tools("{server}") '
                            "lists its tools",
                            "kind": "own_name",
                        }
                    )
                continue
            close = difflib.get_close_matches(name, TOP_LEVEL, n=1, cutoff=0.8)
            if close and name not in servers:
                found.append(
                    {
                        **location,
                        "message": f"Unknown function {name}; {did_you_mean(close)}"
                        'help("ot") lists OneTool\'s functions',
                        "kind": "own_name",
                    }
                )
    return sorted(found, key=lambda item: (item["line"], item["column"]))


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
    bound: set[str],
    own: set[str] | None,
    withheld: Mapping[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """`bound`: the names this code binds and the session's earlier executions bound, which
    shadow a server. `own`: OneTool's own function names, None when already checked;
    `withheld`: the ot_util functions code may not call, with why."""
    errors: list[dict[str, Any]] = (
        [] if own is None else own_misuses(tree, servers, bound, own, withheld)
    )
    errors += misuses(tree, servers, bound)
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
                        "native": isinstance(node.func, ast.Name),
                    }
                )
            continue
        function = node.func
        if (
            arguments is None
            and isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and not any(isinstance(item, ast.Starred) for item in node.args)
            and all(keyword.arg for keyword in node.keywords)
        ):
            # Positional arguments follow the call line, as the dot call maps them.
            order = argument_order(tools[name].parameters)
            keywords = [str(keyword.arg) for keyword in node.keywords]
            taken = order[: len(node.args)]
            if len(node.args) > len(order) or set(taken) & set(keywords):
                errors.append(
                    {
                        **location,
                        "message": f"{function.value.id}.{function.attr} " + positional_rule(order),
                        "tool": name,
                        "kind": "argument_order",
                    }
                )
                continue
            arguments = taken + keywords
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

    def validate_own(self, tree: ast.AST, bound: set[str]) -> None:
        """Refuse a mistake with OneTool's own names before the catalog is read."""
        gateway = self.gateway
        found = own_misuses(
            tree, set(gateway.backends), bound, set(gateway.own_functions), gateway.withheld
        )
        if found:
            self.refuse(found[0], {})

    def validate(self, tree: ast.AST, tools: dict[str, Tool], bound: set[str]) -> None:
        """Refuse a mistake with the tools; OneTool's own names were checked already."""
        result = analyze(tree, tools, set(self.gateway.backends), set(), bound, None)
        if result["errors"]:
            self.refuse(result["errors"][0], tools)

    def refuse(self, first: dict[str, Any], tools: dict[str, Tool]) -> NoReturn:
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
            detail = self.gateway.discovery.unknown(first["tool"], tools, first["native"])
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
            f"Preflight line {first['line']}, column {first['column']}: {detail}; nothing was run.",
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
            source = prepare(code)
            tree = ast.parse(source)
            bound = bound_names(tree)
            servers = set(gateway.backends)
            result = analyze(
                tree, tools, servers, unknown, bound, set(gateway.own_functions), gateway.withheld
            )
            result["errors"] += add_awaits(source, tree, servers, bound, set())[1]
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
    """Remove one leading `__ot`, then one whole-submission fence or pair of inline
    backticks, and the common indent, retaining source lines.

    A model may send the user's `__ot` text as typed; this lets it run. It grants nothing."""
    # Python's own line ends only: str.splitlines also breaks on U+2028, \x0c and others,
    # which may sit inside a string.
    lines = re.split(r"\r\n|\r|\n", code)
    nonblank = [i for i, line in enumerate(lines) if line.strip()]
    if nonblank:
        first = nonblank[0]
        head = lines[first].lstrip()
        if re.match(r"__ot(?=[\s`]|$)", head):
            # Code on the prefix line starts the code; its indent is not the block's.
            lines[first] = head[4:].lstrip(" \t")
            nonblank = [i for i, line in enumerate(lines) if line.strip()]
    if nonblank:
        first, last = nonblank[0], nonblank[-1]
        head, tail = lines[first].strip(), lines[last].strip()
        if head in {"```", "```py", "```python"} and tail == "```":
            lines[first] = lines[last] = ""
        elif re.fullmatch(r"`[^`]", head[:2]) and re.fullmatch(r"[^`]`", tail[-2:]):
            lines[first] = lines[first].replace("`", "", 1)
            index = lines[last].rindex("`")
            lines[last] = lines[last][:index] + lines[last][index + 1 :]
    # Not textwrap.dedent, which also empties every line of only spaces: one may sit inside
    # a string.
    indents = [line[: len(line) - len(line.lstrip(" \t"))] for line in lines if line.strip()]
    margin = os.path.commonprefix(indents)
    source = "\n".join(line.removeprefix(margin) for line in lines)
    if not source.strip():
        raise ToolError("Code is empty")
    return source
