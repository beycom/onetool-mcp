"""Usage counts, stumbles and suggestions, through a real client against the fixtures."""

import asyncio
import json
import re
import subprocess
import sys
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from support import (
    config_yaml,
    connected,
    execute,
    free_port,
    local,
    runtime_of,
    stdio,
)

from onetool import usage
from onetool.config import UsageConfig, load_config
from onetool.diagnostics import Identity

SECRET = "usage-secret-value-0123"


def usage_text(directory: Path) -> str:
    """Every day file's lines, oldest day first."""
    days = sorted((runtime_of(directory) / "usage").glob("usage-*.jsonl"))
    return "".join(day.read_text() for day in days)


def day_file(directory: Path, day: date) -> Path:
    return runtime_of(directory) / "usage" / f"usage-{day.isoformat()}.jsonl"


def record(day: date, tool: str = "alpha_add") -> str:
    moment = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)
    return (
        json.dumps(
            {"time": moment.timestamp(), "type": "call", "server": "alpha", "tool": tool}
            | {"original": "add", "outcome": "success", "path": "python"}
        )
        + "\n"
    )


def stub(directory: Path, **stats: object) -> usage.Usage:
    """Usage on its own, for the disk rules; real-client tests cover the reports."""
    model = SimpleNamespace(usage=UsageConfig.model_validate(stats))
    gateway = SimpleNamespace(
        config=SimpleNamespace(
            path=directory / "config with spaces.yaml",
            runtime=runtime_of(directory),
            model=model,
            server_sources={},
        ),
        identity=Identity(),
        call_path=ContextVar("call_path", default="direct"),
        listing=SimpleNamespace(snapshot=dict),
        server_of=lambda name: None,
        backends={},
    )
    return usage.Usage(gateway)  # type: ignore[arg-type]


async def test_counts_split_by_path_and_survive_a_restart(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    data = {"servers": {"alpha": stdio(events, mode="proxy", proxy_tools=["add"])}}
    async with connected(tmp_path, data) as (client, _, _):
        await execute(client, "return [await alpha.add(a=1, b=2), await alpha.add(a=2, b=2)]")
        assert (await execute(client, "return await alpha.fail()", raise_on_error=False)).is_error
        await client.call_tool("alpha_add", {"a": 1, "b": 1})
        await execute(client, f'return await alpha.echo(value="{SECRET}")')
        stumble = await execute(client, "return await alpha_add(a=1, b=2)", raise_on_error=False)
        assert stumble.is_error
    text = usage_text(tmp_path)
    assert SECRET not in text and '"a": 1' not in text
    code_only = {"servers": {"alpha": stdio(events)}}
    handshakes = events.read_text().count("handshake")
    async with connected(tmp_path, code_only) as (client, _, _):
        stats = json.loads((await execute(client, "return await ot.get_usage()")).content[0].text)
        status = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["usage"]
    assert events.read_text().count("handshake") == handshakes, "reading counts connects nothing"
    add, fail = stats["tools"]["alpha_add"], stats["tools"]["alpha_fail"]
    assert (add["calls"], add["failures"], add["python"], add["direct"]) == (3, 0, 2, 1)
    assert (fail["calls"], fail["failures"]) == (1, 1) and "last_used" in fail
    assert stats["stumbles"] == {"bare_name": 1}
    assert status["tools"]["alpha_add"]["calls"] == 3


async def test_suggestions_name_the_tool_file_and_lines(tmp_path: Path) -> None:
    data = {
        "servers": {
            "alpha": stdio(),
            "beta": stdio(mode="proxy", proxy_tools=["add", "echo"]),
        }
    }
    async with connected(tmp_path, data) as (client, config, _):
        await execute(client, "for i in range(20):\n    await alpha.add(a=i, b=1)")
        await client.call_tool("beta_add", {"a": 1, "b": 1})
        before = config.read_text()
        suggestions = (await client.call_tool("onetool_get_status", {"detail": "full"})).data[
            "usage"
        ]["suggestions"]
        assert config.read_text() == before, "asking for suggestions changes nothing"
        by_server = {item["server"]: item for item in suggestions}
        assert len(by_server) == len(suggestions), "one suggestion per server"
        proxy = by_server["alpha"]
        assert proxy["tools"] == ["alpha_add"] and proxy["counts"] == {"alpha_add": 20}
        assert proxy["file"] == str(config)
        assert proxy["yaml"] == 'servers:\n  alpha:\n    proxy_tools: ["add"]'
        unlist = by_server["beta"]
        assert "beta_echo" in unlist["tools"] and "beta_add" not in unlist["tools"]
        assert unlist["yaml"] == 'servers:\n  beta:\n    proxy_tools: ["add"]'
        # A report for one tool still suggests from every record.
        one = await execute(client, 'return await ot.get_usage(tool="beta.add")')
        assert '"alpha"' in one.content[0].text
        # Apply the first suggestion from outside OneTool, then reload.
        edited = yaml.safe_load(config.read_text())
        edited["servers"]["alpha"].update(yaml.safe_load(proxy["yaml"])["servers"]["alpha"])
        config.write_text(yaml.safe_dump(edited))
        reload = await client.call_tool("onetool_reload", {})
        assert reload.data["client_reconnect_required"] is True
        assert "alpha_add" in {tool.name for tool in await client.list_tools()}


async def test_stats_settings_apply_on_reload(tmp_path: Path) -> None:
    today = datetime.now(UTC).date()
    old = day_file(tmp_path, today - timedelta(days=3))
    old.parent.mkdir(parents=True)
    old.write_text(record(today - timedelta(days=3)))
    async with local(tmp_path, {"servers": {"alpha": stdio()}}) as (client, config, _):
        await execute(client, "return await alpha.add(a=1, b=1)")
        section = (await client.call_tool("onetool_get_status", {"detail": "full"})).data["usage"]
        assert (section["retention_days"], section["calls"], len(section["files"])) == (7, 2, 2)
        assert section["since"].startswith((today - timedelta(days=3)).isoformat())
        month = await execute(
            client, 'return await ot.get_usage(period="month")', raise_on_error=False
        )
        assert month.is_error and "day, week, all" in str(month.content)

        async def reload(**stats: object) -> None:
            edited = yaml.safe_load(config.read_text())
            config.write_text(yaml.safe_dump({**edited, "usage": stats}))
            assert not (await client.call_tool("onetool_reload", {})).is_error

        await reload(retention_days=2)
        assert not old.exists(), "a lower retention applies on reload"
        await reload(enabled=False)
        lines = usage_text(tmp_path)
        assert (await client.call_tool("onetool_get_status", {"detail": "full"})).data["usage"] == {
            "enabled": False
        }
        off = await execute(client, "return await ot.get_usage()", raise_on_error=False)
        assert off.is_error and "usage.enabled" in str(off.content)
        await execute(client, "return await alpha.add(a=1, b=1)")
        assert usage_text(tmp_path) == lines, "recording off writes nothing and deletes nothing"


def test_records_go_to_each_utc_day_and_old_days_are_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = stub(tmp_path)
    midnight = datetime(2026, 12, 3, tzinfo=UTC).timestamp()
    folder = runtime_of(tmp_path) / "usage"
    folder.mkdir(parents=True)
    for back in (6, 7, 30):
        day_file(tmp_path, date(2026, 12, 2) - timedelta(days=back)).write_text(
            record(date(2026, 11, 1))
        )
    others = [folder / "notes.txt", folder / "usage.jsonl", folder / "usage-2020-13-40.jsonl"]
    for other in others:
        other.write_text("kept")

    def names() -> list[str]:
        return sorted(path.name[6:16] for path in folder.glob("usage-2026-*.jsonl"))

    monkeypatch.setattr(usage.time, "time", lambda: midnight - 1)
    counts.call("alpha", "add", "add", "success", None, 0.1)
    assert names() == ["2026-11-26", "2026-12-02"], "7 days counting 2026-12-02"
    monkeypatch.setattr(usage.time, "time", lambda: midnight + 1)
    counts.call("alpha", "add", "add", "success", None, 0.1)
    assert names() == ["2026-12-02", "2026-12-03"], "the first record of a day deletes"
    assert all(other.exists() for other in others), "other names are never touched"
    report = asyncio.run(counts.read())
    assert report["tools"]["alpha_add"]["calls"] == 2, "both sides of midnight count"
    assert report["since"] == "2026-12-02T00:00:00+00:00"
    assert report["files"] == [str(day_file(tmp_path, date(2026, 12, d))) for d in (2, 3)]


def test_a_day_report_opens_two_files_and_finished_days_are_parsed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = stub(tmp_path)
    today = datetime.now(UTC).date()
    for back in range(1, 5):
        path = day_file(tmp_path, today - timedelta(days=back))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(record(today - timedelta(days=back)) * 2)
    opened: list[str] = []
    real = Path.open

    def spy(self: Path, *args: object, **kwargs: object) -> object:
        opened.append(self.name)
        return real(self, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(Path, "open", spy)
    first = asyncio.run(counts.read())
    second = asyncio.run(counts.read())
    assert first["calls"] == second["calls"] == 8
    finished = [name for name in opened if name != f"usage-{today.isoformat()}.jsonl"]
    assert len(finished) == 4, "each finished day parsed once across two reads"
    opened.clear()
    day = asyncio.run(counts.read("day"))
    assert len(day["files"]) <= 2 and len(opened) <= 2, opened
    opened.clear()
    changed = day_file(tmp_path, today - timedelta(days=2))
    with real(changed, "a") as stream:
        stream.write(record(today - timedelta(days=2)))
    assert asyncio.run(counts.read())["calls"] == 9
    assert opened.count(changed.name) == 1, "a changed finished day is parsed again"
    with pytest.raises(ValueError, match="day, week, all"):
        asyncio.run(counts.read("month"))


def test_recording_off_writes_nothing(tmp_path: Path) -> None:
    counts = stub(tmp_path, enabled=False)
    counts.call("alpha", "add", "add", "success", None, 0.1)
    counts.stumble("bare_name", "alpha_add")
    assert not (tmp_path / "runtime").exists() and counts.warning is None


def test_a_gateway_that_cannot_start_says_why(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    config.write_text(
        config_yaml({"servers": {}, "logging": {"file": str(blocker / "gateway.log")}}, free_port())
    )
    result = subprocess.run(
        [sys.executable, "-m", "onetool", "serve", "--config", str(config)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert result.returncode != 0
    assert re.search(r"gateway failed: (NotADirectory|FileExists)Error: ", result.stderr)
    assert "not-a-directory" in result.stderr


def test_odd_stumble_names_bad_lines_and_patterns_stay_safe(tmp_path: Path) -> None:
    counts = stub(tmp_path)
    pasted = "sk-" + "x" * 80
    counts.stumble("unknown_tool", pasted)
    counts.stumble("unknown_tool", "not a name")
    counts.stumble("unknown_tool", "alpha_ad")
    written = usage_text(tmp_path)
    assert pasted not in written and "not a name" not in written
    assert written.count(usage.OTHER_NAME) == 2 and '"alpha_ad"' in written
    # A hand-edited or torn line is skipped; the rest still counts.
    today = datetime.now(UTC).date()
    with day_file(tmp_path, today).open("a") as stream:
        stream.write(record(today) + '{"time": "noon", "type": "call", "tool": "x"}\n')
        stream.write('{"time": 1, "type"\n' + record(today))
    assert asyncio.run(counts.read())["calls"] == 2
    # A suggested list holding a pattern loads with OneTool's own loader.
    config = tmp_path / "onetool.yaml"
    proxy = usage.flow(["*_search", "add"])
    config.write_text(
        f"version: 4\nservers:\n  alpha:\n    command: {sys.executable}\n    proxy_tools: {proxy}\n"
    )
    assert load_config(config).model.servers["alpha"].proxy_tools == ["*_search", "add"]
