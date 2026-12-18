"""Read-only view of the production promotion queue (#1528).

Production promotions share the concurrency group `iac-input-reconcile-prod`.
A run that waits for approval holds the group. A new dispatch replaces the
pending run, and GitHub cancels the replaced run. This module prints the queue.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from common.core.constants import REPO_ROOT

Runner = Callable[..., subprocess.CompletedProcess]

WORKFLOW_FILE = "reconcile-iac-inputs.yml"
OPS_CHECKS_WORKFLOW_FILE = "ops-checks.yml"
ACTIVE_STATUSES = ("requested", "queued", "pending", "waiting", "in_progress")
# The `run-name` of the workflow is `Reconcile IaC Inputs (PROD <tag>)` for a promotion.
PROD_TITLE = re.compile(r"\(PROD\s+(?P<tag>[^\s)]+)\)")
# The `run-name` of a Staging train is `Reconcile IaC Inputs (staging <tag>)`.
STAGING_TAG_TITLE = re.compile(r"\(staging\s+(?P<tag>v\d+\.\d+\.\d+)\)")
# Any Staging train dispatch or tag run title (`(staging ...)`).
STAGING_ANY_TITLE = re.compile(r"\(staging\s+[^\s)]+\)")
PEER_WAIT_STEP_NAME = "Wait for peer train operation on shared host"
OPERATION_PHASE_STEP_NAME = "Operation phase"
# Each segment of the scheduled App audit is one matrix job `<prefix> (<service> <n>)`;
# the report job that pages for them does not start with the prefix (#2545).
OPS_CHECKS_AUDIT_JOB_PREFIX = "Run scheduled App runtime audits"
OPS_CHECKS_CACHE_STEP_NAME = "Restore App tool caches"
OPS_CHECKS_AUDIT_STEP_NAME = "Run scheduled App runtime audits (#1493)"
# A Preview check is the job `deploy_v2 preview` of `deploy.yml`: it deploys the Preview
# environment on the host, then runs the App gate against it (#2545).
PREVIEW_WORKFLOW_FILE = "deploy.yml"
PREVIEW_JOB_NAME = "deploy_v2 preview"
PREVIEW_WORK_STEP_NAMES = ("Run deploy_v2", "Run the Preview check")
# The `run-name` of `deploy.yml` for a Preview check: `Preview check <service> <version_ref>`.
PREVIEW_RUN_TITLE = "Preview check "
# The check that the operation phase of a Staging train records for the wait of
# PEER_WAIT_STEP_NAME (`--github-env`). Red: the host stayed busy or the wait could not read
# the runs, so the release was not judged (#2545).
HOST_ADMISSION_CHECK = "host_admission"
API_TIMEOUT_SECONDS = 30

EXIT_EMPTY = 0
EXIT_OCCUPIED = 1
EXIT_UNREADABLE = 4


@dataclass(frozen=True)
class ProductionRun:
    run_id: int
    tag: str
    status: str
    created_at: str
    age_minutes: int
    url: str


@dataclass(frozen=True)
class ProductionQueue:
    runs: tuple[ProductionRun, ...] = ()
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"runs": [asdict(run) for run in self.runs], "error": self.error}


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _read_status(
    root: Path,
    status: str,
    runner: Runner,
    now: datetime,
    *,
    title_pattern: re.Pattern[str] = PROD_TITLE,
) -> list[ProductionRun]:
    endpoint = (
        f"repos/{{owner}}/{{repo}}/actions/workflows/{WORKFLOW_FILE}/runs"
        f"?status={status}&per_page=100"
    )
    completed = runner(
        ["gh", "api", endpoint],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=API_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip() or f"exit {completed.returncode}"
        raise ValueError(f"gh api status={status} failed: {detail}")
    payload = json.loads(completed.stdout)
    runs: list[ProductionRun] = []
    for raw in payload["workflow_runs"]:
        match = title_pattern.search(raw["display_title"])
        if match is None:
            continue
        tag = match.groupdict().get("tag", "")
        created = _parse_time(raw["created_at"])
        runs.append(
            ProductionRun(
                run_id=int(raw["id"]),
                tag=tag,
                status=str(raw["status"]),
                created_at=str(raw["created_at"]),
                age_minutes=max(0, int((now - created).total_seconds() // 60)),
                url=str(raw["html_url"]),
            )
        )
    return runs


def read_production_queue(
    root: Path,
    *,
    runner: Runner = subprocess.run,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> ProductionQueue:
    """Active production promotion runs. An unreadable queue is never empty."""
    observed = now()
    found: dict[int, ProductionRun] = {}
    try:
        for status in ACTIVE_STATUSES:  # one call per status: no old run is paged out
            for run in _read_status(root, status, runner, observed):
                found.setdefault(run.run_id, run)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.TimeoutExpired,
    ) as exc:
        return ProductionQueue(error=f"{type(exc).__name__}: {exc}")
    ordered = sorted(found.values(), key=lambda run: (run.created_at, run.run_id))
    return ProductionQueue(runs=tuple(ordered))


def _production_operation_active(job: Mapping[str, Any]) -> bool:
    return (
        str(job.get("name") or "").startswith("operation")
        and job.get("status") == "in_progress"
    )


def _staging_pre_active(job: Mapping[str, Any]) -> bool:
    return (
        str(job.get("name") or "").startswith("pre")
        and job.get("status") == "in_progress"
    )


def _staging_post_active(job: Mapping[str, Any]) -> bool:
    return (
        str(job.get("name") or "").startswith("post")
        and job.get("status") == "in_progress"
    )


def _staging_operation_holds_host(job: Mapping[str, Any]) -> bool:
    if not _production_operation_active(job):
        return False
    steps = job.get("steps") or ()
    # A dry run with no hook slot skips PEER_WAIT_STEP_NAME; it does not hold the host even
    # while `Operation phase` runs (#2305 false-block fix). A hook-slot dispatch waits and
    # then holds the host like a train (#2545).
    for step in steps:
        if (
            isinstance(step, Mapping)
            and step.get("name") == PEER_WAIT_STEP_NAME
            and str(step.get("conclusion") or "").lower() == "skipped"
        ):
            return False
    return any(
        isinstance(step, Mapping)
        and (
            (
                step.get("name") == PEER_WAIT_STEP_NAME
                and step.get("status") == "completed"
            )
            or (
                step.get("name") == OPERATION_PHASE_STEP_NAME
                and step.get("status") in ("in_progress", "completed")
            )
        )
        for step in steps
    )


def _staging_operation_waits_for_host(job: Mapping[str, Any]) -> bool:
    """True while a Staging `operation` waits in PEER_WAIT_STEP_NAME for a free host.

    The Preview plan yields to it, so new Preview checks cannot keep a train waiting until its
    wait runs out (#2545). The audit does not (it would deadlock with the train's wait)."""
    return _production_operation_active(job) and any(
        isinstance(step, Mapping)
        and step.get("name") == PEER_WAIT_STEP_NAME
        and step.get("status") == "in_progress"
        for step in job.get("steps") or ()
    )


def _staging_train_active(job: Mapping[str, Any]) -> bool:
    """True when a Staging train is in `pre`, holding host in `operation`, or in `post` (#2428)."""
    return (
        _staging_pre_active(job)
        or _staging_operation_holds_host(job)
        or _staging_post_active(job)
    )


def _ops_checks_audit_holds_staging(job: Mapping[str, Any]) -> bool:
    """True when a segment of ops-checks `scheduled-app-audit` is past cache setup (not
    dry-run skipped). Between two segments, in the setup of the next, the host is free (#2545).

    Asymmetric tie-breaker against `wait_for_audit_turn`: `scheduled-app-audit`
    yields only to Staging `pre`, host-holding `operation`, or `post` (never to a Staging
    `operation` waiting inside `PEER_WAIT_STEP_NAME`). Conversely, Staging `operation` yields
    to `scheduled-app-audit` once `Restore App tool caches` completes (non-skipped), so
    manual `workflow_dispatch inputs.task == 'all'` cannot deadlock (#2428).
    """
    if (
        not str(job.get("name") or "").startswith(OPS_CHECKS_AUDIT_JOB_PREFIX)
        or job.get("status") != "in_progress"
    ):
        return False
    steps = job.get("steps") or ()
    for step in steps:
        if (
            isinstance(step, Mapping)
            and step.get("name") == OPS_CHECKS_AUDIT_STEP_NAME
            and str(step.get("conclusion") or "").lower() == "skipped"
        ):
            return False
    return any(
        isinstance(step, Mapping)
        and (
            (
                step.get("name") == OPS_CHECKS_CACHE_STEP_NAME
                and step.get("status") == "completed"
                and str(step.get("conclusion") or "").lower() != "skipped"
            )
            or (
                step.get("name") == OPS_CHECKS_AUDIT_STEP_NAME
                and step.get("status") in ("in_progress", "completed")
                and str(step.get("conclusion") or "").lower() != "skipped"
            )
        )
        for step in steps
    )


def _preview_check_holds_host(job: Mapping[str, Any]) -> bool:
    """True from the start of a Preview check job until it ends, unless it skips its work.

    Its setup counts: a Preview check that the concurrency group of `deploy.yml` held starts
    the moment the one before ends, and a wait that saw the host free in its setup would run
    beside its deploy and gate (#2545)."""
    # A queued job of a running Preview check waits seconds for a runner, then deploys.
    if job.get("name") != PREVIEW_JOB_NAME or job.get("status") not in (
        "in_progress",
        "queued",
    ):
        return False
    work = [
        step
        for step in job.get("steps") or ()
        if isinstance(step, Mapping) and step.get("name") in PREVIEW_WORK_STEP_NAMES
    ]
    return not work or any(
        str(step.get("conclusion") or "").lower() != "skipped" for step in work
    )


def _find_active_runs(
    root: Path,
    workflow_file: str,
    holds: Callable[[Mapping[str, Any]], bool],
    *,
    exclude_run_id: int | None,
    runner: Runner,
    queued: Callable[[Mapping[str, Any]], bool] | None = None,
    unfinished: bool = False,
) -> tuple[list[int], str]:
    """Active runs of `workflow_file` (not a train run) with a job that `holds` the host.

    One call lists the newest runs of every status; the status is filtered here.

    With ``queued``, a run that waits for its turn (``queued``, ``pending``, ``waiting``,
    ``requested``) and that ``queued`` names holds the host too: it starts the moment the run
    before it ends, so a wait must not see the gap between them as a free host.

    With ``unfinished``, the jobs of every run that has not completed are read: GitHub reports
    a run ``queued`` while one job of its matrix with ``max-parallel: 1`` runs and the next
    wait (run 50261791392, #2545).
    """
    endpoint = (
        f"repos/{{owner}}/{{repo}}/actions/workflows/{workflow_file}/runs?per_page=30"
    )
    try:
        completed = runner(
            ["gh", "api", endpoint],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=API_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or "").strip() or f"exit {completed.returncode}"
            return [], f"gh api {workflow_file} runs failed: {detail}"
        workflow_runs = json.loads(completed.stdout).get("workflow_runs") or ()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.TimeoutExpired,
    ) as exc:
        return [], f"{type(exc).__name__}: {exc}"

    active_ids: list[int] = []
    for raw in workflow_runs:
        if not isinstance(raw, Mapping):
            continue
        status = raw.get("status")
        if status != "in_progress" and not (unfinished and status != "completed"):
            if (
                queued is not None
                and status in ("queued", "pending", "waiting", "requested")
                and queued(raw)
                and raw.get("id") != exclude_run_id
            ):
                active_ids.append(int(raw["id"]))
            continue
        title = str(raw.get("display_title") or "")
        if PROD_TITLE.search(title) or STAGING_ANY_TITLE.search(title):
            continue
        wf_path = str(raw.get("path") or "")
        if wf_path and wf_path != f".github/workflows/{workflow_file}":
            continue
        run_id = int(raw["id"])
        if exclude_run_id is not None and run_id == exclude_run_id:
            continue
        # One page holds every job of a run with one matrix job per audit segment (#2545).
        jobs_endpoint = (
            f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/jobs?per_page=100"
        )
        try:
            jobs_completed = runner(
                ["gh", "api", jobs_endpoint],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=API_TIMEOUT_SECONDS,
            )
            if jobs_completed.returncode != 0:
                detail = (
                    jobs_completed.stderr or ""
                ).strip() or f"exit {jobs_completed.returncode}"
                return [], f"gh api jobs failed for {run_id}: {detail}"
            jobs = json.loads(jobs_completed.stdout).get("jobs") or ()
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            subprocess.TimeoutExpired,
        ) as exc:
            return [], f"{type(exc).__name__}: {exc}"
        if any(holds(job) for job in jobs if isinstance(job, Mapping)):
            active_ids.append(run_id)
    return active_ids, ""


def find_active_ops_checks_audits(
    root: Path,
    *,
    exclude_run_id: int | None = None,
    runner: Runner = subprocess.run,
) -> tuple[list[int], str]:
    """Return unfinished `ops-checks.yml` run IDs with a `scheduled-app-audit` segment past
    setup (#2428, #2545)."""
    return _find_active_runs(
        root,
        OPS_CHECKS_WORKFLOW_FILE,
        _ops_checks_audit_holds_staging,
        exclude_run_id=exclude_run_id,
        runner=runner,
        unfinished=True,
    )


def find_active_preview_checks(
    root: Path,
    *,
    exclude_run_id: int | None = None,
    runner: Runner = subprocess.run,
) -> tuple[list[int], str]:
    """Return `deploy.yml` run IDs of a Preview check that runs or waits for its turn (#2545)."""
    return _find_active_runs(
        root,
        PREVIEW_WORKFLOW_FILE,
        _preview_check_holds_host,
        exclude_run_id=exclude_run_id,
        runner=runner,
        queued=lambda run: str(run.get("display_title") or "").startswith(
            PREVIEW_RUN_TITLE
        ),
    )


def find_active_train_operations(
    root: Path,
    *,
    target_env: str,
    exclude_run_id: int | None = None,
    include_staging_phases: bool = False,
    runner: Runner = subprocess.run,
) -> tuple[list[int], str]:
    """Return active train run IDs executing `operation` (or full train) in `target_env`."""
    if target_env == "production":
        title_pattern = PROD_TITLE
        predicate = _production_operation_active
    elif target_env == "staging":
        title_pattern = STAGING_ANY_TITLE
        predicate = (
            _staging_train_active
            if include_staging_phases
            else _staging_operation_holds_host
        )
    else:
        raise ValueError(f"unsupported target_env: {target_env!r}")

    observed = datetime.now(timezone.utc)
    try:
        running = _read_status(
            root, "in_progress", runner, observed, title_pattern=title_pattern
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.TimeoutExpired,
    ) as exc:
        return [], f"{type(exc).__name__}: {exc}"

    active_ids: list[int] = []
    for run in running:
        if run.status != "in_progress":
            continue
        if exclude_run_id is not None and run.run_id == exclude_run_id:
            continue
        endpoint = (
            f"repos/{{owner}}/{{repo}}/actions/runs/{run.run_id}/jobs?per_page=30"
        )
        try:
            completed = runner(
                ["gh", "api", endpoint],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=API_TIMEOUT_SECONDS,
            )
            if completed.returncode != 0:
                detail = (
                    completed.stderr or ""
                ).strip() or f"exit {completed.returncode}"
                return [], f"gh api jobs failed for {run.run_id}: {detail}"
            jobs = json.loads(completed.stdout).get("jobs") or ()
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            subprocess.TimeoutExpired,
        ) as exc:
            return [], f"{type(exc).__name__}: {exc}"
        if any(predicate(job) for job in jobs if isinstance(job, Mapping)):
            active_ids.append(run.run_id)
    return active_ids, ""


def has_active_production_operation(
    root: Path, *, runner: Runner = subprocess.run
) -> tuple[list[int], str]:
    """Return active production run IDs executing `operation` (not merely waiting on approval)."""
    return find_active_train_operations(root, target_env="production", runner=runner)


def active_host_runs_via_api(
    repo: str,
    token: str,
    opener: Any,
    *,
    get_json_fn: Callable[..., dict[str, Any]],
    user_agent: str,
) -> list[int]:
    """Active runs that hold the shared host for the Preview plan.

    A Staging train (`pre`, an `operation` that holds or waits for the host, `post`), a
    production `operation`, and the scheduled App audit past its setup (#2545).
    """

    def _jobs(run_id: int) -> Sequence[Any]:
        return (
            get_json_fn(
                f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
                token,
                opener,
                user_agent,
            ).get("jobs")
            or ()
        )

    def _listed(workflow_file: str, query: str) -> Sequence[Any]:
        return (
            get_json_fn(
                f"/repos/{repo}/actions/workflows/{workflow_file}/runs{query}",
                token,
                opener,
                user_agent,
            ).get("workflow_runs")
            or ()
        )

    active: list[int] = []
    for raw in _listed(WORKFLOW_FILE, "?status=in_progress&per_page=20"):
        title = str(raw.get("display_title") or "")
        is_prod = PROD_TITLE.search(title) is not None
        is_staging = STAGING_ANY_TITLE.search(title) is not None
        if not (is_prod or is_staging):
            continue
        run_id = int(raw["id"])
        predicate = (
            _production_operation_active
            if is_prod
            else lambda job: (
                _staging_train_active(job) or _staging_operation_waits_for_host(job)
            )
        )
        if any(predicate(job) for job in _jobs(run_id) if isinstance(job, Mapping)):
            active.append(run_id)
    # A segmented audit run reads `queued` while a segment runs: list every status, as
    # `find_active_ops_checks_audits` does (#2545).
    for raw in _listed(OPS_CHECKS_WORKFLOW_FILE, "?per_page=30"):
        if raw.get("status") == "completed":
            continue
        title = str(raw.get("display_title") or "")
        if PROD_TITLE.search(title) or STAGING_ANY_TITLE.search(title):
            continue
        run_id = int(raw["id"])
        if any(
            _ops_checks_audit_holds_staging(job)
            for job in _jobs(run_id)
            if isinstance(job, Mapping)
        ):
            active.append(run_id)
    return active


def _host_peers(current_env: str) -> tuple[tuple[str, Callable[..., Any]], ...]:
    """The readers of the runs that a Staging `operation` waits for, after the production
    `operation` (#2428, #2545). A production `operation` waits for the Staging one only."""
    if current_env != "staging":
        return ()
    return (
        ("scheduled-app-audit", find_active_ops_checks_audits),
        ("Preview check", find_active_preview_checks),
    )


def wait_for_peer_train_operation(
    root: Path,
    *,
    current_env: str,
    current_run_id: int | None = None,
    timeout_seconds: int = 1800,
    poll_seconds: int = 15,
    runner: Runner = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    note: dict[str, str] | None = None,
) -> int:
    """Wait until no peer run holds the shared VPS host.

    ``note["detail"]`` keeps the last state that the wait printed, for the record of
    `--github-env`.
    """
    if current_env not in ("staging", "production"):
        raise ValueError(f"unsupported current_env: {current_env!r}")
    note = note if note is not None else {}
    peer_env = "staging" if current_env == "production" else "production"
    deadline = monotonic() + max(0, timeout_seconds)

    def _say(line: str) -> None:
        print(f"peer-wait: {line}")
        note["detail"] = line

    while True:
        active_ids, err = find_active_train_operations(
            root,
            target_env=peer_env,
            exclude_run_id=current_run_id,
            runner=runner,
        )
        if err:
            _say(f"UNREADABLE ({err})")
            return EXIT_UNREADABLE
        wait_label = f"{peer_env} operation"
        for label, finder in _host_peers(current_env):
            if active_ids:
                break
            active_ids, err = finder(
                root,
                exclude_run_id=current_run_id,
                runner=runner,
            )
            if err:
                _say(f"UNREADABLE ({err})")
                return EXIT_UNREADABLE
            wait_label = label
        if not active_ids:
            _say(f"clear (no active {peer_env} operation)")
            return EXIT_EMPTY
        joined = ", ".join(str(run_id) for run_id in active_ids)
        remaining = deadline - monotonic()
        if remaining <= 0:
            _say(f"TIMED OUT waiting for {wait_label} run(s): {joined}")
            return EXIT_OCCUPIED
        _say(f"waiting for {wait_label} run(s): {joined}")
        sleeper(min(max(1, poll_seconds), remaining))


def wait_for_audit_turn(
    root: Path,
    *,
    timeout_seconds: int = 1800,
    poll_seconds: int = 15,
    runner: Runner = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Wait until no Staging train (`pre`, `operation`, `post`) and no Preview check runs.

    The scheduled App audit calls it (#2428, #2545). After the timeout the audit starts anyway.
    """
    deadline = monotonic() + max(0, timeout_seconds)
    while True:
        active_ids, err = find_active_train_operations(
            root,
            target_env="staging",
            include_staging_phases=True,
            runner=runner,
        )
        label = "staging train"
        if not err and not active_ids:
            active_ids, err = find_active_preview_checks(root, runner=runner)
            label = "Preview check"
        if err:
            print(f"staging-wait: UNREADABLE ({err})", file=sys.stderr)
            return EXIT_UNREADABLE
        if not active_ids:
            return EXIT_EMPTY
        joined = ", ".join(str(run_id) for run_id in active_ids)
        remaining = deadline - monotonic()
        if remaining <= 0:
            print(
                f"staging-wait: TIMED OUT waiting for {label} run(s): {joined}",
                file=sys.stderr,
            )
            return EXIT_OCCUPIED
        print(
            f"staging-wait: waiting for active {label} run(s): {joined}",
            file=sys.stderr,
        )
        sleeper(min(max(1, poll_seconds), remaining))


def read_staging_verified_tags(
    root: Path, *, runner: Runner = subprocess.run
) -> tuple[str, ...] | None:
    """Release tags whose Staging train run concluded `success`. None when unreadable.

    One API call reads the newest 100 successful push runs of the train workflow.
    """
    endpoint = (
        f"repos/{{owner}}/{{repo}}/actions/workflows/{WORKFLOW_FILE}/runs"
        "?event=push&status=success&per_page=100"
    )
    try:
        completed = runner(
            ["gh", "api", endpoint],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=API_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            return None
        payload = json.loads(completed.stdout)
        tags = {
            match.group("tag")
            for raw in payload["workflow_runs"]
            if raw.get("conclusion") == "success"
            and (match := STAGING_TAG_TITLE.search(str(raw["display_title"])))
        }
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.TimeoutExpired,
    ):
        return None
    return tuple(sorted(tags))


def render_queue_lines(queue: ProductionQueue) -> list[str]:
    if queue.error:
        return [f"prod_queue: UNREADABLE ({queue.error})"]
    if not queue.runs:
        return ["prod_queue: empty"]
    return [
        f"prod_queue: run {run.run_id} PROD {run.tag} status={run.status} "
        f"age={run.age_minutes}m {run.url}"
        for run in queue.runs
    ]


def preflight(queue: ProductionQueue) -> tuple[int, list[str]]:
    """Exit 0 when no production run is active, 1 when one is, 4 when unreadable."""
    if queue.error:
        return EXIT_UNREADABLE, [
            f"prod-queue preflight: UNREADABLE ({queue.error}). Do not dispatch."
        ]
    if not queue.runs:
        return EXIT_EMPTY, ["prod-queue preflight: empty. A dispatch is allowed."]
    lines = [
        "prod-queue preflight: BLOCKED. A production run is active. "
        "Do not dispatch: a new dispatch cancels a pending run."
    ]
    for run in queue.runs:
        lines.append(
            f"  run {run.run_id} PROD {run.tag} status={run.status} "
            f"age={run.age_minutes}m {run.url}"
        )
    lines.append("Remedy: wait until each run completes.")
    lines.append(
        "A run that waits for approval and that no live session started may be "
        "cancelled only with an owner reply: gh run cancel <id> --repo wangzitian0/infra2"
    )
    return EXIT_OCCUPIED, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--wait-peer",
        action="store_true",
        required=True,
        help="wait until no peer train operation holds the shared host",
    )
    parser.add_argument(
        "--env",
        choices=("staging", "production"),
        required=True,
        help="current train job environment",
    )
    parser.add_argument(
        "--run-id", type=int, default=None, help="current GitHub run ID"
    )
    parser.add_argument(
        "--timeout", type=int, default=1800, help="wait timeout in seconds"
    )
    parser.add_argument(
        "--poll-seconds", type=int, default=15, help="poll interval in seconds"
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser.add_argument(
        "--github-env",
        type=Path,
        default=None,
        help=(
            "append HOST_ADMISSION (clear, timed_out or unreadable), HOST_ADMISSION_SECONDS "
            "and HOST_ADMISSION_DETAIL to this file (the GITHUB_ENV of the job) and exit 0: "
            f"the operation phase records them as the check {HOST_ADMISSION_CHECK!r}"
        ),
    )
    args = parser.parse_args(argv)
    began = time.monotonic()
    note: dict[str, str] = {}
    code = wait_for_peer_train_operation(
        args.root,
        current_env=args.env,
        current_run_id=args.run_id,
        timeout_seconds=args.timeout,
        poll_seconds=args.poll_seconds,
        note=note,
    )
    if args.github_env is None:
        return code
    outcome = {EXIT_EMPTY: "clear", EXIT_OCCUPIED: "timed_out"}.get(code, "unreadable")
    seconds = round(time.monotonic() - began)
    detail = " ".join(note.get("detail", "").split())[:300]
    with args.github_env.open("a", encoding="utf-8") as fh:
        fh.write(
            f"HOST_ADMISSION={outcome}\n"
            f"HOST_ADMISSION_SECONDS={seconds}\n"
            f"HOST_ADMISSION_DETAIL=waited {seconds} s; {detail}\n"
        )
    return EXIT_EMPTY


__all__ = [
    "ACTIVE_STATUSES",
    "API_TIMEOUT_SECONDS",
    "HOST_ADMISSION_CHECK",
    "OPERATION_PHASE_STEP_NAME",
    "OPS_CHECKS_AUDIT_JOB_PREFIX",
    "OPS_CHECKS_AUDIT_STEP_NAME",
    "OPS_CHECKS_CACHE_STEP_NAME",
    "OPS_CHECKS_WORKFLOW_FILE",
    "PEER_WAIT_STEP_NAME",
    "PREVIEW_JOB_NAME",
    "PREVIEW_RUN_TITLE",
    "PREVIEW_WORKFLOW_FILE",
    "PREVIEW_WORK_STEP_NAMES",
    "PROD_TITLE",
    "STAGING_ANY_TITLE",
    "STAGING_TAG_TITLE",
    "ProductionQueue",
    "ProductionRun",
    "active_host_runs_via_api",
    "find_active_ops_checks_audits",
    "find_active_preview_checks",
    "find_active_train_operations",
    "has_active_production_operation",
    "main",
    "preflight",
    "read_production_queue",
    "read_staging_verified_tags",
    "render_queue_lines",
    "wait_for_audit_turn",
    "wait_for_peer_train_operation",
]


if __name__ == "__main__":
    sys.exit(main())
