# Configuration reference

Every key, default and limit, in one place. For walkthroughs, see [Quickstart](../learn/quickstart.md) and [Add servers](../learn/servers.md); for commands and options, the [command line](cli.md).

## The file

The config is UTF-8 YAML: one mapping, at most 1 MiB. Unknown keys, duplicate keys, tags, anchors and aliases fail validation, and types are strict, so `true` is not a timeout. An invalid key or value names what to write instead.

## Top level

| Key | Default | Meaning |
| --- | --- | --- |
| `version` | required | `4` |
| `servers` | required | Server entries by name; may be empty |
| `include` | none | Other YAML files to merge first; see [includes](#includes) |
| `mode` | `code` | `proxy` puts every server without its own `mode` in proxy mode |
| `fast_start` | `true` | Answer tool lists and search from the [cache](../learn/operations.md#fast-start) |
| `client_hints` | `true` | See [client hints](#client-hints) |
| `fuzzy_rename` | `false` | Run a Python call whose wrong name means exactly one tool, with a notice naming the right call; see [fix awkward names](../learn/servers.md#choose-which-tools-the-model-sees) |
| `search_return_args` | `names` | `full` lists every argument in search hits and server listings, with its type, whether it is required or its default, and the first sentence of its description; a description you wrote wins. A search reply stays near 4,000 characters, so fewer hits fit: on the fixture servers the median reply is 871 bytes either way and the largest grows from 1,923 to 2,089. See [find a tool](../learn/python.md#find-a-tool) |
| `env` | `{}` | Shared string values for `${NAME}` references, also passed to every stdio server and every started HTTP server. Never masked. |
| `instructions` | built in | Replace OneTool's instructions to the client; see [prompts](#prompts) |
| `descriptions` | built in | Replace the descriptions of OneTool's own tools; see [prompts](#prompts) |
| `execution`, `session`, `logging`, `stats`, `shared` | | See below |

Server names match `[a-z][a-z0-9_]*`. `onetool`, `ot`, `call_tool`, `call_tools`, `set_format` and `results` are reserved. Two tools that end up with one `server_tool` name fail with both sources in the message.

## Servers

| Key | Default | Meaning |
| --- | --- | --- |
| `transport` | required | `stdio` or `http` (Streamable HTTP) |
| `enabled` | `true` | Include the server |
| `timeout_seconds` | `30` | Per-call timeout, up to 3,600; also how long OneTool waits for a started HTTP server to listen |
| `description` | none | One line the model reads first; `check-config` warns when an enabled server has none |
| `instructions` | none | Usage rules shown under the server's heading |
| `source` | none | Where the server comes from, for you |
| `fast_start` | top level | Override the top-level `fast_start` |
| `mode` | top level | `code` or `proxy` |
| `proxy` | all allowed | Tools to list to the client, by name or `*` pattern; implies `mode: proxy` |
| `listing` | `compact` | How listed tools look: `compact`, `full` or `name` |
| `naming` | `clean` | `as_is` keeps the server's names apart from hyphens |
| `rename` | `{}` | Pattern to new name, first match wins; `*` carries the match. At most one `*` on each side, a `*` in the new name needs one in the pattern, and new names must be Python names |
| `allow_tools` | all | Tools the server may use, by name or `*` pattern |
| `tools` | `{}` | Changes per tool or pattern; see [tool entries](#tool-entries) |
| `include_tags`, `exclude_tags` | none | Filter tools by the server's tags |
| `share` | `gateway`; `project` when the server uses `${ONETOOL_PROJECT}` | On a [shared gateway](../learn/operations.md#one-gateway-for-every-client): `gateway` (one instance for every client), `project` (one per project folder) or `client` (one per client). With `shared.enabled: false` it has no effect at run time, but it is still validated: `${ONETOOL_CLIENT}` needs `client`, and `${ONETOOL_PROJECT}` refuses `gateway` |

**Stdio only:**

| Key | Default | Meaning |
| --- | --- | --- |
| `command` | required | Executable name, found on PATH, or a path relative to the folder of the config file that declares it, or starting `~/` |
| `args` | `[]` | Arguments, passed without a shell |
| `cwd` | none | The child's working folder, relative to the folder of the config file that declares it, or starting `~/`. On a shared gateway, a `share: client` server with a `cwd` runs in a temporary subfolder of it per client, removed with everything in it when that client's instance closes. An argument that names an existing file or folder in `cwd` is passed as its full path, so it is still found from the subfolder |
| `env` | `{}` | Extra environment variables for the child |
| `inherit_env` | `false` | `true` passes OneTool's whole environment to the child; a list of names (letters, digits and underscores, not starting with a digit), such as `[SSH_AUTH_SOCK]`, passes just those that are set, masked like secrets |
| `on_close` | none | Arguments for `command`, run without a shell when OneTool closes an instance normally, with its environment and folder, for at most 10 seconds; only the outcome is logged. See [browser servers](../learn/servers.md#browser-servers) |

**HTTP only:**

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | required | HTTPS, or HTTP to a loopback address. No user, password or fragment. |
| `headers` | `{}` | Header values |
| `auth` | none | `{type: oauth, scopes: [...]}`, or `{type: basic, username, password}`; not beside an `Authorization` header |
| `command` | none | Start this [local server](../learn/servers.md#a-local-http-server-onetool-starts) on first use and stop it with OneTool; `url` must then be `localhost`, `127.0.0.1` or `::1` |
| `args`, `cwd`, `env`, `inherit_env` | as for stdio | How `command` starts; only with `command`. `on_close` is for stdio servers only |

Patterns in `proxy`, `allow_tools` and `tools` match the cleaned name or the server's own. A `proxy` pattern never shows a tool `allow_tools` hides. A pattern that matches nothing is a status warning.

## Tool entries

Keys under `tools` are tool names or `*` patterns, without the server name; the first match applies.

| Key | Meaning |
| --- | --- |
| `description` | Replaces the server's description everywhere the model sees it, in full |
| `enabled` | `false` hides the tool |
| `arguments` | Changes per argument; see below |
| `listing` | `compact`, `full` or `name`, for this tool in proxy mode |
| `code` | `false` keeps the tool out of Python; proxy mode only |
| `read_only`, `destructive` | Override the server's marks |
| `tags`, `meta` | Set the tool's tags and metadata |

Each argument takes `description`, a scalar `default`, `hide: true` (with a default when the server requires the argument, so the model never sets it), `required: true` and `examples`. `required` takes only `true`, and goes with neither `default` nor `hide`; `check-config` refuses both.

## Execution, session, logging, usage and sharing

| Key | Default | Range and meaning |
| --- | --- | --- |
| `execution.timeout_seconds` | `60` | Up to 3,600; one deadline for the whole execution |
| `execution.max_tool_calls` | `50` | 1 to 1,000 calls per execution |
| `execution.max_output_bytes` | `65536` | 1,024 to 1,048,576; larger results become a receipt |
| `execution.drain_seconds` | `5` | 0 to 60; how long reload, disable and restart let running calls finish |
| `session.enabled` | `true` | Keep Python sessions between `execute` calls |
| `session.idle_timeout_seconds` | `1800` | Up to 86,400; clear the session after this much idle time |
| `session.max_memory_bytes` | `100000000` | 1,000,000 to 4,000,000,000 |
| `session.max_host_calls` | `100000` | 1 to 100,000 tool and helper calls in a session's life |
| `session.max_sessions` | `16` | 1 to 256 live [named and own sessions](../learn/python.md#named-sessions), counting every client's, about 5 MiB each; the least recently used idle one is replaced |
| `logging.level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`; `ONETOOL_LOG_LEVEL` overrides it |
| `logging.file` | none | A log file path relative to the folder of the config file that sets it, or starting `~/`; `none` turns off a file an included config set |
| `logging.format` | `text` | `text` or `json` |
| `stats.enabled` | `true` | `false` records no [usage counts](../learn/operations.md#usage-counts) |
| `stats.retention_days` | `7` | 1 to 366 |
| `shared.project_roots` | any folder | Folders a shared gateway's clients may work in; a project folder outside them is refused. Relative to the folder of the config file that sets them, or starting `~/` |
| `shared.enabled` | `true` | `serve` starts or attaches to one [shared gateway](../learn/operations.md#one-gateway-for-every-client); `false` runs a private gateway per client |
| `shared.idle_timeout_seconds` | `1800` | Up to 86,400; a shared gateway closes a `project` or `client` instance after this much idle time |
| `shared.idle_exit_seconds` | `600` | Up to 86,400; a shared gateway exits this long after its last request closes |

Changes to `execution`, `session`, `client_hints`, `logging.file` and `logging.format` need a process restart; reload refuses them by name. Other changes apply on [reload](../learn/operations.md#reload-the-config).

## Client hints

OneTool marks its own tools for Claude Code. `anthropic/alwaysLoad` keeps them loaded rather than deferred behind Claude Code's tool search, and proxy-listed tools carry it too. `anthropic/maxResultSizeChars` on `execute` and `onetool_results` matches `execution.max_output_bytes` (up to 500,000), so a result OneTool has already bounded stays inline. `search`, `help`, `check` and `onetool_get_status` are marked read-only. Set `client_hints: false` to leave the hints out; a client's own `alwaysLoad` setting still wins.

## Environment references

`${NAME}` and `${NAME:-default}` work in arguments, `on_close` arguments, `env` values, header values, auth values and URLs. Keys and the rest of the YAML are taken literally, and a reference in `command` is a config error. A reference resolves from the secrets file, then the top-level `env`, then the default; a top-level `env` value may itself use references, and a cycle is a config error; OneTool's environment is never read, so the config and its secrets file say everything. A missing variable fails by name, never showing a value, and `check-config` lists it. For a value bound to the login session or computer, list its name in the server's `inherit_env`. [Security](../learn/security.md#what-gets-masked) lists which values are masked.

`${ONETOOL_PROJECT}` is OneTool's own: the folder the client works in. It works in a stdio server's arguments, `env` values and `cwd` (at the start of the `cwd`), for servers that take their root folder as an argument:

```yaml
version: 4
servers:
  files:
    transport: stdio
    command: mcp-server-filesystem
    args: ["${ONETOOL_PROJECT}"]
    share: project
```

With a private gateway it is the folder OneTool started in. On a [shared gateway](../learn/operations.md#one-gateway-for-every-client) it is each client's project folder, fixed for the instance's life, so the server needs `share: project` or `client`; `share: gateway` and HTTP servers are refused, because one instance serves every project. A client that sends no project folder gets an error from such a server, and no instance starts. A server that uses it and sets no `share` gets `share: project`. Defining `ONETOOL_PROJECT` in `env` or the secrets file is an error, and one in OneTool's environment is ignored. The folder is never logged.

Two more names are OneTool's own, filled for each server instance:

- `${ONETOOL_CLIENT}` is the client's ID: on a shared gateway the attach process's, made when it starts, and on a private gateway one per process. It works only in a `share: client` stdio server's `env`, `args` and `cwd`, so one value belongs to one instance; anywhere else is a config error. It names a per-agent browser session, for one: see [browser servers](../learn/servers.md#browser-servers).
- `${ONETOOL_PORT}` is a free loopback port, chosen when OneTool [starts an HTTP server](../learn/servers.md#a-local-http-server-onetool-starts). It works only in that server's `url` and `args`.

Like `ONETOOL_PROJECT`, neither may be defined in `env` or the secrets file.

## Includes

Keep shared definitions in local files. `examples/composed.yaml` in the checkout includes the fixtures file beside it:

```yaml
version: 4
include: [fixtures.yaml]
servers: {}
execution:
  max_tool_calls: 10
```

Includes resolve from the declaring file, depth first in the listed order, and the declaring file wins. A server entry replaces the whole entry; other sections merge one level deep, and lists replace. An included file may leave out `version`. A leading `~/` in `include`, `command`, `cwd` or `logging.file` expands to your home folder; `~user` is refused, and arguments are never expanded. There are no globs, URLs or optional files. The limits are 8 levels, 32 files and 1 MiB in total. A server's `command` and `cwd` resolve from the file that defined it. `check-config` lists the files it read and each server's source.

## Prompts

OneTool's instructions and its tools' descriptions are the first thing the model reads, and both can be replaced:

- `instructions` replaces the built-in instructions. OneTool still adds one line per enabled server and each server's own `instructions`.
- `descriptions` replaces the description of `execute`, `search`, `help`, `check`, `onetool_get_status`, `onetool_reload`, `onetool_servers` or `onetool_results`.

In both, `{example}` becomes a call line with one of your server names. `examples/prompts.yaml` in the checkout holds the built-in texts, and a test keeps it current. Copy it beside your config, include it and edit what you want:

```yaml
version: 4
include: [prompts.yaml]
servers: {}
```

A change reaches the client after `onetool_reload` and a reconnect.
