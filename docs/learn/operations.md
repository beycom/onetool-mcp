# Run OneTool

This page shows how you, or your agent, can watch OneTool and change it while it runs. Check its status, turn servers on and off, reload the config, and read usage counts and logs. None of it edits the config file.

OneTool runs as [one gateway](#one-gateway-for-every-client) for a config. It starts your servers and runs the Python, and every agent connects to its URL.

## See what's going on

`help` with no query is the quick look: every server's state, mode, description, tool count and any error. On a real 12-server set-up it is 2,140 bytes ([benchmarks](../results/benchmarks.md)).

`onetool_get_status` shows what is connected and what is running. It reports the overall state (`ok` or `degraded`), warnings, the last failure, each server's state and instances, and the Python session. `detail: "full"` is the whole report:

```json
{"tool": "onetool_get_status", "arguments": {"detail": "full"}}
```

It adds each server's tool count, mode and timeouts, which `${NAME}` variables are set (never their values), the sandbox limits and modules, versions, paths and recent usage. Neither tool starts a server or opens a connection.

A server is `lazy`, `connecting`, `ready`, `error`, `needs_login` or `disabled`; [tools](../reference/tools.md) says what each state means. Only `error` and `needs_login` make the gateway `degraded`.

## Turn servers on and off

`onetool_manage_servers` changes one server while the gateway runs, for every client:

```json
{"tool": "onetool_manage_servers", "arguments": {"action": "refresh", "name": "alpha"}}
```

Its actions are `enable`, `disable`, `restart` and `refresh`; [tools](../reference/tools.md) says what each does. To read a server's state, use `onetool_get_status`; for one server's detail, `help` with the server's name, and `"detail": "names"` to list its tools by name only.

Disable and restart let that server's running calls finish for up to `execution.drain_seconds` (5 by default), then cancel the rest. A cancelled call's outcome is unknown, so don't repeat it. Calls to other servers carry on.

These changes last until the next reload or gateway restart. To make one permanent, set `enabled: false` in the config.

## Reload the config

`onetool_reload` rereads the config file and applies it. It validates the whole file first, so an invalid file changes nothing. Then it drains running work the same way, replaces every server connection, and clears every Python session and the server toggles. The reply lists the servers added, removed, changed and in error.

A changed `logging.level` applies at once. These changes need a gateway restart, and reload refuses them by name:

- `execution`, `session`, `client_hints` and `gateway` settings;
- `logging.file` and `logging.format`.

To [restart the gateway](#restart-and-upgrade), run `onetool stop`, then `onetool start`.

When a reload or a server action changes what the client lists, the reply says `client_reconnect_required: true` and OneTool notifies every connected client. Clients differ in whether they reread the list, so reconnect to be sure. The same applies to changed server lines or `instructions`.

## Fast start

OneTool answers your client's tool list and every search from a cache, so no server starts until a tool is called. On a real 12-server set-up, the first search took 3.17 s without the cache and 21 ms with it ([benchmarks](../results/benchmarks.md)).

Everything OneTool writes for a config goes in that config's own runtime folder, `runtime/<config>/` beside it, where `<config>` is the file name without its extension. For `.onetool/onetool.yaml` that is `.onetool/runtime/onetool/`. Two configs in one folder are two gateways, each with its own port, cache, results and usage counts.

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

OneTool writes one line per event to stderr, and to a file when you set `logging.file`, such as `runtime/logs/onetool.log` beside the config. A gateway run with `onetool start` has no terminal, so set `logging.file` to keep its log. Each line has the time, level, event and `key=value` fields:

```text
2026-12-03 18:40:01.204 | INFO    | client_connected | pid=48211 | client=claude-code | client_id=claude-code | client_version=2.1.0 | protocol=2026-07-28 | kind=name
2026-12-03 18:40:01.950 | INFO    | server_connected | pid=48211 | client=claude-code | client_id=claude-code | server=github | transport=http | count=26 | duration=742ms | outcome=success
2026-12-03 18:40:09.330 | INFO    | search | pid=48211 | client=claude-code | client_id=claude-code | hits=6 | count=205 | duration=3ms
2026-12-03 18:40:12.114 | INFO    | tool_completed | pid=48211 | client=claude-code | client_id=claude-code | request_id=7 | server=github | tool=get_latest_release | duration=410ms | outcome=success
2026-12-03 18:40:12.120 | INFO    | execution_completed | pid=48211 | client=claude-code | client_id=claude-code | request_id=7 | tool=execute | duration=431ms | outcome=success
```

| Level | Logs |
| --- | --- |
| `INFO` | Each client the first time it is seen, each server connecting, failing or needing a login, reloads, searches (the hit count, never the query) and every call. Calls inside one execution share its `request_id`. |
| `DEBUG` | Adds each client request, the naming and listing steps, refused calls and session resets |
| `WARNING` | Failures and the changes that need a reconnect: `tools_recached` and `client_reconnect_required` |

To turn on detail without a restart, set `logging.level: DEBUG` and call `onetool_reload`. The gateway ignores a client's MCP `logging/setLevel`, so one client cannot change the log for every client. `ONETOOL_LOG_LEVEL` in the gateway's environment overrides the config.

`logging.format: json` writes one JSON object per line. The file rotates at 10 MiB and keeps three old files.

At every level, the log leaves out code, arguments, results, header values and environment values. Upstream servers' own stderr is discarded, because it can hold any of those; see [troubleshooting](troubleshooting.md#a-servers-tools-are-missing) to read it.

## One gateway for every client

One gateway runs for a config. It listens on `http://127.0.0.1:<port>/mcp`, and every agent connects to it as it would to any remote MCP server, with the URL and an `Authorization` header. Nothing starts per agent session.

A server that holds no client state starts once, not once per agent. Eight sessions using the two fixture servers took 347 MiB on one gateway, against 1,513 MiB when each session starts its own ([benchmarks](../results/benchmarks.md#one-gateway)).

The port is `gateway.port`, 8767 unless you change it. Two configs are two gateways, so give the second one another port.

### Keep the gateway running

```sh
onetool start     # run it in the background, and wait until it answers
onetool status    # what is connected and what is running
onetool stop      # close every server, then exit
```

`onetool start` returns once the gateway answers. The gateway keeps running after the shell closes and never exits for being idle. With the gateway already running, `start` says so and exits with 0, so it is safe to repeat. Two `start` commands at the same moment end with one gateway.

The simplest way to have it running is one line in your shell profile. It runs in the background, so a new shell does not wait for it:

```sh
(onetool start --config /Users/you/project/.onetool/onetool.yaml >/dev/null &)
```

To start it at login instead, let launchd run `onetool serve`, which runs the gateway in the foreground until it gets SIGINT or SIGTERM. Save this as `~/Library/LaunchAgents/online.beycom.onetool.plist`, with your own paths, then run `launchctl load` on that file:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>online.beycom.onetool</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/.local/bin/onetool</string>
    <string>serve</string>
    <string>--config</string>
    <string>/Users/you/project/.onetool/onetool.yaml</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/Users/you/.local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
```

Two keys matter. launchd gives a program a short `PATH`, so list every folder your servers' commands live in, such as the one that holds `npx` or `uvx`. And launchd slows a background program down unless `ProcessType` is `Interactive`; without it, every call through the gateway takes longer.

`onetool stop` stops a gateway that launchd started, and `launchctl unload` on the file removes the login item.

The port is the lock. When another program holds it, `serve` and `start` fail before any server starts, and the message names the port and `gateway.port`. Another config's gateway on the same port counts as another program.

### The token

OneTool makes the token itself and keeps it in `runtime/<config>/token`, readable only by you. The first `start`, `serve` or `connect` creates it, and it stays the same across restarts, so an agent's entry keeps working. The runtime folder has its own `.gitignore`, so the token cannot be committed with a config kept in a repository.

`onetool connect` prints the URL, the header and a line for your shell profile that reads the token into `ONETOOL_TOKEN`. `--show-token` prints the value instead; see the [quickstart](quickstart.md#5-connect-your-agent).

To replace the token, stop the gateway first:

```sh
onetool stop
onetool connect --rotate
onetool start
```

Every agent then needs the new value: open a new shell, or paste the new token where you pasted the old one. [Security](security.md#who-can-reach-the-gateway) says what the token protects.

### Who a client is

The gateway tells clients apart by an ID. It takes the first of these that a request carries:

| Order | Source | Tells apart | Status shows |
| --- | --- | --- | --- |
| 1 | `?client=<id>` in the agent's URL | whatever you give its own URL | `url` |
| 2 | The MCP session ID, from a client on protocol 2025-11-25 or older | every connection | `session` |
| 3 | The client's own name | one kind of agent from another | `name` |

An ID is 1 to 64 letters, digits, `_` or `-`. It decides which instance of a `share: client` server a call reaches, what `${ONETOOL_CLIENT}` is, and whose stored results a listing or purge covers. It is not a credential: the token is.

Codex and opencode use sessions, so every window is its own client with no set-up. Claude Code is on protocol 2026-07-28, which has no session, so two Claude Code windows on the same URL are one client: they share a `share: client` server such as a browser, and each can list and purge the other's stored results. To keep them apart, give one window its own URL:

```sh
onetool connect --client review
```

```text
URL:     http://127.0.0.1:8767/mcp?client=review
```

### Project folders

A server with `share: project`, or one that uses `${ONETOOL_PROJECT}`, needs to know which folder a client works in. The agent's URL names it, and `onetool connect` writes the URL so nobody encodes a path by hand:

```sh
onetool connect --project /Users/you/code/shop
```

```text
URL:     http://127.0.0.1:8767/mcp?project=/Users/you/code/shop
```

`--project` with no folder names the current one. Put that URL in the agent's entry for that project, such as Claude Code's `.mcp.json`. A client whose URL names no project can use every other server; a call to a server that needs `${ONETOOL_PROJECT}` fails and says so.

The folder must exist and be an absolute path. `gateway.project_roots` limits which folders clients may name.

### When a client leaves

A client that exits sends nothing, so the gateway cannot know it has gone. Its `share: project` and `share: client` instances close after `gateway.instance_idle_seconds` (30 minutes) unused, running their `on_close`. Its Python sessions stay until `session.idle_seconds`. Status lists a client until its last request is that old.

### Restart and upgrade

The gateway keeps the config it started with. When the config, a file it includes or the secrets file changes, status warns: call `onetool_reload`, or restart the gateway.

After you install another OneTool version, or change a `gateway` setting, restart it:

```sh
onetool stop
onetool start
```

`onetool stop` waits up to 30 seconds for the gateway to exit; its servers close and run `on_close` first. While the versions differ, `onetool execute`, `search`, `info` and `status` say so on stderr.

After a restart, a client on protocol 2026-07-28 carries on with its next request. A client on an older protocol held a session that is gone, so reconnect it. A call that was running when the gateway stopped has an unknown outcome and is not replayed.

While the gateway is stopped, an agent's OneTool entry fails to connect. Claude Code reports that in about 3 seconds and carries on without it.

### Environment and runtime files

The gateway's servers get the usual default set of environment values (`PATH`, `HOME` and the rest) plus what `inherit_env` names, from the environment of the shell or login item that started the gateway, not from any agent's. `${NAME}` resolves from the config and the secrets file only, so where the gateway started changes no value. A server with no `cwd` runs in the gateway's working folder: the config's folder under `onetool start`, and the folder `onetool serve` was run in.

A shell can use the gateway too, as one client per project folder: see [calls from a shell](../reference/cli.md#calls-from-a-shell).

A gateway run with `onetool start` writes its error output to `runtime/<config>/gateway-start.log` until it serves. When it fails to start, the command prints the reason from that file.

### Choose how clients share a server

Each server's `share` setting decides how clients split it:

| `share` | Instances | A stdio server runs in |
| --- | --- | --- |
| `gateway` (default) | One, for every client | its `cwd`, or the gateway's working folder |
| `project` (default with `${ONETOOL_PROJECT}`) | One per project folder | its `cwd`, or the project folder |
| `client` | One per client | `<cwd>/<client ID>/` when `cwd` is set, else `runtime/<config>/work/<client ID>/` |

For an HTTP server an instance is an MCP session, not a process. Most servers hold no client state, so the default suits them. Set `share` only for exceptions, such as a [browser](servers.md#browser-servers). A `project` or `client` instance closes after `gateway.instance_idle_seconds` (30 minutes) unused. `onetool_manage_servers` actions act on every instance of a server.

### What clients share

- Servers, their logins and the tool-list cache are shared. A reload or a server control acts for every client.
- Each client lists and purges only its own stored results. The limits (256 MiB and 4,096 results) are the gateway's. A new result makes room by dropping the client's own oldest results first, then the oldest of any client, so a client that has gone frees its share in time. A handle still reads from any client, so an agent can hand a result to another.
- Python sessions are reached by name only, so clients never share names unless one passes another's [session name](python.md#named-sessions), and never wait for each other. `session.max_sessions` counts every client's sessions together.
- Log and usage lines carry the client's ID and its project folder's name.

## What is connected and what is running

`onetool_get_status` shows this by default, and `onetool status` prints it from a shell; `--detail full` adds tool usage. The configuration, versions and Python sandbox limits are in `onetool_get_status(detail="full")` and, from a shell, `onetool info --detail full`. `onetool status` never starts anything: with no gateway running it says so and lists each configured server as `not started`. The report includes:

- `gateway`: its process ID, URL, version and start time, and its `clients`. Each client has its ID and the ID's `source` (`url`, `session` or `name`), the client's name and protocol, its project folder's base name, when it was first seen and its last request. A client is listed while its last request is within `gateway.instance_idle_seconds`. The `onetool status` command itself is never listed.
- `instances`, per server: each open instance's owner (a client ID, or a project folder's base name), the process ID and port of a started HTTP server, the start of its MCP session ID, and when it started and was last used. A `project` or `client` instance adds `idle_close_in_seconds`. `last_on_close` is the outcome of the server's last `on_close`.

A stdio server's process ID is not shown, because FastMCP does not expose it. Status never shows the token, header or environment values, or arguments. It shows the config and secrets file paths, and each client's project folder by its base name only.

[Troubleshooting](troubleshooting.md#who-is-connected-and-what-is-running) walks through it.
