"""Watchdog weekly and daily digest domain logic (#1311).
# alerts-as: monthly-ops-summary

Canonical domain module for aggregating GitHub Actions watchdog runs, auditing
structured alert-recall logs, checking stale open issues, probing estate
application release/health parity via canonical registry & SDK routing
(``common.core.registry.domain_for_service`` and
``infra2_sdk.routing.resolve_service_url``), and rendering Feishu interactive
report cards via ``build_feishu_report_card``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import io
import json
import os
from typing import Any
from urllib.request import Request, urlopen
import zipfile

from common.core.ci_contract import parse_github_time
from common.core.constants import APP_HEALTH_PATH
from common.deploy.routing import resolve_service_url

from common.alerting import (
    REPORT_TITLE_PREFIX,
    build_feishu_report_card,
    deliver_report_card,
)
from common.alerting.types import _one_line
from common.core.registry import domain_for_service, service_attrs
from common.observability.delivery_section import delivery_lines, summarize_delivery

_DEFAULT_URLOPEN = urlopen
_SKIPPED_RUN_EVENTS = frozenset({"push", "pull_request", "pull_request_target"})

WORKFLOW_FILE = "watchdog.yml"
OPS_CHECKS_WORKFLOW_FILE = "ops-checks.yml"
WATCHDOG_JOB_NAME = "Check infra2 host and alert bridge"
DEFAULT_REPOSITORY = "wangzitian0/infra2"
DIGEST_WINDOW_DAYS = 7
DAILY_WINDOW_DAYS = 1
MONTHLY_WINDOW_DAYS = 30
DEFAULT_INTERNAL_DOMAIN = "zitian.party"
JOURNEY_BOARD_URL = "https://wangzitian0.github.io/finance_report/board/"
OPENPANEL_URL = "https://openpanel.zitian.party"
SIGNOZ_URL = "https://signoz.zitian.party"
WATCHDOG_RUNBOOK_URL = "https://github.com/wangzitian0/infra2/blob/main/platform/12.alerting/README.md#out-of-band-watchdog"
STALE_ISSUE_DAYS = 14
DEFAULT_MAX_LOGS = 25
GITHUB_TIMEOUT_S = 15
LOG_TIMEOUT_S = 20
HEALTH_TIMEOUT_S = 5.0
MAX_FAILED_RUN_URLS = 5
MAX_FAILURE_DOMAINS_SHOWN = 5
MAX_STALE_ISSUES_SHOWN = 8
HEALTHY_STATUSES = frozenset({"ok", "healthy"})


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "infra2-watchdog-weekly-digest/1.0",
    }


def _github_fetch_bytes(
    url: str,
    token: str = "",
    *,
    headers: Mapping[str, str] | None = None,
    opener=None,
    timeout: float = GITHUB_TIMEOUT_S,
) -> bytes:
    active_opener = opener or urlopen
    req_headers = dict(headers or _github_headers(token))
    request = Request(url, headers=req_headers, method="GET")
    with active_opener(request, timeout=timeout) as response:  # noqa: S310
        return response.read()


def _github_fetch_json(
    url: str,
    token: str = "",
    *,
    headers: Mapping[str, str] | None = None,
    opener=None,
    timeout: float = GITHUB_TIMEOUT_S,
) -> Any:
    return json.loads(
        _github_fetch_bytes(
            url, token, headers=headers, opener=opener, timeout=timeout
        ).decode("utf-8")
    )


def fetch_recent_runs(
    repository: str,
    token: str,
    *,
    workflow_file: str = WORKFLOW_FILE,
    watchdog_job_name: str = WATCHDOG_JOB_NAME,
    per_page: int = 100,
    now: datetime | None = None,
    window_days: int = DIGEST_WINDOW_DAYS,
    opener=None,
) -> list[dict[str, Any]]:
    """Fetch recent watchdog.yml runs that actually include the watchdog job."""
    active_opener = opener or urlopen
    owner, repo = repository.split("/", 1)
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=window_days)
    matching_runs: list[dict[str, Any]] = []
    page = 1

    while True:
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/workflows/"
            f"{workflow_file}/runs?per_page={per_page}&page={page}"
        )
        payload = _github_fetch_json(
            url, token, opener=active_opener, timeout=GITHUB_TIMEOUT_S
        )
        runs = payload.get("workflow_runs")
        page_runs = runs if isinstance(runs, list) else []
        if not page_runs:
            break

        reached_cutoff = False
        candidates: list[tuple[dict[str, Any], str | int]] = []
        for run in page_runs:
            created = _run_created_at(run)
            if created is None:
                continue
            if created < cutoff:
                reached_cutoff = True
                continue
            if not _is_candidate_watchdog_run(
                run, created, workflow_file, watchdog_job_name
            ):
                continue
            run_id = run.get("id") or run.get("databaseId")
            if not run_id:
                continue
            candidates.append((run, run_id))

        if candidates:
            if opener is None and urlopen is _DEFAULT_URLOPEN and len(candidates) > 1:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    included = list(
                        pool.map(
                            lambda item: _watchdog_run_jobs(
                                repository,
                                token,
                                item[1],
                                job_name=watchdog_job_name,
                                opener=active_opener,
                            ),
                            candidates,
                        )
                    )
            else:
                included = [
                    _watchdog_run_jobs(
                        repository,
                        token,
                        run_id,
                        job_name=watchdog_job_name,
                        opener=active_opener,
                    )
                    for _run, run_id in candidates
                ]
            for (run, _run_id), jobs in zip(candidates, included, strict=True):
                if jobs is not None:
                    # Keep the job list of the one jobs call per run: the weekly
                    # digest summarizes the scheduled jobs from it (#1433).
                    run["jobs"] = [
                        {
                            "name": str(job.get("name") or ""),
                            "conclusion": str(job.get("conclusion") or ""),
                        }
                        for job in jobs
                    ]
                    matching_runs.append(run)

        if reached_cutoff or len(page_runs) < per_page:
            break
        page += 1

    return matching_runs


def fetch_run_jobs(
    repository: str,
    token: str,
    run_id: str | int,
    *,
    per_page: int = 100,
    opener=None,
) -> list[dict[str, Any]]:
    """Fetch jobs for one GitHub Actions workflow run."""
    active_opener = opener or urlopen
    owner, repo = repository.split("/", 1)
    jobs: list[dict[str, Any]] = []
    page = 1
    while True:
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/runs/"
            f"{run_id}/jobs?per_page={per_page}&page={page}"
        )
        payload = _github_fetch_json(
            url, token, opener=active_opener, timeout=GITHUB_TIMEOUT_S
        )
        page_jobs = payload.get("jobs")
        if not isinstance(page_jobs, list) or not page_jobs:
            break
        jobs.extend(page_jobs)
        if len(page_jobs) < per_page:
            break
        page += 1

    return jobs


def _watchdog_run_jobs(
    repository: str,
    token: str,
    run_id: str | int,
    *,
    job_name: str = WATCHDOG_JOB_NAME,
    opener=None,
) -> list[dict[str, Any]] | None:
    """Return the jobs of a run that includes ``job_name`` (or all jobs when empty), else None."""
    jobs = fetch_run_jobs(repository, token, run_id, opener=opener)
    if not job_name or any(
        str(job.get("name") or "") == job_name
        and str(job.get("conclusion") or "").lower() != "skipped"
        for job in jobs
    ):
        return jobs
    return None


def fetch_ops_checks_runs(
    repository: str,
    token: str,
    *,
    now: datetime | None = None,
    window_days: int = DIGEST_WINDOW_DAYS,
    opener=None,
) -> list[dict[str, Any]]:
    """Fetch recent ops-checks.yml runs and their jobs."""
    return fetch_recent_runs(
        repository,
        token,
        workflow_file=OPS_CHECKS_WORKFLOW_FILE,
        watchdog_job_name="",
        now=now,
        window_days=window_days,
        opener=opener,
    )


_ORIG_FETCH_RECENT_RUNS = fetch_recent_runs


def run_includes_job(
    repository: str,
    token: str,
    run_id: str | int,
    *,
    job_name: str = WATCHDOG_JOB_NAME,
    opener=None,
) -> bool:
    """Return whether a workflow run contains the out-of-band watchdog job."""
    return any(
        str(job.get("name") or "") == job_name
        and str(job.get("conclusion") or "").lower() != "skipped"
        for job in fetch_run_jobs(repository, token, run_id, opener=opener)
    )


def _run_created_at(run: Mapping[str, Any]) -> datetime | None:
    created_at = run.get("created_at")
    if not isinstance(created_at, str):
        return None
    try:
        return _parse_iso8601(created_at)
    except ValueError:
        return None


def _is_candidate_watchdog_run(
    run: Mapping[str, Any],
    created: datetime,
    workflow_file: str,
    watchdog_job_name: str,
) -> bool:
    """Return whether a workflow run is a candidate for the watchdog job."""
    event_name = str(run.get("event") or "").strip().lower()
    if event_name in _SKIPPED_RUN_EVENTS:
        return False
    if (
        workflow_file == WORKFLOW_FILE
        and watchdog_job_name == WATCHDOG_JOB_NAME
        and event_name == "schedule"
    ):
        return (created.hour == 2 and 17 <= created.minute < 37) or (
            created.hour == 0 and created.minute == 0 and created.second == 0
        )
    return True


def fetch_run_log(
    repository: str, token: str, run_id: str | int, *, opener=None
) -> str:
    """Fetch and decode the GitHub Actions log archive for one workflow run."""
    owner, repo = repository.split("/", 1)
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/runs/{run_id}/logs"
    payload = _github_fetch_bytes(url, token, opener=opener, timeout=LOG_TIMEOUT_S)
    return _decode_log_payload(payload)


def fetch_recent_run_logs(
    repository: str,
    token: str,
    runs: list[dict[str, Any]],
    *,
    max_logs: int = DEFAULT_MAX_LOGS,
    log_fetcher=None,
) -> dict[str, str]:
    """Fetch logs for recent runs; encode fetch failures as review events."""
    active_fetcher = log_fetcher or fetch_run_log
    logs: dict[str, str] = {}
    for run in runs[: max(0, max_logs)]:
        run_id = run.get("id") or run.get("databaseId")
        if not run_id:
            continue
        key = str(run_id)
        try:
            logs[key] = active_fetcher(repository, token, key)
        except Exception as exc:  # noqa: BLE001 - digest must not fail closed on logs.
            logs[key] = json.dumps(
                {
                    "event": "watchdog.digest.log_fetch_failure",
                    "status": "fail",
                    "run_id": key,
                    "error": _one_line(str(exc)),
                },
                sort_keys=True,
            )
    return logs


def _decode_log_payload(payload: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            chunks: list[str] = []
            for name in sorted(archive.namelist()):
                if name.endswith("/"):
                    continue
                with archive.open(name) as handle:
                    chunks.append(handle.read().decode("utf-8", errors="replace"))
            return "\n".join(chunks)
    except zipfile.BadZipFile:
        return payload.decode("utf-8", errors="replace")


def _parse_iso8601(value: str) -> datetime:
    parsed = parse_github_time(value)
    if parsed is None:
        raise ValueError(f"invalid ISO8601 timestamp: {value!r}")
    return parsed


def recent_weekly_runs(
    runs: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    window_days: int = DIGEST_WINDOW_DAYS,
) -> list[dict[str, Any]]:
    """Return workflow runs created inside the digest window."""
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=window_days)
    recent: list[dict[str, Any]] = []
    for run in runs:
        created_at = run.get("created_at")
        if not isinstance(created_at, str):
            continue
        try:
            created = _parse_iso8601(created_at)
        except ValueError:
            continue
        if created >= cutoff:
            recent.append(run)
    return recent


def summarize_weekly_runs(
    runs: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    window_days: int = DIGEST_WINDOW_DAYS,
) -> dict[str, Any]:
    """Aggregate workflow run health summary over ``window_days``."""
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=window_days)
    recent = recent_weekly_runs(runs, now=current, window_days=window_days)
    totals: dict[str, int] = {
        "success": 0,
        "failure": 0,
        "cancelled": 0,
        "timed_out": 0,
        "other": 0,
    }
    failed_urls: list[str] = []
    for run in recent:
        conclusion = str(run.get("conclusion") or "").lower()
        html_url = str(run.get("html_url") or "")
        if conclusion == "success":
            totals["success"] += 1
        elif conclusion in ("failure", "timed_out"):
            totals["failure"] += 1
            if conclusion == "timed_out":
                totals["timed_out"] += 1
            if html_url:
                failed_urls.append(html_url)
        elif conclusion == "cancelled":
            totals["cancelled"] += 1
        else:
            totals["other"] += 1

    total_count = len(recent)
    success_rate = (totals["success"] / total_count * 100.0) if total_count else 0.0
    failure_rate = (totals["failure"] / total_count * 100.0) if total_count else 0.0
    return {
        "total_runs": total_count,
        "success_count": totals["success"],
        "failure_count": totals["failure"],
        "cancelled_count": totals["cancelled"],
        "timed_out_count": totals["timed_out"],
        "other_count": totals["other"],
        "success_rate_pct": round(success_rate, 2),
        "failure_rate_pct": round(failure_rate, 2),
        "failed_run_urls": failed_urls[:MAX_FAILED_RUN_URLS],
        "window_days": window_days,
        "week_start_utc": cutoff.date().isoformat(),
        "week_end_utc": current.date().isoformat(),
    }


def summarize_ops_checks_jobs(
    runs: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    window_days: int = DIGEST_WINDOW_DAYS,
) -> dict[str, dict[str, int]]:
    """Summarize ops-checks runs by job or workflow name over ``window_days``."""
    recent = recent_weekly_runs(list(runs), now=now, window_days=window_days)
    by_job: dict[str, dict[str, int]] = {}
    entries: list[tuple[str, str]] = []
    for run in recent:
        jobs = run.get("jobs")
        if isinstance(jobs, list) and jobs:
            # One entry per job of the run; a skipped job did not run.
            entries.extend(
                (str(job.get("name") or "").strip(), str(job.get("conclusion") or ""))
                for job in jobs
                if isinstance(job, Mapping)
                and str(job.get("conclusion") or "").lower() != "skipped"
            )
        else:
            entries.append(
                (
                    str(run.get("job_name") or run.get("name") or "ops-checks").strip(),
                    str(run.get("conclusion") or ""),
                )
            )
    for job_name, raw_conclusion in entries:
        if not job_name:
            continue
        counts = by_job.setdefault(
            job_name, {"total": 0, "success": 0, "failure": 0, "other": 0}
        )
        counts["total"] += 1
        conclusion = raw_conclusion.lower()
        if conclusion == "success":
            counts["success"] += 1
        elif conclusion in {"failure", "timed_out"}:
            counts["failure"] += 1
        else:
            counts["other"] += 1
    return dict(sorted(by_job.items()))


def summarize_watchdog_log_events(logs_by_run: Mapping[str, str]) -> dict[str, Any]:
    """Review structured watchdog logs for alert recall evidence."""
    failure_domains: Counter[str] = Counter()
    reviewed_run_count = len(logs_by_run)
    structured_event_run_count = 0
    alertable_run_count = 0
    delivery_success_run_count = 0
    delivery_failure_run_count = 0
    fallback_issue_run_count = 0
    missing_alert_evidence_run_count = 0
    failed_check_count = 0
    log_fetch_error_count = 0
    dry_run_excluded_run_count = 0

    for log_text in logs_by_run.values():
        events = list(_parse_watchdog_events(log_text))
        if events:
            structured_event_run_count += 1
        # A manual dry run sends nothing: it is no alert, so it cannot lack delivery
        # evidence. Count it so the exclusion stays visible.
        if any(event.get("dry_run") is True for event in events):
            dry_run_excluded_run_count += 1
            continue
        check_failures = [
            event
            for event in events
            if event.get("event") == "watchdog.check"
            and str(event.get("status") or "").lower() == "fail"
        ]
        failed_check_count += len(check_failures)
        for event in check_failures:
            domain = str(event.get("failure_domain") or "unknown")
            failure_domains[domain] += 1

        complete_failure = any(
            event.get("event") == "watchdog.run.complete"
            and str(event.get("status") or "").lower() == "fail"
            and _as_int(event.get("failure_count")) > 0
            for event in events
        )
        paged_failures = [
            event for event in check_failures if event.get("route") != "report"
        ]
        alertable = bool(paged_failures) or complete_failure
        if alertable:
            alertable_run_count += 1

        delivery_success = any(
            event.get("event") == "watchdog.delivery.success" for event in events
        )
        delivery_failures = [
            event
            for event in events
            if event.get("event") == "watchdog.delivery.failure"
        ]
        fallback_issue = any(
            str(event.get("fallback_issue_url") or "").strip()
            for event in delivery_failures
        )
        if delivery_success:
            delivery_success_run_count += 1
        if delivery_failures:
            delivery_failure_run_count += 1
        if fallback_issue:
            fallback_issue_run_count += 1
        if alertable and not delivery_success and not fallback_issue:
            missing_alert_evidence_run_count += 1
        if any(
            event.get("event") == "watchdog.digest.log_fetch_failure"
            for event in events
        ):
            log_fetch_error_count += 1

    recalled_runs = delivery_success_run_count + fallback_issue_run_count
    recall_pct = (
        round(recalled_runs / alertable_run_count * 100.0, 2)
        if alertable_run_count
        else 100.0
    )
    return {
        "reviewed_run_count": reviewed_run_count,
        "structured_event_run_count": structured_event_run_count,
        "alertable_run_count": alertable_run_count,
        "delivery_success_run_count": delivery_success_run_count,
        "delivery_failure_run_count": delivery_failure_run_count,
        "fallback_issue_run_count": fallback_issue_run_count,
        "missing_alert_evidence_run_count": missing_alert_evidence_run_count,
        "alert_recall_evidence_pct": recall_pct,
        "failed_check_count": failed_check_count,
        "failure_domain_counts": dict(sorted(failure_domains.items())),
        "log_fetch_error_count": log_fetch_error_count,
        "dry_run_excluded_run_count": dry_run_excluded_run_count,
    }


BACKUP_CHECK_NAMES = (
    "infra2-backup-production",
    "infra2-backup-staging",
    "infra2-restore-rehearsal",
)


def summarize_backup_checks(
    logs_by_run: Mapping[str, str],
) -> dict[str, dict[str, int]]:
    """Count the ok and fail events of each backup check. Dry-run runs are skipped."""
    counts: dict[str, dict[str, int]] = {
        name: {"ok": 0, "fail": 0} for name in BACKUP_CHECK_NAMES
    }
    for log_text in logs_by_run.values():
        events = _parse_watchdog_events(log_text)
        if any(event.get("dry_run") is True for event in events):
            continue
        for event in events:
            name = str(event.get("name") or "")
            if event.get("event") != "watchdog.check" or name not in counts:
                continue
            status = str(event.get("status") or "").lower()
            if status in ("ok", "fail"):
                counts[name][status] += 1
    return counts


def _parse_watchdog_events(log_text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    events: list[dict[str, Any]] = []
    for line in log_text.splitlines():
        start = line.find("{")
        while start >= 0:
            candidate = line[start:].strip()
            try:
                parsed, _end = decoder.raw_decode(candidate)
            except json.JSONDecodeError:
                start = line.find("{", start + 1)
                continue
            if isinstance(parsed, dict) and str(parsed.get("event") or "").startswith(
                "watchdog."
            ):
                events.append(parsed)
            break
    return events


def _as_int(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def fetch_stale_open_issues(
    repository: str,
    token: str,
    *,
    stale_days: int = STALE_ISSUE_DAYS,
    per_page: int = 100,
    now: datetime | None = None,
    opener=None,
) -> list[dict[str, Any]]:
    """Open issues (not PRs) untouched for ``stale_days``+, oldest-updated first."""
    active_opener = opener or urlopen
    owner, repo = repository.split("/", 1)
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=stale_days)
    stale: list[dict[str, Any]] = []
    page = 1

    while True:
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/issues"
            f"?state=open&sort=updated&direction=asc&per_page={per_page}&page={page}"
        )
        page_issues = _github_fetch_json(
            url, token, opener=active_opener, timeout=GITHUB_TIMEOUT_S
        )
        if not isinstance(page_issues, list) or not page_issues:
            break

        reached_fresh = False
        for issue in page_issues:
            if not isinstance(issue, dict) or "pull_request" in issue:
                continue
            updated = (
                _parse_iso8601(issue["updated_at"]) if issue.get("updated_at") else None
            )
            if updated is None:
                continue
            if updated >= cutoff:
                reached_fresh = True
                continue
            stale.append(issue)

        if reached_fresh or len(page_issues) < per_page:
            break
        page += 1

    return stale


def summarize_stale_issues(issues: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "number": issue.get("number"),
            "title": _one_line(str(issue.get("title") or "")),
            "url": issue.get("html_url"),
            "updated_at": issue.get("updated_at"),
        }
        for issue in issues
    ]


def _estate_app_health_specs() -> tuple[tuple[str, str, str], ...]:
    """Derive production App health specs from ``harness/apps.yaml`` and registry metadata."""
    from common.core.registry import service_attrs
    from common.deploy.instance_names import load_app_rows

    metas = service_attrs()
    specs: list[tuple[str, str, str]] = []
    for row in load_app_rows():
        if row.release_line:
            continue
        service_id = f"{row.id}/app"
        meta = metas.get(service_id)
        if meta is not None and meta.not_yet_in_production:
            continue
        specs.append((row.id, service_id, row.label))
    return tuple(specs)


def fetch_estate_app_health(
    internal_domain: str = DEFAULT_INTERNAL_DOMAIN,
    *,
    timeout: float = HEALTH_TIMEOUT_S,
    opener=None,
) -> list[dict[str, Any]]:
    """Probe Production vs. Staging /api/health endpoints via canonical SDK routing."""
    active_opener = opener or urlopen
    specs = _estate_app_health_specs()
    results: list[dict[str, Any]] = []
    attrs = service_attrs()
    for app_id, service_id, slug in specs:
        custom_domain = domain_for_service(service_id)
        service_domain = custom_domain or internal_domain
        meta = attrs.get(service_id)
        health_path = (
            meta.health_path if meta is not None else None
        ) or APP_HEALTH_PATH
        envs: dict[str, dict[str, str]] = {}
        for env_name in ("production", "staging"):
            url = (
                f"https://{custom_domain}{health_path}"
                if env_name == "production" and custom_domain
                else resolve_service_url(
                    slug,
                    env_name,
                    base_domain=service_domain,
                    path=health_path,
                )
            )
            try:
                payload = _github_fetch_json(
                    url,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "infra2-watchdog-weekly-digest/1.0",
                    },
                    opener=active_opener,
                    timeout=timeout,
                )
                status = str(payload.get("status") or "unknown")
                version = str(
                    payload.get("version")
                    or payload.get("app_version")
                    or payload.get("git_sha")
                    or "unknown"
                )
            except Exception as exc:  # noqa: BLE001 - digest probes are best-effort
                status = f"unreachable ({type(exc).__name__})"
                version = "unknown"
            envs[env_name] = {"status": status, "version": version, "url": url}
        prod_v = envs["production"]["version"]
        stg_v = envs["staging"]["version"]
        prod_ok = envs["production"]["status"].strip().lower() in HEALTHY_STATUSES
        stg_ok = envs["staging"]["status"].strip().lower() in HEALTHY_STATUSES
        parity = (
            "in_sync"
            if prod_v != "unknown" and prod_v == stg_v and prod_ok and stg_ok
            else ("ahead_or_drift" if stg_v != prod_v else "unknown")
        )
        results.append(
            {
                "app": app_id,
                "production": envs["production"],
                "staging": envs["staging"],
                "parity": parity,
            }
        )
    return results


def collect_weekly_stability_section(
    env: Mapping[str, str],
    *,
    now: datetime | None = None,
    limit_days: int = DIGEST_WINDOW_DAYS,
    vps_ledger_reader=None,
    outages_fetcher=None,
) -> tuple[str, list[str]]:
    """Collect 7-day availability ledger and correlate with Cloudflare outages."""
    import subprocess
    from common.observability.ledger import (
        WORST_SIGNALS_SHOWN,
        _format_degraded_signal_line,
    )
    from common.observability.stability_report import (
        DEFAULT_OUTAGES_URL,
        OPTIONAL_ENVIRONMENTS,
        REQUIRED_ENVIRONMENT,
        _summarize_all_environments,
        fetch_outages,
        read_vps_ledger,
    )

    current_now = now or datetime.now(UTC)
    active_reader = vps_ledger_reader or read_vps_ledger
    active_outages_fetcher = outages_fetcher or fetch_outages

    outages_url = (
        env.get("INFRA2_WATCHDOG_OUTAGES_URL") or DEFAULT_OUTAGES_URL
    ).strip()
    if not outages_url:
        raise RuntimeError("INFRA2_WATCHDOG_OUTAGES_URL is required")
    token = (env.get("INFRA2_WATCHDOG_WORKER_STATUS_TOKEN") or "").strip()

    ledgers: dict[str, Mapping[str, Any] | str] = {
        REQUIRED_ENVIRONMENT: active_reader(env, REQUIRED_ENVIRONMENT)
    }
    for environment in OPTIONAL_ENVIRONMENTS:
        try:
            ledgers[environment] = active_reader(env, environment)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            ledgers[environment] = str(exc)

    outages = active_outages_fetcher(outages_url, token)

    prod_summary, staging_lines = _summarize_all_environments(
        ledgers, outages, current_now, limit_days=limit_days
    )

    unavail = prod_summary.get("unavailability") or {}
    outage_count = unavail.get("outage_count", 0)
    outage_min = unavail.get("outage_minutes", 0.0)
    outage_suffix = f" ({outage_min}m)" if outage_min > 0 else ""

    perfect_count = prod_summary["perfect_count"]
    signal_count = prod_summary["signal_count"]
    probe_perfect = prod_summary.get("probe_perfect_count", perfect_count)
    perfect_part = f"Signals at 100%: {perfect_count}/{signal_count}"
    if probe_perfect != perfect_count:
        perfect_part += f" (无探针故障: {probe_perfect}/{signal_count})"

    prod_line = (
        f"Production availability: {prod_summary['overall_uptime_pct']}% · "
        f"{perfect_part} · "
        f"Cloudflare outages: {outage_count}{outage_suffix}"
    )
    lines = [prod_line, *staging_lines]
    unavail_min = float(unavail.get("minutes") or 0.0)
    if unavail_min > 0:
        gap_min = float(unavail.get("gap_minutes") or 0.0)
        lines.append(
            f"Unavailability breakdown: {unavail_min} min total "
            f"({gap_min} min probe-runner gap, {outage_min} min Cloudflare outage)"
        )
    degraded = [
        item for item in prod_summary.get("signals", []) if item.get("fail", 0) > 0
    ][:WORST_SIGNALS_SHOWN]
    for item in degraded:
        lines.append(f"Degraded signal: {_format_degraded_signal_line(item)}")
    section_text = "\n".join(lines)
    return section_text, lines


def _resolve_stability_lines(
    summary: Mapping[str, Any],
    *,
    stability_lines: Sequence[str] | None = None,
    stability_section: str | Sequence[str] | None = None,
) -> list[str]:
    """Resolve stability report lines from arguments or summary mapping."""
    if stability_lines is not None:
        return list(stability_lines)
    if stability_section is not None:
        if isinstance(stability_section, (list, tuple)):
            return list(stability_section)
        if isinstance(stability_section, str) and stability_section.strip():
            return [
                line.strip()
                for line in stability_section.strip().splitlines()
                if line.strip()
            ]
    if summary.get("stability_lines") is not None:
        raw = summary["stability_lines"]
        if isinstance(raw, (list, tuple)):
            return list(raw)
    if summary.get("stability_section") is not None:
        raw = summary["stability_section"]
        if (
            isinstance(raw, tuple)
            and len(raw) == 2
            and isinstance(raw[1], (list, tuple))
        ):
            return list(raw[1])
        if isinstance(raw, (list, tuple)):
            return list(raw)
        if isinstance(raw, str) and raw.strip():
            return [line.strip() for line in raw.strip().splitlines() if line.strip()]
    return []


def _delivery_lines(summary: Mapping[str, Any]) -> list[str]:
    """The Delivery lines of the digest. A failed read of the records shows as one line.

    The last line names the newest record that was read: the records come from the
    delivery ledger, and a ledger that stopped would give old numbers as new ones.
    """
    if summary.get("delivery_error"):
        return [f"stage records unavailable ({summary['delivery_error']})"]
    lines = delivery_lines(summary.get("delivery") or {})
    newest = summary.get("delivery_newest")
    return [*lines, f"newest record: {newest}"] if lines and newest else lines


def _digest_cadence(summary: Mapping[str, Any]) -> tuple[str, int]:
    window_days = _as_int(summary.get("window_days")) or DIGEST_WINDOW_DAYS
    if window_days >= MONTHLY_WINDOW_DAYS:
        return "monthly", window_days
    if window_days == 1:
        return "daily", window_days
    return "weekly", window_days


def build_digest_message(
    summary: Mapping[str, Any],
    repository: str,
    *,
    stability_lines: Sequence[str] | None = None,
    stability_section: str | Sequence[str] | None = None,
) -> str:
    """Build a compact weekly, monthly, or daily digest message."""
    cadence, _ = _digest_cadence(summary)
    lines = [
        f"{REPORT_TITLE_PREFIX}[WATCHDOG DIGEST] Infra2 out-of-band {cadence} summary",
        f"Repository: {repository}",
        f"Window (UTC): {summary['week_start_utc']} -> {summary['week_end_utc']}",
        (
            f"Runs: {summary['total_runs']} | Success: {summary['success_count']} | "
            f"Failure: {summary['failure_count']} | Cancelled: {summary['cancelled_count']} | "
            f"Other: {summary['other_count']}"
        ),
        f"Success rate: {summary['success_rate_pct']}%",
    ]
    failed_urls = summary.get("failed_run_urls", [])
    if isinstance(failed_urls, list) and failed_urls:
        lines.append("")
        lines.append("Recent failed runs:")
        for url in failed_urls:
            lines.append(f"- {url}")
    audit = summary.get("log_audit")
    if isinstance(audit, Mapping):
        lines.append("")
        lines.append("Alert recall audit:")
        lines.append(
            f"Reviewed runs: {audit['reviewed_run_count']} | "
            f"Structured-event runs: {audit['structured_event_run_count']} | "
            f"Failed checks: {audit['failed_check_count']}"
        )
        lines.append(
            f"Alertable runs: {audit['alertable_run_count']} | "
            f"Delivery success: {audit['delivery_success_run_count']} | "
            f"Delivery failure: {audit['delivery_failure_run_count']} | "
            f"Fallback issues: {audit['fallback_issue_run_count']} | "
            f"Missing evidence: {audit['missing_alert_evidence_run_count']} | "
            f"Recall evidence: {audit['alert_recall_evidence_pct']}%"
        )
        if audit.get("dry_run_excluded_run_count"):
            lines.append(f"Dry runs excluded: {audit['dry_run_excluded_run_count']}")
        domains = audit.get("failure_domain_counts")
        if isinstance(domains, Mapping) and domains:
            domain_text = ", ".join(
                f"{name}={count}"
                for name, count in sorted(
                    domains.items(), key=lambda item: (-int(item[1]), str(item[0]))
                )[:MAX_FAILURE_DOMAINS_SHOWN]
            )
            lines.append(f"Failure domains: {domain_text}")
        if audit.get("log_fetch_error_count"):
            lines.append(f"Log fetch errors: {audit['log_fetch_error_count']}")
    backup_checks = summary.get("backup_checks")
    if isinstance(backup_checks, Mapping):
        observed = sum(int(c["ok"]) + int(c["fail"]) for c in backup_checks.values())
        lines.append("")
        lines.append("Backup checks:")
        if observed == 0:
            lines.append("none observed in the reviewed logs")
        for name in BACKUP_CHECK_NAMES:
            counts = backup_checks.get(name, {"ok": 0, "fail": 0})
            lines.append(f"{name}: ok {counts['ok']} | fail {counts['fail']}")
    stab_lines = _resolve_stability_lines(
        summary,
        stability_lines=stability_lines,
        stability_section=stability_section,
    )
    if stab_lines:
        lines.append("")
        lines.append("Availability (ledger ∩ /outages):")
        for entry in stab_lines:
            clean = entry[2:].strip() if entry.startswith(("- ", "• ")) else entry
            lines.append(f"- {clean}")
    estate_apps = summary.get("estate_apps")
    if isinstance(estate_apps, list) and estate_apps:
        lines.append("")
        lines.append("Estate app release parity:")
        for app_entry in estate_apps:
            if not isinstance(app_entry, Mapping):
                continue
            prod = app_entry.get("production") or {}
            stg = app_entry.get("staging") or {}
            lines.append(
                f"- {app_entry.get('app')}: prod={prod.get('version')} ({prod.get('status')}) | "
                f"staging={stg.get('version')} ({stg.get('status')}) [{app_entry.get('parity')}]"
            )
    ops_jobs = summary.get("ops_checks_jobs")
    if isinstance(ops_jobs, Mapping) and ops_jobs:
        lines.append("")
        lines.append("Ops-checks scheduled jobs:")
        for job_name, counts in sorted(ops_jobs.items()):
            if not isinstance(counts, Mapping):
                continue
            lines.append(
                f"- {job_name}: {counts.get('success', 0)}/{counts.get('total', 0)} ok "
                f"(fail={counts.get('failure', 0)})"
            )
    delivery = _delivery_lines(summary)
    if delivery:
        lines.append("")
        lines.append("Delivery (stage records):")
        lines.extend(f"- {line}" for line in delivery)
    stale_issues = summary.get("stale_issues")
    if isinstance(stale_issues, list) and stale_issues:
        lines.append("")
        lines.append(f"Stale open issues ({STALE_ISSUE_DAYS}+ days untouched):")
        for issue in stale_issues[:MAX_STALE_ISSUES_SHOWN]:
            lines.append(f"- #{issue['number']} {issue['title']} ({issue['url']})")
        if len(stale_issues) > MAX_STALE_ISSUES_SHOWN:
            lines.append(f"  ...and {len(stale_issues) - MAX_STALE_ISSUES_SHOWN} more")
    lines.append("")
    lines.append(f"Runbook: {WATCHDOG_RUNBOOK_URL}")
    return "\n".join(lines)


build_digest_text = build_digest_message


BACKUP_CHECK_LABELS = {
    "infra2-backup-production": "生产备份",
    "infra2-backup-staging": "预发备份",
    "infra2-restore-rehearsal": "恢复演练",
}


def _backup_checks_kpi_text(backup_checks: Mapping[str, Any]) -> str:
    """Text of the backup KPI. A check without events shows ⚪, never a green count."""
    observed = sum(
        _as_int(counts.get("ok")) + _as_int(counts.get("fail"))
        for counts in backup_checks.values()
        if isinstance(counts, Mapping)
    )
    if observed == 0:
        return "⚪ none observed"
    parts = []
    for name in BACKUP_CHECK_NAMES:
        counts = backup_checks.get(name, {})
        ok = _as_int(counts.get("ok"))
        fail = _as_int(counts.get("fail"))
        icon = "🔴" if fail else ("🟢" if ok else "⚪")
        parts.append(f"{icon} {BACKUP_CHECK_LABELS[name]} ok {ok}/fail {fail}")
    return " · ".join(parts)


def build_digest_card(
    summary: Mapping[str, Any],
    repository: str,
    *,
    stability_lines: Sequence[str] | None = None,
    stability_section: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a Feishu interactive card for the weekly, monthly, or daily digest."""
    cadence, window_days = _digest_cadence(summary)
    failure_count = _as_int(summary.get("failure_count"))
    audit = (
        summary.get("log_audit")
        if isinstance(summary.get("log_audit"), Mapping)
        else {}
    )
    missing_recall = _as_int(audit.get("missing_alert_evidence_run_count"))
    recall_pct = audit.get("alert_recall_evidence_pct", 100.0)
    stale_issues = (
        summary.get("stale_issues")
        if isinstance(summary.get("stale_issues"), list)
        else []
    )
    is_healthy = failure_count == 0 and missing_recall == 0
    template = "green" if is_healthy else ("orange" if missing_recall == 0 else "red")
    icon = "🟢" if is_healthy else ("🟡" if missing_recall == 0 else "🔴")
    header_title = (
        f"{icon} {REPORT_TITLE_PREFIX}[WATCHDOG DIGEST] "
        f"Infra2 out-of-band {cadence} summary"
    )
    rate_pct = float(summary.get("success_rate_pct", 0.0))
    rate_icon = (
        "🟢"
        if failure_count == 0 and rate_pct >= 99.0
        else ("🟡" if rate_pct >= 90.0 else "🔴")
    )
    recall_icon = "🟢" if missing_recall == 0 else "🔴"
    kpi_fields = [
        (
            "巡检成功率 (Watchdog)",
            f"{rate_icon} {summary['success_count']}/{summary['total_runs']} ({rate_pct}%)",
        ),
        (
            "告警召回率 (Recall)",
            f"{recall_icon} {recall_pct}% (缺失: {missing_recall})",
        ),
        (
            "统计窗口 (Window UTC)",
            f"{summary['week_start_utc']} → {summary['week_end_utc']}",
        ),
        (
            "仓库与陈旧工单 (Repo & Stale)",
            f"`{repository}` · {len(stale_issues)} stale",
        ),
    ]
    backup_checks = summary.get("backup_checks")
    if isinstance(backup_checks, Mapping):
        kpi_fields.append(("备份检查 (Backup)", _backup_checks_kpi_text(backup_checks)))
    sections: list[str] = []
    hr_after: set[int] = set()

    estate_apps = summary.get("estate_apps")
    if isinstance(estate_apps, list) and estate_apps:
        app_lines = ["**📦 核心应用版本与健康对齐 (Estate Parity)**"]
        for app_entry in estate_apps:
            if not isinstance(app_entry, Mapping):
                continue
            prod = app_entry.get("production") or {}
            stg = app_entry.get("staging") or {}
            parity = app_entry.get("parity", "unknown")
            if parity == "in_sync":
                parity_badge = "🟢 对齐 (in_sync)"
            elif parity == "ahead_or_drift":
                parity_badge = "🟡 预发领先或漂移 (ahead_or_drift)"
            else:
                parity_badge = "⚪ 未知 (unknown)"
            prod_label = f"[Prod]({prod['url']})" if prod.get("url") else "Prod"
            stg_label = f"[Staging]({stg['url']})" if stg.get("url") else "Staging"
            app_lines.append(
                f"• **{app_entry.get('app')}** — {parity_badge}  "
                f"{prod_label}: `{prod.get('version')}` ({prod.get('status')}) · "
                f"{stg_label}: `{stg.get('version')}` ({stg.get('status')})"
            )
        sections.append("\n".join(app_lines))
        hr_after.add(len(sections) - 1)

    stab_lines = _resolve_stability_lines(
        summary,
        stability_lines=stability_lines,
        stability_section=stability_section,
    )
    if stab_lines:
        window_days = _as_int(summary.get("window_days")) or DIGEST_WINDOW_DAYS
        if window_days >= MONTHLY_WINDOW_DAYS:
            card_title = f"**📈 月度运行质量汇总（{window_days}d）**"
        else:
            card_title = f"**📈 可用率账本与公网中断对账（{window_days}d）**"
        card_lines = [card_title]
        for entry in stab_lines:
            clean = entry[2:].strip() if entry.startswith(("- ", "• ")) else entry
            if clean.startswith(("🟢", "🟡", "🔴", "⏱️")):
                card_lines.append(f"• {clean}")
            elif clean.startswith("Degraded signal:"):
                detail = clean.removeprefix("Degraded signal:").strip()
                card_lines.append(f"  • {detail}")
            elif clean.startswith("Unavailability breakdown:"):
                card_lines.append(f"• ⏱️ {clean}")
            elif "100.0%" in clean and "0/" not in clean:
                card_lines.append(f"• 🟢 {clean}")
            else:
                card_lines.append(f"• 🟡 {clean}")
        sections.append("\n".join(card_lines))
        hr_after.add(len(sections) - 1)

    if audit:
        domains = audit.get("failure_domain_counts")
        domain_text = (
            ", ".join(
                f"`{name}`={count}"
                for name, count in sorted(
                    domains.items(), key=lambda item: (-int(item[1]), str(item[0]))
                )[:MAX_FAILURE_DOMAINS_SHOWN]
            )
            if isinstance(domains, Mapping) and domains
            else "none (无)"
        )
        audit_lines = [
            "**🔔 告警召回与投递审计 (Recall Audit)**",
            (
                f"• **日志抽检**：已审计 **{audit.get('reviewed_run_count', 0)}** 次运行 "
                f"（结构化事件 **{audit.get('structured_event_run_count', 0)}** 次 · "
                f"失败检查 **{audit.get('failed_check_count', 0)}** 项）"
            ),
            (
                f"• **召回闭环**：应告警 **{audit.get('alertable_run_count', 0)}** 次 · "
                f"投递成功 **{audit.get('delivery_success_run_count', 0)}** 次 · "
                f"兜底建单 **{audit.get('fallback_issue_run_count', 0)}** 次 · "
                f"缺失证据 **{audit.get('missing_alert_evidence_run_count', 0)}** 次 · "
                f"试运行已排除 **{audit.get('dry_run_excluded_run_count', 0)}** 次"
            ),
            f"• **故障域分布**：{domain_text}",
        ]
        if audit.get("log_fetch_error_count"):
            audit_lines.append(
                f"• ⚠️ **日志拉取异常**：{audit['log_fetch_error_count']} 次"
            )
        sections.append("\n".join(audit_lines))

    ops_jobs = summary.get("ops_checks_jobs")
    if isinstance(ops_jobs, Mapping) and ops_jobs:
        job_lines = ["**🧭 Ops-Checks 巡检作业全貌 (Scheduled Jobs)**"]
        for job_name, counts in sorted(ops_jobs.items()):
            if not isinstance(counts, Mapping):
                continue
            badge = "🟢" if _as_int(counts.get("failure")) == 0 else "🔴"
            job_lines.append(
                f"• {badge} **{job_name}**: `{counts.get('success', 0)}/{counts.get('total', 0)}` "
                f"(失败: {counts.get('failure', 0)})"
            )
        sections.append("\n".join(job_lines))

    delivery = _delivery_lines(summary)
    if delivery:
        sections.append(
            "**🚚 交付记录 (Delivery)**\n" + "\n".join(f"• {line}" for line in delivery)
        )

    failed_urls = summary.get("failed_run_urls", [])
    if isinstance(failed_urls, list) and failed_urls:
        fail_lines = ["**🚨 近期失败运行 (Recent Failed Runs)**"] + [
            f"• [{url.rsplit('/', 1)[-1]}]({url})"
            for url in failed_urls[:MAX_FAILED_RUN_URLS]
        ]
        sections.append("\n".join(fail_lines))

    if stale_issues:
        issue_lines = [
            f"**🗂️ 陈旧未关闭工单 (Stale Open Issues · {STALE_ISSUE_DAYS}+ days untouched)**"
        ] + [
            f"• [#{issue['number']}]({issue['url']}) {issue['title']}"
            for issue in stale_issues[:MAX_STALE_ISSUES_SHOWN]
        ]
        if len(stale_issues) > MAX_STALE_ISSUES_SHOWN:
            issue_lines.append(
                f"• …and {len(stale_issues) - MAX_STALE_ISSUES_SHOWN} more"
            )
        sections.append("\n".join(issue_lines))

    actions = [
        ("Core Journey 看板", JOURNEY_BOARD_URL, "primary"),
        ("OpenPanel 漏斗", OPENPANEL_URL, "default"),
        ("SigNoz 监控", SIGNOZ_URL, "default"),
        ("Watchdog Runbook", WATCHDOG_RUNBOOK_URL, "default"),
    ]
    return build_feishu_report_card(
        title=header_title,
        template=template,
        kpi_fields=kpi_fields,
        sections=sections,
        actions=actions,
        hr_after_sections=hr_after,
    )


def deliver_digest(
    env: Mapping[str, str],
    message: str,
    *,
    card: dict[str, Any],
    card_sender=None,
) -> None:
    """Deliver the digest card via the shared infra2 reports Feishu app path (#1707)."""
    (card_sender or deliver_report_card)(env, card, fallback_text=message)


def _env_enabled(env: Mapping[str, str], name: str, *, default: str = "1") -> bool:
    return env.get(name, default).strip().lower() not in {"0", "false", "no"}


def run_digest_cli(
    env: Mapping[str, str] | None = None,
    argv: list[str] | None = None,
    *,
    runs_fetcher=None,
    ops_checks_fetcher=None,
    logs_fetcher=None,
    health_fetcher=None,
    stale_fetcher=None,
    deliverer=None,
    stability_collector=None,
    delivery_fetcher=None,
) -> int:
    """CLI runner for the weekly/daily watchdog digest."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--daily",
        action="store_true",
        help="Generate a 1-day daily digest instead of a 7-day weekly digest.",
    )
    parser.add_argument(
        "--monthly",
        action="store_true",
        help="Generate a 30-day monthly digest instead of a 7-day weekly digest.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Custom window in days (overrides --monthly, --daily and WATCHDOG_DIGEST_WINDOW_DAYS).",
    )
    args = parser.parse_args(argv if argv is not None else [])

    current_env = env or os.environ
    repository = (current_env.get("GITHUB_REPOSITORY") or DEFAULT_REPOSITORY).strip()
    token = current_env.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("GITHUB_TOKEN is required for weekly digest generation")
        return 1

    window_days = (
        args.days
        or (MONTHLY_WINDOW_DAYS if args.monthly else None)
        or (DAILY_WINDOW_DAYS if args.daily else None)
        or _as_int(current_env.get("WATCHDOG_DIGEST_WINDOW_DAYS"))
        or DIGEST_WINDOW_DAYS
    )
    active_runs_fetcher = runs_fetcher or fetch_recent_runs
    active_logs_fetcher = logs_fetcher or fetch_recent_run_logs
    active_health_fetcher = health_fetcher or fetch_estate_app_health
    active_stale_fetcher = stale_fetcher or fetch_stale_open_issues
    active_deliverer = deliverer or deliver_digest
    active_stability_collector = stability_collector or collect_weekly_stability_section

    now = datetime.now(UTC)
    runs = active_runs_fetcher(repository, token, now=now, window_days=window_days)
    summary = summarize_weekly_runs(runs, now=now, window_days=window_days)
    if ops_checks_fetcher is not None:
        ops_checks_runs = ops_checks_fetcher(
            repository, token, now=now, window_days=window_days
        )
    elif runs_fetcher is None and active_runs_fetcher is _ORIG_FETCH_RECENT_RUNS:
        ops_checks_runs = fetch_ops_checks_runs(
            repository, token, now=now, window_days=window_days
        )
    else:
        ops_checks_runs = runs
    summary["ops_checks_jobs"] = summarize_ops_checks_jobs(
        ops_checks_runs, now=now, window_days=window_days
    )
    if _env_enabled(current_env, "WATCHDOG_DIGEST_REVIEW_LOGS"):
        max_logs = (
            _as_int(current_env.get("WATCHDOG_DIGEST_LOG_LIMIT")) or DEFAULT_MAX_LOGS
        )
        logs = active_logs_fetcher(
            repository,
            token,
            recent_weekly_runs(runs, now=now, window_days=window_days),
            max_logs=max_logs,
        )
        summary["log_audit"] = summarize_watchdog_log_events(logs)
        summary["backup_checks"] = summarize_backup_checks(logs)
    if _env_enabled(current_env, "WATCHDOG_DIGEST_ESTATE_HEALTH"):
        domain = (current_env.get("INTERNAL_DOMAIN") or DEFAULT_INTERNAL_DOMAIN).strip()
        summary["estate_apps"] = active_health_fetcher(domain)
    if _env_enabled(current_env, "WATCHDOG_DIGEST_STALE_ISSUES"):
        stale_days = (
            _as_int(current_env.get("WATCHDOG_DIGEST_STALE_ISSUE_DAYS"))
            or STALE_ISSUE_DAYS
        )
        stale = active_stale_fetcher(repository, token, stale_days=stale_days, now=now)
        summary["stale_issues"] = summarize_stale_issues(stale)

    if delivery_fetcher is not None and _env_enabled(
        current_env, "WATCHDOG_DIGEST_DELIVERY"
    ):
        try:
            records = list(delivery_fetcher(now - timedelta(days=window_days)))
            summary["delivery"] = summarize_delivery(records)
            summary["delivery_newest"] = max(
                (str(record.get("finished_at") or "") for record in records),
                default="",
            )
        except Exception as exc:  # noqa: BLE001 - the digest still goes out without the section
            summary["delivery_error"] = type(exc).__name__

    opt = current_env.get("WATCHDOG_DIGEST_INCLUDE_STABILITY", "").strip().lower()
    should_include_stability = opt not in {"0", "false", "no"}

    stability_lines: list[str] | None = None
    if should_include_stability:
        stab_text, stab_lines = active_stability_collector(
            current_env, now=now, limit_days=window_days
        )
        stability_lines = stab_lines
        summary["stability_lines"] = stab_lines
        summary["stability_section"] = stab_text

    message = build_digest_message(summary, repository, stability_lines=stability_lines)
    card = build_digest_card(summary, repository, stability_lines=stability_lines)
    if current_env.get("WATCHDOG_DIGEST_DRY_RUN") == "1":
        print(message)
        return 0
    active_deliverer(current_env, message, card=card)
    print(message)
    return 0


def main(
    env: Mapping[str, str] | None = None,
    argv: list[str] | None = None,
    **kwargs: Any,
) -> int:
    """CLI entrypoint for weekly/daily watchdog digest."""
    return run_digest_cli(env, argv, **kwargs)


__all__ = [
    "DAILY_WINDOW_DAYS",
    "DEFAULT_INTERNAL_DOMAIN",
    "DEFAULT_MAX_LOGS",
    "DEFAULT_REPOSITORY",
    "DIGEST_WINDOW_DAYS",
    "GITHUB_TIMEOUT_S",
    "HEALTHY_STATUSES",
    "HEALTH_TIMEOUT_S",
    "JOURNEY_BOARD_URL",
    "LOG_TIMEOUT_S",
    "MAX_FAILED_RUN_URLS",
    "MAX_FAILURE_DOMAINS_SHOWN",
    "MAX_STALE_ISSUES_SHOWN",
    "MONTHLY_WINDOW_DAYS",
    "OPENPANEL_URL",
    "OPS_CHECKS_WORKFLOW_FILE",
    "REPORT_TITLE_PREFIX",
    "SIGNOZ_URL",
    "STALE_ISSUE_DAYS",
    "WATCHDOG_JOB_NAME",
    "WATCHDOG_RUNBOOK_URL",
    "WORKFLOW_FILE",
    "build_digest_card",
    "build_digest_message",
    "build_digest_text",
    "collect_weekly_stability_section",
    "deliver_digest",
    "fetch_estate_app_health",
    "fetch_ops_checks_runs",
    "fetch_recent_run_logs",
    "fetch_recent_runs",
    "fetch_run_jobs",
    "fetch_run_log",
    "fetch_stale_open_issues",
    "main",
    "recent_weekly_runs",
    "run_digest_cli",
    "run_includes_job",
    "summarize_ops_checks_jobs",
    "summarize_stale_issues",
    "summarize_watchdog_log_events",
    "summarize_weekly_runs",
]
