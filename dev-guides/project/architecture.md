# Architecture

OneTool is one `src/onetool` package and one runtime object per process. It composes FastMCP: native proxy providers reach the servers, native CodeMode runs the Python, and OneTool adds configuration, naming, discovery, operations and result handling around them. There are no packs, extension loaders, automatic retries, global singletons or duplicate sync APIs.

## Start-up

`cli.py` parses arguments and loads strict config before it creates a runtime; `check-config`, `init`, help and version never import the gateway, and `search` and `info` import it only when no gateway runs. `config.py` owns safe YAML, the schema, `${NAME}` interpolation, path resolution and the masks; `composition.py` adds bounded local includes and records which file each value came from. `secrets.py` owns the secrets file, its keyring identity and lazy decryption, and decides which values are masks (logs and errors) and which are also protected in results. `initialize.py` writes the starter config.

## Servers and tool lists

`gateway.py` owns the `Gateway`, which wires one `Backend` per server (`backend.py`). A backend owns its state: only its own methods change whether it is ready, connecting, disabled, draining or waiting for a login. A backend converts its entry with FastMCP's canonical config conversion and connects through a public `StatefulProxyClient` with `mode="auto"`, behind a native `ProxyProvider`. A public transport option discards untrusted child stderr.

Each backend keeps its tool list (`Backend.catalog()`): read once, from the fast-start cache (`cache.py`) or from the server, and forgotten on an upstream `tools/list_changed`, `refresh`, `restart` or `enable`. `names.py` runs one pipeline over each list: rename, clean, filter, curate. The `Catalog` provider (`catalog.py`) presents every backend's list and rejects name collisions before upstream deduplication; dispatch uses the longest configured server-name prefix, found in one place, `names.split`. `listing.py` is the proxy-mode provider that lists chosen tools to the client.

The inner FastMCP server applies native CodeMode. The outer server registers the `onetool_*` admin tools outside that transform. Request middleware keeps negotiation, OneTool's fixed tool list and admin lookups from connecting to any upstream.

## Python execution

`sandbox.py` holds one public Monty provider that adds awaited dot calls, per-execution print capture, `set_format`, bounded `call_tools` batches and the `results` and `ot` namespaces; native CodeMode still owns dispatch. Each run builds one `Execution`, which holds its tools, call count and pending host calls; every host function runs through its one guard, so nothing starts after the run ends and anything still running is cancelled. The provider keeps one Monty pool for the runtime and, when `session.enabled`, a `PythonSession` (`session.py`) per client and per name, with its discard rules, each opened and closed by its own owner task because Monty runs host callbacks in the task that entered it. Server namespaces are `Dispatch` objects, a `ClassInstance` subclass, because a persistent session keeps the first object bound to a name.

Runtime ContextVars carry the execution deadline, the request ID for log correlation and the catalog permission and scope. Each call gets the smaller of the time left and its server's timeout. Monty owns compute and memory limits; CodeMode enforces the shared tool-call budget.

`preflight.py` checks static references against the kept lists before the first call, and adds `(await ...)` around tool calls and saved `async def` functions written without it (`add_awaits`), inserting text within lines so error line numbers still match. Nothing has run yet, so this is not a replay. The separate `check` tool uses the same lists and provisional CPython syntax, because Monty's public type checker rejects a valid top-level `return`. `discovery.py` implements `search`, `help` and the `ot` lookups over the kept lists.

## Operations and output

`operations.py` runs each server action in its own method and validates a reload before draining work for at most `execution.drain_seconds`, then replaces every backend. It records the cancellations it starts, so only those become unknown-outcome errors; client cancellation and shutdown propagate. `backend.py` builds every interrupted call's log record, usage count and error from one outcome table. Disable and restart drain only their server; restart rereads that server's validated definition and keeps the Python session.

`results.py` keeps one index of stored results, oldest first, and writes oversized results under `runtime/<config>/results/<pid>-<id>/` beside the config, owner-only, with hashes, previews and per-result, per-folder and handle limits. An orderly exit removes the folder and the next start removes folders a crashed process left. One query or grep worker runs at a time. Upstream reception can allocate far more memory first; see [the measured limit](../../docs/learn/troubleshooting.md#memory-stays-high-after-a-large-result).

`usage.py` appends one line per completed call to a daily file and totals them off the event loop. `protection.py` is the one writer of the redaction values and masks values, results and errors with one walker; `status.py` builds the status reports. `diagnostics.py` formats events as text or JSON, redacts masks, caps each record at 8 KiB and rotates a shared log file under a lock file. OAuth tokens use upstream `KeyringStore` behind a check that every backend in the keyring chain is secure.

## Serving

`onetool serve` is the one way OneTool serves: `Gateway.server.http_app` through uvicorn on `127.0.0.1:<gateway.port>`, on a socket `serving.Listener` binds before the gateway is built, so the port is the lock for a config. The `Listener` owns the token file in `runtime/<config>/token` (created once with a hard link, so two first commands end with one token), a `TokenVerifier` over it, and FastMCP's Host and Origin guard; an ASGI wrapper outside that guard logs its refusals. uvicorn gets `log_config=None`, because its default logging config closes every existing handler, which stopped the log file's rotation. `onetool start` launches `serve --background` detached and waits until the gateway answers as this config's; `stop` reads the process ID from the live gateway over the token, signals it and waits for the process to exit, so `on_close` has run. There is no discovery file: commands find the gateway by the config's port and token.

`Gateway.caller` gives every request its client: `client_identity` takes `?client=` from the URL, else the `Mcp-Session-Id` header, else the client's name, and the project folder is `?project=`. `Identity` holds the per-request caller, which log lines, usage lines, result owners and status read. The gateway keeps a weak reference to each session client's `ServerSession`, so a tool-list change reaches every client, not only the one whose request caused it. In process (`local()` in the tests, and `lookup_once` for `search` and `info` with no gateway running) there is no `Listener`, the caller is unset and one client identity serves the process. The CLI's calls are MCP clients of the gateway (`serving.call`); a failed call is followed by one plain HTTP request (`serving.refuses`) to tell a refused token from an unreachable gateway, because the MCP SDK client reports every HTTP error as the same `MCPError`.

An HTTP entry with `command` gets a `StartedServer` (a stand-in beside `Backend`): one process per server, started before its first connect under a `/bin/sh` guard that stops it when the gateway's stdin pipe closes, even after SIGKILL. Each `Backend` keeps one upstream client per instance, keyed by the server's `share` scope: none, the caller's project folder or its client ID; the gateway closes idle project and client instances, since a client that leaves sends nothing. The sandbox reaches Python sessions by name, so clients neither share names nor queue behind each other.

## Stand-ins for upstream gaps

Where FastMCP or the MCP SDK lacks a public hook, OneTool keeps a small local stand-in. Its comment says what it works around, so an upgrade can check whether it is still needed. No upstream issue is required. Delete the stand-in when a tested upstream API replaces it.

### The current stand-ins

Start an upgrade of FastMCP or the MCP SDK here. Each entry names the upstream behaviour that would let the stand-in go; its code comment says the same.

| Stand-in | Gap | Delete when |
| --- | --- | --- |
| `LoginGuard.adopt_stored` (`backend.py`) | The SDK's OAuth refreshes from the tokens it read at start, so another process's rotated refresh token is sent again | The SDK re-reads token storage before a refresh |
| `StartedServer` (`backend.py`) | No transport starts a local process and reaches it over HTTP | An HTTP transport or MCPConfig entry owns a command's process |
| `CachedProxyProvider._list_tools` guard (`backend.py`) | `resources/list` lists every tool to build Prefab renderer resources, starting the server | Resource and prompt listings no longer list tools |
| Instance-keyed clients in `Backend.get_client` (`backend.py`) | `new_stateful()` keys sessions by the front connection, which changes per request on 2026-07-28 connections | `new_stateful()` keeps one upstream session per client across requests |
| Stdio `log_file` set after conversion (`backend.py`) | `StdioMCPServer.to_transport()` takes no stderr sink | Config conversion accepts a `log_file` |
| `Gateway.sessions` and `notify_sessions` (`gateway.py`), called from `BackendServer.notify_tools_changed` too | `notify_tools_changed` reaches 2026-07-28 listen streams only, and a server behind the catalog is not attached to the gateway, so a list change made by another client or announced by an upstream server never reached a session client or a listen stream | A public broadcast to handshake-era sessions, and list changes that propagate through a custom provider |
| `Catalog` collision check (`catalog.py`) | `AggregateProvider` warns on a duplicate tool name and serves one | An option rejects duplicates |
| Backend swap behind `Catalog` (`operations.py`) | No public way to replace providers in one step | A public atomic remove-or-replace provider API |
| `Execution.ensure_catalog` (`sandbox.py`) and `Gateway.dispatching`, read in `Catalog._list_tools` (`catalog.py`) | CodeMode's `call_tool` lists the whole catalog before every call, to find the tool by name. An execution reads the catalog once, and each call hands CodeMode the one tool it is about to call | CodeMode resolves a known name with `get_tool`, or snapshots the catalog per execution |
| `OneToolSandbox` and `call_tools` (`sandbox.py`) | `MontySandboxProvider` takes no print callback; Monty's `gather` has no `return_exceptions` | A provider print-callback option and per-item gather outcomes |
| `rank` (`discovery.py`) | FastMCP's BM25 index is private and its Search renderer cannot carry a call line | A public search index, or a renderer with extra fields per hit |
| Unawaited-call report (`sandbox.py`) | Monty does not report futures the code never awaited ([pydantic/monty#172](https://github.com/pydantic/monty/issues/172), [#821](https://github.com/pydantic/monty/issues/821)) | Monty reports them |
