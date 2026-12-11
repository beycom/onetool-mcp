# Command line

`onetool` has ten commands: one serves an MCP client, three call OneTool from a shell, and six set it up and manage it. Every one of them runs locally; only `serve` and the three calls connect to servers, and only when a tool needs one.

| Command | Does |
| --- | --- |
| `onetool init` | Write a starter config and a `.gitignore` for its folder, then print its absolute path and a `claude mcp add` line for it. Never overwrites a file unless you pass `--force`, which keeps a backup and names it. |
| `onetool check-config` | Validate the config and every `${NAME}` reference, then list each server with the variables and login it needs, and the file it comes from when that is an include. The report goes to stdout, errors and warnings to stderr. Starts no server, opens no connection and reads no keyring. |
| `onetool serve` | Serve an MCP client over stdio; give the client this command. With sharing on (the default), it attaches the client to the config's shared gateway, starting one when none runs. With `shared.enabled: false`, it runs a private gateway. `--shared` runs the shared gateway itself; see [one gateway for every client](../learn/operations.md#one-gateway-for-every-client). |
| `onetool status` | Print what is connected and what is running; `--detail full` adds tool usage. It asks the shared gateway when one runs and never starts one; with none, each server is `not started`. See [what is connected](../learn/operations.md#what-is-connected-and-what-is-running). |
| `onetool stop` | Stop the config's shared gateway and wait up to 30 seconds for it to exit; its servers close and run `on_close` first. With none running it says so. |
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
| `--secrets PATH` | `check-config`, `serve`, `status`, `execute`, `search`, `info` | `secrets.yaml` beside the config, when it exists |
| `--secrets PATH` | `secrets` commands | `secrets.yaml` beside the config |
| `--shared` | `serve` | Off. Run the shared gateway, serving every client over HTTP on `127.0.0.1`; one per config. Plain `serve` starts it when sharing is on. |
| `--force` | `init` | Off |
| `--detail summary\|full` | `status`, `info` | `summary` |
| `-c CODE`, `-f FILE` | `execute` | The code on stdin |
| `--session NAME` | `execute` | `$ONETOOL_SESSION`, else none: each call runs in a session of its own, starts with no names and keeps none, and calls run side by side |
| `--project DIR` | `execute`, `search`, `info` | The current folder |

A missing config is an error that names the path. OneTool does not search parent folders or load `.env` files. MCP clients start servers from folders of their own choosing, so give `serve` an absolute `--config` path.

## Calls from a shell

`execute`, `search` and `info` let an agent with a shell, a script or you at a terminal use OneTool without an MCP connection:

```sh
onetool execute -c 'return await alpha.add(a=1, b=2)'
onetool execute --session work -f job.py
echo 'return 1 + 1' | onetool execute
onetool search "add two numbers"
```

`await` may be left out in code that never uses it, so `onetool execute -c 'alpha.add(a=1, b=2)'` works too ([details](../learn/python.md#call-tools)).

OneTool's admin tools, such as `onetool_manage_servers` and `onetool_reload`, are not commands.

### Where a call runs

With sharing on, each call goes to the config's [shared gateway](../learn/operations.md#one-gateway-for-every-client), over the gateway's normal endpoint. `execute` starts the gateway when none runs; `search` and `info` never do. With none running they answer in their own process from each server's saved tool list, starting no server, and name a server with no saved list as not read yet. Only `execute` and `serve` start anything. Calls from one project folder are one client, so they reuse that client's warm servers. Each call adds the command's own start-up to the tool's time, so batch work in one `execute` rather than many shell calls.

With `shared.enabled: false`, or when the gateway cannot start or runs another version, the call runs once in the command's own process. That pays the gateway's full start-up and every server's. A gateway that could not be used is named on stderr, and in its own process only warnings and errors from the run's gateway reach stderr.

The commands introduce themselves to the gateway as `onetool-cli`, the name its logs and status show. `--project` is the folder `${ONETOOL_PROJECT}` names.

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
| 1 | A runtime failure, such as a log file that cannot be opened or a second `--shared` gateway for one config; the gateway prints `gateway failed:` with a redacted message. For `init`: the config exists and `--force` was not given. For `execute`, `search` and `info`: the tool or the Python failed, with the error on stderr; an unexpected error prints `call failed:` with its type. |
| 2 | Bad arguments or config; `check-config` also exits 2 when a variable is unset |
| 3 | `stop`: the gateway did not exit in time. `execute`, `search`, `info` or `status`: the running shared gateway could not be reached, refused the request, or gave no answer within `execution.timeout_seconds` plus 30 seconds (10 seconds for `status`). A call that may have started has an unknown outcome. |
| 130 | `execute`, `search` or `info` was interrupted; the call's outcome is unknown |

## Environment

| Variable | Effect |
| --- | --- |
| `ONETOOL_CONFIG` | The config path when `--config` is not given |
| `ONETOOL_SESSION` | The named session for `onetool execute` when `--session` is not given |
| `ONETOOL_LOG_LEVEL` | Overrides `logging.level`; see [logs](../learn/operations.md#logs) |
