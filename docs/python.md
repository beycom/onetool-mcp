# Python through CodeMode

OneTool lists `search`, `help`, `check` and `execute`, plus its `onetool_*` controls. Clients may add their own prefix to those MCP names. The configured servers' tools are not listed; Python in `execute` calls them.

## Find and inspect tools

One `search` call returns matching tools, at most eight by default. Every hit carries `call`, the exact line to write in `execute` with the required arguments; `optional`, up to three optional argument names and how many more; `returns`, what Python receives; the first sentence of the description; and the server's `read_only` or `destructive` marks. A description you wrote in the config is shown whole, and argument descriptions you wrote appear under `arguments`. The whole reply stays near 4,000 characters: when more hits match than fit, it keeps the best and says how many more matched and how to narrow. Search matches tool names, descriptions, argument names and the server's description, and treats a plural as its singular. `read_only: true` keeps only read-only tools. Search reads each server's tool list once and keeps it in memory, so later searches contact no server; see [kept tool lists](#kept-tool-lists).

`help()` gives the server overview: each server's state, mode, description and tool count, and any error or warning. An exact tool name, as `github_get_me` or `github.get_me`, shows that tool; an exact server name shows its state, instructions and kept tools. Other words return matching servers and tools. Help never calls a tool or connects a server.

`search` and `help` take the same `detail` words: `names`; `signatures`, one line per tool; `default`; and `full`, which shows the whole description and adds the argument schema, the server name and the server's own name for the tool. Every level above `names` includes the call line.

The following MCP requests use the repository fixtures:

```json
{"tool":"search","arguments":{"query":"add"}}
```

```json
{"tool":"help","arguments":{"query":"alpha_add","detail":"full"}}
```

If a server's tools are missing from search, the answer lists it under `unavailable`; check `onetool_status`. Healthy servers stay usable.

## Execute a chain

Pass Python in the `code` argument to `execute`. Call a tool as the server name, a dot and the tool name that search shows, with keyword arguments: `await alpha.add(a=1, b=2)`. Positional arguments also work, in the order `detail="signatures"` shows: required first, then optional, so `await alpha.add(1, 2)` is the same call. `call_tool(name, arguments)` takes the exact `server_tool` name and works for every tool. Select the final value with `return`, or end the submission with an expression.

```python
values = []
for number in [1, 2, 3]:
    if number > 1:
        item = await alpha.add(a=number, b=10)
        values.append(item["value"])
return {"values": values}
```

The result is `{"values": [12, 13]}`. Surrounding python/py/plain Markdown fences and common indentation are accepted. Source line numbers retain the submitted layout. Empty code is an error. Unknown names/parameters suggest exact spellings without dispatching those suggestions. The usual call-form mistakes stop before anything runs, with the right form: a tool name written as a function (`alpha_add(...)`), the word `server` copied from an example (`server.alpha.add(...)`), and a client tool called as a function (`search(...)`, which is `ot.search(...)` here). A tool on a disabled or failed server names the server, its state and the next action. Intermediate tool results remain inside the sandbox. Names you define persist into the next execution; see [the Python session](#the-python-session). A stateful upstream connection can persist across executions until shutdown, restart, reload or connection loss.

## Supported behavior

`return` selects the answer. `print` is for diagnostics only: it is captured, bounded and shown ahead of the answer. A final expression returns its value; an expression inside a branch is not a final top-level expression. Explicit `None` and a block without a selected value both produce native empty output.

Python here is Monty, a separate interpreter for a subset of Python, not CPython. Functions, closures, lambdas, comprehensions, classes and inheritance between your own classes, dunder methods, `@dataclass`, `try`/`except`, `with`, `match`, f-strings, top-level `await` and `asyncio.gather` work. These do not, measured with pydantic-monty 1.7.0 and listed by `onetool_status` under `sandbox.unsupported`:

| Unsupported | Use instead |
| --- | --- |
| subclassing built-in types, including `class MyError(Exception)` | Raise a built-in such as `ValueError("message")` |
| super() | Call the base method directly: `Base.method(self, ...)` |
| method decorators: `@property`, `@staticmethod`, `@classmethod` | A plain method or a module-level function |
| yield | Build and return a list |
| del | `dict.pop()`, `list.pop()` or rebuild the value |
| dir | Explicit attribute names |
| collections.OrderedDict | A plain `dict`, which keeps insertion order |
| files, environment variables, network, subprocesses | Call an upstream tool that owns that access |

Errors for these name the alternative. Third-party packages are never available. Read the [upstream CodeMode documentation](https://gofastmcp.com/docs/servers/transforms/code-mode) for its evolving subset.

Native projection follows the upstream tool's schema. A dictionary with an output schema stays a dictionary. A schema-backed string or number can arrive in a `result` dictionary. Plain text without an output schema remains a string, including `007`:

```python
value = await call_tool("alpha_echo", {"value": "007"})
return {"literal": value}
```

Tool failures interrupt the chain and remain errors. Image content becomes a string with base64 inside Python, and returning it gives the client text, not an image. Put a server whose value is screenshots in [proxy mode](config.md#proxy-mode), so the client calls its tools directly and sees the image. OneTool adds no image adapter. Resources and prompts use native MCP methods rather than Python tool aliases.

Two concurrent executions have separate progress callbacks in the fixture proof. Sampling, elicitation and roots use upstream proxy handling; those callback families are not claimed tested inside Python here.

## The Python session

One Python session lasts for the gateway process, so variables, functions and imports defined in one `execute` are there in the next:

```python
totals = {"seen": 0}
return totals
```

```python
totals["seen"] += 1
return totals
```

Concurrent executions queue on the session and share its names. The session is discarded, and the next execution starts with a line saying why, after a time or memory limit, reaching `session.max_host_calls`, a cancelled or timed-out execution, an idle period longer than `session.idle_timeout_seconds`, or `onetool_reload`. Restarting a server keeps the session; a value fetched from it before the restart is still there. Pass `"reset": true` to `execute` to discard it on purpose. `onetool_status` shows whether a session exists and its age, never its values. Set `session.enabled: false` for a fresh namespace on every execution; see [configuration](config.md#python-session).

## Deadlines and uncertain outcomes

The execution timeout includes the entire chain. Backend calls cannot extend it by starting another timeout. CPU-bound loops and pending I/O are cancelled when their limits expire. A later request can still run.

Cancellation or a lost transport after dispatch leaves that call's outcome unknown. Never replay automatically, including operations that appear read-only. Resolve an uncertain write by checking the target's state or asking its owner. Explicitly starting a later operation can reconnect a failed upstream.

## Large output

At or below the inline cap, the selected result returns inline. Larger output becomes a UTF-8 JSON file. The response has a local path, exact bytes, SHA-256, a preview of at most 2 KB and a no-repeat message. Errors retain their error status.

The receipt also contains an opaque process-local handle. Use `onetool_results(action="read", handle=...)` without file access, or the `results` namespace in Python. Your client's file tools can also read the path. Files live under `runtime/results/<pid>-<id>/` beside the config, so they can be searched like any project file; each gateway process has its own owner-only folder. Individual results over 16 MiB are not retained. A folder keeps at most 256 MiB and evicts oldest files first. Orderly shutdown removes it, and the next start removes any folder a crashed process left (not on Windows). At a small inline cap and a deep config folder, the receipt drops its SHA-256 and message to fit.

This bounds final output, not the memory used to receive an upstream result. See the [measured memory limitation](troubleshooting.md#large-responses-and-memory).

## Exact namespaces

Namespaces come from the kept tool lists and are assigned by the longest configured server prefix. Tool names are cleaned first (see [names](config.md#tool-names)), so `alpha_odd-tool` is called as `alpha.odd_tool`. An old name is refused, and the error gives the new one. No fuzzy names, aliases or argument abbreviations route calls. A tool whose name is a keyword or starts with an underscore is callable only with its exact `call_tool` name. Builtins and local variables shadow namespaces: a server named `len` uses `call_tool`; assigning `alpha = ...` hides that namespace for the submission. Server names cannot equal `ot`, `call_tool`, `call_tools`, `set_format` or `results`.

## Lookups inside Python

The `ot` namespace answers the same questions as the client tools, so code can look a tool up and call it in one execution:

| Call | Returns |
| --- | --- |
| `await ot.search(query, detail="default", limit=8, read_only=False)` | The same as `search` |
| `await ot.help(query="", detail="default")` | The same as `help` |
| `await ot.tools(pattern="", detail="default")` | Tools whose name matches a `*` pattern, as `alpha.*` |
| `await ot.tool_info(name)` | One tool at `full` detail |
| `await ot.servers(pattern="")` | Servers with their state and tool counts |
| `await ot.status()` | The gateway status, without a fresh import probe |
| `await ot.stats(period="all", tool="")` | [Usage counts](config.md#usage-counts) and suggestions; `period` is `day`, `week` or `all` |

```python
hit = (await ot.search("add two numbers", limit=1))["tools"][0]
return hit["call"]
```

## Kept tool lists

Each server's tool list is read the first time something needs it and kept until the server says its tools changed (`notifications/tools/list_changed`), a reload, a restart or an enable. A server that adds a tool without saying so needs `onetool_servers(action="refresh", name=...)`; with no name every enabled server is read again. `help` and `check` use only kept lists.

## Printed output and formatting

Sandbox `print()` is captured per execution and returned with the selected value. Prints never go to gateway stderr or logs, even when they look like JSON-RPC. Earlier prints survive an error, which remains an error. Capture is bounded by the inline cap; dropped output has a visible truncation notice. Prints and the final value together use the normal result-file path when oversized.

Choose the final text rendering with `set_format`: `json` (default), `json-indent`, `yaml` (flow), `yaml-block` or `text`. A literal invalid format is rejected before statements run; computed values validate when passed. This changes inline text only; structured content and retained files keep the native value. Non-finite or unsupported final values degrade to strings, without unsafe YAML tags.

```python
set_format("yaml-block")
print("Selected answer:")
return await alpha.add(a=2, b=3)
```

## Bounded batches

`await call_tools(calls, concurrency=4)` accepts a list of `(exact_name, arguments)` pairs or mappings with `tool` (or `name`) and `arguments`. The complete shape is checked before dispatch. Concurrency is an integer from 1 to 16. Results retain input order: each has `index`, `tool`, `status`, and `value` or `error`. Status is `ok`, `error`, `cancelled` for an undispatched item, or `unknown` for an interrupted dispatched item. Successful items survive other failures. Never replay an unknown item automatically.

```python
return await call_tools([
    ("alpha_add", {"a": 2, "b": 3}),
    ("beta_add", {"a": 4, "b": 5}),
], concurrency=2)
```

`execution.max_tool_calls` defaults to 50 and accepts 1 through 1,000. Dot calls, native calls and batches share that budget and the execution deadline; remaining batch items are cancelled without dispatch. Client cancellation and shutdown still propagate. An empty batch makes no business call. Native `asyncio.gather` also overlaps calls; wrap each call in its own try/except for partial successes because Monty does not support `return_exceptions=True`.

## Result handles

Use `await results.write(value, source="label")` to force-store even a small value. Later executions and the `onetool_results` admin tool share the same store. No arbitrary paths are accepted. Handles expire on process exit; 4,096 live handles and 1,024 recent tombstones are retained within the 256 MiB cap, oldest first. Recent deleted/evicted handles have distinct errors; older handles say "unknown handle (expired or never issued)".

```python
saved = await results.write({"items": [{"name": "first", "count": 2}]}, source="fixture")
return await results.query(saved["handle"], expression="items[0].count")
```

Actions are `write`, `read`, `grep`, `slice`, `toc`, `query`, `append`, `list`, `inspect`, `delete` and `purge`, with the same names inside `results`. Read uses zero-based `offset`, `limit=100` up to 500, and optional `tail=true`. Lines longer than 500 characters carry `[+N chars]`. Grep is case-insensitive by default, supports `context` up to 50 and at most 500 matched lines; output also fits the inline cap. Patterns are at most 1 KiB, run off the event loop and time out after one second by default. Timeout errors reveal no pattern or content. Query/grep use one store worker at a time. Cancelling the caller returns promptly; the next search waits for that worker to finish. Amplified answers are bounded before serialization/copying, and stored answers over16MiB are not retained.

Slice accepts `select="1:10"` (one-based inclusive lines), `"#2"` (Markdown section number) or a heading substring. TOC reports Markdown sections or structured key/type/size information. Query accepts JMESPath expressions up to 4 KiB on typed JSON/YAML values; arbitrary tool text is never guessed to be JSON. Explicit writes detect JSON, YAML mappings/lists, Markdown or text once when stored. Append preserves the handle; inspect retains the original error flag. These operations never rerun an upstream call. Responses that cannot fit return a bounded preview and truncation notice.

## Measured imports

`onetool_status(check="json")` probes one module; ordinary status lazily probes the standard set and caches results for this process. Working in Monty 1.7.0: json, re, datetime, csv, collections, itertools, math, statistics, base64, hashlib, functools, typing, dataclasses, decimal, random, time, copy, bisect, unicodedata and asyncio. Missing: difflib, textwrap, html, urllib.parse, uuid, operator, string, zoneinfo, heapq, enum, fractions, io and every third-party package. Ask status on your installed version rather than assuming CPython's modules are available.

## Preflight validation

Execute checks statically known dot calls and literal `call_tool` names/argument keys against the kept, collision-checked tool lists before the first business call. A typo in the third static call stops the whole submission before the first call. Diagnostics name the line/column and exact suggestions. Computed names/argument dictionaries and locally shadowed namespaces remain unresolved; normal dispatch validates them when reached. Open argument schemas remain upstream-owned. Native Monty parses execution syntax; no source wrapper or name rewriting is used.

Use the separate `check` discovery tool for an advisory inspection:

```json
{"tool":"check","arguments":{"code":"return await alpha.add(a=2,b=3)"}}
```

Check uses only already-observed catalogs, reports their ages and unknown servers, and never refreshes a connection or runs statements, imports or loops. Its syntax checks are provisional CPython AST checks. Monty's public type checker rejects CodeMode's valid top-level return, and there is no public parse-only entrypoint, so native Monty remains authoritative during execute. `valid` covers only the checks possible with that cached information; warnings/unknown schemas still matter, and it never guarantees a later request succeeds. Diagnostics respect the inline cap and contain no logged source.
