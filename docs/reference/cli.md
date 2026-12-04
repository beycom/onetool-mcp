# Command line

`onetool` has seven commands. Every one of them runs locally; only `serve` and the three calls connect to servers, and only when a tool needs one.

| Command | Does |
| --- | --- |
| `onetool init` | Write a starter config and a `.gitignore` for its folder. Never overwrites a file unless you pass `--force`, which keeps a backup and names it. |
| `onetool check-config` | Validate the config and every `${NAME}` reference, then list each server with the variables and login it needs. Starts no server, opens no connection and reads no keyring. |
| `onetool serve` | Run the gateway over stdio for an MCP client. Give the client this command. With `--shared` it serves every client over local HTTP instead, and with `--attach` it relays its client to that shared gateway; see [one gateway for every client](../learn/operations.md#one-gateway-for-every-client). |
| `onetool run` | Run Python as `execute` does and print the result; see [calls from a shell](#calls-from-a-shell) |
| `onetool search QUERY` | Find tools by task, as the `search` tool does |
| `onetool help [QUERY]` | Show servers, or one server or tool, as the `help` tool does |
| `onetool secrets` | Manage the encrypted secrets file: `init`, `set NAME`, `unset NAME`, `encrypt`, `status`, `audit` and `rotate`. See [Security](../learn/security.md#secrets). |

`onetool --version` prints the version and `onetool --help` the commands; neither reads a config.

## Options

| Option | Commands | Default |
| --- | --- | --- |
| `--config PATH` | `init`, `check-config`, `serve`, `run`, `search`, `help` | `$ONETOOL_CONFIG`, else `.onetool/onetool.yaml` in the current folder |
| `--secrets PATH` | `check-config`, `serve`, `run`, `search`, `help` | `secrets.yaml` beside the config, when it exists |
| `--secrets PATH` | `secrets` commands | `.onetool/secrets.yaml` |
| `--shared` | `serve` | Off. Serve every client over HTTP on `127.0.0.1`; one per config. |
| `--attach` | `serve` | Off. Use the running shared gateway, or serve privately when none runs. |
| `--force` | `init` | Off |
| `-c CODE`, `-f FILE` | `run` | The code on stdin |
| `--session NAME` | `run` | `$ONETOOL_SESSION`, else none: each call starts with no names, and calls from one folder queue |
| `--project DIR` | `run`, `search`, `help` | The current folder |

## Calls from a shell

`run`, `search` and `help` let an agent with a shell, a script or you at a terminal use OneTool without an MCP connection:

```sh
onetool run -c 'return await alpha.add(a=1, b=2)'
onetool run --session work -f job.py
echo 'return 1 + 1' | onetool run
onetool search "add two numbers"
```

Each call goes to the [shared gateway](../learn/operations.md#one-gateway-for-every-client) for the config, when one runs, over the gateway's normal endpoint. Calls from one project folder are one client, so they reuse that client's warm servers: a call costs a few milliseconds plus the tool's own time, on top of the command's start-up of about half a second. With no shared gateway, the call runs once in the command's own process and says so on stderr; that pays the gateway's full start-up and every server's.

The result goes to stdout as the MCP tool returns it: the returned value, as JSON for a dict or list, or the receipt with a `handle` and file `path` for a large result. `print` output, errors and diagnostics go to stderr. Without `--session`, a call clears the project folder's session before it runs, so it keeps no names for the next call; two such calls from one folder run one after the other. With `--session`, calls share that [named session](../learn/python.md#named-sessions) and run beside other callers, so give each parallel caller its own name. Other session notices, such as `[Python session w1 created.]`, go to stderr with the print output; the reset a call without `--session` asks for is not reported. With no shared gateway, only warnings and errors from the run's own gateway reach stderr. The commands introduce themselves to the gateway as `onetool-cli`, the name its logs and status show. `--project` is the folder `${ONETOOL_PROJECT}` names.

Ctrl-C cancels the execution on the gateway. Its outcome is then unknown, and nothing is retried. OneTool's admin tools, such as `onetool_servers` and `onetool_reload`, are not commands.

A missing config is an error that names the path. OneTool does not search parent folders or load `.env` files. MCP clients start servers from folders of their own choosing, so give `serve` an absolute `--config` path.

## Exit codes

| Exit | Meaning |
| --- | --- |
| 0 | Normal exit |
| 1 | Runtime failure, such as a log file that cannot be opened, a second `--shared` gateway for one config, or an `--attach` to a shared gateway of another version; the gateway prints `gateway failed:` with a redacted message |
| 2 | Bad arguments or config; `check-config` also exits 2 when a variable is unset |
| 3 | `run`, `search` or `help` cannot reach the running shared gateway, it runs another version, or it gave no answer within `execution.timeout_seconds` plus 30 seconds; a call that may have started has an unknown outcome |
| 130 | `run`, `search` or `help` was interrupted; the call's outcome is unknown |

For `run`, `search` and `help`, exit 1 means the tool or the Python failed, with the error on stderr.

## Environment

| Variable | Effect |
| --- | --- |
| `ONETOOL_CONFIG` | The config path when `--config` is not given |
| `ONETOOL_SESSION` | The named session for `onetool run` when `--session` is not given |
| `ONETOOL_LOG_LEVEL` | Overrides `logging.level`; see [logs](../learn/operations.md#logs) |
