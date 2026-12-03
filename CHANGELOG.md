# Changelog

## 4.0.0rc1, local candidate

OneTool is a small MCP gateway. One YAML file names the MCP servers you already use, and the model calls their tools from Python through FastMCP CodeMode.

### Configuration

- One YAML file, `version: 4`, with local (stdio) and hosted (HTTP) servers, `${NAME}` references and local includes. With no `--config`, OneTool uses `.onetool/onetool.yaml`.
- `onetool init` writes a described starter and a `.gitignore` for the folder. `onetool check-config` reports every unset variable and what each server needs, warns about missing descriptions and settings with no effect, and names the nearest valid key.
- An encrypted secrets file beside the config, managed with `onetool secrets init`, `set`, `unset`, `encrypt`, `status`, `audit` and `rotate`, with each file's key in the system keyring.
- OAuth sign-in through the system keyring, opened only when you enable the server (`needs_login` until then), and Basic auth built from two values.

### Finding and calling tools

- `search` returns the exact call line for each hit, with required arguments, a few optional ones, what Python receives and the read-only and destructive marks, in a reply of about 4,000 characters. `help` shows servers, one server or one tool, at the same detail levels.
- `execute` runs Python in a persistent session: names survive between calls until a limit, a reload or `reset`. Calls take keyword or positional arguments; `call_tools` runs bounded batches.
- Mistakes in tool names, arguments and call form stop before anything runs, with the right form in the error. `check` reviews code without running it.
- The `ot` namespace (`ot.search`, `ot.help`, `ot.tools`, `ot.tool_info`, `ot.servers`, `ot.status`, `ot.stats`) answers lookups inside Python.
- Results over the inline cap are saved under `runtime/results/` beside the config and come back as a receipt with a handle, read with `onetool_results` or `results` in Python.

### Shaping what the model sees

- Tool names are cleaned for Python, and `rename` adds pattern rules. `allow_tools` and `tools` take `*` patterns and can rewrite descriptions and arguments.
- Proxy mode lists chosen tools to the client for direct calls, compact by default, so images arrive as images and calls pass the client's approval. `code: false` keeps a tool out of Python.
- `instructions` and `descriptions` replace OneTool's built-in prompts; `examples/prompts.yaml` holds the defaults.

### Running it

- `onetool_status`, `onetool_servers` (list, status, enable, disable, restart, refresh) and `onetool_reload` operate the gateway without editing the config.
- Fast start keeps a cache of each server's tool list, so a start contacts no server until a tool is called.
- Usage counts per UTC day, with suggestions for which tools to list or unlist.
- One readable log line per event, to stderr and optionally a rotating file, never with code, arguments, results or secret values. Several processes can share one config folder.
- A call whose outcome is unknown is reported as unknown and never replayed.
- `just bench` measures listing size, tokens, start-up, call overhead and memory, on the fixtures or your own config.

### Packaging

A pure Python wheel with a uv-based installer, a self-contained executable for macOS arm64, and the `ot` agent skill in `skills/ot`.
