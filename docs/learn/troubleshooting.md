# Troubleshooting

Find what you see below, then follow the fix. For anything about servers, the first move is the same: call `help` or `onetool_get_status` and read the server's state and last error. Neither connects to anything, so both are safe to call while a server is failing.

## OneTool won't start

Run `onetool check-config`. It reports every problem in one run, each with its file, line and key:

- unknown keys, with the nearest valid key
- wrong values, with the type, bound or allowed values
- bad server names and unset variables
- what each server needs

It also warns about a command it cannot find on this computer and a server named like a Python builtin. It never prints a rejected value. Given a client's `mcpServers` file by mistake, it says so; copy those servers into [`servers:`](servers.md).

When the gateway itself fails, it prints `gateway failed:` with the error type and a redacted message. The [exit code](../reference/cli.md#exit-codes) says whether it was the config (2) or something at run time (1).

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

## Which gateway am I on?

Sharing is on by default, so most sessions are on one shared gateway. `onetool_get_status` from the agent, or `onetool status --config PATH` from a shell, answers four questions.

**Which gateway am I on?** Read `role`:

- `attached` means a shared gateway runs your servers, and `attach` has your client ID. From a shell, the gateway itself answers as `shared`.
- `private` means this session runs its own gateway, either because `shared.enabled` is `false` or because the shared gateway could not be used.

In the second case only, the client's log has one `gateway_private` line. Its `error_category` says why:

| `error_category` | Why the session went private |
| --- | --- |
| `start` | The shared gateway did not start; `runtime/<config>/gateway-start.log` says why |
| `version` | Another OneTool version runs it, named by `gateway_version=` |
| `unsupported` | The system has no file locks, which a shared gateway needs |

**Who else is connected?** `gateway.clients` lists each attached client by ID, client name and project folder's base name. A `onetool execute` call or a URL client appears only while one of its requests is open.

**What did it start?** Each server's `instances` lists one entry per open instance: whose it is, and for a started HTTP server its process ID and port. A `share: gateway` server has one instance for everyone; a `share: client` server has one per agent. `last_on_close` is the outcome of its last `on_close`.

**Why is this still running?** Each piece has its own clock:

- A shared gateway exits `shared.gateway_idle_seconds` (10 minutes) after its last request closes. `gateway.idle_exit_in_seconds` counts down once nothing is connected.
- A client's `share: client` instances close about 2 seconds after it exits or is killed. Its Python session stays until `session.idle_seconds`.
- URL and `onetool execute` clients' instances close after `shared.instance_idle_seconds`.
- A browser that a `share: client` server leaves behind, such as an agent-browser session, needs an `on_close` command; see [browser servers](servers.md#browser-servers).

To stop the gateway now, run `onetool stop`. The gateway closes every server, running any `on_close` commands, before it exits.

## Codex doesn't see OneTool's tools at first

Codex builds the model's first tool list after a 1-second grace period, and a first start that reads proxy-mode servers can take longer. The [quickstart](quickstart.md#codex) has the two settings that fix it.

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

The result was over the inline cap, so OneTool saved it to a file. Don't rerun the call. Read the part you need with `onetool_read_results`, using the receipt's `handle`, or open its `path` with your own tools; see [large results](python.md#large-results). Files are deleted when the process exits.

## Memory stays high after a large result

Over stdio, the MCP SDK reassembles each message in a way that copies it again for every 64 KiB read. With the fixture, one 20 MiB result raised the gateway's peak memory from 105 MiB to 1,330 MiB; the same result over HTTP peaked at 237 MiB ([benchmarks](../results/benchmarks.md)). macOS keeps that memory with the process until the system needs it.

For a server that returns large values, prefer its HTTP transport, and ask it for less where you can. Reconnecting OneTool from your client restarts the process and releases the memory. The fix belongs in the MCP SDK.

## The Python session was reset

The next result starts with a line saying why: a time or memory limit, a timeout or cancellation, the call budget, idle time or a reload. Names from earlier executions are gone; fetch the data again. [The session](python.md#keep-state-between-calls) lists the limits.

## Failure categories

A failure carries a `category` and a `next_action`, in the result's `_meta.onetool`, in a server's `failure`, or in `last_failure` of `onetool_get_status`. A later success does not clear the last failure.

Each category and what to do about it is listed in [tools](../reference/tools.md), generated from the source.
