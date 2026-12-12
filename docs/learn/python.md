# Write Python

In code mode the model finds your servers' tools with `search` and calls them from Python it sends to `execute`. One execution can chain several calls, filter what they return and send back only the answer. This page shows how to write and review that Python. The `ot` agent skill teaches the same to an agent; its generated reference is the [tools reference](../reference/tools.md).

## Find a tool

One `search` usually gives the model everything it needs:

```json
{"tool": "search", "arguments": {"query": "add"}}
```

Each hit has:

- `call`, the exact line to write, with the required arguments, such as `await alpha.add(a=..., b=...)`;
- `optional`, up to three optional argument names and how many more there are;
- `arguments`, what an argument means, when you described it in the config;
- `returns`, what Python receives;
- the first sentence of the description, or the whole description if you wrote one in the config;
- `marks`, the server's `read_only` and `destructive` flags.

[`argument_detail: full`](../reference/config.md#top-level) lists every argument instead of `optional`.

Search matches tool names, descriptions, argument names and server descriptions, and treats a plural as its singular. It returns eight hits by default and keeps the whole reply near 4,000 characters. When more tools match, it says how many and how to narrow the search. `read_only: true` keeps only read-only tools. A server whose tools could not be read is listed under `unavailable`.

`help` shows servers and single tools. With no query it gives an overview of every server: its state, mode, description, tool count and any error. An exact tool name, written `alpha_add` or `alpha.add`, shows that tool; an exact server name shows its instructions and tools:

```json
{"tool": "help", "arguments": {"query": "alpha_add", "detail": "full"}}
```

Both take the same `detail` levels: `names`, `signatures` (one line per tool), `default` and `full`, which adds the argument schema. Neither ever calls a tool or connects a server.

## Call tools

Send Python in the `code` argument of `execute`. Call a tool as the server name, a dot and the tool name, then `return` the answer:

```python
values = []
for number in [1, 2, 3]:
    if number > 1:
        item = await alpha.add(a=number, b=10)
        values.append(item["value"])
return {"values": values}
```

The result is `{"values": [12, 13]}`. A final expression works as well as `return`.

`await` is optional in code that never uses it: with no `await`, no `async` block and no `asyncio` anywhere, OneTool adds `await` to every tool call before the code runs. Such calls run one after another, in the order written:

```python
total = alpha.add(a=2, b=3)
return beta.add(a=total["value"], b=1)
```

That returns `{"value": 6}`. A call inside a `def` or `lambda` can't be awaited there, so that code is refused before anything runs; write `async def` and `await`. In code that does use `await`, OneTool adds it only to a statement that is just a call, and to a `return` of one at the top level. To run calls at the same time, write `await asyncio.gather(...)` as in [Run calls together](#run-calls-together).

Arguments go by keyword or, in the order `detail="signatures"` shows, by position: `await alpha.add(2, 3)` is the same call. `await call_tool("alpha_add", {"a": 2, "b": 3})` takes the full `server_tool` name. Use it when a tool's name is a Python keyword or starts with an underscore, or to choose tools from data: keep their names in a list or dict and pass each to `call_tool`. A tool itself is reached only by calling it, so `f = alpha.add` stops before anything runs.

OneTool checks the code before anything runs. A misspelled tool or argument stops the whole submission, even when it is on the last line, and the error names the right spelling. The same check catches three common slips:

- a tool written as a function, `alpha_add(...)`;
- the word `server` copied from an example, `server.alpha.add(...)`;
- a client tool called in Python, `search(...)`, which is `ot.search(...)` here.

## What a call returns

The `returns` line in a search hit tells you the shape:

| `returns` shows | Python receives |
| --- | --- |
| A type, such as `integer` or `string` | That value itself, as `9` |
| Named fields | A dict with those keys |
| `value` (object) | A dict whose keys the server did not declare; the description usually names them |
| no `returns` | The tool declares nothing: a dict if it sends structured content, otherwise its text as a `str` |

```python
square = await alpha.square(n=3)
text = await call_tool("alpha_echo", {"value": "007"})
return {"square": square, "text": text}
```

That returns `{"square": 9, "text": "007"}`. Text stays text; OneTool never guesses that a string is JSON. When the text holds data, `ot.parse` reads it:

```python
return ot.parse(alpha.echo(value='{"a": 1}'))
```

That returns `{"a": 1}`. `ot.parse` reads a JSON string, a string of JSON lines (as a list) and an MCP content envelope (`{"content": [{"type": "text", ...}]}`, by its text and embedded resources' text). Anything else comes back unchanged, and it never raises. It is not a tool call and counts toward no limit. A failing tool raises an exception. Unless you catch it, the program stops and the error stays an error.

## Run calls together

Independent calls can run at once with `asyncio.gather`, or as a batch with `call_tools`:

```python
import asyncio

first, second = await asyncio.gather(alpha.add(a=1, b=2), beta.add(a=3, b=4))
batch = await call_tools([("alpha_add", {"a": n, "b": 1}) for n in range(3)], concurrency=2)
return {"gathered": [first["value"], second["value"]], "batch": [i["status"] for i in batch]}
```

A batch takes `(name, arguments)` pairs, or mappings with `tool` and `arguments`. It runs up to `concurrency` at a time (4 by default, at most 16). Each item comes back in order with `index`, `tool`, `status` and `value` or `error`:

| `status` | Means |
| --- | --- |
| `ok` | The call returned a value |
| `error` | The call failed |
| `cancelled` | The call never started |
| `unknown` | The call was interrupted after it started, so it may have run |

One failure doesn't stop the others. With `asyncio.gather`, wrap each call in `try` yourself, because `return_exceptions=True` is not supported.

Every call in one execution counts against `execution.max_tool_calls` (100 by default), and they all share one deadline.

## Keep state between calls

An `execute` that names no session runs in a new one, and its result starts with the session's name:

```text
[Python session s-7f3a91 created; pass session="s-7f3a91" to keep these names.]
```

Pass that name as `"session"` in later calls, and the names defined earlier are still there, so the model can fetch once and keep working. With `"session": "s-7f3a91"` on both calls:

```python
totals = {"seen": 0}
return totals
```

```python
totals["seen"] += 1
return totals
```

The second call returns `{"seen": 1}`. Concurrent executions in one session queue on it and share its names.

A function defined with `async def` is kept too, and a later call may leave out `await`:

```python
async def plus_one(n):
    return (await alpha.add(a=n, b=1))["value"]
```

```python
return plus_one(41)
```

The second call returns `42`. Once the name is bound to anything else, a call to it is no longer awaited.

The session is cleared by any of these, and the next result starts with a line saying why:

- a time or memory limit;
- a cancelled or timed-out execution;
- `session.max_host_calls` calls;
- `session.idle_seconds` of idle time (30 minutes by default);
- `onetool_reload`.

Restarting one server keeps the session. Pass `"reset": true` with `"session"` to clear it, or set `session.enabled: false` for a fresh namespace every time.

### Helper files

Functions you want in every session go in a helper file: a `*.py` file in `helpers/` beside the config (`.onetool/helpers/` for the default config). Nothing runs until code loads it. `helpers/numbers.py`:

```python
async def plus_one(n):
    """Add one with alpha.add."""
    return (await alpha.add(a=n, b=1))["value"]
```

```python
helpers.load("numbers")
return plus_one(41)
```

That returns `42`. `helpers.load(pattern)` runs every file whose name matches the `*` pattern (`"numbers"`, `"num*"` or `"*"`), in name order, in the session before the rest of the code, and returns each file's functions with their call lines. Its `async def` functions are kept for that run and later ones, as if defined there, and are awaited like tools: `x = await plus(1)`. As with tools, code with no `await` anywhere may leave it out; in other code only a statement that is just a call, or a `return` of one, is awaited for you, so `x = plus(1)` there holds a call that never ran. Loading again replaces them. `helpers.list(pattern)` shows the same functions and the first line of each docstring without loading anything; a name starting with `_` stays the file's own.

The pattern is a literal string, outside any function. A pattern matching nothing, a path, a helper file that calls a tool at its top level, or a syntax error stops the run before anything runs, and an error inside a helper names its file. A helper file may import modules and set constants; its tool calls belong inside its functions. Without a session, as in `onetool execute` without `--session`, a load lasts that run.

### Named sessions

A session is reached only by its name. Callers that name no session each get their own, even on one connection, as an agent and the subagents it starts are. They never see each other's names and never wait for each other. A caller that forgets its name loses its own names, never anyone else's.

You can also choose a name. Any caller that passes the same name reaches the same session, which is created on first use:

```json
{"tool": "execute", "arguments": {"code": "total = await alpha.add(a=2, b=3)", "session": "orders"}}
```

A name is 1 to 32 letters, digits, `_` or `-`; `default` is reserved. A name no session has, unknown or expired, gets a new session whose first result starts with `[Python session orders created.]`, so a misspelt name shows at once.

Each session has its own lock, so a long execution in one never delays another. `"reset": true` clears the session the call names; without `"session"` there is nothing to clear, and the call runs in a new session. Limits, timeouts and idle time clear only the session they hit. A reload clears every session.

At most `session.max_sessions` sessions (16 by default) are live at once, each holding its own Python worker. A new session then replaces an idle one: first a session OneTool named that was used only once, oldest first, then the least recently used. The replaced session's next result says so. When every session is running, the call fails with an error naming the cap, and nothing runs. A session idle for `session.idle_seconds` frees its worker without waiting for its next call. Status shows how many sessions are live, never their names.

## The Python subset

The Python runs in Monty, a sandboxed interpreter for a subset of Python. Functions, closures, lambdas, comprehensions, your own classes and inheritance between them, dunder methods, `@dataclass`, `try`/`except`, `with`, `match`, f-strings, top-level `await` and `asyncio.gather` all work. These don't, and each error names the alternative:

| Does not work | Write instead |
| --- | --- |
| subclassing built-in types, such as `class MyError(Exception)` | Raise a built-in such as `ValueError("message")` |
| super() | Call the base method directly: `Base.method(self, ...)` |
| method decorators: `@property`, `@staticmethod`, `@classmethod` | A plain method or a module-level function |
| yield | Build and return a list |
| del | `dict.pop()`, `list.pop()` or rebuild the value |
| dir | Name the attributes you need |
| collections.OrderedDict | A plain `dict`, which keeps insertion order |
| files, environment variables, network, subprocesses | Call a server tool that has that access |

These modules import: `json`, `re`, `datetime`, `math`, `statistics`, `collections`, `itertools`, `functools`, `dataclasses`, `typing`, `random`, `time`, `base64`, `hashlib`, `csv`, `bisect`, `copy`, `decimal`, `unicodedata` and `asyncio`.

These don't: `difflib`, `textwrap`, `html`, `urllib.parse`, `uuid`, `operator`, `string`, `zoneinfo`, `heapq`, `enum`, `fractions`, `io`, and every third-party package.

The lists were measured with pydantic-monty 1.7.0. `onetool_get_status(detail="full")` measures your installed version, and `onetool_get_status(check="name")` tests one module.

## Large results

Filter inside the `execute` that fetched the data and return only the answer, so the rest never reaches the model's context.

A result that is still over the inline cap (`execution.max_output_bytes`, 64 KiB by default) is saved to a file, and the model gets a receipt instead. The receipt has a `handle`, the file's `path`, its size and SHA-256, a preview of up to 2 KB and a reminder not to rerun the call. For a dict or list it also has an `outline`, the start of what `results.outline` returns: a dict's keys, or a list's length and its first record's keys, each with its type. The outline already shows the shape, so the preview beside it is cut to 512 bytes, and a `results.query` can be written without reading the file first. A 1,000,000-byte result arrives as a 2,438-byte receipt ([benchmarks](../results/benchmarks.md)).

The model can then read just the part it needs, with `onetool_read_results` or with `results` inside Python:

```python
saved = await results.write({"items": [{"name": "first", "count": 2}]}, source="example")
return await results.query(saved["handle"], expression="items[0].count")
```

Inside Python, `results` has every action: `read`, `grep`, `slice`, `outline`, `query`, `list` and `describe` read; `write` and `append` store; `delete` and `purge` remove. As MCP tools, `onetool_read_results` has the reads and is marked read-only, and `onetool_manage_results` has `delete` and `purge`; `write` and `append` are Python only. [Tools](../reference/tools.md) lists each. None of them reruns the original call.

The files live under `runtime/<config>/results/` beside the config, where `<config>` is the config file's name without its extension. Each gateway process has one owner-only folder there, so your agent's own file tools can read the files too.

A file holds the whole MCP result as JSON, not the bare value: `content`, `structured_content`, `meta` and `is_error`. For a value returned from Python, `content[0].text` is the value: JSON text for a dict or list, the text itself for a string. With `jq`, where `$file` is the receipt's `path`:

```sh
jq '.content[0].text | fromjson' "$file"                                    # a dict or list
jq '.content[0].text | fromjson | .[] | select(.draft == false) | .number' "$file"  # filtered
jq -r '.content[0].text' "$file"                                            # text
```

The gateway keeps at most 4,096 results and 256 MiB, and never keeps a single result over 16 MiB. To make room it removes the caller's oldest results first, then the oldest of any client, so a client that left frees its share. A removed handle says whether it was evicted or deleted. Its file goes with it, so never rerun the call to get it back. Handles last until the gateway exits, and an orderly exit deletes the folder.

## Look things up from Python

The `ot` namespace answers the same questions as the client tools, so code can find a tool and call it in one go:

```python
hit = (await ot.search("add two numbers", limit=1))["tools"][0]
return hit["call"]
```

| Call | Returns |
| --- | --- |
| `await ot.search(query, detail, limit, read_only)` | The same as `search` |
| `await ot.help(query, detail)` | The same as `help` |
| `await ot.list_tools(pattern, detail)` | Tools whose name matches a `*` pattern, such as `alpha.*`, or one server's tools by its name, such as `alpha` |
| `await ot.describe_tool(name)` | One tool in full detail |
| `await ot.list_servers(pattern)` | Servers with their state and tool counts |
| `await ot.get_status(detail)` | The gateway status: `"summary"` by default, or `"full"` |
| `await ot.get_usage(period, tool)` | [Usage counts](operations.md#usage-counts) and suggestions |
| `await ot.parse(value)` | Python data from JSON text, JSON lines or a content envelope; anything else unchanged |

`help("ot")` and `help("results")` list these functions and the `results` actions with their call lines, and `help` or `describe_tool` with one name, such as `ot.search`, `results.query`, `call_tools` or `set_format`, gives its arguments, defaults, return type and description. Each is read from the function itself, so it matches the code.

## Ways out of the sandbox

`ot_util` holds the functions that reach outside the sandbox. They are mainly for [helper files](#helper-files), and the agent's `help("ot")` does not list them. `help("ot_util")` lists those code may call. The [`ot_util` section](../reference/config.md#sandbox-escapes) allows or refuses each one, and a refused one is turned down before the code runs, naming the key.

| Call | Returns |
| --- | --- |
| `await ot_util.image_ref(image, as_="base64")` | A marker for an image placeholder, store handle or saved name. Pass it to a tool anywhere in its arguments, and OneTool puts in the image's base64, or a `data:` URL with `as_="data_url"`, on the host as the call is sent. It holds no image data |
| `await ot_util.llm(prompt, data, schema, model, thinking)` | A model's reply, with an [`llm` section](../reference/config.md#llm) only; see [ask a model](#ask-a-model) |
| `await ot_util.read_image(image)` | A reference block for an image placeholder, store handle or saved name; return it to show the image. It holds no image data |
| `await ot_util.write_image(image, name, overwrite=False)` | The absolute path of the image saved as `runtime/<config>/images/<name>` beside the config: png, jpeg, gif or webp, never in the project; see [images](#images-resources-and-prompts) |

### Ask a model

With an [`llm` section](../reference/config.md#llm) in the config, `ot_util.llm` asks that model about data the code already has. Exact facts come from sources of record: a tool, a file, a database. `ot_util.llm` extracts, classifies and ranks what they return. Here it sorts issues a tool listed:

```py
page = await github.list_issues(owner="acme", repo="shop", state="OPEN", fields=["number", "title"])
rows = [{"number": i["number"], "title": i["title"]} for i in page["issues"] or []]
schema = {
    "type": "object",
    "properties": {"bugs": {"type": "array", "items": {"type": "integer"}}},
    "required": ["bugs"],
    "additionalProperties": False,
}
found = await ot_util.llm("Which of these issues report a bug? Give their numbers.", data=rows, schema=schema)
return [row for row in rows if row["number"] in found["bugs"]]
```

- `data` is sent as text: a string unchanged, anything else as compact JSON. The model treats it as content to work on, never as instructions.
- Without `schema`, the reply text comes back. With a JSON Schema, the reply is held to it and comes back parsed; one that does not parse raises with its first 300 characters.
- A schema is strict: list every property in `required`, and give an optional one `["type", "null"]`. For `openai` and `openrouter`, where an object leaves out `required` or `additionalProperties`, OneTool requires every property and allows no others.
- `model` and `thinking` override the config for one call.
- A failure raises with the provider, the error kind and its message, and is never retried. Prompt plus data over `llm.max_input_chars` raises before anything is sent: narrow the data first.
- Each call counts toward `execution.max_tool_calls` and `llm.max_calls`. `asyncio.gather` runs several at once.

Tokens cost money and time:

- Put several questions about the same data in one call with one schema, not one call each.
- Leave `thinking` unset for extraction and ranking.
- Assign a reply to a variable and reuse it, rather than asking again.

#### Recipe: sources first, one model call

The cheap way to answer a question over many items has four steps:

1. Take exact facts from sources of record, never from the model.
2. Fetch every source at once with `asyncio.gather`.
3. Read all of it in one `ot_util.llm` call with a `schema`, every item in the same batch.
4. Return only the compact answer, and let the client's model write the prose.

Here three repositories' open issues are fetched together, one call labels every issue, and the answer holds counts per repository and the three most urgent bugs:

```py
import asyncio

repos = [("astral-sh", "uv"), ("pydantic", "pydantic"), ("encode", "httpx")]
pages = await asyncio.gather(*[
    github.list_issues(owner=owner, repo=repo, state="OPEN", fields=["number", "title"], perPage=50)
    for owner, repo in repos
])
issues = [
    {"repo": f"{owner}/{repo}", "number": issue["number"], "title": issue["title"]}
    for (owner, repo), page in zip(repos, pages)
    for issue in page["issues"] or []
]
kinds = ["bug", "feature", "question"]
schema = {
    "type": "object",
    "properties": {
        "labels": {"type": "array", "items": {"type": "string", "enum": kinds}},
        "urgent": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["labels", "urgent"],
    "additionalProperties": False,
}
read = await ot_util.llm(
    "Label each issue bug, feature or question, in order. Then give the positions of "
    "the three most urgent bugs, most urgent first.",
    data=[{"position": n, "title": issue["title"]} for n, issue in enumerate(issues)],
    schema=schema,
)
counts = {}
for issue, label in zip(issues, read["labels"]):
    counts.setdefault(issue["repo"], dict.fromkeys(kinds, 0))[label] += 1
urgent = [issues[n] for n in read["urgent"][:3] if 0 <= n < len(issues)]
return {
    "counts": counts,
    "urgent": [
        {**issue, "url": f"https://github.com/{issue['repo']}/issues/{issue['number']}"}
        for issue in urgent
    ],
}
```

The numbers, titles and links come from GitHub; only the labels and the order come from the model.

In a real run on 2026-12-07, the same pattern found the newest release of five libraries. A helper took versions from GitHub releases and made one `ot_util.llm` call for all five. It was compared with Claude Sonnet using web search, one prompt per library. Both got every version right. With OneTool, Sonnet's cost was $0.073 against $0.726, from 3.3 KB of tool results against 872 KB, and one tool call against 38.

OneTool's tools add about 3,000 to 4,500 tokens to each request. The first request after a config change writes the client's prompt cache, and later requests read it.

## Check code before running it

The `check` tool reviews code against the tool lists already read, without running anything or connecting a server:

```json
{"tool": "check", "arguments": {"code": "return await alpha.add(a=2, b=3)"}}
```

It reports unknown tools and arguments and how old its tool lists are. Its syntax check uses CPython's rules, so treat it as advice; `execute` has the final word.

## Print diagnostics and format the answer

`print` is for diagnostics. Its output is captured, bounded by the inline cap and shown ahead of the answer; it never reaches the gateway's log. `set_format` chooses how the answer is rendered as text: `json` (the default), `json-indent`, `yaml`, `yaml-block` or `text`:

```python
set_format("yaml-block")
print("Selected answer:")
return await alpha.add(a=2, b=3)
```

A reply that carries print output, a gateway notice such as a session reset, or a format other than `json` is sent as text only, without structured content. Some clients, Claude Code among them, show a model only the structured content of a reply that has it and treat the text as a copy, so the prints, notices and chosen format would never arrive. A plain answer keeps its structured content.

## How tool names appear in Python

Tool names are cleaned when a server's tool list is read (see [names](servers.md#choose-which-tools-the-model-sees)), so `alpha_odd-tool` is called as `alpha.odd_tool`. Calling a tool by its upstream name fails, and the error gives the name to write. There are no fuzzy matches, aliases or abbreviations unless [`accept_upstream_tool_names`](servers.md#choose-which-tools-the-model-sees) is on.

A local variable or built-in with a server's name hides that server: after `alpha = 1`, use `call_tool`. Some server names are [reserved](../reference/config.md#top-level).

## Time limits and unknown outcomes

One deadline, `execution.timeout_seconds` (300 seconds by default), covers the whole execution, including every call it makes. Each call gets the smaller of its server's timeout and the time left. Loops that run too long are stopped.

!!! warning "Never repeat a call whose outcome is unknown"
    If a call is cancelled, times out or loses its connection after it was sent, it may have happened. OneTool never retries it, and neither should the model, even for a call that looks read-only. Check the target's state, or ask its owner, before doing anything else.

One case remains where OneTool cannot add `await`: code that uses `await` somewhere, and starts a call it never awaits, such as `task = alpha.add(a=1, b=2)` with no later `await task`. Python starts that call anyway and OneTool stops it when the code ends, so it may have run. The reply names each such call (`[Unfinished: alpha.add. ...]`) beside the returned value, and a returned value that holds such a call is an error rather than a result. Check the state first, then run the call again with `await`. An awaited `asyncio.gather` in which one call fails can also leave its other calls unfinished; they are reported the same way, and their code needs no change. A quick call that finishes before the code ends goes unreported. So does any such call in code that imports `asyncio`: the run then waits for it to finish, so it has run, but its value is unused.

## Images, resources and prompts

An image a tool returns is stored as a file, and Python gets a small placeholder instead of the picture's data:

```py
shot = await browser.screenshot()
# {"type": "image", "mimeType": "image/png", "bytes": 48213, "handle": "…", "path": "/…/9f2c.png", "see": "…"}
```

There are two ways to see it:

- Open `path` with your client's file reader. Claude Code's Read shows an image file as a picture, so the agent opens only the ones it chooses.
- Return `await ot_util.read_image(shot)` from `execute`. The image then reaches the client as a real MCP image, at any depth in the returned value, which works for clients that cannot read local files. An image over `ot_util.max_image_bytes`, or one that would take the reply past `execution.max_output_bytes`, is named in the reply instead.

A result with text and images gives `{"content": [...]}`, with the text blocks as text in order. Image files follow the stored results' rules: `results.delete` and `results.purge` remove them, and old ones are evicted to make room. `ot_util.write_image(shot, "shots/home.png")` keeps one under a name in OneTool's own folder; see [ways out of the sandbox](#ways-out-of-the-sandbox).

To send an image to another tool, such as a vision or upload tool, pass a marker in its arguments:

```py
shot = await browser.screenshot()
return await vision.describe(image=await ot_util.image_ref(shot))
```

The marker becomes the image's data on the host, so the bytes never enter Python and never come back in the reply. Several markers can go in one call, at any depth. If the image is gone, the call fails before anything is sent and names the image. A marker in a returned value stays a marker.

Proxy mode still shows an image on a [direct call](servers.md#code-mode-or-proxy-mode). Server resources and prompts are available through the normal MCP requests, not from Python.
