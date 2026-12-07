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

It installs `onetool` into `$HOME/.local/bin` and leaves your PATH alone. Add that folder to the environment your MCP client starts from.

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
  then add OneTool to your MCP client, for example Claude Code:
  claude mcp add ot -- onetool serve --config /Users/you/project/.onetool/onetool.yaml
```

The paths are absolute because an MCP client starts OneTool from a folder of its own choosing.

The starter config has one local server, `time`, and a commented-out GitHub server that shows how a token is stored. `onetool init` also writes `.onetool/.gitignore`, which keeps the whole folder out of git. To share the config with your team, add it anyway with `git add -f .onetool/onetool.yaml`; the secrets and runtime files stay ignored.

Replace the starter servers with your own. Copy each server's command or URL from its documentation; [Add servers](servers.md) shows every form. Give each server a one-line `description`, because that line is what the model reads to decide where to look.

`onetool init` never overwrites a file: when the config exists, it says so and exits with 1. Pass `--force` to replace one; it keeps a backup and tells you its name. `--config PATH` writes somewhere else.

## 3. Check it

```sh
onetool check-config
```

Check-config validates the file and every `${NAME}` reference, then lists each server with the variables and login it needs. It starts no server and opens no connection, so you can run it as often as you like. When anything is missing, it names what to fix and exits with 2.

With no `--config`, every command uses `$ONETOOL_CONFIG` when it is set, else `.onetool/onetool.yaml` in the current folder.

## 4. Connect your agent

Give your MCP client the command `onetool serve --config PATH`, with an absolute path.

Every client registered with the same config shares one gateway. The first client to start launches it in the background, and it exits 10 minutes after the last one leaves. See [one gateway for every client](operations.md#one-gateway-for-every-client).

### Claude Code

```sh
claude mcp add ot -- onetool serve --config "$PWD/.onetool/onetool.yaml"
```

Add `--scope project` to write the entry to `.mcp.json` for everyone on the project. `claude mcp remove ot` takes it out again.

OneTool marks `execute` and `search` so that Claude Code always loads them; its other tools wait behind Claude Code's tool search until first used. See [client hints](../reference/config.md#client-hints).

### Codex

Add this to `~/.codex/config.toml`:

```toml
# Wait up to 5 s for every MCP server's first load before the model's first step.
mcp_optional_startup_grace_ms = 5000

[mcp_servers.ot]
command = "onetool"
args = ["serve", "--config", "/absolute/path/to/.onetool/onetool.yaml"]
```

Codex waits 1 second by default for an optional server before it builds the model's first tool list. In code mode that is enough. OneTool lists its tools without contacting any server, and reached the client's tool list in 0.67 s on the [benchmark set-up](../results/benchmarks.md#start-up-and-search).

A server in [proxy mode](servers.md#code-mode-or-proxy-mode) can miss that window. Until its [tool-list cache](operations.md#fast-start) exists, OneTool must read the server to list its tools, which can take several seconds. The grace setting above covers every server.

Alternatively, set `required = true` on the OneTool entry. Codex then waits for OneTool only, but does not start at all if OneTool fails.

### Other clients

Most clients take the same command in their JSON config:

```jsonc
{
  "mcpServers": {
    "ot": {
      "command": "onetool",
      "args": ["serve", "--config", "/absolute/path/to/.onetool/onetool.yaml"]
    }
  }
}
```

## 5. Try it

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

These examples use the two fixture servers in this checkout, `alpha` and `beta`. To try them without any real server, serve `examples/fixtures.yaml` from the checkout with `uv run onetool serve --config /absolute/path/to/examples/fixtures.yaml`.

## 6. Teach your agent

The `ot` skill tells an agent when to reach for OneTool, how to write the Python and what to do when something fails:

```sh
npx skills add beycom/onetool-mcp --skill ot
```

## Next

- [Add servers](servers.md) to connect hosted servers, store tokens and trim what the model sees.
- [Write Python](python.md) covers return shapes, batches, the session and large results.
- [Troubleshooting](troubleshooting.md) starts from the symptom when a server's tools don't show up.
