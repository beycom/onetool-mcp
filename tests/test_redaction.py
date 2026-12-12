"""Masks cover credentials only; logs stay valid JSON whatever the config holds."""

import json
from pathlib import Path

from support import connected, execute, plain_secrets, stdio


async def test_defaults_and_short_values_never_corrupt_logs_or_errors(tmp_path: Path) -> None:
    log = tmp_path / "gateway.log"
    env = {
        "ONETOOL_FIXTURE_SECRET": "${ENV_SECRET}",
        "LEVEL": "${LEVEL:-1}",
        "SHORT": "${SHORT_VALUE}",
    }
    data = {
        "servers": {"alpha": stdio(env=env)},
        "logging": {"file": str(log), "level": "DEBUG", "format": "json"},
    }
    plain_secrets(tmp_path, ENV_SECRET="owned-environment-secret", SHORT_VALUE="ab")
    async with connected(tmp_path, data) as (client, _, stderr):
        assert (await execute(client, "return await alpha.add(a=1, b=10)")).data == {"value": 11}
        failed = await execute(client, "return await alpha.fail_secret()", raise_on_error=False)
        assert failed.is_error and "[redacted]" in str(failed.content)
        broken = await execute(client, "x = 1\nreturn 1 / 0", raise_on_error=False)
        assert "line 2" in str(broken.content) and "[redacted]" not in str(broken.content)
        status = await client.call_tool("onetool_get_status", {"detail": "full"})
    lines = log.read_text().splitlines()
    assert lines and all(json.loads(line) for line in lines)
    assert not any("[redacted]" in json.loads(line)["timestamp"] for line in lines)
    for sink in [log.read_text(), stderr.read_text(), str(status), str(failed.content)]:
        assert "owned-environment-secret" not in sink


def test_protection_refresh_is_the_one_writer_of_both_value_sets() -> None:
    from types import SimpleNamespace

    from fastmcp.tools import ToolResult

    from onetool.diagnostics import Redactor
    from onetool.protection import Protection

    def snapshot(masks: set[str], protected: set[str]) -> SimpleNamespace:
        return SimpleNamespace(masks=masks, protected=protected)

    later = snapshot({"decrypted-later"}, {"file-secret"})
    gateway = SimpleNamespace(
        config=SimpleNamespace(secret_values=("config-value",), variables=snapshot(set(), set())),
        listener=None,
        backends={"alpha": SimpleNamespace(loaded_config=SimpleNamespace(variables=later))},
        results=SimpleNamespace(entries={"h1": object()}),
    )
    protection = Protection(gateway, Redactor(()))  # type: ignore[arg-type]
    protection.refresh()
    assert protection.redact.values == ("decrypted-later", "config-value")
    assert protection.protector.values == ("file-secret",)
    later.masks.add("x" * 40)  # A server that connects adds a mask; the next refresh sees it.
    protection.refresh()
    assert protection.redact.values[0] == "x" * 40
    stored = {"handle": "h1", "path": "/r/file-secret", "text": "file-secret"}
    assert protection.protect_value(stored) == {
        "handle": "h1",
        "path": "/r/file-secret",
        "text": "[redacted]",
    }
    assert protection.protect_value({**stored, "handle": "other"})["path"] == "/r/[redacted]"
    error = protection.sanitize_error(
        ToolResult(content="bad config-value", structured_content={"config-value": ["x"]})
    )
    assert error.content == ToolResult(content="bad config-value").content, "not an error"
    failed = ToolResult(content="bad config-value", structured_content={"config-value": "y"})
    failed = protection.sanitize_error(failed.model_copy(update={"is_error": True}))
    assert failed.content[0].text == "bad [redacted]"  # type: ignore[union-attr]
    assert failed.structured_content == {"[redacted]": "y"}


async def test_secrets_are_masked_in_embedded_resources_and_resource_links(
    tmp_path: Path,
) -> None:
    secret = "resource-file-secret"
    alpha = stdio(
        env={"ONETOOL_FIXTURE_SECRET": "${RESOURCE_SECRET}"},
        mode="proxy",
        proxy_tools=["secret_resources"],
    )
    data = {"servers": {"alpha": alpha}, "execution": {"max_output_bytes": 1024}}
    plain_secrets(tmp_path, RESOURCE_SECRET=secret)
    async with connected(tmp_path, data) as (client, _, _):
        direct = await client.call_tool("alpha_secret_resources", {})
        embedded, link = direct.content
        assert embedded.resource.text == "text [redacted]"  # type: ignore[union-attr]
        assert "[redacted]" in str(embedded.resource.uri)  # type: ignore[union-attr]
        assert link.name == "link [redacted]"  # type: ignore[union-attr]
        assert link.description == "about [redacted]"  # type: ignore[union-attr]
        assert "[redacted]" in str(link.uri)  # type: ignore[union-attr]
        inline = await execute(client, "return await alpha.secret_resources()")
        stored = await execute(
            client, 'return {"value": await alpha.secret_resources(), "pad": "x" * 3000}'
        )
        path = Path(stored.data["path"])
        assert path.is_file()
        for sink in [direct.content, inline.content, path.read_text()]:
            assert secret not in str(sink) and "[redacted]" in str(sink)


async def test_a_secrets_list_passes_each_secret_under_its_own_name(tmp_path: Path) -> None:
    secret = "listed-secret-value"
    data = {"servers": {"alpha": stdio(secrets=["ONETOOL_FIXTURE_SECRET"])}}
    plain_secrets(tmp_path, ONETOOL_FIXTURE_SECRET=secret)
    async with connected(tmp_path, data) as (client, _, stderr):
        failed = await execute(client, "return await alpha.fail_secret()", raise_on_error=False)
        status = await client.call_tool("onetool_get_status", {"detail": "full"})
    text = str(failed.content)
    assert failed.is_error and "[redacted]" in text and "no-secret" not in text, "it arrived"
    for sink in [text, str(status), stderr.read_text()]:
        assert secret not in sink
