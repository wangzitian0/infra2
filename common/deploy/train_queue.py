"""Shared release-train queue and timestamp helpers (#2394)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class QueueSummary:
    """Count and oldest item age for an unpromoted commit/PR queue."""

    count: int
    oldest_at: datetime | None
    oldest_age_hours: float


def parse_iso_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string (normalizing trailing ``Z`` to UTC)."""
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def summarize_queue(
    timestamps: Sequence[datetime],
    *,
    now: datetime,
) -> QueueSummary:
    """Return count, oldest timestamp, and non-negative age in hours (rounded to 0.1)."""
    if not timestamps:
        return QueueSummary(count=0, oldest_at=None, oldest_age_hours=0.0)
    oldest = min(timestamps)
    age_hours = max(0.0, round((now - oldest).total_seconds() / 3600.0, 1))
    return QueueSummary(
        count=len(timestamps),
        oldest_at=oldest,
        oldest_age_hours=age_hours,
    )


def compare_commits_gh(
    runner: Runner,
    root: Path,
    repo: str,
    base: str,
    head: str,
) -> tuple[int, list[datetime]]:
    """Return ``(total_commits, committer_times)`` of ``base...head`` via ``gh api``."""
    done = runner(
        [
            "gh",
            "api",
            f"repos/{repo}/compare/{base}...{head}",
            "--jq",
            "[.total_commits, [.commits[].commit.committer.date]]",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"gh api compare {repo} {base[:12]}...{head[:12]} failed: "
            f"{(done.stderr or '').strip()}"
        )
    total, dates = json.loads(done.stdout)
    return int(total), [parse_iso_timestamp(date) for date in dates]
