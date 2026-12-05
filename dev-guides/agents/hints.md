# Agent hints

- Read `AGENTS.md`, the active record and its evidence before implementing. Preserve the user's scope and pre-existing changes.
- Check the pinned FastMCP public APIs before adding code. Prove new upstream assumptions with a small POC. Use documented Provider hooks; do not access private attributes.
- Keep one runtime object and one event loop. Python execution is native CodeMode in persistent Monty sessions, one per client and one per `session` name, unless `session.enabled` is false.
- Treat cancellation sources separately. Client cancellation/shutdown propagate; only the operation's own drain cancellation becomes a tool error.
- Never replay a dispatched call. Unknown outcomes remain unknown, including timeouts and connection loss.
- Keep payloads out of diagnostics. Use server/tool identifiers, duration, outcomes and safe categories. Review configured-secret handling when changing error text.
- Choose tests by [testing](../practices/testing.md): its approval list and harness table decide what to run. Never introduce credentials into routine tests. Explain failures and skipped coverage.
- Read [workspace](../practices/workspace.md) before Git operations. Never modify preserved checkouts.
- Do not put session roles, temporary decisions or unmeasured performance claims in durable guides; numbers come from `just benchmark`. Keep task history in its planning record.
