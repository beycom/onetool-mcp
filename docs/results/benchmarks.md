# Benchmarks

Every number in these docs comes from `scripts/bench.py`, which you can run yourself. The figures below were measured on 2026-12-03 on an Apple silicon Mac (macOS, arm64) with Python 3.13, OneTool 4.0.0rc1, FastMCP 4.2.6 and MCP 2.3.0. Times are medians of three starts, or of fifteen calls; memory is from one run.

## Two set-ups

- **Fixtures**: the two test servers in this checkout, 50 tools between them. No network or credentials.
- **Real**: 12 servers with 205 tools: browser automation, documentation search, web search, GitHub, Confluence, Notion, PlanetScale and Cloudflare. Five run locally over stdio and seven are hosted.

Each set-up was run with every server in code mode, and compared with every tool listed in full, which is what a client loads when it connects each server directly.

## What the client loads

| | Fixtures | Real |
| --- | --- | --- |
| Tools listed directly | 58 | 213 |
| Their size | 24,420 bytes | 625,567 bytes |
| Input tokens they add in Claude Code | 8,126 | 157,819 |
| Tools listed by OneTool | 8 | 8 |
| Their size | 7,055 bytes | 7,060 bytes |
| Input tokens they add in Claude Code | 3,235 | 3,523 |

The tool counts include OneTool's own eight tools. Token counts are the input tokens of a one-line `claude -p` request on Haiku, with OneTool connected, minus the same request with no MCP servers. They include OneTool's instructions, which list each server on one line, so they grow a little with the number of servers. Tool search was turned off (`ENABLE_TOOL_SEARCH=false`) so that every tool loads up front. Claude Code can instead defer tools behind its own tool search, which lowers the direct-listing cost; not every client can.

## Start-up and search

| Real set-up, code mode | Without the cache | With the cache |
| --- | --- | --- |
| Start to the client's tool list | 0.67 s | 0.64 s |
| First search | 3.17 s | 21 ms |

In code mode the client's tool list never waits for a server, so a start costs about the same either way; most of it is Python starting up. The first search must read every server's tool list. Without the [fast-start cache](../learn/operations.md#fast-start) that means starting all 12 servers; with it, no server starts until a tool is called.

## Calls and replies

| Measured | Result |
| --- | --- |
| One fixture call through `execute` | 4.1 ms |
| The same call listed and called directly | 3.1 ms |
| Ten chained fixture calls in one `execute` | 23.3 ms |
| A 1,000,000-byte result | A 2,438-byte receipt |
| `help` overview, real set-up | 2,140 bytes |
| `onetool_status`, real set-up | 5,847 bytes |
| One `search` reply, real set-up | 2,774 bytes |

Python adds about a millisecond to a call. The saving comes from turns: ten chained calls cost the model one tool call and one answer, instead of ten round trips, each carrying a result back into its context.

## Memory

| Fixture, one 20 MiB result | Gateway peak memory |
| --- | --- |
| No large result | 105 MiB |
| Over stdio | 1,330 MiB |
| Over HTTP | 237 MiB |

The stdio cost comes from the MCP SDK's line reader; see [troubleshooting](../learn/troubleshooting.md#memory-stays-high-after-a-large-result).

## Shared gateway

Total memory of everything the agents' MCP setup runs: servers, their browsers and OneTool. The agents themselves are not counted. Measured on 2026-12-04 on an Apple silicon Mac (macOS 26.6, 36 GiB) with Python 3.13 and OneTool 4.0.0rc1, as medians of three runs.

- **Direct**: each agent session starts every local server itself.
- **Private**: one `onetool serve` per session.
- **Shared**: one `onetool serve --shared` and one `onetool serve --attach` per session.

**Idle** means the sessions are connected and nothing has been called. **In use** means every local server is started and each browser has opened one page per session. The 8-session rows are projected from the 1- and 2-session runs: memory grows by the same amount per session, and on the fixtures the projection is within 0.4 % of a measured 8-session run.

Sharing saves memory only for servers marked `share: gateway` and for browsers behind a [started HTTP server](../learn/servers.md) with `share: client`. Every stdio server defaults to `share: client`, one per session, so a config that leaves the defaults saves nothing in use. Idle, OneTool saves memory with or without sharing, because it starts no server until it is used. Each attached session costs 106 MiB, about the same as a private gateway.

### Real servers, recommended sharing

Brave Search and Confluence on `share: gateway`; Playwright as a started HTTP server, so one browser process serves every session. Chrome DevTools and agent-browser have no HTTP form and run per session. Servers: Playwright MCP 0.0.86, chrome-devtools-mcp 1.15.0, agent-browser 0.45.0, Brave Search MCP 2.2.0 and mcp-atlassian 0.24.8, with Chrome 158. Hosted servers use no local memory and are not counted.

| Sessions | Direct | Private | Shared | Shared saves |
| --- | --- | --- | --- | --- |
| Idle, 1 | 432 MiB | 108 MiB | 214 MiB | 218 MiB |
| Idle, 2 | 866 MiB | 217 MiB | 319 MiB | 547 MiB |
| Idle, 8 (projected) | 3,470 MiB | 871 MiB | 949 MiB | 2,521 MiB |
| In use, 1 | 2,927 MiB | 2,828 MiB | 2,942 MiB | −15 MiB |
| In use, 2 | 5,860 MiB | 5,670 MiB | 5,220 MiB | 640 MiB |
| In use, 8 (projected) | 23,458 MiB | 22,722 MiB | 18,888 MiB | 4,570 MiB |

Browsers are most of it: about 2.5 GiB per session in use. Sharing Playwright's browser saves about 420 MiB per session.

### The same servers as configured

Every local server on stdio with the default `share: client`.

| Sessions | Direct | Private | Shared | Shared saves |
| --- | --- | --- | --- | --- |
| Idle, 8 (projected) | 3,431 MiB | 871 MiB | 949 MiB | 2,482 MiB |
| In use, 1 | 2,933 MiB | 2,826 MiB | 2,927 MiB | 6 MiB |
| In use, 2 | 5,852 MiB | 5,655 MiB | 5,745 MiB | 107 MiB |
| In use, 8 (projected) | 23,366 MiB | 22,629 MiB | 22,653 MiB | 713 MiB |

### Fixtures

The two fixture servers, reproducible with no network or secrets. In use, each fixture server is about 94 MiB.

| Sessions | Direct | Private | Shared, as configured | Shared, both on `share: gateway` |
| --- | --- | --- | --- | --- |
| Idle, 1 | 188 MiB | 108 MiB | 213 MiB | 214 MiB |
| Idle, 8 (projected) | 1,511 MiB | 864 MiB | 955 MiB | 949 MiB |
| In use, 1 | 188 MiB | 300 MiB | 407 MiB | 407 MiB |
| In use, 2 | 377 MiB | 602 MiB | 707 MiB | 519 MiB |
| In use, 8 (projected) | 1,511 MiB | 2,414 MiB | 2,507 MiB | 1,191 MiB |

With one session, sharing costs about 220 MiB more than starting the servers directly: the gateway and the attach process. With servers on `share: gateway` it pays off from about four sessions.

## Run it yourself

```sh
just bench                                         # the fixtures: no network, no secrets
just bench --config .onetool/onetool.yaml          # your own servers
just bench --config .onetool/onetool.yaml --tokens # adds Claude Code token counts
just bench --memory                                # adds the 20 MiB memory probe
just bench --memory --sessions 1,2 --project 8     # direct, private and shared, per session
```

With `--config`, the script copies your config into a temporary folder in each form and leaves the original alone. The copies keep their `${NAME}` references, and the gateway reads your secrets file where it is. Only counts, sizes and times are printed and saved, to `build/bench/`. It starts your servers, lists their tools and runs searches; it calls no server tool unless `--calls` names one. `--query` sets the search, `--runs` the number of starts. `--tokens` runs three short `claude -p` requests on Haiku, which uses a little of your model allowance; `--memory` needs about 1.5 GB free. `--sessions` starts your local servers once per session in each set-up; `--calls FILE` names one call per server to make in use, `--share NAME=SCOPE` and `--http NAME` try other sharing, and `--runs` sets the repeats. Measure few sessions and project the rest: memory grows by the same amount per session.
