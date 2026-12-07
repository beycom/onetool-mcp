"""Executable documentation examples and local links."""

import json
import os
import re
import shutil
import sys
from pathlib import Path

import yaml
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from test_gateway import MODE, connected, execute, stdio

from onetool.config import load_config

ROOT = Path(__file__).parent.parent


def documents() -> list[Path]:
    paths = [
        ROOT / "README.md",
        ROOT / "CHANGELOG.md",
        *sorted((ROOT / "docs").rglob("*.md")),
        *sorted((ROOT / "dev-guides").rglob("*.md")),
    ]
    return [*paths, ROOT / "skills/ot/SKILL.md"]


async def test_python_and_native_request_examples(tmp_path: Path) -> None:
    count = 0
    # A helper file a page shows, as `helpers/<name>.py`: followed by its code, is saved for
    # the page's helpers.load example.
    (tmp_path / "helpers").mkdir()
    for path in documents():
        for name, code in re.findall(
            r"`helpers/(\w+)\.py`:\n\n```python\n(.*?)```", path.read_text(), re.S
        ):
            (tmp_path / "helpers" / f"{name}.py").write_text(code)
    async with connected(tmp_path, {"servers": {"alpha": stdio(), "beta": stdio()}}) as (
        client,
        _,
        _,
    ):
        for path in documents():
            for language, code in re.findall(r"```(python|json)\n(.*?)```", path.read_text(), re.S):
                if language == "python":
                    result = await execute(client, code)
                else:
                    request = json.loads(code)
                    result = await client.call_tool(request["tool"], request["arguments"])
                assert not result.is_error, (path, result)
                count += 1
    assert count >= 10


def test_yaml_examples_and_links(tmp_path: Path) -> None:
    # The values the examples name, from a secrets file: ${NAME} never reads the environment.
    names = [
        "ATLASSIAN_EMAIL",
        "ATLASSIAN_TOKEN",
        "GITHUB_WORK_TOKEN",
        "GITHUB_HOME_TOKEN",
        "BRAVE_API_KEY",
        "ANTHROPIC_API_KEY",
    ]
    values = {"FIXTURE_TOKEN": "owned-doc-secret", "GITHUB_TOKEN": "owned-doc-value"}
    secrets = tmp_path / "doc-secrets.yaml"
    secrets.write_text(yaml.safe_dump({**values, **dict.fromkeys(names, "owned-doc-value")}))
    examples = list((ROOT / "examples").glob("*.yaml"))
    for example in examples:
        shutil.copyfile(example, tmp_path / example.name)
    for example in examples:
        if example.name != "prompts.yaml":  # prompts.yaml is only ever included.
            load_config(tmp_path / example.name, secrets_path=secrets)
    for path in documents():
        text = path.read_text()
        for number, snippet in enumerate(re.findall(r"```yaml\n(.*?)```", text, re.S)):
            candidate = tmp_path / f"{path.stem}-{number}.yaml"
            candidate.write_text(snippet)
            load_config(candidate, secrets_path=secrets)
        base = ROOT if "planning" in path.parts else path.parent
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
            if target.startswith(("https://", "http://", "#")):
                continue
            relative, _, anchor = target.partition("#")
            destination = base / relative
            private = Path(os.path.abspath(destination)).is_relative_to(ROOT / "planning")
            if private and not (ROOT / "planning").exists():
                continue
            assert destination.is_file(), (path, target)
            if anchor:
                headings = re.findall(r"^#+ (.+)$", destination.read_text(), re.M)
                anchors = {
                    re.sub(r"[^a-z0-9 -]", "", item.lower()).replace(" ", "-") for item in headings
                }
                assert anchor in anchors, (path, target)


async def test_documented_fixture_config_runs(tmp_path: Path) -> None:
    """composed.yaml includes fixtures.yaml, so serving it serves both documented files."""
    # Run copies, so the usage counts the gateway keeps beside its config stay out of the
    # checkout. Only the fixtures' working folder is pinned to the checkout.
    for example in ("fixtures.yaml", "composed.yaml"):
        text = (ROOT / "examples" / example).read_text()
        (tmp_path / example).write_text(text.replace("cwd: ..", f"cwd: {ROOT}"))
    config = tmp_path / "composed.yaml"
    # Pinned private, as every test config is: no background gateway.
    config.write_text(config.read_text() + "shared:\n  enabled: false\n")
    env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    transport = StdioTransport(
        sys.executable, ["-m", "onetool", "serve", "--config", str(config)], env=env
    )
    try:
        async with Client(transport, mode=MODE) as client:
            assert (
                await execute(client, 'return await call_tool("alpha_add", {"a":2,"b":3})')
            ).data == {"value": 5}
    finally:
        await transport.close()
