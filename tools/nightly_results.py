"""The last result of the nightly production checks, on the run page of a promotion.

A report for the person who approves it. It gates nothing: the workflow step that runs
it cannot fail the run.
"""

from __future__ import annotations

import os
import urllib.request
from datetime import UTC, datetime, timedelta

from common.deploy.github_api import get_json
from common.observability.scheduled_job_start import (
    REPOSITORY,
    WORKFLOW,
    Get,
    scheduled_runs,
)

#: (label, the ``ops-checks.yml`` job whose run is that check).
CHECKS = (
    (
        "scheduled App runtime audits",
        "Report scheduled App runtime audits and Canary verification",
    ),
    ("production e2e smoke", "e2e regressions smoke (production)"),
)
WINDOW = timedelta(days=3)


def report(get: Get, *, now: datetime) -> list[str]:
    """One Markdown line per check: the conclusion of its newest completed scheduled run."""
    found: dict[str, dict] = {}
    runs = scheduled_runs(
        get, now=now, repository=REPOSITORY, workflow=WORKFLOW, window=WINDOW
    )
    for run in sorted(runs, key=lambda r: str(r.get("created_at")), reverse=True):
        if len(found) == len(CHECKS):
            break
        if run.get("status") != "completed":
            continue
        jobs = get(f"/repos/{REPOSITORY}/actions/runs/{run['id']}/jobs?per_page=100")
        ran = {j["name"] for j in jobs["jobs"] if j.get("conclusion") != "skipped"}
        for label, job in CHECKS:
            if job in ran:
                found.setdefault(label, run)
    lines = []
    for label, _ in CHECKS:
        run = found.get(label)
        lines.append(
            f"- {label}: **{run['conclusion']}**, [run of {run['created_at']}]({run['html_url']})"
            if run
            else f"- {label}: no completed scheduled run in the last {WINDOW.days} days"
        )
    return lines


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")

    def get(path: str) -> object:
        return get_json(path, token, urllib.request.urlopen, "infra2-nightly-results")

    try:
        lines = report(get, now=datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001 - say that it was not read; never a result.
        lines = [f"- not read ({type(exc).__name__}: {exc})"]
    text = "\n".join(["## Nightly production checks", "", *lines, ""])
    print(text)
    if target := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
