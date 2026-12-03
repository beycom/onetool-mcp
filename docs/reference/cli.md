# Command line

`onetool` has four commands. Every one of them runs locally; only `serve` connects to servers, and only when a tool needs one.

| Command | Does |
| --- | --- |
| `onetool init` | Write a starter config and a `.gitignore` for its folder. Never overwrites a file unless you pass `--force`, which keeps a backup and names it. |
| `onetool check-config` | Validate the config and every `${NAME}` reference, then list each server with the variables and login it needs. Starts no server, opens no connection and reads no keyring. |
| `onetool serve` | Run the gateway over stdio for an MCP client. Give the client this command. |
| `onetool secrets` | Manage the encrypted secrets file: `init`, `set NAME`, `unset NAME`, `encrypt`, `status`, `audit` and `rotate`. See [Security](../learn/security.md#secrets). |

`onetool --version` prints the version and `onetool --help` the commands; neither reads a config.

## Options

| Option | Commands | Default |
| --- | --- | --- |
| `--config PATH` | `init`, `check-config`, `serve` | `.onetool/onetool.yaml` in the current folder |
| `--secrets PATH` | `check-config`, `serve` | `secrets.yaml` beside the config, when it exists |
| `--secrets PATH` | `secrets` commands | `.onetool/secrets.yaml` |
| `--force` | `init` | Off |

A missing config is an error that names the path. OneTool does not search parent folders or load `.env` files. MCP clients start servers from folders of their own choosing, so give `serve` an absolute `--config` path.

## Exit codes

| Exit | Meaning |
| --- | --- |
| 0 | Normal exit |
| 1 | Runtime failure, such as a log file that cannot be opened; the gateway prints `gateway failed:` with a redacted message |
| 2 | Bad arguments or config; `check-config` also exits 2 when a variable is unset |

## Environment

| Variable | Effect |
| --- | --- |
| `ONETOOL_LOG_LEVEL` | Overrides `logging.level`; see [logs](../learn/operations.md#logs) |
