# Project map

All code is in `src/onetool`. Follow the nearest owning module rather than adding a new framework. Modules import only from their own layer or a lower one; the order is in [Python style](../practices/python-style.md#layers).

| File | Owns | Main tests |
| --- | --- | --- |
| `config.py`, `composition.py` | Safe YAML, strict models, `${NAME}` references, paths, includes and provenance | `test_config.py`, `test_includes.py` |
| `cli.py`, `__main__.py` | argparse, default paths and exit codes | `test_cli.py`, `test_setup.py` |
| `secrets.py`, `initialize.py` | The secrets file, keyring identity, masks and the starter config | `test_secrets.py`, `test_redaction.py`, `test_cli.py` |
| `gateway.py` | The runtime wiring, CodeMode, request middleware, client identity, deadlines and the admin tools | `test_gateway.py`, `test_prompts.py` |
| `backend.py` | One server: connection, kept tool list, state transitions, login, drain and the interrupted-call outcomes | `test_gateway.py`, `test_auth.py`, `test_operations.py` |
| `catalog.py` | The provider over every backend's kept list; name collisions | `test_gateway.py`, `test_proxy.py` |
| `protection.py` | Both redactors, their one writer and the walker that masks values, results and errors | `test_redaction.py`, `test_secrets.py` |
| `status.py` | The gateway, server and sandbox status reports | `test_gateway.py`, `test_operations.py` |
| `names.py` | Rename, clean, filter and curate each server's tool names; `split` finds a tool's server | `test_names.py`, `test_descriptions.py` |
| `cache.py` | The fast-start tool-list cache | `test_fast_start.py` |
| `serving.py` | The HTTP listener, its port and token, and how the commands start, find, call and stop the gateway | `test_serving.py` |
| `listing.py` | Proxy-mode listing | `test_proxy.py` |
| `discovery.py` | Search, help and the `ot` lookups | `test_discovery.py`, `test_guidance.py` |
| `sandbox.py`, `preflight.py` | The Monty provider, one `Execution` per run (host calls, prints, batches) and static checks | `test_sandbox.py`, `test_preflight.py` |
| `session.py` | The persistent Python session and its discard rules | `test_session.py` |
| `helpers.py` | Helper files beside the config, loaded into a Python session on request | `test_helpers.py` |
| `images.py` | Image blocks on the Python path: stored as files, returned as MCP images, saved by name | `test_images.py` |
| `llm.py` | `ot_util.llm`: one request to the configured model through any-llm | `test_llm.py` |
| `operations.py` | Admission, reload, restart and one method per server action | `test_operations.py` |
| `results.py` | Inline cap, result files, handles and eviction | `test_results.py` |
| `usage.py` | Daily usage files, totals and suggestions | `test_usage.py` |
| `diagnostics.py` | Log events, redaction, rotation and failure categories | `test_diagnostics.py`, `test_logging.py` |
| `scripts/release.py`, `packaging/` | Versions, artifact inventory, the executable | `test_package.py`, [Release](../project/release.md) |
| `scripts/bench.py` | Measured numbers for the docs (`just benchmark`) | Not a test; see [testing](../practices/testing.md#opt-in-and-release-proofs) |

`tests/test_structure.py` checks the layer order and function-level imports. Tests live under `tests/`, and the helpers they share (gateways, clients, configs) in [`tests/support.py`](../../tests/support.py); one [fixture server](../../tests/fixtures/fixture_server.py) serves stdio and loopback HTTP. Installed checks are under `tests/installed/`. [Documentation tests](../../tests/test_docs.py) run examples and check local links.

When private planning is linked, start with the [V4 summary](../../planning/features/done/[gateway]-v4/summary.md). The bundle holds [tasks](../../planning/features/done/[gateway]-v4/tasks.md), [evidence](../../planning/features/done/[gateway]-v4/evidence.md) and [upstream gap drafts](../../planning/features/done/[gateway]-v4/upstream-gaps.md). These links are optional outside the source workspace.

[Architecture](../project/architecture.md) explains composition; user-facing behaviour belongs in [docs](../../docs/learn/quickstart.md). Build and test commands come from `justfile` and `pyproject.toml`.
