# Project map

All code is in `src/onetool`. Follow the nearest owning module rather than adding a new framework.

| File | Owns | Main tests |
| --- | --- | --- |
| `config.py`, `composition.py` | Safe YAML, bounded includes/provenance, strict models and variables/paths | `test_config.py` |
| `cli.py`, `__main__.py` | argparse, explicit config path and exit codes | `test_cli.py` |
| `gateway.py` | Native providers/CodeMode, namespaces, deadlines, status and auth wiring | `test_gateway.py`, `test_auth.py` |
| `operations.py` | Admission, drain cancellation, reload and restart | `test_operations.py` |
| `results.py` | Inline cap, private files, hashes and eviction | `test_results.py`, `test_operations.py` |
| `diagnostics.py` | Log lines and JSON events, redaction, shared rotation and recovery categories | `test_diagnostics.py`, `test_logging.py`, `test_gateway.py` |
| `sandbox.py`, `preflight.py` | Shared public Monty provider, captured output, batches and catalog-only checks | `test_sandbox.py`, `test_preflight.py` |
| `discovery.py` | Search, help and the `ot` lookups over the kept tool lists | `test_discovery.py`, `test_names.py`, `test_descriptions.py` |
| `secrets.py`, `initialize.py` | Explicit secret-file/keyring operations and starter config writes | `test_secrets.py`, `test_cli.py` |
| `scripts/release.py` | Local version and artifact/dependency inventory | [Release](../project/release.md) |

Tests live under `tests/`; one [fixture server](../../tests/fixtures/fixture_server.py) supports stdio and loopback HTTP. Installed checks are under `tests/installed/`. [Documentation tests](../../tests/test_docs.py) run examples and check local links.

When private planning is linked, start with the [V4 summary](../../planning/features/done/[gateway]-v4/summary.md). The bundle holds [tasks](../../planning/features/done/[gateway]-v4/tasks.md), [evidence](../../planning/features/done/[gateway]-v4/evidence.md), [POC entry point](../../planning/tmp/[gateway]-v4-pocs/README.md) and [upstream gap drafts](../../planning/features/done/[gateway]-v4/upstream-gaps.md). These links are optional outside the source workspace.

[Architecture](../project/architecture.md) explains composition; user-facing behavior belongs in [docs](../../docs/python.md). Build/test commands come from `justfile` and `pyproject.toml`.
