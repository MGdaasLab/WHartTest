"""Which lane a model turn queues in at the concurrency gate: interactive or background.

Interactive work has someone waiting on it right now — a conversation, an approval being resumed,
a page's synchronous AI call. Background work is started and left to finish — a plugin's batch
generation job, a scheduled or event wakeup, memory consolidation. The gate serves interactive
turns first and holds background turns behind them (with an ageing floor so that they can never
be starved; see ``ModelConcurrencyLimiter``).

The lane travels in a ContextVar, like the tool host scope and the non-interactive guard: a
background entry point wraps the work it starts, and everything it kicks off follows it, because
tasks are created with a copy of the current context. No signature changes along the way.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

TURN_LANE_INTERACTIVE = "interactive"
TURN_LANE_BACKGROUND = "background"

_requested: ContextVar[str] = ContextVar("wharttest_turn_lane", default=TURN_LANE_INTERACTIVE)
# Lane of the turn whose body is running right now, tools included; None outside any turn.
_running: ContextVar[str | None] = ContextVar("wharttest_running_turn_lane", default=None)


def current_turn_lane() -> str:
    """The lane a turn started from here queues in (interactive unless marked otherwise)."""
    return _requested.get()


def enclosing_turn_lane() -> str | None:
    """The lane of the turn we are inside of — one of its tools is running — or None outside any turn."""
    return _running.get()


@contextmanager
def turn_lane(lane: str) -> Iterator[None]:
    """Queue every turn started inside this block in ``lane``."""
    token = _requested.set(lane)
    try:
        yield
    finally:
        _requested.reset(token)


@contextmanager
def background_turn() -> Iterator[None]:
    """Mark the work started inside as background: it queues behind turns people are waiting on."""
    with turn_lane(TURN_LANE_BACKGROUND):
        yield


@contextmanager
def running_turn(lane: str) -> Iterator[None]:
    """Mark the body of a turn queued in ``lane`` as running, so work it starts can follow its lane."""
    token = _running.set(lane)
    try:
        yield
    finally:
        _running.reset(token)
