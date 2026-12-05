"""Owned log sinks, redaction, cap, rotation and handler cleanup."""

import json
from collections.abc import Callable
from pathlib import Path

from onetool.config import ConfigError, load_config
from onetool.diagnostics import configure_logging, failure_details, log_event


def test_rotation_and_no_duplicate_handlers(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 4\nservers: {}\nlogging: {level: DEBUG, file: gateway.log, format: json}\n"
    )
    config = load_config(path)
    for _ in range(2):
        with configure_logging(config) as (logger, redact, _):
            redact.values = ("literal-secret",)
            log_event(logger, "literal-secret", request_id="first")
    log = tmp_path / "gateway.log"
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(records) == 2 and all(record["event"] == "[redacted]" for record in records)
    with configure_logging(config) as (logger, _, _):
        for _ in range(1400):
            log_event(logger, "x" * 7800)
    assert (tmp_path / "gateway.log.1").exists()
    assert len(list(tmp_path.glob("gateway.log*"))) <= 4
    assert all(
        len(line.encode()) <= 8192
        for item in tmp_path.glob("gateway.log*")
        for line in item.read_text().splitlines()
    )


def test_log_cap_is_valid_json_for_unicode_fields(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("version: 4\nservers: {}\nlogging: {file: gateway.log, format: json}\n")
    with configure_logging(load_config(path)) as (logger, _, _):
        log_event(logger, "x" * 20000, request_id="🧿" * 2000, server="🧿" * 2000, tool="🧿" * 2000)
    line = (tmp_path / "gateway.log").read_text().strip()
    assert len(line.encode()) <= 8192
    assert json.loads(line)["event"] == "message_too_large"


def test_short_overlapping_masks_are_single_pass_idempotent_and_refresh() -> None:
    from onetool.diagnostics import Redactor

    redact = Redactor(("a", "e", "d", "[", "]", "long-secret"))
    first = redact("a long-secret")
    assert first == "[redacted] [redacted]"
    assert redact(first) == first
    redact.values = ("new-secret",)
    assert redact("new-secret") == "[redacted]"


def test_the_nearest_typed_exception_names_the_category() -> None:
    def raised(make: Callable[[], None]) -> BaseException:
        try:
            make()
        except BaseException as exc:
            return exc
        raise AssertionError

    def timeout_while_handling_config() -> None:
        try:
            raise ConfigError("bad")
        except ConfigError:
            raise TimeoutError()  # noqa: B904  # Its context is the config error.

    def wrapped_timeout_with_config_context() -> None:
        try:
            raise ConfigError("bad")
        except ConfigError:
            raise RuntimeError("wrapper") from TimeoutError()

    def hidden_context() -> None:
        try:
            raise ConfigError("bad")
        except ConfigError:
            raise RuntimeError("plain") from None

    assert failure_details(raised(timeout_while_handling_config))["category"] == "timeout"
    assert failure_details(raised(wrapped_timeout_with_config_context))["category"] == "timeout"
    assert failure_details(raised(hidden_context))["category"] == "unavailable"
