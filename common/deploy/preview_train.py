"""A Preview of the newest App main commit, one check at a time (#2321).

``plan`` runs in job ``plan`` of ``preview-train.yml``. It picks at most one App main commit
and prints ``service=`` and ``sha=`` lines for ``$GITHUB_OUTPUT``. The job then dispatches
``deploy.yml`` with ``check`` for that commit. The concurrency group of ``deploy.yml`` runs
one Preview at a time: a dispatch waits while a check runs, and the newest waiting dispatch
replaces an older one.

``check`` runs in job ``deploy`` of ``deploy.yml`` when ``check`` is true. It deploys the
commit into the slot ``branch-main`` and runs the App hook ``preview_gate`` with the image tag
of the commit as the expected version. Then it tears the slot down. It writes one stage record
``preview.runtime`` ``post`` with the subject ``sha:<commit>``: the checks ``deploy`` and
``preview_gate``. A failed teardown fails the run, not the record.

The record is the one fact of a checked commit. Cadence: Standing decisions D3 (Workspace
tier). ``plan`` takes the newest main commit of each App when that commit has no record. A commit
whose App CI (``APP_CI_WORKFLOWS``) ended without success is passed over with no record, and the
next one by the same order is taken; ``audit-tips`` reports an App whose tip is such a commit.
The commits between the newest checked
commit and the tip ride the check of the tip. A release commit rides no other check: ``plan``
takes the newest ``vX.Y.Z`` commit first when no check of it left a record or a live start
marker (a marker lives one day), also when a newer commit has a record, because a release pin is
judged by the record of its own commit. An older release, or one outside the window of ``WINDOW`` commits or the 30 listed tags,
gets no check from ``plan``: dispatch ``deploy.yml`` with ``check`` for it. Of the Apps, it takes the App that waits
longest: since its oldest commit after its newest checked commit. It skips a commit while its
App CI runs, because its image can be missing. Each check uploads a start marker before its
checkout. A
commit with a marker younger than ``STARTED_HOLD`` and no record is running, or its run ended
with no record; ``plan`` skips it, so a failing run starts again at most once each hold. A
release behind a checked commit is the exception: it is judged by its marker for a day.
``check`` skips a commit only when it already has a passing record (or when ``--force``
is omitted after a pass). Automated ``plan`` skips any recorded commit (pass or fail)
so a broken commit does not loop forever while newer descendant ``main`` commits heal
forward; a manual ``deploy.yml`` dispatch or ``--force`` check re-runs and overwrites a
prior failed record without deleting artifacts by hand.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from common.deploy.github_api import Opener, get_json

AGENT = "infra2-preview-train/1.0"
WINDOW = 30
#: The artifact name of the start marker is this prefix and the commit (``deploy.yml``).
START_PREFIX = "preview-start-"
#: Longer than the 25 minutes of job ``deploy``: a younger marker can belong to a running check.
STARTED_HOLD = timedelta(minutes=30)
#: An App CI run that is still open this long after its start is stuck (GitHub leaves some
#: runs ``queued`` for ever). Its commit is passed over, as a red one, until the run ends.
CI_RUN_HOLD = timedelta(hours=2)
#: A commit with no App CI run is ready after this time ([skip ci], or a CI that never ran).
NO_CI_GRACE = timedelta(hours=1)
#: The conclusions of a workflow run that do not make an App commit red.
_GREEN = frozenset({"success", "neutral", "skipped"})
#: The workflow that is the CI of each App. Another ``push`` workflow of the commit (a docs
#: deploy) says nothing about the commit. A test holds that each Preview App has a row.
APP_CI_WORKFLOWS = {
    "finance_report/app": ".github/workflows/ci.yml",
    "truealpha/app": ".github/workflows/ci-required.yml",
}
#: Seconds for each step of ``check``. Their sum and the job setup stay under the 25 minutes of
#: job ``deploy``. Measured on 2026-12-09: a Preview deploy 187-327 s, a ``preview_gate`` run
#: 1.9-3.4 min with its job setup.
DEPLOY_SECONDS, GATE_SECONDS, TEARDOWN_SECONDS = 600, 480, 240
ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Candidate:
    service: str
    repository: str
    sha: str
    committed_at: datetime
    #: The commit time of the oldest commit after the newest checked commit of the App; of the
    #: release commit itself when ``plan`` takes a release behind a checked commit.
    waiting_since: datetime


def preview_apps(apps_yaml: Path = ROOT / "harness" / "apps.yaml") -> dict[str, str]:
    """``<id>/app`` -> GitHub repository of each App. A Canary row (``release_line``) proves
    itself in its own slots (``docs/ssot/platform.canary_todo.md``), so it has no Preview."""
    from common.core.constants import APP_SOURCES
    from common.deploy.instance_names import load_app_rows

    canaries = {f"{row.id}/app" for row in load_app_rows(apps_yaml) if row.release_line}
    return {s: repo for s, repo in APP_SOURCES.items() if s not in canaries}


def record_name(sha: str) -> str:
    """The artifact name of the Preview record of one App commit."""
    from infra2_sdk.delivery import CELL_POLICIES

    from common.deploy.stage_record import artifact_name

    return artifact_name(CELL_POLICIES["preview.post"].stage_id, "post", f"sha:{sha}")


def has_record(repo: str, sha: str, token: str, opener: Opener) -> bool:
    """An artifact holds a Preview record of ``sha``, pass or fail, expired or not."""
    name = urllib.parse.quote(record_name(sha))
    data = get_json(
        f"/repos/{repo}/actions/artifacts?name={name}&per_page=1", token, opener, AGENT
    )
    return int(data.get("total_count") or 0) > 0


def _read_record_verdict(
    artifact: Mapping[str, Any], token: str
) -> tuple[bool | None, str]:
    """Return ``(ok, detail)`` for one non-expired Preview artifact; ``ok is None`` if unreadable.

    The download uses ``open_url``, which does not follow redirects: GitHub answers the archive
    URL with 302, and an opener that follows it sends the GitHub token to the storage host,
    which answers 401. ``urllib.request.urlopen`` follows it, so every read failed (#2517)."""
    from common.deploy.stage_record_reader import _download, open_url

    url = str(artifact.get("archive_download_url") or "")
    if not url or artifact.get("expired") is not False:
        return None, ""
    try:
        archive = zipfile.ZipFile(io.BytesIO(_download(url, token, open_url)))
        files = [n for n in archive.namelist() if n.endswith(".json")]
        if not files:
            return None, ""
        record = json.loads(archive.read(files[0]).decode("utf-8"))
    except Exception:  # noqa: BLE001 - unreadable or corrupt artifact stays retryable
        return None, ""
    checks = record.get("checks") if isinstance(record, Mapping) else None
    if not isinstance(checks, Sequence) or len(checks) == 0:
        return None, ""
    failed = [
        f"{c.get('name') or '?'}: {c.get('detail') or 'failed'}"
        for c in checks
        if isinstance(c, Mapping) and not bool(c.get("ok"))
    ]
    if failed or not all(isinstance(c, Mapping) and bool(c.get("ok")) for c in checks):
        return False, "; ".join(failed) or "failed check"
    return True, "ok"


def has_passing_record(repo: str, sha: str, token: str, opener: Opener) -> bool:
    """True when ``sha`` has a non-expired Preview artifact whose checks all passed."""
    expected = record_name(sha)
    data = get_json(
        f"/repos/{repo}/actions/artifacts?name={urllib.parse.quote(expected)}&per_page=10",
        token,
        opener,
        AGENT,
    )
    for artifact in data.get("artifacts") or []:
        if artifact.get("name") != expected or artifact.get("expired") is not False:
            continue
        ok, _ = _read_record_verdict(artifact, token)
        if ok is True:
            return True
    return False


_RELEASE_TAG_NAME_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def _release_tag_shas(repository: str, token: str, opener: Opener) -> set[str]:
    """Return dereferenced commit SHAs carrying a ``vX.Y.Z`` tag on ``repository``."""
    try:
        raw = get_json(f"/repos/{repository}/tags?per_page=30", token, opener, AGENT)
    except Exception:  # noqa: BLE001 - best-effort tag priority; never starve plan
        return set()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return set()
    shas: set[str] = set()
    for row in raw:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "")
        commit = row.get("commit")
        if _RELEASE_TAG_NAME_RE.fullmatch(name) and isinstance(commit, Mapping):
            sha = str(commit.get("sha") or "")
            if sha:
                shas.add(sha)
    return shas


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def candidates(
    commits: Mapping[str, tuple[str, Sequence[Mapping[str, Any]]]],
    recorded: Callable[[str], bool],
    *,
    release_shas: Mapping[str, Collection[str]] | None = None,
    attempted: Callable[[str], bool] | None = None,
    red: Callable[[str, str, str], bool] | None = None,
) -> list[Candidate]:
    """The newest unchecked commit (prioritizing unrecorded release tags) of each App.

    ``commits``: service -> (repository, its main commits, newest first). ``recorded`` is
    asked from the newest commit down and stops at the first ``True``. The newest release
    commit is asked too when it is older than that commit: a release is judged by its own
    record (``stage_record_reader.read_preview_ancestor_record``), so it rides no other check.
    ``attempted`` answers for that release only, and exactly: ``True`` when a check of the
    commit left a record or a start marker, wherever it lies in the artifact listing. A release
    that was attempted is not taken again before a newer commit while its start marker lives
    (``retention-days`` of ``deploy.yml``, one day), so a check that writes no record holds the
    tip of its App for that day at most, and is tried once a day after it. Without
    ``attempted``, ``recorded`` answers.

    ``red(service, repository, sha)`` is ``True`` when the App's own CI of the commit ended without
    success. Such a commit is passed over with no record (a record is a Preview verdict, and
    there is none), and the next one by the same order is taken, so a red commit never holds
    the Preview of its App. It is asked only for a commit that would be picked."""
    found = []
    for service, (repository, rows) in commits.items():
        last = next(
            (i for i, row in enumerate(rows) if recorded(str(row["sha"]))), None
        )
        pending = list(rows[:last] if last is not None else rows)
        tagged = (release_shas.get(service) if release_shas else None) or ()
        passed_over: set[str] = set()
        while True:
            picked_row = next(
                (row for row in pending if str(row["sha"]) in tagged), None
            )
            oldest = pending[-1] if pending else None
            if picked_row is None and last is not None:
                release = next(
                    (row for row in rows[last:] if str(row["sha"]) in tagged), None
                )
                if (
                    release is not None
                    and release is not rows[last]
                    and str(release["sha"]) not in passed_over
                    and not (attempted or recorded)(str(release["sha"]))
                ):
                    picked_row = oldest = release
            if picked_row is None and pending:
                picked_row = pending[0]
            if picked_row is None or red is None:
                break
            sha = str(picked_row["sha"])
            if not red(service, repository, sha):
                break
            passed_over.add(sha)
            pending = [row for row in pending if str(row["sha"]) != sha]
        if picked_row is not None and oldest is not None:
            found.append(
                Candidate(
                    service,
                    repository,
                    str(picked_row["sha"]),
                    _when(picked_row["commit"]["committer"]["date"]),
                    _when(oldest["commit"]["committer"]["date"]),
                )
            )
    return sorted(found, key=lambda c: c.waiting_since)


def started_at(repo: str, sha: str, token: str, opener: Opener) -> datetime | None:
    """The time of the newest start marker of ``sha``, or ``None``."""
    name = urllib.parse.quote(f"{START_PREFIX}{sha}")
    data = get_json(
        f"/repos/{repo}/actions/artifacts?name={name}&per_page=1", token, opener, AGENT
    )
    rows = data.get("artifacts") or []
    return _when(str(rows[0]["created_at"])) if rows else None


def _ci_runs(
    workflow_runs: Mapping[str, Any], ci_workflow: str
) -> list[Mapping[str, Any]]:
    """The runs of the App CI in the listing, or all of them when none has its path."""
    runs = workflow_runs.get("workflow_runs") or []
    of_ci = [
        run for run in runs if str(run.get("path", "")).split("@")[0] == ci_workflow
    ]
    return of_ci or runs


def ci_red(
    workflow_runs: Mapping[str, Any],
    ci_workflow: str = "",
    now: datetime | None = None,
) -> str:
    """The run of an App commit's CI that ended without success or is stuck, or ``""``.

    ``workflow_runs`` is the Actions listing of the commit's ``push`` runs: a scheduled audit
    on the same commit is not its CI. ``ci_workflow`` is the path of the CI of the App. When
    no run has that path (it was renamed), each push run is judged: not knowing the CI must
    not read as green. A run that is still open has no conclusion and is not red;
    ``ci_ready`` waits for it, unless it started more than ``CI_RUN_HOLD`` ago.
    """
    for run in _ci_runs(workflow_runs, ci_workflow):
        if now is not None and run.get("status") != "completed":
            started = run.get("run_started_at") or run.get("created_at")
            if started and now - _when(str(started)) > CI_RUN_HOLD:
                hours = int(CI_RUN_HOLD.total_seconds() // 3600)
                return f"{run.get('name')}: not completed after {hours} h"
        if run.get("status") == "completed" and run.get("conclusion") not in _GREEN:
            return f"{run.get('name')}: {run.get('conclusion')}"
    return ""


def push_runs(
    repository: str, sha: str, token: str, opener: Opener
) -> Mapping[str, Any]:
    """The Actions listing of the ``push`` runs of one commit."""
    return get_json(
        f"/repos/{repository}/actions/runs?head_sha={sha}&event=push&per_page=100",
        token,
        opener,
        AGENT,
    )


def tip_ci_red(
    service: str,
    repository: str,
    sha: str,
    token: str,
    opener: Opener,
    now: datetime,
) -> str:
    """Why the CI of one App commit is red, or ``""``."""
    runs = push_runs(repository, sha, token, opener)
    return ci_red(runs, APP_CI_WORKFLOWS.get(service, ""), now)


def ci_ready(
    check_runs: Mapping[str, Any],
    workflow_runs: Mapping[str, Any],
    ci_workflow: str,
    committed_at: datetime,
    now: datetime,
) -> bool:
    """No App CI of the commit is open, and one ran (or the grace time passed).

    A finished list of check runs is not a finished CI: a job that waits for another one has
    no check run yet. The workflow run stays open until the last job ends.
    """
    runs = check_runs.get("check_runs") or []
    if any(run.get("status") != "completed" for run in runs):
        return False
    of_ci = _ci_runs(workflow_runs, ci_workflow)
    if any(run.get("status") != "completed" for run in of_ci):
        return False
    return bool(runs) or now - committed_at >= NO_CI_GRACE


def active_host_runs(repo: str, token: str, opener: Opener) -> list[int]:
    """Active runs that hold the shared VPS host: a train or the scheduled App audit (#2545)."""
    from common.core.harness.prod_queue import active_host_runs_via_api

    return active_host_runs_via_api(
        repo,
        token,
        opener,
        get_json_fn=get_json,
        user_agent=AGENT,
    )


def fetch_workflow_artifacts(
    repo: str,
    token: str,
    opener: Opener = urllib.request.urlopen,
    *,
    max_pages: int = 5,
    stop_when: Callable[[Sequence[Mapping[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent workflow artifacts via paginated ``/actions/artifacts?per_page=100``."""
    found: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        data = get_json(
            f"/repos/{repo}/actions/artifacts?per_page=100&page={page}",
            token,
            opener,
            AGENT,
        )
        rows = [row for row in (data.get("artifacts") or []) if isinstance(row, dict)]
        found.extend(rows)
        if stop_when is not None and stop_when(found):
            break
        total_count = data.get("total_count")
        if len(rows) < 100 or (
            isinstance(total_count, int) and len(found) >= total_count
        ):
            break
    return found


def plan(
    repo: str,
    token: str,
    *,
    apps: Mapping[str, str] | None = None,
    opener: Opener = urllib.request.urlopen,
    now: datetime | None = None,
) -> tuple[Candidate | None, str]:
    """The commit to check now, or ``None`` and the reason."""
    now = now or datetime.now(timezone.utc)
    busy_runs = active_host_runs(repo, token, opener)
    if busy_runs:
        joined = ", ".join(str(run_id) for run_id in busy_runs)
        return None, f"yielding to the run(s) that hold the host: {joined}"
    commits = {
        service: (
            repository,
            get_json(
                f"/repos/{repository}/commits?sha=main&per_page={WINDOW}",
                token,
                opener,
                AGENT,
            ),
        )
        for service, repository in (apps or preview_apps()).items()
    }
    record_names_by_app = {
        service: {record_name(str(row["sha"])) for row in rows}
        for service, (_, rows) in commits.items()
    }

    def _covered(rows: Sequence[Mapping[str, Any]]) -> bool:
        seen = {str(r.get("name") or "") for r in rows}
        return all(names & seen for names in record_names_by_app.values() if names)

    max_pages = 5
    artifacts = fetch_workflow_artifacts(
        repo, token, opener, max_pages=max_pages, stop_when=_covered
    )
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    for row in artifacts:
        name = str(row.get("name") or "")
        if name:
            by_name.setdefault(name, []).append(row)
    truncated = not _covered(artifacts) and len(artifacts) >= max_pages * 100

    def _recorded(sha: str) -> bool:
        if record_name(sha) in by_name:
            return True
        return has_record(repo, sha, token, opener) if truncated else False

    release_shas = {
        service: _release_tag_shas(repository, token, opener)
        for service, (repository, _) in commits.items()
    }

    def _attempted(sha: str) -> bool:
        """Exact reads by name: the listing above stops at the first pages that cover the tips."""
        return bool(
            _recorded(sha)
            or (not truncated and has_record(repo, sha, token, opener))
            or f"{START_PREFIX}{sha}" in by_name
            or started_at(repo, sha, token, opener) is not None
        )

    reds: list[str] = []
    listings: dict[str, Mapping[str, Any]] = {}

    def _listing(repository: str, sha: str) -> Mapping[str, Any]:
        """One read per commit: red and ready are judged on the same listing."""
        if sha not in listings:
            listings[sha] = push_runs(repository, sha, token, opener)
        return listings[sha]

    def _red(service: str, repository: str, sha: str) -> bool:
        why = ci_red(_listing(repository, sha), APP_CI_WORKFLOWS.get(service, ""), now)
        if why:
            reds.append(f"{service} {sha[:7]} is not checked: App CI {why}")
        return bool(why)

    reasons = []
    for candidate in candidates(
        commits,
        _recorded,
        release_shas=release_shas,
        attempted=_attempted,
        red=_red,
    ):
        start_rows = by_name.get(f"{START_PREFIX}{candidate.sha}")
        started = (
            _when(str(start_rows[0]["created_at"]))
            if start_rows
            else (started_at(repo, candidate.sha, token, opener) if truncated else None)
        )
        if started is not None and now - started < STARTED_HOLD:
            reasons.append(
                f"{candidate.service} {candidate.sha[:7]}: its check started at {started:%H:%MZ}"
            )
            continue
        runs = get_json(
            f"/repos/{candidate.repository}/commits/{candidate.sha}/check-runs?per_page=100",
            token,
            opener,
            AGENT,
        )
        if ci_ready(
            runs,
            _listing(candidate.repository, candidate.sha),
            APP_CI_WORKFLOWS.get(candidate.service, ""),
            candidate.committed_at,
            now,
        ):
            picked = f"{candidate.service} {candidate.sha[:7]}"
            return candidate, "; ".join([picked, *reds])
        reasons.append(f"{candidate.service} {candidate.sha[:7]}: App CI runs")
    return None, "; ".join([*reasons, *reds]) or "no new App main commit"


CAUSE_CHARS = 300
_FAILED_PREFIX = "deploy_v2 failed:"
_ERROR_KIND = re.compile(r"'error_kind': '([A-Za-z0-9_]+)'")
# A repr quotes a string with `"` when the string holds an apostrophe: both forms are read.
_LOG_TAIL = re.compile(r"log_tail=(.*?)\)['\"], ")
_SUMMARY = re.compile(r"'summary': (?:'([^']+)'|\"([^\"]+)\")")
_DOCKER_SUMMARY = ("Error: ❌ Docker command failed", "Error occurred")
_SECRET_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|KEY|COOKIE|AUTH|CREDENTIAL|DATABASE_URL",
    re.IGNORECASE,
)
# A real message is below 8 KB; the cap keeps the patterns linear on any input.
_MESSAGE_CHARS = 10_000


def _scrub(text: str) -> str:
    """The text without the value of any secret-named variable: a record is not masked.

    The value is replaced as it is and as a repr writes it (quotes and newlines escaped).
    """
    for name, value in os.environ.items():
        if len(value) >= 8 and _SECRET_NAME.search(name):
            for form in {value, repr(value)[1:-1]}:
                text = text.replace(form, "***")
    return text


def _one_line(text: str, limit: int = CAUSE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def failure_cause(text: str, limit: int = CAUSE_CHARS) -> str:
    """Why a deploy step failed, in one line, from the message that ``deploy_v2`` prints.

    ``deploy_v2`` ends a failed run with ``deploy_v2 failed: <message>`` on standard error.
    A Dokploy rollout error is the repr of a result whose ``summary`` ends with the tail of
    the compose log (``log_tail=a | b | ...``): the cause is the last part of that tail that
    is not the generic docker summary, led by the ``error_kind``. A message that announces a
    list (it ends with ``:``) takes the first item of the list. Empty when the text holds no
    such message. The value of a secret-named variable never reaches the line.
    """
    lines = [line.strip() for line in _scrub(text).splitlines()]
    index = next(
        (i for i, line in enumerate(lines) if line.startswith(_FAILED_PREFIX)), None
    )
    if index is None:
        return ""
    message = lines[index][len(_FAILED_PREFIX) :].strip()[:_MESSAGE_CHARS]
    if message.endswith(":"):
        message += " " + next((line for line in lines[index + 1 :] if line), "")
    kind, tail = _ERROR_KIND.search(message), _LOG_TAIL.search(message)
    if tail:
        parts = [part.strip() for part in tail.group(1).split(" | ")]
        parts = [p for p in parts if p and not p.startswith(_DOCKER_SUMMARY)]
        message = parts[-1] if parts else message
    elif kind and (summary := _SUMMARY.search(message)):
        message = summary.group(1) or summary.group(2)
    if kind:
        message = f"{kind.group(1)}: {message}"
    return _one_line(message, limit)


def _deploy_detail(code: int, out: str, image: str) -> str:
    """The detail of the ``deploy`` check: the image, or why the deploy failed (#2517)."""
    if code == 0:
        return f"image {image}"
    # The message that `deploy_v2` prints comes first. The JSON marker of a failure that has
    # no such message (a BindingGap) is the second source, the tail of the output the last.
    message = _last_json(out).get("message")
    return failure_cause(out) or _one_line(
        _scrub(str(message)) if message else _scrub(out).strip()[-CAUSE_CHARS:]
    )


def _teardown_detail(code: int, out: str) -> str:
    """The detail of the ``teardown`` check: ok, or the exit code with what is known."""
    if code == 0:
        return "ok"
    if _last_json(out).get("containers_cleared") is False:
        return f"exit {code}: containers of the slot remain after the delete"
    cause = failure_cause(out) or _one_line(_scrub(out).strip()[-CAUSE_CHARS:])
    return f"exit {code}: {cause}" if cause else f"exit {code}"


def _run_teed(argv: Sequence[str], seconds: int) -> tuple[int, str, str]:
    """Exit code, standard output and standard error of one step.

    Standard error goes to the log as the step writes it, and is returned too. A step that
    runs out of time is killed and returns what it wrote, then ``timed out after N s``.
    """
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    out: list[str] = []
    err: list[str] = []

    returned = threading.Event()

    def drain(stream: Any, sink: list[str], echo: bool) -> None:
        # Keep reading whatever the log does: a reader that stops lets the step fill the
        # pipe and be killed. After the step returned, nothing is written to the log.
        for line in stream:
            sink.append(line)
            if echo and not returned.is_set():
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except (OSError, ValueError):
                    pass

    readers = [
        threading.Thread(target=drain, args=(proc.stdout, out, False), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, err, True), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        code = proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        code = 124
    for reader in readers:
        reader.join(timeout=5)
    returned.set()
    text = "".join(out)
    if code == 124:
        text += f"{chr(10) if text else ''}timed out after {seconds} s"
    return code, text, "".join(err)


def _run(
    argv: Sequence[str], seconds: int, *, with_stderr: bool = False
) -> tuple[int, str, float]:
    """Exit code, output and seconds of one step.

    The output is the standard output. Standard error goes to the log; with ``with_stderr``
    it is also put before the standard output in the returned text, so a failed deploy step
    can name its cause, and its JSON marker, written last on standard output, stays the last.
    """
    print(f"$ {' '.join(argv)}", flush=True)
    start = time.monotonic()
    err = ""
    if with_stderr:
        code, out, err = _run_teed(argv, seconds)
    else:
        try:
            done = subprocess.run(
                argv, stdout=subprocess.PIPE, text=True, timeout=seconds, check=False
            )
            code, out = done.returncode, done.stdout or ""
        except subprocess.TimeoutExpired:
            code, out = 124, f"timed out after {seconds} s"
    print(out, flush=True)
    if err and not err.endswith("\n"):
        err += "\n"  # the last line of standard error does not run into the marker line
    return code, err + out, round(time.monotonic() - start, 1)


def _last_json(text: str) -> dict[str, Any]:
    for line in reversed(text.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _gate_detail(out: str, url: str) -> str:
    """The detail of the ``preview_gate`` check: the status, the URL, and the report-only
    checks that failed. Such a check does not change the status, so only its name here puts
    its failure on the record.
    """
    from common.core._sdk_wire import REPORT_ONLY_SEVERITY

    result = _last_json(out)
    detail = f"{result.get('status', 'no result')} at {url}"
    failed = [
        str(check.get("name"))
        for check in result.get("checks") or ()
        if isinstance(check, Mapping) and check.get("severity") == REPORT_ONLY_SEVERITY
    ]
    return f"{detail}; report only, failed: {', '.join(failed)}" if failed else detail


def walk_accounts() -> dict[str, str]:
    """New walk account values for one check; the App writes them only in tier preview."""
    return {
        "TA_EMAIL": "walk-admin@preview.invalid",
        "TA_MEMBER_EMAIL": "walk-member@preview.invalid",
        "TA_PASSWORD": secrets.token_urlsafe(24),
    }


def _gate(service: str, sha: str, image: str, domain: str) -> tuple[int, str, float]:
    from common.core.registry import domain_for_service
    from common.deploy.env_config import app_compose_env_config

    url = app_compose_env_config(service, "preview").app_url(
        domain=domain_for_service(service) or domain
    )
    code, out, seconds = _run(
        [
            sys.executable, "-m", "tools.reconcile_iac_inputs",
            "--run-hook-slot", "preview_gate",
            "--env", "preview",
            "--domain", domain,
            "--hook-service", service,
            "--hook-source-sha", sha,
            "--target-url", url,
            "--version-ref", image,
        ],
        GATE_SECONDS,
    )  # fmt: skip
    return code, _gate_detail(out, url), seconds


def check(
    service: str,
    sha: str,
    *,
    domain: str,
    repo: str,
    token: str,
    force: bool = False,
) -> int:
    """Deploy, gate and tear down one App main commit; write its stage record."""
    from infra2_sdk.delivery import CELL_POLICIES

    from common.core._sdk_wire import CheckVerdict
    from common.deploy.stage_record import sdk_unit, utc_now, write_stage_record
    from common.deploy.v2 import BINDING_GAP_EXIT_CODE

    if service not in preview_apps() or not re.fullmatch(r"[0-9a-f]{40}", sha):
        print(
            f"::error::a Preview check takes an App service and a 40-hex sha, not {service!r} {sha!r}"
        )
        return 2
    if not force and has_passing_record(repo, sha, token, urllib.request.urlopen):
        print(
            f"{service} {sha[:7]} has a passing Preview record ({record_name(sha)}): nothing to do"
        )
        return 0
    started = utc_now()
    deploy = [
        sys.executable,
        "-m",
        "tools.deploy_v2",
        "--service",
        service,
        "--type",
        "preview",
    ]
    # The walk accounts of this check (#2321): the App writes them in the new Preview
    # database, and the hook logs in with them. They die with the slot.
    walk = walk_accounts()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # The Actions log masks a value only when it is a secret or announced as one.
        print(f"::add-mask::{walk['TA_PASSWORD']}", flush=True)
    os.environ.update(walk)
    checks: list[CheckVerdict] = []
    binding_gap = False
    try:
        code, out, seconds = _run(
            [*deploy, "--version-ref", sha, "--timeout", "540", "--walk-env"],
            DEPLOY_SECONDS,
            with_stderr=True,
        )
        marker = _last_json(out)
        binding_gap = (
            code == BINDING_GAP_EXIT_CODE or marker.get("error") == "BindingGap"
        )
        raw_detail = marker.get("detail")
        image = str(
            (raw_detail.get("image_ref") if isinstance(raw_detail, Mapping) else None)
            or sha[:7]
        )
        detail = _deploy_detail(code, out, image)
        checks.append(CheckVerdict("deploy", code == 0, detail, seconds=seconds))
        if code == 0:
            code, detail, seconds = _gate(service, sha, image, domain)
            checks.append(
                CheckVerdict("preview_gate", code == 0, detail, seconds=seconds)
            )
    except Exception as exc:  # noqa: BLE001 - any error is a failed check of this commit
        name = "preview_gate" if checks else "deploy"
        checks.append(CheckVerdict(name, False, f"{type(exc).__name__}: {exc}"))
    finally:
        # A record without a passing preview_gate never passes: a deploy that failed, or a
        # run that stopped, still names the gate as not run.
        if not any(c.name == "preview_gate" for c in checks):
            checks.append(CheckVerdict("preview_gate", False, "not run"))
        teardown, down_out, _ = _run(
            [*deploy, "--version-ref", sha, "--down"],
            TEARDOWN_SECONDS,
            with_stderr=True,
        )
        if teardown == 124:
            teardown, down_out, _ = _run(
                [*deploy, "--version-ref", sha, "--down"],
                TEARDOWN_SECONDS,
                with_stderr=True,
            )
        checks.append(
            CheckVerdict(
                "teardown", teardown == 0, _teardown_detail(teardown, down_out)
            )
        )
        if binding_gap:
            print(
                f"BindingGap on {service} {sha[:7]}: skipping StageRecord so commit remains retryable",
                flush=True,
            )
        else:
            env = os.environ
            write_stage_record(
                env=CELL_POLICIES["preview.post"].stage_id,
                phase="post",
                subject=f"sha:{sha}",
                ref=env.get("GITHUB_REF", "refs/heads/main"),
                event="dispatch",
                run_url=f"{env['GITHUB_SERVER_URL']}/{repo}/actions/runs/{env['GITHUB_RUN_ID']}",
                started_at=started,
                checks=checks,
                units=(f"app:{service.split('/', 1)[0]}@{sha}", sdk_unit()),
            )
    for verdict in checks:
        print(f"{'PASS' if verdict.ok else 'FAIL'} {verdict.name}: {verdict.detail}")
    if teardown != 0:
        print(
            f"::error::the teardown of the slot branch-main of {service} failed (exit {teardown})"
        )
    if binding_gap and teardown == 0:
        return BINDING_GAP_EXIT_CODE
    return 0 if teardown == 0 and all(v.ok for v in checks) else 1


def audit_tips(
    repo: str,
    token: str,
    *,
    apps: Mapping[str, str] | None = None,
    opener: Opener = urllib.request.urlopen,
) -> tuple[int, dict[str, str]]:
    """Audit each App's latest recorded ``main`` Preview check; page red tips cleanly."""
    from common.deploy.deploy_guard_audit import write_findings

    target_apps = apps or preview_apps()
    commits = {
        service: (
            repository,
            get_json(
                f"/repos/{repository}/commits?sha=main&per_page={WINDOW}",
                token,
                opener,
                AGENT,
            ),
        )
        for service, repository in target_apps.items()
    }
    record_names_by_app = {
        service: {record_name(str(row["sha"])) for row in rows}
        for service, (_, rows) in commits.items()
    }

    def _covered(rows: Sequence[Mapping[str, Any]]) -> bool:
        seen = {str(r.get("name") or "") for r in rows if r.get("expired") is False}
        return all(names & seen for names in record_names_by_app.values() if names)

    artifacts = fetch_workflow_artifacts(
        repo, token, opener, max_pages=5, stop_when=_covered
    )
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    for row in artifacts:
        if row.get("expired") is not False:
            continue
        name = str(row.get("name") or "")
        if name:
            by_name.setdefault(name, []).append(row)

    findings: dict[str, str] = {}
    recorded: list[str] = []
    for service, (repository, rows) in sorted(commits.items()):
        # A red tip gets no Preview record: without this line the older record would answer
        # and a red main would go quiet.
        tip = str(rows[0].get("sha") or "") if rows else ""
        if tip and (
            why := tip_ci_red(
                service, repository, tip, token, opener, datetime.now(timezone.utc)
            )
        ):
            findings[f"preview-tip-ci:{service}"] = (
                f"{service} {tip[:7]} gets no Preview: App CI {why}"
            )
        for row in rows:
            sha = str(row.get("sha") or "")
            if not sha:
                continue
            matching = sorted(
                by_name.get(record_name(sha), ()),
                key=lambda a: str(a.get("created_at") or ""),
                reverse=True,
            )
            if not matching:
                continue
            recorded.append(service)
            ok, detail = _read_record_verdict(matching[0], token)
            if ok is None:
                # The newest record of this App is not evaluated: no older record answers for it.
                findings[f"preview-tip:{service}"] = (
                    f"{service} {sha[:7]} has a Preview record that could not be read"
                )
            elif ok is False:
                findings[f"preview-tip:{service}"] = (
                    f"{service} {sha[:7]} failed preview.runtime ({detail})"
                )
            break

    write_findings(findings)
    if findings:
        for line in findings.values():
            print(f"::error::{line}", file=sys.stderr)
        return 1, findings
    unrecorded = sorted(set(commits) - set(recorded))
    if unrecorded:
        # An App with no record in the window was not evaluated: say so, never "green".
        print(
            f"preview_train audit-tips: green for {', '.join(recorded) or 'no App'}; "
            f"not evaluated (no Preview record among its newest {WINDOW} main commits): "
            f"{', '.join(unrecorded)}"
        )
    else:
        print(
            "preview_train audit-tips: all latest recorded App Preview tips are green"
        )
    return 0, {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "plan", help="print service= and sha= of the commit to check, or nothing"
    )
    sub.add_parser(
        "audit-tips",
        help="fail with per-App findings when an App's latest recorded main Preview is red",
    )
    one = sub.add_parser("check", help="deploy, gate and tear down one App main commit")
    one.add_argument("--service", required=True)
    one.add_argument("--sha", required=True)
    one.add_argument("--domain", required=True)
    one.add_argument(
        "--force",
        action="store_true",
        help="re-run the check even if a passing Preview record already exists",
    )
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY names the repository of the records")
    token = os.environ["GITHUB_TOKEN"]
    if args.command == "check":
        return check(
            args.service,
            args.sha,
            domain=args.domain,
            repo=args.repo,
            token=token,
            force=args.force,
        )
    if args.command == "audit-tips":
        rc, _ = audit_tips(args.repo, token)
        return rc
    candidate, reason = plan(args.repo, token)
    print(f"plan: {reason}", file=sys.stderr)
    if candidate:
        print(f"service={candidate.service}\nsha={candidate.sha}")
    return 0
