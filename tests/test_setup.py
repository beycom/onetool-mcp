"""Set-up without workarounds: config check, default paths, secrets, Basic auth, masking.

No test here reaches the real keychain or the project's .onetool/ folder: subprocesses run
in tmp_path with the in-memory keyring fixture or the fail backend.
"""

import asyncio
import base64
import hashlib
import json
import os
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
from mcp.shared.exceptions import MCPError
from test_gateway import (
    FIXTURE,
    config_yaml,
    connected,
    eventually,
    execute,
    http_fixture,
    local,
    plain_secrets,
    stdio,
)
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
            "url": "https://mcp.invalid/mcp",
            "auth": {"type": "basic", "username": "${THIRD_UNSET}", "password": "${PRESENT}"},
        },
        "three": {"url": "https://mcp.invalid/mcp", "auth": {"type": "oauth"}},
        "four": {**stdio(), "args": ["${ONLY_IN_ENVIRONMENT}"], "inherit_env": ["NOT_SET_HERE"]},
    }
    data = {"version": 4, "env": {"PRESENT": "config-value"}, "servers": servers}
    config.write_text(yaml.safe_dump(data))
    # OneTool's environment is never a source for ${NAME}.
    result = onetool(
        "check-config", "--config", str(config), cwd=tmp_path, env={"ONLY_IN_ENVIRONMENT": "x"}
    )
    assert result.returncode == 2, result.stderr
    for name in ["FIRST_UNSET", "SECOND_UNSET", "THIRD_UNSET"]:
        assert name in result.stderr
    assert "needs A" not in result.stdout
    assert "FIRST_UNSET (missing), SECOND_UNSET (missing)" in result.stdout
    assert "PRESENT (set)" in result.stdout
    assert "ONLY_IN_ENVIRONMENT (missing)" in result.stdout
    assert "or in the config's `env`" in result.stderr and "environment" not in result.stderr
    assert "inherits NOT_SET_HERE (not set)" in result.stdout
    assert "Basic auth" in result.stdout and "browser login (OAuth)" in result.stdout


def test_default_paths_are_the_project_onetool_folder(tmp_path: Path) -> None:
    missing = onetool("check-config", cwd=tmp_path)
    assert missing.returncode == 2
    assert "/.onetool/onetool.yaml; pass --config PATH" in missing.stderr
    folder = tmp_path / ".onetool"
    folder.mkdir()
    (folder / "onetool.yaml").write_text(
        config_yaml({"servers": {"alpha": {**stdio(), "env": {"K": "${KEY}"}}}})
    )
    (folder / "secrets.yaml").write_text(yaml.safe_dump({"KEY": "plain-file-value"}))
    found = onetool("check-config", cwd=tmp_path)
    assert found.returncode == 0, found.stderr
    assert "Secrets: " in found.stdout and "KEY (set)" in found.stdout
    # Any --config uses a secrets.yaml beside it.
    explicit = onetool("check-config", "--config", str(folder / "onetool.yaml"), cwd=tmp_path)
    assert explicit.returncode == 0 and "KEY (set)" in explicit.stdout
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
    # --config, then $ONETOOL_CONFIG, picks the secrets.yaml beside that config, as serve does.
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "secrets.yaml").write_text(yaml.safe_dump({FILE_ID: FIXED_ID}))
    config = str(other / "onetool.yaml")
    by_flag = onetool(
        "secrets",
        "set",
        "BY_FLAG",
        "--config",
        config,
        cwd=tmp_path,
        stdin="flag-value-123\n",
        env=env,
    )
    by_env = onetool(
        "secrets",
        "set",
        "BY_ENV",
        cwd=tmp_path,
        stdin="env-value-1234\n",
        env={**env, "ONETOOL_CONFIG": config},
    )
    assert by_flag.returncode == 0 and by_env.returncode == 0, by_flag.stderr + by_env.stderr
    assert set(yaml.safe_load((other / "secrets.yaml").read_text())) == {
        FILE_ID,
        "BY_FLAG",
        "BY_ENV",
    }
    assert set(yaml.safe_load(path.read_text())) == {FILE_ID, "NEW"}


async def test_basic_auth_sends_the_header_and_masks_it(tmp_path: Path) -> None:
    async with http_fixture("--transport", "http") as port:
        auth = {"type": "basic", "username": "me@site.test", "password": "${TOKEN}"}
        servers = {"remote": {"url": f"http://127.0.0.1:{port}/mcp", "auth": auth}}
        token = "api-token-value-123"
        expected = "Basic " + base64.b64encode(f"me@site.test:{token}".encode()).decode()
        plain_secrets(tmp_path, TOKEN=token)
        async with connected(tmp_path, {"servers": servers}) as (client, _, _):
            digest = await execute(client, "return await remote.authorization_digest()")
            assert digest.data == {"result": hashlib.sha256(expected.encode()).hexdigest()}
            # Like any header value, it is masked in errors and logs.
            failed = await execute(
                client, f'return await remote.add(a="{expected}", b=1)', raise_on_error=False
            )
            text = failed.content[0].text
            assert failed.is_error and '(a="[redacted]"' in text
            assert expected not in text and token not in text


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
    config.write_text(config_yaml({**data}))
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
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
        assert status["servers"]["wiki"]["state"] == "needs_login"
        assert (
            'onetool_manage_servers(action="enable", name="wiki")'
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


def keyring_env(tmp_path: Path) -> dict[str, str]:
    """A gateway environment whose keyring is a file every process of the test shares."""
    return {
        **os.environ,
        "PYTHONPATH": str(FIXTURE.parent),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.FileKeyring",
        "ONETOOL_TEST_KEYRING_FILE": str(tmp_path / "keyring.json"),
    }


async def sign_in(url: str, entry: str, env: dict[str, str]) -> str:
    """Store the login a browser would have stored for one server entry, in the file
    keyring of `env`; returns the signed-in client's ID."""
    sys.path.insert(0, str(FIXTURE.parent))
    from keyring_backend import FileKeyring  # type: ignore[import-not-found]

    previous = keyring.get_keyring()
    os.environ["ONETOOL_TEST_KEYRING_FILE"] = env["ONETOOL_TEST_KEYRING_FILE"]
    keyring.set_keyring(FileKeyring())
    try:
        storage = KeyringStore(service_name=f"onetool-mcp/{entry}")
        async with Client(url, auth=AutoLogin(url, ["read"], token_storage=storage)) as seed:
            return str((await seed.call_tool("whoami")).data)
    finally:
        keyring.set_keyring(previous)
        sys.path.remove(str(FIXTURE.parent))
        del os.environ["ONETOOL_TEST_KEYRING_FILE"]


# The store OneTool itself uses; upstream marks it unstable.
@pytest.mark.filterwarnings("ignore:A configured store is unstable:UserWarning")
async def test_two_entries_for_one_server_keep_their_own_logins(tmp_path: Path) -> None:
    script = FIXTURE.parent / "oauth_server.py"
    fixture = http_fixture("--expiry", "3600", "--events", str(tmp_path / "g.jsonl"), script=script)
    async with fixture as port:
        url = f"http://127.0.0.1:{port}/mcp"
        env = keyring_env(tmp_path)
        servers = {name: {"url": url, "auth": {"type": "oauth"}} for name in ("dev", "prod")}
        dev = await sign_in(url, "dev", env)
        async with connected(tmp_path / "a", {"servers": servers}, env=env) as (client, _, _):
            assert (await execute(client, "return await dev.whoami()")).data == {"result": dev}
            unsigned = await execute(client, "return await prod.whoami()", raise_on_error=False)
            assert unsigned.is_error and "needs a browser login" in str(unsigned.content)
        prod = await sign_in(url, "prod", env)
        assert prod != dev
        async with connected(tmp_path / "b", {"servers": servers}, env=env) as (client, _, _):
            both = 'return {"dev": await dev.whoami(), "prod": await prod.whoami()}'
            assert (await execute(client, both)).data == {
                "dev": {"result": dev},
                "prod": {"result": prod},
            }


# The store OneTool itself uses; upstream marks it unstable.
@pytest.mark.filterwarnings("ignore:A configured store is unstable:UserWarning")
async def test_a_login_another_process_refreshed_is_picked_up(tmp_path: Path) -> None:
    """Two gateways share one stored login and the server rotates refresh tokens. The
    second takes the tokens the first stored instead of sending a spent refresh token; a
    refresh the server rejects with nothing newer stored still asks for a login."""
    events, expiry = tmp_path / "grants.jsonl", 1
    script = FIXTURE.parent / "oauth_server.py"
    fixture = http_fixture("--expiry", str(expiry), "--events", str(events), script=script)
    async with fixture as port:
        url = f"http://127.0.0.1:{port}/mcp"
        env = keyring_env(tmp_path)

        def grants() -> list[str]:
            lines = events.read_text().splitlines() if events.exists() else []
            return [json.loads(line)["refresh"] for line in lines]

        await sign_in(url, "remote", env)

        servers = {"remote": {"url": url, "auth": {"type": "oauth"}}}
        async with (
            connected(tmp_path / "a", {"servers": servers}, env=env) as (first, _, _),
            connected(tmp_path / "b", {"servers": servers}, env=env) as (second, _, _),
        ):
            ping = "return await remote.ping()"
            for _ in range(2):  # Fresh tokens, then expired ones
                assert (await execute(first, ping)).data == {"result": "pong"}
                assert (await execute(second, ping)).data == {"result": "pong"}
                # The client refreshes by its own clock once the lifetime it was told has
                # passed; the server still accepts the old token, so no margin is needed.
                await asyncio.sleep(expiry)
            assert grants() and set(grants()) == {"accepted"}, "no refresh token sent twice"

            await execute(first, "return await remote.forget()")
            await asyncio.sleep(expiry)
            # The refusal ends the session mid-call, so that call's outcome is unknown; the
            # next asks for a login.
            assert (await execute(second, ping, raise_on_error=False)).is_error
            refused = await execute(second, ping, raise_on_error=False)
            assert refused.is_error and "needs a browser login" in str(refused.content)
            assert grants()[-1] == "rejected"


def test_check_config_prints_the_hint(tmp_path: Path) -> None:
    config = tmp_path / "c.yaml"
    config.write_text(config_yaml({"servers": {"a": {"description": "d"}}}))
    result = onetool("check-config", "--config", str(config), cwd=tmp_path)
    assert result.returncode == 2
    assert "give a url (HTTP) or a command (stdio)" in result.stderr


def test_check_config_warns_about_settings_without_effect(tmp_path: Path) -> None:
    servers = {"quiet": {**stdio(), "listing": "full"}, "said": stdio(description="Arithmetic")}
    config = tmp_path / "c.yaml"
    config.write_text(config_yaml({"servers": servers}))
    result = onetool("check-config", "--config", str(config), cwd=tmp_path)
    assert result.returncode == 0
    assert "Warning: servers.quiet: no description" in result.stderr
    assert "Warning: servers.quiet.listing: has no effect outside proxy mode" in result.stderr
    assert "servers.said" not in result.stderr.split("Warning:", 1)[-1]


# The store OneTool itself uses; upstream marks it unstable.
@pytest.mark.filterwarnings("ignore:A configured store is unstable:UserWarning")
async def test_an_unapproved_login_frees_its_callback_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody approves the browser login. Whether the login deadline ends it or the caller
    gives up first, the callback listener closes and the next enable starts a new login."""
    import socket
    import webbrowser

    import onetool.backend

    sys.path.insert(0, str(FIXTURE.parent))
    from keyring_backend import MemoryKeyring  # type: ignore[import-not-found]

    previous = keyring.get_keyring()
    keyring.set_keyring(MemoryKeyring())
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *_, **__: opened.append(url) or True)
    monkeypatch.setattr(onetool.backend, "LOGIN_SECONDS", 2)
    monkeypatch.setattr(onetool.backend, "LOGIN_GRACE", 2)

    def listening() -> bool:
        port = urlsplit(parse_qs(urlsplit(opened[-1]).query)["redirect_uri"][0]).port
        with socket.socket() as probe:
            return probe.connect_ex(("127.0.0.1", port)) == 0

    script = FIXTURE.parent / "oauth_server.py"
    try:
        async with http_fixture(
            "--expiry", "3600", "--events", str(tmp_path / "e.jsonl"), script=script
        ) as port:
            wiki = {
                "url": f"http://127.0.0.1:{port}/mcp",
                "auth": {"type": "oauth"},
                "timeout_seconds": 1,
            }
            enable = {"action": "enable", "name": "wiki"}
            async with local(tmp_path, {"servers": {"wiki": wiki}}) as (client, _, _):
                # The caller gives up before the login deadline.
                with pytest.raises(MCPError, match="timed out"):
                    await client.call_tool("onetool_manage_servers", enable, timeout=1)
                await eventually(lambda: asyncio.sleep(0, not listening()))
                # The login deadline passes: a new login, then a clear error.
                timed_out = (await client.call_tool("onetool_manage_servers", enable)).data
                state = (timed_out.get("state"), timed_out.get("last_error"))
                assert len(opened) == 2 and not listening(), state
                error = timed_out["last_error"]
                assert "wiki: the browser login was not approved within 2 seconds" in error
                assert 'onetool_manage_servers(action="enable", name="wiki")' in error
                assert "code=" not in error and "state=" not in error
                await client.call_tool("onetool_manage_servers", enable)
                assert len(opened) == 3, "each enable starts its own login"
    finally:
        keyring.set_keyring(previous)
        sys.path.remove(str(FIXTURE.parent))
