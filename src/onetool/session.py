"""One persistent Python session: its Monty handle, lock, timestamps and discard rules."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import anyio
from fastmcp.exceptions import ToolError
from pydantic_monty import (
    AsyncMontySession,
    MontyCrashedError,
    MontyRuntimeError,
    MontySyntaxError,
    MontyTypingError,
)

from onetool.diagnostics import log_event
from onetool.helpers import Feeds

# A named session: letters, digits, `_` and `-`; `default` is reserved.
SESSION_NAME = r"^[A-Za-z0-9_-]{1,32}$"

# The reason `execute`'s `reset` argument gives; its notice is marked "requested".
REQUESTED = "reset was requested"


def session_name(value: object) -> str | None:
    """The session an execute call names, or None for the caller's own; a bad name is the
    caller's error, before anything runs."""
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(SESSION_NAME, value) or value == "default":
        raise ToolError(
            "session must be 1 to 32 letters, digits, '_' or '-', and not 'default'; "
            "omit it to use your own session"
        )
    return value


# Monty's message when a session reaches its max_suspensions (session.max_host_calls).
HOST_CALL_LIMIT = "suspension limit"


async def hold[T](
    manager: AbstractAsyncContextManager[T],
) -> tuple[T, Callable[[], Awaitable[None]]]:
    """Keep an async context open in its own task until released.

    Monty runs host callbacks inside the task that entered a pool or session. A context
    entered by one execution would cancel a later execution's slow tool call once the first
    execution's task ended, so the long-lived pool and session each get an owner task.
    """
    entered: asyncio.Future[T] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def run_held_context() -> None:
        try:
            async with manager as value:
                entered.set_result(value)
                await release.wait()
        except BaseException as exc:
            if not entered.done():
                entered.set_exception(exc)

    task = asyncio.create_task(run_held_context())

    async def close() -> None:
        release.set()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(task, return_exceptions=True)

    try:
        return await entered, close
    except BaseException:
        await close()
        raise


# Opens a session's Monty handle: the handle and its close.
Opener = Callable[
    ["PythonSession"], Awaitable[tuple[AsyncMontySession, Callable[[], Awaitable[None]]]]
]


class PythonSession:
    """A persistent Monty session, opened on first use. Executions queue on its lock and
    share its names; a discard drops them, and the next execution is told why, once.

    `name` is None for the caller's own session; a named session is reached by any caller
    that passes its name, and its first execution is told it was created.
    """

    def __init__(self, logger: logging.Logger, opener: Opener, name: str | None = None):
        self.logger = logger
        self.opener = opener
        self.name = name
        self.created = name is not None
        self.handle: AsyncMontySession | None = None
        self.close: Callable[[], Awaitable[None]] | None = None
        self.started: float | None = None
        self.used: float | None = None
        self.lock = asyncio.Lock()
        self.notice: str | None = None
        # Every name an execution in this session may have bound, for preflight.
        self.names: set[str] = set()
        # The names among them last bound by `async def`, so a call may leave out `await`.
        self.functions: set[str] = set()
        self.feeds = Feeds()
        # ot.llm data hashes and when each was last sent, for the provider's prompt cache.
        self.llm_seen: dict[str, float] = {}

    @property
    def active(self) -> bool:
        return self.handle is not None

    def record_reset(self, reason: str) -> None:
        """Tell the next execution the session was reset, and why."""
        self.notice = reason
        # The reason is OneTool's own fixed wording, never user text.
        log_event(self.logger, "session_reset", level=logging.DEBUG, kind=reason)

    async def discard(self, reason: str | None) -> None:
        """Drop the session; the next execution reports why, once."""
        close, self.close, self.handle = self.close, None, None
        self.started = self.used = None
        self.names = set()
        self.functions = set()
        self.feeds = Feeds()
        self.llm_seen = {}
        if close is not None:
            # Record why first: a cancellation can arrive as the close finishes.
            if reason:
                self.notice = reason
            log_event(self.logger, "session_reset", level=logging.DEBUG, kind=reason)
            await close()

    async def reset(self, reason: str) -> None:
        async with self.lock:
            await self.discard(reason)

    async def ensure_session(self, idle: float) -> AsyncMontySession:
        if self.used is not None and time.monotonic() - self.used > idle:
            await self.discard(f"it was idle for more than {idle:g} seconds")
        handle = self.handle
        if handle is None:
            entered, self.close = await self.opener(self)
            self.handle = handle = entered
            self.started = time.monotonic()
        self.used = time.monotonic()
        return handle

    def status(self, enabled: bool) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "enabled": enabled,
            "active": self.active,
            "age_seconds": now - self.started if self.started else None,
            "idle_seconds": now - self.used if self.used else None,
        }

    async def feed(
        self,
        idle: float,
        run: Callable[[AsyncMontySession], Awaitable[Any]],
        capture: Callable[[str, str], None],
        names: set[str],
        functions: set[str],
    ) -> Any:
        """Run one execution in the session, discarding it when its state can't be trusted.
        `names` are those the code binds; they stay in the session unless it is discarded.
        `functions` are those among them bound only by `async def`."""
        # Concurrent executions queue on the one session and share its names.
        async with self.lock:
            handle = await self.ensure_session(idle)
            label = f"Python session {self.name}" if self.name else "Python session"
            # Notices are a stream of their own: the reset the caller asked for is "requested".
            if self.created:
                capture("notice", f"[{label} created.]\n")
                self.created = False
            elif self.notice:
                kind = "requested" if self.notice == REQUESTED else "notice"
                capture(kind, f"[{label} reset: {self.notice}. Earlier names are gone.]\n")
            self.notice = None
            try:
                return await run(handle)
            except (MontySyntaxError, MontyTypingError):
                raise  # Rejected before running: the session's names are intact.
            except MontyCrashedError:
                await self.discard("its worker stopped")
                raise
            except MontyRuntimeError as exc:
                # Monty: after a time or memory limit the heap has no guarantees.
                if isinstance(exc.exception(), TimeoutError | MemoryError | RecursionError):
                    await self.discard("an execution hit a time or memory limit")
                elif HOST_CALL_LIMIT in str(exc.exception()):
                    # The count is for the session's life: without a discard, every
                    # later tool call in this session would fail the same way.
                    await self.discard("it reached session.max_host_calls")
                raise
            except Exception as exc:
                # Not Monty's own error: the worker's state is unknown. The type name is
                # OneTool's or the library's, never user text.
                await self.discard(f"an execution failed with {type(exc).__name__}")
                raise
            except BaseException:
                await self.discard("an execution was cancelled or timed out")
                raise
            finally:
                if self.handle is handle:
                    self.names |= names
                    self.functions = (self.functions - names) | functions
