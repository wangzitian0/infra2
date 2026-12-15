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
from collections.abc import Mapping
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
OPS_CHECKS_AUDIT_JOB_NAME = "Run scheduled App runtime audits and Canary verification"
OPS_CHECKS_CACHE_STEP_NAME = "Restore App tool caches"
OPS_CHECKS_AUDIT_STEP_NAME = "Run scheduled App runtime audits (#1493)"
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
    # Non-deploy `run_hook_slot` / `dry_run` jobs skip PEER_WAIT_STEP_NAME; they do not hold
    # the host deploy lock even while `Operation phase` runs (#2305 false-block fix).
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


def _staging_train_active(job: Mapping[str, Any]) -> bool:
    """True when a Staging train is in `pre`, holding host in `operation`, or in `post` (#2428)."""
    return (
        _staging_pre_active(job)
        or _staging_operation_holds_host(job)
        or _staging_post_active(job)
    )


def _ops_checks_audit_holds_staging(job: Mapping[str, Any]) -> bool:
    """True when ops-checks `scheduled-app-audit` is past cache setup (not dry-run skipped).

    Asymmetric tie-breaker against `wait_for_staging_train_idle`: `scheduled-app-audit`
    yields only to Staging `pre`, host-holding `operation`, or `post` (never to a Staging
    `operation` waiting inside `PEER_WAIT_STEP_NAME`). Conversely, Staging `operation` yields
    to `scheduled-app-audit` once `Restore App tool caches` completes (non-skipped), so
    manual `workflow_dispatch inputs.task == 'all'` cannot deadlock (#2428).
    """
    if (
        str(job.get("name") or "") != OPS_CHECKS_AUDIT_JOB_NAME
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


def find_active_ops_checks_audits(
    root: Path,
    *,
    exclude_run_id: int | None = None,
    runner: Runner = subprocess.run,
) -> tuple[list[int], str]:
    """Return active `ops-checks.yml` run IDs running `scheduled-app-audit` past setup (#2428)."""
    endpoint = (
        f"repos/{{owner}}/{{repo}}/actions/workflows/{OPS_CHECKS_WORKFLOW_FILE}/runs"
        "?status=in_progress&per_page=20"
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
            return [], f"gh api ops-checks in_progress failed: {detail}"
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
        if raw.get("status") != "in_progress":
            continue
        title = str(raw.get("display_title") or "")
        if PROD_TITLE.search(title) or STAGING_ANY_TITLE.search(title):
            continue
        wf_path = str(raw.get("path") or "")
        if wf_path and wf_path != f".github/workflows/{OPS_CHECKS_WORKFLOW_FILE}":
            continue
        run_id = int(raw["id"])
        if exclude_run_id is not None and run_id == exclude_run_id:
            continue
        jobs_endpoint = (
            f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/jobs?per_page=30"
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
        if any(
            _ops_checks_audit_holds_staging(job)
            for job in jobs
            if isinstance(job, Mapping)
        ):
            active_ids.append(run_id)
    return active_ids, ""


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


def active_host_train_runs_via_api(
    repo: str,
    token: str,
    opener: Any,
    *,
    get_json_fn: Callable[..., dict[str, Any]],
    user_agent: str,
) -> list[int]:
    """Return active Staging/Prod train operation run IDs holding the shared VPS host."""
    data = get_json_fn(
        f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?status=in_progress&per_page=20",
        token,
        opener,
        user_agent,
    )
    active: list[int] = []
    for raw in data.get("workflow_runs") or ():
        title = str(raw.get("display_title") or "")
        is_prod = PROD_TITLE.search(title) is not None
        is_staging = STAGING_ANY_TITLE.search(title) is not None
        if not (is_prod or is_staging):
            continue
        run_id = int(raw["id"])
        jobs = (
            get_json_fn(
                f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=30",
                token,
                opener,
                user_agent,
            ).get("jobs")
            or ()
        )
        predicate = _production_operation_active if is_prod else _staging_train_active
        if any(predicate(job) for job in jobs if isinstance(job, Mapping)):
            active.append(run_id)
    return active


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
) -> int:
    """Wait until no peer train `operation` holds the shared VPS host."""
    if current_env not in ("staging", "production"):
        raise ValueError(f"unsupported current_env: {current_env!r}")
    peer_env = "staging" if current_env == "production" else "production"
    deadline = monotonic() + max(0, timeout_seconds)
    while True:
        active_ids, err = find_active_train_operations(
            root,
            target_env=peer_env,
            exclude_run_id=current_run_id,
            runner=runner,
        )
        if err:
            print(f"peer-wait: UNREADABLE ({err})")
            return EXIT_UNREADABLE
        wait_label = f"{peer_env} operation"
        if not active_ids and current_env == "staging":
            active_ids, err = find_active_ops_checks_audits(
                root,
                exclude_run_id=current_run_id,
                runner=runner,
            )
            if err:
                print(f"peer-wait: UNREADABLE ({err})")
                return EXIT_UNREADABLE
            if active_ids:
                wait_label = "scheduled-app-audit"
        if not active_ids:
            print(f"peer-wait: clear (no active {peer_env} operation)")
            return EXIT_EMPTY
        remaining = deadline - monotonic()
        if remaining <= 0:
            joined = ", ".join(str(run_id) for run_id in active_ids)
            print(f"peer-wait: TIMED OUT waiting for {wait_label} run(s): {joined}")
            return EXIT_OCCUPIED
        joined = ", ".join(str(run_id) for run_id in active_ids)
        print(f"peer-wait: waiting for {wait_label} run(s): {joined}")
        sleeper(min(max(1, poll_seconds), remaining))


def wait_for_staging_train_idle(
    root: Path,
    *,
    timeout_seconds: int = 1800,
    poll_seconds: int = 15,
    runner: Runner = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Wait until no active Staging train (`pre`, `operation`, or `post`) is running (#2428)."""
    deadline = monotonic() + max(0, timeout_seconds)
    while True:
        active_ids, err = find_active_train_operations(
            root,
            target_env="staging",
            include_staging_phases=True,
            runner=runner,
        )
        if err:
            print(f"staging-wait: UNREADABLE ({err})", file=sys.stderr)
            return EXIT_UNREADABLE
        if not active_ids:
            return EXIT_EMPTY
        remaining = deadline - monotonic()
        if remaining <= 0:
            joined = ", ".join(str(run_id) for run_id in active_ids)
            print(
                f"staging-wait: TIMED OUT waiting for staging train run(s): {joined}",
                file=sys.stderr,
            )
            return EXIT_OCCUPIED
        joined = ", ".join(str(run_id) for run_id in active_ids)
        print(
            f"staging-wait: waiting for active staging train run(s): {joined}",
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
    args = parser.parse_args(argv)
    return wait_for_peer_train_operation(
        args.root,
        current_env=args.env,
        current_run_id=args.run_id,
        timeout_seconds=args.timeout,
        poll_seconds=args.poll_seconds,
    )


__all__ = [
    "ACTIVE_STATUSES",
    "API_TIMEOUT_SECONDS",
    "OPERATION_PHASE_STEP_NAME",
    "OPS_CHECKS_AUDIT_JOB_NAME",
    "OPS_CHECKS_AUDIT_STEP_NAME",
    "OPS_CHECKS_CACHE_STEP_NAME",
    "OPS_CHECKS_WORKFLOW_FILE",
    "PEER_WAIT_STEP_NAME",
    "PROD_TITLE",
    "STAGING_ANY_TITLE",
    "STAGING_TAG_TITLE",
    "ProductionQueue",
    "ProductionRun",
    "active_host_train_runs_via_api",
    "find_active_ops_checks_audits",
    "find_active_train_operations",
    "has_active_production_operation",
    "main",
    "preflight",
    "read_production_queue",
    "read_staging_verified_tags",
    "render_queue_lines",
    "wait_for_peer_train_operation",
    "wait_for_staging_train_idle",
]


if __name__ == "__main__":
    sys.exit(main())
