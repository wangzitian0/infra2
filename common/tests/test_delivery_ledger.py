"""The delivery ledger: one file for each run attempt (#2518 slice 1.1).

The replay is the Staging train of one release tag whose first attempt was red in
``operation`` and whose second attempt was green (run 48710018662). The payloads are the
answers of the GitHub API on 2026-12-17, cut to the fields that the ledger reads.
"""

from __future__ import annotations

import io
import json
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from common.observability import delivery_ledger as dl

REPO = "wangzitian0/infra2"
NOW = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
TRAIN = "reconcile-iac-inputs.yml"
RUN_ID = 48710018662
TAG = "v4.10.8"
ROOT = Path(__file__).resolve().parents[2]


def _run(**changes) -> dict:
    run = {
        "id": RUN_ID,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "display_title": f"Reconcile IaC Inputs (staging {TAG})",
        "head_branch": TAG,
        "head_sha": "1cd5a13a0b6093b7cbd35194f30f8ce75540548c",
        "created_at": "2026-12-11T04:00:41Z",
        "run_started_at": "2026-12-11T04:30:05Z",
        "updated_at": "2026-12-11T04:47:48Z",
    }
    return {**run, **changes}


ATTEMPT_1 = _run(
    run_attempt=1,
    conclusion="failure",
    run_started_at="2026-12-11T04:00:41Z",
    updated_at="2026-12-11T04:10:39Z",
)


def _job(name: str, conclusion: str, created: str, started: str, done: str) -> dict:
    day = "2026-12-11T"
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "created_at": day + created,
        "started_at": day + started,
        "completed_at": day + done,
    }


PRE, OPERATION, POST = (
    "pre (guards and upstream record)",
    "operation (deploy, smoke, marker)",
    "post (gate hooks and record)",
)
SYNC, ALERT = "sync-inputs (app release PR and SDK pin PR)", "alert and stage card"
JOBS_1 = [
    _job(PRE, "success", "04:00:42Z", "04:00:44Z", "04:01:07Z"),
    _job(SYNC, "skipped", "04:00:42Z", "04:00:42Z", "04:00:42Z"),
    _job(OPERATION, "failure", "04:01:07Z", "04:01:09Z", "04:10:20Z"),
    _job(ALERT, "success", "04:10:20Z", "04:10:22Z", "04:10:38Z"),
    _job(POST, "skipped", "04:10:20Z", "04:10:20Z", "04:10:20Z"),
]
# A rerun of the failed jobs lists the job that it did not run again with its first times.
JOBS_2 = [
    _job(OPERATION, "success", "04:30:08Z", "04:30:10Z", "04:45:46Z"),
    _job(PRE, "success", "04:30:08Z", "04:00:44Z", "04:01:07Z"),
    _job(SYNC, "skipped", "04:30:15Z", "04:30:15Z", "04:00:42Z"),
    _job(POST, "success", "04:45:46Z", "04:45:49Z", "04:47:17Z"),
    _job(ALERT, "success", "04:47:17Z", "04:47:19Z", "04:47:48Z"),
]


def _record(phase: str, started: str, finished: str, checks: dict[str, bool]) -> dict:
    return {
        "schema": 1,
        "env": "staging.release_validation",
        "phase": phase,
        "subject": f"tag:{TAG}",
        "ref": f"refs/tags/{TAG}",
        "event": "tag",
        "run_url": f"https://github.com/{REPO}/actions/runs/{RUN_ID}",
        "started_at": f"2026-12-11T{started}",
        "finished_at": f"2026-12-11T{finished}",
        "checks": [
            {"name": name, "ok": ok, "detail": "", "seconds": 1.0, "skipped": False}
            for name, ok in checks.items()
        ],
        "units": ["infra:platform/todo", "app:truealpha/app"],
        "uncovered": [],
        "verdict": "pass" if all(checks.values()) else "fail",
    }


RECORD_PRE = _record("pre", "04:00:56Z", "04:01:03Z", {"contract": True})
RECORD_OPERATION = _record(
    "operation", "04:30:40Z", "04:45:40Z", {"staging:truealpha/app": True}
)
RECORD_POST = _record(
    "post", "04:46:30Z", "04:47:11Z", {"truealpha/app:staging_gate": True}
)
RECORD_OPERATION_RED = _record(
    "operation", "04:01:30Z", "04:10:15Z", {"staging:truealpha/app": False}
)


def _name(record: dict) -> str:
    return (
        f"stage-{record['env']}-{record['phase']}-{record['subject'].replace(':', '-')}"
    )


def _zip(*records: dict) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for record in records:
            archive.writestr(f"{_name(record)}.json", json.dumps(record))
    return data.getvalue()


class Github:
    """The answers of the API by path. A run list answers its first page only."""

    def __init__(self, runs: dict[str, list[dict]], artifacts: dict[str, bytes]):
        self.calls: list[str] = []
        self.zips: dict[str, bytes] = {}
        listed = []
        for number, (name, body) in enumerate(artifacts.items(), start=1):
            self.zips[f"/repos/{REPO}/actions/artifacts/{number}/zip"] = body
            listed.append({"id": number, "name": name, "expired": False})
        base = f"/repos/{REPO}/actions"
        self.json: dict[str, object] = {
            f"{base}/runs/{RUN_ID}/attempts/1": ATTEMPT_1,
            f"{base}/runs/{RUN_ID}/attempts/1/jobs": {"jobs": JOBS_1},
            f"{base}/runs/{RUN_ID}/attempts/2/jobs": {"jobs": JOBS_2},
            f"{base}/runs/{RUN_ID}/artifacts": {"artifacts": listed},
        }
        for workflow in dl.WORKFLOWS:
            self.json[f"{base}/workflows/{workflow}/runs"] = {
                "workflow_runs": runs.get(workflow, [])
            }

    def __call__(self, request, timeout: float = 0):
        path = request.full_url.removeprefix("https://api.github.com").split("?")[0]
        self.calls.append(path)
        if path in self.zips:
            return io.BytesIO(self.zips[path])
        return io.BytesIO(json.dumps(self.json[path]).encode())


STAGE_ARTIFACTS = {
    _name(RECORD_PRE): _zip(RECORD_PRE),
    _name(RECORD_OPERATION): _zip(RECORD_OPERATION),
    _name(RECORD_POST): _zip(RECORD_POST),
}


def _harvest(github: Github, **options) -> dict[str, dict]:
    return dl.harvest(REPO, "token", now=NOW, opener=github, **options)


def test_a_rerun_train_gives_one_file_for_each_attempt() -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = (
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-1.json",
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-2.json",
    )
    assert sorted(entries) == [first, second]
    one, two = entries[first], entries[second]
    assert (one["run_attempt"], one["conclusion"]) == (1, "failure")
    assert (two["run_attempt"], two["conclusion"]) == (2, "success")
    assert one["run_created_at"] == two["run_created_at"] == "2026-12-11T04:00:41Z"
    assert (one["started_at"], one["finished_at"]) == (
        "2026-12-11T04:00:41Z",
        "2026-12-11T04:10:38Z",
    )
    assert (two["started_at"], two["finished_at"]) == (
        "2026-12-11T04:30:05Z",
        "2026-12-11T04:47:48Z",
    )
    assert (
        one["run_url"] == f"https://github.com/{REPO}/actions/runs/{RUN_ID}/attempts/1"
    )
    assert {"schema", "workflow", "event", "title", "head_branch", "head_sha"} <= set(
        one
    )
    assert (one["schema"], one["workflow"], one["event"]) == (dl.SCHEMA, TRAIN, "push")


def test_queue_seconds_are_the_wait_before_the_first_job_of_the_attempt() -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    one, two = (entries[path] for path in sorted(entries))
    assert (one["queue_seconds"], two["queue_seconds"]) == (3.0, 5.0)
    jobs = {job["name"]: job for job in two["jobs"]}
    # The rerun did not run `pre` again: its row is carried, and it has no queue time.
    assert jobs[PRE] == {
        "name": PRE,
        "conclusion": "success",
        "fresh": False,
        "queue_seconds": None,
        "seconds": 23.0,
    }
    assert jobs[OPERATION] == {
        "name": OPERATION,
        "conclusion": "success",
        "fresh": True,
        "queue_seconds": 2.0,
        "seconds": 936.0,
    }
    assert jobs[SYNC]["conclusion"] == "skipped" and jobs[SYNC]["queue_seconds"] is None


def test_without_an_attempt_artifact_the_first_attempt_keeps_what_was_not_replaced() -> (
    None
):
    """The upload of attempt 2 replaced the operation record of attempt 1."""
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    one, two = (entries[path] for path in sorted(entries))
    assert [(r["record"]["phase"], r["fresh"]) for r in one["records"]] == [
        ("pre", True)
    ]
    assert one["records_complete"] is False
    assert [(r["record"]["phase"], r["fresh"]) for r in two["records"]] == [
        ("pre", False),
        ("operation", True),
        ("post", True),
    ]
    assert two["records_complete"] is True
    assert two["records"][1]["record"] == RECORD_OPERATION


def test_an_attempt_artifact_keeps_the_records_that_a_rerun_replaces() -> None:
    artifacts = {
        **STAGE_ARTIFACTS,
        dl.attempt_artifact(RUN_ID, 1): _zip(RECORD_PRE, RECORD_OPERATION_RED),
        dl.attempt_artifact(RUN_ID, 2): _zip(RECORD_PRE, RECORD_OPERATION, RECORD_POST),
    }
    github = Github({TRAIN: [_run()]}, artifacts)
    one, two = (entry for _, entry in sorted(_harvest(github).items()))
    assert [(r["record"]["phase"], r["record"]["verdict"]) for r in one["records"]] == [
        ("pre", "pass"),
        ("operation", "fail"),
    ]
    assert one["records_complete"] is True and two["records_complete"] is True
    assert [r["fresh"] for r in two["records"]] == [False, True, True]
    # One download for each attempt; the three stage artifacts are not read.
    assert sum(call.endswith("/zip") for call in github.calls) == 2


def test_an_entry_that_the_ledger_holds_is_not_read_again() -> None:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    held = set(_harvest(github))
    again = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    assert _harvest(again, present=held) == {}
    assert again.calls == [
        f"/repos/{REPO}/actions/workflows/{workflow}/runs" for workflow in dl.WORKFLOWS
    ]


def test_a_harvest_takes_the_newest_attempts_up_to_its_limit() -> None:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    entries = _harvest(github, max_attempts=1)
    assert [entry["run_attempt"] for entry in entries.values()] == [2]


def test_a_run_that_is_not_finished_gives_only_its_finished_attempts() -> None:
    running = _run(status="in_progress", conclusion=None)
    entries = _harvest(Github({TRAIN: [running]}, STAGE_ARTIFACTS))
    assert [entry["run_attempt"] for entry in entries.values()] == [1]


def test_a_scheduled_sync_run_and_an_old_run_are_not_stage_runs() -> None:
    runs = [
        _run(id=1, run_attempt=1, event="schedule"),
        _run(id=2, run_attempt=1, created_at="2026-11-01T00:00:00Z"),
    ]
    github = Github({TRAIN: runs}, {})
    assert _harvest(github) == {}
    assert not [call for call in github.calls if "/attempts/" in call]


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A clone whose ``origin`` is an empty bare repository."""
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    _git(tmp_path, "init", "--quiet", "--bare", str(origin))
    _git(tmp_path, "init", "--quiet", str(clone))
    _git(clone, "remote", "add", "origin", str(origin))
    return clone


def test_publish_creates_the_branch_and_then_adds_to_it(checkout: Path) -> None:
    assert dl.ledger_tip(checkout) is None
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = sorted(entries)

    one = dl.publish(checkout, {first: entries[first]}, tip=None)
    assert dl.ledger_tip(checkout) == one
    assert dl.ledger_paths(checkout, one) == {first}

    two = dl.publish(checkout, {second: entries[second]}, tip=one)
    assert dl.ledger_tip(checkout) == two
    assert dl.ledger_paths(checkout, two) == {first, second}
    assert _git(checkout, "rev-list", "--count", two) == "2"
    assert list(dl.read_entries(checkout, two)) == [entries[first], entries[second]]
    # The branch holds the ledger only, and the checkout keeps its own index and branch.
    assert _git(checkout, "ls-tree", "--name-only", two) == "README.md\nruns"
    assert _git(checkout, "status", "--porcelain") == ""


def test_publish_refuses_a_tip_that_moved(checkout: Path) -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = sorted(entries)
    one = dl.publish(checkout, {first: entries[first]}, tip=None)
    dl.publish(checkout, {second: entries[second]}, tip=one)
    other = second.replace("-2.json", "-3.json")
    with pytest.raises(subprocess.CalledProcessError):
        dl.publish(checkout, {other: entries[second]}, tip=one)
    assert dl.ledger_paths(checkout, dl.ledger_tip(checkout)) == {first, second}


def test_the_alert_job_keeps_one_artifact_for_each_attempt() -> None:
    """A rerun replaces a stage record (`overwrite: true`); this artifact has no such key."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows" / TRAIN).read_text(encoding="utf-8")
    )
    uploads = [
        step["with"]
        for step in workflow["jobs"]["alert"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert [upload["name"] for upload in uploads] == [
        dl.attempt_artifact("${{ github.run_id }}", "${{ github.run_attempt }}")
    ]
    assert "overwrite" not in uploads[0]
