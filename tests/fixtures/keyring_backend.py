"""Test-only secure-platform contract. Never used by installed production config."""

import json
import os
from pathlib import Path

from keyring.backend import KeyringBackend


class MemoryKeyring(KeyringBackend):
    __module__ = "keyring.backends.macOS"
    priority = 10

    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        marker = os.environ.get("ONETOOL_TEST_KEYRING_MARKER")
        if marker:
            Path(marker).touch()
        value = self.values.get((service, username))
        if value is not None:
            return value
        # Any secrets file's identity resolves to the one supplied by the test.
        if username.startswith("secrets-identity/"):
            return os.environ.get("ONETOOL_TEST_IDENTITY")
        return None

    def set_password(self, service, username, value):
        self.values[service, username] = value

    def delete_password(self, service, username):
        self.values.pop((service, username), None)


class FileKeyring(KeyringBackend):
    """Shared by every process of one test through the file in ONETOOL_TEST_KEYRING_FILE."""

    __module__ = "keyring.backends.macOS"
    priority = 10

    def load(self):
        path = Path(os.environ["ONETOOL_TEST_KEYRING_FILE"])
        return json.loads(path.read_text()) if path.exists() else {}

    def save(self, values):
        path = Path(os.environ["ONETOOL_TEST_KEYRING_FILE"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(values))
        temporary.replace(path)

    def get_password(self, service, username):
        return self.load().get(f"{service}/{username}")

    def set_password(self, service, username, value):
        self.save({**self.load(), f"{service}/{username}": value})

    def delete_password(self, service, username):
        values = self.load()
        values.pop(f"{service}/{username}", None)
        self.save(values)
