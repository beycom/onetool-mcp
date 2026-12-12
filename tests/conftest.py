"""Test selection, a guard against tests writing runtime files into the checkout, and one
against a gateway outliving the run.

Async tests drive a real gateway through an MCP client and are marked mcp.
"""

import inspect
import os
import signal
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


# Names through which a test opens a gateway or MCP client. An async test that uses none of
# them is a plain test: it belongs in the quick tier, written as a sync test.
GATEWAY_HELPERS = (
    "connected(",
    "local(",
    "served(",
    "started(",
    "Client(",
    "listing(",
    "cli(",
)
# A sync test that starts a background gateway is no quick test either.
STARTS_A_GATEWAY = "started("


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    misfiled = []
    for item in items:
        if not isinstance(item, pytest.Function):
            continue
        source = inspect.getsource(item.function)
        if inspect.iscoroutinefunction(item.function):
            item.add_marker(pytest.mark.mcp)
            if not any(helper in source for helper in GATEWAY_HELPERS):
                misfiled.append(item.nodeid)
        elif STARTS_A_GATEWAY in source:
            item.add_marker(pytest.mark.mcp)
    if misfiled:
        raise pytest.UsageError(
            "async tests that open no gateway are marked mcp and skipped by the quick tier; "
            "make them sync (asyncio.run) or add their helper to GATEWAY_HELPERS: "
            + ", ".join(misfiled)
        )


def runtime_folders() -> set[Path]:
    """Log and usage folders a gateway creates beside a config inside the checkout.

    The owner's own .onetool/ folder is theirs, and is never touched by tests.
    """
    candidates = [ROOT / "runtime", *ROOT.glob("*/runtime"), *ROOT.glob("*/*/runtime")]
    return {path for path in candidates if path.is_dir() and ".onetool" not in path.parts}


@pytest.fixture(autouse=True)
def no_runtime_files_in_the_checkout() -> Iterator[None]:
    before = runtime_folders()
    yield
    created = runtime_folders() - before
    assert not created, f"a test wrote runtime files into the checkout: {sorted(created)}"


@pytest.fixture(autouse=True, scope="session")
def no_gateway_left(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A gateway a test started, with `serve` or `start`, is stopped by the end of the
    run; one still running fails the run, and is stopped."""
    yield
    # With its separator: worker gw1's folder name is a prefix of gw11's.
    base = f"{tmp_path_factory.getbasetemp()}/"
    listed = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    # Each gateway's config folder names the test that started it.
    left = {
        int(line.split(None, 1)[0]): Path(line.split("--config ", 1)[1].split()[0]).parent.name
        for line in listed.stdout.splitlines()
        if "onetool serve " in line and base in line
    }
    for pid in left:
        os.kill(pid, signal.SIGTERM)
    assert not left, f"gateways left running after the tests: {left}"
