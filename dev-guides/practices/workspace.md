# Worktrees and planning

The workspace has sibling source, private planning and worktree directories. `planning/` is an ignored link. `.claude`, `.codex` and `.agents` are shared from the main checkout: development skills live in `.claude/skills` (`.codex/skills` links there), their settings and lessons in `.agents`; the public `ot` skill is tracked in `skills/ot`.

Work on `feature/v4` or a child created with `just worktree-create BRANCH feature/v4`. The recipe uses wtp, creates the shared links and installs the locked environment. Do not commit on main. Do not create another worktree merely to verify documentation.

`just planning-show` reports the private repository's status. `just planning-link` repairs its link from the main checkout or a linked worktree. Planning commits require an explicit request and `just planning-commit` from the correct repository. Never stage the planning link/content in source. Push only when asked.

V3 is on `main` in the main checkout and on the `archive/pre-v4-main` branch. Do not modify either. Archived refs and the verified all-refs bundle keep the earlier implementation readable.

New source worktrees must build without planning or local skills. CI reads only tracked source inputs. Planning records stay in their owning repository and are not package data.

The main checkout owns the shared agent configuration; each worktree points to it. `.wtp.yml` links planning, `.claude`, `.codex`, `.agents` and `.mcp.json`. This project does not link/load `.env` automatically.

A T3 thread must point to the intended checkout. A shell worktree does not change a thread's configured checkout. Confirm branch and cwd before editing. Use a separate worktree for an independent implementation only when requested; do not start additional agents or sessions implicitly. Keep one writer per checkout and freeze check inputs during verification.
