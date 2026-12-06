# CLI patterns

`src/onetool/cli.py` uses argparse. The commands are `onetool --version`, `onetool serve`, `onetool check-config`, `onetool init`, `onetool status`, `onetool stop`, `onetool help [COMMAND]` (usage, as `--help` prints it), `onetool secrets init|set|unset|encrypt|audit|rotate`, and the calls `onetool execute`, `search` and `info`, which are MCP clients of the shared gateway (`shared.call`) or run once in-process (`gateway.call_once`). `--config` defaults to `$ONETOOL_CONFIG`, then `.onetool/onetool.yaml` in the working folder and `--secrets` to `secrets.yaml` beside the config; nothing else is searched for.

Help and version exit without loading config. `check-config` and `init` never import the gateway, so they cannot launch a process, read the keyring or open an OAuth login; keep runtime imports after validation. `secrets` commands touch only the named file and its keyring identity, and take values from a prompt or a pipe, never from arguments.

`serve` speaks MCP over stdio: stdout carries protocol traffic and diagnostics go to stderr. Do not add progress bars, styled output, `.env` loading or parent-folder search.

Return 0 for orderly completion, 2 for arguments or config, 1 for a fatal runtime failure, which prints `gateway failed:` with a redacted message. Keep KeyboardInterrupt an orderly shutdown. Add CLI tests for any changed exit code or output.
