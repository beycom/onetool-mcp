# Benchmarks

On a real set-up of 12 servers with 205 tools, listing every tool cost Claude Code 157,819 input tokens. Through OneTool in code mode, the same servers cost 3,523. A client sends its tool list with every request, so that difference is paid again on every turn.

The other headline results:

- The first search on the real set-up took 3.17 s without the [fast-start cache](../learn/operations.md#fast-start) and 21 ms with it.
- A 1,000,000-byte result reaches the model as a 2,442-byte receipt.
- Eight agent sessions using the two fixture servers take 1,513 MiB when each starts its own servers, and 347 MiB on [one gateway](#one-gateway).

Every number in these docs comes from `scripts/bench.py`, which you can [run yourself](#run-it-yourself). The figures below were measured on 2026-12-03 on an Apple silicon Mac (macOS, arm64) with Python 3.13, OneTool 4.0.0rc1, FastMCP 4.2.6 and MCP 2.3.0. Times are medians of three starts, or of fifteen calls; memory is from one run. Times and memory that depend on how a client reaches the gateway were measured on the fixtures on 2026-12-12, with FastMCP 4.2.7: gateway start, connecting, calls, the 20 MiB result and the session memory.

## Before you quote a number

- The token counts were measured with Claude Code's own tool search off. With it on, Claude Code defers tools and the direct-listing cost drops; not every client can do that. See [what the client loads](#what-the-client-loads).
- OneTool's own listing has grown since the token table was measured; the latest fixture figure is in the note under it.
- The session memory rows are from the fixtures. The real set-up has not been measured on one gateway. See [one gateway](#one-gateway).
- One gateway does not always save memory. With one session in use it costs more than starting the servers directly.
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

The table is from the run above. Since then OneTool's listing has grown with its tools' descriptions. On 2026-12-05 the fixtures measured 3,570 tokens (7,933 bytes) before the built-in guidance was made to work without the `ot` skill, and 3,618 tokens (8,090 bytes) after: 48 tokens more, for capping peeks at unfamiliar data and the missing `io` module in `execute`'s description. On 2026-12-07, with the [`__ot` rule](../learn/ot-prefix.md) in `execute`'s description, they measured 3,814 tokens (8,835 bytes). Later that day, with Python receiving a wrapped result as its value and the sentence warning about the wrapper removed, they measured 3,794 tokens (8,761 bytes). The rule's two sentences are 319 of those bytes; the rest of the growth since 2026-12-05 came from other changes in between, which were not measured on their own. On 2026-12-12 the fixtures listed nine OneTool tools in 8,665 bytes; tokens were not measured again.

## Start-up and search

| Real set-up, code mode | Without the cache | With the cache |
| --- | --- | --- |
| First search | 3.17 s | 21 ms |

The first search must read every server's tool list. Without the [fast-start cache](../learn/operations.md#fast-start) that means starting all 12 servers; with it, no server starts until a tool is called.

| Fixtures, code mode | Time |
| --- | --- |
| `onetool serve`, from its start to a client's first tool list | 0.50 s |
| A new client on the running gateway, from connecting to its tool list | 4 ms |

An agent connects to a gateway that already runs, so it waits for the second row, not the first. In code mode the tool list never waits for a server, so most of a gateway's start is Python starting up. Both rows are medians of three starts, and four runs gave 496 to 504 ms and 4.2 to 4.8 ms.

## Calls and replies

| Measured | Result |
| --- | --- |
| One fixture call through `execute` | 3.7 to 4.9 ms |
| The same call listed and called directly | 2.8 to 3.2 ms |
| Ten chained fixture calls in one `execute` | 18.5 to 23.1 ms |
| A 1,000,000-byte result | A 2,442-byte receipt |
| `help` overview, real set-up | 2,140 bytes |
| `onetool_get_status`, real set-up | 5,847 bytes |
| One `search` reply, real set-up | 2,774 bytes |

Python adds about one millisecond to a call. The three call times are the range of four runs on 2026-12-12, each the median of 15 calls after 30 warm-up calls that are thrown away, because the first calls on a new gateway run up to twice as slow. Other work was running on the laptop: three of the four runs gave 18.5 to 18.8 ms for the ten chained calls, and one gave 23.1 ms. Each time includes the HTTP request from the client to the gateway. The saving comes from turns: ten chained calls cost the model one tool call and one answer, instead of ten round trips, each carrying a result back into its context.

## Memory

| Fixture, one 20 MiB result | Gateway peak memory |
| --- | --- |
| No large result | 107 MiB |
| From a stdio server | 1,334 MiB |
| From an HTTP server | 238 MiB |

The stdio cost comes from the MCP SDK's line reader; see [troubleshooting](../learn/troubleshooting.md#memory-stays-high-after-a-large-result).

## Launchers

Memory of the launcher processes that stay running as a server's parent, measured twice on 2026-12-04 on an Apple silicon Mac with five servers: four started with `npx -y`, one with `uvx`. After [installing them as commands](../learn/servers.md#installed-commands), each server was a direct child of OneTool and no launcher remained.

| Launcher | Memory per server |
| --- | --- |
| `npm exec` (from `npx`) | 77 to 95 MiB |
| `uvx` | 20 to 30 MiB |
| All five, per OneTool process | 354 to 391 MiB |

## One gateway

Total memory of everything the agents' MCP set-up runs: the servers and OneTool. The agents themselves are not counted. Measured on 2026-12-12 on an Apple silicon Mac with Python 3.13 and OneTool 4.0.0rc1, as medians of three runs, on the two fixture servers.

- **Direct.** Each agent session starts every local server itself.
- **Gateway.** One `onetool serve`, and each session connects to its URL as a client of its own.

Idle means the sessions are connected and nothing has been called. In use means every server is started and each session has called each server once.

| Sessions | Direct | Gateway |
| --- | --- | --- |
| Idle, 1 | 189 MiB | 109 MiB |
| Idle, 2 | 378 MiB | 109 MiB |
| Idle, 8 | 1,513 MiB | 109 MiB |
| In use, 1 | 189 MiB | 303 MiB |
| In use, 2 | 378 MiB | 309 MiB |
| In use, 8 | 1,513 MiB | 347 MiB |

Idle, the gateway costs the same for any number of sessions: a connected client is not a process, and no server starts until it is used. In use, each fixture server is about 94 MiB and starts once for everyone. The gateway itself grows from 114 MiB with one session to 158 MiB with eight, about 6 MiB for each session's Python.

With one session in use, the gateway costs 114 MiB more than starting the servers directly. It pays off from the second session.

These servers are on `share: gateway`, the default. A server on `share: client`, such as a browser, still runs once per client. It saves memory only as a [started HTTP server](../learn/servers.md#a-local-http-server-onetool-starts), where one process serves every client.

The real set-up was measured on 2026-12-04 with each session starting its own servers: 432 MiB a session idle, and 2,928 MiB in use with one page open in each of three browsers. Browsers are about 2.5 GiB of that. It has not been measured on one gateway.

## Run it yourself

```sh
just benchmark                                         # the fixtures: no network, no secrets
just benchmark --config .onetool/onetool.yaml          # your own servers
just benchmark --config .onetool/onetool.yaml --tokens # adds Claude Code token counts
just benchmark --memory                                # adds the 20 MiB memory probe
just benchmark --memory --sessions 1,2,8               # direct servers and one gateway, per session
```

The script starts your servers, lists their tools and runs searches; it calls no server tool unless `--calls` names one. Only counts, sizes and times are printed and saved, to `build/bench/`.

With `--config`, the script copies your config into a temporary folder in each form and leaves the original alone. The copies keep their `${NAME}` references, and the gateway reads your secrets file where it is.

| Option | Does |
| --- | --- |
| `--query` | Sets the search |
| `--runs` | Sets the number of starts, and the repeats with `--sessions` |
| `--tokens` | Runs three short `claude -p` requests on Haiku, which uses a little of your model allowance |
| `--memory` | Adds the 20 MiB memory probe; needs about 1.5 GB free |
| `--sessions` | Starts your local servers once per session, then once behind one gateway |
| `--project N` | Projects the totals to N sessions |
| `--calls FILE` | Names one call per server to make in use |
| `--share NAME=SCOPE`, `--http NAME` | Try other sharing |

Measure few sessions and project the rest: memory grows by the same amount per session.
