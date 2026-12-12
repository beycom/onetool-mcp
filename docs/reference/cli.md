# Command line

`onetool` has twelve commands: three run the gateway, three call it from a shell, and six set OneTool up and inspect it. Every one of them runs locally; only the gateway connects to servers, and only when a tool needs one.

| Command | Does |
| --- | --- |
| `onetool init` | Write a starter config and a `.gitignore` for its folder, then print its absolute path and the next commands to run. Never overwrites a file unless you pass `--force`, which keeps a backup and names it. |
| `onetool check-config` | Validate the config and every `${NAME}` reference, then list each server with the variables and login it needs, the file it comes from when that is an include, and the gateway's URL. The report goes to stdout, errors and warnings to stderr. Starts no server, opens no connection and reads no keyring. |
| `onetool start` | Run the config's gateway in the background, wait until it answers and print its URL. With the gateway already running it says so and exits with 0. See [keep the gateway running](../learn/operations.md#keep-the-gateway-running). |
| `onetool serve` | Run the gateway in the foreground: it serves MCP over HTTP on `127.0.0.1:<gateway.port>` at `/mcp`, names its URL on stderr, and runs until SIGINT or SIGTERM. The form for launchd and for debugging. |
| `onetool stop` | Stop the config's gateway and wait up to 30 seconds for it to exit; its servers close and run `on_close` first. With none running it says so. |
| `onetool connect` | Print what an MCP client needs: the URL, the `Authorization` header and a line for your shell profile that reads the token into `ONETOOL_TOKEN`. It creates the token on first use and never prints it unless you pass `--show-token`. See [the token](../learn/operations.md#the-token). |
| `onetool status` | Print what is connected and what is running; `--detail full` adds tool usage. It asks the gateway and never starts one; with none running it says so, and each server is `not started`. See [what is connected](../learn/operations.md#what-is-connected-and-what-is-running). |
| `onetool execute` | Run Python as the `execute` tool does and print the result; see [calls from a shell](#calls-from-a-shell) |
| `onetool search QUERY` | Find tools by task, as the `search` tool does |
| `onetool info [QUERY]` | Show servers, or one server or tool, as the `help` tool does; `--detail full` adds the config, versions and Python sandbox limits |
| `onetool help [COMMAND]` | Print the usage, or one command's, as `--help` does; reads no config |
| `onetool secrets` | Manage the encrypted secrets file: `init`, `set NAME`, `unset NAME`, `encrypt`, `audit` and `rotate`. `onetool secrets ACTION --help` describes each. See [Security](../learn/security.md#secrets). |

`onetool --version` prints the version and `onetool --help` the commands; neither reads a config. A command that calls an MCP tool takes the tool's name; `info` is the one exception, because `help` means usage in a CLI.

## Options

| Option | Commands | Default |
| --- | --- | --- |
| `--config PATH` | Every command except `help` | `$ONETOOL_CONFIG`, else `.onetool/onetool.yaml` in the current folder |
| `--secrets PATH` | `check-config`, `serve`, `start`, `stop`, `connect`, `status`, `execute`, `search`, `info` | `secrets.yaml` beside the config, when it exists |
| `--secrets PATH` | `secrets` commands | `secrets.yaml` beside the config |
| `--client ID` | `connect` | None. Adds `?client=ID` to the URL; see [who a client is](../learn/operations.md#who-a-client-is) |
| `--project [DIR]` | `connect` | None. Adds the folder to the URL, percent-encoded; `DIR` defaults to the current folder. See [project folders](../learn/operations.md#project-folders) |
| `--show-token` | `connect` | Off. Print the token itself in the header line, for a client that cannot read the environment |
| `--rotate` | `connect` | Off. Replace the token; only while the gateway is stopped |
| `--force` | `init` | Off |
| `--detail summary\|full` | `status`, `info` | `summary` |
| `-c CODE`, `-f FILE` | `execute` | The code on stdin |
| `--session NAME` | `execute` | `$ONETOOL_SESSION`, else none: each call runs in a session of its own, starts with no names and keeps none, and calls run side by side |
| `--project DIR` | `execute`, `search`, `info` | The current folder |

A missing config is an error that names the path. OneTool does not search parent folders or load `.env` files.

## Calls from a shell

`execute`, `search` and `info` let an agent with a shell, a script or you at a terminal use the running gateway without an MCP client entry:

```sh
onetool execute -c 'return await alpha.add(a=1, b=2)'
onetool execute --session work -f job.py
echo 'return 1 + 1' | onetool execute
onetool search "add two numbers"
```

`await` may be left out in code that never uses it, so `onetool execute -c 'alpha.add(a=1, b=2)'` works too ([details](../learn/python.md#call-tools)).

OneTool's admin tools, such as `onetool_manage_servers` and `onetool_reload`, are not commands.

### Where a call runs

Each call goes to the config's running [gateway](../learn/operations.md#one-gateway-for-every-client), at the port the config names and with the token from its file, so it needs no URL or header. Calls from one project folder are one client, so they reuse that client's warm servers. Each call adds the command's own start-up to the tool's time, so batch work in one `execute` rather than many shell calls.

No call starts a gateway. With none running:

- `execute` exits with 3 and says to run `onetool start`.
- `search` and `info` answer in their own process from each server's saved tool list, starting no server, and name a server with no saved list as not read yet.

The commands introduce themselves to the gateway as `onetool-cli`, the name its logs and status show. `--project` is the folder `${ONETOOL_PROJECT}` names.

When the gateway runs another OneTool version than the command, the command says so on stderr and names `onetool stop` and `onetool start`.

### What a call prints

The result goes to stdout as the MCP tool returns it: the returned value, as JSON for a dict or list, or the receipt with a `handle` and file `path` for a large result, whose `preview` is the start of the returned value. JSON from `execute`, `search`, `info` and `status` is indented when stdout is a terminal and one line otherwise.

`print` output, errors and diagnostics go to stderr, and so do session notices such as `[Python session w1 created.]`.

### Sessions

Without `--session`, a call runs in a Python session of its own that ends with it, so it starts with no names and keeps none, and parallel calls run at the same time. Such a session never counts toward or replaces one at `session.max_sessions`.

With `--session`, calls share that [named session](../learn/python.md#named-sessions) and run beside other callers, so give each parallel caller its own name.

### Interrupting a call

Ctrl-C cancels the execution on the gateway. Its outcome is then unknown, and nothing is retried.

## Exit codes

| Exit | Meaning |
| --- | --- |
| 0 | Normal exit |
| 1 | A runtime failure, such as a log file that cannot be opened or a port that another program holds; `serve` prints `gateway failed:` with a redacted message, and `start` prints why the gateway did not start. For `connect --rotate`: the gateway is running. For `init`: the config exists and `--force` was not given. For `execute`, `search` and `info`: the tool or the Python failed, with the error on stderr; an unexpected error prints `call failed:` with its type. |
| 2 | Bad arguments or config; `check-config` also exits 2 when a variable is unset |
| 3 | `execute`: no gateway runs for the config. `stop`: the gateway did not exit in time. `execute`, `search`, `info`, `status` or `stop`: what listens on the port refused this config's token, so nothing ran; or the gateway could not be reached, or gave no answer within `execution.timeout_seconds` plus 30 seconds (10 seconds for `status`). A call that may have started has an unknown outcome. |
| 130 | `execute`, `search` or `info` was interrupted; the call's outcome is unknown |

## Environment

| Variable | Effect |
| --- | --- |
| `ONETOOL_CONFIG` | The config path when `--config` is not given |
| `ONETOOL_SESSION` | The named session for `onetool execute` when `--session` is not given |
| `ONETOOL_LOG_LEVEL` | Overrides `logging.level`; see [logs](../learn/operations.md#logs) |
