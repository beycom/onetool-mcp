# OneTool

OneTool is one MCP server that stands in front of all your others. Your agent sees a few small tools instead of hundreds, and it does multi-step work in a single Python call.

Every MCP server you connect adds its tool definitions to every request your agent makes. On a set-up of 12 servers with 205 tools, loading them all up front cost Claude Code 157,819 input tokens before you typed a word. Behind OneTool in code mode, the same servers cost 3,523, about 45 times fewer. [Benchmarks](docs/results/benchmarks.md) has the method and the rest of the numbers.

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

That is the whole idea. Loops, joins and filters happen next to the data, and only the answer reaches the model.

## What you get

- **One YAML file.** Each upstream server is a named entry, local (stdio) or hosted (HTTP), with its credentials kept in an encrypted secrets file.
- **Search that hands over the call.** Each hit carries the exact line to write, its required arguments and what it returns.
- **A Python session.** Variables survive between calls, so the agent fetches once and keeps working on the data.
- **Large results on disk.** A result over the inline cap comes back as a short receipt with a handle and a file path.
- **Control over what the model sees.** Hide tools, rename them, rewrite their descriptions, or list a few directly with [proxy mode](docs/learn/servers.md#code-mode-or-proxy-mode).
- **One gateway for every agent.** One gateway runs on your computer and every agent connects to its URL, as to any remote MCP server. Servers start once rather than once per agent, and browser servers can still give each agent its own session.
- **Safe by default.** Python reaches only the configured tools, credentials are masked in logs and errors, and a call whose outcome is unknown is never replayed.

## Get started

OneTool 4.0.0rc1 is a local release candidate. It is not published yet, so you build it from this checkout. The [quickstart](docs/learn/quickstart.md) takes you from install to a first answer in six steps:

```sh
onetool init                 # write .onetool/onetool.yaml
onetool start                # run the gateway in the background
onetool connect              # print the URL and header to give each agent
```

Then install the `ot` skill so your agent knows when and how to use OneTool:

```sh
npx skills add beycom/onetool-mcp --skill ot
```

## Documentation

The docs are a MkDocs site built from `docs/`. Run `just docs-serve` and open http://127.0.0.1:8000, or read the pages here:

| Section | Pages |
| --- | --- |
| Learn | [Quickstart](docs/learn/quickstart.md), [Add servers](docs/learn/servers.md), [Write Python](docs/learn/python.md), [Direct it with `__ot`](docs/learn/ot-prefix.md), [Run OneTool](docs/learn/operations.md), [Security](docs/learn/security.md), [Troubleshooting](docs/learn/troubleshooting.md) |
| Reference | [Command line](docs/reference/cli.md), [Configuration](docs/reference/config.md), [Tools](docs/reference/tools.md) |
| Results | [Benchmarks](docs/results/benchmarks.md) |

The [changelog](CHANGELOG.md) lists what is in each release, and the [roadmap](docs/about/roadmap.md) what comes after 4.0.

## License and feedback

OneTool is free software under the GPL-3.0 ([LICENSE.txt](LICENSE.txt)). It does not accept outside contributions or pull requests. Report bugs and ideas in [GitHub issues](https://github.com/beycom/onetool-mcp/issues). The [developer guides](dev-guides/index.md) explain how the code is built and tested.
