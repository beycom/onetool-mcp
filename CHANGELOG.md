# Changelog

## 4.0.0rc1, local candidate

OneTool is now a YAML-configured MCP gateway using FastMCP CodeMode. Native search, schemas and Python execution replace the owned executor and tool catalog. Status, reload/restart, private large-result files and operational logs cover local operation.

V4 removes bundled packs, extension loading, direct HTTP ingress, dashboards, snippets, aliases and the old config/API. One persistent Python session per gateway process keeps names between executions; `session.enabled: false` restores fresh executions.

Reaching `session.max_host_calls` now discards the session instead of failing every later call.

Tool names are cleaned by default: hyphens become underscores, capitals become snake case, and a prefix every tool on a server shares is dropped (`naming: as_is` keeps all but the hyphen fix). `rename` adds wildcard rules, and `allow_tools` and `tools` accept `*` patterns on the clean or original name. Old names are refused with the new one in the error.

OneTool owns `search` now: every hit carries the exact call line, `search` and `help` share the detail words `names`, `signatures`, `default` and `full`, marks show read-only and destructive tools, and `read_only` filters on them. `get_schema` is removed; `help(tool, detail="full")` replaces it. Each server's tool list is read once and kept until a change notice, reload, restart, enable or the new `onetool_servers` action `refresh`. The `ot` namespace inside `execute` gives `ot.search`, `ot.help`, `ot.tools`, `ot.tool_info`, `ot.servers` and `ot.status`. Dot calls accept positional arguments in signature order. Call-form mistakes (a bare tool name, a literal `server.`, `search(...)` in Python) and tools on disabled or failed servers get errors that state the right form. OneTool's instructions list each enabled server with its description and show the call form with a real server name.

Proxy mode: `mode: proxy` on a server, or at the top level, lists its allowed tools to the client beside OneTool's own, narrowed by `proxy` patterns, compact by default (`listing: full` or `name` per server or tool). Direct calls return images as images; `code: false` keeps a tool out of Python; `read_only` and `destructive` override a server's marks. Every upstream call and call-form stumble is counted in one file per UTC day, `runtime/stats/usage-YYYY-MM-DD.jsonl` beside the config, kept 7 days (`stats.retention_days`; `stats.enabled: false` records nothing), read with `ot.stats` or the `usage` section of `onetool_status`, with suggestions for what to list or unlist. A gateway that cannot start now prints why.

Set-up: with no `--config`, OneTool uses `.onetool/onetool.yaml` and `.onetool/secrets.yaml`; `check-config` reports every unset variable and what each server needs; `onetool secrets unset` removes a value and piped `set` input is read quietly; `auth: {type: basic}` builds Basic auth from two values; an OAuth server with no stored login shows `needs_login` and opens a browser only on an explicit enable; restarting a server keeps the Python session, and restart with no name restarts them all; values from the top-level `env` are never masked.

Prompts: a top-level `descriptions` mapping replaces the descriptions of OneTool's own tools, as V3's prompts file did, and `instructions` keeps the server lines and `{example}`. `examples/prompts.yaml` holds the built-in texts to include and edit.

Logging: one readable line per event, written to stderr and, when `logging.file` is set (off by default), to that file, such as `runtime/logs/onetool.log` beside the config (`logging.format: json` for JSON). The INFO log now follows a session: the client and its protocol, servers connecting or failing, what was listed or left out, searches and reloads. `logging.level` applies on reload, `ONETOOL_LOG_LEVEL` overrides it, and a client's `logging/setLevel` is honoured.

Search hits are smaller: the call line with required arguments, up to three optional names and a count, and one sentence of description; the whole reply stays near 4,000 characters. Descriptions you write for a tool or its arguments are shown whole everywhere, including the compact listing. Search also matches server descriptions and plurals. A stored result's preview is at most 2 KB.

Polish: config errors name the nearest key or the allowed values; a `proxy` list implies proxy mode; `code: false` is rejected on a server that lists nothing; an unused server no longer makes status `degraded`; server instructions moved out of overviews into `help(server)` and `onetool_servers status`; suggestions in errors use `server.tool`; argument errors list the required arguments and point at `ot.tool_info`; a `secrets.yaml` beside any config is used; reload reports servers added, removed, changed and in error; `onetool init` defaults to `.onetool/onetool.yaml` with a described starter; `check-config` warns about missing descriptions and settings without effect; usage suggestions are one per server; results and server errors state the expected form; status reads the memory limit from the config and shows how many of a server's tools are allowed; a prefix change that renames existing tools is logged. The listing setting `detail` is now `listing`, and the server key `names` is now `naming`; the old keys fail validation.

Fast start: tool lists and search are answered from a small per-server cache under `runtime/cache/tools/`, so a start launches no server; a server starts when first called, its version is checked, and its list is re-read and re-cached when it changed. `fast_start: false` turns it off. Several OneTool processes can share one config folder: log lines carry the process id and client, the log rotates safely across processes, and usage records name their client.

When the client lists tools, a proxy-mode server is waited on for at most 10 seconds or its own `timeout_seconds`, whichever is shorter.

Smaller overviews: `help()` shows each server's state, mode, description, tool count and any trouble; status and `onetool_servers list` leave out empty fields, and a server's `renamed` map moved to `onetool_servers status` and `help(server)`. On a 13-server config `help()` fell from about 15 KB to 2.4 KB and status from 21 KB to 8 KB.

Usage periods are `day`, `week` and `all`; `month` is removed. Reports name `retention_days`, the `files` read and `since`. Old `usage.jsonl` files are ignored and can be deleted.

Large results are stored under `runtime/results/` beside the config instead of the system temp folder, so agents can search them like other files; a gateway start removes folders a crashed process left. `onetool init` writes `.onetool/.gitignore`, when missing, containing `*`, so the whole folder stays out of git.

Disabling, restarting or shutting down a server whose command never started, or whose connection failed, no longer raises; a failed close is logged at DEBUG. `execution.drain_seconds` (5 by default) sets how long reload, disable and restart let running calls finish before cancelling them.

The `ot` agent skill in `skills/ot` tells agents when to use OneTool and when to use their own tools; its reference is generated from the code.
The candidate also ships a self-contained executable (PyInstaller one-folder) for macOS arm64, alongside the wheel.

This candidate is not published. A real OAuth login, UAT, main cutover and publishing remain open.

The earlier changelog and implementation are preserved in the local `archive/pre-v4-main` branch. Read them there; V4 does not migrate or detect old configuration.
