"""Test selection, and a guard against tests writing runtime files into the checkout.

Async tests drive a real gateway through an MCP client and are marked mcp.
"""

import inspect
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


# Names through which a test opens a gateway or MCP client. An async test that uses none of
# them is a plain test: it belongs in the quick tier, written as a sync test.
GATEWAY_HELPERS = ("connected(", "local(", "Client(", "StdioTransport(", "run(", "listing(", "cli(")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    misfiled = []
    for item in items:
        if isinstance(item, pytest.Function) and inspect.iscoroutinefunction(item.function):
            item.add_marker(pytest.mark.mcp)
            source = inspect.getsource(item.function)
            if not any(helper in source for helper in GATEWAY_HELPERS):
                misfiled.append(item.nodeid)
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
