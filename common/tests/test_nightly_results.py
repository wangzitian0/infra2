"""The nightly results that a promotion shows its approver."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml

from tools import nightly_results as nr

ROOT = Path(__file__).resolve().parents[2]
AUDIT, SMOKE = (job for _, job in nr.CHECKS)


def _get(runs: dict[int, tuple[str, str, dict[str, str]]]):
    """``{id: (status, conclusion, {job: conclusion})}``; a higher id is newer."""

    def get(path: str) -> object:
        if "/jobs" in path:
            jobs = runs[int(path.split("/runs/")[1].split("/")[0])][2]
            return {"jobs": [{"name": n, "conclusion": c} for n, c in jobs.items()]}
        return {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": status,
                    "conclusion": conclusion,
                    "created_at": f"2026-12-{run_id:02d}T00:00:00Z",
                    "html_url": f"https://example.test/{run_id}",
                }
                for run_id, (status, conclusion, _) in runs.items()
            ]
        }

    return get


def test_each_check_reports_its_newest_completed_run_that_ran_the_job() -> None:
    lines = nr.report(
        _get(
            {
                1: ("completed", "success", {AUDIT: "success"}),
                2: ("completed", "failure", {AUDIT: "failure", SMOKE: "skipped"}),
                3: ("completed", "success", {AUDIT: "skipped", SMOKE: "success"}),
                4: ("in_progress", "", {SMOKE: ""}),
            }
        ),
        now=datetime(2026, 12, 5, tzinfo=UTC),
    )

    assert lines == [
        "- scheduled App runtime audits: **failure**, "
        "[run of 2026-12-02T00:00:00Z](https://example.test/2)",
        "- production e2e smoke: **success**, "
        "[run of 2026-12-03T00:00:00Z](https://example.test/3)",
    ]


def test_a_check_without_a_run_and_a_failed_read_are_said_so(
    tmp_path, monkeypatch
) -> None:
    lines = nr.report(_get({}), now=datetime(2026, 12, 5, tzinfo=UTC))
    assert [line.split(": ", 1)[1] for line in lines] == [
        "no completed scheduled run in the last 3 days"
    ] * 2

    def broken(*_args, **_kwargs):
        raise TimeoutError("slow")

    summary = tmp_path / "summary.md"
    monkeypatch.setattr(nr, "get_json", broken)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert nr.main() == 0
    assert "- not read (TimeoutError: slow)" in summary.read_text()


def test_the_named_jobs_exist_in_ops_checks() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ops-checks.yml").read_text(encoding="utf-8")
    )
    names = {job.get("name") for job in workflow["jobs"].values()}
    assert {job for _, job in nr.CHECKS} <= names
