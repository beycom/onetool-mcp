# About

OneTool is one MCP server that stands in front of the others you use. The model searches for a tool, then calls it from Python, so many calls cost one turn and only the answer reaches its context. It has no tools of its own beyond search, help, Python execution and its controls; everything else comes from the servers you configure.

It is built on [FastMCP](https://gofastmcp.com) and runs the model's Python in [Monty](https://github.com/pydantic/monty), a sandboxed interpreter for a subset of Python.

- [Roadmap](roadmap.md)
- [Changelog](changelog.md)
- [GitHub repository](https://github.com/beycom/onetool-mcp)
- License: see `LICENSE.txt` in the repository.
