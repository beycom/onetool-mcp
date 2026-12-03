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

## Run it yourself

```sh
just bench                                         # the fixtures: no network, no secrets
just bench --config .onetool/onetool.yaml          # your own servers
just bench --config .onetool/onetool.yaml --tokens # adds Claude Code token counts
just bench --memory                                # adds the 20 MiB memory probe
```

With `--config`, the script copies your config into a temporary folder in each form and leaves the original alone. The copies keep their `${NAME}` references, and the gateway reads your secrets file where it is. Only counts, sizes and times are printed and saved, to `build/bench/`. It starts your servers, lists their tools and runs searches; it calls no server tool. `--query` sets the search, `--runs` the number of starts. `--tokens` runs three short `claude -p` requests on Haiku, which uses a little of your model allowance; `--memory` needs about 1.5 GB free.
