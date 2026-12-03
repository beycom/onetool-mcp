# Changelog

## 4.0.0rc1, local candidate

OneTool is now a YAML-configured MCP gateway using FastMCP CodeMode. Native search, schemas and Python execution replace the owned executor and tool catalog. Status, reload/restart, private large-result files and operational logs cover local operation.

V4 removes bundled packs, extension loading, direct HTTP ingress, dashboards, snippets, aliases and the old config/API. One persistent Python session per gateway process keeps names between executions; `session.enabled: false` restores fresh executions.

Reaching `session.max_host_calls` now discards the session instead of failing every later call.

Tool names are cleaned by default: hyphens become underscores, capitals become snake case, and a prefix every tool on a server shares is dropped (`names: as_is` keeps all but the hyphen fix). `rename` adds wildcard rules, and `allow_tools` and `tools` accept `*` patterns on the clean or original name. Old names are refused with the new one in the error.

OneTool owns `search` now: every hit carries the exact call line, `search` and `help` share the detail words `names`, `signatures`, `default` and `full`, marks show read-only and destructive tools, and `read_only` filters on them. `get_schema` is removed; `help(tool, detail="full")` replaces it. Each server's tool list is read once and kept until a change notice, reload, restart, enable or the new `onetool_servers` action `refresh`. The `ot` namespace inside `execute` gives `ot.search`, `ot.help`, `ot.tools`, `ot.tool_info`, `ot.servers` and `ot.status`. Dot calls accept positional arguments in signature order. Call-form mistakes (a bare tool name, a literal `server.`, `search(...)` in Python) and tools on disabled or failed servers get errors that state the right form. OneTool's instructions list each enabled server with its description and show the call form with a real server name.

The `ot` agent skill in `skills/ot` tells agents when to use OneTool and when to use their own tools; its reference is generated from the code. 
The candidate also ships a self-contained executable (PyInstaller one-folder) for macOS arm64, alongside the wheel.

This candidate is not published. A real OAuth login, UAT, main cutover and publishing remain open.

The earlier changelog and implementation are preserved in the local `archive/pre-v4-main` branch. Read them there; V4 does not migrate or detect old configuration.
