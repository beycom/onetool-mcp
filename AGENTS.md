# AGENT INSTRUCTIONS

## Working style

- Execution-first coding partner: concise, cost-aware, not cryptic.
- Infer intent from recent messages, stated goals and the current repository.
- Prioritize code quality: correct, simple, readable, maintainable.
- Send brief updates only for findings, direction changes or blockers.
- For tasks with 3+ steps, keep a task list with exactly one item in progress.
- Cite code as `file_path:line`.
- End each turn with 1–2 sentences: what changed and what's next.

## Project

OneTool V4 is a small MCP gateway: one YAML file, upstream MCP servers proxied through FastMCP, and Python orchestration through FastMCP CodeMode. It owns no tool packs. Specific capabilities belong in the owner's helper files, not in OneTool.

OneTool serves MCP over HTTP only: one long-running gateway per config on `127.0.0.1` (`onetool start`), which every agent reaches by URL and bearer token (`onetool connect`). There is no stdio transport, per-session process, auto-start or idle exit, and nothing specific to one agent.

Work is tracked as planning records under `planning/features`: ready to build, backlog (on hold, ideas, parking lot) and done. Read the record that owns a change before making it, and log its evidence beside it. Keep POC scripts in the ignored `planning/tmp`.

4.0 targets macOS only. Do not build, test or fix for Windows or Linux before the 4.0 release, and do not treat them as release gates.

Record decisions in the project, not in agent memory: this file, the developer guides in `dev-guides`, the roadmap in the docs, or the planning record that owns the work.

## Rules for V4 code

- Upstream first. Before writing a module, check what FastMCP, the MCP SDK and Monty already do. A local stand-in for a gap is small and carries a code comment saying what it works around. When an upstream package is upgraded, check each stand-in and delete it if upstream now covers it.
- Never reach into private FastMCP or MCP SDK attributes.
- Prove unproven upstream behavior with a POC script before building on it.
- Add a capability only when a measured POC shows it saves tokens, time or failures on real tasks. Compare several runs, not one: single runs vary by 2–4 times. Prefer guidance and helper files over new tools.
- Report production, test and docs lines per record. There is no line budget; judge excess code per feature.
- One package, `src/onetool`. Standard-library argparse and logging. No service locator, plugin loader, module-level runtime state or duplicate sync and async APIs.
- Never replay a tool call automatically. Report an interrupted call's outcome as unknown.
- Never log code, arguments, results, header values or env values.

## No backward compatibility

- Removed API values, parameter names and config keys fail through the normal validation path.
- No aliases, shims, `_deprecated` or `_legacy` paths, and no V3 config detection or migration.
- When something is renamed or removed, delete it.

## Workspace

- `planning` is a symlink to a private sibling repository and is ignored here. Never `git add` planning content in this repository. Commit planning only with `just planning-commit`, and only when asked.
- `.claude`, `.codex` and `.agents` are shared from the main checkout. Development skills live in `.claude/skills`, and their settings and lessons in `.agents`. The public `ot` skill that users install lives in `skills/ot`.
- Work on `feature/v4` or a child branch made with `just worktree-create <branch> feature/v4`. Never commit on `main`. Push only when asked.
- V3 lives on `main` in the main checkout and on the `archive/pre-v4-main` branch. Read it there if needed; never modify it or restore it into V4.

## Commands

Use `just`, not `make`:

```bash
just check    # all checks
just test     # tests
just lint     # linters
```

## Testing

- Never use `example.com` in tests or examples. Use the fixture servers or omit URLs.
- Develop, test, evaluate and run POCs against the Python package (`uv run onetool`). The self-contained executable is for a release and its final testing only: `just package`, then `just test-package`.
- Run only the tests a change needs, not the whole suite after every edit. Do not add or trigger CI.
- Ask before release-only proofs: the executable, the installed wheel, both protocol eras, another platform or the skill evaluation. A small change never needs them.
- Test through a real MCP client against the fixture servers when the contract crosses MCP. Rules decided without MCP stay in plain tests. Test what OneTool owns, not FastMCP's behavior.
