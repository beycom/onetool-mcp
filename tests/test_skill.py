"""The public ot skill: valid frontmatter, a current reference and eval cases in step.

test_docs runs its steps as written."""

import re
from pathlib import Path

import yaml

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
    """skills/ot/reference.md is written by scripts/skill_reference.py; run just skill-build."""
    import subprocess
    import sys

    script = SKILL.parents[2] / "scripts/skill_reference.py"
    checked = subprocess.run([sys.executable, str(script), "--check"], capture_output=True)
    assert checked.returncode == 0, checked.stderr.decode()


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
    # Typed code counts as unchanged with the prefix, a fence or backticks around it only.
    assert module.typed("__ot x = 1\nreturn x", "```python\nx = 1\nreturn x\n```")
    assert module.typed("__ot `return 1`", "return 1")
    assert not module.typed("__ot return alpha.add(a=1)", "return await alpha.add(a=1)")
