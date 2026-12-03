# Configuration

Create a starter with `onetool init`, which writes `.onetool/onetool.yaml` (or `--config PATH`), then run the printed commands. The starter has one described server and a commented hosted server that reads its token from `secrets.yaml` beside the config. Missing parent directories are created, and in a `.onetool` folder a `.gitignore` containing `*` keeps the whole folder out of git, the `.gitignore` included; an existing one is left unchanged. To share the config, `git add -f .onetool/onetool.yaml`. A config elsewhere gets no `.gitignore`: ignore its `runtime/` folder and `secrets.yaml` yourself. Existing files are unchanged unless `--force` is supplied; force names the backup and refuses symlinks. A failed replacement restores the original when possible.

With no `--config`, `onetool serve` and `onetool check-config` use `.onetool/onetool.yaml` in the working folder; a missing default is an error that names the path. Whatever the config path, a `secrets.yaml` beside the config is used when it exists, unless `--secrets PATH` names another. OneTool does not search parent directories, load `.env` or migrate older configs.

`onetool check-config` reports every unset variable in one run, then lists each server with its source file, its transport, the variables it needs and whether each is set, and the login it needs. It exits 2 when anything is missing. Validation never launches a process, connects to a server, reads the keychain or opens an OAuth login. It also warns about a server with no description and a setting that will have no effect, such as `listing` on a server that is not in proxy mode. An invalid key or value names what to write instead: the nearest key, the allowed values, or `transport: stdio` or `transport: http`.

Use UTF-8 YAML, one mapping document, at most 1 MiB. Unknown keys, duplicate keys, unsafe tags, anchors and aliases fail validation. Types are strict. A boolean is not a timeout or byte count.

## Top level

| Key | Meaning |
| --- | --- |
| `version` | Required integer `4` |
| `servers` | Required mapping, which may be empty |
| `execution` | Optional execution limits |
| `logging` | Optional operational logging |
| `instructions` | Gateway guidance; built-in discovery/execution guidance by default. See [prompts](#prompts) |
| `descriptions` | Replacement descriptions for OneTool's own tools, by tool name. See [prompts](#prompts) |
| `env` | Shared string values, also passed to every stdio server |
| `client_hints` | `true` by default; `false` omits the client hints in [servers.md](servers.md#client-hints) |
| `mode` | `code` by default; `proxy` puts every server without its own `mode` in [proxy mode](#proxy-mode) |
| `fast_start` | `true` by default; answers tool lists and search from a [small cache](#fast-start), so no server starts until it is used. A server's own `fast_start` overrides it |

Server names match `[a-z][a-z0-9_]*`. `onetool` and sandbox helper names `ot`, `call_tool`, `call_tools`, `set_format`, `results` are reserved. Native namespaces normally produce `server_tool` names. If two server/tool combinations produce the same name, discovery/execution fails with both source names.

## Stdio servers

| Key | Default | Meaning |
| --- | --- | --- |
| `transport` | Required | `stdio` |
| `command` | Required | Nonempty executable name or path; no interpolation |
| `args` | `[]` | String arguments, passed without a shell |
| `cwd` | `null` | Child working directory |
| `env` | `{}` | String environment overrides |
| `inherit_env` | `false` | Pass the full parent environment |
| `enabled` | `true` | Include the server in discovery and routing |
| `timeout_seconds` | `30` | Per-server request timeout |

Bare commands use PATH. Resolve path-containing commands and `cwd` from the config directory, preserving executable symlinks. OneTool keeps its own working directory. Arguments remain literal except for `${NAME}` substitution. There is no `~`, shell or glob expansion.

The child receives the upstream MCP default environment plus `env`. On the tested macOS build, defaults included HOME, PATH, SHELL, USER, LOGNAME and terminal/locale keys. Other parent variables require `inherit_env: true` or an explicit `env` entry.

## HTTP servers

| Key | Default | Meaning |
| --- | --- | --- |
| `transport` | Required | `http`, using Streamable HTTP |
| `url` | Required | HTTPS endpoint; loopback HTTP is allowed for development |
| `headers` | `{}` | String header values |
| `auth` | `null` | Upstream OAuth or Basic auth |
| `enabled` | `true` | Include the server |
| `timeout_seconds` | `30` | Per-server request timeout |

URLs must have a host and must not include embedded usernames/passwords or fragments. Caller credentials are not implicitly forwarded. Stdio-only fields on HTTP entries, and HTTP-only fields on stdio entries, fail validation.

OAuth has exactly `type: oauth` and optional `scopes: [read, write]`. Basic auth, as Atlassian's hosted server wants from an email and an API token, is `type: basic` with `username` and `password`; both accept `${NAME}`, and OneTool sends `Authorization: Basic` with their base64 form, masked like any header. An Authorization header beside either fails validation.

```yaml
version: 4
servers:
  confluence:
    transport: http
    url: https://mcp.atlassian.com/v1/sse
    auth:
      type: basic
      username: ${ATLASSIAN_EMAIL}
      password: ${ATLASSIAN_TOKEN}
```

See [server authentication](servers.md#authentication).

## Environment references

`${NAME}` and `${NAME:-default}` work inside each argument, env value, header value and HTTP URL. Resolution order is the explicit secrets file, shared top-level `env`, process environment, then the default. Per-server `env` wins when constructing the child environment. Missing variables fail by name; errors never print the substituted value. Keys, `command` and YAML source are not interpolated.

For a running loopback fixture, an HTTP entry can use:

```yaml
version: 4
servers:
  remote:
    transport: http
    url: http://127.0.0.1:8765/mcp
    headers:
      X-Fixture-Token: ${FIXTURE_TOKEN}
```

Use environment references for credentials. A value becomes a mask, removed from logs, errors and status, when it is at least eight characters long and it is a literal server `env` or header value, a URL query value, or a value a reference pulls from the secrets file or the process environment. Values from the config's own top-level `env` are never masks, even when a server refers to them, so put ordinary settings such as a site address there and keep them readable in results. A `${NAME:-default}` default used in an argument is not a mask. Shorter values are never masks, because a mask such as `1` would be removed from every timestamp and line number. Literal argument values are not masks. Payloads are never intentionally logged.

## Python session

| Key | Default | Range |
| --- | --- | --- |
| `session.enabled` | `true` | Keep one Python session for the gateway process |
| `session.idle_timeout_seconds` | `1800` | Finite, greater than 0, at most 86,400 |
| `session.max_memory_bytes` | `100000000` | 1,000,000 through 4,000,000,000 |
| `session.max_host_calls` | `100000` | Tool and helper calls over the session's life, 1 through 100,000. Reaching it discards the session. A lookup of an undefined name counts |

Session settings need a gateway restart, like execution settings. See [the Python session](python.md#the-python-session).

## Execution and logging

| Key | Default | Range |
| --- | --- | --- |
| `execution.timeout_seconds` | `60` | Finite, greater than 0, at most 3,600 |
| `execution.max_tool_calls` | `50` | Integer, 1 through 1,000 |
| `execution.drain_seconds` | `5` | How long reload, disable and restart let running calls finish before cancelling them; 0 through 60 |
| `execution.max_output_bytes` | `65536` | Integer, 1,024 through 1,048,576 |
| `logging.level` | `INFO` | DEBUG, INFO, WARNING, ERROR or CRITICAL; `ONETOOL_LOG_LEVEL` overrides it |
| `logging.file` | none | A path relative to the config directory, such as `runtime/logs/onetool.log`, turns on the file; `none` turns off one an included file set |
| `logging.format` | `text` | `text`, one readable line per event, or `json` |

Every execution has one deadline, including discovery needed by that execution. Calls use the lesser of the server timeout and time remaining. The upstream sandbox also limits compute time, memory and tool-call count.

Logs go to stderr. Set `logging.file`, such as `runtime/logs/onetool.log`, to write a file as well; it rotates at 10 MiB with three backups. Failure to open it is a startup error. See [reading the log](troubleshooting.md#reading-the-log). Records omit code, arguments, results, header values and env values at every level; wire logs and raw upstream stderr are suppressed.

`onetool_reload()` validates the file, then replaces all upstreams, and applies a changed `logging.level` at once. It rejects changed `execution`, `session`, `client_hints`, `logging.file` and `logging.format` settings, naming each; restart the gateway process for those. The response lists servers added, removed, changed and in error. Set `enabled: false` in YAML for a persistent setting, or use `onetool_servers(action="disable", name=...)` for a session override. See [operations](troubleshooting.md#server-controls-and-reload).

## Curation

Both server transports accept `description`, `source` and `instructions`. OneTool's instructions to the client list each enabled server on one line with its `description`, so write one short line per server. Configured `instructions` appear beneath `MCP Server Instructions` and a `## server` heading in the initialize response. Native upstream instructions appear in status/help after connection, redacted and capped at 8 KiB per server. Changed gateway instructions require client reconnection after reload.

### Tool names

Each server's tool names go through one pipeline when its list is read: clean, then `rename`, then `allow_tools`. The result is what search, help and Python use.

- Hyphens always become underscores, so every tool can be called as `server.tool(...)`.
- `naming: clean`, the default, also turns capitals into lower case with underscores (`getPage` becomes `get_page`) and drops a prefix that every tool on a server of three or more tools shares (`confluence_search` becomes `search`). If the server later adds a tool without that prefix, the prefix no longer applies and the existing tools are renamed; OneTool logs `names_changed` at WARNING with the old and new names. Pin names with `naming: as_is` or `rename` where that matters.
- `naming: as_is` keeps the server's names apart from the hyphens.
- `rename` maps a pattern to a new name, in file order; the first match wins. `*` in the pattern matches any run of characters and `*` in the new name puts it back. An exact name is also a rule. Rules match the cleaned name, and a new name must be a Python name.

Two tools that end up with one name fail when the server's tools are read, with both original names in the message. The old name of a renamed tool is refused, and the error gives the new one. `onetool_servers(action="status", name=...)` and `help(server)` show the server's `renamed` map, new name to the server's own.

```yaml
version: 4
servers:
  cnf:
    transport: stdio
    command: uvx
    args: [mcp-atlassian]
    description: Confluence pages and search, read-only
    rename:
      "get_page_*": "page_*"     # get_page_children -> page_children
      get_space_page_tree: tree
    allow_tools: [search, "get_*", "page_*", tree]
```

### Allowed tools

`allow_tools` lists the tools a server may use, by name or `*` pattern. A pattern matches either the final name or the server's own name. Every other tool, including one the server adds later that matches no pattern, is hidden from discovery and refused by dot call, `call_tool` and a direct MCP call; nothing is sent upstream. A pattern such as `get_*` also admits tools the server adds later. The server's resources and prompts stay visible. A pattern that matches nothing appears as a status warning.

Per-server `tools` keys are names or `*` patterns, matched the same way, without the server prefix; the first matching key applies. A `description` you write for a tool, and for each of its arguments, is what the model sees everywhere: in search hits, `help`, `ot.tool_info` and the compact proxy listing, shown whole rather than cut to one sentence. Use it to correct a server's misleading wording. Allowed tool fields are `description`, `enabled`, `tags`, `meta` and `arguments`. Each argument accepts `description`, scalar `default`, `hide`, `required: true` and `examples`. Native FastMCP fills hidden defaults and rejects caller overrides. Rename tools with `rename`, not here. Unknown targets produce status warnings. `include_tags` and `exclude_tags` use native filters; a disabled tool cannot be called.

```yaml
version: 4
instructions: Use help and inspect schemas before calling.
servers:
  alpha:
    transport: stdio
    command: python
    args: [tests/fixtures/fixture_server.py]
    description: Fixture arithmetic
    instructions: Use keyword arguments.
    tools:
      add:
        description: Add two integers.
        arguments:
          b:
            default: 7
            hide: true
```

## Proxy mode

In `code` mode, the default, a server's tools are reached from Python in `execute` and the client lists only OneTool's own tools. In `proxy` mode the server's allowed tools are also listed to the client and called directly, so an image arrives as an image and each call passes the client's own approval prompt. Every allowed tool stays callable from Python in either mode, under the same name.

| Key | Where | Meaning |
| --- | --- | --- |
| `mode` | top level, server | `code` or `proxy`; a server's own value wins, and a server with a `proxy` list is in proxy mode without it |
| `proxy` | server | Names or `*` patterns, matched on the clean or the server's own name; only these are listed. Without it, every allowed tool is listed |
| `listing` | server, `tools` entry | `compact` (default): the first sentence and the argument names with the required list. `full`: as the server sends it. `name`: the name alone |
| `code` | `tools` entry | `false` keeps the tool out of Python, so every use is a direct call; only valid on a server in proxy mode |
| `read_only`, `destructive` | `tools` entry | Override the server's marks, everywhere OneTool shows them |

```yaml
version: 4
servers:
  gh:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    mode: proxy
    proxy: [get_latest_release, "search_*"]
    tools:
      get_latest_release:
        listing: full
      "delete_*":
        code: false
```

`proxy` never widens what is allowed: a pattern that names a tool `allow_tools` hides is ignored, with a status warning, as is a pattern that matches nothing. When the client lists tools, every proxy-mode server is read at once, each for at most 10 seconds or its own `timeout_seconds` if that is shorter; a server that does not answer in time is left out with a status warning. A direct call keeps masking, payload-free logs, the server's timeout and the never-replay rule. When a compact or name-only tool fails on its arguments, the error carries its full argument schema. Listed tools carry `anthropic/alwaysLoad` when `client_hints` is on. Status shows each server's `mode` and which tools it lists, with the setting that listed each.

When a reload, restart, enable, disable or refresh changes what is listed, the response has `client_reconnect_required: true` and OneTool sends a tool-list-changed notice. Clients differ in whether they re-read the list, so reconnect.

## Fast start

With `fast_start: true`, the default, OneTool keeps a small copy of each server's tool list at `runtime/cache/tools/<server>.json` beside the config, owner-readable only. A start answers the client's tool list and every search from it and starts no server; a server starts when one of its tools is first called. The first start, or one after a server's command, arguments or URL changed, reads each server as before and writes its file.

The file holds the server's reported name and version, a fingerprint of how it is started, and each tool's name, description, argument schema, read-only and destructive marks and one-line return shape, as the server sent them. Nothing from the config, no env or header value, result, secret or login is stored. Naming, `rename`, `allow_tools`, `proxy` and `listing` run on it fresh at every start, so tightening `allow_tools` takes effect without contacting the server.

When a server first connects, OneTool compares its version with the cached one. A new version means its list is read again before the call goes ahead; the same version means the call goes ahead and the list is read once in the background, to catch a server that changed its tools without a new version. Either way a difference is logged as `tools_recached` with the added (`+`), removed (`-`) and changed (`~`) tools, and the file is replaced. A change notice, `refresh`, `restart` and `enable` also read and re-cache. A cached tool the server no longer offers fails with an error that says so and names the nearest current tools. Status shows, per server, `tools_from` (`cache` or `server`) and `cache_saved`. Set `fast_start: false` at the top level or on one server for the earlier behaviour.

## Sharing one config folder

Several agents, each with its own OneTool process, can share one config folder and secrets file. Every log line names its process (`pid=`) and, once known, its client; the log file is appended to line by line, and a lock file beside it (`<file>.lock`) makes rotation safe for every writer. Each usage record names its client. The tool-list cache is shared on purpose and written atomically. Stored results and the Python session stay with each process.

## Usage counts

Every upstream call that completes, from Python or directly, adds one line to that UTC day's file, `runtime/stats/usage-YYYY-MM-DD.jsonl` beside the config file: time, server, tool, the server's own name for it, outcome, failure kind, duration, whether it came from Python or the client, and the client. A call refused before dispatch for its form (a bare tool name, an unknown argument, an old name) adds a stumble with its kind instead. Lines hold names and numbers only: never code, arguments, results or secret values. If the folder cannot be written, status shows a warning and calls carry on.

```yaml
version: 4
servers: {}
stats:
  enabled: true        # false records nothing; existing day files stay
  retention_days: 7    # 1 to 366
```

Day files older than `retention_days` UTC days, counting today, are deleted on a process's first record of each day and on `onetool_reload`; other files in the folder are never touched. Both keys apply on reload. A busy day of 100,000 calls is about 20 MB. Files from earlier versions, `usage.jsonl` and `usage.jsonl.1`, are ignored and can be deleted.

Read the counts with `ot.stats(period="all", tool="")` inside `execute`, or in the `usage` section of `onetool_status`, which shows the ten most used tools. `period` is `day` (the last 24 hours), `week` (the last 7 UTC days) or `all` (every retained day); a longer period than the retention returns what is kept. Each report names its `retention_days`, the `files` it read and `since`, the start of the oldest day read. A finished day is counted once per process and again only when its file changes. Neither connects a server. With `stats.enabled: false` the status section is `{"enabled": false}` and `ot.stats` fails, naming the setting. Both include suggestions: a code-mode tool called five or more times from Python, which listing would let the client call directly, and a listed tool never called once twenty calls are retained, which costs context on every request. Each suggestion names the config file and the YAML to add. OneTool never edits its config: you or your agent edit the file and call `onetool_reload`.

## Security

Python in the sandbox reaches only the tools the config exposes. It cannot read files or environment variables, open network connections or start processes. Narrow what each server exposes with `allow_tools`, or hide one tool with `tools: {name: {enabled: false}}`. A wildcard in `allow_tools` or `proxy` also admits tools the server adds later; list exact names where that matters. Set `code: false` on a tool whose every use should pass the client's approval prompt.

Tool output can still steer the model. The risk is highest when one session combines untrusted input, such as fetched web pages or issue text, with private data and a tool that writes or sends externally. Keep those apart, or expose only the tools a task needs. Redaction removes known credential values; it is not a defence against prompt injection.

The keyring protects secrets at rest only. On Windows Credential Manager and Linux Secret Service, any process running as you can read the identity without a prompt.

`onetool_reload` applies whatever the config file says, so where the file lives decides who can change OneTool. Choose one of two set-ups:

- Keep the config and secrets files where your agent's file tools cannot write. Only you apply OneTool's [suggestions](#usage-counts); an agent cannot widen its own access.
- Let your agent edit the config, so it can apply suggestions itself, and review each change. Keep the secrets file out of its reach either way. Reload validates the whole file first and leaves everything as it was when the file is invalid.

## Secrets

Keep the file as `secrets.yaml` beside the config, or pass `--secrets PATH` to `serve` or `check-config`. An unset variable's error says how to set it. The file is a flat mapping of variable names to strings, using the same strict one-document, 1 MiB YAML limits. `check-config` checks references and shape without decrypting or accessing the keychain. Serve decrypts an `age1enc:` value only when a connection references it. A missing identity, insecure keyring or malformed value fails that server only, with no plaintext fallback.

Owner commands are `onetool secrets init|encrypt|status|rotate|audit`, `onetool secrets set NAME` and `onetool secrets unset NAME`; each takes `--secrets PATH` and defaults to `.onetool/secrets.yaml`. Set prompts without echo, or reads one line from piped input without a warning; never put values in arguments. Unset removes a name and needs no identity.

Each secrets file has its own age X25519 identity. `init` creates it in the supported system keyring and writes a random `_onetool_identity` ID into the file; the keyring account is `secrets-identity/<ID>` under service `onetool-mcp`. Run `init` before `set`: `set` refuses without an identity and never writes plaintext. A file you write by hand may still hold plain values, and `encrypt` converts them. Writes are atomic and owner-only on macOS and Linux; Windows does not use mode bits, so status reports `owner_only: null` there.

`rotate` re-encrypts one file under a new identity and a new ID, then removes the old keyring entry. Other secrets files are unaffected. At every step the file on disk names an identity that is in the keyring; on failure the prior file is restored. A copy of the file made before a rotation, such as a backup or another worktree's copy, can no longer be decrypted afterwards. No plaintext backup is made. Status and audit show key names, storage form, permissions and identity presence, never values; audit also names plain values too short to redact.

Secrets-file values of eight characters or more, including decrypted values, are masked in diagnostics and in returned and stored results. `set` warns when a value is shorter.

## Prompts

OneTool's instructions and the descriptions of its own tools are what the model reads first. Both can be replaced:

- `instructions` replaces the built-in instructions. OneTool still appends one line per enabled server and each server's own `instructions`.
- `descriptions` replaces the description of any of `execute`, `search`, `help`, `check`, `onetool_status`, `onetool_reload`, `onetool_servers` and `onetool_results`. Another name fails validation.

In both, `{example}` becomes a call line with one of your server names, such as `await github.<tool>(arg=value)`. [examples/prompts.yaml](../examples/prompts.yaml) holds the built-in texts; copy it beside your config, include it and edit what you want to change:

```yaml
version: 4
include: [prompts.yaml]
servers: {}
```

A test keeps that file equal to the built-in texts. A change to either key reaches the client after `onetool_reload` and a reconnect; reload reports `client_reconnect_required`.

## Several instances of one server

Give each instance its own server name and its own variables, such as a work and a home GitHub or one browser per Playwright profile. Tool names and usage counts stay apart because each server's name is its namespace.

```yaml
version: 4
servers:
  gh_work:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Work GitHub
    headers:
      Authorization: Bearer ${GITHUB_WORK_TOKEN}
  gh_home:
    transport: http
    url: https://api.githubcopilot.com/mcp/
    description: Personal GitHub
    headers:
      Authorization: Bearer ${GITHUB_HOME_TOKEN}
```

Shared settings can live in an [include](#includes); each server entry still states its whole definition.

## Includes

Keep shared definitions in local YAML files. For example, [examples/composed.yaml](../examples/composed.yaml) sits beside the checkout's fixtures file:

```yaml
version: 4
include: [fixtures.yaml]
servers: {}
execution:
  max_tool_calls: 10
```

Includes resolve from the declaring file, depth first in listed order; the declaring file wins last. Each server entry replaces its whole definition. Other sections merge one immediate property, and lists replace. Empty `servers: {}` adds no overrides. Root version is required and must be 4; an included file may omit version, but any declared version must be 4. No globs, URLs, variable expansion, optional files or packaged fallback.

Limits are 8 levels including root, 32 file reads and 1 MiB combined. Cycles, missing files, unsafe/duplicate YAML and invalid final values fail with file/line/field context, without rejected values. Command/cwd resolve from the winning server definition's file; logging.file resolves from its winning property's file. Arguments stay literal. Check-config lists the files read and each server's source; status reports the source of each server defined in an included file. Reload and named restart validate every include before changing runtime state.
