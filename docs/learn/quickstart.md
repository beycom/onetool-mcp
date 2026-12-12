# Quickstart

This page takes you from a fresh checkout to an agent that calls your MCP servers through OneTool. It takes about ten minutes.

## 1. Install

OneTool 4.0.0rc1 is not published yet, so you build it from this checkout. 4.0 targets macOS; Linux and Windows come later ([roadmap](../about/roadmap.md)). There are two ways to build it.

**The self-contained executable** needs no Python. It is built for macOS arm64:

```sh
just package
build/package/onetool/onetool --version
```

The folder `build/package/onetool/` holds the executable and its runtime in `_internal/`. Keep them together, or install `dist/onetool-4.0.0rc1-macos-arm64.tar.gz` instead. The build is ad-hoc signed, so macOS quarantines a copy downloaded in a browser. Clear that with `xattr -dr com.apple.quarantine onetool`.

**The wheel** installs OneTool as a Python tool. The installer fetches uv and a managed Python 3.12, so it needs network access but no Python of your own:

```sh
just install-locked
just build
sh scripts/install.sh dist/onetool_mcp-4.0.0rc1-py3-none-any.whl
```

It installs `onetool` into `$HOME/.local/bin` and leaves your PATH alone. Add that folder to your shell's `PATH`.

To work on OneTool itself, skip both and run `uv run onetool` in the checkout.

## 2. Write a config

Run this in the project where your agent works:

```sh
onetool init
```

```text
Created /Users/you/project/.onetool/onetool.yaml
Next:
  onetool check-config --config /Users/you/project/.onetool/onetool.yaml
  onetool start --config /Users/you/project/.onetool/onetool.yaml
  onetool connect --config /Users/you/project/.onetool/onetool.yaml
  then give each MCP client the URL and header that connect prints
```

The paths are absolute, so the commands work from any folder.

The starter config has one local server, `time`, and a commented-out GitHub server that shows how a token is stored. `onetool init` also writes `.onetool/.gitignore`, which keeps the whole folder out of git. To share the config with your team, add it anyway with `git add -f .onetool/onetool.yaml`; the secrets and runtime files stay ignored.

Replace the starter servers with your own. Copy each server's command or URL from its documentation; [Add servers](servers.md) shows every form. Give each server a one-line `description`, because that line is what the model reads to decide where to look.

`onetool init` never overwrites a file: when the config exists, it says so and exits with 1. Pass `--force` to replace one; it keeps a backup and tells you its name. `--config PATH` writes somewhere else.

## 3. Check it

```sh
onetool check-config
```

Check-config validates the file and every `${NAME}` reference, then lists each server with the variables and login it needs, and the gateway's URL. It starts no server and opens no connection, so you can run it as often as you like. When anything is missing, it names what to fix and exits with 2.

With no `--config`, every command uses `$ONETOOL_CONFIG` when it is set, else `.onetool/onetool.yaml` in the current folder.

## 4. Start the gateway

```sh
onetool start
```

```text
OneTool gateway started at http://127.0.0.1:8767/mcp
```

One gateway runs for the config, in the background, and every agent connects to it. It keeps running after the shell closes, until `onetool stop`. Running `onetool start` again is safe: it says the gateway is already running and exits with 0. [Keep it running](operations.md#keep-the-gateway-running) shows how to start it at login.

## 5. Connect your agent

OneTool is a remote MCP server that runs on your computer. Each agent gets what any remote server entry holds, a URL and an `Authorization` header:

```sh
onetool connect
```

```text
URL:     http://127.0.0.1:8767/mcp
Header:  Authorization: Bearer $ONETOOL_TOKEN
Token:   export ONETOOL_TOKEN="$(cat /Users/you/project/.onetool/runtime/onetool/token)"
```

Put the third line in your shell profile, such as `~/.zshrc`, and open a new shell. Agents started from a shell then read the token from their environment, and no agent config holds its value.

An agent that does not start from a shell, such as one opened from the Dock, cannot read that variable. For such an agent, `onetool connect --show-token` prints the token itself. Paste it only into a config in your home folder, never into one kept in a repository.

The entries below were checked with Claude Code 2.1.346, Codex 0.175.0 and opencode 1.19.6. Any other client that takes a Streamable HTTP URL and a header connects the same way.

### Claude Code

```sh
claude mcp add --transport http ot http://127.0.0.1:8767/mcp \
  --header 'Authorization: Bearer ${ONETOOL_TOKEN}'
```

Keep the single quotes: Claude Code stores `${ONETOOL_TOKEN}` as written and fills it from its environment at each start. Add `--scope project` to write the entry to `.mcp.json` for everyone on the project. `claude mcp remove ot` takes it out again.

OneTool marks `execute` and `search` so that Claude Code always loads them; its other tools wait behind Claude Code's tool search until first used. See [client hints](../reference/config.md#client-hints).

Two Claude Code windows on the same URL are one client to OneTool. To keep them apart, [give one its own client ID](operations.md#who-a-client-is).

### Codex

Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.ot]
url = "http://127.0.0.1:8767/mcp"
bearer_token_env_var = "ONETOOL_TOKEN"
```

Codex waits 1 second for an optional server before it builds the model's first tool list. A running gateway in code mode answers well inside that, because it lists its tools without contacting any server.

A server in [proxy mode](servers.md#code-mode-or-proxy-mode) can miss that window. Until its [tool-list cache](operations.md#fast-start) exists, OneTool must read the server to list its tools, which can take several seconds. To cover that first read, add `mcp_optional_startup_grace_ms = 5000` at the top of the file, which waits up to 5 seconds for every MCP server. Alternatively, set `required = true` on the OneTool entry. Codex then waits for OneTool only, but does not start at all when the gateway is not running.

### opencode

Add this to `opencode.json`:

```jsonc
{
  "mcp": {
    "ot": {
      "type": "remote",
      "url": "http://127.0.0.1:8767/mcp",
      "headers": {"Authorization": "Bearer {env:ONETOOL_TOKEN}"},
      "oauth": false
    }
  }
}
```

`"oauth": false` stops opencode from looking for a sign-in flow that OneTool does not have.

### Other clients

Most clients take a remote server as a URL and headers in their JSON config. Use the client's own syntax for an environment variable, or the value from `--show-token`:

```jsonc
{
  "mcpServers": {
    "ot": {
      "type": "http",
      "url": "http://127.0.0.1:8767/mcp",
      "headers": {"Authorization": "Bearer ${ONETOOL_TOKEN}"}
    }
  }
}
```

A client that can only start a command over stdio, such as Claude Desktop's config file, cannot connect: OneTool serves over HTTP only.

When the gateway is not running, the agent reports that the server failed and carries on without it. Run `onetool start`, then reconnect the server in the agent.

## 6. Try it

Ask your agent something that needs one of your servers. It makes two calls. First a search:

```json
{"tool": "search", "arguments": {"query": "add two numbers"}}
```

Each hit carries a `call` line such as `await alpha.add(a=..., b=...)`. The agent copies it into Python and does the whole job in one `execute`:

```python
left = await alpha.add(a=2, b=3)
right = await beta.add(a=4, b=5)
return await alpha.add(a=left["value"], b=right["value"])
```

The answer is `{"value": 14}`. The two intermediate results never reach the model.

To skip the search, type the call yourself after `__ot`, and the agent runs it as written:

```text
__ot alpha.add(a=2, b=3)
```

See [Direct it with `__ot`](ot-prefix.md) for the other forms.

These examples use the two fixture servers in this checkout, `alpha` and `beta`. To try them without any real server, start a gateway for `examples/fixtures.yaml` in the checkout: `uv run onetool start --config examples/fixtures.yaml`, then `uv run onetool connect --config examples/fixtures.yaml`.

## 7. Teach your agent

The `ot` skill tells an agent when to reach for OneTool, how to write the Python and what to do when something fails:

```sh
npx skills add beycom/onetool-mcp --skill ot
```

## Next

- [Add servers](servers.md) to connect hosted servers, store tokens and trim what the model sees.
- [Write Python](python.md) covers return shapes, batches, the session and large results.
- [Troubleshooting](troubleshooting.md) starts from the symptom when a server's tools don't show up.
