# Quickstart

This page takes you from a fresh checkout to an agent that calls your MCP servers through OneTool. It takes about ten minutes.

## 1. Install

OneTool 4.0.0rc1 is not published yet. Build it from this checkout in one of two ways.

**The self-contained executable** needs no Python. It is built for macOS arm64 only so far:

```sh
just package
build/package/onetool/onetool --version
```

The folder `build/package/onetool/` holds the executable and its runtime in `_internal/`. Keep them together, or install `dist/onetool-4.0.0rc1-macos-arm64.tar.gz` instead. The build is ad-hoc signed, so macOS quarantines a copy downloaded in a browser; clear that with `xattr -dr com.apple.quarantine onetool`.

**The wheel** works on any platform. The installer fetches uv and a managed Python 3.12, so it needs network access but no Python of your own:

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

Check-config validates the file and every `${NAME}` reference, then lists each server with the variables and login it needs. It starts no server and opens no connection, so it is safe to run as often as you like. It exits with 2 when anything is missing and names what to fix.

With no `--config`, every command uses `$ONETOOL_CONFIG` when it is set, else `.onetool/onetool.yaml` in the current folder.

## 4. Connect your agent

Give your MCP client the command `onetool serve --config PATH`, with an absolute path, because clients start servers from folders of their own choosing. Every client registered with the same config shares one gateway: the first to start launches it in the background, and it exits 10 minutes after the last one leaves. See [one gateway for every client](operations.md#one-gateway-for-every-client).

### Claude Code

```sh
claude mcp add ot -- onetool serve --config "$PWD/.onetool/onetool.yaml"
```

Add `--scope project` to write the entry to `.mcp.json` for everyone on the project. OneTool marks its tools so that Claude Code always loads them rather than deferring them behind its own tool search; see [client hints](../reference/config.md#client-hints).

### Codex

Add this to `~/.codex/config.toml`:

```toml
# Wait up to 5 s for every MCP server's first load before the model's first step.
mcp_optional_startup_grace_ms = 5000

[mcp_servers.ot]
command = "onetool"
args = ["serve", "--config", "/absolute/path/to/.onetool/onetool.yaml"]
```

Codex waits 1 second by default for an optional server before it builds the model's first tool list. In code mode OneTool answers in about 0.65 s without contacting any server ([benchmarks](../results/benchmarks.md)). A server in [proxy mode](servers.md#code-mode-or-proxy-mode) is different: before its [tool-list cache](operations.md#fast-start) exists, OneTool must read that server to list its tools, which can take several seconds, and the tools then miss the model's first step. The grace setting above covers that for every server. Alternatively, set `required = true` on the OneTool entry, which waits for OneTool only but stops Codex from starting if OneTool fails.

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

Ask your agent something that needs one of your servers. Behind the scenes it makes two calls. First a search:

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
