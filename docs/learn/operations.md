# Run OneTool

OneTool runs as a child of your MCP client, one process per client session. This page covers what you, or your agent, can see and change while it runs. None of it edits the config file.

## See what's going on

`help` with no query is the quick look: every server's state, mode, description, tool count and any error, in about 2 KB for a 12-server config. `onetool_status` is the full report:

```json
{"tool": "onetool_status", "arguments": {}}
```

It shows the overall state (`ok` or `degraded`), warnings, the last failure, each server's state and timeouts, which `${NAME}` variables are set (never their values), the sandbox limits and modules, the Python session's age, versions, paths and recent usage. Neither tool starts a server or opens a connection.

| Server state | Meaning |
| --- | --- |
| `lazy` | Configured and enabled, not started yet. The first call starts it. Its tools may already be known from the [cache](#fast-start). |
| `connecting` | Being started by an enable or restart. |
| `ready` | Connected. |
| `error` | The last connection or call failed; see `last_error` and `failure`. |
| `needs_login` | A sign-in server with no stored login. Enable it to open the browser login. |
| `disabled` | Off in the config or for this session. |

Only `error` and `needs_login` make the gateway `degraded`.

## Turn servers on and off

`onetool_servers` changes one server for the current session:

```json
{"tool": "onetool_servers", "arguments": {"action": "list"}}
```

| Action | Does |
| --- | --- |
| `list` | Every server with its state. Connects nothing. |
| `status` | One server's state, tool count, last error, instructions and `renamed` map. Connects nothing. |
| `enable` | Connect a server now and report its tool count. For a sign-in server, this starts the login. |
| `disable` | Hide a server from search and calls, then close it. |
| `restart` | Reread the server's entry from disk and reconnect it, or every enabled server with no name. The Python session is kept. |
| `refresh` | Read a server's tool list again, or every server's with no name. |

Disable and restart let that server's running calls finish for up to `execution.drain_seconds` (5 by default), then cancel the rest. A cancelled call's outcome is unknown; don't repeat it. Calls to other servers carry on. These changes last until the next reload or process restart; to make one permanent, set `enabled: false` in the config.

## Reload the config

`onetool_reload` rereads the config file and applies it. It validates the whole file first, so an invalid file changes nothing. Then it drains running work the same way, replaces every server connection and clears the Python session and the session's server toggles. The reply lists the servers added, removed, changed and in error.

A changed `logging.level` applies at once. Changed `execution`, `session`, `client_hints`, `logging.file` and `logging.format` settings need a process restart, and reload refuses them by name. To restart the process, reconnect OneTool from your client.

When a reload or a server action changes what the client lists, the reply says `client_reconnect_required: true` and OneTool notifies the client. Clients differ in whether they reread the list, so reconnect to be sure. The same applies to changed server lines or `instructions`.

## Fast start

OneTool keeps a small copy of each server's tool list in `runtime/cache/tools/<server>.json` beside the config. The same file keeps the server's prompts, resources and resource templates. A start answers the client's tool list, every search and every prompt, resource or template listing from those files, and a listing never starts a server. A server starts when one of its tools is first called, or one of its prompts fetched or resources read. A server with no file yet lists no prompts or resources until it has been read once, by a search, a call or `refresh`. On a 12-server config, the first search took 3.2 s without the cache and 21 ms with it ([benchmarks](../results/benchmarks.md)).

The files hold each tool's name, description, argument schema, marks and return shape, and each prompt, resource and template entry, as the server sent them, plus the server's name, version, whether it offers prompts and resources, and a fingerprint of how it starts. They never hold config values, credentials, results or logins. Your naming, `allow_tools`, `proxy` and `listing` rules run on them at every start, so tightening `allow_tools` takes effect without contacting the server.

The cache stays current on its own. A changed command, arguments or URL means the server is read again at the next start. When a server connects, OneTool compares its version: a new one is read before the call goes ahead, and the same one is still reread once in the background. Any difference is logged as `tools_recached` and the file replaced. `refresh`, `restart`, `enable` and a server's change notice also reread it. Status shows each server's `tools_from` (`cache` or `server`) and `cache_saved`.

Set `fast_start: false`, at the top level or on one server, to read servers at every start instead.

## Usage counts

Every upstream call adds one line to that UTC day's file, `runtime/stats/usage-YYYY-MM-DD.jsonl` beside the config: the time, server, tool, outcome, duration, whether it came from Python or the client, and which client. A call refused before it was sent, such as a misspelled argument, is recorded as a stumble. Lines hold names and numbers only, never code, arguments, results or secrets. A busy day of 100,000 calls is about 20 MB, and files older than `stats.retention_days` (7) are deleted.

Read the counts with `ot.stats()` inside `execute`, or in the `usage` section of `onetool_status`:

```python
report = await ot.stats(period="week")
return report["suggestions"]
```

`period` is `day` (the last 24 hours), `week` (the last 7 UTC days) or `all`. The report includes suggestions. A code-mode tool called five or more times from Python could be listed for direct calls, and a listed tool never called in twenty retained calls costs context on every request for nothing. Each suggestion names the file and the YAML to change. OneTool never edits its config; you or your agent make the edit and call `onetool_reload`.

## Logs

OneTool writes one line per event to stderr, and to a file when you set `logging.file`, such as `runtime/logs/onetool.log` beside the config. Each line has the time, level, event and `key=value` fields:

```text
2026-12-03 18:40:01.204 | INFO    | client_connected | pid=48211 | client=claude-code | client_version=2.1.0 | protocol=2026-07-28
2026-12-03 18:40:01.950 | INFO    | server_connected | server=github | transport=http | count=26 | duration=742ms | outcome=success
2026-12-03 18:40:09.330 | INFO    | search | hits=6 | count=205 | duration=3ms
2026-12-03 18:40:12.114 | INFO    | tool_completed | request_id=7 | server=github | tool=get_latest_release | duration=410ms | outcome=success
2026-12-03 18:40:12.120 | INFO    | execution_completed | request_id=7 | tool=execute | duration=431ms | outcome=success
```

At `INFO` the log follows a session: the client, each server connecting, failing or needing a login, what was listed and left out, reloads, searches (the hit count, never the query) and every call. Calls inside one execution share its `request_id`. `DEBUG` adds each client request, the naming and listing steps, refused calls and session resets. `WARNING` keeps only failures.

To turn on detail without a restart, set `logging.level: DEBUG` and call `onetool_reload`, or send MCP `logging/setLevel` from a client that offers it. `ONETOOL_LOG_LEVEL` in OneTool's environment overrides the config. `logging.format: json` writes one JSON object per line. The file rotates at 10 MiB and keeps three old files.

At every level, the log leaves out code, arguments, results, header values and environment values. Upstream servers' own stderr is discarded, because it can hold any of those; see [troubleshooting](troubleshooting.md#a-servers-tools-are-missing) to read it.

## Several agents, one config folder

Several clients can each run their own OneTool against one config folder and one secrets file. Each log line names its process (`pid=`) and client, a lock file beside the log makes rotation safe for every writer, and each usage line names its client. The tool-list cache is shared and written atomically. Stored results and the Python session belong to each process.

## One gateway for every client

Each `onetool serve` starts its own servers. With several agents open, one shared gateway can serve them all instead:

```bash
onetool serve --shared --config /abs/path/.onetool/onetool.yaml
```

Then give each MCP client `onetool serve --attach --config /abs/path/.onetool/onetool.yaml`. The attach process starts no server and runs no Python; it relays its client to the shared gateway over one HTTP connection, including tool-list changes. In our measurements it starts in about 0.5 s, uses about 106 MiB and adds about 1.5 ms per call. Sharing saves memory only for servers on `share: gateway` and for browsers behind a started HTTP server; with every server left on its default, it saves nothing in use. See [the measurements](../results/benchmarks.md#shared-gateway). When no shared gateway runs, `--attach` serves privately, exactly as `serve` does, and logs `gateway_private`. If the shared gateway stops under an attached client, the call in flight fails with an unknown outcome and is not replayed; later calls fail until the gateway is started again, then reach it without restarting the client. Nothing starts a shared gateway for you.

A shell can use the shared gateway too: `onetool run`, `onetool search` and `onetool help` make one call each, as one client per project folder. See [calls from a shell](../reference/cli.md#calls-from-a-shell).

The shared gateway writes `runtime/gateway.json` beside the config, readable only by you, with its address, a token made at each start, its process ID and version, and holds `runtime/gateway.lock` while it runs. A second `--shared` for the same config fails, and so does an attach to a gateway of another OneTool version: stop the old gateway and start it again.

Each server's `share` setting decides how clients split it:

| `share` | Instances | A stdio server runs in |
| --- | --- | --- |
| `gateway` (default for HTTP) | One, for every client | its `cwd`, or the gateway's folder |
| `project` | One per project folder | its `cwd`, or the project folder |
| `client` (default for stdio) | One per client | `<cwd>/<client ID>/` when `cwd` is set, else the gateway's folder |

For an HTTP server an instance is an MCP session, not a process. Mark servers that hold no client state, such as search or documentation servers, `share: gateway` so every client uses one. A `project` or `client` instance closes after `shared.idle_timeout_seconds` (30 minutes) unused; a client that exits or is killed is never announced, so this is how its instances end. `onetool_servers` actions act on every instance of a server, and `onetool_status` counts each server's open `instances`.

What changes in a shared gateway:

- Servers, their logins and the tool-list cache are shared. A reload or a server control acts for every client.
- Servers run with the shared gateway's environment and working folder, not the client's. Put per-project values in the config or the secrets file.
- Each client lists and purges only its own stored results. The limits (256 MiB and 4,096 results) are the gateway's: a new result makes room by dropping the client's own oldest results first, then the oldest of any client, so a client that has gone frees its share in time. A handle still reads from any client, so an agent can hand a result to another.
- Each client has its own Python session, and never waits for another client's. A [named session](python.md#named-sessions) is shared: any client passing its name reaches it, and `session.max_sessions` counts every client's sessions and every named one together.
- Log and usage lines carry the client's ID and its project folder's name, and `onetool_status` lists the connected `clients`.
