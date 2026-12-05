# Local release candidates

Building does not publish. No recipe tags, commits, pushes, merges main or uploads artifacts. Those actions require the owner's authorization.

Set the version with `just version-set 4.0.0rc1`. Update the README/changelog examples when changing the candidate name. Run the full source check, commit the reviewed tree and place a local `v4.0.0rc1` tag on that commit.

Build and collect artifacts:

```sh
just build
```

This produces the pure Python wheel, sdist and a copy of `scripts/install.sh` in `dist/`. The sdist includes docs, tests/fixtures, examples, release helpers and the public `skills/ot` skill; it excludes private planning, development skills and retired packages.

Install the wheel into a clean Python 3.12 environment outside the checkout. Before adding test dependencies, use that environment's Python with `just release-inventory PATH_TO_PYTHON`. The recipe runs `scripts/release.py inventory dist`, writes the installed dependency/license inventory and hashes every artifact into SHA256SUMS. It records the source SHA/tag, dirty status, interpreter/platform and measured line counts.

Then add pytest/pytest-asyncio to that environment and run copied tests outside the source tree. Run installed MCP, EOF/SIGINT and uv-installer checks, including paths with spaces. Record commands, counts, sizes/startup times and skips in evidence. An uncommitted artifact is provisional; rebuild inventory/artifacts from the accepted local tag before delivery.

Supported 4.0 artifact formats are the pure Python wheel with the uv installer route, and a self-contained PyInstaller one-folder executable for macOS arm64. `just package` builds this platform's folder from `packaging/onetool.spec` and archives it in `dist/`; `just test-package` runs it with no Python or uv on PATH. The spec bundles the Monty worker into `_internal/`, where `monty_binary()` in `src/onetool/sandbox.py` finds it when frozen.

4.0 targets macOS only; Windows and Linux come after the 4.0 release ([roadmap](../../docs/about/roadmap.md)). Only the macOS arm64 executable is built and tested, by hand with those two recipes. There is no release workflow: the Linux and Windows builds, `.deb` and `.rpm` packages, the Scoop manifest and CI all wait until after 4.0. `uv run python scripts/release.py manifests dist --base-url URL` writes the Homebrew formula, pinned to the archive's SHA-256.

Signing is free-only: PyInstaller's ad-hoc signature on macOS, no notarization, and unsigned Windows builds until SignPath accepts the project. Hardened runtime with an ad-hoc signature breaks library loading, so do not add `--options runtime` without a real Developer ID.

Release evidence must include production Python plus every shipped helper and config recipe, tests separately, and user and developer documentation lines. Inspect the wheel/sdist contents and prove a source build with planning absent.

Before publication, the owner still owes one real OAuth login and the UAT run, then the main cutover, publishing and registry metadata. Rerun `just benchmark` (with `--tokens` and `--memory`, after approval) and update `docs/results/benchmarks.md` and every figure that quotes it. Never modify the preserved old checkout or worktrees.
