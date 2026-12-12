"""Installed-compatible SIGTERM/SIGINT probe: a served gateway and a real MCP client."""

import argparse
import asyncio
import json
import os
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

MODE = os.environ.get("ONETOOL_TEST_MODE", "auto")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def free_port() -> int:
    # A copy of tests/support.py's: this script runs from a copied folder, beside no tests.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def run_case(python: str, fixture: Path, sigint: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="onetool signal proof ") as directory:
        root = Path(directory)
        events = root / "events.jsonl"
        config = root / "config with spaces.yaml"
        port = free_port()
        config.write_text(
            yaml.safe_dump(
                {
                    "version": 4,
                    "gateway": {"port": port},
                    "servers": {
                        "alpha": {
                            "command": python,
                            "args": [str(fixture), "--events", str(events)],
                        }
                    },
                }
            )
        )
        stderr = root / "stderr.log"
        with stderr.open("wb") as log:
            gateway = await asyncio.create_subprocess_exec(
                python,
                "-m",
                "onetool",
                "serve",
                "--config",
                str(config),
                cwd=root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=log,
            )
        unrelated = await asyncio.create_subprocess_exec("/bin/sleep", "30")
        call = None
        try:
            for _ in range(300):
                if "OneTool gateway listening on" in stderr.read_text():
                    break
                assert gateway.returncode is None, stderr.read_text()
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the gateway did not start")
            token = (root / "runtime" / config.stem / "token").read_text().strip()
            transport = StreamableHttpTransport(
                f"http://127.0.0.1:{port}/mcp", headers={"Authorization": f"Bearer {token}"}
            )
            async with Client(transport, timeout=15, mode=MODE) as client:
                status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
                assert status["runtime"]["pid"] == gateway.pid

                async def execute(code: str, **options: bool) -> Any:
                    arguments = {"code": code, "session": "proof"}
                    return await client.call_tool("execute", arguments, **options)

                await execute("pass")  # Opens the session; its first result carries a notice.
                value = await execute('return await call_tool("alpha_counter", {})')
                child_pid = value.data["pid"]
                receipt = await execute('return await call_tool("alpha_large", {"size":70000})')
                result_path = Path(receipt.data["path"])
                assert result_path.exists()
                if sigint:
                    code = 'return await call_tool("alpha_delay", {"seconds":30})'
                    call = asyncio.create_task(execute(code, raise_on_error=False))
                    for _ in range(100):
                        if "delay-start" in events.read_text():
                            break
                        await asyncio.sleep(0.02)
                    else:
                        raise AssertionError("blocking call did not start")
                start = time.monotonic()
                gateway.send_signal(signal.SIGINT if sigint else signal.SIGTERM)
                await asyncio.wait_for(gateway.wait(), 10)
                elapsed = time.monotonic() - start
                if call:
                    await asyncio.gather(call, return_exceptions=True)
            assert not alive(child_pid), f"child {child_pid} leaked"
            assert unrelated.returncode is None
            assert not result_path.exists() and not result_path.parent.exists()
            assert elapsed < 5, elapsed
            text = stderr.read_text()
            assert "gateway_stopped" in text, text
            if sigint:
                recorded = [json.loads(line)["event"] for line in events.read_text().splitlines()]
                assert "delay-cancelled" in recorded and "delay-complete" not in recorded
            name = "SIGINT" if sigint else "SIGTERM"
            print(name, "PASS", "seconds", elapsed, "child", child_pid)
        finally:
            if gateway.returncode is None:
                gateway.kill()
                await gateway.wait()
            unrelated.terminate()
            await asyncio.wait_for(unrelated.wait(), 5)


async def main(python: str, fixture: Path) -> None:
    for sigint in [False, True]:
        await run_case(python, fixture.resolve(), sigint)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--fixture", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.python, args.fixture))
