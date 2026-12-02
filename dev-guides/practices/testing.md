# Testing

Install locked dependencies, then use the project recipes:

```sh
just install-locked
just test-quick                      # about 6 s: no gateway or MCP client
just test tests/test_session.py      # one file, in parallel
just test                            # everything, in parallel, about 30 s
just check                           # lint, types and every test
```

`just test` runs pytest with xdist (`-n auto`); pass any pytest selection after it. Async tests start a real gateway and MCP client, and `tests/conftest.py` marks them `mcp`; `just test-quick` runs only the rest. During a batch, run the focused files first, then one full check. Rerun a full gate after a failure or relevant change. Keep inputs fixed while it runs: tests start `python -m onetool` from the source tree, so an edit during a run changes later tests.

The public skill lives in `skills/ot`. `SKILL.md` is hand-written; its Python and JSON examples run against alpha/beta in `tests/test_docs.py`. `reference.md` is generated from the code by `just skill-reference` (tools and arguments, the Python subset, result and server actions, failure categories, limits), and `tests/test_skill.py` fails when it is stale. The tables it reads are single-source constants: `UNSUPPORTED`, `MODULES` and `PROBED` in `src/onetool/sandbox.py`, `ACTIONS` in `results.py`, `SERVER_ACTIONS` in `operations.py` and `NEXT_ACTIONS` in `diagnostics.py`.

`just skill-eval` checks that the skill steers an agent well. It runs real Claude Code sessions, with and without the skill, against a gateway in front of the fixture servers in `tests/skill_eval`, and grades each trace: correct answer, number of OneTool calls, failed executes, size of the largest tool result, and whether local work stayed local. It needs a logged-in `claude` CLI and spends model usage, so it is not part of `just check`; run it after changing the skill, OneTool's tool descriptions or its error messages. Results go to `build/skill-eval/latest` in the layout the skill-creator review page reads. Runs vary, so read the traces before trusting a one-check difference.

The self-contained executable is for a release and its final testing only. No recipe above builds it, and development, tests, the skill evaluation and POCs all run the Python package. `just package` and `just test-package` build and test it; run them when changing packaging or preparing a release.

Every real-client test takes its MCP protocol era from `ONETOOL_TEST_MODE` (`MODE` in `tests/test_gateway.py`): `auto`, the default, negotiates 2026-07-28; `legacy` pins the 2025-11-25 handshake. `just test-eras` runs both. Behaviour that differs by era is asserted, or marked as a strict expected failure that names the upstream defect.

Tests run on macOS until release testing, and nothing runs on push. `.github/workflows/check.yml` is a manual Linux run of `just check` and `just build` for release testing. Run only the tests a change needs: name the files or tests to `just test`, and keep the full `just check` for the end of a piece of work. Tests never signal a process to probe it (`os.kill` terminates on Windows); use `gone(pid)` from `tests/test_gateway.py`. Mode-bit assertions are POSIX-only.

`tests/fixtures/fixture_server.py` is the same module used in the private POCs. It serves stdio or loopback HTTP. Tools cover typed/text/image/error results, state, progress, delay/cancellation events, catalog changes, oversized output and a side effect followed by connection loss. Tests observe PIDs and append events.

Gateway tests use real MCP clients and those fixtures. Test OneTool's validation, deadline/admission policy, namespaces, redaction, file limits and lifecycle wiring. Upstream behavior gets a fixture contract assertion, not a parallel library test suite. Pure YAML/disk/log rules have focused local tests.

The native `search`, `get_schema`, `execute` input schemas are pinned in `tests/fixtures/code_mode_tools.json`. Re-run the P1 proof before changing the FastMCP minor pin or this fixture. Do not regenerate the expectation to silence a contract failure.

For no-connect status proof, send the raw typed tools/call with public Client.session.send_request. SDK call_tool and call_tool_mcp both validate output schemas with a separate tools/list request after receiving the result. That discovery is a distinct operation.

Documentation Python/JSON examples run against alpha/beta. Config examples are parsed with explicit fixture environment values. Local links are checked without contacting public servers.

`just test-installed` builds the wheel, installs it into a fresh Python 3.12 environment in a temporary path with spaces, copies the tests there and runs `tests/installed`. The tests assert that `onetool.__file__` comes from that environment's site-packages. On macOS and Linux it then runs the cleanup probe, which checks EOF, SIGINT during blocked work, result-directory removal, owned PIDs and an unrelated process. Repeat the uv installer proof with no Python on PATH by hand.

Publication, main merge and a real browser OAuth login are separate owner actions.
