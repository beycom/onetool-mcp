# Troubleshooting

Find what you see below, then follow the fix. For anything about servers, the first move is the same: call `help` or `onetool_get_status` and read the server's state and last error. Neither connects to anything, so both are safe to call while a server is failing.

## The gateway won't start

Run `onetool check-config`. It reports every problem in one run, each with its file, line and key:

- unknown keys, with the nearest valid key
- wrong values, with the type, bound or allowed values
- bad server names and unset variables
- what each server needs

It also warns about a command it cannot find on this computer and a server named like a Python builtin. It never prints a rejected value. Given a client's `mcpServers` file by mistake, it says so; copy those servers into [`servers:`](servers.md).

When the gateway itself fails, `onetool serve` prints `gateway failed:` with the error type and a redacted message, and `onetool start` prints why the gateway did not start. The [exit code](../reference/cli.md#exit-codes) says whether it was the config (2) or something at run time (1).

| Message | What to do |
| --- | --- |
| `port 8767 on 127.0.0.1 is in use` | Run `onetool status`. If it shows this config's gateway, it is already running. Otherwise another program holds the port: set `gateway.port` to another one, then give your agents the new URL. |
| `refused this config's token` | Another config's gateway holds the port, or the token file changed since this config's gateway started. Give one config another `gateway.port`. If the token file was deleted, stop the old gateway by the process ID in its log (`pid=`), then run `onetool start`. |
| `can be read by other users` | The token file's mode lets others read it. Run `chmod 600` on the file the message names. |

## An agent can't connect

| The agent reports | Why | What to do |
| --- | --- | --- |
| Connection refused | No gateway runs | Run `onetool start`, then reconnect the server in the agent. |
| HTTP 401 | The agent sent no token or the wrong one. An agent that did not start from your shell has no `ONETOOL_TOKEN`, and a rotated token is old in every open shell. | Start the agent from a new shell, or give it the value from `onetool connect --show-token`. |
| HTTP 403 or 421 | The request's `Origin` or `Host` is not local | Use the URL as `onetool connect` prints it, with `127.0.0.1` or `localhost`. |
| Session not found, after a gateway restart | A client on protocol 2025-11-25 or older held a session that is gone | Reconnect the server in the agent. |
| `invalid client ID` | The `?client=` value has a character other than letters, digits, `_` and `-`, or is over 64 long | Let `onetool connect --client ID` write the URL. |

Each refused request is one line in the [log](operations.md#logs), `request_refused`, with the reason as its category. An agent that can only start a stdio command cannot connect at all.

## A server's tools are missing

Look at the server's state in `help`:

| State | What it means | What to do |
| --- | --- | --- |
| `error` | `last_error` holds the exception type and a redacted message of up to about 300 characters | Check the command, its path and `cwd`. Keep a virtualenv's executable as the symlink it is, because its folder tells Python which environment to use. |
| `needs_login` | The server signs in through the browser and has no stored login | See [a server needs a login](#a-server-needs-a-login). |
| `disabled` | The config or a session toggle turned it off | Call `onetool_manage_servers` with `"action": "enable"`. |
| `lazy`, missing tools you expected | The server added a tool without telling OneTool | Call `onetool_manage_servers` with `"action": "refresh"` to read its list again. |

OneTool discards upstream servers' stderr, because it can hold arguments, results or secrets. To see why a server fails to start, run its configured command yourself, with the same `cwd` and environment. Review the output before you share it.

A hung HTTP server delays search by up to its `timeout_seconds`. Lower the timeout, or set `enabled: false` while it is down. Other servers keep working either way.

## Who is connected and what is running

`onetool_get_status` from the agent, or `onetool status` from a shell, answers three questions.

**Who is connected?** `gateway.clients` lists each client by ID, where the ID came from (`source`), client name, protocol and project folder's base name. Two windows you expected to see as two clients but that show as one share an ID; [give one its own](operations.md#who-a-client-is). A client stays listed until its last request is `gateway.instance_idle_seconds` old, because a client that exits sends nothing.

**What did it start?** Each server's `instances` lists one entry per open instance: whose it is, and for a started HTTP server its process ID and port. A `share: gateway` server has one instance for everyone; a `share: client` server has one per client. `last_on_close` is the outcome of its last `on_close`.

**Why is this still running?** Each piece has its own clock:

- The gateway runs until `onetool stop`. It never exits for being idle.
- A `share: project` or `share: client` instance closes after `gateway.instance_idle_seconds` (30 minutes) unused, and `idle_close_in_seconds` counts down. A client's Python session stays until `session.idle_seconds`.
- A browser that a `share: client` server leaves behind, such as an agent-browser session, needs an `on_close` command; see [browser servers](servers.md#browser-servers).

To stop everything now, run `onetool stop`. The gateway closes every server, running any `on_close` commands, before it exits.

## Codex doesn't see OneTool's tools at first

Codex builds the model's first tool list after a 1-second grace period, and a first read of proxy-mode servers can take longer. The [quickstart](quickstart.md#codex) has the two settings that fix it.

## A server needs a login

The server signs in through the browser and has no stored login. OneTool never opens a browser on its own. When you are ready to sign in, call `onetool_manage_servers` with `"action": "enable"` and the server's name; the login has 300 seconds to finish. If nobody approves it in time, or the call is abandoned, OneTool closes the login's callback listener and the error says so; enable again to start a new login. If it fails with a storage error, OneTool could not use a secure keyring. It stores logins in the macOS Keychain and refuses a keyring chain that includes plaintext storage.

## Authentication fails

Run `onetool check-config` and confirm every variable the server needs is set. Then check the value itself, by setting it again with `onetool secrets set NAME`. An `auth` block beside an `Authorization` header fails validation; use one or the other. Errors and status never show a credential, so a typo in one will not be visible there.

## The model's Python fails before running

That is preflight doing its job: it reads the code's tool calls before anything runs. These stop the submission:

- a misspelled tool or argument, or a missing required argument
- a tool written as a function, or `server.` copied from an example
- a OneTool tool such as `onetool_reload` called from Python

The error names the right form and ends "nothing was run". Search, or `await ot.describe_tool("server.tool")`, shows the exact call. Calls with positional arguments or `**arguments` are checked by the server itself.

A name the session bound earlier, such as `alpha = {...}`, is your variable, not the server `alpha`. A name that is neither, such as `gamma.echo()`, fails with the configured server names.

## A call timed out or the connection dropped

The call may have happened. OneTool reports its outcome as unknown and never retries it. Check the target's state before anything else, such as whether the issue was created or the file written, even for a call that looks read-only. Then start a new operation if needed; it reconnects a server that dropped.

When a whole `execute` runs past `execution.timeout_seconds`, the error says how many tool calls it had dispatched. With none, nothing is unknown.

## The answer came back as a receipt

The result was over the inline cap, so OneTool saved it to a file. Don't rerun the call. Read the part you need with `onetool_read_results`, using the receipt's `handle`, or open its `path` with your own tools; see [large results](python.md#large-results). Files are deleted when the gateway exits.

## Memory stays high after a large result

From a stdio server, the MCP SDK reassembles each message in a way that copies it again for every 64 KiB read. With the fixture, one 20 MiB result raised the gateway's peak memory from 107 MiB to 1,334 MiB; the same result from an HTTP server peaked at 238 MiB ([benchmarks](../results/benchmarks.md)). macOS keeps that memory with the process until the system needs it.

For a server that returns large values, prefer its HTTP transport, and ask it for less where you can. Restarting the gateway with `onetool stop`, then `onetool start`, releases the memory. The fix belongs in the MCP SDK.

## The Python session was reset

The next result starts with a line saying why: a time or memory limit, a timeout or cancellation, the call budget, idle time or a reload. Names from earlier executions are gone; fetch the data again. [The session](python.md#keep-state-between-calls) lists the limits.

## Failure categories

A failure carries a `category` and a `next_action`, in the result's `_meta.onetool`, in a server's `failure`, or in `last_failure` of `onetool_get_status`. A later success does not clear the last failure.

Each category and what to do about it is listed in [tools](../reference/tools.md), generated from the source.
