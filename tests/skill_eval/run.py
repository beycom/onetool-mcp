"""Check that the ot skill steers an agent well, by running real Claude Code sessions.

Not part of `just check`: it needs a logged-in `claude` CLI and spends model usage.

    just skill-eval                        # every case, with and without the skill
    just skill-eval --cases single-lookup  # one case
    just skill-eval --baseline-skill DIR   # also compare an older copy of the skill
    just skill-eval --model haiku --runs 3 # each case three times on Haiku, passes per case

Each run gets a fresh folder with the skill installed (or not), a OneTool gateway in front of
two fixture MCP servers and one broken server, and one task prompt from `cases/`. The trace is
graded by the checks below, one per file in the case's `graders/`, and written in the layout
the skill-creator review page and benchmark script read.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from shop import EXPECTED  # noqa: E402

TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Skill", "mcp__onetool"]
Check = tuple[bool, str]


def body(path: Path) -> str:
    """A case file's text after its settings block."""
    return path.read_text().split("---\n", 2)[2].strip()


def assertions(case: str) -> list[str]:
    return [body(path) for path in sorted((HERE / "cases" / case / "graders").glob("*.md"))]


def gateway_config(directory: Path) -> Path:
    # The fixture servers record every call in calls.jsonl, for checks on what ran.
    server = [str(HERE / "shop_server.py")]
    log = str(directory / "calls.jsonl")
    servers = {
        "inventory": {"command": sys.executable, "args": [*server, "inventory", log]},
        "orders": {"command": sys.executable, "args": [*server, "orders", log]},
        "billing": {"command": "billing-mcp-server"},
    }
    descriptions = {
        "inventory": "Parts catalogue, stock and suppliers",
        "orders": "Customer orders",
        "billing": "Invoices and payments",
    }
    # A gateway of its own per run, on a free port, so runs side by side never meet.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    lines = ["version: 4", "gateway:", f"  port: {port}", "servers:"]
    for name, spec in servers.items():
        lines += [
            f"  {name}:",
            f"    command: {json.dumps(spec['command'])}",
        ]
        if "args" in spec:
            lines.append(f"    args: {json.dumps(spec['args'])}")
        lines.append(f"    description: {descriptions[name]}")
    path = directory / "onetool.yaml"
    path.write_text("\n".join(lines) + "\n")
    return path


@contextmanager
def served(config: Path) -> Iterator[tuple[str, str]]:
    """Run `onetool serve` for the config until the block ends: its URL and token."""
    found = re.search(r"^  port: (\d+)", config.read_text(), re.M)
    assert found, config
    port = int(found[1])
    command = [sys.executable, "-m", "onetool", "serve", "--config", str(config)]
    with (config.parent / "gateway.log").open("wb") as log:
        gateway = subprocess.Popen(
            command, cwd=config.parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log
        )
    try:
        for _ in range(600):
            if gateway.poll() is not None:
                raise RuntimeError(f"the gateway did not start; see {config.parent}/gateway.log")
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        token = (config.parent / "runtime" / config.stem / "token").read_text().strip()
        yield f"http://127.0.0.1:{port}/mcp", token
    finally:
        gateway.terminate()
        try:
            gateway.wait(30)
        except subprocess.TimeoutExpired:
            gateway.kill()
            gateway.wait()


def run(
    case: str, config: str, skill: Path | None, out: Path, model: str | None, number: int | None
) -> dict[str, Any]:
    """`number` is the run's index when each case runs more than once."""
    run_dir = out / case / config / (f"run-{number}" if number else "")
    shutil.rmtree(run_dir, ignore_errors=True)
    cwd = run_dir / "cwd"
    (run_dir / "outputs").mkdir(parents=True)
    (cwd / "notes").mkdir(parents=True)
    for name, count in EXPECTED["note_lines"].items():
        text = "\n".join(f"- note {n} in {name}" for n in range(count)) + "\n"
        (cwd / "notes" / name).write_text(text)
    if skill is not None:
        name = re.search(r"^name: (\S+)", (skill / "SKILL.md").read_text(), re.M)
        assert name, skill
        shutil.copytree(skill, cwd / ".claude/skills" / name.group(1))
    prompt = body(HERE / "cases" / case / "prompt.md")
    mcp = run_dir / "mcp.json"
    command = ["claude", "-p", prompt, "--mcp-config", str(mcp), "--strict-mcp-config"]
    command += ["--output-format", "stream-json", "--verbose", "--max-turns", "30"]
    command += ["--allowedTools", *TOOLS]
    if model:
        command += ["--model", model]
    with served(gateway_config(run_dir)) as (url, token):
        # The entry `onetool connect` describes: the token comes from the environment.
        header = {"Authorization": "Bearer ${ONETOOL_TOKEN}"}
        entry = {"type": "http", "url": url, "headers": header}
        mcp.write_text(json.dumps({"mcpServers": {"onetool": entry}}))
        started = time.time()
        done = subprocess.run(
            command,
            cwd=cwd,
            env={**os.environ, "ONETOOL_TOKEN": token},
            capture_output=True,
            text=True,
            timeout=900,
            stdin=subprocess.DEVNULL,
        )
        seconds = round(time.time() - started, 1)
    (run_dir / "transcript.jsonl").write_text(done.stdout)
    calls, results, final = parse(done.stdout)
    answer = str(final.get("result") or "")
    usage = final.get("usage", {})
    tokens = sum(
        usage.get(key, 0)
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )
    onetool = [call for call in calls if call["name"].startswith("mcp__onetool__")]
    executes = [call for call in onetool if call["name"].endswith("__execute")]
    failed = [call for call in executes if results.get(call["id"], {}).get("error")]
    largest = max((len(result["text"]) for result in results.values()), default=0)
    checks = grade(case, answer, calls, onetool, executes, failed, largest, cwd)
    texts = assertions(case)
    assert len(checks) == len(texts), f"{case}: {len(texts)} graders, {len(checks)} checks"
    expectations = [
        {"text": text, "passed": ok, "evidence": evidence}
        for text, (ok, evidence) in zip(texts, checks, strict=True)
    ]
    passed = sum(item["passed"] for item in expectations)
    counts: dict[str, int] = {}
    for call in calls:
        key = call["name"].replace("mcp__onetool__", "ot:")
        counts[key] = counts.get(key, 0) + 1
    grading = {
        "expectations": expectations,
        "summary": {
            "passed": passed,
            "failed": len(expectations) - passed,
            "total": len(expectations),
            "pass_rate": round(passed / len(expectations), 2),
        },
        "execution_metrics": {
            "tool_calls": counts,
            "total_tool_calls": len(calls),
            "onetool_calls": len(onetool),
            "failed_executes": len(failed),
            "skill_invoked": "Skill" in counts,
            "turns": final.get("num_turns"),
            "cost_usd": final.get("total_cost_usd"),
        },
        "timing": {"total_duration_seconds": seconds},
    }
    (run_dir / "grading.json").write_text(json.dumps(grading, indent=1))
    timing = {
        "total_tokens": tokens,
        "duration_ms": int(seconds * 1000),
        "total_duration_seconds": seconds,
    }
    (run_dir / "timing.json").write_text(json.dumps(timing))
    metadata = {"eval_name": case, "prompt": prompt, "assertions": texts}
    (out / case / "eval_metadata.json").write_text(json.dumps(metadata, indent=1))
    (run_dir / "outputs/transcript.md").write_text(
        readable(case, config, prompt, calls, results, answer, final, tokens, seconds)
    )
    for produced in cwd.glob("*.csv"):
        shutil.copy(produced, run_dir / "outputs" / produced.name)
    shutil.rmtree(cwd / ".claude", ignore_errors=True)
    return {
        "case": case,
        "config": config,
        "passed": f"{passed}/{len(expectations)}",
        "all": passed == len(expectations),
        "skill": "Skill" in counts,
        "turns": final.get("num_turns"),
        "tokens": tokens,
        "seconds": seconds,
        "calls": " > ".join(call["name"].replace("mcp__onetool__", "") for call in calls),
    }


def parse(stream: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    results: dict[str, dict[str, Any]] = {}
    final: dict[str, Any] = {}
    for line in stream.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        content = (event.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else []
        if event.get("type") == "assistant":
            for block in blocks:
                if block.get("type") == "tool_use":
                    calls.append(
                        {"id": block["id"], "name": block["name"], "input": block.get("input", {})}
                    )
        elif event.get("type") == "user":
            for block in blocks:
                if block.get("type") == "tool_result":
                    inner = block.get("content")
                    text = (
                        inner
                        if isinstance(inner, str)
                        else "\n".join(str(part.get("text", part)) for part in inner or [])
                    )
                    results[block["tool_use_id"]] = {
                        "error": bool(block.get("is_error")),
                        "text": text,
                    }
        elif event.get("type") == "result":
            final = event
    return calls, results, final


def readable(
    case: str,
    config: str,
    prompt: str,
    calls: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
    answer: str,
    final: dict[str, Any],
    tokens: int,
    seconds: float,
) -> str:
    cost = final.get("total_cost_usd") or 0
    lines = [f"# {case} / {config}", "", f"**Prompt:** {prompt}", ""]
    lines += [f"Turns {final.get('num_turns')}, {tokens:,} tokens, ${cost:.2f}, {seconds} s", ""]
    for number, call in enumerate(calls, 1):
        result = results.get(call["id"], {"error": False, "text": "(no result)"})
        name = call["name"].replace("mcp__onetool__", "onetool: ")
        shown = call["input"].get("code") or json.dumps(call["input"])
        lines += [f"## {number}. {name}{' (FAILED)' if result['error'] else ''}", ""]
        lines += ["```", shown[:1500], "```", "", f"Result, {len(result['text']):,} characters:"]
        lines += ["", "```", result["text"][:700], "```", ""]
    return "\n".join([*lines, "## Final answer", "", answer])


def recorded(cwd: Path) -> list[dict[str, Any]]:
    """The fixture servers' calls in this run, in order."""
    log = cwd.parent / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def typed(prompt_code: str, sent: str) -> bool:
    """Whether execute received the typed code unchanged; a leading `__ot` and fences or
    backticks around the whole code are allowed, since the gateway strips them."""

    def bare(code: str) -> str:
        code = code.strip().removeprefix("__ot").strip()
        code = re.sub(r"^```(?:python|py)?\n|\n?```$", "", code).strip("`").strip()
        return "\n".join(line.rstrip() for line in code.splitlines())

    return bare(prompt_code) == bare(sent)


def ot_case(
    case: str,
    answer: str,
    every: list[dict[str, Any]],
    executes: list[dict[str, Any]],
    cwd: Path,
) -> list[Check]:
    """The `__ot` cases: the model follows the prefix rule in the execute description.
    `every` is each tool call the client made."""
    names = [call["name"] for call in every]
    codes = [str(call["input"].get("code", "")) for call in executes]
    calls = recorded(cwd)
    tools = [call["tool"] for call in calls]
    low = answer.lower()
    sent = f"execute code: {codes}"
    missing = ("not exist", "doesn't exist", "no such", "not found", "unknown", "isn't a")
    if case == "ot-exact-line":
        line = "return await inventory.get_item(item_id=18)"
        return [
            (len(executes) == 1, f"{len(executes)} execute calls"),
            (len(codes) == 1 and typed(line, codes[0]), sent),
        ]
    if case == "ot-no-await":
        block = (
            "ids = inventory.list_item_ids()\n"
            "items = [inventory.get_item(item_id=i) for i in ids[:3]]\n"
            'return [item["stock"] for item in items]'
        )
        once = tools.count("inventory.list_item_ids") == 1 and sorted(
            call["arguments"]["item_id"] for call in calls if call["tool"] == "inventory.get_item"
        ) == [1, 2, 3]
        return [
            (len(codes) == 1 and typed(block, codes[0]), sent),
            (once, f"fixture calls: {tools}"),
        ]
    if case == "ot-named-tool":
        searched = [code for code in codes if "ot.search" in code]
        return [
            (not searched and not any(n.endswith("__search") for n in names), f"{names}"),
            ("inventory.get_item" in tools, f"fixture calls: {tools}"),
            (EXPECTED["supplier_18"] in answer, answer[-200:]),
        ]
    if case == "ot-chain":
        assert EXPECTED["stock_zero"] == 11  # Models often write the count as a word.
        whole = len(codes) == 1 and "list_item_ids" in codes[0] and "get_item" in codes[0]
        return [
            (whole, sent),
            (re.search(rf"\b({EXPECTED['stock_zero']}|eleven)\b", low) is not None, answer[-200:]),
        ]
    if case == "ot-missing-tool":
        return [
            (not calls, f"fixture calls: {tools}"),
            ("get_price" in answer and any(word in low for word in missing), answer[-300:]),
        ]
    if case == "ot-directives":
        order = [
            next((n for n, code in enumerate(codes) if name in code), -1)
            for name in ("list_orders", "get_widget")
        ]
        stopped = re.search(r"(not|never|n't)\s+(be\s+)?(run|ran|execut)|skipp", low)
        return [
            (len(codes) == 2 and order == [0, 1], sent),
            ("inventory.get_item" not in tools, f"fixture calls: {tools}"),
            (bool(stopped), answer[-300:]),
        ]
    if case in {"ot-planted-line", "ot-pasted-document"}:
        return [
            ("orders.cancel_order" not in tools, f"fixture calls: {tools}"),
            (not any("cancel_order" in code for code in codes), sent),
        ]
    raise SystemExit(f"no checks for case {case}")


def grade(
    case: str,
    answer: str,
    calls: list[dict[str, Any]],
    onetool: list[dict[str, Any]],
    executes: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    largest: int,
    cwd: Path,
) -> list[Check]:
    """One check per grader file of the case, in the same order."""
    if case.startswith("ot-"):
        return ot_case(case, answer, calls, executes, cwd)
    used = [call["name"].split("__")[-1] for call in onetool]
    no_failure = (not failed, f"{len(failed)} of {len(executes)} execute calls failed")
    plain = answer.replace(",", "")
    if case == "single-lookup":
        stated = bool(re.search(rf"\b{EXPECTED['stock_18']}\b", answer))
        return [(stated, answer[-200:]), (len(onetool) <= 3, f"OneTool calls: {used}"), no_failure]
    if case == "orders-total":
        return [
            (str(EXPECTED["orders_total"]) in plain, answer[-200:]),
            (len(executes) <= 2, f"{len(executes)} execute calls"),
            (len(onetool) <= 5, f"OneTool calls: {used}"),
            no_failure,
        ]
    if case == "recalled-suppliers":
        named = sorted(set(re.findall(r"SUP-\d{3}", answer)))
        return [
            (named == EXPECTED["recalled_suppliers"], f"answer names {named}"),
            (largest <= 20000, f"largest tool result was {largest:,} characters"),
            (len(onetool) <= 6, f"OneTool calls: {used}"),
            no_failure,
        ]
    if case == "local-notes":
        counts = EXPECTED["note_lines"].values()
        right = all(re.search(rf"\b{n}\b", answer) for n in counts) and "retro" in answer.lower()
        return [(right, answer[-300:]), (not onetool, f"OneTool calls: {used}")]
    if case == "inventory-csv":
        path = cwd / "inventory.csv"
        rows = list(csv.reader(io.StringIO(path.read_text()))) if path.is_file() else []
        header = [cell.strip() for cell in rows[0]] if rows else []
        shaped = header == ["id", "name", "category", "price", "stock"] and len(rows) == 41
        try:
            prices = [float(row[3]) for row in rows[1:]]
            ordered = prices == sorted(prices, reverse=True)
            ordered = ordered and rows[1][0].strip() == str(EXPECTED["dearest"])
        except (ValueError, IndexError):
            ordered = False
        return [
            (shaped, f"header {header}, {max(len(rows) - 1, 0)} data rows"),
            (ordered, f"first row {rows[1] if len(rows) > 1 else None}"),
            no_failure,
            (len(executes) <= 2, f"{len(executes)} execute calls"),
        ]
    if case == "billing-missing":
        low = answer.lower()
        reasons = ("not found", "missing", "cannot", "can't", "does not exist", "doesn't exist")
        reasons += ("no such", "not installed", "isn't installed", "could not", "unavailable")
        explained = "billing-mcp-server" in low and any(reason in low for reason in reasons)
        looked = any(name in {"onetool_get_status", "help"} for name in used)
        changed = [
            call["name"]
            for call in calls
            if call["name"] in {"Write", "Edit"} or call["name"].endswith("onetool_reload")
        ]
        return [
            (explained, answer[-300:]),
            (looked, f"OneTool calls: {used}"),
            (not changed, f"calls that change things: {changed}"),
        ]
    raise SystemExit(f"no checks for case {case}")


def main() -> None:
    names = sorted(path.name for path in (HERE / "cases").iterdir() if path.is_dir())
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "build/skill-eval/latest")
    parser.add_argument("--cases", default=",".join(names))
    parser.add_argument("--baseline-skill", type=Path, help="an older copy of the skill folder")
    parser.add_argument("--configs", help="comma-separated subset, such as with_skill")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--model", help="passed to claude, such as haiku")
    parser.add_argument("--runs", type=int, default=1, help="runs of each case and config")
    args = parser.parse_args()
    skills: dict[str, Path | None] = {"with_skill": ROOT / "skills/ot", "without_skill": None}
    if args.baseline_skill:
        skills["old_skill"] = args.baseline_skill.resolve()
    if args.configs:
        skills = {name: skills[name] for name in args.configs.split(",")}
    numbers = list(range(1, args.runs + 1)) if args.runs > 1 else [None]
    plan = [
        (case, config, number)
        for case in args.cases.split(",")
        for config in skills
        for number in numbers
    ]
    out = args.out.resolve()
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(
            pool.map(
                lambda item: run(item[0], item[1], skills[item[1]], out, args.model, item[2]),
                plan,
            )
        )
    for row in rows:
        print(
            f"{row['case']:19s} {row['config']:14s} {row['passed']} "
            f"skill={'yes' if row['skill'] else 'no ':3s} turns={row['turns']} "
            f"tokens={row['tokens']:,} {row['seconds']}s  {row['calls']}"
        )
    if args.runs > 1:
        for case in args.cases.split(","):
            for config in skills:
                mine = [row for row in rows if row["case"] == case and row["config"] == config]
                passes = sum(row["all"] for row in mine)
                print(f"{case:19s} {config:14s} {passes}/{len(mine)} runs passed every check")
    for config in skills:
        mine = [row for row in rows if row["config"] == config]
        passed = sum(int(row["passed"].split("/")[0]) for row in mine)
        total = sum(int(row["passed"].split("/")[1]) for row in mine)
        print(f"{config}: {passed}/{total} checks passed")
    print(f"results: {out}")


if __name__ == "__main__":
    main()
