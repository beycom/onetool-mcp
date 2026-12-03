# OneTool V4

OneTool is a local MCP gateway. Configure upstream servers in one YAML file, then use Python to chain their tools through FastMCP CodeMode. Intermediate values stay inside the execution; `return` selects the answer.

4.0.0rc1 is a local release candidate. It has not been published. A real OAuth login and UAT remain release checks.

## Install the candidate

Two routes, neither published yet.

**Self-contained executable.** No Python or uv needed. Build it for this machine, then use `build/package/onetool/onetool` as the server command, or install the archive with Homebrew:

```sh
just package
build/package/onetool/onetool --version
```

The archive `dist/onetool-4.0.0rc1-macos-arm64.tar.gz` holds an `onetool/` folder; keep the folder together, because the executable loads its runtime and the Monty worker from `onetool/_internal/`. `uv run python scripts/release.py manifests dist --base-url URL` writes a Homebrew formula for it. The executable is ad-hoc signed only: macOS quarantines a browser download, so clear that with `xattr -dr com.apple.quarantine onetool`. Linux and Windows executables are not built yet; use the wheel there.

**Wheel with uv.** The installer script downloads uv and a managed Python 3.12, so it needs network access but no separately installed Python:

```sh
just install-locked
just build
sh scripts/install.sh dist/onetool_mcp-4.0.0rc1-py3-none-any.whl
```

The script installs into `$HOME/.local/bin` and does not edit your PATH. Add that directory to your client environment.

## Create a configuration

Run `onetool init` in your project to write `.onetool/onetool.yaml` (or pass `--config PATH`), then the printed commands. The starter has one described server and a commented hosted example; [examples/code-mode.yaml](examples/code-mode.yaml) and [examples/proxy-mode.yaml](examples/proxy-mode.yaml) show fuller set-ups. An existing file is unchanged; `--force` backs it up before replacement. Add your upstream definitions before connecting the MCP client.

## Try the fixture servers

The checkout includes two deterministic servers in [examples/fixtures.yaml](examples/fixtures.yaml). Validate the file:

```sh
uv run onetool --version
uv run onetool check-config --config examples/fixtures.yaml
```

Configure your MCP client to run `uv run onetool serve --config /absolute/path/to/examples/fixtures.yaml` from this checkout. For an installed upstream, use its documented command and arguments. A minimal server entry is:

```yaml
version: 4
servers:
  alpha:
    transport: stdio
    command: python
    args: [tests/fixtures/fixture_server.py]
    cwd: ..
```

That example belongs in the checkout's `examples/` directory. Paths in arguments remain literal; `cwd` resolves from the config directory.

One `search` call finds `alpha_add` and `beta_add` with their parameters and return shapes; `help` shows server state. Pass this Python as `execute`'s `code` argument:

```python
left = await alpha.add(a=2, b=3)
right = await beta.add(a=4, b=5)
return await alpha.add(a=left["value"], b=right["value"])
```

The result is `{"value": 14}`. Python names you define persist into later executions for the gateway process, until a reset, reload or limit discards them; upstream connections persist too.

Install the `ot` agent skill so your agent knows when and how to use OneTool:

```sh
npx skills add beycom/onetool-mcp --skill ot
```

Read [configuration](docs/config.md), [Python usage](docs/python.md), [server setup](docs/servers.md) and [troubleshooting](docs/troubleshooting.md). Developers can start with [architecture](dev-guides/project/architecture.md), [testing](dev-guides/practices/testing.md), [releases](dev-guides/project/release.md) and [worktrees](dev-guides/practices/workspace.md).

V4 owns no packs. OneTool V2 and V3 are deprecated. The old implementation remains at the local `archive/pre-v4-main` branch. See [the new changelog](CHANGELOG.md) for the 4.0 boundary.
