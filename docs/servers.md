# Upstream servers

Ingress is stdio. Upstreams use stdio or Streamable HTTP. OneTool does not provide a remote ingress listener or a multi-user service.

Install OneTool as described in the [README](../README.md#install-the-candidate): the self-contained executable needs no Python, while the wheel route uses uv. Point your MCP client at `onetool serve --config PATH`.

Copy a server's documented command/args or URL/headers into a named YAML entry. The keys follow common `mcpServers` conventions; OneTool validates them before handing them to FastMCP's canonical config conversion. See the [configuration reference](config.md).

Connections are lazy. Discovery or an authenticated tool operation can connect; status and config validation do not. An unavailable server does not disable healthy servers. When tools are missing from search, inspect `onetool_status`.

## Codex

Add OneTool to Codex's `~/.codex/config.toml`:

```toml
# Wait up to 5 s for every MCP server's first load before the model's first step.
mcp_optional_startup_grace_ms = 5000

[mcp_servers.ot]
command = "onetool"
args = ["serve", "--config", "/absolute/path/to/.onetool/onetool.yaml"]
```

Codex builds the model's first tool list after waiting only `mcp_optional_startup_grace_ms` (1,000 ms by default) for an optional server. OneTool can take longer on its first load, so its tools are then missing from the model's first step. Either raise `mcp_optional_startup_grace_ms` at the top level, as above, which applies to every MCP server Codex starts (`0` waits for each server's full `startup_timeout_sec`), or set `required = true` on the OneTool entry, which waits for OneTool only but stops Codex starting if OneTool fails. With [fast start](config.md#fast-start) this matters only for the first load, before OneTool's tool-list cache exists.

## Local fixtures

[examples/fixtures.yaml](../examples/fixtures.yaml) runs the owned stdio fixture twice as alpha and beta. To try HTTP, start the same fixture from the checkout:

```sh
uv run python tests/fixtures/fixture_server.py --transport http --port 8765
```

Use the loopback HTTP example in [config.md](config.md#environment-references), with `FIXTURE_TOKEN` set in the gateway's environment. Stop the fixture when finished. The test suite starts and stops its own HTTP fixture on an available loopback port.

OneTool retains a supported stateful client per server and gateway ingress connection. Native upstream code handles connection setup, callback context and process cleanup. Calls to the same fixture backend were safe under concurrency; there is no owned connection manager or worker pool.

## Authentication

Use explicit headers or upstream OAuth. Store credential values in an explicit `--secrets PATH` file and reference `${NAME}` in headers or env; see [secrets](config.md#secrets). OneTool never copies caller credentials into an upstream request automatically.

OAuth tokens go through FastMCP's `token_storage` argument to upstream KeyringStore. OneTool requires a secure macOS, Windows, SecretService or KWallet backend. A keyring chain is accepted only when every child is secure. Select a supported system backend if your default chain includes plaintext storage.

No plaintext fallback exists. If secure storage is unavailable, that server reports an auth error while unauthenticated servers remain usable. An OAuth server with no stored login shows state `needs_login`: search, help, proxy listing and tool calls skip it and never open a browser. `onetool_servers(action="enable", name=...)` (or a restart or refresh of that one server) starts the browser login, with up to 300 seconds to finish it. A stored login that later needs the browser again is refused the same way until you enable the server.

Upstream KeyringStore has a 2,560-byte value limit on Windows. Oversized token records fail; OneTool does not implement a chunk store.

## Curation and help

Use per-server descriptions and instructions to explain intended use. Tool descriptions, hidden defaults and tag filters use native FastMCP transforms, before namespace collision checks. Curation is descriptive and does not grant authorization. Call `help(query="alpha", detail="full")` for connected native instructions followed by configured guidance, tools, resources and prompts. Lazy and disabled servers remain visible; help suggests `onetool_servers(action="enable", name="alpha")` rather than connecting them implicitly.

## Client hints

OneTool marks its own tools for Claude Code. `anthropic/alwaysLoad` keeps them loaded instead of deferred behind tool search; together they cost about 1,400 tokens. `anthropic/maxResultSizeChars` on `execute` and `onetool_results` equals `execution.max_output_bytes`, capped at 500,000, so a result OneTool has already bounded stays inline instead of being written to a file by the client. `search`, `help`, `check` and `onetool_status` carry `readOnlyHint`. Upstream tools keep their own metadata. Set `client_hints: false` to omit the hints; a client's own server-level `alwaysLoad` setting still wins.

## Image and binary output

In code mode, the default, clients such as Claude Code and Codex reach upstream tools only through `execute`. Inside `execute` an image or binary result becomes a base64 string, and on 2026-07-28 connections an upstream tool that asks the user a question (elicitation) or asks the client's model (sampling) cannot do so, because that protocol asks by ending the tool call and a running Python program cannot do that without replaying. Put a server whose value is images in [proxy mode](config.md#proxy-mode): its listed tools are called directly and an image arrives as an image. Elicitation and sampling through a direct call are untested; connect a server that depends on them directly to the client. See [FastMCP proxy behavior](https://gofastmcp.com/docs/servers/providers/proxy).
