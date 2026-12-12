# Python style

Target Python 3.12 or newer. `pyproject.toml` is authoritative: Ruff uses a 100-character line length and rules E, F, I, UP, B and ASYNC; mypy runs in strict mode. Run `just lint` and `just typecheck` rather than maintaining alternate flags.

Use type annotations for production functions. Keep `Any` at upstream/JSON boundaries and narrow values before using them. Prefer ordinary functions and small concrete classes. Module-level constants/types are fine; module-level runtime objects, connections and mutable stores are not.

Use `from __future__ import annotations` when deferred annotations help, especially cross-module ownership. Keep import cycles under TYPE_CHECKING. Explain a narrow type-ignore when an upstream public method lacks annotations; do not silence a whole module.

Write a short docstring describing behavior or ownership. Add Args/Returns/Raises only when they explain a non-obvious contract. Comments should explain a boundary or decision, not repeat the statement below them. Use familiar terminology consistently and preserve exact public identifiers.

Prefer standard-library argparse and logging. Delete unused APIs, names and code instead of adding compatibility branches. Keep asynchronous work asynchronous; do not introduce a second sync facade, thread bridge or service locator.

## Layers

A module imports only from its own layer or a lower one. Imports under `TYPE_CHECKING` are exempt. `tests/test_structure.py` parses every module and fails on an import against this order, on a module missing from the table, and on a function-level import of an `onetool` module outside `cli.py` and layer 1. `cli.py` imports lazily so that `check-config` and `init` never import the gateway.

| Layer | Modules |
| --- | --- |
| 0 | `__init__` |
| 1 | `config`, `composition`, `secrets`, `initialize` |
| 2 | `diagnostics` |
| 3 | `names`, `cache`, `serving` |
| 4 | `results`, `usage` |
| 5 | `backend` |
| 6 | `catalog`, `listing`, `discovery`, `protection` |
| 7 | `session`, `preflight`, `sandbox` |
| 8 | `operations`, `status` |
| 9 | `gateway` |
| 10 | `cli`, `__main__` |

## One owner

- **State has one writer.** Another module asks the owner through a method; it does not assign the owner's attributes. A backend's state belongs to `Backend`, the redaction values to `Protection.refresh`, and the client identity to `Identity`.
- **A tool name is split in one place,** `names.split`, which takes the longest configured server name that prefixes it.
