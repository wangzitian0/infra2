"""Machine-readable delivery stages and CI gate inventory validation."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from common.core._sdk_wire import _yaml, parse_iso_utc

GATE_EXEMPT_RE = re.compile(r"#\s*gate-exempt:\s*(\S.*)")
_JOB_KEY_RE = re.compile(r"^  ([A-Za-z_][\w-]*):\s*$")
_BLOCK_SCALAR_RE = re.compile(r":\s*[|>][+-]?\d*\s*$")


def _parse_workflow(path: str | Path) -> tuple[dict, str, str | None]:
    p = Path(path)
    if not p.is_file():
        return {}, "", None
    try:
        source = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {}, "", str(exc)
    if not source.strip():
        return {}, source, None
    yaml = _yaml()
    try:
        parsed = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        return {}, source, str(exc)
    if isinstance(parsed, dict):
        return parsed, source, None
    return {}, source, f"top level is {type(parsed).__name__}, not a mapping"


def read_workflow(path: str | Path) -> tuple[dict, str]:
    parsed, source, _ = _parse_workflow(path)
    return parsed, source


def load_workflow(path: str | Path) -> dict:
    return read_workflow(path)[0]


class ScheduleError(ValueError):
    """Workflow schedule expression cannot be evaluated."""


_GAP_WINDOW_DAYS = 1461
_WINDOW_START = datetime(2024, 1, 1, tzinfo=UTC)
_NAMES = {
    "month": {
        n: i
        for i, n in enumerate(
            (
                "JAN",
                "FEB",
                "MAR",
                "APR",
                "MAY",
                "JUN",
                "JUL",
                "AUG",
                "SEP",
                "OCT",
                "NOV",
                "DEC",
            ),
            1,
        )
    },
    "dow": {
        n: i for i, n in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))
    },
}
_RANGES = {
    "minute": (0, 59),
    "hour": (0, 23),
    "dom": (1, 31),
    "month": (1, 12),
    "dow": (0, 7),
}


def _value(token: str, field: str) -> int:
    low, high = _RANGES[field]
    if token.isdigit():
        num = int(token)
        if not low <= num <= high:
            raise ScheduleError(f"{field}: {token!r} is outside {low}-{high}")
        return num
    num = _NAMES.get(field, {}).get(token.upper())
    if num is None:
        raise ScheduleError(f"{field}: {token!r} is not a number")
    return num


def _field_values(text: str, field: str) -> set[int]:
    low, high = _RANGES[field]
    out: set[int] = set()
    for elem in text.split(","):
        span, _, step_text = elem.partition("/")
        if step_text and not step_text.isdigit():
            raise ScheduleError(f"{field}: step {step_text!r} is not a number")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ScheduleError(f"{field}: step must be at least 1")
        if span == "*":
            first, last = low, (6 if field == "dow" else high)
        elif "-" in span:
            a, _, b = span.partition("-")
            first, last = _value(a, field), _value(b, field)
        else:
            first = _value(span, field)
            last = high if step_text else first
        if first > last:
            raise ScheduleError(f"{field}: range {span!r} runs backwards")
        out.update(range(first, last + 1, step))
    return out


def largest_gap(crons: Iterable[str]) -> timedelta:
    """Return the largest gap between consecutive fire times across ``crons``."""
    listed = list(crons)
    if not listed:
        raise ScheduleError("the workflow has no cron")
    day_times: dict[int, set[int]] = {}
    for expr in listed:
        parts = expr.split()
        if len(parts) != 5:
            raise ScheduleError(f"cron {expr!r} has {len(parts)} fields, not 5")
        mins, hrs, doms, months, dows = (
            _field_values(p, f)
            for p, f in zip(
                parts, ("minute", "hour", "dom", "month", "dow"), strict=True
            )
        )
        if 7 in dows:
            dows = (dows - {7}) | {0}
        both = parts[2] != "*" and parts[4] != "*"
        cursor = _WINDOW_START
        for idx in range(_GAP_WINDOW_DAYS):
            dm, dw = cursor.day in doms, cursor.isoweekday() % 7 in dows
            if cursor.month in months and ((dm or dw) if both else (dm and dw)):
                day_times.setdefault(idx, set()).update(
                    h * 60 + m for h in hrs for m in mins
                )
            cursor += timedelta(days=1)
    ordered = [d * 1440 + m for d in sorted(day_times) for m in sorted(day_times[d])]
    if len(ordered) < 2:
        raise ScheduleError("the schedule fires fewer than twice in the sample window")
    return timedelta(
        minutes=max(b - a for a, b in zip(ordered, ordered[1:], strict=False))
    )


def _exempt_lines(source: str) -> set[tuple[str, str]]:
    if not source:
        return set()
    found: set[tuple[str, str]] = set()
    job_id = current = ""
    in_jobs = False
    block_indent: int | None = None
    for line in source.splitlines():
        indent = len(line) - len(line.lstrip())
        if block_indent is not None:
            if not line.strip() or indent > block_indent:
                continue
            block_indent = None
        code = line.split("#", 1)[0]
        if code[:1] not in ("", " ", "\t"):
            in_jobs = code.startswith("jobs:")
            if not in_jobs:
                job_id = current = ""
        elif in_jobs and (job := _JOB_KEY_RE.match(code.rstrip())):
            job_id = current = job.group(1)
        stripped = code.strip()
        if stripped == "-" or stripped.startswith("- "):
            current = ""
            for key in ("- name:", "- uses:"):
                if stripped.startswith(key):
                    current = stripped[len(key) :].strip().strip("\"'")
        if _BLOCK_SCALAR_RE.search(code):
            block_indent = indent
        if job_id and current and GATE_EXEMPT_RE.search(line):
            found.add((job_id, current))
    return found


def defanged_steps(workflow: dict, job_id: str, source: str = "") -> list[str]:
    jobs = workflow.get("jobs")
    job = (jobs if isinstance(jobs, dict) else {}).get(job_id)
    if not isinstance(job, dict):
        return []
    exempt = _exempt_lines(source)
    out = (
        ["<job>"]
        if job.get("continue-on-error") and (job_id, job_id) not in exempt
        else []
    )
    steps = job.get("steps")
    for idx, step in enumerate(steps if isinstance(steps, list) else []):
        if isinstance(step, dict) and step.get("continue-on-error"):
            name = str(step.get("name") or step.get("uses") or f"step #{idx}")
            if (job_id, name) not in exempt:
                out.append(name)
    return out


def parse_github_time(value: str | None) -> datetime | None:
    return (
        None
        if value is None or not value.strip()
        else parse_iso_utc(value, allow_naive=True)
    )


@lru_cache(maxsize=1)
def _default_delivery_stages() -> dict[str, dict]:
    from infra2_sdk.delivery import STAGE_METADATA

    return {str(k): dict(v) for k, v in STAGE_METADATA["stages"].items()}


def load_delivery_stages(path: str | Path | None = None) -> dict[str, dict]:
    if path is None:
        return dict(_default_delivery_stages())
    with Path(path).open(encoding="utf-8") as handle:
        data = _yaml().safe_load(handle) or {}
    mapping = data.get("stages")
    if not isinstance(mapping, dict):
        raise ValueError("stages.yaml: 'stages' must be a mapping")
    return mapping


def validate_manifest_offline(manifest: Any) -> list[str]:
    return list(manifest.validate_offline())


__all__ = [
    "GATE_EXEMPT_RE",
    "ScheduleError",
    "defanged_steps",
    "largest_gap",
    "load_delivery_stages",
    "load_workflow",
    "parse_github_time",
    "read_workflow",
    "validate_manifest_offline",
]
