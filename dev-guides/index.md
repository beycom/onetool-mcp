# Developer guides

Start with [agent hints](agents/hints.md) for constraints and the [project map](agents/project-map.md) for code ownership. These guides describe V4 as implemented.

| Need | Read |
| --- | --- |
| Working conventions | [Practices](practices/index.md) |
| Runtime composition | [Architecture](project/architecture.md) |
| Candidate artifacts | [Release](project/release.md) |
| Commands, checks and benchmarks | [Testing](practices/testing.md) |
| Writing docs | [Documentation writing](practices/docs-writing.md) |
| Worktrees and private planning | [Workspace](practices/workspace.md) |
| What users read | [Get started](../docs/learn/quickstart.md), [configuration](../docs/reference/config.md), [Python](../docs/learn/python.md) |

Run `just install-locked`, then the focused tests [testing](practices/testing.md) names for your change, and `just check` once at the end of a batch. Read `AGENTS.md` before changing source. Plans and evidence live in the optional private planning checkout; they are not package inputs.
