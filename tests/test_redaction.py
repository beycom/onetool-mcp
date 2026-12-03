"""Masks cover credentials only; logs stay valid JSON whatever the config holds."""

import json
from pathlib import Path

from test_gateway import connected, execute, stdio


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
    process_env = {"ENV_SECRET": "owned-environment-secret", "SHORT_VALUE": "ab"}
    async with connected(tmp_path, data, env=process_env) as (client, _, stderr):
        assert (await execute(client, "return await alpha.add(a=1, b=10)")).data == {"value": 11}
        failed = await execute(client, "return await alpha.fail_secret()", raise_on_error=False)
        assert failed.is_error and "[redacted]" in str(failed.content)
        broken = await execute(client, "x = 1\nreturn 1 / 0", raise_on_error=False)
        assert "line 2" in str(broken.content) and "[redacted]" not in str(broken.content)
        status = await client.call_tool("onetool_status", {})
    lines = log.read_text().splitlines()
    assert lines and all(json.loads(line) for line in lines)
    assert not any("[redacted]" in json.loads(line)["timestamp"] for line in lines)
    for sink in [log.read_text(), stderr.read_text(), str(status), str(failed.content)]:
        assert "owned-environment-secret" not in sink
