# Configuration reference

Every key, default and limit, in one place. For walkthroughs, see [Quickstart](../learn/quickstart.md) and [Add servers](../learn/servers.md); for commands and options, the [command line](cli.md).

## The file

The config is UTF-8 YAML: one mapping, at most 1 MiB. Unknown keys, duplicate keys, tags, anchors, aliases and merge keys (`<<`) fail validation, so each server states its settings in full, and types are strict, so `true` is not a timeout. An invalid key or value names what to write instead. `onetool check-config` validates a config without starting a server.

## Top level

| Key | Default | Meaning |
| --- | --- | --- |
| `version` | required | `4` |
| `servers` | required | Server entries by name; may be empty |
| `include` | none | Other YAML files to merge first; see [includes](#includes) |
| `mode` | `code` | `proxy` puts every server without its own `mode` in proxy mode |
| `fast_start` | `true` | Answer tool lists and search from the [cache](../learn/operations.md#fast-start) |
| `client_hints` | `true` | See [client hints](#client-hints) |
| `accept_upstream_tool_names` | `false` | Run a Python call written with a tool's upstream name, or with its server's name twice, when it means exactly one tool, with a notice naming the right call; see [fix awkward names](../learn/servers.md#choose-which-tools-the-model-sees) |
| `argument_detail` | `names` | `full` lists every argument in search hits and server listings, with its type, whether it is required or its default, and the first sentence of its description; a description you wrote wins. A search reply stays near 4,000 characters, so fewer hits fit. See [find a tool](../learn/python.md#find-a-tool) |
| `env` | `{}` | Shared string values for `${NAME}` references, also passed to every stdio server and every started HTTP server. Never masked. |
| `instructions` | built in | Replace OneTool's instructions to the client; see [prompts](#prompts) |
| `descriptions` | built in | Replace the descriptions of OneTool's own tools; see [prompts](#prompts) |
| `help_rules` | built in | Replace the rules the `help` overview shows; see [prompts](#prompts) |
| `llm` | none | The model `ot_util.llm` asks; see [llm](#llm) |
| `ot_util` | all allowed | Which `ot_util` functions code may call; see [ot_util](#sandbox-escapes) |
| `execution`, `session`, `logging`, `usage`, `shared` | | See below |

Server names match `[a-z][a-z0-9_]*`. `onetool`, `ot`, `ot_util`, `call_tool`, `call_tools`, `set_format`, `results` and `helpers` are reserved, and so is any name starting with `onetool_`. A server named like a Python builtin or keyword, such as `open`, `type` or `import`, works, but its tools are called with `call_tool("open_<tool>", {...})` rather than `open.<tool>()`, and `check-config` warns. Two tools that end up with one `server_tool` name fail with both sources in the message.

## Servers

An entry with a `url` is an HTTP server (Streamable HTTP), started by OneTool when it also has a `command`. An entry with a `command` and no `url` is a stdio server. An entry needs one or the other.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Include the server |
| `timeout_seconds` | `60` | Per-call timeout, up to 3,600; also how long OneTool waits for a started HTTP server to listen |
| `description` | none | One line the model reads first; `check-config` warns when an enabled server has none |
| `instructions` | none | Usage rules shown under the server's heading |
| `source` | none | Where the server comes from, for you |
| `fast_start` | top level | Override the top-level `fast_start` |
| `mode` | top level | `code` or `proxy` |
| `proxy_tools` | all kept | Tools to list to the client, by name or `*` pattern; implies `mode: proxy`, so `check-config` warns when both are set. When the client lists tools, each proxy-mode server has at most 10 seconds, or its `timeout_seconds` if shorter, to answer; a slower one is left out of that listing with a warning in status |
| `listing` | `compact` | How listed tools look: `compact`, `full` or `name` |
| `rename_tools` | `{}` | Published name or pattern to new name, before cleaning; first match wins and `*` carries the match. At most one `*` on each side, a `*` in the new name needs one in the pattern, and new names must be Python names that are not keywords |
| `include_tools` | all | Tools to keep, by name or `*` pattern |
| `exclude_tools` | none | Tools to hide, after `include_tools` |
| `tools` | `{}` | Changes per tool or pattern; see [tool entries](#tool-entries) |
| `include_tags`, `exclude_tags` | none | Filter tools by the server's tags |
| `share` | `gateway`; `client` when the server's `args`, `env` or `cwd` use `${ONETOOL_CLIENT}`, else `project` when they or `on_close` use `${ONETOOL_PROJECT}` | On a [shared gateway](../learn/operations.md#one-gateway-for-every-client): `gateway` (one instance for every client), `project` (one per project folder) or `client` (one per client). With `shared.enabled: false` it has no effect at run time, but it is still validated: `${ONETOOL_CLIENT}` needs `client`, and `${ONETOOL_PROJECT}` refuses `gateway` |

**Stdio only:**

| Key | Default | Meaning |
| --- | --- | --- |
| `command` | required | Executable name, found on PATH, or a path relative to the folder of the config file that declares it, or starting `~/`. `check-config` warns when it is not found, because the MCP client's PATH may differ |
| `args` | `[]` | Arguments, passed without a shell |
| `cwd` | the config's folder; the project folder for `share: project` | The child's working folder, relative to the folder of the config file that declares it, or starting `~/`. A `share: client` server runs in a temporary folder per client: a subfolder of `cwd`, or without one of `runtime/<config>/work/`, removed with everything in it when that client's instance closes. An argument that names an existing file or folder in `cwd` is passed as its full path, so it is still found from the subfolder |
| `env` | `{}` | Extra environment variables for the child |
| `secrets` | none | Names of secrets, such as `[BRAVE_API_KEY]`, each passed to the child under its own name; the same as `env: {NAME: ${NAME}}`, and a name may not also be in `env` |
| `inherit_env` | `false` | `true` passes OneTool's whole environment to the child; a list of names (letters, digits and underscores, not starting with a digit), such as `[SSH_AUTH_SOCK]`, passes just those that are set, masked like secrets |
| `on_close` | none | Arguments for `command`, run without a shell when OneTool closes an instance normally, with its environment and folder, for at most 10 seconds; only the outcome is logged. See [browser servers](../learn/servers.md#browser-servers) |

**HTTP only:**

| Key | Default | Meaning |
| --- | --- | --- |
| `url` | required | HTTPS, or HTTP to a loopback address. No user, password or fragment. |
| `headers` | `{}` | Header values |
| `auth` | none | `oauth`, or `{type: oauth, scopes: [...]}` to choose scopes, or `{type: basic, username, password}`; not beside an `Authorization` header |
| `command` | none | Start this [local server](../learn/servers.md#a-local-http-server-onetool-starts) on first use and stop it with OneTool; `url` must then be `localhost`, `127.0.0.1` or `::1` |
| `args`, `cwd`, `env`, `secrets`, `inherit_env` | as for stdio | How `command` starts; only with `command`. Without `cwd`, the one process runs in `runtime/<config>/started/<server>/`, removed when it stops. `on_close` is for stdio servers only |

A tool's name is its published name after `rename_tools`, with hyphens as underscores and capitals in snake case. Patterns in `include_tools`, `exclude_tools`, `tools` and `proxy_tools` match that final name only. `proxy_tools` never shows a tool a filter hides. A rule or pattern that matches nothing is a status warning.

## Tool entries

Keys under `tools` are tool names or `*` patterns, without the server name; the first match applies.

| Key | Meaning |
| --- | --- |
| `description` | Replaces the server's description everywhere the model sees it, in full |
| `arguments` | Changes per argument; see below |
| `listing` | `compact`, `full` or `name`, for this tool in proxy mode |
| `code` | `false` keeps the tool out of Python; proxy mode only |
| `read_only`, `destructive` | Override the server's marks |
| `tags`, `meta` | Set the tool's tags and metadata |

Each argument takes `description`, a scalar `default`, `hide: true` (with a default when the server requires the argument, so the model never sets it), `required: true` and `examples`. `required` takes only `true`, and goes with neither `default` nor `hide`; `check-config` refuses both.

## Execution, session, logging, usage and sharing

| Key | Default | Range and meaning |
| --- | --- | --- |
| `execution.timeout_seconds` | `300` | Up to 3,600; one deadline for the whole execution |
| `execution.max_tool_calls` | `100` | 1 to 1,000 calls per execution |
| `execution.max_output_bytes` | `65536` | 1,024 to 1,048,576; larger results become a receipt |
| `execution.drain_seconds` | `5` | 0 to 60; how long reload, disable and restart let running calls finish |
| `session.max_memory_bytes` | `100000000` | 1,000,000 to 4,000,000,000; memory for each Python run, with sessions on or off |
| `session.enabled` | `true` | Keep Python sessions between `execute` calls |
| `session.idle_seconds` | `1800` | Up to 86,400; clear the session after this much idle time |
| `session.max_host_calls` | `100000` | 1 to 100,000 tool and helper calls in a session's life |
| `session.max_sessions` | `16` | 1 to 256 live [sessions](../learn/python.md#named-sessions), counting every client's; an idle one is replaced, a single-use one OneTool named first |
| `logging.level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, in any case; `ONETOOL_LOG_LEVEL` overrides it |
| `logging.file` | none | A log file path relative to the folder of the config file that sets it, or starting `~/`; `false` turns off a file an included config set, and `none` is an ordinary file name |
| `logging.format` | `text` | `text` or `json` |
| `usage.enabled` | `true` | `false` records no [usage counts](../learn/operations.md#usage-counts) |
| `usage.retention_days` | `7` | 1 to 366 |
| `shared.project_roots` | any folder | Folders a shared gateway's clients may work in; a project folder outside them is refused, and an empty list is a config error. Relative to the folder of the config file that sets them, or starting `~/` |
| `shared.enabled` | `true` | `serve` starts or attaches to one [shared gateway](../learn/operations.md#one-gateway-for-every-client); `false` runs a private gateway per client |
| `shared.instance_idle_seconds` | `1800` | Up to 86,400; a shared gateway closes a `project` or `client` instance after this much idle time |
| `shared.gateway_idle_seconds` | `600` | Up to 86,400; a shared gateway exits this long after its last request closes |

Changes to `execution`, `session`, `client_hints`, `logging.file` and `logging.format`, and to `shared` on a shared gateway, need a process restart; reload refuses them by name. Other changes apply on [reload](../learn/operations.md#reload-the-config).

## llm

Without an `llm` section, `ot_util.llm` does not exist. With one, Python code can [ask a model](../learn/python.md#ask-a-model):

```yaml
version: 4
servers: {}
llm:
  type: anthropic
  model: claude-haiku-5-5
  api_key: ${ANTHROPIC_API_KEY}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `type` | required | `openai`, `anthropic` or `openrouter` |
| `model` | required | The model ID, sent as written, such as `claude-haiku-5-5`, `gpt-5-mini` or `openai/gpt-5-mini` |
| `api_key` | required | A `${NAME}` reference to the secrets file; a literal key, or a name set in the config's `env`, fails validation |
| `thinking` | none | `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`. Left out, nothing is sent and the model's default applies |
| `base_url` | the provider's | Another `https://` address for the same API, such as a proxy. `http://` only for `localhost`, `127.0.0.1` or `[::1]`, such as a local OpenAI-compatible server under `type: openai`, since the key goes with every request |
| `timeout_seconds` | `60` | 1 to 600, for one call |
| `max_input_chars` | `100000` | 1 to 2,000,000 characters of prompt plus data; a larger call is refused before anything is sent |
| `max_output_tokens` | `4096` | 1 to 200,000; the reply limit, thinking included |
| `max_calls` | `10` | 1 to 100 `ot_util.llm` calls per execution; each also counts toward `execution.max_tool_calls` |

`check-config` validates the section without a network call. Status shows the type, model, thinking level and the `base_url` host, never the key. The gateway keeps one connection to the provider and replaces it on reload.

## Sandbox escapes

`ot_util` holds the functions that reach outside the sandbox, such as `ot_util.llm`; see [ways out of the sandbox](../learn/python.md#ways-out-of-the-sandbox). Without this section, code may call each one whose own requirement is configured, as `llm` needs the `llm` section. `include_tools` and `exclude_tools` take the same `*` patterns and rules as a server's:

```yaml
version: 4
servers: {}
ot_util:
  include_tools: [llm]
```

| Key | Default | Meaning |
| --- | --- | --- |
| `include_tools`, `exclude_tools` | all allowed | `*` patterns of the functions code may call |
| `max_image_bytes` | `5242880` (5 MiB) | The largest image `ot_util.read_image` sends back to the client; a larger one stays a named placeholder. Stored images have no size limit of their own |
| `max_images_bytes` | `104857600` (100 MiB) | The most `runtime/<config>/images/` may hold; `ot_util.write_image` refuses a write past it, and nothing there is deleted for you |

A function they refuse is turned down before the code runs, with the key named, and is left out of `help("ot_util")` and `describe_tool`. A pattern that matches no function is a status warning. Mode, `code` and description settings do not apply: the client never sees these functions.

## Client hints

OneTool marks its own tools for Claude Code. `anthropic/alwaysLoad` keeps `execute` and `search` loaded in every request, and proxy-listed tools carry it too. OneTool's other tools wait behind Claude Code's tool search, which lists them by name and loads one when the model first needs it; from Python, `ot.help`, `ot.get_status` and `results` reach the same answers. `anthropic/maxResultSizeChars` on `execute` and `onetool_read_results` matches `execution.max_output_bytes` (up to 500,000), so a result OneTool has already bounded stays inline. `search`, `help`, `check`, `onetool_get_status` and `onetool_read_results` are marked read-only. Set `client_hints: false` to leave the hints out; a client's own `alwaysLoad` setting still wins.

## Environment references

`${NAME}` and `${NAME:-default}` work in arguments, `on_close` arguments, `env` values, header values, auth values and URLs. Keys and the rest of the YAML are taken literally.

- A reference resolves from the secrets file, then the top-level `env`, then the default. OneTool's environment is never read, so the config and its secrets file say everything.
- A top-level `env` value may itself use references; a cycle is a config error.
- A reference in `command` is a config error.
- `${` cannot be escaped, so a value cannot hold a literal `${`; pass such text through the secrets file or the top-level `env` with a reference to it.
- A missing variable fails by name, never showing a value, and `check-config` lists it.
- For a value bound to the login session or computer, list its name in the server's `inherit_env`.

[Security](../learn/security.md#what-gets-masked) lists which values are masked.

An unquoted number in arguments, `on_close` arguments, `env` values and header values is its text: `--port, 8080` passes `"8080"`. A `true` or `false` there is refused; write it in quotes, because YAML has several spellings of a boolean.

## OneTool's own variables

OneTool fills three names itself, for each server instance:

| Name | Value | Works in |
| --- | --- | --- |
| `${ONETOOL_PROJECT}` | The folder the client works in | A stdio server's arguments, `on_close` arguments, `env` values and the start of its `cwd` |
| `${ONETOOL_CLIENT}` | The client's ID | A stdio server's `env`, `args` and `cwd` |
| `${ONETOOL_PORT}` | A free loopback port | The `url` and `args` of an HTTP server OneTool starts |

None of the three may be defined in `env` or the secrets file, and none takes a `:-default`, because OneTool sets each one.

`${ONETOOL_PROJECT}` is for servers that take their root folder as an argument:

```yaml
version: 4
servers:
  files:
    command: mcp-server-filesystem
    args: ["${ONETOOL_PROJECT}"]
    share: project
```

With a private gateway it is the folder OneTool started in. On a [shared gateway](../learn/operations.md#one-gateway-for-every-client) it is each client's project folder, fixed for the instance's life. So the server needs `share: project` or `client`; `share: gateway` and HTTP servers are refused, because one instance serves every project. A server that uses it and sets no `share` gets `share: project`.

A client that sends no project folder gets an error from such a server, and no instance starts. An `ONETOOL_PROJECT` in OneTool's environment is ignored. The folder is never logged.

On a shared gateway, `${ONETOOL_CLIENT}` is the attach process's ID, made when it starts; on a private gateway there is one ID per process. It gives the server `share: client` unless it sets `share`. Another `share`, or the variable anywhere but a stdio server's `env`, `args` and `cwd`, is a config error, because one value belongs to one instance. It names a per-agent browser session, for one: see [browser servers](../learn/servers.md#browser-servers).

`${ONETOOL_PORT}` is chosen when OneTool [starts an HTTP server](../learn/servers.md#a-local-http-server-onetool-starts).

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

- `instructions` replaces the built-in instructions. OneTool still adds one line per enabled server, each enabled server's own `instructions` and a line naming the disabled servers. It also adds your [helper files'](../learn/python.md#helper-files) public functions.
- `descriptions` replaces the description of `execute`, `search`, `help`, `check`, `onetool_get_status`, `onetool_reload`, `onetool_manage_servers`, `onetool_read_results` or `onetool_manage_results`. The [`__ot` rule](../learn/ot-prefix.md) is part of the built-in `execute` description, so replacing that description replaces the rule too.
- `help_rules` replaces the list of rules the `help` overview shows. The model reads it only when it calls `help`, so it suits longer guidance than the instructions, which every session pays for.

Both are sent as written. The built-in texts show the call form with a made-up server, `await foo.<tool>(arg=value)`, and say so; the server lines give the real names. `examples/prompts.yaml` in the checkout holds the built-in texts, and a test keeps it current. Copy it beside your config, include it and edit what you want:

```yaml
version: 4
include: [prompts.yaml]
servers: {}
```

A change reaches the client after `onetool_reload` and a reconnect.
