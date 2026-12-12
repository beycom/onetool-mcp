"""Explicit secrets files and lazy age/keyring resolution. No plaintext fallback."""

from __future__ import annotations

import base64
import os
import re
import secrets as token
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from onetool.config import CLIENT, OWN_VARIABLES, PORT, PROJECT, ConfigError, read_document

SERVICE = "onetool-mcp"
IDENTITY = "secrets-identity"
FILE_ID = "_onetool_identity"
PREFIX = "age1enc:"
MISSING_OWN = {
    PROJECT: (
        f"${{{PROJECT}}} needs the client's project folder, and this client's URL names none; "
        "onetool connect --project prints a URL that does"
    ),
    CLIENT: f"${{{CLIENT}}} needs a client ID",
    PORT: f"${{{PORT}}} needs a started HTTP server",
}
REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
MASK_MIN = 8  # Shorter values would redact ordinary text, numbers and JSON syntax.


def _age() -> Any:
    import pyrage  # type: ignore[import-untyped]  # Public extension has no stubs.

    return pyrage


class SecretUnavailable(ConfigError):
    """A safe authentication category, without ciphertext or plaintext details."""

    category = "authentication"


def secure_keyring(backend: Any) -> bool:
    secure = {
        "keyring.backends.macOS",
        "keyring.backends.Windows",
        "keyring.backends.SecretService",
        "keyring.backends.kwallet",
    }
    if type(backend).__module__ == "keyring.backends.chainer":
        return bool(backend.backends) and all(secure_keyring(child) for child in backend.backends)
    return type(backend).__module__ in secure and backend.priority > 0


def account(file_id: str) -> str:
    return f"{IDENTITY}/{file_id}"


def identity(file_id: str | None, *, optional: bool = False) -> Any:
    """The keyring identity owned by one secrets file, named by the ID stored in that file."""
    import keyring

    pyrage = _age()

    try:
        if not secure_keyring(keyring.get_keyring()):
            raise SecretUnavailable("A supported secure system keyring is required")
        value = keyring.get_password(SERVICE, account(file_id)) if file_id else None
        if value is None and optional:
            return None
        if not value and file_id:
            raise SecretUnavailable(
                "This secrets file's identity is not in the keyring. "
                "A copy made before a rotation can no longer be decrypted."
            )
        if not value:
            raise SecretUnavailable("Secret identity missing; run onetool secrets init")
        return pyrage.x25519.Identity.from_str(value)
    except SecretUnavailable:
        raise
    except Exception:
        raise SecretUnavailable("Secret identity storage unavailable") from None


def read_secrets(path: Path | None) -> tuple[str | None, dict[str, str]]:
    """Return the file's identity ID and its variables; the ID is never a variable."""
    if path is None:
        return None, {}
    data = read_document(path)
    file_id = data.pop(FILE_ID, None)
    if file_id is not None and (
        not isinstance(file_id, str) or not re.fullmatch(r"[0-9a-f]{32}", file_id)
    ):
        raise ConfigError(f"Secrets {FILE_ID} must be the ID written by onetool secrets init")
    for key, value in data.items():
        # The key names the problem; the value may be a credential, so it is never shown.
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"{path}: {key!r} is not a variable name ([A-Za-z_][A-Za-z0-9_]*)")
        if not isinstance(value, str):
            raise ConfigError(f"{path} {key}: must be a string; write it in quotes")
    return file_id, data


def decrypt(value: str, key: Any) -> str:
    pyrage = _age()

    try:
        plaintext = pyrage.decrypt(base64.b64decode(value[len(PREFIX) :], validate=True), [key])
        if not isinstance(plaintext, bytes):
            raise SecretUnavailable("Invalid decrypted value")
        return plaintext.decode("utf-8")
    except Exception:
        raise SecretUnavailable("Encrypted secret is malformed or cannot be decrypted") from None


def encrypt(value: str, key: Any) -> str:
    pyrage = _age()

    encrypted = (
        PREFIX + base64.b64encode(pyrage.encrypt(value.encode(), [key.to_public()])).decode()
    )
    if decrypt(encrypted, key) != value:
        raise SecretUnavailable("Secret encryption verification failed")
    return encrypted


def maskable(value: str) -> bool:
    return len(value) >= MASK_MIN


class Variables:
    def __init__(self, path: Path | None, shared: dict[str, str]):
        self.path = path
        self.file_id, self.values = read_secrets(path)
        self.shared = shared
        self.names: set[str] = set()
        self.masks: set[str] = {v for v in self.values.values() if maskable(v)}
        self.protected: set[str] = {
            v for v in self.values.values() if maskable(v) and not v.startswith(PREFIX)
        }
        self.decrypted: dict[str, str] = {}
        # While a server resolves: unset names, collected so one check reports them all.
        self.missing: set[str] | None = None
        # While one instance of a server resolves: the values of OneTool's own names, the
        # project folder, the client ID and the started server's port.
        self.own: dict[str, str] = {}

    def shared_only(self, template: str) -> bool:
        """The template has references, and each one comes from the config's own env or
        is one of OneTool's own names: a project folder, a client ID and a port are no
        credentials, and a mask for each client would grow for the gateway's life."""
        names = [match.group(1) for match in REFERENCE.finditer(template)]
        return bool(names) and all(
            name in OWN_VARIABLES or (name in self.shared and name not in self.values)
            for name in names
        )

    def check_missing(self) -> None:
        if self.missing:
            names = ", ".join(sorted(self.missing))
            raise ConfigError(
                f"variables are not set: {names}. Set each with `onetool secrets set NAME` "
                "(secrets.yaml beside the config) or in the config's `env`"
            )

    def present(self, name: str) -> bool:
        """Set in the secrets file or the config's `env`: never OneTool's environment, so a
        config and its secrets file behave the same on any computer."""
        return name in self.values or name in self.shared

    def expand_text(self, value: str, *, runtime: bool = False, stack: tuple[str, ...] = ()) -> str:
        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in OWN_VARIABLES:
                # OneTool's own, filled per instance, so each stays literal until an
                # instance starts.
                if name in self.own:
                    return self.own[name]
                if not runtime:
                    return match.group(0)
                raise ConfigError(MISSING_OWN[name])
            self.names.add(name)
            if name in stack or len(stack) >= 32:
                raise ConfigError(f"Variable reference cycle: {name}")
            # Secrets-file values can be credentials; defaults and short values
            # are never masks, because a mask is removed from every log line and error.
            secret = True
            if name in self.values:
                result = self.values[name]
                if result.startswith(PREFIX):
                    if not runtime:
                        return match.group(0)
                    if name not in self.decrypted:
                        self.decrypted[name] = decrypt(result, identity(self.file_id))
                    result = self.decrypted[name]
                if maskable(result):
                    self.protected.add(result)
            elif name in self.shared:
                # The config's own values are never masks (F21); a secret they refer to is.
                result = self.expand_text(self.shared[name], runtime=runtime, stack=(*stack, name))
                secret = False
            elif default is not None:
                result, secret = default, False
            elif self.missing is not None:
                self.missing.add(name)
                return match.group(0)
            else:
                raise ConfigError(
                    f"variable is not set: {name}. Set it with `onetool secrets set {name}` "
                    "or in the config's `env`"
                )
            if secret and maskable(result):
                self.masks.add(result)
            return result

        return REFERENCE.sub(replace, value)


class SecretManager:
    def __init__(self, path: Path):
        self.path = path.absolute()

    def _read(self) -> tuple[str | None, dict[str, str]]:
        return read_secrets(self.path) if self.path.exists() else (None, {})

    def _write(self, file_id: str | None, values: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = {**({FILE_ID: file_id} if file_id else {}), **values}
        fd, name = tempfile.mkstemp(prefix=".onetool-secrets-", dir=self.path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                yaml.safe_dump(document, stream, allow_unicode=True, sort_keys=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def owner_only(self) -> bool | None:
        """POSIX mode bits only. None means not checked (Windows uses ACLs)."""
        if sys.platform == "win32":
            return None
        return not self.path.exists() or not (self.path.stat().st_mode & 0o077)

    @staticmethod
    def _store(file_id: str, key: Any) -> None:
        import keyring

        try:
            keyring.set_password(SERVICE, account(file_id), str(key))
        except Exception:
            raise SecretUnavailable("Secret identity storage unavailable") from None

    @staticmethod
    def _forget(file_id: str) -> None:
        import keyring

        try:
            keyring.delete_password(SERVICE, account(file_id))
        except Exception:
            pass  # An orphaned entry decrypts nothing that still exists.

    def run(self, action: str, name: str | None = None, value: str | None = None) -> dict[str, Any]:
        pyrage = _age()

        file_id, values = self._read()
        if action == "unset":
            # Removing a value needs no decryption, so it works without the keyring.
            if name not in values:
                raise ConfigError("unset: that name is not in the secrets file")
            del values[name]
            self._write(file_id, values)
            return {"name": name, "removed": True}
        try:
            current = identity(file_id, optional=True)
        except SecretUnavailable:
            if action != "audit":  # An audit reads names and storage forms only.
                raise
            current = None
        if action == "init":
            if current is None:
                if file_id is not None:
                    raise SecretUnavailable(
                        "This file's identity is not in the keyring; its encrypted values "
                        "cannot be recovered. Remove the file or restore the keyring entry."
                    )
                file_id = token.token_hex(16)
                current = pyrage.x25519.Identity.generate()
                self._store(file_id, current)
                self._write(file_id, values)
            return {"identity": "present", "recipient": str(current.to_public())}
        if action == "audit":
            report: dict[str, Any] = {
                "identity_present": current is not None,
                "keys": {
                    k: ("encrypted" if v.startswith(PREFIX) else "plain") for k, v in values.items()
                },
                "owner_only": self.owner_only(),
            }
            short = sorted(
                k for k, v in values.items() if not v.startswith(PREFIX) and not maskable(v)
            )
            if short:
                report["too_short_to_redact"] = short
            return report
        if action not in {"set", "encrypt", "rotate"}:
            raise ConfigError("Unknown secrets command")
        if current is None or file_id is None:
            raise SecretUnavailable("Secret identity missing; run onetool secrets init")
        if action == "set":
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or value is None
            ):
                raise ConfigError("set needs a variable name and a prompted value")
            if not value:
                raise ConfigError("set: the value is empty; nothing was stored")
            values[name] = encrypt(value, current)
            self._write(file_id, values)
            report = {"name": name, "storage": "encrypted"}
            if not maskable(value):
                report["warning"] = f"Values shorter than {MASK_MIN} characters are not redacted"
            return report
        plain = {k: decrypt(v, current) if v.startswith(PREFIX) else v for k, v in values.items()}
        if action == "encrypt":
            replacement, new_id = current, file_id
        else:
            # Store the new key under a new ID before the file changes. At every step the
            # file on disk names an identity that is still in the keyring.
            replacement, new_id = pyrage.x25519.Identity.generate(), token.token_hex(16)
            self._store(new_id, replacement)
        prepared = {k: encrypt(v, replacement) for k, v in plain.items()}
        try:
            self._write(new_id, prepared)
            written_id, written = read_secrets(self.path)
            if written_id != new_id or any(
                decrypt(written[k], replacement) != v for k, v in plain.items()
            ):
                raise SecretUnavailable("Encrypted file verification failed")
        except Exception:
            self._write(file_id, values)
            if new_id != file_id:
                self._forget(new_id)
            raise SecretUnavailable("Secret operation failed; original file restored") from None
        if new_id != file_id:
            self._forget(file_id)
        return {"keys": list(prepared), "storage": "encrypted", "rotated": action == "rotate"}
