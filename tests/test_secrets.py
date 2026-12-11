"""Owned secret-file resolution/CLI transactions, never a live keychain prompt."""

import asyncio
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import keyring
import pytest
import yaml
from fixtures.keyring_backend import MemoryKeyring
from test_gateway import MODE, config_yaml, execute, stdio

from onetool.config import ConfigError
from onetool.secrets import (
    FILE_ID,
    SERVICE,
    SecretManager,
    SecretUnavailable,
    Variables,
    account,
    decrypt,
    encrypt,
    read_secrets,
)

FIXED_ID = "0" * 32


@pytest.fixture(autouse=True)
def forbid_platform_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed if a unit test escapes the explicit in-memory read/write patches."""
    import keyring.core

    def forbidden():
        raise AssertionError("Secrets tests must not resolve a platform keyring")

    monkeypatch.setattr(keyring, "get_keyring", forbidden)
    monkeypatch.setattr(keyring.core, "get_keyring", forbidden)
    # Subprocesses fail closed too; real-client cases explicitly select the memory fixture.
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")


def memory_keyring(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyring:
    backend = MemoryKeyring()
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)
    monkeypatch.setattr(
        keyring, "get_password", lambda service, user: backend.get_password(service, user)
    )
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, user, value: backend.set_password(service, user, value),
    )
    monkeypatch.setattr(
        keyring, "delete_password", lambda service, user: backend.delete_password(service, user)
    )
    monkeypatch.delenv("ONETOOL_TEST_IDENTITY", raising=False)
    return backend


def file_identity(manager: SecretManager, backend: MemoryKeyring):
    import pyrage

    file_id = yaml.safe_load(manager.path.read_text())[FILE_ID]
    return pyrage.x25519.Identity.from_str(backend.get_password(SERVICE, account(file_id)))


def test_secret_commands_roundtrip_and_rotation_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = memory_keyring(monkeypatch)
    manager = SecretManager(tmp_path / "secrets.yaml")
    manager.path.write_text("PLAIN: owned-encrypt-command-sentinel\n")
    manager.run("init")
    manager.run("encrypt")
    assert yaml.safe_load(manager.path.read_text())["PLAIN"].startswith("age1enc:")
    secret = "owned-file-crypto-sentinel"
    manager.run("set", "TOKEN", secret)
    original = manager.path.read_bytes()
    old_key = file_identity(manager, backend)
    assert secret not in original.decode()
    assert manager.owner_only() is (None if sys.platform == "win32" else True)
    assert decrypt(yaml.safe_load(original)["TOKEN"], old_key) == secret
    original_set = backend.set_password
    failed = False

    def fail_once(service, user, value):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("injected keyring failure")
        original_set(service, user, value)

    monkeypatch.setattr(backend, "set_password", fail_once)
    with pytest.raises(SecretUnavailable):
        manager.run("rotate")
    assert manager.path.read_bytes() == original
    assert str(file_identity(manager, backend)) == str(old_key)
    monkeypatch.setattr(backend, "set_password", original_set)
    manager.run("rotate")
    new_key = file_identity(manager, backend)
    assert str(new_key) != str(old_key)
    assert decrypt(yaml.safe_load(manager.path.read_text())["TOKEN"], new_key) == secret
    assert len(backend.values) == 1, "the old identity is removed after a rotation"
    assert manager.run("audit")["keys"] == {"PLAIN": "encrypted", "TOKEN": "encrypted"}
    assert secret not in str(manager.run("audit"))
    assert not list(tmp_path.glob("*.bak*"))


def test_rotating_one_file_leaves_another_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = memory_keyring(monkeypatch)
    first, second = SecretManager(tmp_path / "a.yaml"), SecretManager(tmp_path / "b.yaml")
    for manager, value in [(first, "first-file-secret"), (second, "second-file-secret")]:
        manager.run("init")
        manager.run("set", "TOKEN", value)
    copy = tmp_path / "a-copy.yaml"
    copy.write_bytes(first.path.read_bytes())
    first.run("rotate")
    for path, value in [(first.path, "first-file-secret"), (second.path, "second-file-secret")]:
        variables = Variables(path, {})
        assert variables.expand_text("${TOKEN}", runtime=True) == value
    with pytest.raises(SecretUnavailable, match="copy made before a rotation"):
        Variables(copy, {}).expand_text("${TOKEN}", runtime=True)
    with pytest.raises(SecretUnavailable, match="cannot be recovered"):
        SecretManager(copy).run("init")
    assert len(backend.values) == 2


class Killed(BaseException):
    """Stands in for the process being killed between two rotation steps."""


@pytest.mark.parametrize("step", ["store", "write", "forget"])
def test_interrupted_rotation_always_leaves_a_decryptable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    backend = memory_keyring(monkeypatch)
    manager = SecretManager(tmp_path / "secrets.yaml")
    manager.run("init")
    manager.run("set", "TOKEN", "survives-every-interruption")
    target = {"store": "_store", "write": "_write", "forget": "_forget"}[step]
    original = getattr(SecretManager, target)

    def interrupted(*args, **kwargs):
        if step != "store":
            original(*args, **kwargs)
        raise Killed

    monkeypatch.setattr(
        SecretManager, target, staticmethod(interrupted) if step != "write" else interrupted
    )
    with pytest.raises(Killed):
        manager.run("rotate")
    monkeypatch.setattr(SecretManager, target, original)
    assert (
        Variables(manager.path, {}).expand_text("${TOKEN}", runtime=True)
        == "survives-every-interruption"
    )
    assert backend.values


def test_set_refuses_without_an_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    memory_keyring(monkeypatch)
    manager = SecretManager(tmp_path / "secrets.yaml")
    with pytest.raises(SecretUnavailable, match="run onetool secrets init"):
        manager.run("set", "TOKEN", "never-written-in-plaintext")
    assert not manager.path.exists()
    manager.path.write_text("PLAIN: hand-written-plain-value\n")
    with pytest.raises(SecretUnavailable, match="run onetool secrets init"):
        manager.run("set", "TOKEN", "never-written-in-plaintext")
    assert manager.path.read_text() == "PLAIN: hand-written-plain-value\n"
    assert (
        Variables(manager.path, {}).expand_text("${PLAIN}", runtime=True)
        == "hand-written-plain-value"
    )
    manager.run("init")
    assert manager.run("set", "SHORT", "abc")["warning"].startswith("Values shorter than 8")
    manager.path.write_text(manager.path.read_text() + "PIN: '1234'\n")
    assert manager.run("audit")["too_short_to_redact"] == ["PIN"]
    with pytest.raises(ConfigError, match="the value is empty"):
        manager.run("set", "EMPTY", "")
    assert "EMPTY" not in manager.run("audit")["keys"]


def test_unset_and_audit_work_without_a_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_keyring(monkeypatch)
    manager = SecretManager(tmp_path / "secrets.yaml")
    manager.run("init")
    manager.run("set", "LEAKED", "a-value-to-remove-now")
    manager.run("set", "KEPT", "a-value-that-stays-put")

    def locked() -> None:
        raise RuntimeError("the keychain is locked")

    monkeypatch.setattr(keyring, "get_keyring", locked)
    with pytest.raises(SecretUnavailable):
        manager.run("set", "OTHER", "needs-the-identity-to-encrypt")
    assert manager.run("audit")["identity_present"] is False
    assert manager.run("unset", "LEAKED") == {"name": "LEAKED", "removed": True}
    assert set(manager.run("audit")["keys"]) == {"KEPT"}


async def test_secrets_precedence_lazy_decryption_and_no_exposure(tmp_path: Path) -> None:
    import pyrage

    identity = pyrage.x25519.Identity.generate()
    plain = "owned-plain-file-secret-${MUST_REMAIN_LITERAL}"
    # Referenced values remain literal across validation and runtime connection resolution.
    hidden = "owned-encrypted-file-secret"
    path = tmp_path / "secrets.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                FILE_ID: FIXED_ID,
                "PLAIN": plain,
                "ENC": encrypt(hidden, identity),
                "WIN": "file-wins",
            }
        )
    )
    path.chmod(0o600)
    marker = tmp_path / "keyring-access"
    log = tmp_path / "gateway.log"
    values = {
        "PLAIN_VALUE": "${PLAIN}",
        "ENCRYPTED_VALUE": "${ENC}",
        "WIN_VALUE": "${WIN}",
        "TOP_VALUE": "${TOP}",
        "DEFAULT_VALUE": "${ABSENT:-fallback}",
    }
    data = {
        "env": {"TOP": "shared-value", "WIN": "top-wins"},
        "servers": {"alpha": stdio(env=values)},
        "logging": {"file": str(log)},
    }
    config = tmp_path / "config.yaml"
    config.write_text(config_yaml({**data}))
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parent / "fixtures"),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.MemoryKeyring",
        "ONETOOL_TEST_IDENTITY": str(identity),
        "ONETOOL_TEST_KEYRING_MARKER": str(marker),
        "WIN": "process-loses",
    }
    checked = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "onetool",
            "check-config",
            "--config",
            str(config),
            "--secrets",
            str(path),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0 and not marker.exists(), checked.stderr
    # A direct transport uses the same real CLI as connected(), with the new explicit flag.
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    transport = StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config), "--secrets", str(path)],
        env=env,
        log_file=tmp_path / "stderr.log",
    )
    try:
        async with Client(transport, mode=MODE) as client:
            from mcp import types as mt

            status = await client.session.send_request(
                mt.CallToolRequest(
                    params=mt.CallToolRequestParams(
                        name="onetool_get_status", arguments={"detail": "full"}
                    )
                ),
                mt.CallToolResult,
            )
            assert not marker.exists()
            expected = {
                "PLAIN_VALUE": plain,
                "ENCRYPTED_VALUE": hidden,
                "WIN_VALUE": "file-wins",
                "TOP_VALUE": "shared-value",
                "DEFAULT_VALUE": "fallback",
            }
            result = await execute(
                client, f"return await alpha.env_digests(keys={list(expected)!r})"
            )
            assert result.data == {
                key: hashlib.sha256(value.encode()).hexdigest() for key, value in expected.items()
            }
            assert marker.exists()
            exposed = await execute(
                client, f'print({plain!r})\nset_format("yaml-block")\nreturn {{"value":{hidden!r}}}'
            )
            saved = await execute(client, f'return await results.write({{"secret":{hidden!r}}})')
            read = await client.call_tool(
                "onetool_read_results", {"action": "read", "handle": saved.data["handle"]}
            )
            for sentinel in [plain, hidden]:
                assert sentinel not in str(status) + str(exposed) + str(read)
                assert sentinel not in Path(saved.data["path"]).read_text()
    finally:
        await transport.close()
    for destination in [tmp_path / "stderr.log", log]:
        assert plain not in destination.read_text() and hidden not in destination.read_text()


@pytest.mark.parametrize("problem", ["missing-identity", "insecure", "malformed", "unresolved"])
async def test_secret_failure_is_per_server(tmp_path: Path, problem: str) -> None:
    import pyrage
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    key = pyrage.x25519.Identity.generate()
    values = {FILE_ID: FIXED_ID, "ENC": encrypt("never-expose-this-secret", key)}
    if problem == "malformed":
        values["ENC"] = "age1enc:not-valid-ciphertext"
    path = tmp_path / "secrets.yaml"
    path.write_text(yaml.safe_dump(values))
    config = tmp_path / "config.yaml"
    config.write_text(
        config_yaml(
            {
                "servers": {
                    "alpha": stdio(),
                    "bad": stdio(
                        env={"TOKEN": "${MISSING}" if problem == "unresolved" else "${ENC}"}
                    ),
                },
            }
        )
    )
    env = {
        "PYTHONPATH": str(Path(__file__).parent / "fixtures"),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"
        if problem == "insecure"
        else "keyring_backend.MemoryKeyring",
    }
    if problem not in {"missing-identity", "insecure"}:
        env["ONETOOL_TEST_IDENTITY"] = str(key)
    transport = StdioTransport(
        sys.executable,
        ["-m", "onetool", "serve", "--config", str(config), "--secrets", str(path)],
        env=env,
        log_file=tmp_path / "stderr.log",
    )
    try:
        async with Client(transport, mode=MODE) as client:
            assert (await execute(client, "return await alpha.add(a=1,b=2)")).data == {"value": 3}
            await execute(client, "return await bad.add(a=1,b=2)", raise_on_error=False)
            status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data
            assert status["servers"]["bad"]["state"] == "error"
            expected = "config" if problem == "unresolved" else "authentication"
            assert status["servers"]["bad"]["failure"]["category"] == expected
            assert "never-expose-this-secret" not in str(status)
    finally:
        await transport.close()


def test_secret_cli_does_not_accept_or_echo_value_arguments(tmp_path: Path) -> None:
    value = "unaccepted-secret-cli-value"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "onetool",
            "secrets",
            "set",
            "TOKEN",
            value,
            "--secrets",
            str(tmp_path / "secrets.yaml"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and value not in result.stdout + result.stderr


def test_platform_keyring_resolution_is_forbidden() -> None:
    import keyring.core

    for resolve in [keyring.get_keyring, keyring.core.get_keyring]:
        with pytest.raises(AssertionError, match="must not resolve"):
            resolve()


def test_missing_identity_cli_preserves_safe_init_hint(tmp_path: Path) -> None:
    path = tmp_path / "plain secrets.yaml"
    path.write_text("TOKEN: never-print-this-cli-secret\n")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parent / "fixtures"),
        "PYTHON_KEYRING_BACKEND": "keyring_backend.MemoryKeyring",
        "ONETOOL_TEST_IDENTITY": "",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "onetool",
            "secrets",
            "encrypt",
            "--secrets",
            str(path),
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 2 and "run onetool secrets init" in result.stderr
    assert "never-print-this-cli-secret" not in result.stdout + result.stderr


@pytest.mark.parametrize("restarted", ["resolves", "fails to resolve"])
async def test_a_restart_keeps_another_servers_decrypted_secret_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarted: str
) -> None:
    """B3: a single-server restart must not drop masks added when another server connected."""
    import json

    import pyrage
    from fastmcp import Client
    from fastmcp.tools import ToolResult

    from onetool.config import load_for_serve
    from onetool.diagnostics import log_event
    from onetool.gateway import build_gateway

    memory_keyring(monkeypatch)
    key = pyrage.x25519.Identity.generate()
    monkeypatch.setenv("ONETOOL_TEST_IDENTITY", str(key))
    hidden = "decrypted-at-first-connect-secret"
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(yaml.safe_dump({FILE_ID: FIXED_ID, "ENC": encrypt(hidden, key)}))
    secrets.chmod(0o600)
    log = tmp_path / "gateway.log"
    beta = stdio(env={"TOKEN": "${MISSING}"} if restarted == "fails to resolve" else {})
    config = tmp_path / "config.yaml"
    config.write_text(
        config_yaml(
            {
                "servers": {"alpha": stdio(env={"TOKEN": "${ENC}"}), "beta": beta},
                "logging": {"file": str(log), "format": "json"},
            }
        )
    )
    with build_gateway(load_for_serve(config, secrets)) as gateway:
        async with Client(gateway.server, timeout=20) as client:
            assert (await execute(client, "return await alpha.add(a=1, b=2)")).data == {"value": 3}
            assert gateway.protection.redact(hidden) == "[redacted]", (
                "alpha's first connect adds the mask"
            )
            await client.call_tool("onetool_manage_servers", {"action": "restart", "name": "beta"})
            error = gateway.protection.sanitize_error(
                ToolResult(content=f"failed: {hidden}", is_error=True)
            )
            log_event(gateway.logger, "probe", error_category=f"field {hidden}")
    assert hidden not in str(error.content)
    probes = [json.loads(line) for line in log.read_text().splitlines()]
    assert [line["error_category"] for line in probes if line["event"] == "probe"] == [
        "field [redacted]"
    ]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("API_KEY: 5\n", "API_KEY: must be a string; write it in quotes"),
        ("API_KEY: [owned-secret]\n", "API_KEY: must be a string"),
        ("bad-name: owned-secret\n", "'bad-name' is not a variable name"),
    ],
)
def test_secrets_file_errors_name_the_key_not_the_value(
    tmp_path: Path, text: str, message: str
) -> None:
    path = tmp_path / "secrets.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError) as error:
        read_secrets(path)
    assert message in str(error.value) and "owned-secret" not in str(error.value)
