# Logging

Use `onetool.diagnostics.event` with the runtime's logger. `logging_context` installs the owned handlers once: stderr always, as text, and a rotating file when `logging.file` is set, as text or JSON per `logging.format`. Do not add per-call handlers or turn on upstream libraries' wire or debug logs.

Every event has a time, level, fixed event name and the safe fields that apply: process, client, request ID, server, tool, counts, duration, outcome and error category. INFO follows a session (client, connections, listing, searches, reloads, calls); DEBUG adds requests, naming and listing steps and refusals; WARNING and ERROR report failures.

Never log code, arguments, results, header values or environment values. Redaction is a second defence, not permission to pass payloads to a logger. A value becomes a mask only at eight characters or more (`MASK_MIN` in `secrets.py`); the rules are in [security](../../docs/learn/security.md#what-gets-masked). Keep that limit documented.

Records are capped at 8 KiB. The file rotates at 10 MiB with three backups, under a `<file>.lock` so several processes can share it; failing to open it is a fatal start-up error. Child stderr is discarded.

Carry the current request ID across nested calls. Distinguish a timeout from a confirmed cancellation, and report an interrupted call's outcome as unknown. Client-facing MCP logging is the protocol's separate channel.
