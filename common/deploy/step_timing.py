"""Seconds of each step of one service deploy.

`record_steps` collects the steps of one deploy. `timed_step` adds the time of one step.
Outside `record_steps`, `timed_step` does nothing. Neither changes a result or an exception.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_STEPS: ContextVar[dict[str, float] | None] = ContextVar(
    "deploy_step_seconds", default=None
)


@contextmanager
def record_steps() -> Iterator[dict[str, float]]:
    """Collect the seconds of each `timed_step` that runs inside this block."""
    steps: dict[str, float] = {}
    token = _STEPS.set(steps)
    try:
        yield steps
    finally:
        _STEPS.reset(token)


@contextmanager
def timed_step(name: str) -> Iterator[None]:
    """Add the time of this block to step `name`. A name with a dot is a part of a step."""
    steps = _STEPS.get()
    began = time.monotonic()
    try:
        yield
    finally:
        if steps is not None:
            steps[name] = steps.get(name, 0.0) + time.monotonic() - began


def format_steps(steps: dict[str, float], total: float) -> str:
    """Return one line: the total, then each step in the order in which it ended."""
    parts = [f"{name}={seconds:.1f}" for name, seconds in steps.items()]
    return " ".join([f"total={total:.1f}", *parts])
