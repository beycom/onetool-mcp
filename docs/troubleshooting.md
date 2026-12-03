# Troubleshooting

Start with `onetool check-config --config PATH`. A gateway that cannot start prints `gateway failed:` with the error type and a redacted message. It reports validation locations/categories or missing environment-variable names without printing rejected values. Exit 2 means arguments/config, exit 1 means fatal runtime failure, and exit 0 means an orderly command or shutdown.

## Missing tools or unavailable servers

Call `onetool_status`. If a server's tools are missing from search, inspect its state and last sanitized error. With [fast start](config.md#fast-start), a server's tools can come from its cache while the server itself is still `lazy`; `tools_from` says which. Discovery skips unavailable servers and names them under `unavailable`. Each server's tool list is read once, by the first search or by the first execution whose code names it (or any execution that computes a tool name), and kept until a change notice, reload, restart, enable or `refresh`. A tool the server added without a notice appears after `onetool_servers(action="refresh")`. A hung HTTP server can delay either by up to that server's `timeout_seconds`. Lower the timeout or set `enabled: false` for a flaky server. OneTool's own tools list never connects to an upstream.

States are disabled, lazy, connecting, ready, needs_login and error; only error and needs_login make the gateway `degraded`. Status includes observed tool counts, versions, process/config paths, timeouts and referenced environment-variable presence. It never opens an upstream connection.

The last error has the server name, exception type and redacted text, capped at about 300 characters. Check executable paths and working directories. Preserve virtualenv executable symlinks: their directory identifies the environment.

Raw upstream stderr is discarded because it can contain arguments, results or secrets. To see a server's startup stderr, run its configured command directly with the same cwd and environment. Review that output before sharing it. The gateway's own optional rotating log contains event categories and timings.

## Authentication

Check referenced variable names and whether they are set. A header and OAuth cannot be used together for one server. OAuth requires a supported secure system keyring; a mixed secure/plaintext chain is rejected. Keyring storage failure does not fall back to a file.

For credentials, prefer `${NAME}` references. Values of eight characters or more from the secrets file, the process environment, and literal server `env` and header values are masked in errors and logs; shorter values, defaults and values from the top-level `env` are not, so ordinary text stays readable. Payloads are never intentionally logged. Paths in status/logs are local diagnostics and can identify your account.

## Server controls and reload

`onetool_servers(action, name=None)` controls servers for this session. Actions are `list`, `status`, `enable`, `disable`, `restart` and `refresh`. List/status are read-only and open no connection. They show configured/session enabled, state, transport, tool count and sanitized errors, without arguments or credential values; empty fields are left out, and `status` adds the server's instructions and `renamed` map. Unknown names list configured names.

Enable connects immediately and reports a tool count; an already-ready server is unchanged. Disable removes that server from discovery, waits up to `execution.drain_seconds` (5 by default) for its calls, cancels the rest and closes its process. Calls to other servers continue. Toggles never edit YAML and reset on successful reload or gateway process restart. Interrupted outcomes are unknown and must not be replayed.

Restart validates the whole disk config first, refreshes only the named definition and reconnects it enabled for the session; with no name it restarts every enabled server the same way. Other connections/overrides stay intact; the response lists definitions needing reload and settings needing a gateway restart. The Python session is kept. Refresh rereads a server's tool list, or every enabled server's with no name. Invalid disk config changes nothing. Controls are serialized against reload.

`onetool_reload()` validates the complete candidate before draining all work and replacing all backends. Invalid config leaves connections and overrides untouched. A changed `logging.level` applies at once; changed execution, session, `client_hints`, `logging.file` and `logging.format` settings require a gateway process restart, and the error names them. A successful reload clears overrides, discards the Python session and reconnects lazily.

Client cancellation and shutdown propagate without a new tool response. Cancelling an admin drain reopens execution admission; only drain-initiated cancellations become unknown-outcome errors. Reconnect the gateway from the MCP client to restart the process.

## Reading the log

OneTool writes one readable line per event to stderr, and to a file when `logging.file` is set, such as `logging.file: runtime/logs/onetool.log` beside the config: time, level, event, then `key=value` fields. `onetool_status` shows the file and the current level under `config.logging`.

```text
2026-12-03 18:40:01.204 | INFO    | client_connected | pid=48211 | client=claude-code | client_version=2.1.0 | protocol=2026-07-28
2026-12-03 18:40:01.950 | INFO    | server_connected | server=github | transport=http | count=26 | duration=742ms | outcome=success
2026-12-03 18:40:02.011 | INFO    | tools_listed | count=17 | listed=github=2,context7=2 | left_out=notion:no answer in 10s | duration=802ms | outcome=success
2026-12-03 18:40:09.330 | INFO    | search | hits=6 | count=205 | duration=3ms
2026-12-03 18:40:12.114 | INFO    | tool_completed | request_id=7 | server=github | tool=get_latest_release | duration=410ms | outcome=success
2026-12-03 18:40:12.120 | INFO    | execution_completed | request_id=7 | tool=execute | duration=431ms | outcome=success
```

At `INFO` the log follows a session: the client, each server connecting (with its tool count and time) or failing (with a category) or needing a login, what was listed and what was left out, reloads and what they changed, searches (hit count, never the query), and every call. At `DEBUG` it adds each client request by method, the naming and listing steps, preflight refusals, session resets and refused logins. Calls made inside an execution carry that execution's `request_id`.

Turn detail on without a restart: set `logging.level: DEBUG` and call `onetool_reload`, set `ONETOOL_LOG_LEVEL=DEBUG` in the gateway's environment, or send the MCP `logging/setLevel` request from a client that offers it. `logging.format: json` writes one JSON object per line instead. Records never contain code, arguments, results, header values or env values, at any level. Set `logging.level: WARNING` to keep only failures.

## Large responses and memory

Use `onetool_results(action="inspect", handle=...)` and read/grep/query to recover the returned handle without rerunning the execution. You can also read the file path with your own tools. Check its byte count and SHA-256 if moving it elsewhere. Do not rerun the execution to recover output. Files are removed on orderly shutdown and can be evicted under the directory cap.

The inline cap and 16 MiB retention limit apply after upstream reception. They cannot prevent the MCP SDK's stdio line reader from repeatedly copying a large JSON-RPC line. That quadratic reassembly, rather than Monty or JSON parsing, caused the measured peak. A 20 MiB fixture response raised gateway peak RSS to about 1.39 GB on macOS arm64. Three consecutive calls retained 1,337,296, 1,337,536 and 1,337,536 KiB after collection and idle, so no linear growth was observed in that control. A large call can leave the process using roughly 1.3 GiB.

Prefer HTTP transport for servers returning large values: the isolated 20 MiB control used about 129 MiB over HTTP versus about 1.2 GB over stdio. Keep upstream responses smaller when possible. Restart the gateway to release retained memory. HTTP's upstream SSE-event cap does not bound application/json responses. This is an upstream limitation; OneTool does not add another receive pipeline.

A result over 16 MiB or a failed disk write returns an explicit no-replay message. A crashed process leaves its `runtime/results` folder until the next gateway start removes it (on Windows, delete it by hand).

## Diagnostic categories

Status includes overall `ok`/`degraded`, warnings, the effective config sources, referenced variable names/presence, versions/paths/log location, and measured sandbox imports/limits. No environment values are dumped. Status creates no upstream process, network connection or OAuth prompt; the first import check uses a short-lived sandbox probe and subsequent checks are cached.

Errors expose category and next action in result `_meta.onetool`, backend `failure`, or status `last_failure` when cancellation cannot return a response. Categories are `unavailable` (check the command/endpoint, then enable), `authentication` (check credentials/secure keyring), `timeout` (inspect target state and limits), `cancelled` and `outcome_unknown` (inspect target state, do not replay), `sandbox_limit` (reduce work or review limits), and `config` (validate config and exact schemas). A successful later call does not erase the most recent failure. The gateway never automatically retries a dispatched call.
