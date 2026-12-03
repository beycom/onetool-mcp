# Project map

All code is in `src/onetool`. Follow the nearest owning module rather than adding a new framework.

| File | Owns | Main tests |
| --- | --- | --- |
| `config.py`, `composition.py` | Safe YAML, strict models, `${NAME}` references, paths, includes and provenance | `test_config.py`, `test_includes.py`, `test_polish.py` |
| `cli.py`, `__main__.py` | argparse, default paths and exit codes | `test_cli.py`, `test_setup.py` |
| `secrets.py`, `initialize.py` | The secrets file, keyring identity, masks and the starter config | `test_secrets.py`, `test_redaction.py`, `test_cli.py` |
| `gateway.py` | The runtime, backends and kept tool lists, CodeMode, namespaces, deadlines, status and auth wiring | `test_gateway.py`, `test_auth.py`, `test_prompts.py` |
| `names.py` | Clean, rename, allow and curate each server's tool names | `test_names.py`, `test_descriptions.py` |
| `cache.py` | The fast-start tool-list cache | `test_fast_start.py` |
| `listing.py` | Proxy-mode listing | `test_proxy.py` |
| `discovery.py` | Search, help and the `ot` lookups | `test_discovery.py`, `test_guidance.py` |
| `sandbox.py`, `preflight.py` | The Monty provider, session, prints, batches and static checks | `test_sandbox.py`, `test_session.py`, `test_preflight.py` |
| `operations.py` | Admission, drains, reload, restart and server controls | `test_operations.py` |
| `results.py` | Inline cap, result files, handles and eviction | `test_results.py` |
| `usage.py` | Daily usage files, totals and suggestions | `test_usage.py` |
| `diagnostics.py` | Log events, redaction, rotation and failure categories | `test_diagnostics.py`, `test_logging.py` |
| `scripts/release.py`, `packaging/` | Versions, artifact inventory, the executable | `test_package.py`, [Release](../project/release.md) |
| `scripts/bench.py` | Measured numbers for the docs (`just bench`) | Not a test; see [testing](../practices/testing.md#opt-in-and-release-proofs) |

Tests live under `tests/`; one [fixture server](../../tests/fixtures/fixture_server.py) serves stdio and loopback HTTP. Installed checks are under `tests/installed/`. [Documentation tests](../../tests/test_docs.py) run examples and check local links.

When private planning is linked, start with the [V4 summary](../../planning/features/done/[gateway]-v4/summary.md). The bundle holds [tasks](../../planning/features/done/[gateway]-v4/tasks.md), [evidence](../../planning/features/done/[gateway]-v4/evidence.md) and [upstream gap drafts](../../planning/features/done/[gateway]-v4/upstream-gaps.md). These links are optional outside the source workspace.

[Architecture](../project/architecture.md) explains composition; user-facing behaviour belongs in [docs](../../docs/learn/quickstart.md). Build and test commands come from `justfile` and `pyproject.toml`.
