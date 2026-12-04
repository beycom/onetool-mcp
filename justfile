# OneTool V4 development
set positional-arguments := true

default:
    @just --list --unsorted

install:
    uv sync --group dev

install-locked:
    uv sync --locked --group dev

check: lint typecheck test

lint:
    uv run ruff check src tests scripts
    uv run ruff format --check src tests scripts

typecheck:
    uv run mypy src scripts/release.py scripts/skill_reference.py scripts/bench.py scripts/bench_sessions.py

# All tests, in parallel. Pass pytest arguments to pick files or tests. Work stealing keeps
# a few slow tests from stretching the run.
test *args:
    uv run pytest -n auto --dist worksteal {{ args }}

# Only the tests that start no gateway or MCP client: config, secrets, CLI and docs checks
test-quick *args:
    uv run pytest -n auto --dist worksteal -m "not mcp" {{ args }}

# Run the real-client tests on the 2025-11-25 handshake era as well as the default
test-eras *args:
    uv run pytest -n auto {{ args }}
    ONETOOL_TEST_MODE=legacy uv run pytest -n auto {{ args }}

# Install the built wheel outside the checkout and run the installed-artifact tests
test-installed python="3.12":
    #!/usr/bin/env bash
    set -euo pipefail
    just build
    root="$(mktemp -d)/onetool installed proof"
    mkdir -p "$root"
    cp -R tests "$root/tests"
    printf '[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n' > "$root/pytest.ini"
    uv venv -q --python {{ quote(python) }} "$root/venv"
    py="$root/venv/bin/python"
    [[ -x "$py" ]] || py="$root/venv/Scripts/python.exe"
    uv pip install -q --python "$py" dist/*.whl pytest pytest-asyncio
    (cd "$root" && ONETOOL_INSTALLED_ROOT="$root/venv" "$py" -m pytest -q tests/installed)
    if [[ "$(uname -s)" != MINGW* && "$(uname -s)" != MSYS* ]]; then
        (cd "$root" && "$py" tests/installed/cleanup.py --python "$py" --fixture tests/fixtures/fixture_server.py)
    fi

# Run real Claude Code sessions with and without the ot skill and grade them (spends usage)
skill-eval *args:
    uv run python tests/skill_eval/run.py {{ args }}

# Serve the documentation site at http://127.0.0.1:8000 while you edit
docs-serve *args:
    uv run --group docs mkdocs serve --dev-addr 127.0.0.1:8000 "$@"

# Build the documentation site into build/site; warnings fail the build
docs-build:
    uv run --group docs mkdocs build --strict

# Measure listing size, start time, reply sizes and call overhead; fixtures unless --config
bench *args:
    uv run python scripts/bench.py "$@"

# Regenerate skills/ot/reference.md from the code; tests fail when it is stale
skill-reference:
    uv run python scripts/skill_reference.py

build:
    uv build
    cp scripts/install.sh dist/install.sh

# Build this platform's self-contained executable folder and archive it in dist/
package:
    #!/usr/bin/env bash
    set -euo pipefail
    uv sync -q --locked --group dev --group package
    uv run pyinstaller --noconfirm --clean --log-level WARN \
        --distpath build/package --workpath build/pyinstaller packaging/onetool.spec
    version="$(uv run python -c 'import onetool; print(onetool.__version__)')"
    case "$(uname -s)" in
        Darwin) os=macos ;;
        Linux) os=linux ;;
        MINGW*|MSYS*|CYGWIN*) os=windows ;;
        *) echo "unsupported OS" >&2; exit 1 ;;
    esac
    case "$(uname -m)" in
        arm64|aarch64) arch=$([[ $os == linux ]] && echo aarch64 || echo arm64) ;;
        x86_64|AMD64) arch=x86_64 ;;
        *) echo "unsupported architecture" >&2; exit 1 ;;
    esac
    name="onetool-$version-$os-$arch"
    mkdir -p dist
    cd build/package
    if [[ $os == windows ]]; then
        uv run python -m zipfile -c "../../dist/$name.zip" onetool
    else
        uv run python -m tarfile -c "../../dist/$name.tar.gz" onetool
    fi
    echo "dist/$name"

# Run the packaged executable with no Python or uv on PATH, against the fixture servers
test-package:
    ONETOOL_PACKAGE="$PWD/build/package/onetool" uv run pytest -q tests/installed/test_executable.py

# Create a new branch in a flat, fully bootstrapped WTP worktree
worktree-new branch base="main":
    #!/usr/bin/env bash
    set -euo pipefail
    if ! command -v wtp >/dev/null 2>&1; then
        echo "wtp is required. Install it with: brew install satococoa/tap/wtp" >&2
        exit 127
    fi
    branch={{ quote(branch) }}
    base={{ quote(base) }}
    worktree_name="${branch##*/}"
    main_worktree="$(wtp cd @)"
    main_parent="$(cd "$(dirname "$main_worktree")" && pwd -P)"
    worktree_base="$main_parent/onetool-mcp-worktrees"
    flat_path="$worktree_base/$worktree_name"

    if [[ -z "$worktree_name" ]]; then
        echo "branch must end with a worktree name" >&2
        exit 2
    fi
    if [[ -e "$flat_path" || -L "$flat_path" ]]; then
        echo "worktree destination already exists: $flat_path" >&2
        exit 1
    fi

    worktree_path="$(wtp add -b "$branch" "$base" --quiet)"
    case "$worktree_path/" in
        "$worktree_base/"*) ;;
        *)
            echo "wtp created an unexpected path outside $worktree_base: $worktree_path" >&2
            exit 1
            ;;
    esac

    if [[ "$worktree_path" != "$flat_path" ]]; then
        old_parent="$(dirname "$worktree_path")"
        git worktree move "$worktree_path" "$flat_path"
        worktree_path="$flat_path"

        while [[ "$old_parent" != "$worktree_base" ]]; do
            rmdir "$old_parent" 2>/dev/null || break
            old_parent="$(dirname "$old_parent")"
        done
    fi

    # wtp reads .wtp.yml from the main checkout, which predates V4 until the
    # cutover merge, so make the shared links here as well. Existing links stay.
    for shared in planning .claude .codex .agents .mcp.json; do
        if [[ -e "$main_worktree/$shared" && ! -e "$worktree_path/$shared" && ! -L "$worktree_path/$shared" ]]; then
            ln -s "$main_worktree/$shared" "$worktree_path/$shared"
        fi
    done

    (cd "$worktree_path" && just install-locked)
    printf 'Created worktree: %s\n' "$worktree_path"

# Link ../onetool-mcp-planning into planning/ and check the shared agent configuration
planning-link:
    #!/usr/bin/env bash
    set -euo pipefail
    common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
    repo="$(dirname "$common_dir")/../onetool-mcp-planning"
    if [[ ! -d "$repo/.git" ]]; then
        echo "planning repository missing at $repo; clone or create it beside this checkout" >&2
        exit 1
    fi
    if [[ -e planning && ! -L planning ]]; then
        echo "planning is a real directory, not a link; move it aside before linking" >&2
        exit 1
    fi
    if [[ ! -d planning ]]; then
        rm -f planning
        ln -s "$repo" planning
    fi
    for shared in .claude .codex .agents; do
        if [[ ! -e "$shared" ]]; then
            echo "warning: $shared is missing; restore the agent configuration before creating worktrees" >&2
        fi
    done
    ls -ld planning
    for shared in .claude .codex .agents; do
        if [[ -e "$shared" || -L "$shared" ]]; then ls -ld "$shared"; fi
    done

# Uncommitted planning changes and the count of commits not yet on origin/main
planning-status:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ ! -d planning/.git ]]; then
        echo "planning does not resolve; run: just planning-link" >&2
        exit 1
    fi
    git -C planning status --short
    if ! git -C planning rev-parse --verify -q HEAD >/dev/null; then
        echo "no planning commits yet"
    elif git -C planning rev-parse --verify -q origin/main >/dev/null; then
        echo "ahead of origin/main: $(git -C planning rev-list --count origin/main..HEAD)"
    else
        echo "ahead of origin/main: unknown (no origin/main)"
    fi

# Commit every planning change in the planning repository only. Never pushes.
planning-commit msg="":
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ ! -d planning/.git ]]; then
        echo "planning does not resolve; run: just planning-link" >&2
        exit 1
    fi
    msg={{ quote(msg) }}
    git -C planning add -A
    if git -C planning diff --cached --quiet; then
        echo "nothing to commit in planning"
        exit 0
    fi
    if [[ -z "$msg" ]]; then
        count="$(git -C planning diff --cached --name-only | wc -l | tr -d " ")"
        msg="planning: $(date +%F) $count records"
    fi
    git -C planning commit -q -m "$msg"
    git -C planning log --oneline -1

# Set a V4 version locally. Review docs/changelog references before a candidate.
version value:
    uv run python scripts/release.py version {{ quote(value) }}

# Use the Python from a clean wheel installation for runtime-only license inventory.
release-inventory python=".venv/bin/python":
    {{ quote(python) }} scripts/release.py inventory dist
