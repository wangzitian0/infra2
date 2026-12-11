"""Unit tests for shared release-train queue helper (#2394)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from common.deploy.train_queue import (
    QueueSummary,
    compare_commits_gh,
    parse_iso_timestamp,
    summarize_queue,
)


def test_summarize_queue_handles_empty_and_oldest_age() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    assert summarize_queue([], now=now) == QueueSummary(0, None, 0.0)

    oldest = now - timedelta(hours=5, minutes=18)
    newer = now - timedelta(hours=1)
    future = now + timedelta(minutes=10)
    assert summarize_queue([newer, oldest], now=now) == QueueSummary(2, oldest, 5.3)
    assert summarize_queue([future], now=now) == QueueSummary(1, future, 0.0)


def test_parse_iso_timestamp_normalizes_utc_suffix() -> None:
    dt = parse_iso_timestamp("2026-12-11T10:30:00Z")
    assert dt == datetime(2026, 12, 11, 10, 30, tzinfo=timezone.utc)


def test_compare_commits_gh_parses_total_and_dates(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps([2, ["2026-12-11T08:00:00Z", "2026-12-11T09:00:00Z"]]),
            "",
        )

    total, dates = compare_commits_gh(runner, tmp_path, "o/r", "BASE123", "HEAD456")
    assert total == 2
    assert dates == [
        datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc),
    ]
    assert seen[0][:3] == ["gh", "api", "repos/o/r/compare/BASE123...HEAD456"]

    def failing(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "api error")

    with pytest.raises(RuntimeError, match="gh api compare o/r BASE123"):
        compare_commits_gh(failing, tmp_path, "o/r", "BASE123", "HEAD456")
