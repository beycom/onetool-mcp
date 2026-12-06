# Run OneTool

This page shows how you, or your agent, can watch OneTool and change it while it runs. Check its status, turn servers on and off, reload the config, and read usage counts and logs. None of it edits the config file.

OneTool runs as a child of your MCP client, one process per client session. With sharing on, the default, that process relays to one [shared gateway](#one-gateway-for-every-client) that runs the servers.

## See what's going on

`help` with no query is the quick look: every server's state, mode, description, tool count and any error. On a real 12-server set-up it is 2,140 bytes ([benchmarks](../results/benchmarks.md)).

`onetool_get_status` shows what is connected and what is running. It reports the overall state (`ok` or `degraded`), warnings, the last failure, each server's state and instances, and the Python session. `detail: "full"` is the whole report:

```json
{"tool": "onetool_get_status", "arguments": {"detail": "full"}}
```

It adds each server's tool count, mode and timeouts, which `${NAME}` variables are set (never their values), the sandbox limits and modules, versions, paths and recent usage. Neither tool starts a server or opens a connection.

A server is `lazy`, `connecting`, `ready`, `error`, `needs_login` or `disabled`; [tools](../reference/tools.md) says what each state means. Only `error` and `needs_login` make the gateway `degraded`.

## Turn servers on and off

`onetool_manage_servers` changes one server for the current session:

```json
{"tool": "onetool_manage_servers", "arguments": {"action": "refresh", "name": "alpha"}}
```

Its actions are `enable`, `disable`, `restart` and `refresh`; [tools](../reference/tools.md) says what each does. To read a server's state, use `onetool_get_status`; for one server's detail, `help` with the server's name, and `"detail": "names"` to list its tools by name only.

Disable and restart let that server's running calls finish for up to `execution.drain_seconds` (5 by default), then cancel the rest. A cancelled call's outcome is unknown, so don't repeat it. Calls to other servers carry on.

These changes last until the next reload or process restart. To make one permanent, set `enabled: false` in the config.

## Reload the config

`onetool_reload` rereads the config file and applies it. It validates the whole file first, so an invalid file changes nothing. Then it drains running work the same way, replaces every server connection, and clears the Python session and the session's server toggles. The reply lists the servers added, removed, changed and in error.

A changed `logging.level` applies at once. These changes need a process restart, and reload refuses them by name:

- `execution`, `session` and `client_hints` settings;
- `logging.file` and `logging.format`;
- `shared` settings, on a shared gateway.

To restart a private gateway, reconnect OneTool from your client. A shared gateway outlives its clients: stop it with `onetool stop`, and the next client starts a new one.

When a reload or a server action changes what the client lists, the reply says `client_reconnect_required: true` and OneTool notifies the client. Clients differ in whether they reread the list, so reconnect to be sure. The same applies to changed server lines or `instructions`.

## Fast start

OneTool answers your client's tool list and every search from a cache, so no server starts until a tool is called. On a real 12-server set-up, the first search took 3.17 s without the cache and 21 ms with it ([benchmarks](../results/benchmarks.md)).

Everything OneTool writes for a config goes in that config's own runtime folder, `runtime/<config>/` beside it, where `<config>` is the file name without its extension. For `.onetool/onetool.yaml` that is `.onetool/runtime/onetool/`. Two configs in one folder never share a gateway, cache, results or usage counts.

The cache is one file per server, `runtime/<config>/cache/tools/<server>.json`, holding its tool list, prompts, resources and resource templates. A start answers every tool, prompt, resource and template listing from those files, and a listing never starts a server. A server starts when one of its tools is first called, one of its prompts is fetched or one of its resources is read. A server with no file yet lists no prompts or resources until it has been read once, by a search, a call or `refresh`.

The files hold what the server sent: each tool's name, description, argument schema, marks and return shape, and each prompt, resource and template entry. They add the server's name and version, whether it offers prompts and resources, and a fingerprint of how it starts. They never hold config values, credentials, results or logins. Your `rename_tools`, `include_tools`, `exclude_tools`, `proxy_tools` and `listing` rules run on them at every start, so hiding a tool takes effect without contacting the server.

The cache stays current on its own:

- A changed command, arguments or URL means the server is read again at the next start.
- When a server connects, OneTool compares its version. A new version is read before the call goes ahead; the same version is still reread once in the background.
- `refresh`, `restart`, `enable` and a server's change notice also reread it.

Any difference is logged as `tools_recached` and the file replaced. Status shows each server's `tools_from` (`cache` or `server`) and `cache_saved`.

Set `fast_start: false`, at the top level or on one server, to read servers at every start instead.

## Usage counts

OneTool counts every upstream call, so it can suggest which tools to list for direct calls and which to stop listing.

Each call adds one line to that UTC day's file, `runtime/<config>/usage/usage-YYYY-MM-DD.jsonl`. The line holds the time, server, tool, outcome, duration, whether the call came from Python or the client, and which client. A call refused before it was sent, such as one with a misspelled argument, is recorded as a stumble. A tool name that does not look like one, such as a pasted value, is counted as `(other name)`.

Lines hold names and numbers only, never code, arguments, results or secrets. A line that cannot be read is skipped. Files older than `usage.retention_days` (7) are deleted.

Read the counts with `ot.get_usage()` inside `execute`, or in the `usage` section of `onetool_get_status` with `detail: "full"`:

```python
report = await ot.get_usage(period="week")
return report["suggestions"]
```

`period` is `day` (the last 24 hours), `week` (the last 7 UTC days) or `all`. The report includes suggestions:

- A code-mode tool called five or more times from Python could be listed for direct calls.
- A listed tool never called in twenty retained calls costs context on every request for nothing.

Each suggestion names the file and the YAML to change. OneTool never edits its config; you or your agent make the edit and call `onetool_reload`.

## Logs

OneTool writes one line per event to stderr, and to a file when you set `logging.file`, such as `runtime/logs/onetool.log` beside the config. Each line has the time, level, event and `key=value` fields:

```text
2026-12-03 18:40:01.204 | INFO    | client_connected | pid=48211 | client=claude-code | client_version=2.1.0 | protocol=2026-07-28
2026-12-03 18:40:01.950 | INFO    | server_connected | server=github | transport=http | count=26 | duration=742ms | outcome=success
2026-12-03 18:40:09.330 | INFO    | search | hits=6 | count=205 | duration=3ms
2026-12-03 18:40:12.114 | INFO    | tool_completed | request_id=7 | server=github | tool=get_latest_release | duration=410ms | outcome=success
2026-12-03 18:40:12.120 | INFO    | execution_completed | request_id=7 | tool=execute | duration=431ms | outcome=success
```

| Level | Logs |
| --- | --- |
| `INFO` | A session: the client, each server connecting, failing or needing a login, reloads, searches (the hit count, never the query) and every call. Calls inside one execution share its `request_id`. |
| `DEBUG` | Adds each client request, the naming and listing steps, refused calls and session resets |
| `WARNING` | Failures and the changes that need a reconnect: `tools_recached` and `client_reconnect_required` |

To turn on detail without a restart, set `logging.level: DEBUG` and call `onetool_reload`, or send MCP `logging/setLevel` from a client that offers it. A shared gateway ignores `setLevel`, so one client cannot change the log for every client. `ONETOOL_LOG_LEVEL` in OneTool's environment overrides the config.

`logging.format: json` writes one JSON object per line. The file rotates at 10 MiB and keeps three old files.

At every level, the log leaves out code, arguments, results, header values and environment values. Upstream servers' own stderr is discarded, because it can hold any of those; see [troubleshooting](troubleshooting.md#a-servers-tools-are-missing) to read it.

## One gateway for every client

Sharing is on by default: every client registered with the same config runs its servers and Python in one gateway. A server that holds no client state starts once, not once per agent. For eight idle sessions on a real set-up, the [benchmarks](../results/benchmarks.md#shared-gateway) project 956 MiB shared against 3,449 MiB when each session starts its own servers.

Give every MCP client the same registration, `onetool serve --config /abs/path/.onetool/onetool.yaml`. The first client finds no shared gateway, so it starts `onetool serve --shared` in the background and attaches to it. Later clients attach to that one. Clients that start at the same moment end on one gateway: each starts one, and the config's lock keeps the first while the rest exit.

The attach process starts no server and runs no Python. It relays its client to the gateway over one HTTP connection, tool-list changes included. Each attached session costs 106 MiB ([benchmarks](../results/benchmarks.md#shared-gateway)).

### When clients leave and the gateway exits

While its client runs, the attach process keeps that connection open, which is how the gateway knows who is there. When the client exits or is killed, the connection closes. About 2 seconds later the gateway closes that client's `share: client` instances, running their `on_close`. A client that reconnects within those 2 seconds keeps them. Its Python session stays until `session.idle_seconds`.

The gateway exits `shared.gateway_idle_seconds` (10 minutes) after its last request closes, and the next client starts a new one. This applies to a gateway you start yourself with `onetool serve --shared` too; set up to 86,400 seconds to keep one running longer.

A client that connects by URL with the token, and each `onetool execute`, `search` or `info` call, keeps the gateway running only while one of its requests is open. Between requests it does not count as connected, and its instances close after `shared.instance_idle_seconds`.

### Run a private gateway per client

To run private gateways instead, one per client, set:

```yaml
version: 4
servers: {}
shared:
  enabled: false
```

The registration stays the same. `share` settings have no effect, though the config is still validated as written, and `execute`, `search` and `info` run in their own process. Each private gateway fills `${ONETOOL_PORT}` and `${ONETOOL_CLIENT}` itself, so a config written for sharing also runs privately.

Several private gateways can use one config folder and one secrets file. Each log line names its process (`pid=`) and client, a lock file beside the log makes rotation safe for every writer, and each usage line names its client. The tool-list cache is shared and written atomically. Stored results and the Python session belong to each process.

### When a session falls back to private

If the gateway does not start within 10 seconds, the session serves privately and logs one `gateway_private` notice with its reason as `error_category`.

A newer OneTool that finds an older gateway with no client connected stops it and starts its own. The session serves privately, and the notice names both versions (`version=`, `gateway_version=`), when any of these is true:

- clients are connected to the older gateway;
- the running gateway is newer;
- the older gateway cannot report that it is idle, or does not exit within 10 seconds.

If the gateway stops under an attached client, the call in flight fails with an unknown outcome and is not replayed. The next call starts a gateway again and reaches it.

### Environment and runtime files

The auto-started gateway inherits the environment of the client that started it. Its servers get the usual default set (`PATH`, `HOME` and the rest) plus what `inherit_env` names. `${NAME}` resolves from the config and the secrets file, as in every mode, so which client started the gateway changes no value.

A shell can use the gateway too, as one client per project folder: `onetool execute` starts it when none runs, while `onetool search` and `onetool info` use a running one or answer from the saved tool lists and start nothing. See [calls from a shell](../reference/cli.md#calls-from-a-shell).

The shared gateway writes `runtime/<config>/gateway.json`, readable only by you. It holds the gateway's address, a token made at each start, its process ID and version, when it started, and whether a client started it.

The gateway holds `runtime/<config>/gateway.lock` while it runs, so a second `--shared` for the same config fails. A gateway a client starts writes its error output to `runtime/<config>/gateway-start.log` until it serves. When it fails to start, the client's message names that file and the file says why.

### Choose how clients share a server

Each server's `share` setting decides how clients split it:

| `share` | Instances | A stdio server runs in |
| --- | --- | --- |
| `gateway` (default) | One, for every client | its `cwd`, or the gateway's folder |
| `project` (default with `${ONETOOL_PROJECT}`) | One per project folder | its `cwd`, or the project folder |
| `client` | One per client | `<cwd>/<client ID>/` when `cwd` is set, else `runtime/<config>/work/<client ID>/` |

For an HTTP server an instance is an MCP session, not a process. Most servers hold no client state, so the default suits them. Set `share` only for exceptions, such as a [browser](servers.md#browser-servers). A `project` or `client` instance also closes after `shared.instance_idle_seconds` (30 minutes) unused. `onetool_manage_servers` actions act on every instance of a server.

### What changes in a shared gateway

- Servers, their logins and the tool-list cache are shared. A reload or a server control acts for every client.
- The gateway keeps the config it started with. When the config, a file it includes or the secrets file changes, the next `serve`, `execute`, `search` or `info` replaces a gateway with no client connected. With clients connected it keeps running, and status and each new client warn: call `onetool_reload`, or stop it with `onetool stop`.
- Servers run in the shared gateway's working folder, the config's folder when a client started it. `inherit_env` passes values from the gateway's environment, not the client's. Put per-project values in the config or the secrets file.
- Each client lists and purges only its own stored results. The limits (256 MiB and 4,096 results) are the gateway's. A new result makes room by dropping the client's own oldest results first, then the oldest of any client, so a client that has gone frees its share in time. A handle still reads from any client, so an agent can hand a result to another.
- Each client has its own Python session, and never waits for another client's. A [named session](python.md#named-sessions) is shared: any client passing its name reaches it. `session.max_sessions` counts every client's sessions and every named one together.
- Log and usage lines carry the client's ID and its project folder's name.

## What is connected and what is running

`onetool_get_status` shows this by default, and `onetool status` prints it from a shell; `--detail full` adds tool usage. The configuration, versions and Python sandbox limits are in `onetool_get_status(detail="full")` and, from a shell, `onetool info --detail full`. The shell command goes through the shared gateway when one runs and never starts one. The report includes:

- `role`: `private`, `attached` (with `attach`: this process's ID and client ID) or `shared`. From a shell it is `shared` or `private`; `attached` appears only in an agent's `onetool_get_status`.
- `gateway`: its process ID, URL, version, start time and whether a client started it. It lists the connected `clients` (ID, client name, project folder's base name, connected since, last request). Once none is connected it adds `idle_exit_in_seconds`, not counting the status request itself.
- `instances`, per server: each open instance's owner (a client ID, or a project folder's base name), the process ID and port of a started HTTP server, the start of its MCP session ID, and when it started and was last used. A shared gateway adds `idle_close_in_seconds`. `last_on_close` is the outcome of the server's last `on_close`.

A stdio server's process ID is not shown, because FastMCP does not expose it. Status never shows tokens, header or environment values, or arguments. It shows the config and secrets file paths, and each client's project folder by its base name only.

`help` with no query shows `gateway`, the role and client count, when a shared gateway answers, and `null` when the session is private. [Troubleshooting](troubleshooting.md#which-gateway-am-i-on) walks through it.
