"""Helper files loaded into a Python session with helpers.load, through a real client."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from test_gateway import MODE, config_yaml, execute, local, plain_secrets, stdio

WEB = '''"""Web helpers."""
import re

WORD = re.compile(r"\\w+")


async def plus(n, m=1):
    """Add with alpha.add."""
    return (await alpha.add(a=n, b=m))["value"]


def words(text):
    return WORD.findall(text)
'''

WORDS = '''async def fail():
    """Fail inside a helper."""
    return 1 / 0
'''


def folder(tmp_path: Path) -> Path:
    helpers = tmp_path / "helpers"
    helpers.mkdir(parents=True, exist_ok=True)
    (helpers / "web.py").write_text(WEB)
    (helpers / "words.py").write_text(WORDS)
    return helpers


async def test_helpers_list_load_and_keep(tmp_path: Path) -> None:
    folder(tmp_path)
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):

        async def value(code: str) -> Any:
            result = await execute(client, code)
            assert not result.is_error, result.content
            return json.loads(result.content[-1].text)

        listed = await value("return helpers.list()")
        assert listed["web"] == [
            {"call": "plus(n, m=1)", "description": "Add with alpha.add."},
            {"call": "words(text)"},
        ]
        assert set(await value('return helpers.list("w*")')) == {"web", "words"}
        assert set(await value('return helpers.list("web")')) == {"web"}
        # Loaded before the code runs, so a bare call to its async def works in the same run.
        loaded = await value('loaded = helpers.load("web")\nreturn [loaded, plus(2), words("a b")]')
        assert loaded == [{"web": listed["web"]}, 3, ["a", "b"]]
        # Kept for later runs of the session, still without await.
        assert await value("return plus(5, 5)") == 10
        # "*" loads both in name order; an error inside a helper names its file.
        failed = await execute(client, 'helpers.load("*")\nreturn fail()', raise_on_error=False)
        text = failed.content[0].text
        assert failed.is_error and 'File "helpers/words.py", line 3, in fail' in text, text
        # A later run calling the helper still names its file.
        again = await execute(client, "return fail()", raise_on_error=False)
        assert 'File "helpers/words.py"' in again.content[0].text


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            'helpers.load("nope")',
            "No helper matches 'nope'; the helpers are: broken, calls, web, words",
        ),
        ('helpers.load("../web")', "file name without .py"),
        ('name = "web"\nhelpers.load(name)', "one literal pattern"),
        ('async def f():\n    helpers.load("web")\nreturn 1', "outside any function"),
        ('helpers.load("calls")', "helpers/calls.py line 2: a helper file defines functions"),
        ('helpers.load("broken")', "helpers/broken.py line 1:"),
    ],
)
async def test_refused_loads_run_nothing(tmp_path: Path, code: str, message: str) -> None:
    helpers = folder(tmp_path)
    (helpers / "calls.py").write_text("import re\nX = alpha.add(a=1, b=2)\n")
    (helpers / "broken.py").write_text("def (:\n")
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        await execute(client, "marker = 1")
        result = await execute(client, f"marker = 2\n{code}", raise_on_error=False)
        text = result.content[0].text
        assert result.is_error and message in text and "othing was run" in text, text
        # Nothing ran: neither the code nor any helper file.
        assert (await execute(client, "return marker")).content[-1].text == "1"
        unbound = await execute(client, "return plus(1)", raise_on_error=False)
        assert unbound.is_error and "'plus' is not defined" in unbound.content[0].text


def test_a_load_without_a_session_works_for_that_run(tmp_path: Path) -> None:
    folder(tmp_path)
    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {"alpha": stdio()}}))
    command = [sys.executable, "-m", "onetool", "execute", "--config", str(config), "-c"]
    loaded = subprocess.run(
        [*command, 'helpers.load("web")\nreturn plus(1)'], capture_output=True, text=True
    )
    assert loaded.returncode == 0 and loaded.stdout.strip() == "2", loaded.stderr


async def test_a_run_without_a_load_reads_no_helper(tmp_path: Path) -> None:
    helpers = folder(tmp_path)
    lines = [f"def f{n}(x):\n    return x + {n}\n" for n in range(100)]
    (helpers / "big.py").write_text("\n".join(lines))
    assert len((helpers / "big.py").read_text().splitlines()) >= 200
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        (helpers / "web.py").write_text("def (:\n")  # Unread unless loaded.
        assert (await execute(client, "return 1")).content[-1].text == "1"
        loaded = await execute(client, 'helpers.load("big")\nreturn f99(1)')
        assert loaded.content[-1].text == "100"


async def test_the_instructions_name_each_helper_function(tmp_path: Path) -> None:
    helpers = folder(tmp_path)
    (helpers / "broken.py").write_text("def (:\n")  # Left out; the gateway still starts.
    (helpers / "own.py").write_text("def _inner():\n    pass\n\n\ndef shown(x):\n    pass\n")
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, _, _):
        text = client.instructions or ""
    assert 'helpers.load("<file>") at the top of execute code' in text
    # Helpers are awaited like tools: "without await" holds only in code that awaits nothing.
    assert "await each call, like a tool" in text and "without await" not in text
    assert "- web: plus(n, m=1): Add with alpha.add.\n- web: words(text)\n" in text
    assert "- words: fail(): Fail inside a helper." in text and "- own: shown(x)" in text
    assert "broken" not in text and "_inner" not in text


async def test_owner_instructions_get_the_helpers_bounded(tmp_path: Path) -> None:
    helpers = folder(tmp_path)
    many = [f'def task_{n:03}(item):\n    """Do task {n}."""\n' for n in range(100)]
    (helpers / "many.py").write_text("\n".join(many))
    plain_secrets(tmp_path, LLM_KEY="sk-owned-helper-key-0123")
    llm = {"type": "anthropic", "model": "claude-haiku-5-5", "api_key": "${LLM_KEY}"}
    data = {"servers": {}, "instructions": "Owner guidance.", "llm": llm}
    async with local(tmp_path, data) as (client, _, _):
        text = client.instructions or ""
    assert text.startswith("Owner guidance.")
    section = text[text.index("Helper functions") :]
    assert len(section) <= 1550 and section.endswith(" more: helpers.list()")
    assert "- many: task_000(item): Do task 0." in section
    # A configured model adds no line: only the helpers' functions are named.
    assert "llm" not in section and "ot_util" not in text and "sk-owned" not in text


async def test_a_reload_lists_a_new_helper_to_the_next_session(tmp_path: Path) -> None:
    from onetool.config import load_for_serve
    from onetool.gateway import build_gateway

    config = tmp_path / "onetool.yaml"
    config.write_text(config_yaml({"servers": {}}))
    with build_gateway(load_for_serve(config)) as gateway:
        async with Client(gateway.server, mode=MODE) as client:
            assert "Helper functions" not in (client.instructions or "")
            folder(tmp_path)
            await client.call_tool("onetool_reload", {})
        async with Client(gateway.server, mode=MODE) as client:
            assert "- web: plus(n, m=1)" in (client.instructions or "")
