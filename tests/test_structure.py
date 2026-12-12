"""The layer order of src/onetool, read with ast: a module imports only from its own layer or
a lower one, and no function imports an onetool module to dodge a cycle."""

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "onetool"

LAYERS = {
    "__init__": 0,
    "config": 1,
    "composition": 1,
    "secrets": 1,
    "initialize": 1,
    "diagnostics": 2,
    "names": 3,
    "cache": 3,
    "serving": 3,
    "results": 4,
    "usage": 4,
    "backend": 5,
    "images": 5,
    "catalog": 6,
    "listing": 6,
    "discovery": 6,
    "llm": 6,
    "protection": 6,
    "session": 7,
    "preflight": 7,
    "helpers": 7,
    "sandbox": 7,
    "operations": 8,
    "status": 8,
    "gateway": 9,
    "cli": 10,
    "__main__": 10,
}
# cli imports lazily so check-config and init never import the gateway; the config group
# (layer 1) imports itself lazily.
LAZY_ALLOWED = {"cli"} | {name for name, layer in LAYERS.items() if layer == 1}


def targets(node: ast.Import | ast.ImportFrom) -> list[str]:
    """The onetool modules an import statement names."""
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif node.module == "onetool":
        return ["__init__"]
    else:
        names = [node.module or ""]
    return [name.split(".")[1] for name in names if name.startswith("onetool.")]


def type_checking(node: ast.stmt) -> bool:
    return isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"


def imports(tree: ast.Module) -> tuple[list[ast.Import | ast.ImportFrom], list[ast.stmt]]:
    """Module-level imports outside TYPE_CHECKING, and imports inside functions or classes."""
    top = [node for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)]
    nested: list[ast.stmt] = [
        inner
        for node in tree.body
        if not isinstance(node, ast.Import | ast.ImportFrom) and not type_checking(node)
        for inner in ast.walk(node)
        if isinstance(inner, ast.Import | ast.ImportFrom)
    ]
    return top, nested


def modules() -> dict[str, ast.Module]:
    return {path.stem: ast.parse(path.read_text()) for path in sorted(SOURCE.glob("*.py"))}


def test_every_module_has_a_layer() -> None:
    assert set(modules()) <= set(LAYERS), set(modules()) - set(LAYERS)


def test_no_module_imports_from_a_higher_layer() -> None:
    found = [
        f"{name} (layer {LAYERS[name]}) imports {target} (layer {LAYERS[target]})"
        for name, tree in modules().items()
        for node in imports(tree)[0]
        for target in targets(node)
        if LAYERS[target] > LAYERS[name]
    ]
    assert not found


def test_no_function_level_import_of_an_onetool_module() -> None:
    found = [
        f"{name}:{node.lineno}"
        for name, tree in modules().items()
        if name not in LAZY_ALLOWED
        for node in imports(tree)[1]
        if isinstance(node, ast.Import | ast.ImportFrom) and targets(node)
    ]
    assert not found


def test_the_rules_catch_what_they_forbid() -> None:
    tree = ast.parse(
        "from onetool.gateway import Gateway\n"
        "if TYPE_CHECKING:\n    from onetool.cli import main\n"
        "def f():\n    from onetool.sandbox import run\n"
    )
    top, nested = imports(tree)
    assert [targets(node) for node in top] == [["gateway"]]
    assert [targets(node) for node in nested if isinstance(node, ast.ImportFrom)] == [["sandbox"]]
