# Naming

These rules cover every name a user, an agent or a developer calls: MCP tools and their actions, the functions in `execute`, CLI commands, just recipes and Python functions. Follow them for new names. Rename a name that breaks them unless the table of exceptions below gives a reason.

## Operations are verbs

An operation's name says what it does. Write `verb_noun`, or a bare verb when the noun is clear from the context: the tool, the namespace or the command group.

- `list_tools`, `list_servers`, `get_status`: the noun is needed.
- `search`, `help`, `execute`, `check`, `reload`: the noun is clear.
- A noun alone (`tools`, `status`, `stats`) reads as data, not as a call. Add the verb.

## Each verb has one meaning

| Verb | Meaning | Examples |
|---|---|---|
| `list` | Many items, optionally filtered by a pattern | `ot.list_tools`, `onetool_servers list`, `results.list` |
| `describe` | Facts about one named item, not the item itself | `ot.describe_tool`, `onetool_servers describe`, `results.describe` |
| `get` | One report or value that the name identifies | `onetool_get_status`, `ot.get_status`, `ot.get_usage` |
| `read` | An item's content | `results.read` |
| `search` | Items ranked against words | `search`, `ot.search` |
| `check` | Validate without running or changing anything | `check`, `onetool check-config` |
| `audit` | Report on an item's state and safety without changing it | `onetool secrets audit` |
| `show` | Print a report to a terminal (just recipes only) | `just planning-show` |
| `create` | Make a new item | `just worktree-create` |
| `manage` | Run one of several actions on a resource (the method behind an action tool) | `Gateway.manage_servers` backs `onetool_servers` |

Do not use `get` for facts about an item. `get_tool` would promise the tool itself, so the name is `describe_tool`. Pick a verb from this table before inventing one. When a new verb is needed, add it here with its meaning.

## A tool that takes an action is named for what it manages

When one MCP tool or command group carries several operations in an `action` or subcommand, name it for the resource it manages and make each action a verb: `onetool_servers(action="restart")`, `onetool_results(action="grep")`, `onetool secrets rotate`. This keeps the client's tool listing to one tool per resource, as Playwright's `browser_tabs` does.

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
- A function bound to a public verb name shares that name: `Discovery.list_tools` backs `ot.list_tools`. The method behind an action tool is `manage_<resource>`: `Gateway.manage_servers` backs `onetool_servers`.

## Exceptions

| Name | Reason |
|---|---|
| `just default` | just runs the recipe named `default` when none is given |
| `just release-inventory` | "inventory" is a verb: make a list of |
| `on_list_tools`, `on_call_tool`, `on_request` | FastMCP's `Middleware` hook names; an override must use them |
| `redirect_handler` | the OAuth client hook OneTool overrides to refuse a login it did not ask for; an override must use the name |
| `main` | the console-script entry point, `onetool.cli:main` in `pyproject.toml` |
| Casing | snake_case for MCP tools, actions and Python; kebab-case for CLI commands and just recipes, as those tools expect |
