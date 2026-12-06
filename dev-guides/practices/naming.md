# Naming

The verb rules below cover the names a model calls: OneTool's MCP tools, their actions and the Python names in `execute`. They also guide internal Python function names. Follow them for new names. Rename a name that breaks them unless the table of exceptions below gives a reason.

CLI commands follow common CLI conventions (`onetool check-config`, `onetool stop`), and just recipes follow just conventions (see [Scope and prefixes](#scope-and-prefixes)); `just check` runs every check, as recipes conventionally do.

## Operations are verbs

An operation's name says what it does. Write `verb_noun`, or a bare verb when the noun is clear from the context: the tool, the namespace or the command group.

- `list_tools`, `list_servers`, `get_status`, `manage_servers`: the noun is needed.
- `search`, `help`, `execute`, `check`, `reload`: the noun is clear.
- A noun alone (`tools`, `status`, `stats`) reads as data, not as a call. Add the verb.

## Each verb has one meaning

| Verb | Meaning | Examples |
|---|---|---|
| `list` | Many items, optionally filtered by a pattern | `ot.list_tools`, `ot.list_servers`, `results.list` |
| `describe` | Facts about one named item, not the item itself | `ot.describe_tool`, `results.describe` |
| `get` | One report or value that the name identifies | `onetool_get_status`, `ot.get_status`, `ot.get_usage` |
| `read` | An item's content; in a tool name, a tool whose every action reads | `results.read`, `onetool_read_results` |
| `search` | Items ranked against words | `search`, `ot.search` |
| `grep` | Lines of one item matching a regular expression | `results.grep` |
| `slice` | A range or section of one item | `results.slice` |
| `outline` | The structure of one item: headings, or keys and sizes | `results.outline` |
| `query` | An expression evaluated over one structured item | `results.query` |
| `help` | How to call things: the call form, rules, servers and tools | `help`, `ot.help` |
| `check` | Validate without running or changing anything | `check`, `onetool check-config` |
| `execute` | Run code | `execute` |
| `write` | Store a new item | `results.write` |
| `append` | Add to an item, keeping its identity | `results.append` |
| `delete` | Remove one item | `onetool_manage_results(action="delete")` |
| `purge` | Remove every item of the caller | `onetool_manage_results(action="purge")` |
| `enable` | Turn a server on for this session and connect it | `onetool_manage_servers(action="enable")` |
| `disable` | Turn a server off for this session and close it | `onetool_manage_servers(action="disable")` |
| `refresh` | Read a server's tool list again | `onetool_manage_servers(action="refresh")` |
| `restart` | Read a server's config entry again and reconnect it | `onetool_manage_servers(action="restart")` |
| `reload` | Read the whole config again and reset every server and the Python session | `onetool_reload` |
| `audit` | Report on an item's state and safety without changing it | `onetool secrets audit` |
| `manage` | Run one of several state-changing actions on a resource | `onetool_manage_servers`, `Gateway.manage_servers` |

Do not use `get` for facts about an item. `get_tool` would promise the tool itself, so the name is `describe_tool`. Pick a verb from this table before inventing one. When a new verb is needed, add it here with its meaning.

## Action tools split by risk

When one MCP tool carries several operations in an `action`, name it for the resource and make each action a verb. An MCP annotation is per tool, so one tool never mixes reads with changes:

- A tool whose actions change state is `onetool_manage_<resource>`: `onetool_manage_servers(action="restart")`, `onetool_manage_results(action="delete")`.
- A tool whose every action reads is `onetool_read_<resource>` and carries the read-only hint: `onetool_read_results(action="grep")`.
- A resource gets a read tool only when its reads have no other read-only tool. Servers have none: `help` and `onetool_get_status` already read them.

Inside `execute`, `results.<action>` keeps every action in one namespace: Python has no annotations or approvals, so a split there buys nothing. An action a client never needs directly, such as `results.write`, stays in Python and adds nothing to the client's tool list.

## CLI counterparts take the tool's word

A CLI command that calls an MCP tool uses the tool's word, close enough that nobody has to ask whether the two are the same operation: `onetool execute` for `execute`, `onetool search` for `search`, `onetool status` for `onetool_get_status` (the same word, with the verb a CLI drops). A different word for the same operation, such as `run` for `execute`, is not allowed.

One exception: in a CLI, `help` means usage, so `onetool help` prints usage and the `help` tool's counterpart is `onetool info`.

## Name each operation once

Two names for one operation are one too many. Delete the duplicate. Do not keep it as an alias.

## Scope and prefixes

- OneTool's own MCP tools are a bare verb (`execute`, `search`, `help`, `check`) or start with `onetool_`. Upstream tools in proxy mode are listed as `<server>_<tool>`, and `onetool` is a reserved server name, so neither form can collide with an upstream tool.
- Python functions in `execute` live under `ot.` (lookups) or `results.` (stored results), or are top-level verbs (`call_tool`, `call_tools`, `set_format`).
- just recipes in a group put the group first: `docs-build`, `planning-commit`, `worktree-create`, `version-set`. Others are `verb` or `verb-qualifier`: `test`, `test-package`, `install-locked`.

## Data is not an operation

Config keys, arguments, return fields and properties are data. Name them as nouns, or as a yes-or-no statement for a boolean (`fast_start`, `inherit_env`).

The server filter keys are written as instructions: `include_tags` and `exclude_tags` (FastMCP's own names), `hide` (FastMCP's argument transform), and OneTool's own `<verb>_tools` keys: `include_tools`, `exclude_tools`, `rename_tools` and `proxy_tools`. A key that mirrors an upstream field keeps the upstream name.

## Python code

- A function with a side effect is a verb: it writes, opens, closes, starts, sends, logs or changes state.
- A pure function may be named for what it returns, as Python's own `sorted` and `len` are: `encoded`, `matches`, `snake`.
- Properties and validators are named for the value they hold or check.
- A function bound to a public verb name shares that name: `Discovery.list_tools` backs `ot.list_tools`, `Gateway.manage_servers` backs `onetool_manage_servers` and `Gateway.read_results` backs `onetool_read_results`.

## Exceptions

| Name | Reason |
|---|---|
| `on_list_tools`, `on_call_tool`, `on_request` | FastMCP's `Middleware` hook names; an override must use them |
| `redirect_handler` | the OAuth client hook OneTool overrides to refuse a login it did not ask for; an override must use the name |
| `main` | the console-script entry point, `onetool.cli:main` in `pyproject.toml` |
| Casing | snake_case for MCP tools, actions and Python; kebab-case for CLI commands and just recipes, as those tools expect |
