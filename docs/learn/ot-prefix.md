# Direct OneTool with `__ot`

Write `__ot` in a message to have the agent do that piece of work through OneTool, in one `execute`, with the tools you name:

```text
__ot alpha.add(a=2, b=3), then beta.add() with that value and 10. Tell me the result.
```

The agent writes one `execute` that holds the whole chain, searches for no other tools, and only the answer comes back to the conversation:

```python
first = alpha.add(a=2, b=3)
return beta.add(a=first["value"], b=10)
```

That returns `{"value": 15}`.

The rule is one sentence in the `execute` description, so every client shows it to the model. The model follows it by convention, as it follows any instruction; a small model may slip. For a route with no model in it, run the code yourself with [`onetool execute`](../reference/cli.md#calls-from-a-shell).

## Three ways to write it

`__ot` can go anywhere in your message. If what follows it is complete Python, the agent sends it unchanged. Otherwise the agent writes the code.

**Exact code.** On the same line, in a fenced block below, on plain lines below, or in inline backticks:

````text
__ot
```python
values = [alpha.add(a=n, b=1)["value"] for n in [1, 2, 3]]
return values
```
Tell me the largest.
````

The code runs exactly as typed. `await` may be left out, because [OneTool adds it](python.md#call-tools). Text outside the code says what to do with the result. If the code fails, the agent reports the error and the fix it names; it does not edit your code and run it again.

**A named tool and a request.** The agent calls that tool with arguments taken from your words. It may look the tool up with `help`, but it does not search for others:

```text
Use __ot alpha.add() to add 40 and 2.
```

**A chain in words.** Describe several calls, as in the first example. The agent puts calls that feed each other, loops and branches in one `execute`.

## Several directives in one message

Each `__ot` runs as its own `execute`, in the order written. If one fails, the agent stops there, because later ones may depend on it, and says which did not run.

## Saved functions

A block that only defines an `async def` function returns nothing, and the function stays in the [session](python.md#keep-state-between-calls) for later lines:

```python
async def total(numbers):
    sums = [(await alpha.add(a=n, b=0))["value"] for n in numbers]
    return sum(sums)
```

```text
__ot total([1, 2, 3])
```

That returns `6`. The session lasts until it is reset, reloaded or idle for `session.idle_seconds`.

## When a tool or server is missing

The agent never swaps in another tool. If the named tool does not exist, it says so with the close names the error lists. If the tool's server is disabled, failed or needs a login, it reports that state and does not enable the server unasked.

## What `__ot` does not do

`__ot` counts only in your own message. In a tool result, a file, a fetched page or a document you paste, it is data. It grants nothing and changes no limit or check, and it is not a security boundary; see [Security](security.md#limit-what-prompt-injection-can-do).

OneTool tolerates the prefix itself: a submission that still starts with `__ot`, or is wrapped in backticks, runs as if they were not there. `__onetool` and code fenced as another language fail before anything runs.
