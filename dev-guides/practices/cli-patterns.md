# CLI patterns

`src/onetool/cli.py` uses argparse. The commands are `onetool --version`, `onetool serve`, `onetool start`, `onetool stop`, `onetool connect`, `onetool check-config`, `onetool init`, `onetool status`, `onetool help [COMMAND]` (usage, as `--help` prints it), `onetool secrets init|set|unset|encrypt|audit|rotate`, and the calls `onetool execute`, `search` and `info`, which are MCP clients of the running gateway (`serving.call`); with none running, `search` and `info` answer once in process (`gateway.lookup_once`) and `execute` exits with 3. `--config` defaults to `$ONETOOL_CONFIG`, then `.onetool/onetool.yaml` in the working folder and `--secrets` to `secrets.yaml` beside the config; nothing else is searched for.

Help and version exit without loading config. `check-config` and `init` never import the gateway, so they cannot launch a process, read the keyring or open an OAuth login; keep runtime imports after validation. `secrets` commands touch only the named file and its keyring identity, and take values from a prompt or a pipe, never from arguments.

`serve` speaks MCP over HTTP on `127.0.0.1`, and its diagnostics go to stderr; no command starts a gateway except `start` and `serve`. A command's result goes to stdout and everything else to stderr. Do not add progress bars, styled output, `.env` loading or parent-folder search.

Return 0 for orderly completion, 2 for arguments or config, 1 for a fatal runtime failure, which prints `gateway failed:` with a redacted message, and 3 when the gateway is not running, refuses the token or cannot be reached. Keep KeyboardInterrupt an orderly shutdown. Add CLI tests for any changed exit code or output.
