"""The self-contained executable, run with no Python or uv on PATH. Set ONETOOL_PACKAGE."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

PACKAGE = os.environ.get("ONETOOL_PACKAGE")
pytestmark = pytest.mark.skipif(not PACKAGE, reason="needs ONETOOL_PACKAGE from just package")
FIXTURE = Path(__file__).parents[1] / "fixtures/fixture_server.py"


def executable() -> str:
    assert PACKAGE
    name = "onetool.exe" if sys.platform == "win32" else "onetool"
    return str(Path(PACKAGE) / name)


def bare_environment(home: Path) -> dict[str, str]:
    """PATH names one empty directory, so no Python, uv or monty can be found on it."""
    empty = home / "empty path"
    empty.mkdir(parents=True, exist_ok=True)
    env = {"PATH": str(empty), "HOME": str(home)}
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def test_version_and_check_config(tmp_path: Path) -> None:
    home = tmp_path / "home with spaces"
    env = bare_environment(home)
    version = subprocess.run([executable(), "--version"], env=env, capture_output=True, text=True)
    assert version.returncode == 0 and version.stdout.strip().startswith("4.")
    config = home / "config with spaces.yaml"
    subprocess.run([executable(), "init", "--config", str(config)], env=env, check=True)
    checked = subprocess.run(
        [executable(), "check-config", "--config", str(config)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0 and "Config valid" in checked.stdout


async def test_serve_runs_python_through_the_bundled_worker(tmp_path: Path) -> None:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    home = tmp_path / "home with spaces"
    env = bare_environment(home)
    config = home / "config with spaces.yaml"
    server = {"command": sys.executable, "args": [str(FIXTURE)]}
    # Private, so the worker and its PID end with this client; no shared gateway is left.
    data = {"version": 4, "servers": {"alpha": server}, "shared": {"enabled": False}}
    config.write_text(yaml.safe_dump(data))
    transport = StdioTransport(
        executable(), ["serve", "--config", str(config)], env=env, cwd=str(home)
    )
    async with Client(transport, timeout=30) as client:
        code = "left = await alpha.add(a=2, b=3)\nreturn await alpha.add(a=left['value'], b=4)"
        result = await client.call_tool("execute", {"code": code})
        assert result.data == {"value": 9}
        await client.call_tool("execute", {"code": "kept = 41"})
        assert (await client.call_tool("execute", {"code": "return {'v': kept + 1}"})).data == {
            "v": 42
        }
        status = (
            await client.call_tool("onetool_get_status", {"check": "json", "detail": "full"})
        ).data
        assert status["runtime"]["mode"] == "frozen" and status["sandbox"]["imports"]["json"]
        pid = status["runtime"]["pid"]
    await transport.close()
    await asyncio.sleep(1)
    if sys.platform != "win32":
        listed = await asyncio.to_thread(
            subprocess.run, ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True
        )
        rows = [line.split() for line in listed.stdout.splitlines()]
        assert not [row for row in rows if row[0] == str(pid) or row[1] == str(pid)]
