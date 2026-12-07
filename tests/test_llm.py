"""ot.llm against a local fake provider, through a real MCP client; config rules in plain tests."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from llm_fake import THOUGHT, Fake, fake_llm
from test_gateway import execute, local, plain_secrets

from onetool.config import ConfigError, load_config
from onetool.llm import CACHE_KEPT, CACHE_SECONDS, SYSTEM_PROMPT, Llm, digest

KEY = "sk-owned-llm-key-0123456789"
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "integer"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def llm(fake: Fake, kind: str = "openai", **overrides: Any) -> dict[str, Any]:
    models = {"openai": "gpt-5-mini", "anthropic": "claude-sonnet-5-5", "openrouter": "openai/x"}
    return {
        "type": kind,
        "model": models[kind],
        "api_key": "${LLM_KEY}",
        "base_url": fake.url(kind),
        **overrides,
    }


def config(fake: Fake, kind: str = "openai", **overrides: Any) -> dict[str, Any]:
    return {"servers": {}, "llm": llm(fake, kind, **overrides)}


async def answer(client: Any, code: str) -> Any:
    result = await execute(client, code)
    assert not result.is_error, result.content
    text = result.content[-1].text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def failure(client: Any, code: str) -> str:
    result = await execute(client, code, raise_on_error=False)
    assert result.is_error, result.content
    return str(result.content[0].text)


@pytest.mark.parametrize("kind", ["openai", "anthropic", "openrouter"])
async def test_each_provider_request_and_reply(tmp_path: Path, kind: str) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        async with local(tmp_path, config(fake, kind, thinking="low")) as (client, _, _):
            text = await answer(client, 'return ot.llm("Summarize", data={"rows": [1, 2]})')
            assert text == "fake answer" and THOUGHT not in json.dumps(text)
            fake.reply = '{"answer": 42}'
            assert await answer(client, f'return ot.llm("Answer", schema={SCHEMA!r})') == {
                "answer": 42
            }
            fake.reply = "not json " + "x" * 400
            refused = await failure(client, f'return ot.llm("Answer", schema={SCHEMA!r})')
            assert "does not parse as JSON" in refused and "x" * 280 in refused
            assert "x" * 400 not in refused
    first, structured = fake.requests[0], fake.requests[1]
    body, headers = first["body"], {k.lower(): v for k, v in first["headers"].items()}
    assert "temperature" not in body and headers["authorization"] == f"Bearer {KEY}"
    if kind == "anthropic":
        assert first["path"] == "/v1/messages"
        assert body["system"] == SYSTEM_PROMPT or body["system"][0]["text"] == SYSTEM_PROMPT
        assert body["max_tokens"] == 4096 and body["output_config"]["effort"] == "low"
        assert structured["body"]["output_config"]["format"]["schema"] == SCHEMA
        user = body["messages"][0]["content"]
    else:
        assert first["path"] == "/v1/chat/completions"
        assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
        assert body["max_completion_tokens"] == 4096
        if kind == "openai":
            assert body["reasoning_effort"] == "low"
        else:
            assert body["reasoning"] == {"effort": "low"}
        sent = structured["body"]["response_format"]
        assert sent["type"] == "json_schema" and sent["json_schema"]["schema"] == SCHEMA
        user = body["messages"][1]["content"]
    # Data first, compact, then the instructions: a provider's prefix cache can hold the data.
    assert user == [
        {"type": "text", "text": 'Data:\n{"rows":[1,2]}'},
        {"type": "text", "text": "Instructions:\nSummarize"},
    ]
    assert body["model"] == llm(fake, kind)["model"]
    # A cache key only where OpenAI reads it: a short hash of the data, never the data.
    if kind == "openai":
        assert len(body["prompt_cache_key"]) == 16 and "rows" not in body["prompt_cache_key"]
    else:
        assert "prompt_cache_key" not in body


async def test_thinking_unset_sends_nothing_and_a_call_overrides(tmp_path: Path) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        async with local(tmp_path, config(fake)) as (client, _, _):
            await answer(client, 'return ot.llm("a")')
            await answer(client, 'return ot.llm("a", model="gpt-other", thinking="high")')
    plain, override = fake.requests[0]["body"], fake.requests[1]["body"]
    assert "reasoning_effort" not in plain and plain["messages"][1]["content"] == "a"
    assert override["model"] == "gpt-other" and override["reasoning_effort"] == "high"


async def test_failures_are_named_and_never_retried(tmp_path: Path) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        data = config(fake, timeout_seconds=1, max_input_chars=50)
        async with local(tmp_path, data) as (client, _, _):
            # OpenAI's 401 shows part of the key: none of the provider's text is passed on.
            fake.statuses, fake.error = [401], f"Incorrect API key provided: sk-own***{KEY[-4:]}"
            text = await failure(client, 'return ot.llm("a")')
            assert "ot.llm openai: the provider refused the API key (401)" in text
            assert "llm api_key secret" in text and KEY[-4:] not in text and "sk-own" not in text
            # Any other error loses the key and its last 8 characters.
            fake.statuses, fake.error = [500], f"echo {KEY} and ...{KEY[-8:]}"
            text = await failure(client, 'return ot.llm("a")')
            assert "openai ProviderError" in text and "echo *** and ...***" in text
            assert KEY[-8:] not in text
            fake.error = ""
            assert len(fake.requests) == 2  # One request each: no retry.
            fake.delay = 3
            start = time.monotonic()
            text = await failure(client, 'return ot.llm("a")')
            assert "timed out after llm.timeout_seconds (1 s)" in text
            assert time.monotonic() - start < 2.5
            fake.delay = 0
            sent = len(fake.requests)
            text = await failure(client, 'return ot.llm("a", data="x" * 60)')
            assert "61 characters, over llm.max_input_chars (50); nothing was sent" in text
            assert len(fake.requests) == sent
            for message in (text,):
                assert KEY not in message
    plain_secrets(tmp_path / "haiku", LLM_KEY=KEY)
    with fake_llm() as fake:
        haiku = config(fake, "anthropic", model="claude-haiku-4-5", max_output_tokens=100)
        async with local(tmp_path / "haiku", haiku) as (client, _, _):
            text = await failure(client, 'return ot.llm("a", thinking="low")')
            assert "UnsupportedParameterError" in text and not fake.requests


async def test_limits_and_concurrency(tmp_path: Path) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        async with local(tmp_path, config(fake, max_calls=10)) as (client, _, _):
            loop = "out = []\nfor n in range(11):\n    out.append(ot.llm('a'))\nreturn out"
            text = await failure(client, loop)
            assert "llm.max_calls (10) reached" in text and len(fake.requests) == 10
            fake.delay = 0.5
            gather = (
                "import asyncio\nreturn await asyncio.gather(ot.llm('a'), ot.llm('b'), ot.llm('c'))"
            )
            start = time.monotonic()
            assert await answer(client, gather) == ["fake answer"] * 3
            assert time.monotonic() - start < 1.3 and fake.most_active == 3
    plain_secrets(tmp_path / "budget", LLM_KEY=KEY)
    with fake_llm() as fake:
        data = {**config(fake), "execution": {"max_tool_calls": 2}}
        async with local(tmp_path / "budget", data) as (client, _, _):
            text = await failure(client, "ot.llm('a')\not.llm('b')\nreturn ot.llm('c')")
            assert "Tool call limit of 2 reached" in text and len(fake.requests) == 2


async def test_unconfigured_ot_llm_is_refused_and_unlisted(tmp_path: Path) -> None:
    async with local(tmp_path, {"servers": {}}) as (client, _, _):
        text = await failure(client, 'x = 1\nreturn ot.llm("a")')
        assert "ot.llm needs an llm section in the config: type, model and api_key" in text
        assert "nothing was run" in text
        listed = (await client.call_tool("help", {"query": "ot"})).data["functions"]
        assert "ot.llm" not in {item["name"] for item in listed}
        status = (await client.call_tool("onetool_get_status", {})).data
        assert "llm" not in status


async def test_configured_ot_llm_is_described_and_records_hold_no_content(
    tmp_path: Path,
) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    data_marker, prompt_marker = "DATA-MARKER-31", "PROMPT-MARKER-47"
    with fake_llm() as fake:
        fake.reply = "REPLY-MARKER-59"
        settings = {
            **config(fake, thinking="minimal"),
            "logging": {"level": "DEBUG", "file": "onetool.log"},
        }
        async with local(tmp_path, settings) as (client, _, _):
            listed = (await client.call_tool("help", {"query": "ot"})).data["functions"]
            assert "ot.llm" in {item["name"] for item in listed}
            described = await answer(client, 'return ot.describe_tool("ot.llm")')
            assert described["call"].startswith("await ot.llm(prompt, data=None, schema=None")
            await answer(client, f'return ot.llm("{prompt_marker}", data="{data_marker}")')
            status = (await client.call_tool("onetool_get_status", {})).data
            assert status["llm"] == {
                "type": "openai",
                "model": "gpt-5-mini",
                "thinking": "minimal",
                "base_url_host": "127.0.0.1",
            }
            usage = (await client.call_tool("execute", {"code": "return ot.get_usage()"})).content
    records = (tmp_path / "onetool.log").read_text()
    records += "".join(path.read_text() for path in tmp_path.rglob("usage/*.jsonl"))
    records += json.dumps(status)
    for secret in (KEY, data_marker, prompt_marker, "REPLY-MARKER-59"):
        assert secret not in records, secret
    assert json.loads(usage[-1].text)["llm"]["gpt-5-mini"] == {
        "calls": 1,
        "failures": 0,
        "input_tokens": 11,
        "output_tokens": 7,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }


LOOSE = {
    "type": "object",
    "properties": {
        "a": {"type": "integer"},
        "rows": {
            "type": "array",
            "items": {"type": "object", "properties": {"b": {"type": ["string", "null"]}}},
        },
        "pick": {"anyOf": [{"type": "object", "properties": {"c": {"type": "integer"}}}]},
        "some": {"type": "object", "properties": {"d": {}, "e": {}}, "required": ["d"]},
    },
}


@pytest.mark.parametrize("kind", ["openai", "openrouter"])
async def test_a_loose_schema_is_made_strict_for_openai_apis(tmp_path: Path, kind: str) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        fake.reply = '{"a": 1}'
        async with local(tmp_path, config(fake, kind)) as (client, _, _):
            await answer(client, f"s = {LOOSE!r}\nr = ot.llm('a', schema=s)\nreturn s")
    sent = fake.requests[0]["body"]["response_format"]["json_schema"]["schema"]
    assert sent["additionalProperties"] is False
    assert sent["required"] == ["a", "rows", "pick", "some"]
    row = sent["properties"]["rows"]["items"]
    assert row["additionalProperties"] is False and row["required"] == ["b"]
    pick = sent["properties"]["pick"]["anyOf"][0]
    assert pick["additionalProperties"] is False and pick["required"] == ["c"]
    # A required list the schema gives is left alone; the provider names what it lacks.
    assert sent["properties"]["some"]["required"] == ["d"]
    assert "additionalProperties" not in sent["properties"]["a"]


def cached(request: dict[str, Any]) -> bool:
    """Whether a request asked the provider to cache its data block."""
    user = request["body"]["messages"][-1]["content"]
    return isinstance(user, list) and "cache_control" in user[0]


@pytest.mark.parametrize(
    ("kind", "model", "caches"),
    [
        ("anthropic", "claude-sonnet-5-5", True),
        ("openrouter", "anthropic/claude-sonnet-5-5", True),
        ("openrouter", "openai/x", False),
        ("openai", "gpt-5-mini", False),
    ],
)
async def test_repeated_large_data_is_cached_for_anthropic_models(
    tmp_path: Path, kind: str, model: str, caches: bool
) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    big, small = "x" * 16_000, "y" * 15_999
    with fake_llm() as fake:
        fake.cached = (5, 3)
        async with local(tmp_path, config(fake, kind, model=model)) as (client, _, _):
            for data in (big, big, big, small, small):
                await answer(client, f'return ot.llm("a", data={data!r})')
            # Another session has not seen the data; a reset forgets it.
            again = f'return ot.llm("a", data={big!r})'
            other = await client.call_tool("execute", {"code": again, "session": "other"})
            assert not other.is_error
            await client.call_tool("execute", {"code": "x = 1", "reset": True})
            await answer(client, f'return ot.llm("a", data={big!r})')
            usage = json.loads((await execute(client, "return ot.get_usage()")).content[-1].text)
    marked = [cached(request) for request in fake.requests]
    assert marked == ([False, True, True, False, False, False, False] if caches else [False] * 7)
    if kind == "anthropic":
        assert fake.requests[1]["body"]["messages"][0]["content"][1] == {
            "type": "text",
            "text": "Instructions:\na",
        }
    tokens = usage["llm"][model]
    assert tokens["cache_read_tokens"] == 5 * 7
    assert tokens["cache_write_tokens"] == (3 * 7 if kind == "anthropic" else 0)


def test_the_cache_mark_needs_a_recent_sight_and_keeps_few() -> None:
    from onetool.config import LlmConfig

    settings = LlmConfig(type="anthropic", model="m", api_key="${K}")
    text = "z" * 16_000
    seen = {digest(text): time.monotonic() - CACHE_SECONDS - 1}
    first = Llm.content(settings, "m", seen, text, "a")
    assert isinstance(first, list) and "cache_control" not in first[0]
    assert "cache_control" in Llm.content(settings, "m", seen, text, "a")[0]
    for n in range(40):
        Llm.content(settings, "m", seen, f"{n}" * 16_000, "a")
    assert len(seen) == CACHE_KEPT


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


async def test_one_held_client_for_200_calls_replaced_on_reload(tmp_path: Path) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    with fake_llm() as fake:
        async with local(tmp_path, config(fake, max_calls=100)) as (client, _, _):
            await answer(client, 'return ot.llm("a")')
            before = open_files()
            loop = "for n in range(100):\n    ot.llm('a')\nreturn n"
            for _ in range(2):
                await answer(client, loop)
            assert open_files() - before <= 2 and fake.connections == 1
            assert len(fake.requests) == 201
            await client.call_tool("onetool_reload", {})
            await answer(client, 'return ot.llm("a")')
            assert fake.connections == 2  # A new client after the reload.


WARM = """
import asyncio, sys, time
from test_gateway import local

async def main():
    data = {"servers": {}} if sys.argv[2] == "off" else {
        "servers": {}, "llm": {"type": "openai", "model": "m", "api_key": "${LLM_KEY}"}}
    async with local(__import__("pathlib").Path(sys.argv[1]), data):
        deadline = time.monotonic() + float(sys.argv[3])
        while "any_llm" not in sys.modules and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        print("any_llm" in sys.modules)

asyncio.run(main())
"""


@pytest.mark.parametrize(("setting", "imported"), [("on", "True"), ("off", "False")])
def test_a_configured_gateway_imports_any_llm_before_the_first_call(
    tmp_path: Path, setting: str, imported: str
) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    tests = Path(__file__).parent
    wait = "10" if setting == "on" else "1"  # Off: long enough that an import would show.
    ran = subprocess.run(
        [sys.executable, "-c", WARM, str(tmp_path), setting, wait],
        capture_output=True,
        text=True,
        cwd=tests,
        env={**os.environ, "PYTHONPATH": str(tests)},
        timeout=60,
    )
    assert ran.stdout.strip() == imported, ran.stderr[-2000:]


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"api_key": "sk-literal"}, "write a ${NAME} reference to the secrets file"),
        ({"temperature": 0.1}, "temperature"),
        ({"type": "gemini"}, "'openai', 'anthropic' or 'openrouter'"),
        ({"thinking": "huge"}, "'none', 'minimal', 'low', 'medium', 'high', 'xhigh' or 'max'"),
        ({"max_calls": 0}, "max_calls"),
        ({"base_url": "ftp://x"}, "http:// or https://"),
        ({"api_key": "${UNSET_LLM_KEY}"}, "variable is not set: UNSET_LLM_KEY"),
    ],
)
def test_llm_config_is_validated(tmp_path: Path, entry: dict[str, Any], message: str) -> None:
    section = {"type": "openai", "model": "m", "api_key": "${LLM_KEY}", **entry}
    path = tmp_path / "onetool.yaml"
    path.write_text(yaml.safe_dump({"version": 4, "servers": {}, "llm": section}))
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(yaml.safe_dump({"LLM_KEY": KEY}))
    with pytest.raises(ConfigError) as raised:
        load_config(path, secrets_path=secrets)
    assert message in str(raised.value) and KEY not in str(raised.value)


def test_a_valid_llm_section_loads_without_a_request(tmp_path: Path) -> None:
    path = tmp_path / "onetool.yaml"
    section = {"type": "anthropic", "model": "m", "api_key": "${LLM_KEY}"}
    section["base_url"] = "http://127.0.0.1:9"  # Nothing listens; loading never connects.
    path.write_text(yaml.safe_dump({"version": 4, "servers": {}, "llm": section}))
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(yaml.safe_dump({"LLM_KEY": KEY}))
    loaded = load_config(path, secrets_path=secrets)
    assert loaded.model.llm is not None and loaded.model.llm.max_calls == 10
    assert KEY in loaded.secret_values


async def test_the_example_helper_file_extracts_classifies_and_ranks(tmp_path: Path) -> None:
    plain_secrets(tmp_path, LLM_KEY=KEY)
    (tmp_path / "helpers").mkdir()
    example = Path(__file__).parent.parent / "examples/helpers/llm_tasks.py"
    (tmp_path / "helpers/llm_tasks.py").write_text(example.read_text())
    with fake_llm() as fake:
        async with local(tmp_path, config(fake)) as (client, _, _):
            await answer(client, 'helpers.load("llm_tasks")\nreturn 1')
            fake.reply = '{"name": "Ada", "city": null}'
            found = await answer(client, 'return extract("Ada wrote it", ["name", "city"])')
            assert found == {"name": "Ada", "city": None}
            fake.reply = '{"labels": ["bug", "docs"]}'
            labels = await answer(client, 'return classify(["crash", "typo"], ["bug", "docs"])')
            assert labels == ["bug", "docs"]
            fake.reply = '{"order": [2, 0, 9]}'
            assert await answer(client, 'return rank(["a", "b", "c"], "best", top=2)') == [
                "c",
                "a",
            ]
    # One request each, with its schema; the numbered items are compact JSON.
    assert len(fake.requests) == 3
    assert all("response_format" in request["body"] for request in fake.requests)
    ranked = fake.requests[2]["body"]["messages"][1]["content"][0]["text"]
    assert ranked.startswith('Data:\n[{"index":0,"item":"a"}')


async def test_the_recipe_in_the_docs_runs(tmp_path: Path) -> None:
    """The `py` recipe in python.md, against a GitHub stand-in and the fake model."""
    page = (Path(__file__).parent.parent / "docs/learn/python.md").read_text()
    section = page.split("### Recipe: sources first, one model call")[1]
    code = re.search(r"```py\n(.*?)```", section, re.S)
    assert code is not None
    plain_secrets(tmp_path, LLM_KEY=KEY)
    stub = Path(__file__).parent / "fixtures/github_issues.py"
    github = {"command": sys.executable, "args": [str(stub)]}
    with fake_llm() as fake:
        labels = ["bug", "feature", "bug", "question", "bug", "feature"]
        fake.reply = json.dumps({"labels": labels, "urgent": [4, 0, 2, 1]})
        data = {**config(fake), "servers": {"github": github}}
        async with local(tmp_path, data) as (client, _, _):
            found = await answer(client, code[1])
    assert found["counts"] == {
        "astral-sh/uv": {"bug": 1, "feature": 1, "question": 0},
        "pydantic/pydantic": {"bug": 1, "feature": 0, "question": 1},
        "encode/httpx": {"bug": 1, "feature": 1, "question": 0},
    }
    assert found["urgent"][0] == {
        "repo": "encode/httpx",
        "number": 1,
        "title": "httpx issue 1",
        "url": "https://github.com/encode/httpx/issues/1",
    }
    # Positions 4, 0 and 2; the fourth is cut by the return's [:3].
    assert [issue["repo"] for issue in found["urgent"]] == [
        "encode/httpx",
        "astral-sh/uv",
        "pydantic/pydantic",
    ]
    assert len(fake.requests) == 1  # One model call for every issue.
