"""Set-up without workarounds: config check, default paths, secrets, Basic auth, masking.

No test here reaches the real keychain or the project's .onetool/ folder: subprocesses run
in tmp_path with the in-memory keyring fixture or the fail backend.
"""

import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import keyring
import pyrage  # type: ignore[import-untyped]
import pytest
import yaml
from fastmcp import Client
from fastmcp.client.auth import OAuth
from key_value.aio.stores.keyring import KeyringStore
from mcp.shared.auth import AuthorizationCodeResult
from test_gateway import FIXTURE, connected, execute, stdio
from test_names import vendor

from onetool.secrets import FILE_ID, encrypt

FIXED_ID = "0" * 32


def onetool(*args: str, cwd: Path, stdin: str | None = None, env: dict | None = None):
    return subprocess.run(
        [sys.executable, "-m", "onetool", *args],
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
            **(env or {}),
        },
        timeout=60,
    )


def test_check_config_reports_every_missing_variable(tmp_path: Path) -> None:
    config = tmp_path / "onetool.yaml"
    servers = {
        "one": {**stdio(), "env": {"A": "${FIRST_UNSET}", "B": "${SECOND_UNSET}"}},
        "two": {
            "transport": "http",
            "url": "https://mcp.invalid/mcp",
            "auth": {"type": "basic", "username": "${THIRD_UNSET}", "password": "${PRESENT}"},
        },
        "three": {"transport": "http", "url": "https://mcp.invalid/mcp", "auth": {"type": "oauth"}},
    }
    config.write_text(yaml.safe_dump({"version": 4, "servers": servers}))
    result = onetool("check-config", "--config", str(config), cwd=tmp_path, env={"PRESENT": "x"})
    assert result.returncode == 2, result.stderr
    for name in ["FIRST_UNSET", "SECOND_UNSET", "THIRD_UNSET"]:
        assert name in result.stderr
    assert "needs A" not in result.stderr
    assert "FIRST_UNSET (missing), SECOND_UNSET (missing)" in result.stderr
    assert "PRESENT (set)" in result.stderr
    assert "Basic auth" in result.stderr and "browser login (OAuth)" in result.stderr


def test_default_paths_are_the_project_onetool_folder(tmp_path: Path) -> None:
    missing = onetool("check-config", cwd=tmp_path)
    assert missing.returncode == 2
    assert "/.onetool/onetool.yaml; pass --config PATH" in missing.stderr
    folder = tmp_path / ".onetool"
    folder.mkdir()
    (folder / "onetool.yaml").write_text(
        yaml.safe_dump({"version": 4, "servers": {"alpha": {**stdio(), "env": {"K": "${KEY}"}}}})
    )
    (folder / "secrets.yaml").write_text(yaml.safe_dump({"KEY": "plain-file-value"}))
    found = onetool("check-config", cwd=tmp_path)
    assert found.returncode == 0, found.stderr
    assert "Secrets: " in found.stderr and "KEY (set)" in found.stderr
    # Any --config uses a secrets.yaml beside it.
    explicit = onetool("check-config", "--config", str(folder / "onetool.yaml"), cwd=tmp_path)
    assert explicit.returncode == 0 and "KEY (set)" in explicit.stderr
    (folder / "secrets.yaml").unlink()
    unset = onetool("check-config", "--config", str(folder / "onetool.yaml"), cwd=tmp_path)
    assert unset.returncode == 2 and "onetool secrets set NAME" in unset.stderr


def test_secrets_unset_and_quiet_piped_set(tmp_path: Path) -> None:
    identity = pyrage.x25519.Identity.generate()
    folder = tmp_path / ".onetool"
    folder.mkdir()
    path = folder / "secrets.yaml"
    path.write_text(yaml.safe_dump({FILE_ID: FIXED_ID, "OLD": encrypt("old-value-123", identity)}))
    env = {
        "PYTHONPATH": str(FIXTURE.parent),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.MemoryKeyring",
        "ONETOOL_TEST_IDENTITY": str(identity),
    }
    piped = onetool("secrets", "set", "NEW", cwd=tmp_path, stdin="piped-value-123\n", env=env)
    assert piped.returncode == 0, piped.stderr
    assert "Warning" not in piped.stderr and "piped-value-123" not in piped.stderr
    removed = onetool("secrets", "unset", "OLD", cwd=tmp_path, env=env)
    assert removed.returncode == 0 and '"removed": true' in removed.stderr
    stored = yaml.safe_load(path.read_text())
    assert set(stored) == {FILE_ID, "NEW"} and stored["NEW"].startswith("age1enc:")
    again = onetool("secrets", "unset", "OLD", cwd=tmp_path, env=env)
    assert again.returncode == 2


async def test_basic_auth_sends_the_header_and_masks_it(tmp_path: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(FIXTURE),
        "--transport",
        "http",
        "--port",
        str(port),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 0.1)
                writer.close()
                await writer.wait_closed()
                break
            except (OSError, TimeoutError):
                await asyncio.sleep(0.05)
        auth = {"type": "basic", "username": "me@site.test", "password": "${TOKEN}"}
        servers = {
            "remote": {"transport": "http", "url": f"http://127.0.0.1:{port}/mcp", "auth": auth}
        }
        token = "api-token-value-123"
        expected = "Basic " + base64.b64encode(f"me@site.test:{token}".encode()).decode()
        async with connected(
            tmp_path, {"servers": servers}, env={**os.environ, "TOKEN": token}
        ) as (
            client,
            _,
            _,
        ):
            digest = await execute(client, "return await remote.authorization_digest()")
            assert digest.data == {"result": hashlib.sha256(expected.encode()).hexdigest()}
            # Like any header value, it is masked in errors and logs.
            failed = await execute(
                client, f'return await remote.add(a="{expected}", b=1)', raise_on_error=False
            )
            text = failed.content[0].text
            assert failed.is_error and '(a="[redacted]"' in text
            assert expected not in text and token not in text
    finally:
        process.terminate()
        await asyncio.wait_for(process.wait(), 5)


async def test_values_from_top_level_env_are_never_masked(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(yaml.safe_dump({"FROM_FILE": "file-secret-value-123"}))
    visible = "https://visible.site.test/wiki/page"
    data = {
        "env": {"SITE": visible},
        "servers": {
            "shared": stdio(env={"ONETOOL_FIXTURE_SECRET": "${SITE}"}),
            "filed": stdio(env={"ONETOOL_FIXTURE_SECRET": "${FROM_FILE}"}),
            "literal": stdio(env={"ONETOOL_FIXTURE_SECRET": "literal-secret-value-123"}),
        },
    }
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"version": 4, **data}))
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    from test_gateway import MODE

    transport = StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config), "--secrets", str(secrets)],
        log_file=tmp_path / "stderr.log",
    )
    try:
        async with Client(transport, timeout=20, mode=MODE) as client:
            shared = await execute(
                client, "return await shared.fail_secret()", raise_on_error=False
            )
            assert visible in str(shared.content)
            filed = await execute(client, "return await filed.fail_secret()", raise_on_error=False)
            assert "file-secret-value-123" not in str(filed.content)
            literal = await execute(
                client, "return await literal.fail_secret()", raise_on_error=False
            )
            assert "literal-secret-value-123" not in str(literal.content)
    finally:
        await transport.close()


async def test_camel_case_tools_list_with_signatures(tmp_path: Path) -> None:
    """F22: a server whose upstream names are camelCase lists at every detail."""
    async with connected(tmp_path, {"servers": {"acme": vendor()}}) as (client, _, _):
        await client.call_tool("search", {"query": "page"})
        lines = (await client.call_tool("help", {"query": "acme", "detail": "signatures"})).data
        assert any(line.startswith("await acme.get_page(") for line in lines["tools"])
        assert len(lines["tools"]) == 7


async def test_an_oauth_server_without_a_login_is_never_opened_by_search(tmp_path: Path) -> None:
    """F16: no stored login means needs_login; search, help and lists open no browser."""
    marker = tmp_path / "keyring-read"
    env = {
        **os.environ,
        "PYTHONPATH": str(FIXTURE.parent),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.MemoryKeyring",
        "ONETOOL_TEST_KEYRING_MARKER": str(marker),
    }
    servers = {
        "alpha": stdio(),
        "wiki": {
            "transport": "http",
            "url": "https://mcp.login.invalid/mcp",
            "auth": {"type": "oauth"},
            "mode": "proxy",
        },
    }
    async with connected(tmp_path, {"servers": servers}, env=env) as (client, _, _):
        found = (await client.call_tool("search", {"query": "add"})).data
        assert found["unavailable"] == {"wiki": "needs_login"}
        assert "alpha_add" in str(found["tools"])
        listed = {tool.name for tool in await client.list_tools()}
        assert not any(name.startswith("wiki_") for name in listed)
        status = (await client.call_tool("onetool_status", {})).data
        assert status["servers"]["wiki"]["state"] == "needs_login"
        assert (
            'onetool_servers(action="enable", name="wiki")'
            in status["servers"]["wiki"]["last_error"]
        )
        call = await execute(client, "return await wiki.search(q=1)", raise_on_error=False)
        assert call.is_error and "Server wiki is needs_login" in str(call.content)
    assert marker.exists(), "the stored login was read from the (in-memory) keyring"


class AutoLogin(OAuth):
    """Completes the fixture server's auto-approved authorization without a browser."""

    result: AuthorizationCodeResult | None = None

    async def redirect_handler(self, authorization_url: str) -> None:
        async with httpx2.AsyncClient() as http:
            answer = await http.get(authorization_url, follow_redirects=False)
        query = parse_qs(urlsplit(answer.headers["location"]).query)
        self.result = AuthorizationCodeResult(code=query["code"][0], state=query["state"][0])

    async def callback_handler(self) -> AuthorizationCodeResult:
        assert self.result is not None
        return self.result


# The store OneTool itself uses; upstream marks it unstable.
@pytest.mark.filterwarnings("ignore:A configured store is unstable:UserWarning")
async def test_a_login_another_process_refreshed_is_picked_up(tmp_path: Path) -> None:
    """Two gateways share one stored login and the server rotates refresh tokens. The
    second takes the tokens the first stored instead of sending a spent refresh token; a
    refresh the server rejects with nothing newer stored still asks for a login."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    events, expiry = tmp_path / "grants.jsonl", 1
    server = await asyncio.create_subprocess_exec(
        *(sys.executable, str(FIXTURE.parent / "oauth_server.py"), "--port", str(port)),
        *("--expiry", str(expiry), "--events", str(events)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    env = {
        **os.environ,
        "PYTHONPATH": str(FIXTURE.parent),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.FileKeyring",
        "ONETOOL_TEST_KEYRING_FILE": str(tmp_path / "keyring.json"),
    }

    def grants() -> list[str]:
        lines = events.read_text().splitlines() if events.exists() else []
        return [json.loads(line)["refresh"] for line in lines]

    try:
        for _ in range(100):
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 0.1)
                writer.close()
                break
            except (OSError, TimeoutError):
                await asyncio.sleep(0.05)
        # The login a browser would have stored, in the file every process reads.
        sys.path.insert(0, str(FIXTURE.parent))
        from keyring_backend import FileKeyring  # type: ignore[import-not-found]

        previous = keyring.get_keyring()
        os.environ["ONETOOL_TEST_KEYRING_FILE"] = env["ONETOOL_TEST_KEYRING_FILE"]
        keyring.set_keyring(FileKeyring())
        try:
            storage = KeyringStore(service_name="onetool-mcp")
            async with Client(url, auth=AutoLogin(url, ["read"], token_storage=storage)) as seed:
                await seed.call_tool("ping")
        finally:
            keyring.set_keyring(previous)
            sys.path.remove(str(FIXTURE.parent))
            del os.environ["ONETOOL_TEST_KEYRING_FILE"]

        servers = {"remote": {"transport": "http", "url": url, "auth": {"type": "oauth"}}}
        async with (
            connected(tmp_path / "a", {"servers": servers}, env=env) as (first, _, _),
            connected(tmp_path / "b", {"servers": servers}, env=env) as (second, _, _),
        ):
            ping = "return await remote.ping()"
            for _ in range(2):  # Fresh tokens, then expired ones
                assert (await execute(first, ping)).data == {"result": "pong"}
                assert (await execute(second, ping)).data == {"result": "pong"}
                await asyncio.sleep(expiry + 0.2)  # The fixture's own token lifetime
            assert grants() and set(grants()) == {"accepted"}, "no refresh token sent twice"

            await execute(first, "return await remote.forget()")
            await asyncio.sleep(expiry + 0.2)
            # The refusal ends the session mid-call, so that call's outcome is unknown; the
            # next asks for a login.
            assert (await execute(second, ping, raise_on_error=False)).is_error
            refused = await execute(second, ping, raise_on_error=False)
            assert refused.is_error and "needs a browser login" in str(refused.content)
            assert grants()[-1] == "rejected"
    finally:
        server.terminate()
        await server.wait()
