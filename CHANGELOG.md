# Changelog

## 4.0.0rc1, local candidate

OneTool is a small MCP gateway. One YAML file names the MCP servers you already use, and the model calls their tools from Python through FastMCP CodeMode.

### Configuration

- One YAML file, `version: 4`, with local (stdio) and hosted (HTTP) servers, `${NAME}` references and local includes. A `url` makes a server HTTP and a `command` alone makes it stdio, so there is no transport key. A reference reads the secrets file and the config's `env`, never OneTool's environment, so a config works the same on any computer. `secrets: [BRAVE_API_KEY]` passes named secrets to one server under their own names, and `inherit_env: [names]` passes session values such as `SSH_AUTH_SOCK`. With no `--config`, OneTool uses `$ONETOOL_CONFIG`, else `.onetool/onetool.yaml`; `onetool init` writes to the same file.
- `onetool init` writes a described starter and a `.gitignore` for the folder, prints the absolute config path and a `claude mcp add` line, and exits with 1 when the config exists. Every command, option and `secrets` action has help text, and `secrets set` keeps a piped value's spaces, removing only the line ending. `onetool check-config` reports every unset variable and what each server needs, warns about missing descriptions, settings with no effect, a command not found and a server named like a Python builtin, and says each problem in plain words with its file, line and key, naming the nearest valid key. Unquoted numbers in `args`, `env`, `on_close` and headers are their text, and `logging.level` takes any case.
- An encrypted secrets file beside the config, managed with `onetool secrets init`, `set`, `unset`, `encrypt`, `audit` and `rotate`, with each file's key in the system keyring. The commands find the file beside the config `--config` or `$ONETOOL_CONFIG` names.
- `${ONETOOL_PROJECT}` names the folder the client works in, for servers that take their root folder as an argument.
- Every setting with a unit names it (`timeout_seconds`, `idle_seconds`, `max_memory_bytes`), and `logging.file: false` turns off a log file an included config set.
- OAuth sign-in (`auth: oauth`) through the system keyring, opened when you enable the server, and Basic auth built from two values; an upstream receives only its own entry's headers and login.

### Finding and calling tools

- `search` returns the exact call line for each hit, with required arguments, a few optional ones, what Python receives and the read-only and destructive marks, in a reply of about 4,000 characters. A hit leaves out `returns` when the tool declares none, and `help` states that default once. A call line falls back to `call_tool` when an argument is a Python keyword such as `from`. Words match in any script, and a description is not cut at "e.g.". `help` shows servers, one server or one tool, at the same detail levels.
- `execute` runs Python in a persistent session: a call that names none gets a new session and its name, and passing that name keeps the names until a limit, a reload or `reset`. A function kept from an earlier call can call any configured server; a server the current code does not name has its tools read on first use. Calls take keyword or positional arguments; `call_tools` runs bounded batches.
- Too many positional arguments, or an argument given by position and keyword, stop a dot call before anything runs, under the name as written: `alpha.add takes at most 2 arguments, in this order: a, b`. Positional arguments count toward the required ones in preflight, and `check` reports the same.
- A mistyped OneTool name stops the run before anything runs, with close names: `ot.serch`, `results.reed`, `helpers.lod`, `set_formt` or `call_tol`. `dir(server)` points to `ot.list_tools`, and a tool named without a call, as `alpha.add.__doc__` or `f = alpha.add`, says to call it or use `ot.describe_tool`. `check` reports the same.
- Mistakes in tool names, arguments and call form stop the run before anything runs, with the right form in the error, and `check` reviews code without running it.
- An `execute` reply with print output, a notice or a chosen format is sent as text only, so a client that shows structured content alone, such as Claude Code, still shows the prints, the notices and the format.
- A tool that declares a scalar, string or list result returns that value to Python, and `search` and `help` show its type.
- `ot.parse(value)` turns a text tool result into Python data: a JSON string, JSON lines as a list, or an MCP content envelope's text. Anything else comes back unchanged; it never raises and is not a tool call.
- `await` is optional in code that never uses it: OneTool awaits each tool call and saved `async def` function where it stands, in order, before anything runs. In code that awaits, a statement that is just a call is awaited too.
- `__ot` in a message directs that work through OneTool in one `execute`: exact code runs unchanged, a named tool is called without a search, and several directives run in order. The rule is part of the `execute` description. A submission that still starts with `__ot` or is wrapped in backticks runs as if they were not there.
- Helper files: `*.py` files in `helpers/` beside the config run into the Python session when code calls `helpers.load("<pattern>")`, before the rest of the code, so their functions are there without pasting them again. `helpers.list(pattern)` shows each file's functions without loading. A load is checked before anything runs, and an error inside a helper names its file. `helpers` is a reserved server name.
- `ot_util.llm(prompt, data, schema)` asks the model in a new `llm` config section (`openai`, `anthropic` or `openrouter`) to extract, classify or rank data the code already has; logs and usage never hold the prompt, data, reply or key. `ot_util` holds the ways out of the sandbox, apart from the agent's `ot`, and a top-level `ot_util` section allows or refuses each with `include_tools` and `exclude_tools`.
- Sessions are reached by name only, so an agent and its subagents on one connection never share names or wait for each other; passing a name to `execute(session=...)` or `onetool execute --session` shares that session.
- `accept_upstream_tool_names: true` runs a Python call written with a tool's upstream name, or its server's name twice, when it means exactly one tool, with a notice naming the right call.
- `argument_detail: full` lists every argument in search hits, with its type, whether it is required or its default, and its meaning.
- `help` and `describe_tool` describe OneTool's own Python functions, read from the code: `help("ot")` and `help("results")` list them, and one name such as `ot.search`, `results.query`, `call_tools` or `set_format` gives its call line, defaults, return type and description. An unknown `ot.` or `results.` name lists close ones.
- The `ot` namespace (`ot.search`, `ot.help`, `ot.list_tools`, `ot.describe_tool`, `ot.list_servers`, `ot.get_status`, `ot.get_usage`) answers lookups inside Python.
- Results over the inline cap are saved under `runtime/<config>/results/` beside the config and come back as a receipt with a handle, read with `onetool_read_results` (marked read-only) or `results` in Python. `onetool_manage_results` deletes or purges them; `results.write` and `results.append` are Python only. A large `results.write` is prepared off the event loop, an append keeps the handle's owner, and an evicted or deleted handle says which.
- A receipt for a dict or list carries an `outline` of its keys, types and sizes (a list's length and first record's keys), with a 512-byte preview beside it, so a query needs no second look. A text receipt is unchanged.

### Shaping what the model sees

- A tool's name is its published name, cleaned for Python (hyphens to underscores, capitals to snake case), and never depends on the server's other tools. `rename_tools` renames by the published name first: `"confluence-*": "*"` turns `confluence-search-comments` into `conf.search_comments()`. `include_tools` and `exclude_tools` keep and hide tools, and `tools` takes `*` patterns and can rewrite descriptions and arguments; all match the final name. An argument rule FastMCP cannot apply, `required` with a `default` or with `hide`, is a config error.
- Proxy mode lists chosen tools to the client for direct calls, compact by default, so images arrive as images and calls pass the client's approval. `code: false` keeps a tool out of Python.
- `client_hints` marks OneTool's tools for Claude Code: `execute` and `search` always loaded, the others found through Claude Code's tool search when first needed, and results OneTool has bounded kept inline. Set it to `false` to leave the hints out.
- `instructions` and `descriptions` replace OneTool's built-in prompts, sent as written; `examples/prompts.yaml` holds the defaults. The built-in texts show the call form with a made-up server, `await foo.<tool>(arg=value)`, and say so. The instructions list the enabled servers and name the disabled ones on one line. They also list your helper files' public functions.

### Running it

- Sharing is on by default: the first `onetool serve` for a config starts a shared gateway in the background and every client attaches to it. Each config file has its own gateway and its own `runtime/<config>/` folder, so two configs in one folder never share one. It exits `shared.gateway_idle_seconds` (10 minutes) after its last client leaves; `shared.enabled: false` runs a private gateway per client with the same registration. A newer OneTool replaces an older idle gateway. `onetool serve --shared` runs the gateway by hand.
- `share` (`gateway`, `project` or `client`) decides how many instances of a server a shared gateway runs. It defaults to `gateway`; a server whose launch uses `${ONETOOL_CLIENT}` gets `client`, and one that uses `${ONETOOL_PROJECT}` gets `project`. A client that exits or is killed is seen within seconds, and its `client` instances close.
- An HTTP server with a `command` is started on first use and stopped with OneTool. Without `cwd` it runs in `runtime/<config>/started/<server>/`, removed when it stops. `${ONETOOL_PORT}` gives it a free port.
- A `share: client` stdio server runs in its own temporary folder per client, under `runtime/<config>/work/` unless it sets `cwd`. `${ONETOOL_CLIENT}` names the client in a `share: client` server's `env`, `args` or `cwd`, and `on_close` runs a command when an instance closes: one agent-browser session per agent, closed with it. The docs give tested configs for Playwright, agent-browser and Chrome DevTools.
- A private `onetool serve` and an attached one stop cleanly on SIGTERM, running each server's `on_close`.
- `onetool execute`, `onetool search` and `onetool info` make the same calls from a shell, for subagents and scripts.
- A shared gateway records a hash of its config files. An idle one serving an edited config is replaced on the next call; one with clients connected warns. `onetool stop` stops it, running each server's `on_close`.
- `onetool_get_status` returns a short summary by default: role, clients, server states, the Python session and the last failure. `detail: "full"` and `ot.get_status("full")` give the whole report. From a shell, `onetool status --detail full` adds usage and `onetool info --detail full` the config, versions and Python sandbox limits.
- `onetool status` and `onetool_get_status` show what is connected and what is running: this process's role, the shared gateway, its clients, and each server's instances. `onetool status` is not activity: it leaves the idle-exit countdown where it was.
- `onetool_get_status`, `onetool_manage_servers` (enable, disable, restart, refresh) and `onetool_reload` operate the gateway without editing the config; `help` and `onetool_get_status` read server state and detail.
- Fast start keeps a cache of each server's tool list, so a start contacts no server until a tool is called. A reload drops the saved list of every server whose entry changed, so an `env` edit that changes a server's tools takes effect at once.
- Usage counts per UTC day, with suggestions for which tools to list or unlist.
- A client's `logging/setLevel` sets the level of OneTool's own log; a shared gateway ignores it, so one client cannot change the log for everyone.
- One readable log line per event, to stderr and optionally a rotating file, never with code, arguments, results or secret values. Several processes can share one config folder.
- A call whose outcome is unknown is reported as unknown and never replayed. A call still running when the code ends, whether started without `await` or left by a failed `asyncio.gather`, is stopped and named as unfinished with an unknown outcome.
- `just benchmark` measures listing size, tokens, start-up, call overhead and memory, on the fixtures or your own config.

### Packaging

A pure Python wheel with a uv-based installer, a self-contained executable for macOS arm64, and the `ot` agent skill in `skills/ot`.
