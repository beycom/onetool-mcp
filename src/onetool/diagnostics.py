"""Payload-free operational logging and configured-secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from typing import Any

from onetool.config import LoadedConfig


class Redactor:
    def __init__(self, values: tuple[str, ...]):
        self.values = values
        self._previous: tuple[str, ...] | None = None
        self._pattern: re.Pattern[str] | None = None

    def __call__(self, value: str) -> str:
        if not self.values:
            return value
        if self.values != self._previous:
            masks = {secret for secret in self.values if secret} | {"[redacted]"}
            self._pattern = re.compile(
                "|".join(re.escape(s) for s in sorted(masks, key=len, reverse=True))
            )
            self._previous = self.values
        assert self._pattern is not None
        return self._pattern.sub("[redacted]", value)


class EventFormatter(logging.Formatter):
    """Only explicitly approved record fields reach a sink, with an 8 KiB cap."""

    def __init__(self, redact: Redactor):
        super().__init__()
        self.redact = redact

    def format(self, record: logging.LogRecord) -> str:
        # Redact each value before serialization; redacting the serialized line could
        # remove JSON syntax and break every record that follows.
        def clean(value: Any) -> Any:
            return self.redact(value) if isinstance(value, str) else value

        event: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "severity": record.levelname,
            "event": clean(record.getMessage()),
            "request_id": clean(getattr(record, "request_id", "-")),
            "server": clean(getattr(record, "server", "-")),
            "tool": clean(getattr(record, "tool", "-")),
            "duration": getattr(record, "duration", None),
            "outcome": clean(getattr(record, "outcome", "-")),
            "error_category": clean(getattr(record, "error_category", None)),
        }
        text = json.dumps(event, ensure_ascii=False, default=str)
        if len(text.encode()) > 8192:
            # Retain valid JSON even for a pathological external log record.
            event["event"] = "message_too_large"
            for key in ("request_id", "server", "tool", "outcome", "error_category"):
                event[key] = str(event[key])[:128]
            text = json.dumps(event, ensure_ascii=True, default=str)
        return text


@contextmanager
def logging_context(config: LoadedConfig) -> Iterator[tuple[logging.Logger, Redactor]]:
    """Own sinks once; suppress upstream payload/wire/debug traces and raw stderr."""
    redact = Redactor(config.secret_values)
    logger = logging.getLogger("onetool")
    names = ("fastmcp", "mcp", "httpx2", "httpcore2", "pydantic_monty")
    saved = [
        (item, item.level, item.propagate, item.handlers[:])
        for item in [logger, *(logging.getLogger(name) for name in names)]
    ]
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        if config.model.logging.file:
            handlers.append(
                RotatingFileHandler(
                    config.model.logging.file,
                    maxBytes=10 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
            )
        for item, _, _, _ in saved:
            item.handlers = []
            item.propagate = False
            item.setLevel(logging.CRITICAL + 1)
        logger.handlers = handlers
        logger.setLevel(config.model.logging.level)
        for handler in handlers:
            handler.setFormatter(EventFormatter(redact))
        yield logger, redact
    finally:
        for handler in handlers:
            handler.close()
        for item, level, propagate, original in saved:
            item.setLevel(level)
            item.propagate = propagate
            item.handlers = original


def event(logger: logging.Logger, name: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Call sites supply identifiers/categories only, never exception or payload text."""
    logger.log(level, name, extra=fields)


# Failure categories and what to do next; recovery instructions never imply replay.
NEXT_ACTIONS = {
    "unavailable": "Check executable/endpoint availability, then enable the server.",
    "authentication": "Check the configured credentials and secure keyring; enable when ready.",
    "timeout": (
        "Check target state for dispatched calls; review timeout limits before a new operation."
    ),
    "cancelled": "Inspect target state for dispatched calls. Do not replay.",
    "outcome_unknown": "Verify target state before another operation. Do not replay.",
    "sandbox_limit": "Reduce work or review execution limits before a new operation.",
    "config": "Validate config and exact tool/schema names before a new operation.",
}


def failure_details(exc: BaseException, *, fallback: str = "unavailable") -> dict[str, str]:
    """Classify typed causes only; recovery instructions never imply replay."""
    import asyncio

    from onetool.config import ConfigError

    category = fallback
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        declared = getattr(current, "category", None)
        if declared in NEXT_ACTIONS:
            category = declared
            break
        if isinstance(current, asyncio.CancelledError):
            category = "cancelled"
        elif isinstance(current, TimeoutError):
            category = "timeout"
        elif isinstance(current, MemoryError | RecursionError):
            category = "sandbox_limit"
        elif isinstance(current, ConfigError):
            category = "config"
        current = current.__cause__ or current.__context__
    return {"category": category, "next_action": NEXT_ACTIONS[category]}
