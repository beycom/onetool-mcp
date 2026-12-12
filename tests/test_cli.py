"""V14 and config-only stdout hygiene through the installed entry point."""

import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from support import started, stdio

from onetool import cli, serving


@pytest.mark.parametrize(
    "args,expected",
    [
        (["--version"], 0),
        (["--help"], 0),
        ([], 2),
        (["serve"], 2),
        (["check-config"], 2),
        (["old-command"], 2),
        (["secrets", "status"], 2),
    ],
)
def test_cli_without_config(args: list[str], expected: int, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "onetool", *args], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == expected
    if args == ["--version"]:
        assert result.stdout.strip() == "4.0.0rc1"
    if args == ["secrets", "status"]:
        assert "invalid choice: 'status'" in result.stderr


def test_check_config_no_server_start(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    upstream = tmp_path / "upstream.py"
    upstream.write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()")
    config = tmp_path / "onetool.yaml"
    config.write_text(
        f"version: 4\nservers:\n  fixture:\n"
        f"    command: {sys.executable}\n    args: [{str(upstream)!r}]\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "check-config", "--config", str(config)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0 and result.stdout.startswith("Config valid\nSource: ")
    assert result.stderr.startswith("Warning: servers.fixture: no description")  # Only warnings
    assert not marker.exists()
    config.write_text("version: 3\nservers: {}\n")
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "check-config", "--config", str(config)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and result.stdout == ""
    # One instance cannot have one project folder for every client.
    config.write_text(
        "version: 4\nservers:\n  files:\n    command: server\n"
        "    args: ['${ONETOOL_PROJECT}']\n    share: gateway\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "check-config", "--config", str(config)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "servers.files" in result.stderr
    assert "ONETOOL_PROJECT" in result.stderr


def test_init_backups_and_generated_examples(tmp_path: Path) -> None:
    import re
    import shlex

    from onetool.config import load_config

    path = tmp_path / "nested dir" / "config with spaces.yaml"
    command = [sys.executable, "-m", "onetool", "init", "--config", str(path)]
    first = subprocess.run(command, capture_output=True, text=True)
    assert (
        first.returncode == 0
        and shlex.join(["onetool", "check-config", "--config", str(path)]) in first.stderr
    )
    load_config(path)
    assert not (path.parent / ".gitignore").exists(), "only a .onetool folder is ignored whole"
    path.write_text("old configuration")
    exists = subprocess.run(command, capture_output=True, text=True)
    assert exists.returncode == 1 and path.read_text() == "old configuration"
    assert exists.stderr.startswith(f"Config exists: {path}.")
    Path(str(path) + ".bak").write_text("earlier backup")
    forced = subprocess.run([*command, "--force"], capture_output=True, text=True)
    assert forced.returncode == 0 and str(path) + ".bak1" in forced.stderr
    assert Path(str(path) + ".bak1").read_text() == "old configuration"
    # Uncommenting the hosted example gives a config that still loads.
    head, block = path.read_text().split("  # github:")
    uncommented = head + re.sub(r"^  # ", "  ", "  # github:" + block, flags=re.M)
    sample = tmp_path / "uncommented.yaml"
    sample.write_text(uncommented)
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text("GITHUB_TOKEN: starter-token-value\n")
    servers = load_config(sample, secrets_path=secrets).model.servers
    assert set(servers) == {"time", "github"} and all(s.description for s in servers.values())
    symlink = tmp_path / "symlink.yaml"
    symlink.symlink_to(path)
    assert (
        subprocess.run(
            [sys.executable, "-m", "onetool", "init", "--config", str(symlink), "--force"],
            capture_output=True,
        ).returncode
        == 2
    )


def test_init_honours_onetool_config(tmp_path: Path) -> None:
    env = {**os.environ, "ONETOOL_CONFIG": "elsewhere/onetool.yaml"}
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "init"], cwd=tmp_path, env=env, capture_output=True
    )
    assert result.returncode == 0 and (tmp_path / "elsewhere" / "onetool.yaml").is_file()
    assert not (tmp_path / ".onetool").exists()


def test_init_uses_the_default_path(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "init"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0 and (tmp_path / ".onetool" / "onetool.yaml").is_file()
    ignored = (tmp_path / ".onetool" / ".gitignore").read_text().splitlines()
    assert ignored[-1] == "*"
    config = tmp_path.resolve() / ".onetool" / "onetool.yaml"
    assert f"Created {config}\n" in result.stderr
    # The next steps name OneTool's own commands and no MCP client.
    for step in ("check-config", "start", "connect"):
        assert f"  onetool {step} --config {config}\n" in result.stderr
    assert "claude" not in result.stderr.lower()
    checked = subprocess.run(
        [sys.executable, "-m", "onetool", "check-config"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0, checked.stderr


def test_init_failed_write_restores_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onetool.initialize import initialize

    path = tmp_path / "config.yaml"
    path.write_text("original")
    original = Path.open

    def fail_open(self, mode="r", *args, **kwargs):
        if self == path and mode == "x":
            raise PermissionError("injected write failure")
        return original(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)
    with pytest.raises(PermissionError):
        initialize(path, force=True)
    assert path.read_text() == "original" and not Path(str(path) + ".bak").exists()


def test_every_command_has_one_function() -> None:
    from onetool.cli import COMMANDS, build_parser

    help_text = build_parser().format_help()
    for name in COMMANDS:
        assert name in help_text
        extra = {"secrets": ["audit"], "search": ["query"]}.get(name, [])
        assert build_parser().parse_args([name, *extra]).command == name


def test_runtime_folder_is_beside_the_config(tmp_path: Path) -> None:
    from onetool.config import load_config

    config = tmp_path / "onetool.yaml"
    config.write_text("version: 4\nservers: {}\n")
    assert load_config(config).runtime == tmp_path / "runtime" / config.stem


def test_a_gateway_that_never_answers_ends_the_call_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI waits execution.timeout_seconds plus a margin, then exits 3; nothing is
    retried."""
    config = tmp_path / "onetool.yaml"
    config.write_text("version: 4\nservers: {}\nexecution: {timeout_seconds: 0.1}\n")
    calls = []

    async def silent(*args: object) -> None:
        calls.append(args)
        await asyncio.sleep(60)

    monkeypatch.setattr(serving, "answering", lambda config: True)
    monkeypatch.setattr(serving, "call", silent)
    monkeypatch.setattr(cli, "CALL_MARGIN", 0.1)
    monkeypatch.setattr(sys, "argv", ["onetool", "execute", "--config", str(config), "-c", "1"])
    assert cli.main() == 3
    assert len(calls) == 1
    err = capsys.readouterr().err
    assert "within 0.2 seconds" in err and "outcome is unknown" in err


def test_json_is_indented_at_a_terminal_and_one_line_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = {"a": [1, 2], "b": "é"}
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert cli.as_json(value) == '{"a": [1, 2], "b": "é"}'
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.as_json(value).splitlines()[1] == '  "a": ['


def test_execute_prints_compact_json_and_a_large_result_previews_its_value(tmp_path: Path) -> None:
    with started(tmp_path, {"servers": {}, "execution": {"max_output_bytes": 4096}}) as config:

        def run(code: str) -> subprocess.CompletedProcess[str]:
            command = [sys.executable, "-m", "onetool", "execute", "--config", str(config)]
            return subprocess.run([*command, "-c", code], capture_output=True, text=True)

        small = run('return {"a": 1}')
        assert small.returncode == 0 and small.stdout == '{"a": 1}\n'
        large = run('print("note")\nreturn {"rows": ["x" * 50 for i in range(200)]}')
        receipt = json.loads(large.stdout)
        assert large.returncode == 0 and receipt["preview"].startswith('{"rows": ["xxx')
        assert "content" not in receipt["preview"] and "Python session" not in large.stdout


def test_execute_runs_a_call_written_without_await(tmp_path: Path) -> None:
    with started(tmp_path, {"servers": {"alpha": stdio()}}) as config:
        command = [sys.executable, "-m", "onetool", "execute", "--config", str(config)]
        done = subprocess.run(
            [*command, "-c", "alpha.add(a=1, b=2)"], capture_output=True, text=True, cwd=tmp_path
        )
        assert done.returncode == 0 and json.loads(done.stdout) == {"value": 3}, done.stderr


def test_every_option_argument_and_action_has_help() -> None:
    def undescribed(parser: argparse.ArgumentParser, path: str) -> list[str]:
        found = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                helped = {choice.dest for choice in action._choices_actions if choice.help}
                for name, child in action.choices.items():
                    found += [] if name in helped else [f"{path} {name}"]
                    found += undescribed(child, f"{path} {name}")
            elif not action.help:
                found.append(f"{path} {'/'.join(action.option_strings) or action.dest}")
        return found

    assert undescribed(cli.build_parser(), "onetool") == []
    shown = subprocess.run(
        [sys.executable, "-m", "onetool", "status", "--help"], capture_output=True, text=True
    ).stdout
    assert "default: $ONETOOL_CONFIG, else .onetool/onetool.yaml" in shown
    assert "explicit" not in cli.build_parser().format_help()


@pytest.mark.parametrize(
    ("piped", "value"),
    [
        ("key with space \n", "key with space "),
        ("tab\t\r\n", "tab\t"),
        ("no newline ", "no newline "),
    ],
)
def test_a_piped_secret_loses_only_its_line_ending(
    monkeypatch: pytest.MonkeyPatch, piped: str, value: str
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(piped))
    assert cli.piped_line() == value


def test_help_prints_usage_and_run_is_gone(tmp_path: Path) -> None:
    def onetool(*args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "ONETOOL_CONFIG": str(tmp_path / "absent.yaml")}
        command = [sys.executable, "-m", "onetool", *args]
        return subprocess.run(command, capture_output=True, text=True, cwd=tmp_path, env=env)

    usage, flag = onetool("help"), onetool("--help")
    assert (usage.returncode, usage.stdout) == (0, flag.stdout)
    words = " ".join(usage.stdout.split())
    for tool in ["execute", "search", "help"]:
        assert f"as the {tool} tool does" in words
    assert onetool("help", "serve").stdout == onetool("serve", "--help").stdout
    gone = onetool("run", "-c", "1")
    assert gone.returncode == 2 and "invalid choice: 'run'" in gone.stderr


@pytest.mark.parametrize(
    "args,message",
    [
        (["status", "--bogus"], "unrecognized arguments: --bogus"),
        (["help", "execute", "extra"], "unrecognized arguments: extra"),
        (["serve", "--shared"], "unrecognized arguments: --shared"),
        (["serve", "--auto-started"], "unrecognized arguments: --auto-started"),
        (["secrets", "set", "NAME", "value"], "secret values must be entered at the prompt"),
    ],
)
def test_stray_arguments_name_the_secrets_rule_only_for_secrets(
    args: list[str], message: str, tmp_path: Path
) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "onetool", *args], cwd=tmp_path, capture_output=True, text=True
    )
    error = result.stderr.split("error:")[-1]
    assert result.returncode == 2 and message in error
    assert ("secret" in error) == (args[0] == "secrets")
    assert "value " not in error  # A stray secret value is never echoed
