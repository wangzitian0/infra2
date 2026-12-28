"""The delivery ledger: one file for each run attempt (#2518 slice 1.1).

The replay is the Staging train of one release tag whose first attempt was red in
``operation`` and whose second attempt was green (run 48710018662). The payloads are the
answers of the GitHub API on 2026-12-17, cut to the fields that the ledger reads.
"""

from __future__ import annotations

import io
import json
import subprocess
import urllib.error
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from common.delivery import ledger as dl
from common.deploy.dependencies import match_changed_services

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

    def __init__(
        self,
        runs: dict[str, list[dict]],
        artifacts: dict[str, bytes],
        expired: tuple[str, ...] = (),
    ):
        self.calls: list[str] = []
        self.queries: list[str] = []
        self.zips: dict[str, bytes] = {}
        listed = []
        for number, (name, body) in enumerate(artifacts.items(), start=1):
            self.zips[f"/repos/{REPO}/actions/artifacts/{number}/zip"] = body
            listed.append({"id": number, "name": name, "expired": name in expired})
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
        path, _, query = request.full_url.removeprefix(
            "https://api.github.com"
        ).partition("?")
        self.calls.append(path)
        self.queries.append(query)
        if path in self.zips:
            return io.BytesIO(self.zips[path])
        return io.BytesIO(json.dumps(self.json[path]).encode())


STAGE_ARTIFACTS = {
    _name(RECORD_PRE): _zip(RECORD_PRE),
    _name(RECORD_OPERATION): _zip(RECORD_OPERATION),
    _name(RECORD_POST): _zip(RECORD_POST),
}


def _harvest(github: Github, **options) -> dict[str, dict]:
    return dl.harvest(REPO, "token", now=NOW, opener=github, **options).entries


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
    # The carried skipped job has a new start and its first end: it has no duration.
    assert jobs[SYNC]["seconds"] is None
    assert all(job["seconds"] is None or job["seconds"] >= 0 for job in two["jobs"])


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


def test_a_marker_artifact_that_expired_leaves_the_records_complete() -> None:
    """A Preview check uploads a marker that lives 1 day; it holds no stage record."""
    artifacts = {**STAGE_ARTIFACTS, "preview-start-1cd5a13a": b"not a zip"}
    github = Github({TRAIN: [_run()]}, artifacts, expired=("preview-start-1cd5a13a",))
    one, two = (entry for _, entry in sorted(_harvest(github).items()))
    assert (one["records_complete"], two["records_complete"]) == (False, True)
    assert len(two["records"]) == 3
    assert sum(call.endswith("/zip") for call in github.calls) == 3


def test_an_attempt_that_cannot_be_read_does_not_hold_the_others() -> None:
    artifacts = {
        **STAGE_ARTIFACTS,
        dl.attempt_artifact(RUN_ID, 1): _zip(RECORD_PRE, RECORD_OPERATION_RED),
        dl.attempt_artifact(RUN_ID, 2): b"not a zip",
    }
    found = dl.harvest(
        REPO, "token", now=NOW, opener=Github({TRAIN: [_run()]}, artifacts)
    )
    first, second = (
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-1.json",
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-2.json",
    )
    assert list(found.entries) == [first]
    assert list(found.skipped) == [second] and "BadZipFile" in found.skipped[second]
    assert found.left == 0


def test_a_stage_artifact_that_expired_is_not_downloaded() -> None:
    expired = _name(RECORD_POST)
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS, expired=(expired,))
    second = _harvest(github, max_attempts=1).popitem()[1]
    assert [item["record"]["phase"] for item in second["records"]] == [
        "pre",
        "operation",
    ]
    assert sum(call.endswith("/zip") for call in github.calls) == 2


def _refused(github: Github, part: str, code: int, headers: dict[str, str]):
    """An opener that answers ``code`` to each call whose address holds ``part``."""

    def opener(request, timeout: float = 0):
        if part in request.full_url:
            raise urllib.error.HTTPError(request.full_url, code, "no", headers, None)
        return github(request, timeout)

    return opener


@pytest.mark.parametrize(
    ("code", "headers"),
    [
        (429, {}),
        (403, {"x-ratelimit-remaining": "0"}),
        (403, {"retry-after": "60"}),
    ],
)
def test_a_rate_limit_ends_the_harvest(code: int, headers: dict[str, str]) -> None:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    found = dl.harvest(
        REPO, "token", now=NOW, opener=_refused(github, "/jobs", code, headers)
    )
    second = f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-2.json"
    assert (found.entries, list(found.skipped), found.left) == ({}, [second], 1)
    assert str(code) in found.skipped[second]
    # The first attempt was not started: no call names it.
    assert not [call for call in github.calls if "/attempts/1" in call]


@pytest.mark.parametrize(
    ("code", "headers"),
    [(403, {}), (403, {"x-ratelimit-remaining": "4000"}), (404, {}), (500, {})],
)
def test_a_refusal_that_is_no_rate_limit_skips_one_attempt_only(
    code: int, headers: dict[str, str]
) -> None:
    """A 403 of one file is not a rate limit: the older attempts are still read."""
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    found = dl.harvest(
        REPO,
        "token",
        now=NOW,
        opener=_refused(github, "/attempts/2/jobs", code, headers),
    )
    first, second = (
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-1.json",
        f"runs/reconcile-iac-inputs/2026/12/{RUN_ID}-2.json",
    )
    assert (list(found.entries), list(found.skipped), found.left) == (
        [first],
        [second],
        0,
    )


def test_a_harvest_stops_at_its_time_budget_and_keeps_what_it_has() -> None:
    ticks = iter(range(0, 1000, 100))
    found = dl.harvest(
        REPO,
        "token",
        now=NOW,
        opener=Github({TRAIN: [_run()]}, STAGE_ARTIFACTS),
        budget_seconds=150,
        clock=lambda: float(next(ticks)),
    )
    assert [entry["run_attempt"] for entry in found.entries.values()] == [2]
    assert (found.skipped, found.left) == ({}, 1)


def test_an_entry_that_the_ledger_holds_is_not_read_again() -> None:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    held = set(_harvest(github))
    again = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    assert _harvest(again, present=held) == {}
    assert again.calls == [
        f"/repos/{REPO}/actions/workflows/{workflow}/runs" for workflow in dl.WORKFLOWS
    ]


def test_a_lost_dispatch_loses_nothing_the_next_harvest_does_not_take() -> None:
    """The workflow has no schedule (#2517). The next harvest lists every run of the window
    and builds each finished attempt that the branch lacks: the attempt whose own dispatch was
    lost or replaced comes with the attempt of the new dispatch."""
    run = _run()
    first = dl.entry_path(TRAIN, run["created_at"], run["id"], 1)
    second = dl.entry_path(TRAIN, run["created_at"], run["id"], 2)
    found = dl.harvest(
        REPO,
        "token",
        now=NOW,
        opener=Github({TRAIN: [run]}, STAGE_ARTIFACTS),
        present={second},
    )
    assert set(found.entries) == {first} and found.left == 0
    # The run list is the window and nothing else: it names no branch and no event, so a run of
    # a release tag is taken by the next harvest like any run.
    github = Github({TRAIN: [run]}, STAGE_ARTIFACTS)
    _harvest(github)
    listed = {
        query
        for call, query in zip(github.calls, github.queries)
        if "/workflows/" in call
    }
    assert listed == {"per_page=100&created=%3E%3D2026-12-03&page=1"}


def test_a_harvest_takes_the_newest_attempts_up_to_its_limit() -> None:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    entries = _harvest(github, max_attempts=1)
    assert [entry["run_attempt"] for entry in entries.values()] == [2]


def test_a_run_that_is_not_finished_gives_only_its_finished_attempts() -> None:
    running = _run(status="in_progress", conclusion=None)
    entries = _harvest(Github({TRAIN: [running]}, STAGE_ARTIFACTS))
    assert [entry["run_attempt"] for entry in entries.values()] == [1]


def test_a_dispatched_sync_run_is_not_a_stage_run_and_each_train_dispatch_is() -> None:
    sync, train, promotion = (
        _run(
            id=number,
            run_attempt=1,
            event="workflow_dispatch",
            conclusion="failure",
            display_title=f"Reconcile IaC Inputs ({title})",
        )
        for number, title in enumerate(
            ("sync main", f"staging {TAG}", f"PROD {TAG}"), start=1
        )
    )
    github = Github({TRAIN: [sync, train, promotion]}, {})
    found = dl.harvest(REPO, "token", now=NOW, opener=github)
    # The fake knows no jobs of these runs: a run that the harvest reads is skipped by name.
    assert sorted(found.skipped) == [
        f"runs/reconcile-iac-inputs/2026/12/{number}-1.json" for number in (2, 3)
    ]
    assert not [call for call in github.calls if "/runs/1/" in call]


def test_a_scheduled_sync_run_and_an_old_run_are_not_stage_runs() -> None:
    runs = [
        _run(id=1, run_attempt=1, event="schedule"),
        _run(id=2, run_attempt=1, created_at="2026-11-01T00:00:00Z"),
    ]
    github = Github({TRAIN: runs}, {})
    assert _harvest(github) == {}
    assert not [call for call in github.calls if "/attempts/" in call]
    # The run list is asked for the window only: 14 days before 2026-12-17.
    assert set(github.queries) == {"per_page=100&created=%3E%3D2026-12-03&page=1"}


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
    # The push writes one ref and no other.
    origin = checkout.parent / "origin.git"
    assert _git(origin, "for-each-ref", "--format=%(refname)") == (
        "refs/heads/delivery-ledger"
    )


def test_publish_adds_to_a_branch_whose_earlier_blobs_the_checkout_lacks(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job clones with ``filter: blob:none``: it holds the trees and no earlier entry."""
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = sorted(entries)
    one = dl.publish(checkout, {first: entries[first]}, tip=None)
    origin, partial = checkout.parent / "origin.git", checkout.parent / "partial"
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(
        checkout.parent,
        "clone",
        "--quiet",
        "--no-checkout",
        "--filter=blob:none",
        origin.as_uri(),
        str(partial),
    )
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "1")

    def missing() -> int:
        listed = _git(partial, "rev-list", "--objects", "--missing=print", "--all")
        return sum(line.startswith("?") for line in listed.splitlines())

    assert dl.ledger_tip(partial) == one and missing() == 2
    two = dl.publish(partial, {second: entries[second]}, tip=one)
    assert dl.ledger_paths(partial, two) == {first, second}
    assert _git(origin, "rev-parse", "refs/heads/delivery-ledger") == two
    assert missing() == 2


def test_read_entries_fetches_nothing_when_it_may_not(checkout: Path) -> None:
    """In a clone made with a blob filter, git fetches an entry on demand, one fetch each."""
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    one = dl.publish(checkout, entries, tip=None)
    origin, partial = checkout.parent / "origin.git", checkout.parent / "partial"
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(
        checkout.parent, "clone", "--quiet", "--no-checkout", "--filter=blob:none",
        origin.as_uri(), str(partial),
    )  # fmt: skip
    assert dl.ledger_tip(partial) == one
    with pytest.raises(ValueError, match="not a file of this clone"):
        list(dl.read_entries(partial, one, lazy=False))
    assert list(dl.read_entries(partial, one)) == [entries[p] for p in sorted(entries)]


def test_read_window_fetches_once_and_keeps_the_runs_since_a_time(
    checkout: Path,
) -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    since = NOW - timedelta(days=14)
    empty = dl.read_window(checkout, since)
    assert (empty.tip, empty.entries, empty.newest) == ("", (), "")
    # The remote has no such branch: the fetch fails, and the note says so.
    assert empty.git_reads == 1 and "the ledger was not fetched" in empty.notes[0]

    tip = dl.publish(checkout, entries, tip=None)
    _git(checkout, "update-ref", "-d", dl.TRACKING)
    assert dl.read_window(checkout, since, fetch=False).tip == ""
    window = dl.read_window(checkout, since)
    assert (window.tip, window.notes, window.git_reads) == (tip, (), 1)
    assert list(window.entries) == [entries[p] for p in sorted(entries)]
    assert window.newest == max(e["finished_at"] for e in entries.values())
    local = dl.read_window(checkout, since, fetch=False)
    assert (local.tip, len(local.entries), local.git_reads) == (tip, 2, 0)
    # A run that was created before the time is left out, in the same month too.
    later = dl.read_window(checkout, NOW + timedelta(hours=1), fetch=False)
    assert later.entries == ()


def test_read_window_leaves_out_the_run_of_a_branch_that_is_no_delivery(
    checkout: Path,
) -> None:
    """A dispatch on a feature branch tries the code of that branch: no reader counts it."""
    held = next(iter(_harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)).values()))

    def on(run_id: int, branch: str) -> tuple[str, dict]:
        entry = {**held, "run_id": run_id, "run_attempt": 1, "head_branch": branch}
        path = dl.entry_path(entry["workflow"], entry["run_created_at"], run_id, 1)
        return path, entry

    # The promotion of a release that was dispatched on its tag is a delivery.
    entries = dict([on(1, "fix/try-a-gate"), on(2, "v4.10.17"), on(3, "main")])
    dl.publish(checkout, entries, tip=None)
    window = dl.read_window(checkout, NOW - timedelta(days=14))
    assert sorted(entry["head_branch"] for entry in window.entries) == [
        "main",
        "v4.10.17",
    ]
    assert not dl.on_delivery_ref({"head_branch": "v4.10.17-rc1"})
    assert not dl.on_delivery_ref({})


def test_an_entry_that_cannot_be_read_is_a_note_and_not_an_error(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dl.publish(checkout, _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)), tip=None)

    def broken(*_args, **_options):
        raise ValueError("runs/x.json: not a file of this clone")

    monkeypatch.setattr(dl, "read_entries", broken)
    window = dl.read_window(checkout, NOW - timedelta(days=14))
    assert window.entries == () and window.tip
    assert window.notes == (
        "the ledger entries were not read (ValueError: runs/x.json: not a file of this clone)",
    )


def test_run_records_are_the_records_after_the_newest_attempt_of_each_run() -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = (entries[p] for p in sorted(entries))
    assert [e["run_attempt"] for e in dl.newest_attempts([second, first])] == [2]
    records = dl.run_records([first, second])
    # The second attempt carries ``pre`` and wrote ``operation`` and ``post`` again.
    assert [(r["phase"], r["verdict"]) for r in records] == [
        ("pre", "pass"),
        ("operation", "pass"),
        ("post", "pass"),
    ]
    # A record names its run, not its attempt: a reader groups the records of a run by it.
    assert {r["run_url"] for r in records} == {
        f"https://github.com/{REPO}/actions/runs/{RUN_ID}"
    }
    # A record is a copy: a reader that changes it does not change the entry.
    records[0]["verdict"] = "changed"
    assert second["records"][0]["record"]["verdict"] == "pass"


def test_publish_refuses_a_tip_that_moved(checkout: Path) -> None:
    entries = _harvest(Github({TRAIN: [_run()]}, STAGE_ARTIFACTS))
    first, second = sorted(entries)
    one = dl.publish(checkout, {first: entries[first]}, tip=None)
    dl.publish(checkout, {second: entries[second]}, tip=one)
    other = second.replace("-2.json", "-3.json")
    with pytest.raises(subprocess.CalledProcessError):
        dl.publish(checkout, {other: entries[second]}, tip=one)
    assert dl.ledger_paths(checkout, dl.ledger_tip(checkout)) == {first, second}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Github:
    github = Github({TRAIN: [_run()]}, STAGE_ARTIFACTS)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(dl, "open_url", github)
    return github


def test_the_command_publishes_and_a_dry_run_pushes_nothing(
    checkout: Path, api: Github, capsys: pytest.CaptureFixture[str]
) -> None:
    command = ["--checkout", str(checkout), "--window-days", "36500"]
    assert dl.main([*command, "--dry-run"]) == 0
    assert dl.ledger_tip(checkout) is None
    assert "2 new run attempts, 0 skipped, 0 left" in capsys.readouterr().out

    assert dl.main(command) == 0
    assert len(dl.ledger_paths(checkout, dl.ledger_tip(checkout))) == 2
    assert dl.main(command) == 0
    assert "0 new run attempts, 0 skipped, 0 left, 3 API calls" in (
        capsys.readouterr().out
    )


def test_the_command_fails_when_it_skipped_an_attempt_or_has_no_token(
    checkout: Path, api: Github, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    api.zips = {path: b"not a zip" for path in api.zips}
    assert dl.main(["--checkout", str(checkout), "--window-days", "36500"]) == 1
    assert f"skipped runs/reconcile-iac-inputs/2026/12/{RUN_ID}-2.json: BadZipFile" in (
        capsys.readouterr().err
    )
    assert dl.ledger_tip(checkout) is None
    monkeypatch.delenv("GITHUB_TOKEN")
    assert dl.main(["--checkout", str(checkout)]) == 2


def _train() -> dict:
    return yaml.safe_load(
        (ROOT / ".github/workflows" / TRAIN).read_text(encoding="utf-8")
    )


def test_the_alert_job_keeps_one_artifact_for_each_attempt() -> None:
    """A rerun replaces a stage record (`overwrite: true`); this artifact has no such key."""
    uploads = [
        step
        for step in _train()["jobs"]["alert"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert [upload["with"]["name"] for upload in uploads] == [
        dl.attempt_artifact("${{ github.run_id }}", "${{ github.run_attempt }}")
    ]
    assert "overwrite" not in uploads[0]["with"]
    # The artifact lives as long as the window of a harvest.
    assert uploads[0]["with"]["retention-days"] == dl.WINDOW_DAYS
    assert (
        uploads[0]["continue-on-error"] is True and uploads[0]["timeout-minutes"] == 2
    )


def test_the_ledger_has_one_writer() -> None:
    """The job ``sync-inputs`` harvested the ledger every 4 hours; ``delivery-ledger.yml`` is
    the only writer now (#2517). A second writer races the first on the branch. Every way into
    the writer counts: the command, the module, the branch ref, in a workflow or an action."""
    ways = (
        "tools.delivery_ledger",
        "tools/delivery_ledger",
        "common.delivery.ledger",
        "common/delivery/ledger",
        "refs/heads/delivery-ledger",
        ":delivery-ledger",
    )
    github = ROOT / ".github"
    writers = [
        str(path.relative_to(github))
        for path in sorted(github.rglob("*"))
        if path.suffix in {".yml", ".yaml"}
        and any(way in path.read_text(encoding="utf-8") for way in ways)
    ]
    assert writers == ["workflows/delivery-ledger.yml"]
    train = (github / "workflows" / TRAIN).read_text(encoding="utf-8")
    assert "Harvest the delivery ledger" not in train
    # The train still uploads the artifact of each attempt that the harvest reads.
    assert "delivery-ledger-${{ github.run_id }}" in train


def _run_harvest_step(
    tmp_path: Path, outputs: list[tuple[int, str]]
) -> tuple[int, list[str]]:
    """Run the ``run`` text of the harvest step with a stub ``python`` that answers from
    ``outputs`` (exit code, text) in turn, and stubs for ``git`` and ``sleep``."""
    ledger = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "delivery-ledger.yml").read_text()
    )
    script = ledger["jobs"]["harvest"]["steps"][-1]["run"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for number, (code, text) in enumerate(outputs):
        (tmp_path / f"out{number}").write_text(text + "\n")
        (tmp_path / f"rc{number}").write_text(str(code))
    stub = (
        "#!/bin/bash\n"
        f'n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/n"\n'
        f'echo "$@" >> "{tmp_path}/calls"\n'
        f'cat "{tmp_path}/out$n"; exit "$(cat "{tmp_path}/rc$n")"\n'
    )
    (bin_dir / "python").write_text(stub)
    for name in ("git", "sleep"):
        (bin_dir / name).write_text("#!/bin/bash\nexit 0\n")
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", "-e", "-c", script],  # `bash -e {0}`: the shell of a step
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_TOKEN": "x",
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    calls = (
        (tmp_path / "calls").read_text().splitlines()
        if (tmp_path / "calls").exists()
        else []
    )
    return done.returncode, calls


SUMMARY = "delivery ledger: {new} new run attempts, 0 skipped, {left} left, 353 API calls, tip abc"


def test_the_step_reads_the_attempts_left_from_the_real_summary_line(
    tmp_path: Path,
    checkout: Path,
    api: Github,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The line is printed by ``dl.main``, one attempt of two at a time: the step finds
    ``1 left`` in it and runs a second round, and finds ``0 left`` in the second and stops."""
    command = ["--checkout", str(checkout), "--window-days", "36500", "--dry-run"]
    assert dl.main([*command, "--max-attempts", "1"]) == 0
    first = capsys.readouterr().out.strip().splitlines()[-1]
    assert ", 1 left," in first
    assert dl.main(command) == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert ", 0 left," in last
    code, calls = _run_harvest_step(tmp_path, [(0, first), (0, last)])
    assert code == 0 and len(calls) == 2


def test_the_harvest_step_runs_again_while_attempts_are_left(tmp_path: Path) -> None:
    """Without a schedule the attempts left after one harvest (at most 100 are built) must
    not wait for the next event: the backlog of 170 attempts on 2026-12-18 took two rounds."""
    code, calls = _run_harvest_step(
        tmp_path,
        [
            (0, SUMMARY.format(new=100, left=70)),
            (0, SUMMARY.format(new=70, left=0)),
        ],
    )
    assert code == 0 and len(calls) == 2


def test_the_harvest_step_stops_at_two_rounds_and_succeeds_with_attempts_left(
    tmp_path: Path,
) -> None:
    """Two rounds are about 700 of the 1,000 requests an hour of the token (353 calls for 100
    attempts, run 50247792450); a larger backlog waits for the next dispatch, with a warning."""
    code, calls = _run_harvest_step(
        tmp_path, [(0, SUMMARY.format(new=100, left=900))] * 5
    )
    assert code == 0 and len(calls) == 2


def test_the_harvest_step_retries_a_failed_round_three_times_and_then_fails(
    tmp_path: Path,
) -> None:
    code, calls = _run_harvest_step(tmp_path, [(1, "skipped one attempt")] * 5)
    assert code == 1 and len(calls) == 3
    # A failed round that a later round repairs is a green step.
    again = tmp_path / "again"
    again.mkdir()
    code, calls = _run_harvest_step(
        again, [(1, "x"), (0, SUMMARY.format(new=3, left=0))]
    )
    assert code == 0 and len(calls) == 2


def test_a_change_of_the_ledger_redeploys_no_service() -> None:
    paths = [
        "common/delivery/ledger.py",
        "common/delivery/board.py",
        "tools/delivery_ledger.py",
    ]
    assert all((ROOT / path).is_file() for path in paths)
    assert match_changed_services(paths) == set()


def test_the_ledger_workflow_is_dispatched_and_runs_on_main_only() -> None:
    """The last job of each run that writes stage records dispatches the ledger with its run
    id (#2517). The trigger is ``workflow_dispatch`` only: ``workflow_run`` started no run for
    the Preview checks 50247424404 and 50249642843, and there is no schedule. The job holds a
    bot token, runs on ``main`` only, and puts nothing of its input into a script."""
    workflows = ROOT / ".github" / "workflows"
    text = (workflows / "delivery-ledger.yml").read_text()
    ledger = yaml.safe_load(text)
    assert "workflow_run" not in text.replace("`workflow_run`", "")
    assert set(ledger["on"]) == {"workflow_dispatch"}
    inputs = ledger["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"run_id"}
    assert (
        inputs["run_id"]["type"] == "string" and inputs["run_id"]["required"] is False
    )

    assert ledger["permissions"] == {"contents": "read", "actions": "read"}
    # One harvest at a time; the next one reads what the one before it left.
    assert ledger["concurrency"] == {
        "group": "delivery-ledger",
        "cancel-in-progress": False,
    }
    assert set(ledger["jobs"]) == {"harvest"}
    job = ledger["jobs"]["harvest"]
    # A dispatch from another ref would run that ref's code with the bot token.
    assert job["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert "permissions" not in job and "environment" not in job and "needs" not in job

    _, mint, checkout, setup, wait, harvest = job["steps"]
    # The default branch and the App token, minted by the step before.
    assert mint["id"] == "bot"
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {
        "filter": "blob:none",
        "token": "${{ steps.bot.outputs.token }}",
    }
    # The harvest imports the standard library only: no action that installs dependencies.
    assert setup["uses"].startswith("actions/setup-python@")
    # The input reaches the shell through the environment and is checked there; no step puts
    # an expression into its script.
    assert wait["if"] == "${{ inputs.run_id != '' }}"
    assert wait["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "RUN_ID": "${{ inputs.run_id }}",
    }
    assert harvest["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    for step in (wait, harvest):
        assert "${{" not in step["run"], step["name"]
    assert "python -m tools.delivery_ledger" in harvest["run"]


def _run_wait_step(
    tmp_path: Path, run_id: str, statuses: list[str]
) -> tuple[int, list[str]]:
    """Run the ``run`` text of the wait step with a stub ``gh`` that answers from ``statuses``
    ("fail" is a failed call) in turn and a stub ``sleep``; return the exit code and the calls."""
    ledger = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "delivery-ledger.yml").read_text()
    )
    wait = next(
        step
        for step in ledger["jobs"]["harvest"]["steps"]
        if step.get("name") == "Wait for the run that asked"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (tmp_path / "answers").write_text("\n".join(statuses) + "\n")
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> "{tmp_path}/calls"\n'
        f'n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/n"\n'
        f'answer=$(sed -n "$((n + 1))p" "{tmp_path}/answers")\n'
        '[[ "$answer" == fail ]] && exit 1\n'
        'echo "${answer:-in_progress}"\n'
    )
    (bin_dir / "sleep").write_text("#!/bin/bash\nexit 0\n")
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", "-e", "-c", wait["run"]],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_REPOSITORY": "wangzitian0/infra2",
            "GH_TOKEN": "x",
            "RUN_ID": run_id,
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    calls = (
        (tmp_path / "calls").read_text().splitlines()
        if (tmp_path / "calls").exists()
        else []
    )
    return done.returncode, calls


def test_the_wait_step_waits_for_the_run_that_asked_and_takes_only_a_run_id(
    tmp_path: Path,
) -> None:
    code, calls = _run_wait_step(
        tmp_path / "ends", "50249642843", ["in_progress", "fail", "completed"]
    )
    assert code == 0 and len(calls) == 3
    assert all("actions/runs/50249642843" in call for call in calls)
    # A run that does not end in 30 tries lets the harvest go on with what has ended.
    code, calls = _run_wait_step(tmp_path / "never", "1", ["in_progress"] * 40)
    assert code == 0 and len(calls) == 30
    # Anything that is not a run id stops the job before `gh` is called.
    for number, bad in enumerate(("1; echo x", "$(id)", "abc", "1 2", "-1", "")):
        code, calls = _run_wait_step(tmp_path / f"bad{number}", bad, [])
        assert code == 1 and calls == [], bad


def test_each_workflow_that_writes_stage_records_ends_with_a_job_that_dispatches_the_ledger() -> (
    None
):
    """``ledger`` is the last job of the three files of ``WORKFLOWS``: it needs every other
    job, runs whatever they ended with, and its steps never change the verdict of the run. It is
    the one job whose token can dispatch (``actions: write``): a job that deploys or holds a
    secret never gets it. The ledger step is the same text in the three files; two of them
    start the next release steps from the same job, so that no other job needs that token."""
    workflows = ROOT / ".github" / "workflows"
    step = {
        "name": "Dispatch the delivery ledger",
        "continue-on-error": True,
        "timeout-minutes": 1,
        "env": {"GH_TOKEN": "${{ github.token }}"},
        "run": (
            'gh workflow run delivery-ledger.yml --repo "$GITHUB_REPOSITORY" '
            '--ref main -f run_id="$GITHUB_RUN_ID"'
        ),
    }
    dispatch = 'gh workflow run {} --repo "$GITHUB_REPOSITORY" --ref main'
    sync = dispatch.format("reconcile-iac-inputs.yml") + " -f sync_app_releases=true"
    preview = dispatch.format("preview-train.yml")
    # file -> (when, what). Nothing that a dispatched run does dispatches itself again: a
    # Preview check hands on only when it is green, and a sync run hands on nothing.
    hand_offs = {
        "deploy.yml": (
            "${{ inputs.check && needs.deploy.result == 'success' }}",
            f"{sync}\n{preview}\n",
        ),
        "reconcile-iac-inputs.yml": (
            "${{ github.event_name != 'schedule' && !inputs.sync_app_releases }}",
            preview,
        ),
    }
    for file in dl.WORKFLOWS:
        text = (workflows / file).read_text()
        document = yaml.safe_load(text)
        jobs = document["jobs"]
        job = jobs["ledger"]
        others = [name for name in jobs if name != "ledger"]
        assert len(job["needs"]) == len(set(job["needs"]))
        assert set(job["needs"]) == set(others), file
        assert job["if"] == "${{ always() }}", file
        assert job["permissions"] == {"actions": "write"}, file
        # Neither the job nor its step can turn a run red: a hung `gh` or a runner that does not
        # start ends the job, not the verdict of the run (the ledger reports, no gate reads it).
        assert job["continue-on-error"] is True and job["timeout-minutes"] == 3, file
        assert set(job) == {
            "name",
            "needs",
            "if",
            "continue-on-error",
            "runs-on",
            "timeout-minutes",
            "permissions",
            "steps",
        }, file
        assert job["runs-on"] == "ubuntu-24.04", file
        assert "environment" not in job and "secrets." not in json.dumps(job), file
        assert job["steps"][0] == step, file
        extra = job["steps"][1:]
        assert [(s["if"], s["run"]) for s in extra] == (
            [hand_offs[file]] if file in hand_offs else []
        ), file
        for added in extra:
            assert set(added) == {
                "name",
                "if",
                "continue-on-error",
                "timeout-minutes",
                "env",
                "run",
            }, file
            assert added["continue-on-error"] is True, file
            assert added["timeout-minutes"] == 1, file
            assert added["env"] == {"GH_TOKEN": "${{ github.token }}"}, file
        # Nothing else of the file can dispatch or names the ledger.
        assert text.count("delivery-ledger.yml") == 1, file
        assert (document.get("permissions") or {}).get("actions") != "write", file
        for name in others:
            granted = jobs[name].get("permissions") or {}
            assert granted.get("actions") != "write", (file, name)
