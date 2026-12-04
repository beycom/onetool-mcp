"""V11–V13: boundary validation without starting any upstream machinery."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_gateway import stdio

from onetool.config import ConfigError, HttpServer, StdioServer, load_config


def write(tmp_path: Path, value: object) -> Path:
    path = tmp_path / "onetool.yaml"
    path.write_text(yaml.safe_dump(value))
    return path


def secrets(tmp_path: Path, **values: str) -> Path:
    """A plain secrets file: the only place, with the config's env, ${NAME} reads."""
    path = tmp_path / "secrets.yaml"
    path.write_text(yaml.safe_dump(values))
    return path


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "null",
        "version: 4\nversion: 4\nservers: {}",
        "version: 4\nservers: {}\n---\n{}",
        "version: 4\nservers: !!python/object/apply:os.system ['false']",
        "version: 4\nservers: &servers {}\nexecution: *servers",
        "version: 4\nservers: {a: {transport: stdio, command: python, env: {X: a, X: b}}}",
    ],
)
def test_unsafe_yaml_rejected(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(raw)
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize(
    "update",
    [
        {"version": 3},
        {"version": "4"},
        {"version": 4.0},
        {"version": True},
        {"includes": []},
        {"servers": []},
        {"execution": {"timeout_seconds": True}},
        {"execution": {"timeout_seconds": 0}},
        {"execution": {"timeout_seconds": 3601}},
        {"execution": {"timeout_seconds": float("inf")}},
        {"execution": {"timeout_seconds": float("nan")}},
        {"execution": {"max_output_bytes": True}},
        {"execution": {"max_output_bytes": 1023}},
        {"execution": {"max_output_bytes": 1048577}},
        {"logging": {"level": "TRACE"}},
        {"logging": {"unknown": "secret-value"}},
    ],
)
def test_strict_root(tmp_path: Path, update: dict) -> None:
    path = write(tmp_path, {"version": 4, "servers": {}, **update})
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize(
    ("stats", "field"),
    [
        ({"retention_days": 0}, "retention_days"),
        ({"retention_days": 367}, "retention_days"),
        ({"retention_days": True}, "retention_days"),
        ({"keep": 3}, "keep"),
    ],
)
def test_stats_settings_are_strict(tmp_path: Path, stats: dict, field: str) -> None:
    path = write(tmp_path, {"version": 4, "servers": {}, "stats": stats})
    with pytest.raises(ConfigError, match=f"stats.*{field}"):
        load_config(path)


@pytest.mark.parametrize(
    "server",
    [
        {"transport": "sse", "url": "http://127.0.0.1/mcp"},
        {"transport": "stdio", "command": "python", "url": "http://127.0.0.1/mcp"},
        {"transport": "stdio", "command": " "},
        {"transport": "stdio", "command": "${COMMAND}"},
        {"transport": "stdio", "command": "python", "args": [2]},
        {"transport": "stdio", "command": "python", "env": {"X": 2}},
        {"transport": "stdio", "command": "python", "enabled": 1},
        {"transport": "stdio", "command": "python", "timeout_seconds": True},
        {"transport": "http", "url": "http://remote.invalid/mcp"},
        {"transport": "http", "url": "ftp://127.0.0.1/mcp"},
        {"transport": "http", "url": "https://user:secret-value@remote.invalid/mcp"},
        {"transport": "http", "url": "https://remote.invalid/mcp#fragment"},
        {"transport": "http", "url": "http://127.0.0.1:bad/mcp"},
        {"transport": "http", "url": "http://127.0.0.1/mcp", "auth": {"type": "bearer"}},
        {"transport": "http", "url": "http://127.0.0.1/mcp", "args": ["--port", "1"]},
        {"transport": "http", "url": "https://remote.invalid/mcp", "command": "server"},
        {"transport": "http", "url": "http://127.0.0.1/mcp", "command": "${COMMAND}"},
        {"transport": "stdio", "command": "python", "share": "everyone"},
        {
            "transport": "stdio",
            "command": "python",
            "args": ["${ONETOOL_PROJECT}"],
            "share": "gateway",
        },
        {"transport": "stdio", "command": "python", "cwd": "work/${ONETOOL_PROJECT}"},
        {
            "transport": "http",
            "url": "http://127.0.0.1:1/mcp",
            "command": "server",
            "args": ["${ONETOOL_PROJECT}"],
        },
        {
            "transport": "http",
            "url": "http://127.0.0.1/mcp",
            "auth": {"type": "oauth"},
            "headers": {"aUtHoRiZaTiOn": "secret-value"},
        },
        # ${ONETOOL_CLIENT}: only a share: client stdio server's env, args or cwd.
        {"transport": "stdio", "command": "x", "env": {"S": "${ONETOOL_CLIENT}"}},
        {
            "transport": "stdio",
            "command": "x",
            "share": "client",
            "description": "${ONETOOL_CLIENT}",
        },
        {
            "transport": "http",
            "url": "http://127.0.0.1:1/mcp",
            "command": "server",
            "args": ["${ONETOOL_CLIENT}"],
            "share": "client",
        },
        # on_close: an instance of a started HTTP server is a session, not a process.
        {
            "transport": "http",
            "url": "http://127.0.0.1:1/mcp",
            "command": "server",
            "on_close": ["stop"],
        },
        # ${ONETOOL_PORT}: only a started HTTP server's url and args.
        {"transport": "stdio", "command": "x", "args": ["${ONETOOL_PORT}"]},
        {"transport": "http", "url": "http://127.0.0.1:${ONETOOL_PORT}/mcp"},
        {
            "transport": "http",
            "url": "http://127.0.0.1:${ONETOOL_PORT}/mcp",
            "command": "server",
            "env": {"PORT": "${ONETOOL_PORT}"},
        },
    ],
)
def test_strict_server(tmp_path: Path, server: dict) -> None:
    path = write(tmp_path, {"version": 4, "servers": {"fixture": server}})
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("name", ["onetool", "UPPER", "has-dash", "1numeric", ""])
def test_names(tmp_path: Path, name: str) -> None:
    path = write(
        tmp_path, {"version": 4, "servers": {name: {"transport": "stdio", "command": "python"}}}
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_substitution_paths_and_no_side_effects(tmp_path: Path) -> None:
    values = secrets(tmp_path, TOKEN="secret-value", PORT="8765")
    config = load_config(
        write(
            tmp_path,
            {
                "version": 4,
                "servers": {
                    "fixture": {
                        "transport": "stdio",
                        "command": "./bin/fixture",
                        "args": ["${TOKEN}", "$(touch NEVER)", "$HOME"],
                        "env": {"TOKEN": "${TOKEN}"},
                        "cwd": "./work",
                    },
                    "remote": {
                        "transport": "http",
                        "url": "http://127.0.0.1:${PORT}/mcp",
                        "headers": {"X-Token": "${TOKEN}"},
                    },
                },
                "logging": {"file": "gateway.log"},
            },
        ),
        secrets_path=values,
    )
    server = config.model.servers["fixture"]
    assert isinstance(server, StdioServer)
    assert server.command == str(tmp_path / "bin/fixture")
    assert server.cwd == str(tmp_path / "work")
    assert server.args == ["secret-value", "$(touch NEVER)", "$HOME"]
    assert not (tmp_path / "NEVER").exists()
    assert server.env == {"TOKEN": "secret-value"}
    remote = config.model.servers["remote"]
    assert isinstance(remote, HttpServer)
    assert remote.url == "http://127.0.0.1:8765/mcp"
    assert config.env_names == {"TOKEN", "PORT"}
    assert config.redacted_env() == {"PORT": True, "TOKEN": True}
    assert config.model.logging.file == str(tmp_path / "gateway.log")
    assert not (tmp_path / "gateway.log").exists()


def test_missing_env_and_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Set only in OneTool's environment, which ${NAME} never reads.
    monkeypatch.setenv("ONETOOL_MISSING_VAR", "environment-only")
    path = write(
        tmp_path,
        {
            "version": 4,
            "servers": {
                "fixture": {
                    "transport": "stdio",
                    "command": "python",
                    "args": ["${ONETOOL_MISSING_VAR}"],
                }
            },
        },
    )
    with pytest.raises(ConfigError, match="ONETOOL_MISSING_VAR.*or in the config's `env`"):
        load_config(path)
    path.write_bytes(b" " * 1048577)
    with pytest.raises(ConfigError, match="1 MiB"):
        load_config(path)


def test_validation_never_imports_runtime(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        {
            "version": 4,
            "servers": {
                "remote": {
                    "transport": "http",
                    "url": "http://127.0.0.1:1/mcp",
                    "auth": {"type": "oauth"},
                }
            },
        },
    )
    code = (
        "from pathlib import Path; import sys; from onetool.config import load_config; "
        "load_config(Path(sys.argv[1])); assert not any(x in sys.modules for x in "
        "['fastmcp', 'keyring', 'onetool.gateway'])"
    )
    result = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_literal_args_do_not_become_log_masks(tmp_path: Path) -> None:
    values = secrets(tmp_path, ONETOOL_ARG_TOKEN="substituted-secret")
    config = load_config(
        write(
            tmp_path,
            {
                "version": 4,
                "servers": {
                    "fixture": {
                        "transport": "stdio",
                        "command": "python",
                        "args": ["-y", "--stdio", "${ONETOOL_ARG_TOKEN}"],
                        "env": {"TOKEN": "literal-env-secret"},
                    },
                    "remote": {
                        "transport": "http",
                        "url": "http://127.0.0.1/mcp",
                        "headers": {"X-Token": "literal-header-secret"},
                    },
                },
            },
        ),
        secrets_path=values,
    )
    assert set(config.secret_values) == {
        "substituted-secret",
        "literal-env-secret",
        "literal-header-secret",
    }


def test_executable_symlink_is_preserved(tmp_path: Path) -> None:
    link = tmp_path / "venv-python"
    link.symlink_to(sys.executable)
    config = load_config(
        write(
            tmp_path,
            {
                "version": 4,
                "servers": {
                    "fixture": {
                        "transport": "stdio",
                        "command": "./venv-python",
                    }
                },
            },
        )
    )
    assert config.model.servers["fixture"].command == str(link)


def test_only_values_of_eight_or_more_characters_are_masks(tmp_path: Path) -> None:
    values = secrets(tmp_path, SHORT="2", LONG="long-environment-secret")
    config = load_config(
        write(
            tmp_path,
            {
                "version": 4,
                "servers": {
                    "fixture": {
                        "transport": "stdio",
                        "command": "python",
                        "env": {
                            "DEBUG": "1",
                            "LEVEL": "info",
                            "SHORT": "${SHORT}",
                            "LONG": "${LONG}",
                            "DEFAULTED": "${UNSET_ONETOOL_VALUE:-default-not-a-secret}",
                        },
                    },
                    "remote": {
                        "transport": "http",
                        "url": "http://127.0.0.1/mcp",
                        "headers": {"X-Flag": "yes", "X-Token": "long-literal-secret"},
                    },
                },
            },
        ),
        secrets_path=values,
    )
    # A short mask would be removed from every log line and error, so it is never one.
    assert set(config.secret_values) == {
        "long-environment-secret",
        "long-literal-secret",
        "default-not-a-secret",
    }


@pytest.mark.parametrize("value", [0, 1001, True, "50"])
def test_tool_budget_is_strict(tmp_path: Path, value: object) -> None:
    import yaml

    path = tmp_path / "budget.yaml"
    path.write_text(
        yaml.safe_dump({"version": 4, "servers": {}, "execution": {"max_tool_calls": value}})
    )
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("name", ["call_tool", "call_tools", "set_format", "results", "ot"])
def test_sandbox_helper_server_names_are_reserved(tmp_path: Path, name: str) -> None:
    import yaml

    path = tmp_path / "reserved.yaml"
    path.write_text(
        yaml.safe_dump(
            {"version": 4, "servers": {name: {"transport": "stdio", "command": "python"}}}
        )
    )
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize(
    "curation",
    [
        {"tools": {"": {}}},
        {"tools": {"add": {"name": "renamed"}}},
        {"tools": {"add": {"arguments": {"a": {"required": False}}}}},
        # FastMCP refuses these at transform time; config validation refuses them first.
        {"tools": {"add": {"arguments": {"a": {"required": True, "default": 1}}}}},
        {"tools": {"add": {"arguments": {"a": {"required": True, "hide": True}}}}},
        {"include_tags": "tag"},
        {"tools": {"add": {"enabled": "yes"}}},
        {"naming": "lower"},
        {"names": "clean"},
        {"detail": "full"},
        {"rename": {"a*b*": "c"}},
        {"rename": {"get_page": "page_*"}},
        {"rename": {"get_*": "has-dash_*"}},
        {"rename": {"": "x"}},
    ],
)
def test_curation_is_strict_and_local(tmp_path: Path, curation: dict) -> None:
    path = write(
        tmp_path,
        {
            "version": 4,
            "servers": {
                "alpha": {"transport": "stdio", "command": "/missing/never-start", **curation},
            },
        },
    )
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("name", ["ONETOOL_PROJECT", "ONETOOL_CLIENT", "ONETOOL_PORT"])
def test_onetool_owns_its_instance_names(tmp_path: Path, name: str) -> None:
    path = write(tmp_path, {"version": 4, "env": {name: "x"}, "servers": {}})
    with pytest.raises(ConfigError, match=f"env.{name}"):
        load_config(path)
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(f"{name}: x\n")
    path = write(tmp_path, {"version": 4, "servers": {}})
    with pytest.raises(ConfigError, match=f"secrets.yaml {name}"):
        load_config(path, secrets_path=secrets)


def test_onetool_names_resolve_per_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONETOOL_PROJECT", "/ignored")
    files = {
        "transport": "stdio",
        "command": "python",
        "args": ["--root", "${ONETOOL_PROJECT}"],
        "cwd": "${ONETOOL_PROJECT}/sub",
    }
    browser = {
        "transport": "stdio",
        "command": "browser",
        "args": ["--profile", "${ONETOOL_CLIENT}"],
        "env": {"SESSION": "${ONETOOL_CLIENT}"},
        "share": "client",
        "on_close": ["close"],
    }
    started = {
        "transport": "http",
        "url": "http://localhost:${ONETOOL_PORT}/mcp",
        "command": "server",
        "args": ["--port", "${ONETOOL_PORT}"],
    }
    servers = {"files": files, "browser": browser, "started": started, "plain": stdio()}
    loaded = load_config(write(tmp_path, {"version": 4, "servers": servers}))
    # No share: gateway, unless the server names the project folder.
    shares = {name: server.share for name, server in loaded.model.servers.items()}
    assert shares == {
        "files": "project",
        "browser": "client",
        "started": "gateway",
        "plain": "gateway",
    }
    assert not {"ONETOOL_PROJECT", "ONETOOL_CLIENT", "ONETOOL_PORT"} & loaded.env_names
    one = loaded.resolve_server("files", "/work/one")
    assert one.args == ["--root", "/work/one"] and one.cwd == "/work/one/sub"
    with pytest.raises(ConfigError, match="project folder"):
        loaded.resolve_server("files")
    agent = loaded.resolve_server("browser", client="c0ffee")
    assert isinstance(agent, StdioServer)
    assert agent.args == ["--profile", "c0ffee"] and agent.env["SESSION"] == "c0ffee"
    assert agent.on_close == ["close"]
    port = loaded.resolve_server("started", port=43210)
    assert isinstance(port, HttpServer)
    assert port.url == "http://localhost:43210/mcp" and port.args == ["--port", "43210"]


@pytest.mark.parametrize(
    "server,hint",
    [
        ({"transport": "stdio", "command": "x", "allow_tool": []}, "did you mean allow_tools?"),
        ({"transport": "stdio", "command": "x", "naming": "lower"}, "use 'clean' or 'as_is'"),
        ({"command": "x"}, "write transport: stdio or transport: http"),
    ],
)
def test_config_errors_say_what_to_write(tmp_path: Path, server: dict, hint: str) -> None:
    config = write(tmp_path, {"version": 4, "servers": {"a": server}})
    with pytest.raises(ConfigError, match=re.escape(hint)):
        load_config(config)


def test_shared_and_stats_keys_get_a_hint(tmp_path: Path) -> None:
    for data, hint in (
        ({"shared": {"idle_timeout": 5}}, "did you mean idle_timeout_seconds?"),
        ({"stats": {"retention": 5}}, "did you mean retention_days?"),
    ):
        with pytest.raises(ConfigError, match=re.escape(hint)):
            load_config(write(tmp_path, {"version": 4, **data}))


def test_code_false_needs_a_listing(tmp_path: Path) -> None:
    server = {**stdio(), "tools": {"add": {"code": False}}}
    with pytest.raises(ConfigError, match="code: false needs the server in proxy mode"):
        load_config(write(tmp_path, {"version": 4, "servers": {"a": server}}))
    load_config(write(tmp_path, {"version": 4, "servers": {"a": {**server, "proxy": ["add"]}}}))
