"""The public ot skill: valid frontmatter, a current reference, and steps that run as written."""

import json
import re
from pathlib import Path

import yaml
from test_gateway import connected, stdio

SKILL = Path(__file__).parent.parent / "skills/ot/SKILL.md"


def test_frontmatter_follows_agent_skills_rules() -> None:
    text = SKILL.read_text()
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match
    meta = yaml.safe_load(match.group(1))
    assert set(meta) == {"name", "description"}
    assert meta["name"] == SKILL.parent.name and re.fullmatch(r"[a-z0-9-]{1,64}", meta["name"])
    assert 0 < len(meta["description"]) <= 1024
    assert len(text.splitlines()) < 150
    # Links are absolute, or point at a file bundled with the skill, so they work once installed.
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if not target.startswith("https://"):
            name, _, anchor = target.partition("#")
            bundled = SKILL.parent / name
            assert bundled.is_file(), target
            headings = re.findall(r"^#+ (.+)$", bundled.read_text(), re.M)
            assert anchor in {h.lower().replace(" ", "-") for h in headings}, target


def test_reference_is_generated_from_the_code() -> None:
    """skills/ot/reference.md is written by scripts/skill_reference.py; run just skill-reference."""
    import subprocess
    import sys

    script = SKILL.parents[2] / "scripts/skill_reference.py"
    checked = subprocess.run([sys.executable, str(script), "--check"], capture_output=True)
    assert checked.returncode == 0, checked.stderr.decode()


async def test_operational_workflow_and_diagnosis_from_status_alone(tmp_path: Path) -> None:
    steps = [json.loads(code) for code in re.findall(r"```json\n(.*?)```", SKILL.read_text(), re.S)]
    actions = [
        step["arguments"].get("action") for step in steps if step["tool"] == "onetool_servers"
    ]
    assert actions == ["disable", "enable", "restart"]
    servers = {
        "alpha": stdio(),
        "beta": stdio(),
        "broken": {"transport": "stdio", "command": "/does-not-exist-onetool-skill"},
    }
    async with connected(tmp_path, {"servers": servers}) as (client, _, _):
        await client.call_tool("execute", {"code": "return await beta.add(a=1, b=1)"})
        states = []
        for step in steps:
            result = await client.call_tool(step["tool"], step["arguments"])
            assert not result.is_error, step
            if step["tool"] == "onetool_servers":
                states.append(result.data["state"])
        assert states[0] == "disabled" and states[1:] == ["ready", "ready"]
        await client.call_tool("execute", {"code": "return 1"})
        broken = await client.call_tool(
            "execute", {"code": "return await broken.anything()"}, raise_on_error=False
        )
        assert broken.is_error
        status = (await client.call_tool("onetool_status", {})).data
    server = status["servers"]["broken"]
    assert server["state"] == "error" and server["failure"]["category"] == "unavailable"
    assert "enable" in server["failure"]["next_action"]


def test_eval_cases_and_their_checks_stay_in_step(tmp_path: Path) -> None:
    """Every case in tests/skill_eval has the files `just skill-eval` reads and one check each."""
    import importlib.util
    import sys

    folder = SKILL.parents[2] / "tests/skill_eval"
    spec = importlib.util.spec_from_file_location("skill_eval_run", folder / "run.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    cases = sorted(path for path in (folder / "cases").iterdir() if path.is_dir())
    assert len(cases) >= 6
    for case in cases:
        assert yaml.safe_load((case / "case.yaml").read_text())["name"] == case.name
        assert module.body(case / "prompt.md")
        checks = module.grade(case.name, "", [], [], [], [], 0, tmp_path)
        assert len(checks) == len(module.assertions(case.name)), case.name
