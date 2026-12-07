"""Helper files: `*.py` in `helpers/` beside the config, run into a Python session on request.

Monty has no file access, so the gateway reads a file that code loads with
`helpers.load("<pattern>")` and feeds it to the session before the code runs.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp.exceptions import ToolError

from onetool.names import matches
from onetool.preflight import async_functions, bound_names, tool_call

LOAD_LABEL = re.compile(r'File "<python-input-(\d+)>"')


@dataclass
class HelperFile:
    name: str
    source: str
    names: set[str]
    functions: set[str]  # Bound only by a top-level `async def`: called without `await`.
    described: list[dict[str, Any]]


@dataclass
class Feeds:
    """A Python session's feeds: Monty labels each `<python-input-N>` in order, failed ones
    included. A helper file's feed is shown in a traceback by its file name instead."""

    count: int = 0
    files: dict[int, str] | None = None

    def next(self, label: str | None = None) -> None:
        if label:
            self.files = {**(self.files or {}), self.count: label}
        self.count += 1

    def label(self, message: str) -> str:
        files = self.files or {}

        def name(match: re.Match[str]) -> str:
            found = files.get(int(match[1]))
            return f'File "{found}"' if found else match[0]

        return LOAD_LABEL.sub(name, message) if files else message


def folder(config: Path) -> Path:
    return config.absolute().parent / "helpers"


def available(config: Path) -> list[str]:
    directory = folder(config)
    return sorted(path.stem for path in directory.glob("*.py")) if directory.is_dir() else []


def matching(config: Path, pattern: str) -> list[str]:
    """The helper names a `*` pattern matches, in name order; "" matches every one."""
    if not isinstance(pattern, str) or any(part in pattern for part in ("/", "\\", "..")):
        raise ToolError("A helper pattern is a file name without .py, such as web or web_*")
    return [name for name in available(config) if not pattern or matches(pattern, name)]


def describe(tree: ast.Module) -> list[dict[str, Any]]:
    """Each public top-level function's call line and the first line of its docstring; a
    name starting with `_` is the file's own, as in Python."""
    found = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and not node.name.startswith(
            "_"
        ):
            arguments = ast.unparse(node.args)
            doc = (ast.get_docstring(node) or "").strip().split("\n")[0]
            found.append(
                {"call": f"{node.name}({arguments})", **({"description": doc} if doc else {})}
            )
    return found


def read(config: Path, name: str, servers: set[str]) -> HelperFile:
    """A helper file checked before anything runs: Python syntax, and no call at its top
    level that would reach a server or OneTool."""
    path = folder(config) / f"{name}.py"
    label = f"helpers/{name}.py"
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=label)
    except (OSError, UnicodeDecodeError):
        raise ToolError(f"{label} cannot be read; nothing was run") from None
    except SyntaxError as exc:
        raise ToolError(f"{label} line {exc.lineno}: {exc.msg}; nothing was run") from None
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            # Bodies run only when called, from code; their defaults and decorators run now.
            pending += [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]
            if not isinstance(node, ast.Lambda):
                pending += node.decorator_list
            continue
        if isinstance(node, ast.Call) and (
            tool_call(node, servers, set()) or helper_call(node) is not None
        ):
            raise ToolError(
                f"{label} line {node.lineno}: a helper file defines functions; a call to a "
                "tool or OneTool at its top level is refused; nothing was run"
            )
        pending += [child for child in ast.iter_child_nodes(node) if child is not None]
    return HelperFile(name, source, bound_names(tree), async_functions(tree), describe(tree))


def helper_call(node: ast.Call) -> str | None:
    """`helpers.<member>(...)`: its member."""
    function = node.func
    if (
        isinstance(function, ast.Attribute)
        and isinstance(function.value, ast.Name)
        and function.value.id == "helpers"
    ):
        return function.attr
    return None


def loads(tree: ast.Module, bound: set[str]) -> list[str]:
    """The literal patterns of the code's `helpers.load(...)` calls, in the order written.
    A load must be visible before the code runs: one inside a function or with a computed
    pattern is refused."""
    if "helpers" in bound:
        return []
    found: list[tuple[int, int, str]] = []
    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, nested = stack.pop()
        if isinstance(node, ast.Call) and helper_call(node) == "load":
            arguments, keywords = node.args, node.keywords
            value: ast.expr | None = None
            if len(arguments) == 1 and not keywords:
                value = arguments[0]
            elif not arguments and [keyword.arg for keyword in keywords] == ["pattern"]:
                value = keywords[0].value
            if nested or not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                raise ToolError(
                    f"Preflight line {node.lineno}: helpers.load takes one literal pattern, "
                    'such as helpers.load("web"), outside any function; nothing was run.'
                )
            found.append((node.lineno, node.col_offset, value.value))
        inner = nested or isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef
        )
        stack += [(child, inner) for child in ast.iter_child_nodes(node)]
    return [pattern for _, _, pattern in sorted(found)]


def load(config: Path, patterns: list[str], servers: set[str]) -> dict[str, list[HelperFile]]:
    """Each pattern's helper files, read and checked; one matching nothing is refused."""
    loaded: dict[str, list[HelperFile]] = {}
    for pattern in patterns:
        try:
            names = matching(config, pattern) if pattern else []
        except ToolError as exc:
            raise ToolError(f"{exc}; nothing was run") from None
        if not names:
            existing = ", ".join(available(config)) or f"none; add *.py files to {folder(config)}"
            raise ToolError(
                f"No helper matches {pattern!r}; the helpers are: {existing}. Nothing was run."
            )
        loaded[pattern] = [read(config, name, servers) for name in names]
    return loaded


# The instructions' helper section stops near this size, so a large folder stays cheap.
SUMMARY_CHARS = 1500


def summary(config: Path, servers: set[str]) -> str:
    """The instructions' helper section: each public function's call line and summary, by
    file, bounded. Files are parsed, never run; one that is refused on load is left out."""
    lines: list[str] = []
    for name in available(config):
        try:
            found = read(config, name, servers).described
        except ToolError:
            continue
        for item in found:
            about = f": {item['description']}" if "description" in item else ""
            lines.append(f"- {name}: {item['call']}{about}")
    if not lines:
        return ""
    head = (
        'Helper functions: write helpers.load("<file>") at the top of execute code, then await '
        "each call, like a tool: x = await name(...)."
    )
    shown: list[str] = []
    size = len(head)
    for line in lines:
        if size + len(line) + 1 > SUMMARY_CHARS:
            break
        shown.append(line)
        size += len(line) + 1
    if rest := len(lines) - len(shown):
        shown.append(f"- … {rest} more: helpers.list()")
    return "\n".join([head, *shown])
