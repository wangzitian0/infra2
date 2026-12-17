#!/usr/bin/env python3
"""The delivery ledger: one JSON file for each run attempt, on the branch ``delivery-ledger`` (#2518).

A stage record is one artifact, and a rerun replaces it (``overwrite: true``). The ledger
keeps each attempt: a reader fetches one branch and makes no API call.

- ``harvest`` lists the runs of the workflows that write stage records and builds the
  entry of each finished attempt that the ledger does not hold. An entry wraps the stage
  records as they are and adds the run, the attempt, the jobs and the queue seconds.
- The records of an attempt come from the artifact ``attempt_artifact(run, attempt)``, which
  the job ``alert`` of the train uploads. A run without it gives the stage artifacts that
  still exist: an earlier attempt keeps the records that no later attempt replaced.
- ``publish`` adds the entries to the branch as one commit. It writes git objects through
  a temporary index, so the checkout keeps its branch, index and files. The job
  ``sync-inputs`` of ``reconcile-iac-inputs.yml`` runs it; ``tools/delivery_ledger.py`` is the entry
  point.

The ledger reports. No gate reads it.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Collection, Iterator, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from common.deploy.github_api import get_json
from common.deploy.stage_record_reader import (
    PHASES,
    PREFIX,
    WRITERS,
    _download,
    open_url,
)
from common.deploy.train_queue import parse_iso_timestamp

AGENT = "infra2-delivery-ledger/1.0"
SCHEMA = 1
BRANCH = "delivery-ledger"
#: The stages of ``docs/ssot/ops.pipeline.md`` section 2.0 that run after a merge.
LEDGER_ENVS = (
    "preview.runtime",
    "staging.release_validation",
    "staging.provider_regression",
    "prod.release_integrity",
)
#: The file names of the workflows that write the records of ``LEDGER_ENVS``.
WORKFLOWS: tuple[str, ...] = tuple(
    dict.fromkeys(PurePosixPath(WRITERS[env][0]).name for env in LEDGER_ENVS)
)
#: Events of a workflow that never run a stage: the scheduled run of the train only syncs pins.
SKIPPED_EVENTS: Mapping[str, frozenset[str]] = {
    "reconcile-iac-inputs.yml": frozenset({"schedule"})
}
#: A harvest reads the runs of this many days. Artifacts live longer (90 days).
WINDOW_DAYS = 14
#: The most attempts of one harvest: about 5 API calls for each, on the token of the job.
MAX_ATTEMPTS = 40
MAX_PAGES = 20
_README = f"""# Delivery ledger

One JSON file for each run attempt of the workflows that write stage records
(`runs/<workflow>/<year>/<month>/<run id>-<attempt>.json`, schema {SCHEMA}).
`common/observability/delivery_ledger.py` on `main` writes this branch and defines the
fields. Do not edit it by hand.
"""
_IDENTITY = {
    "GIT_AUTHOR_NAME": "github-actions[bot]",
    "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "github-actions[bot]",
    "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
}


def attempt_artifact(run_id: object, attempt: object) -> str:
    """The artifact that holds the stage records of one attempt."""
    return f"delivery-ledger-{run_id}-{attempt}"


def entry_path(workflow: str, run_created_at: str, run_id: int, attempt: int) -> str:
    created = parse_iso_timestamp(run_created_at)
    stem = PurePosixPath(workflow).stem
    return f"runs/{stem}/{created:%Y}/{created:%m}/{run_id}-{attempt}.json"


def _seconds(start: str, end: str) -> float:
    return (parse_iso_timestamp(end) - parse_iso_timestamp(start)).total_seconds()


def job_rows(jobs: list[Mapping[str, Any]], started_at: str) -> list[dict[str, Any]]:
    """One row for each job. ``fresh`` is false for a job that this attempt did not run.

    A rerun of the failed jobs lists each other job with the times of its first run, so a
    job that ended before the attempt started is carried.
    """
    rows = []
    for job in jobs:
        done = str(job.get("completed_at") or "")
        fresh = bool(done) and _seconds(started_at, done) >= 0
        ran = fresh and job.get("conclusion") != "skipped"
        rows.append(
            {
                "name": str(job.get("name") or ""),
                "conclusion": job.get("conclusion"),
                "fresh": fresh,
                "queue_seconds": _seconds(job["created_at"], job["started_at"])
                if ran
                else None,
                "seconds": _seconds(job["started_at"], done) if done else None,
                "_started": job["started_at"] if ran else "",
                "_done": done if fresh else "",
            }
        )
    return rows


def compose(
    workflow: str,
    repo: str,
    run: Mapping[str, Any],
    attempt: Mapping[str, Any],
    jobs: list[Mapping[str, Any]],
    records: list[Mapping[str, Any]],
    *,
    complete: bool,
) -> dict[str, Any]:
    """The entry of one attempt. ``run`` is the row of the run list (the newest attempt)."""
    number = int(attempt["run_attempt"])
    started = str(attempt["run_started_at"])
    rows = job_rows(jobs, started)
    first = min((row["_started"] for row in rows if row["_started"]), default="")
    finished = max((row["_done"] for row in rows), default="") or str(
        attempt["updated_at"]
    )
    order = {phase: index for index, phase in enumerate(PHASES)}
    kept = sorted(
        (r for r in records if str(r.get("finished_at") or "") <= finished),
        key=lambda r: (order.get(str(r.get("phase")), len(order)), str(r.get("env"))),
    )
    return {
        "schema": SCHEMA,
        "workflow": workflow,
        "run_id": int(run["id"]),
        "run_attempt": number,
        "run_url": f"https://github.com/{repo}/actions/runs/{run['id']}/attempts/{number}",
        "event": attempt.get("event"),
        "title": attempt.get("display_title"),
        "head_branch": attempt.get("head_branch"),
        "head_sha": attempt.get("head_sha"),
        "run_created_at": str(run["created_at"]),
        "started_at": started,
        "finished_at": finished,
        "conclusion": attempt.get("conclusion"),
        "queue_seconds": _seconds(started, first) if first else None,
        "jobs": [
            {key: value for key, value in row.items() if not key.startswith("_")}
            for row in rows
        ],
        "records": [
            {"fresh": str(r.get("finished_at") or "") >= started, "record": dict(r)}
            for r in kept
        ],
        "records_complete": complete,
    }


def _records_of(body: bytes) -> list[dict[str, Any]]:
    """Each stage record in the zip of one artifact. A file of another shape is left out."""
    found = []
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        for name in sorted(archive.namelist()):
            if not name.endswith(".json"):
                continue
            try:
                data = json.loads(archive.read(name))
            except ValueError:
                continue
            if isinstance(data, dict) and {"env", "phase", "subject", "checks"} <= set(
                data
            ):
                found.append(data)
    return found


def _runs(
    repo: str, token: str, workflow: str, since: datetime, opener: Callable
) -> Iterator[dict]:
    """The runs of one workflow created since ``since``, newest first."""
    query = f"per_page=100&created=%3E%3D{since:%Y-%m-%d}"
    for page in range(1, MAX_PAGES + 1):
        reply = get_json(
            f"/repos/{repo}/actions/workflows/{workflow}/runs?{query}&page={page}",
            token,
            opener,
            AGENT,
        )
        yield from reply["workflow_runs"]
        if len(reply["workflow_runs"]) < 100:
            return


def harvest(
    repo: str,
    token: str,
    *,
    present: Collection[str] = (),
    now: datetime | None = None,
    opener: Callable = open_url,
    window_days: int = WINDOW_DAYS,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict[str, dict[str, Any]]:
    """Ledger path to entry, for the newest finished attempts that ``present`` lacks."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)
    wanted: list[tuple[str, int, str, dict, str]] = []
    for workflow in WORKFLOWS:
        for run in _runs(repo, token, workflow, since, opener):
            if run.get("event") in SKIPPED_EVENTS.get(workflow, ()):
                continue
            if parse_iso_timestamp(run["created_at"]) < since:
                continue
            newest = int(run["run_attempt"])
            finished = newest if run.get("status") == "completed" else newest - 1
            for number in range(1, finished + 1):
                path = entry_path(workflow, run["created_at"], run["id"], number)
                if path not in present:
                    wanted.append((str(run["created_at"]), number, workflow, run, path))
    wanted.sort(key=lambda item: (item[0], item[1]), reverse=True)

    base = f"/repos/{repo}/actions"
    artifacts: dict[int, list[dict]] = {}
    zips: dict[int, list[dict[str, Any]]] = {}

    def records_of(artifact: Mapping[str, Any]) -> list[dict[str, Any]]:
        if artifact["id"] not in zips:
            url = f"https://api.github.com{base}/artifacts/{artifact['id']}/zip"
            zips[artifact["id"]] = _records_of(_download(url, token, opener))
        return zips[artifact["id"]]

    entries: dict[str, dict[str, Any]] = {}
    for _, number, workflow, run, path in wanted[:max_attempts]:
        run_id, newest = int(run["id"]), int(run["run_attempt"])
        attempt = (
            run
            if number == newest
            else get_json(
                f"{base}/runs/{run_id}/attempts/{number}", token, opener, AGENT
            )
        )
        jobs = get_json(
            f"{base}/runs/{run_id}/attempts/{number}/jobs?per_page=100",
            token,
            opener,
            AGENT,
        )["jobs"]
        if run_id not in artifacts:
            artifacts[run_id] = get_json(
                f"{base}/runs/{run_id}/artifacts?per_page=100", token, opener, AGENT
            )["artifacts"]
        live = [a for a in artifacts[run_id] if a.get("expired") is False]
        own = [a for a in live if a["name"] == attempt_artifact(run_id, number)]
        stage = [a for a in live if str(a["name"]).startswith(PREFIX)]
        records = [record for a in (own or stage) for record in records_of(a)]
        complete = bool(own) or (
            number == newest
            and run.get("status") == "completed"
            and len(live) == len(artifacts[run_id])
        )
        entries[path] = compose(
            workflow, repo, run, attempt, jobs, records, complete=complete
        )
    return entries


def _git(
    checkout: Path, *args: str, env: Mapping[str, str] | None = None, data: str = ""
) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=checkout,
        env=None if env is None else {**os.environ, **env},
        input=data or None,
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return done.stdout.strip()


def ledger_tip(checkout: Path, remote: str = "origin") -> str | None:
    """Fetch the branch; return its commit, or None when the remote has no such branch."""
    ref = f"refs/heads/{BRANCH}"
    if not _git(checkout, "ls-remote", remote, ref):
        return None
    tracking = f"refs/remotes/{remote}/{BRANCH}"
    _git(checkout, "fetch", "--quiet", "--no-tags", remote, f"+{ref}:{tracking}")
    return _git(checkout, "rev-parse", tracking)


def ledger_paths(checkout: Path, tip: str | None) -> set[str]:
    """The entry paths of the commit ``tip``."""
    if not tip:
        return set()
    listed = _git(checkout, "ls-tree", "-r", "--name-only", tip, "runs")
    return set(filter(None, listed.splitlines()))


def read_entries(checkout: Path, tip: str | None) -> Iterator[dict[str, Any]]:
    """Each entry of the commit ``tip``, in path order."""
    for path in sorted(ledger_paths(checkout, tip)):
        yield json.loads(_git(checkout, "show", f"{tip}:{path}"))


def publish(
    checkout: Path,
    entries: Mapping[str, Mapping[str, Any]],
    *,
    tip: str | None,
    remote: str = "origin",
) -> str:
    """Add ``entries`` to the branch as one commit on ``tip`` and push it. Return the commit.

    The push is not forced: when the branch moved after ``tip`` was read, git refuses it,
    and the next harvest builds the same entries again.
    """
    with tempfile.TemporaryDirectory() as scratch:
        env = {**_IDENTITY, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        files: dict[str, str] = {
            path: json.dumps(entry, indent=1, sort_keys=True) + "\n"
            for path, entry in sorted(entries.items())
        }
        if tip:
            _git(checkout, "read-tree", tip, env=env)
        else:
            files["README.md"] = _README
        for path, text in files.items():
            blob = _git(checkout, "hash-object", "-w", "--stdin", data=text)
            _git(
                checkout,
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{path}",
                env=env,
            )
        # A partial clone holds no blob of the earlier entries; the tree needs none.
        tree = _git(checkout, "write-tree", "--missing-ok", env=env)
        message = f"ledger: {len(entries)} run attempts"
        parent = ("-p", tip) if tip else ()
        commit = _git(checkout, "commit-tree", tree, *parent, "-m", message, env=env)
    _git(checkout, "push", "--quiet", remote, f"{commit}:refs/heads/{BRANCH}")
    return commit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.delivery_ledger",
        description="Add the finished run attempts that the ledger lacks to the branch "
        f"{BRANCH}. It reads GITHUB_REPOSITORY and GITHUB_TOKEN, and pushes with the "
        "credentials of the checkout.",
    )
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    parser.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS)
    parser.add_argument(
        "--dry-run", action="store_true", help="print the entries; push nothing"
    )
    args = parser.parse_args(argv)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not (repo and token):
        print(
            "delivery_ledger: GITHUB_REPOSITORY and GITHUB_TOKEN are required",
            file=sys.stderr,
        )
        return 2
    calls = 0

    def counted(request: Any, timeout: float = 30) -> Any:
        nonlocal calls
        calls += 1
        return open_url(request, timeout=timeout)

    tip = ledger_tip(args.checkout)
    entries = harvest(
        repo,
        token,
        present=ledger_paths(args.checkout, tip),
        opener=counted,
        window_days=args.window_days,
        max_attempts=args.max_attempts,
    )
    for path in sorted(entries):
        print(path)
    if entries and not args.dry_run:
        tip = publish(args.checkout, entries, tip=tip)
    print(
        f"delivery ledger: {len(entries)} new run attempts, {calls} API calls, "
        f"tip {tip or 'none'}{' (dry run)' if args.dry_run else ''}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
