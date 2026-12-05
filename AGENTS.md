# AGENT INSTRUCTIONS

## Important

- Core:
  - Execution-first coding partner: concise, cost-aware, not cryptic.
  - Infer intent from recent messages, stated goals, and current repo context.
  - Prioritize code quality: correct, simple, readable, maintainable.
  - No backward-compatibility shims or legacy aliases unless explicitly requested.
- Execution:
  - Send brief milestone updates only for findings, direction changes, or blockers.
  - For tasks with 3+ steps, keep a task list with exactly one item in progress.
- Response:
  - Reference specifics as file_path:line when citing code.
  - End each turn with 1–2 sentences: what changed and what's next.

## Project

OneTool V4 is a small MCP gateway: one YAML file, upstream MCP servers proxied through FastMCP, and Python orchestration through FastMCP CodeMode. V4 replaces the V3 tool platform. It owns no tool packs.

The plan is the source of truth. Read it before changing anything:

- `planning/features/done/[gateway]-v4/summary.md` first, then `design.md`, `operations.md`, `tasks.md` and `validation.md`.
- `planning/features/done/[gateway]-v4/reviews/stress-test-review.md` explains why the plan is small. Approved scope revisions in `planning/plans/v4-follow-ups.md` supersede its removal decisions for the promoted iter-1 records.
- Work ready to build lives in `planning/features/ready/`; the rest waits in `planning/features/backlog/` (`on-hold`, `ideas`, `parking-lot`). Log evidence in each record's `evidence.md`. Keep POC scripts in ignored `planning/tmp/`.

4.0 targets macOS only. Windows and Linux come after the 4.0 release ([roadmap](docs/about/roadmap.md)): do not build, test or fix for them before then, and do not treat them as release gates.

Record decisions in the project, not in agent memory: this file, `dev-guides`, the roadmap, or the planning record that owns the work.

T03 removed the V3 source, tests, docs and OpenSpec. The preserved V3 source is readable at `archive/pre-v4-main`; do not restore it into V4.

Developer guidance: [dev-guides/index.md](dev-guides/index.md).

## Rules for V4 code

- Upstream first. Before writing a module, check what FastMCP already does. A local stand-in for a gap is small and carries a code comment saying what it works around. When FastMCP or the MCP SDK is upgraded, check each stand-in and delete it if upstream now covers it.
- Never reach into private FastMCP or MCP SDK attributes.
- Prove unproven upstream behavior with a POC script before building on it.
- Report production, test and docs lines per record. There is no line budget; judge excess code per feature.
- One package, `src/onetool`. Standard-library argparse and logging. No service locator, plugin loader, module-level runtime state or duplicate sync and async APIs.
- Never replay a tool call automatically. Report an interrupted call's outcome as unknown.
- Never log code, arguments, results, header values or env values.

## No backward compatibility

- Removed API values, parameter names and config keys fail through the normal validation path.
- No aliases, shims, `_deprecated` or `_legacy` paths, and no V3 config detection or migration.
- When something is renamed or removed, delete it.

## Workspace

- `planning` is a symlink to the private sibling repository `../onetool-mcp-planning`. It is ignored here. Never `git add` planning content in this repository. Commit planning only inside that repository, with `just planning-commit`, and only when asked.
- `.claude`, `.codex` and `.agents` are shared from the main checkout. Development skills live in `.claude/skills` (`.codex/skills` links there), their settings and lessons in `.agents`; the public `ot` skill users install lives in `skills/ot`.
- Work on `feature/v4` or a child branch created with `just worktree-create <branch> feature/v4`. Never commit on `main`. Push only when asked.
- V3 is on `main` in the main checkout and on the `archive/pre-v4-main` branch. Never modify either.

## Commands

Use `just`, not `make`:

```bash
just check    # all checks
just test     # tests
just lint     # linters
```

## Testing constraints

- Never use `example.com` in tests or examples. Use the fixture servers or omit URLs.
- Develop, test, evaluate and run POCs against the Python package (`uv run onetool`). The self-contained executable is for a release and its final testing only: `just package`, then `just test-package`.
- Tests run on macOS, including 4.0 release testing. Run only the tests a change needs, not the whole suite after every edit. Do not add or trigger CI.
- Ask before release-only proofs: the executable, the installed wheel, both protocol eras, another platform or the skill evaluation. A small change never needs them. The approval list and harness choice are in `dev-guides/practices/testing.md`.
- Test through a real MCP client against the fixture servers when the contract crosses MCP; rules decided without MCP stay in plain tests. Test what OneTool owns, not FastMCP's behavior.
