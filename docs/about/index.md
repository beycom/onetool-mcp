# About

OneTool is one MCP server that stands in front of the others you use. The model searches for a tool, then calls it from Python, so many calls cost one turn and only the answer reaches its context. It has no tools of its own beyond search, help, Python execution and its controls; everything else comes from the servers you configure.

It is built on [FastMCP](https://gofastmcp.com) and runs the model's Python in [Monty](https://github.com/pydantic/monty), a sandboxed interpreter for a subset of Python.

## An open-source project

OneTool is free software under the GPL-3.0 license; `LICENSE.txt` in the repository has the full text. The source code and the issue tracker are on [GitHub](https://github.com/beycom/onetool-mcp).

The current version, 4.0.0rc1, is a local release candidate: it is not published yet, and the [quickstart](../learn/quickstart.md) builds it from the checkout. 4.0 targets macOS; the [roadmap](roadmap.md) says what comes after it.

## Follow and give feedback

- Read the source, and star or watch the [repository](https://github.com/beycom/onetool-mcp) to follow its progress.
- Report a bug or ask for a feature in the [issue tracker](https://github.com/beycom/onetool-mcp/issues).
- See what each release contains in the [changelog](changelog.md).
- OneTool does not accept outside contributions or pull requests. To build and run it from your own checkout, `just install-locked` installs the development environment, `uv run onetool` runs your working copy and `just check` runs every check; `dev-guides/index.md` explains how the code is built and tested.
