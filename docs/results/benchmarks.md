# Benchmarks

On a real set-up of 12 servers with 205 tools, listing every tool cost Claude Code 157,819 input tokens. Through OneTool in code mode, the same servers cost 3,523. A client sends its tool list with every request, so that difference is paid again on every turn.

The other headline results:

- The first search on the real set-up took 3.17 s without the [fast-start cache](../learn/operations.md#fast-start) and 21 ms with it.
- A 1,000,000-byte result reaches the model as a 2,438-byte receipt.
- Eight idle agent sessions on the real servers would use 3,449 MiB if each started its own servers, and 956 MiB on one shared gateway (projected from one and two sessions).

Every number in these docs comes from `scripts/bench.py`, which you can [run yourself](#run-it-yourself). The figures below were measured on 2026-12-03 on an Apple silicon Mac (macOS, arm64) with Python 3.13, OneTool 4.0.0rc1, FastMCP 4.2.6 and MCP 2.3.0. Times are medians of three starts, or of fifteen calls; memory is from one run.

## Before you quote a number

- The token counts were measured with Claude Code's own tool search off. With it on, Claude Code defers tools and the direct-listing cost drops; not every client can do that. See [what the client loads](#what-the-client-loads).
- OneTool's own listing has grown since the token table was measured; the latest fixture figure is in the note under it.
- The 8-session memory rows are projected from 1- and 2-session runs. See [shared gateway](#shared-gateway).
- Sharing does not always save memory. With one session it costs more than starting the servers directly. See [fixtures](#fixtures).
- Every figure was measured on an Apple silicon Mac. 4.0 targets macOS only; see the [roadmap](../about/roadmap.md).

## Two set-ups

- **Fixtures.** The two test servers in this checkout, 50 tools between them. No network or credentials.
- **Real.** 12 servers with 205 tools: browser automation, documentation search, web search, GitHub, Confluence, Notion, PlanetScale and Cloudflare. Five run locally over stdio and seven are hosted.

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

The table is from the run above. Since then OneTool's listing has grown with its tools' descriptions. On 2026-12-05 the fixtures measured 3,570 tokens (7,933 bytes) before the built-in guidance was made to work without the `ot` skill, and 3,618 tokens (8,090 bytes) after: 48 tokens more, for capping peeks at unfamiliar data and the missing `io` module in `execute`'s description. On 2026-12-07, with the [`__ot` rule](../learn/ot-prefix.md) in `execute`'s description, they measured 3,814 tokens (8,835 bytes). Later that day, with Python receiving a wrapped result as its value and the sentence warning about the wrapper removed, they measured 3,794 tokens (8,761 bytes). The rule's two sentences are 319 of those bytes; the rest of the growth since 2026-12-05 came from other changes in between, which were not measured on their own. On 2026-12-12 the fixtures listed nine OneTool tools in 8,667 bytes; tokens were not measured again.

## Start-up and search

| Real set-up, code mode | Without the cache | With the cache |
| --- | --- | --- |
| Start to the client's tool list | 0.67 s | 0.64 s |
| First search | 3.17 s | 21 ms |

In code mode the client's tool list never waits for a server, so a start costs about the same either way; most of it is Python starting up. The first search must read every server's tool list. Without the [fast-start cache](../learn/operations.md#fast-start) that means starting all 12 servers; with it, no server starts until a tool is called.

## Calls and replies

| Measured | Result |
| --- | --- |
| One fixture call through `execute` | 3.5 ms |
| The same call listed and called directly | 2.5 ms |
| Ten chained fixture calls in one `execute` | 19.6 ms |
| A 1,000,000-byte result | A 2,438-byte receipt |
| `help` overview, real set-up | 2,140 bytes |
| `onetool_get_status`, real set-up | 5,847 bytes |
| One `search` reply, real set-up | 2,774 bytes |

Python adds about a millisecond to a call. The three call times were measured again on 2026-12-12, as medians of 25 calls after 30 warm-up calls that are thrown away: the first calls on a new gateway run up to twice as slow, and the earlier figures (4.1 ms, 3.1 ms and 23.3 ms) included them. The saving comes from turns: ten chained calls cost the model one tool call and one answer, instead of ten round trips, each carrying a result back into its context.

## Memory

| Fixture, one 20 MiB result | Gateway peak memory |
| --- | --- |
| No large result | 105 MiB |
| Over stdio | 1,330 MiB |
| Over HTTP | 237 MiB |

The stdio cost comes from the MCP SDK's line reader; see [troubleshooting](../learn/troubleshooting.md#memory-stays-high-after-a-large-result).

## Launchers

Memory of the launcher processes that stay running as a server's parent, measured twice on 2026-12-04 on an Apple silicon Mac with five servers: four started with `npx -y`, one with `uvx`. After [installing them as commands](../learn/servers.md#installed-commands), each server was a direct child of OneTool and no launcher remained.

| Launcher | Memory per server |
| --- | --- |
| `npm exec` (from `npx`) | 77 to 95 MiB |
| `uvx` | 20 to 30 MiB |
| All five, per OneTool process | 354 to 391 MiB |

## Shared gateway

Total memory of everything the agents' MCP setup runs: servers, their browsers and OneTool. The agents themselves are not counted. Measured on 2026-12-04 on an Apple silicon Mac (macOS 26.6, 36 GiB) with Python 3.13 and OneTool 4.0.0rc1, as medians of three runs.

- **Direct.** Each agent session starts every local server itself.
- **Private.** One `onetool serve` per session, with `shared.enabled: false`.
- **Shared.** The default: one shared gateway, and one `onetool serve` per session that attaches to it.

Idle means the sessions are connected and nothing has been called. In use means every local server is started and each browser has opened one page per session. The 8-session rows are projected from the 1- and 2-session runs: memory grows by the same amount per session, and on the fixtures the projection is within 0.4 % of a measured 8-session run.

Sharing saves memory for servers on `share: gateway`, the default, and for browsers behind a [started HTTP server](../learn/servers.md#a-local-http-server-onetool-starts) with `share: client`. Idle, OneTool saves memory with or without sharing, because it starts no server until it is used. Each attached session costs 106 MiB, about the same as a private gateway.

### Real servers

The config as written, with the defaults: Brave Search and Confluence on `share: gateway`, and the three [browser servers](../learn/servers.md#browser-servers) on `share: client`, Playwright as a started HTTP server, so one browser process serves every session. Chrome DevTools and agent-browser have no HTTP form and run per session. Servers: Playwright MCP 0.0.86, chrome-devtools-mcp 1.15.0, agent-browser 0.45.0, Brave Search MCP 2.2.0 and mcp-atlassian 0.24.8, with Chrome 158. Hosted servers use no local memory and are not counted.

| Sessions | Direct | Private | Shared | Shared saves |
| --- | --- | --- | --- | --- |
| Idle, 1 | 432 MiB | 108 MiB | 214 MiB | 218 MiB |
| Idle, 2 | 863 MiB | 217 MiB | 320 MiB | 543 MiB |
| Idle, 8 (projected) | 3,449 MiB | 871 MiB | 956 MiB | 2,493 MiB |
| In use, 1 | 2,928 MiB | 2,830 MiB | 2,940 MiB | −12 MiB |
| In use, 2 | 5,852 MiB | 5,661 MiB | 5,213 MiB | 639 MiB |
| In use, 8 (projected) | 23,396 MiB | 22,647 MiB | 18,851 MiB | 4,545 MiB |

Browsers are most of it: about 2.5 GiB per session in use. Sharing Playwright's browser saves about 420 MiB per session.

### Fixtures

The two fixture servers, reproducible with no network or secrets. In use, each fixture server is about 94 MiB.

| Sessions | Direct | Private | Shared |
| --- | --- | --- | --- |
| Idle, 1 | 188 MiB | 108 MiB | 214 MiB |
| Idle, 8 (projected) | 1,511 MiB | 864 MiB | 949 MiB |
| In use, 1 | 188 MiB | 300 MiB | 407 MiB |
| In use, 2 | 377 MiB | 602 MiB | 519 MiB |
| In use, 8 (projected) | 1,511 MiB | 2,414 MiB | 1,191 MiB |

With one session, sharing costs about 220 MiB more than starting the servers directly: the gateway and the attach process. With the default `share: gateway` it pays off from about four sessions.

## Run it yourself

```sh
just benchmark                                         # the fixtures: no network, no secrets
just benchmark --config .onetool/onetool.yaml          # your own servers
just benchmark --config .onetool/onetool.yaml --tokens # adds Claude Code token counts
just benchmark --memory                                # adds the 20 MiB memory probe
just benchmark --memory --sessions 1,2 --project 8     # direct, private and shared, per session
```

The script starts your servers, lists their tools and runs searches; it calls no server tool unless `--calls` names one. Only counts, sizes and times are printed and saved, to `build/bench/`.

With `--config`, the script copies your config into a temporary folder in each form and leaves the original alone. The copies keep their `${NAME}` references, and the gateway reads your secrets file where it is.

| Option | Does |
| --- | --- |
| `--query` | Sets the search |
| `--runs` | Sets the number of starts, and the repeats with `--sessions` |
| `--tokens` | Runs three short `claude -p` requests on Haiku, which uses a little of your model allowance |
| `--memory` | Adds the 20 MiB memory probe; needs about 1.5 GB free |
| `--sessions` | Starts your local servers once per session in each set-up |
| `--project N` | Projects the totals to N sessions |
| `--calls FILE` | Names one call per server to make in use |
| `--share NAME=SCOPE`, `--http NAME` | Try other sharing |

Measure few sessions and project the rest: memory grows by the same amount per session.
