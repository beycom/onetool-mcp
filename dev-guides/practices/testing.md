# Testing

A test protects one contract OneTool owns, and its tier decides where that proof runs. Run the cheapest proof that can fail for the change, then stop.

This holds for every verification: tests, POCs, benchmarks and smoke runs. Before running one, ask what result it could show that a smaller run could not, and choose the quickest run that still answers the question. More sessions, repeats, platforms or larger inputs earn their cost only when they can expose something the smaller run cannot.

Install locked dependencies, then use the project recipes:

```sh
just install-locked
just test-quick                      # about 10 s: no gateway or MCP client
just test tests/test_session.py      # one file, in parallel
just test                            # everything, in parallel, about 60 s
just check                           # lint, types and every test
```

`just test` runs pytest with xdist (`-n auto`); pass any pytest selection after it, such as a file, `-k` or a node id. Async tests start a real gateway and MCP client, and `tests/conftest.py` marks them `mcp`; `just test-quick` runs only the rest. Keep inputs fixed while a run is going: tests start `python -m onetool` from the source tree, so an edit during a run changes later tests.

## Approval

Default to the focused tests the change can reach. Ask the user, and wait for an explicit yes, before any of these:

- building or testing the self-contained executable (`just package`, `just test-package`);
- the installed-artifact tests (`just test-installed`);
- both protocol eras (`just test-eras`);
- the skill evaluation (`just skill-eval`), which spends model usage;
- the Linux workflow, or any other platform;
- timing, memory or leak measurements, including `just benchmark`.

A request to fix, implement, review, verify or continue does not approve any of these. An earlier approval for the same scope stays valid. Before asking, give the commands, the scope, the expected time and the risk that focused tests cannot settle. If a run overruns its estimate, stop at a safe point and report before extending it.

| Work | Run | Stop when |
| --- | --- | --- |
| Docs or skill text only | `just test tests/test_docs.py tests/test_skill.py tests/test_guidance.py`, then `just docs-build` | Examples run, links resolve and the site builds |
| Fix | The new regression test and the owning test file | The regression and the file pass |
| Feature or behaviour change | The owning test file of each changed module, from the [project map](../agents/project-map.md), then `just test-quick` | Acceptance and affected contracts pass |
| End of a batch | `just check`, once, on the final tree | The gate passes |
| Release | The release-only proofs below, with approval | The [release](../project/release.md) gates pass |

Rerun only what failed after a fix, then the owning file. A large diff is not a reason for a broader run; widen the selection to the modules a shared change reaches.

## Choose the harness

Use the cheapest harness that can observe the contract. Each later row costs more and proves something the earlier rows cannot.

| Harness | Proves | Use it for |
| --- | --- | --- |
| Plain pytest, no gateway (`just test-quick`) | Rules decided without MCP | Config and YAML validation, includes, names, secret files, CLI parsing, log and disk rules, docs links |
| Real MCP client in process to the gateway `onetool serve` builds (`local()` in `tests/support.py`), with the fixture servers | What a client sees, without the gateway process | Search, help, naming, descriptions, preflight and Python calls; about 1 s cheaper per gateway. Start-up, exit, signals, stderr, the process environment and shutdown errors need the served gateway |
| Real MCP client over HTTP to `onetool serve` on a free port (`served()` and `connected()` in `tests/support.py`), with the fixture servers | What a client sees | Listing, calls, errors, deadlines, cancellation, admission, lifecycle, reload and restart, redaction in responses |
| The same, with the fixture server on loopback HTTP | Transport-specific behaviour | Headers, auth and HTTP transport only |
| Installed wheel (`just test-installed`) | The package outside the checkout | Packaging data, the entry point, signals and cleanup, the installer; release only |
| Self-contained executable (`just package`, `just test-package`) | The frozen build | Bundled worker and data; release only |
| Real agent sessions (`just skill-eval`) | That the skill and tool text steer an agent | A material change to the skill, tool descriptions or error messages; on request |
| Real third-party servers and browser OAuth login | Nothing automated | Owner actions, never tests |

Develop, test, evaluate and run POCs against the Python package. A change to tool behaviour never needs the executable, the installed wheel or another platform to be proven.

Give POCs and smoke runs a config under `planning/tmp/`, or a temporary folder, never one in `examples/` or the checkout. OneTool writes a `runtime/<config>/` folder (cache, results, usage and the gateway's token) beside the config it runs.

## Write fast, focused tests

- Before adding a test, name the wrong result it must catch, the closest existing test and the cheapest harness that sees it. Extend an existing test when it owns the contract. A regression test fails on the old behaviour.
- Test one happy path plus the boundaries that define supported behaviour. No branch-by-branch coverage and no coverage targets.
- Start one gateway per contract. Make several assertions on one connection when start-up is not what is tested, and parametrize only when each case needs its own process.
- Never sit out a real deadline. Use the shortest value config allows. When a fixed product deadline forces a long wait, raise it as a finding instead of sleeping through it.
- Wait for an observable event with a bounded poll. Never fixed sleeps, and never an immediate assertion on a side effect that lands asynchronously.
- Keep tests deterministic and offline: no public network, wall clock, developer-local state or `example.com`. Files go under `tmp_path`.
- Assert through public surfaces: MCP responses, CLI output and exit codes, files OneTool writes. Never private helpers or whole-output snapshots, except the pinned fixtures below.
- Test what OneTool owns. Upstream behaviour gets one fixture contract assertion, not a parallel library suite.
- Each dimension a test repeats over, such as protocol era, transport or platform, must expose a failure that differs along it.
- Delete a test with its contract. A test that restates the implementation costs time and protects nothing. When removing or merging tests, name the surviving proof in the commit.
- Do not skip, retry or lengthen a timeout to hide a flaky test. Fix the race or report it.

## Fixtures and pinned contracts

`tests/fixtures/fixture_server.py` is the same module used in the private POCs. It serves stdio or loopback HTTP. Tools cover typed/text/image/error results, state, progress, delay/cancellation events, catalog changes, oversized output and a side effect followed by connection loss. Tests observe PIDs and append events.

The tool list a client sees in code mode is pinned in `tests/fixtures/tools_list_code_mode.json`, and the CodeMode tools' input schemas in `tests/fixtures/code_mode_tools.json`. Re-run the P1 proof before changing the FastMCP minor pin. Edit a pinned fixture by hand only for an approved contract change. Never regenerate it to silence a contract failure.

For no-connect status proof, send the raw typed tools/call with public Client.session.send_request. SDK call_tool and call_tool_mcp both validate output schemas with a separate tools/list request after receiving the result. That discovery is a distinct operation.

Documentation Python/JSON examples run against alpha/beta. Config examples are parsed with explicit fixture environment values. Local links are checked without contacting public servers.

The public skill lives in `skills/ot`. `SKILL.md` is hand-written; its Python and JSON examples run against alpha/beta in `tests/test_docs.py`. `reference.md` is generated from the code by `just skill-build` (tools and arguments, the Python subset, result and server actions, failure categories, limits), and `tests/test_skill.py` fails when it is stale. The tables it reads are single-source constants: `UNSUPPORTED`, `MODULES` and `PROBED` in `src/onetool/sandbox.py`, `ACTIONS` in `results.py`, `SERVER_ACTIONS` in `operations.py` and `NEXT_ACTIONS` in `diagnostics.py`.

## Opt-in and release proofs

These run only with approval, as above.

- **Protocol eras.** Every real-client test takes its MCP protocol era from `ONETOOL_TEST_MODE` (`MODE` in `tests/support.py`): `auto`, the default, negotiates 2026-07-28; `legacy` pins the 2025-11-25 handshake. `just test-eras` runs both; use it when changing the handshake, transports or behaviour that differs by era, and at release. Behaviour that differs by era is asserted, or marked as a strict expected failure that names the upstream defect.
- **Skill evaluation.** `just skill-eval` runs real Claude Code sessions, with and without the skill, against a gateway in front of the fixture servers in `tests/skill_eval`, and grades each trace: correct answer, number of OneTool calls, failed executes, size of the largest tool result, and whether local work stayed local. It needs a logged-in `claude` CLI. Results go to `build/skill-eval/latest` in the layout the skill-creator review page reads. Runs vary, so read the traces before trusting a one-check difference.
- **Installed wheel.** `just test-installed` builds the wheel, installs it into a fresh Python 3.12 environment in a temporary path with spaces, copies the tests there and runs `tests/installed`. The tests assert that `onetool.__file__` comes from that environment's site-packages. On macOS and Linux it then runs the cleanup probe, which checks EOF, SIGINT during blocked work, result-directory removal, owned PIDs and an unrelated process. Repeat the uv installer proof with no Python on PATH by hand.
- **Benchmarks.** `just benchmark` (`scripts/bench.py`) measures what the docs quote: listing size, start-up, search, call overhead and receipt size, on the fixtures or on `--config PATH`, with every server in code mode against every tool listed in full. `--tokens` adds Claude Code input tokens through `claude -p` on Haiku, which spends model usage; `--memory` adds peak gateway memory for a 20 MiB result from a stdio and an HTTP upstream server. A `--config` run copies the config to a temporary folder, reads the secrets file in place and saves only numbers to `build/bench/`. Results go into [benchmarks](../../docs/results/benchmarks.md). For example, memory per session is linear, so `--sessions 1,2 --project 8` replaces measuring 8 sessions.
- **Executable.** `just package` and `just test-package` build and test the self-contained executable, for packaging changes and release only.
- **Platforms.** 4.0 targets macOS only, so tests run on macOS, including release testing, and nothing runs on push. Windows and Linux come after 4.0 ([roadmap](../../docs/about/roadmap.md)). `.github/workflows/check.yml` is a manual Linux run of `just check` and `just build`, kept for that later work; it is not a 4.0 gate. Tests never signal a process to probe it (`os.kill` terminates on Windows); use `gone(pid)` from `tests/support.py`. Mode-bit assertions are POSIX-only.

Publication, main merge and a real browser OAuth login are separate owner actions.
