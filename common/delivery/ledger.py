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
- One attempt that cannot be read is skipped and named; the other attempts are published.
- ``publish`` adds the entries to the branch as one commit. It writes git objects through
  a temporary index, so the checkout keeps its branch, index and files. The workflow
  ``delivery-ledger.yml`` runs it, and no other workflow does: when the last job of a run of
  one of ``WORKFLOWS`` dispatches it with the run id (the harvest waits for that run to end),
  and by a manual dispatch. It has no schedule, because a harvest takes every finished attempt
  of the last ``WINDOW_DAYS`` days that the branch lacks, so a dispatch that is lost or replaced
  loses nothing that the next harvest does not take; ``tools/delivery_ledger.py`` is the entry
  point.
- ``read_window`` is the one way in for a reader: one git fetch of the branch, then the
  entries of the runs created since a time, on ``main`` or on a release tag
  (``on_delivery_ref``). ``run_records`` gives the stage records as they stand after the
  newest attempt of each run.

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
import time
import urllib.error
import zipfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from common.deploy.github_api import get_json
from common.deploy.release_markers import RELEASE_TAG_RE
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
#: The local copy of the branch that a reader fetches and reads.
TRACKING = f"refs/remotes/origin/{BRANCH}"
#: A git call of a reader asks no question: a prompt would hold a job with no terminal.
_QUIET = {"GIT_TERMINAL_PROMPT": "0"}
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
#: A run of the train that only syncs pins runs no stage. It is scheduled, or dispatched with
#: ``sync_app_releases`` (a green Preview check does that), which its ``run-name`` says.
SKIPPED_EVENTS: Mapping[str, frozenset[str]] = {
    "reconcile-iac-inputs.yml": frozenset({"schedule"})
}
SKIPPED_TITLES: Mapping[str, str] = {
    "reconcile-iac-inputs.yml": "Reconcile IaC Inputs (sync "
}
#: A harvest reads the runs of this many days. The attempt artifact of the train lives as
#: long (``retention-days`` of its upload step); a stage artifact lives longer.
WINDOW_DAYS = 14
#: The most attempts of one harvest, on the token of the job. Measured on 2026-12-17: 40
#: attempts took 179 API calls and 62 s, so 100 stay under ``BUDGET_SECONDS`` and under half
#: of the 1,000 calls that GitHub gives the token of a repository in one hour.
MAX_ATTEMPTS = 100
#: A harvest starts no attempt after this many seconds; it publishes what it has.
BUDGET_SECONDS = 180.0
MAX_PAGES = 20
_README = f"""# Delivery ledger

One JSON file for each run attempt of the workflows that write stage records
(`runs/<workflow>/<year>/<month>/<run id>-<attempt>.json`, schema {SCHEMA}).
`common/delivery/ledger.py` on `main` writes this branch and defines the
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
        # A skipped job that a rerun carries has a new start and its first end: no duration.
        took = _seconds(job["started_at"], done) if done else -1.0
        rows.append(
            {
                "name": str(job.get("name") or ""),
                "conclusion": job.get("conclusion"),
                "fresh": fresh,
                "queue_seconds": _seconds(job["created_at"], job["started_at"])
                if ran
                else None,
                "seconds": took if took >= 0 else None,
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


@dataclass(frozen=True)
class Harvest:
    """``entries`` by ledger path; ``skipped`` is the error of each attempt that could not be
    read; ``left`` counts the attempts that wait for the next harvest."""

    entries: dict[str, dict[str, Any]]
    skipped: dict[str, str]
    left: int


def harvest(
    repo: str,
    token: str,
    *,
    present: Collection[str] = (),
    now: datetime | None = None,
    opener: Callable = open_url,
    window_days: int = WINDOW_DAYS,
    max_attempts: int = MAX_ATTEMPTS,
    budget_seconds: float = BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Harvest:
    """The entries of the newest finished attempts that ``present`` lacks.

    ``window_days`` must stay under the retention of a stage artifact: inside the window the
    newest attempt of a finished run holds each stage record that the run wrote.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)
    wanted: list[tuple[str, int, str, dict, str]] = []
    for workflow in WORKFLOWS:
        for run in _runs(repo, token, workflow, since, opener):
            if run.get("event") in SKIPPED_EVENTS.get(workflow, ()):
                continue
            prefix = SKIPPED_TITLES.get(workflow)
            if prefix and str(run.get("display_title") or "").startswith(prefix):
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

    def build(workflow: str, run: Mapping[str, Any], number: int) -> dict[str, Any]:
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
        return compose(
            workflow,
            repo,
            run,
            attempt,
            jobs,
            records,
            complete=bool(own) or number == newest,
        )

    entries: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    started = clock()
    for _, number, workflow, run, path in wanted[:max_attempts]:
        if clock() - started > budget_seconds:
            break
        try:
            entries[path] = build(workflow, run, number)
        except Exception as exc:  # one unreadable attempt must not hold the others
            skipped[path] = f"{type(exc).__name__}: {exc}"
            if _rate_limited(exc):
                break
    return Harvest(entries, skipped, len(wanted) - len(entries) - len(skipped))


def _rate_limited(error: BaseException) -> bool:
    """True for a rate limit of GitHub, which refuses each later call too.

    GitHub answers 429, or 403 with ``x-ratelimit-remaining: 0`` or with ``retry-after``.
    Another 403 is one file that the token may not read: the other attempts go on.
    """
    if not isinstance(error, urllib.error.HTTPError):
        return False
    headers = error.headers
    marked = headers is not None and (
        headers.get("x-ratelimit-remaining") == "0"
        or headers.get("retry-after") is not None
    )
    return error.code == 429 or (error.code == 403 and marked)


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


def read_entries(
    checkout: Path,
    tip: str | None,
    *,
    since: datetime | None = None,
    lazy: bool = True,
) -> Iterator[dict[str, Any]]:
    """Each entry of the commit ``tip``, in path order, read by one git process.

    ``since`` leaves out the months before it; a path names the month that created its run.
    In a clone made with a blob filter, git fetches each entry that the clone lacks; with
    ``lazy`` false it fetches nothing, and an entry that the clone lacks raises ``ValueError``.
    """
    paths = sorted(ledger_paths(checkout, tip))
    if since is not None:
        paths = [p for p in paths if "/".join(p.split("/")[2:4]) >= f"{since:%Y/%m}"]
    if not paths:
        return
    try:
        done = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=checkout,
            input="".join(f"{tip}:{path}\n" for path in paths).encode(),
            env={
                **os.environ,
                **_QUIET,
                **({} if lazy else {"GIT_NO_LAZY_FETCH": "1"}),
            },
            check=True,
            capture_output=True,
            timeout=300,
        )
    except subprocess.CalledProcessError as exc:
        if lazy:
            raise
        # git before 2.45 ends here for an entry that it may not fetch; a newer git
        # answers ``<name> missing``, which the header check below reads.
        raise ValueError(f"{tip}: an entry is not a file of this clone") from exc
    data, at = done.stdout, 0
    for path in paths:
        end = data.index(b"\n", at)
        header = data[at:end].split()
        # ``<name> missing`` is an entry that the clone lacks and may not fetch.
        if len(header) != 3 or header[1] != b"blob":
            raise ValueError(f"{path} of {tip}: not a file of this clone")
        size = int(header[2])
        yield json.loads(data[end + 1 : end + 1 + size])
        at = end + size + 2


@dataclass(frozen=True)
class Window:
    """What one reader got: the entries of the runs created since a time."""

    #: The commit that was read, or ``""`` when the checkout holds no ledger.
    tip: str
    entries: tuple[dict[str, Any], ...]
    #: What was not read, and why.
    notes: tuple[str, ...]
    git_reads: int

    @property
    def newest(self) -> str:
        """``finished_at`` of the newest entry, or ``""``."""
        return max((str(entry["finished_at"]) for entry in self.entries), default="")


def on_delivery_ref(entry: Mapping[str, Any]) -> bool:
    """True for a run of ``main`` or of a release tag.

    A run of another branch tries the workflow code of that branch: it delivers nothing,
    and no reader counts it. A production promotion that was dispatched on its release tag
    is a delivery.
    """
    branch = str(entry.get("head_branch") or "")
    return branch == "main" or bool(RELEASE_TAG_RE.match(branch))


def read_window(
    checkout: Path, since: datetime, *, fetch: bool = True, lazy: bool = True
) -> Window:
    """Fetch the branch with one git fetch, then read the entries of the runs since ``since``.

    Nothing raises: a fetch that fails leaves the local copy, and each thing that was not
    read is a note. ``fetch`` false reads the local copy. ``lazy`` is that of
    ``read_entries``. A run that is not ``on_delivery_ref`` is left out.
    """
    notes: list[str] = []
    if fetch:
        try:
            _git(
                checkout, "fetch", "--quiet", "--no-tags", "origin",
                f"+refs/heads/{BRANCH}:{TRACKING}", env=_QUIET,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(
                f"the ledger was not fetched ({type(exc).__name__}): local copy"
            )
    try:
        tip = _git(checkout, "rev-parse", "--verify", "--quiet", TRACKING, env=_QUIET)
    except (OSError, subprocess.SubprocessError):
        tip = ""
    entries: list[dict[str, Any]] = []
    try:
        if tip:
            entries = [
                entry
                for entry in read_entries(checkout, tip, since=since, lazy=lazy)
                if parse_iso_timestamp(str(entry["run_created_at"])) >= since
                and on_delivery_ref(entry)
            ]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        notes.append(f"the ledger entries were not read ({type(exc).__name__}: {exc})")
    return Window(tip, tuple(entries), tuple(notes), int(fetch))


def newest_attempts(entries: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The newest attempt of each workflow run that ``entries`` hold."""
    found: dict[tuple[str, int], Mapping[str, Any]] = {}
    for entry in entries:
        key = (str(entry["workflow"]), int(entry["run_id"]))
        held = found.get(key)
        if held is None or int(entry["run_attempt"]) > int(held["run_attempt"]):
            found[key] = entry
    return list(found.values())


def run_records(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The stage records as they stand after the newest attempt of each run.

    That is what the artifacts of a run hold, so it is what a list of the stage record
    artifacts gives, with no download: the newest attempt carries each record that it did
    not write again.
    """
    return [
        dict(item["record"])
        for entry in newest_attempts(entries)
        for item in entry.get("records") or ()
    ]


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
    parser.add_argument("--budget-seconds", type=float, default=BUDGET_SECONDS)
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
    found = harvest(
        repo,
        token,
        present=ledger_paths(args.checkout, tip),
        opener=counted,
        window_days=args.window_days,
        max_attempts=args.max_attempts,
        budget_seconds=args.budget_seconds,
    )
    for path in sorted(found.entries):
        print(path)
    for path, error in sorted(found.skipped.items()):
        print(f"delivery ledger: skipped {path}: {error}", file=sys.stderr)
    if found.entries and not args.dry_run:
        tip = publish(args.checkout, found.entries, tip=tip)
    print(
        f"delivery ledger: {len(found.entries)} new run attempts, "
        f"{len(found.skipped)} skipped, {found.left} left, {calls} API calls, "
        f"tip {tip or 'none'}{' (dry run)' if args.dry_run else ''}"
    )
    # A skipped attempt leaves the ledger behind the runs: the step must show it.
    return 1 if found.skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
