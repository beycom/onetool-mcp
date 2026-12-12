---
hide:
  - navigation
  - toc
---

<h1 class="sr-only">OneTool</h1>

<div class="hero">
<div class="hero__logo" role="img" aria-label="OneTool logo"></div>
<p class="hero__title">OneTool</p>
<p class="hero__tagline">One MCP server in front of all your others.<br>Your agent sees a few small tools instead of hundreds, and does multi-step work in a single Python call.</p>
<div class="hero__buttons">
<a href="learn/quickstart/" class="btn btn--primary">Start the quickstart</a>
<a href="https://github.com/beycom/onetool-mcp" class="btn btn--secondary">View on GitHub</a>
</div>
</div>

!!! tip "4.0.0rc1 is a local release candidate"
    It is not published yet. The [quickstart](learn/quickstart.md) builds it from the checkout.

## The problem

Every MCP server you connect sends its tool definitions with every request your agent makes, whether it uses them or not. On a set-up of 12 servers with 205 tools, loading them all up front cost Claude Code **157,819 input tokens** before you typed a word.

Behind OneTool in code mode, the same servers cost **3,523**, about 45 times fewer. [:octicons-arrow-right-24: See the measurements](results/benchmarks.md)

## How it works

The agent asks `search` for a tool, then writes Python that calls it. This is a real call against GitHub's MCP server:

```py
import asyncio

repos = [("PrefectHQ", "fastmcp"), ("modelcontextprotocol", "python-sdk"), ("astral-sh", "uv")]
releases = await asyncio.gather(*[github.get_latest_release(owner=o, repo=r) for o, r in repos])
return {repo: release["tag_name"] for (_, repo), release in zip(repos, releases)}
```

Three calls ran at once. The 23,812 bytes of release data they returned stayed inside the execution, and the agent got back 62 bytes:

```text
{"fastmcp": "v4.2.6", "python-sdk": "v2.3.0", "uv": "0.13.12"}
```

Loops, joins and filters happen next to the data, and only the answer reaches the model.

## Features

<div class="bento" markdown>

<div class="card span-2" markdown>

### :material-chart-line: 45 times fewer tokens

OneTool lists only its own tools, [nine of them in under 9 KB](results/benchmarks.md#what-the-client-loads), however many servers sit behind it. Their tools stay out of the context until the model searches for one.

[:octicons-arrow-right-24: Benchmarks](results/benchmarks.md)

</div>

<div class="card" markdown>

### :material-code-braces: Code, not tool calls

Chain, loop, gather and filter in one `execute`. Ten calls cost the model one turn.

[:octicons-arrow-right-24: Write Python](learn/python.md)

</div>

<div class="card" markdown>

### :material-magnify: Search returns the call

Each hit carries the exact line to write, its arguments and what it returns, so the model copies a working call instead of reading a schema.

</div>

<div class="card span-2" markdown>

### :material-file-cog: Your servers, one YAML file

Local servers over stdio and hosted servers over HTTP, each a named entry. `onetool check-config` validates every reference without starting anything.

[:octicons-arrow-right-24: Add servers](learn/servers.md)

</div>

<div class="card span-2" markdown>

### :material-tune: Control what the model sees

Allow only the tools a task needs, rename awkward ones and rewrite misleading descriptions. Proxy mode lists chosen tools for direct calls, so images arrive as images.

[:octicons-arrow-right-24: Code mode or proxy mode](learn/servers.md#code-mode-or-proxy-mode)

</div>

<div class="card" markdown>

### :material-memory: A Python session

Variables survive between calls, so the agent fetches once and keeps working.

</div>

<div class="card" markdown>

### :material-database: Large results on disk

A 1 MB result comes back as a 2,442-byte receipt with a handle to grep, slice or query.

</div>

<div class="card span-2" markdown>

### :material-rocket-launch: Fast start

A small cache of each server's tool list answers searches without starting servers. The first search on 12 servers fell from 3.17 s to 21 ms.

[:octicons-arrow-right-24: Fast start](learn/operations.md#fast-start)

</div>

<div class="card span-2" markdown>

### :material-console: Run it from the conversation

Status, enable, disable, restart and reload without editing the config. Usage counts suggest which tools to list directly and which to drop.

[:octicons-arrow-right-24: Run OneTool](learn/operations.md)

</div>

<div class="card" markdown>

### :material-lock: Encrypted secrets

Values are age-encrypted, keyed from your system keyring, and masked in logs and errors.

[:octicons-arrow-right-24: Security](learn/security.md)

</div>

<div class="card" markdown>

### :material-shield-check: Never replays a call

A call that timed out or lost its connection is reported as unknown, never retried.

</div>

<div class="card span-4" markdown>

### :material-console-line: Direct it with `__ot`

Type `__ot` and the code or the tools to use. The agent runs it in one `execute`, with no tool search.

[:octicons-arrow-right-24: The `__ot` prefix](learn/ot-prefix.md)

</div>

<div class="card span-4" markdown>

### :material-share-variant: One gateway for every agent

One gateway runs on your computer and every agent connects to its URL, as to any remote MCP server. Servers start once rather than once per agent, and browser servers still give each agent its own session.

[:octicons-arrow-right-24: Run OneTool](learn/operations.md#one-gateway-for-every-client)

</div>

<div class="card span-4" markdown>

### :material-check-circle: Tested docs

Every Python, JSON and YAML example in these docs runs in the test suite against fixture servers, and every number comes from `just benchmark`, which you can run on your own config.

</div>

</div>

## Get started

4.0.0rc1 builds from the checkout on macOS; the quickstart shows how. Then write a config, start the gateway, connect your agents and install the `ot` skill:

```sh
onetool init                 # write .onetool/onetool.yaml
onetool start                # run the gateway in the background
onetool connect              # print the URL and header to give each agent
npx skills add beycom/onetool-mcp --skill ot
```

[:octicons-arrow-right-24: Quickstart](learn/quickstart.md)

## Free and open source

OneTool is GPL-3.0 software, built in the open on [GitHub](https://github.com/beycom/onetool-mcp). Read the source, open an issue when something breaks, or see what comes next on the [roadmap](about/roadmap.md). The [changelog](about/changelog.md) lists what each release contains.
