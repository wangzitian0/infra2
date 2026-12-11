"""Unit tests for out-of-band watchdog weekly digest."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from common.tests.conftest import load_repo_module

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "common" / "observability" / "digest.py"
WORKFLOW_PATH = ROOT / ".github/workflows/watchdog.yml"


def _load_module():
    return load_repo_module(MODULE_PATH, "watchdog_weekly_digest")


class _Response:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def test_summarize_weekly_runs_filters_old_runs() -> None:
    """Digest only counts runs in last 7 days."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    runs = [
        {
            "created_at": "2026-06-08T00:00:00Z",
            "conclusion": "success",
            "html_url": "https://example/success",
        },
        {
            "created_at": "2026-06-07T00:00:00Z",
            "conclusion": "failure",
            "html_url": "https://example/failure",
        },
        {
            "created_at": "2026-05-20T00:00:00Z",
            "conclusion": "failure",
            "html_url": "https://example/old",
        },
    ]
    summary = digest.summarize_weekly_runs(runs, now=now)
    assert summary["total_runs"] == 2
    assert summary["success_count"] == 1
    assert summary["failure_count"] == 1
    assert summary["success_rate_pct"] == 50.0
    assert summary["failed_run_urls"] == ["https://example/failure"]


def test_fetch_recent_runs_filters_ops_checks_to_watchdog_jobs_and_paginates(
    monkeypatch,
) -> None:
    """Digest only selects watchdog job runs from ops-checks pages."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    workflow_pages = {
        "1": [
            {
                "id": 1,
                "created_at": "2026-06-08T00:00:00Z",
                "conclusion": "success",
            },
            {
                "id": 2,
                "created_at": "2026-06-07T00:00:00Z",
                "conclusion": "success",
            },
        ],
        "2": [
            {
                "id": 3,
                "created_at": "2026-06-06T00:00:00Z",
                "conclusion": "failure",
            },
            {
                "id": 4,
                "created_at": "2026-05-20T00:00:00Z",
                "conclusion": "success",
            },
        ],
    }
    jobs_by_run = {
        "1": [
            {"name": "Run dynamic route canary", "conclusion": "success"},
            {"name": digest.WATCHDOG_JOB_NAME, "conclusion": "skipped"},
        ],
        "2": [{"name": digest.WATCHDOG_JOB_NAME, "conclusion": "success"}],
        "3": [{"name": digest.WATCHDOG_JOB_NAME, "conclusion": "failure"}],
    }
    requested_workflow_pages: list[str] = []
    requested_job_runs: list[str] = []

    def fake_urlopen(request, timeout):  # noqa: ANN001, ARG001
        parsed = urlparse(request.full_url)
        query = parse_qs(parsed.query)
        page = query.get("page", ["1"])[0]
        if parsed.path.endswith("/actions/workflows/watchdog.yml/runs"):
            requested_workflow_pages.append(page)
            return _Response({"workflow_runs": workflow_pages.get(page, [])})
        if "/actions/runs/" in parsed.path and parsed.path.endswith("/jobs"):
            run_id = parsed.path.split("/actions/runs/", 1)[1].split("/", 1)[0]
            requested_job_runs.append(run_id)
            return _Response({"jobs": jobs_by_run[run_id]})
        raise AssertionError(f"Unexpected URL: {request.full_url}")

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)

    runs = digest.fetch_recent_runs(
        "wangzitian0/infra2",
        "token",
        per_page=2,
        now=now,
    )

    assert [run["id"] for run in runs] == [2, 3]
    assert requested_workflow_pages == ["1", "2"]
    assert requested_job_runs == ["1", "2", "3"]


def test_fetch_recent_runs_skips_non_watchdog_schedule_slots_without_fetching_jobs(
    monkeypatch,
) -> None:
    """Digest skips non-watchdog cron slots before fetching /jobs."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    workflow_runs = [
        {
            "id": 101,
            "event": "schedule",
            "created_at": "2026-06-08T02:25:17Z",
            "conclusion": "success",
        },
        {
            "id": 102,
            "event": "schedule",
            "created_at": "2026-06-08T02:40:33Z",
            "conclusion": "success",
        },
        {
            "id": 103,
            "event": "schedule",
            "created_at": "2026-06-08T03:51:24Z",
            "conclusion": "success",
        },
        {
            "id": 104,
            "event": "workflow_dispatch",
            "created_at": "2026-06-08T14:10:00Z",
            "conclusion": "success",
        },
    ]
    jobs_by_run = {
        "101": [{"name": digest.WATCHDOG_JOB_NAME, "conclusion": "success"}],
        "104": [{"name": digest.WATCHDOG_JOB_NAME, "conclusion": "success"}],
    }
    requested_job_runs: list[str] = []

    def fake_urlopen(request, timeout):  # noqa: ANN001, ARG001
        parsed = urlparse(request.full_url)
        if parsed.path.endswith("/actions/workflows/watchdog.yml/runs"):
            return _Response({"workflow_runs": workflow_runs})
        if "/actions/runs/" in parsed.path and parsed.path.endswith("/jobs"):
            run_id = parsed.path.split("/actions/runs/", 1)[1].split("/", 1)[0]
            requested_job_runs.append(run_id)
            return _Response({"jobs": jobs_by_run[run_id]})
        raise AssertionError(f"Unexpected URL: {request.full_url}")

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)

    runs = digest.fetch_recent_runs(
        "wangzitian0/infra2",
        "token",
        per_page=100,
        now=now,
    )

    assert [run["id"] for run in runs] == [101, 104]
    assert requested_job_runs == ["101", "104"]


def test_fetch_stale_open_issues_filters_prs_and_recent_and_paginates(
    monkeypatch,
) -> None:
    """#508: only open issues (not PRs) older than the threshold are returned."""
    digest = _load_module()
    now = datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
    issue_pages = {
        "1": [
            # stale, oldest first (API called with sort=updated&direction=asc)
            {
                "number": 438,
                "title": "Weekly ops review",
                "html_url": "https://github.com/wangzitian0/infra2/issues/438",
                "updated_at": "2026-06-25T00:00:00Z",
            },
            {
                # a PR — the issues API returns these too; must be excluded
                "number": 500,
                "title": "Not actually an issue",
                "html_url": "https://github.com/wangzitian0/infra2/pull/500",
                "updated_at": "2026-06-26T00:00:00Z",
                "pull_request": {"url": "https://api.github.com/..."},
            },
        ],
        "2": [
            {
                "number": 402,
                "title": "Unify Cloudflare ledger + GitHub watchdog recall reporting",
                "html_url": "https://github.com/wangzitian0/infra2/issues/402",
                "updated_at": "2026-06-19T00:00:00Z",
            },
            {
                # fresh — reached the cutoff, must stop paginating after this page
                "number": 999,
                "title": "Fresh issue",
                "html_url": "https://github.com/wangzitian0/infra2/issues/999",
                "updated_at": "2026-07-16T00:00:00Z",
            },
        ],
        "3": [
            {
                "number": 1,
                "title": "Should never be fetched",
                "html_url": "https://github.com/wangzitian0/infra2/issues/1",
                "updated_at": "2026-01-01T00:00:00Z",
            },
        ],
    }
    requested_pages: list[str] = []

    def fake_urlopen(request, timeout):  # noqa: ANN001, ARG001
        parsed = urlparse(request.full_url)
        query = parse_qs(parsed.query)
        assert query.get("state") == ["open"]
        assert query.get("sort") == ["updated"]
        assert query.get("direction") == ["asc"]
        page = query.get("page", ["1"])[0]
        requested_pages.append(page)
        return _Response(issue_pages.get(page, []))

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)

    stale = digest.fetch_stale_open_issues(
        "wangzitian0/infra2", "token", stale_days=14, per_page=2, now=now
    )

    assert [issue["number"] for issue in stale] == [438, 402]
    assert requested_pages == [
        "1",
        "2",
    ]  # page 3 never fetched — stopped at the fresh issue


def test_summarize_stale_issues_shape() -> None:
    digest = _load_module()
    result = digest.summarize_stale_issues(
        [
            {
                "number": 438,
                "title": "  Weekly   ops review  ",
                "html_url": "https://github.com/wangzitian0/infra2/issues/438",
                "updated_at": "2026-06-25T00:00:00Z",
            }
        ]
    )
    assert result == [
        {
            "number": 438,
            "title": "Weekly ops review",
            "url": "https://github.com/wangzitian0/infra2/issues/438",
            "updated_at": "2026-06-25T00:00:00Z",
        }
    ]


def test_build_digest_message_includes_stale_issues_section() -> None:
    digest = _load_module()
    message = digest.build_digest_message(
        {
            "week_start_utc": "2026-07-10",
            "week_end_utc": "2026-07-17",
            "total_runs": 1,
            "success_count": 1,
            "failure_count": 0,
            "cancelled_count": 0,
            "other_count": 0,
            "success_rate_pct": 100.0,
            "stale_issues": [
                {
                    "number": 438,
                    "title": "Weekly ops review",
                    "url": "https://github.com/wangzitian0/infra2/issues/438",
                    "updated_at": "2026-06-25T00:00:00Z",
                }
            ],
        },
        repository="wangzitian0/infra2",
    )
    assert f"Stale open issues ({digest.STALE_ISSUE_DAYS}+ days untouched):" in message
    assert (
        "#438 Weekly ops review (https://github.com/wangzitian0/infra2/issues/438)"
        in message
    )


def test_build_digest_message_omits_stale_issues_section_when_empty() -> None:
    digest = _load_module()
    message = digest.build_digest_message(
        {
            "week_start_utc": "2026-07-10",
            "week_end_utc": "2026-07-17",
            "total_runs": 1,
            "success_count": 1,
            "failure_count": 0,
            "cancelled_count": 0,
            "other_count": 0,
            "success_rate_pct": 100.0,
            "stale_issues": [],
        },
        repository="wangzitian0/infra2",
    )
    assert "Stale open issues" not in message


def test_build_digest_message_contains_runbook_and_counts() -> None:
    """Digest message must include counts and actionable runbook."""
    digest = _load_module()
    message = digest.build_digest_message(
        {
            "week_start_utc": "2026-06-02",
            "week_end_utc": "2026-06-09",
            "total_runs": 7,
            "success_count": 6,
            "failure_count": 1,
            "cancelled_count": 0,
            "other_count": 0,
            "success_rate_pct": 85.71,
            "failed_run_urls": ["https://github.com/wangzitian0/infra2/actions/runs/1"],
            "log_audit": {
                "reviewed_run_count": 2,
                "structured_event_run_count": 2,
                "alertable_run_count": 1,
                "delivery_success_run_count": 1,
                "delivery_failure_run_count": 0,
                "fallback_issue_run_count": 0,
                "missing_alert_evidence_run_count": 0,
                "alert_recall_evidence_pct": 100.0,
                "failed_check_count": 2,
                "failure_domain_counts": {"alert-bridge": 1, "docker-runtime": 1},
                "log_fetch_error_count": 0,
            },
        },
        repository="wangzitian0/infra2",
    )
    assert "[WATCHDOG DIGEST]" in message
    assert "Runs: 7 | Success: 6 | Failure: 1" in message
    assert "Success rate: 85.71%" in message
    assert "Alert recall audit:" in message
    assert "Alertable runs: 1 | Delivery success: 1 | Delivery failure: 0" in message
    assert "Recall evidence: 100.0%" in message
    assert "Failure domains: alert-bridge=1, docker-runtime=1" in message
    assert "Runbook:" in message


def test_summarize_watchdog_log_events_counts_alert_recall_evidence() -> None:
    """Weekly digest reviews watchdog logs for alert recall evidence."""
    digest = _load_module()
    logs = {
        "run-1": "\n".join(
            [
                'prefix {"event":"watchdog.check","name":"infra2-alert-bridge","status":"fail","failure_domain":"alert-bridge"}',
                '{"event":"watchdog.delivery.success","status":"ok","failure_count":1}',
                '{"event":"watchdog.run.complete","status":"fail","failure_count":1}',
            ]
        ),
        "run-2": "\n".join(
            [
                '{"event":"watchdog.check","name":"infra2-docker","status":"fail","failure_domain":"docker-runtime"}',
                '{"event":"watchdog.delivery.failure","status":"fail","fallback_issue_url":"https://github/issues/1"}',
            ]
        ),
    }

    audit = digest.summarize_watchdog_log_events(logs)

    assert audit["reviewed_run_count"] == 2
    assert audit["structured_event_run_count"] == 2
    assert audit["alertable_run_count"] == 2
    assert audit["delivery_success_run_count"] == 1
    assert audit["delivery_failure_run_count"] == 1
    assert audit["fallback_issue_run_count"] == 1
    assert audit["missing_alert_evidence_run_count"] == 0
    assert audit["alert_recall_evidence_pct"] == 100.0
    assert audit["failed_check_count"] == 2
    assert audit["failure_domain_counts"] == {
        "alert-bridge": 1,
        "docker-runtime": 1,
    }


def test_summarize_watchdog_log_events_flags_missing_alert_evidence() -> None:
    """A failed run without delivery/fallback evidence is a recall gap."""
    digest = _load_module()

    audit = digest.summarize_watchdog_log_events(
        {
            "run-1": '{"event":"watchdog.check","status":"fail","failure_domain":"host-reachability"}',
        }
    )

    assert audit["alertable_run_count"] == 1
    assert audit["missing_alert_evidence_run_count"] == 1
    assert audit["alert_recall_evidence_pct"] == 0.0


def test_report_only_failures_are_not_unrecalled_alerts() -> None:
    """#908: a report-routed failure never pages, so no delivery is owed for it.

    A paged failure in the same log still is: the run stays alertable.
    """
    digest = _load_module()
    report_only = (
        '{"event":"watchdog.check","name":"infra2-ssh","status":"fail",'
        '"route":"report","failure_domain":"host-reachability"}'
    )
    paged = (
        '{"event":"watchdog.check","name":"cloudflare-worker-status",'
        '"status":"fail","route":"page","failure_domain":"cloudflare-worker-health"}'
    )

    audit = digest.summarize_watchdog_log_events(
        {"run-1": report_only, "run-2": f"{report_only}\n{paged}"}
    )

    assert audit["alertable_run_count"] == 1
    assert audit["missing_alert_evidence_run_count"] == 1
    assert audit["failed_check_count"] == 3


def test_weekly_digest_workflow_schedule_and_dispatch_contract() -> None:
    """Weekly digest workflow keeps fixed weekly schedule + manual dry-run."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))

    assert {"cron": "0 1 * * 1"} in workflow["on"]["schedule"]
    assert "workflow_dispatch" in workflow["on"]
    assert (
        "watchdog-weekly-digest"
        in workflow["on"]["workflow_dispatch"]["inputs"]["task"]["options"]
    )
    assert "dry_run" in workflow["on"]["workflow_dispatch"]["inputs"]


def test_build_digest_card_and_estate_app_health(monkeypatch) -> None:
    """#1307: digest card renders interactive KPI fields, estate app parity, and action links."""
    digest = _load_module()

    def fake_urlopen(request, timeout=5.0):
        url = request.full_url
        if "report-staging.zitian.party/api/health" in url:
            return _Response({"status": "healthy", "version": "0.2.8"})
        if "report.zitian.party/api/health" in url:
            return _Response({"status": "healthy", "version": "0.2.7"})
        if "truealpha.club/api/health" in url:
            return _Response({"status": "ok", "git_sha": "0.1.3"})
        raise AssertionError(f"Unexpected health URL: {url}")

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)
    apps = digest.fetch_estate_app_health("zitian.party")
    assert len(apps) == 2
    assert apps[0]["app"] == "finance_report"
    assert apps[0]["production"]["url"] == "https://report.zitian.party/api/health"
    assert apps[0]["staging"]["url"] == "https://report-staging.zitian.party/api/health"
    assert apps[0]["parity"] == "ahead_or_drift"
    assert apps[1]["app"] == "truealpha"
    assert apps[1]["production"]["url"] == "https://truealpha.club/api/health"
    assert (
        apps[1]["staging"]["url"]
        == "https://truealpha-staging.truealpha.club/api/health"
    )
    assert apps[1]["parity"] == "in_sync"

    summary = {
        "week_start_utc": "2026-10-13",
        "week_end_utc": "2026-10-20",
        "window_days": 7,
        "total_runs": 42,
        "success_count": 42,
        "failure_count": 0,
        "cancelled_count": 0,
        "other_count": 0,
        "success_rate_pct": 100.0,
        "estate_apps": apps,
        "log_audit": {
            "reviewed_run_count": 25,
            "structured_event_run_count": 25,
            "alertable_run_count": 0,
            "delivery_success_run_count": 0,
            "delivery_failure_run_count": 0,
            "fallback_issue_run_count": 0,
            "missing_alert_evidence_run_count": 0,
            "alert_recall_evidence_pct": 100.0,
            "failed_check_count": 0,
            "failure_domain_counts": {},
            "log_fetch_error_count": 0,
        },
        "stale_issues": [],
    }
    card = digest.build_digest_card(summary, "wangzitian0/infra2")
    assert card["header"]["template"] == "green"
    text_blob = json.dumps(card, ensure_ascii=False)
    assert "finance_report" in text_blob
    assert "0.2.8" in text_blob
    assert "Core Journey 看板" in text_blob
    assert "OpenPanel 漏斗" in text_blob
    assert "https://openpanel.zitian.party" in text_blob
    msg = digest.build_digest_message(summary, "wangzitian0/infra2")
    assert "Estate app release parity:" in msg
    assert "finance_report: prod=0.2.7 (healthy) | staging=0.2.8 (healthy)" in msg

    # Degraded digest card with failed runs,stale issues, and delivery
    degraded_summary = {
        **summary,
        "window_days": 1,
        "failure_count": 2,
        "failed_run_urls": ["https://github.com/wangzitian0/infra2/actions/runs/99"],
        "stale_issues": [
            {
                "number": idx,
                "title": f"Issue {idx}",
                "url": f"https://github.com/wangzitian0/infra2/issues/{idx}",
            }
            for idx in range(1, 11)
        ],
    }
    deg_card = digest.build_digest_card(degraded_summary, "wangzitian0/infra2")
    assert deg_card["header"]["template"] == "orange"
    assert "daily summary" in deg_card["header"]["title"]["content"]
    deg_blob = json.dumps(deg_card, ensure_ascii=False)
    assert "…and 2 more" in deg_blob
    assert "Issue 9" not in deg_blob

    sent: list[tuple[str, object]] = []
    monkeypatch.setattr(
        digest,
        "deliver_report_card",
        lambda env, c, **kw: sent.append(("card", c)),
    )
    digest.deliver_digest({}, msg, card=card)
    assert sent[-1][0] == "card"

    monkeypatch.setattr(digest, "fetch_recent_runs", lambda *a, **kw: [])
    monkeypatch.setattr(digest, "fetch_recent_run_logs", lambda *a, **kw: {})
    monkeypatch.setattr(digest, "fetch_estate_app_health", lambda *a, **kw: [])
    monkeypatch.setattr(digest, "fetch_stale_open_issues", lambda *a, **kw: [])
    rc = digest.main(
        {
            "GITHUB_TOKEN": "tok",
            "WATCHDOG_DIGEST_DRY_RUN": "1",
            "WATCHDOG_DIGEST_INCLUDE_STABILITY": "0",
        },
        argv=["--daily"],
    )
    assert rc == 0

    from common.observability_dashboards import load_openpanel_analytics

    analytics = load_openpanel_analytics()
    assert [f.get("preset") for f in analytics["funnels"]] == [
        "activation",
        "core-funnel",
    ]


def test_fetch_estate_app_health_requires_healthy_status_for_in_sync(
    monkeypatch,
) -> None:
    """Matching version strings on degraded endpoints must not report parity=in_sync."""
    digest = _load_module()

    monkeypatch.setattr(
        digest,
        "urlopen",
        lambda request, timeout=5.0: _Response(
            {"status": "degraded", "version": "0.2.8"}
        ),
    )
    apps = digest.fetch_estate_app_health("zitian.party")
    assert all(entry["parity"] == "unknown" for entry in apps)


def test_run_digest_cli_integrates_weekly_stability_into_unified_card(
    monkeypatch,
) -> None:
    """Verify run_digest_cli unifies 7-day stability into single weekly card."""
    digest = _load_module()

    monkeypatch.setattr(digest, "fetch_recent_runs", lambda *a, **kw: [])
    monkeypatch.setattr(digest, "fetch_recent_run_logs", lambda *a, **kw: {})
    monkeypatch.setattr(digest, "fetch_estate_app_health", lambda *a, **kw: [])
    monkeypatch.setattr(digest, "fetch_stale_open_issues", lambda *a, **kw: [])

    delivered_cards: list[dict] = []
    delivered_texts: list[str] = []

    def fake_deliver(env: dict, text: str, *, card=None) -> None:
        delivered_texts.append(text)
        if card is not None:
            delivered_cards.append(card)

    fake_stability_lines = [
        "Production availability: 100.0% · Signals at 100%: 24/24 · Cloudflare outages: 0",
        "staging (reported, never paged): 100.0% · 24/24 signals at 100%",
    ]

    def fake_collector(env: dict, *, now=None, limit_days=7):
        return "\n".join(fake_stability_lines), fake_stability_lines

    # 1. Fail-closed: when WATCHDOG_DIGEST_INCLUDE_STABILITY is unset and SSH host is missing, fails closed
    with pytest.raises(
        RuntimeError, match="INFRA2_WATCHDOG_SSH_HOST / _USER / _KEY_PATH"
    ):
        digest.run_digest_cli(
            {"GITHUB_TOKEN": "tok"},
            deliverer=fake_deliver,
        )

    # 2. When WATCHDOG_DIGEST_INCLUDE_STABILITY="0" is explicitly set, stability is omitted and run succeeds
    rc = digest.run_digest_cli(
        {
            "GITHUB_TOKEN": "tok",
            "WATCHDOG_DIGEST_INCLUDE_STABILITY": "0",
        },
        deliverer=fake_deliver,
    )
    assert rc == 0
    assert "Availability (ledger ∩ /outages):" not in delivered_texts[-1]
    assert "📈 可用率账本与公网中断对账" not in json.dumps(
        delivered_cards[-1], ensure_ascii=False
    )

    # 3. Default with collector provided: collector runs and unifies card
    rc = digest.run_digest_cli(
        {"GITHUB_TOKEN": "tok"},
        deliverer=fake_deliver,
        stability_collector=fake_collector,
    )
    assert rc == 0
    last_text = delivered_texts[-1]
    last_card = delivered_cards[-1]
    assert "Availability (ledger ∩ /outages):" in last_text
    assert (
        "- Production availability: 100.0% · Signals at 100%: 24/24 · Cloudflare outages: 0"
        in last_text
    )
    card_blob = json.dumps(last_card, ensure_ascii=False)
    assert "📈 可用率账本与公网中断对账（7d）" in card_blob
    assert "Production availability: 100.0%" in card_blob

    # 4. Dynamic window_days in card header (--daily -> 1d)
    rc = digest.run_digest_cli(
        {"GITHUB_TOKEN": "tok"},
        argv=["--daily"],
        deliverer=fake_deliver,
        stability_collector=fake_collector,
    )
    assert rc == 0
    card_blob = json.dumps(delivered_cards[-1], ensure_ascii=False)
    assert "📈 可用率账本与公网中断对账（1d）" in card_blob

    # 5. Disabling stability with WATCHDOG_DIGEST_INCLUDE_STABILITY=0
    rc = digest.run_digest_cli(
        {
            "GITHUB_TOKEN": "tok",
            "WATCHDOG_DIGEST_INCLUDE_STABILITY": "0",
        },
        deliverer=fake_deliver,
        stability_collector=fake_collector,
    )
    assert rc == 0
    assert "Availability (ledger ∩ /outages):" not in delivered_texts[-1]

    # 6. Fail-closed: collector error propagates as RuntimeError
    def broken_collector(env: dict, *, now=None, limit_days=7):
        raise RuntimeError("production ledger read failed over SSH")

    with pytest.raises(RuntimeError, match="production ledger read failed over SSH"):
        digest.run_digest_cli(
            {"GITHUB_TOKEN": "tok"},
            deliverer=fake_deliver,
            stability_collector=broken_collector,
        )


def test_monthly_digest_workflow_contract() -> None:
    """Verify ops-checks workflow declares monthly schedule and passes monthly argument to digest."""
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(text)

    assert {"cron": "0 2 1 * *"} in workflow["on"]["schedule"]

    digest_job = workflow["jobs"]["digest"]
    assert "0 2 1 * *" in str(digest_job.get("if", ""))
    steps = digest_job.get("steps", [])
    build_step = next(s for s in steps if s.get("name") == "Build and send digest")
    assert "--monthly" in build_step.get("run", "")
    assert "# signal: monthly-ops-summary" in text


def test_monthly_digest_message_and_card_labels() -> None:
    """Verify build functions generate monthly title and section header when window is monthly."""
    digest = _load_module()

    summary = {
        "window_days": digest.MONTHLY_WINDOW_DAYS,
        "week_start_utc": "2026-09-01",
        "week_end_utc": "2026-10-01",
        "total_runs": 30,
        "success_count": 30,
        "failure_count": 0,
        "cancelled_count": 0,
        "timed_out_count": 0,
        "other_count": 0,
        "success_rate_pct": 100.0,
        "failure_rate_pct": 0.0,
        "failed_run_urls": [],
    }

    message = digest.build_digest_message(
        summary,
        "wangzitian0/infra2",
        stability_lines=["Production availability: 100.0%"],
    )
    assert "[WATCHDOG DIGEST] Infra2 out-of-band monthly summary" in message

    card = digest.build_digest_card(
        summary,
        "wangzitian0/infra2",
        stability_lines=["Production availability: 100.0%"],
    )
    card_json = json.dumps(card, ensure_ascii=False)
    assert "[WATCHDOG DIGEST] Infra2 out-of-band monthly summary" in card_json
    assert "📈 月度运行质量汇总（30d）" in card_json


def test_run_digest_cli_monthly_argument(monkeypatch) -> None:
    """Verify run_digest_cli uses thirty-day window when monthly flag is active."""
    digest = _load_module()

    captured_windows: list[int] = []

    def fake_runs(repo, token, *, now=None, window_days=7):
        captured_windows.append(window_days)
        return []

    monkeypatch.setattr(digest, "fetch_recent_runs", fake_runs)
    monkeypatch.setattr(digest, "fetch_recent_run_logs", lambda *a, **kw: {})
    monkeypatch.setattr(digest, "fetch_estate_app_health", lambda *a, **kw: [])
    monkeypatch.setattr(digest, "fetch_stale_open_issues", lambda *a, **kw: [])

    delivered_texts: list[str] = []
    delivered_cards: list[dict] = []

    def fake_deliver(env: dict, text: str, *, card=None) -> None:
        delivered_texts.append(text)
        if card is not None:
            delivered_cards.append(card)

    fake_stability_lines = [
        "Production availability: 100.0% · Signals at 100%: 24/24 · Cloudflare outages: 0",
    ]

    def fake_collector(env: dict, *, now=None, limit_days=7):
        return "\n".join(fake_stability_lines), fake_stability_lines

    rc = digest.run_digest_cli(
        {"GITHUB_TOKEN": "tok"},
        argv=["--monthly"],
        deliverer=fake_deliver,
        stability_collector=fake_collector,
    )
    assert rc == 0
    assert captured_windows == [30]
    assert "Infra2 out-of-band monthly summary" in delivered_texts[-1]
    card_blob = json.dumps(delivered_cards[-1], ensure_ascii=False)
    assert "📈 月度运行质量汇总（30d）" in card_blob


def test_fetch_recent_runs_skips_push_and_pr_events_without_fetching_jobs(
    monkeypatch,
) -> None:
    """Verify push and pull_request workflow runs do not trigger job API calls."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    workflow_runs = [
        {
            "id": 10,
            "event": "push",
            "created_at": "2026-06-08T01:00:00Z",
            "conclusion": "success",
        },
        {
            "id": 11,
            "event": "pull_request",
            "created_at": "2026-06-08T00:30:00Z",
            "conclusion": "success",
        },
        {
            "id": 12,
            "event": "schedule",
            "created_at": "2026-06-08T00:00:00Z",
            "conclusion": "success",
        },
    ]
    requested_job_runs: list[str] = []

    def fake_urlopen(request, timeout):  # noqa: ANN001, ARG001
        parsed = urlparse(request.full_url)
        if parsed.path.endswith("/actions/workflows/watchdog.yml/runs"):
            return _Response({"workflow_runs": workflow_runs})
        if "/actions/runs/" in parsed.path and parsed.path.endswith("/jobs"):
            run_id = parsed.path.split("/actions/runs/", 1)[1].split("/", 1)[0]
            requested_job_runs.append(run_id)
            return _Response(
                {"jobs": [{"name": digest.WATCHDOG_JOB_NAME, "conclusion": "success"}]}
            )
        raise AssertionError(f"Unexpected URL: {request.full_url}")

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)
    runs = digest.fetch_recent_runs(
        "wangzitian0/infra2",
        "token",
        per_page=10,
        now=now,
    )
    assert [run["id"] for run in runs] == [12]
    assert requested_job_runs == ["12"]  # one jobs call per candidate run
    assert runs[0]["jobs"] and runs[0]["jobs"][0]["name"] == digest.WATCHDOG_JOB_NAME


def test_summarize_ops_checks_jobs_and_render_in_message_and_card() -> None:
    """Verify summarize_ops_checks_jobs aggregates scheduled runs and renders in text/card."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    runs = [
        {
            "job_name": "Check infra2 host and alert bridge",
            "created_at": "2026-06-08T02:20:00Z",
            "conclusion": "success",
        },
        {
            "job_name": "Facet & config-hash reconcile",
            "created_at": "2026-06-08T03:50:00Z",
            "conclusion": "failure",
        },
        {
            "job_name": "Facet & config-hash reconcile",
            "created_at": "2026-05-01T03:50:00Z",
            "conclusion": "failure",
        },
    ]
    ops_jobs = digest.summarize_ops_checks_jobs(runs, now=now)
    assert ops_jobs == {
        "Check infra2 host and alert bridge": {
            "total": 1,
            "success": 1,
            "failure": 0,
            "other": 0,
        },
        "Facet & config-hash reconcile": {
            "total": 1,
            "success": 0,
            "failure": 1,
            "other": 0,
        },
    }


def test_run_digest_cli_renders_ops_checks_jobs_section() -> None:
    """#1433: the real entry point wires the ops-checks job summary into text and card."""
    digest = _load_module()
    created = (datetime.now(UTC) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = [
        {
            "id": 1,
            "name": "Ops Checks",
            "created_at": created,
            "conclusion": "success",
            "jobs": [
                {"name": "watchdog", "conclusion": "success"},
                {"name": "preview-leak-check", "conclusion": "success"},
                {"name": "digest", "conclusion": "skipped"},
            ],
        },
        {
            "id": 2,
            "name": "Ops Checks",
            "created_at": created,
            "conclusion": "failure",
            "jobs": [
                {"name": "watchdog", "conclusion": "success"},
                {"name": "preview-leak-check", "conclusion": "failure"},
            ],
        },
    ]
    texts: list[str] = []
    cards: list[dict] = []

    def deliver(env, text, *, card=None) -> None:
        texts.append(text)
        cards.append(card)

    rc = digest.run_digest_cli(
        {
            "GITHUB_TOKEN": "tok",
            "WATCHDOG_DIGEST_REVIEW_LOGS": "0",
            "WATCHDOG_DIGEST_ESTATE_HEALTH": "0",
            "WATCHDOG_DIGEST_STALE_ISSUES": "0",
            "WATCHDOG_DIGEST_INCLUDE_STABILITY": "0",
        },
        argv=[],
        runs_fetcher=lambda *a, **kw: runs,
        deliverer=deliver,
    )
    assert rc == 0
    assert "Ops-checks scheduled jobs:" in texts[-1]
    assert "- watchdog: 2/2 ok (fail=0)" in texts[-1]
    assert "- preview-leak-check: 1/2 ok (fail=1)" in texts[-1]
    assert "Ops Checks:" not in texts[-1]
    assert "digest:" not in texts[-1]  # a skipped job did not run
    card_blob = json.dumps(cards[-1], ensure_ascii=False)
    assert "**🧭 Ops-Checks 巡检作业全貌 (Scheduled Jobs)**" in card_blob
    assert "preview-leak-check" in card_blob


def test_fetch_ops_checks_runs_queries_ops_checks_workflow_without_watchdog_filter(
    monkeypatch,
) -> None:
    """run_digest_cli / fetch_ops_checks_runs query ops-checks.yml rather than watchdog.yml."""
    digest = _load_module()
    now = datetime(2026, 6, 9, 0, 0, tzinfo=UTC)
    created = "2026-06-08T05:47:00Z"
    requested_urls: list[str] = []

    def fake_urlopen(request, timeout=0):
        url = request.full_url
        requested_urls.append(url)
        if "/actions/workflows/ops-checks.yml/runs" in url:
            return _Response(
                {
                    "workflow_runs": [
                        {
                            "id": 501,
                            "name": "Ops Checks",
                            "event": "schedule",
                            "created_at": created,
                            "conclusion": "success",
                        }
                    ]
                }
            )
        if "/actions/runs/501/jobs" in url:
            return _Response(
                {
                    "jobs": [
                        {
                            "name": "Detect leaked Dokploy previews",
                            "conclusion": "success",
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected url: {url}")

    runs = digest.fetch_ops_checks_runs("o/r", "tok", now=now, opener=fake_urlopen)
    assert len(runs) == 1
    assert runs[0]["jobs"] == [
        {"name": "Detect leaked Dokploy previews", "conclusion": "success"}
    ]
    assert any("/actions/workflows/ops-checks.yml/runs" in u for u in requested_urls)

    recent_created = (datetime.now(UTC) - timedelta(hours=6)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    recent_runs = [{**runs[0], "created_at": recent_created}]
    texts: list[str] = []
    rc = digest.run_digest_cli(
        {
            "GITHUB_TOKEN": "tok",
            "WATCHDOG_DIGEST_REVIEW_LOGS": "0",
            "WATCHDOG_DIGEST_ESTATE_HEALTH": "0",
            "WATCHDOG_DIGEST_STALE_ISSUES": "0",
            "WATCHDOG_DIGEST_INCLUDE_STABILITY": "0",
        },
        argv=[],
        runs_fetcher=lambda *a, **kw: [],
        ops_checks_fetcher=lambda *a, **kw: recent_runs,
        deliverer=lambda env, text, *, card=None: texts.append(text),
    )
    assert rc == 0
    assert "- Detect leaked Dokploy previews: 1/1 ok (fail=0)" in texts[-1]


def test_dry_run_watchdog_logs_are_not_alerts_without_delivery() -> None:
    """#1433: a manual dry run (dry_run=true) is not an alert missing delivery evidence."""
    digest = _load_module()
    dry = "\n".join(
        [
            '{"event":"watchdog.check","name":"x","status":"fail","failure_domain":"d"}',
            '{"event":"watchdog.run.complete","status":"fail","failure_count":1,"dry_run":true}',
        ]
    )
    real = "\n".join(
        [
            '{"event":"watchdog.check","name":"x","status":"fail","failure_domain":"d"}',
            '{"event":"watchdog.delivery.success","status":"ok","failure_count":1}',
            '{"event":"watchdog.run.complete","status":"fail","failure_count":1,"dry_run":false}',
        ]
    )
    audit = digest.summarize_watchdog_log_events({"dry": dry, "real": real})
    assert audit["dry_run_excluded_run_count"] == 1
    assert audit["alertable_run_count"] == 1
    assert audit["missing_alert_evidence_run_count"] == 0
    assert audit["alert_recall_evidence_pct"] == 100.0
    only_dry = digest.summarize_watchdog_log_events({"dry": dry})
    assert only_dry["alertable_run_count"] == 0
    assert only_dry["dry_run_excluded_run_count"] == 1
    summary = {
        **digest.summarize_weekly_runs([], now=datetime.now(UTC)),
        "log_audit": audit,
    }
    assert "Dry runs excluded: 1" in digest.build_digest_message(summary, "o/r")
    assert "试运行已排除 **1**" in json.dumps(
        digest.build_digest_card(summary, "o/r"), ensure_ascii=False
    )


def test_backup_checks_count_ok_and_fail_per_check_name() -> None:
    """The weekly digest counts each backup check by name (#1699)."""
    digest = _load_module()
    logs = {
        "run-1": '{"event":"watchdog.check","name":"infra2-backup-production","status":"ok"}\n'
        '{"event":"watchdog.check","name":"infra2-backup-staging","status":"fail"}',
        "run-2": '{"event":"watchdog.check","name":"infra2-backup-production","status":"fail"}\n'
        '{"event":"watchdog.check","name":"infra2-restore-rehearsal","status":"ok"}\n'
        '{"event":"watchdog.check","name":"infra2-docker","status":"fail"}',
    }

    assert digest.summarize_backup_checks(logs) == {
        "infra2-backup-production": {"ok": 1, "fail": 1},
        "infra2-backup-staging": {"ok": 0, "fail": 1},
        "infra2-restore-rehearsal": {"ok": 1, "fail": 0},
    }


def test_backup_checks_from_a_dry_run_are_not_counted() -> None:
    digest = _load_module()
    logs = {
        "dry": '{"event":"watchdog.run.start","dry_run":true}\n'
        '{"event":"watchdog.check","name":"infra2-backup-production","status":"fail"}',
    }

    assert digest.summarize_backup_checks(logs)["infra2-backup-production"] == {
        "ok": 0,
        "fail": 0,
    }


def _summary_with_backup_checks(backup_checks: dict) -> dict:
    return {
        "week_start_utc": "2026-07-10",
        "week_end_utc": "2026-07-17",
        "total_runs": 1,
        "success_count": 1,
        "failure_count": 0,
        "cancelled_count": 0,
        "other_count": 0,
        "success_rate_pct": 100.0,
        "backup_checks": backup_checks,
    }


def test_build_digest_message_says_none_observed_when_no_backup_event_exists() -> None:
    """A window without backup events says so. It never shows an empty success (#1699)."""
    digest = _load_module()
    message = digest.build_digest_message(
        _summary_with_backup_checks(digest.summarize_backup_checks({})),
        repository="wangzitian0/infra2",
    )

    assert "Backup checks:" in message
    assert "none observed in the reviewed logs" in message
    assert "infra2-backup-production: ok 0 | fail 0" in message


def test_build_digest_message_shows_backup_counts_when_events_exist() -> None:
    digest = _load_module()
    message = digest.build_digest_message(
        _summary_with_backup_checks(
            {
                "infra2-backup-production": {"ok": 3, "fail": 1},
                "infra2-backup-staging": {"ok": 4, "fail": 0},
                "infra2-restore-rehearsal": {"ok": 1, "fail": 0},
            }
        ),
        repository="wangzitian0/infra2",
    )

    assert "infra2-backup-production: ok 3 | fail 1" in message
    assert "infra2-backup-staging: ok 4 | fail 0" in message
    assert "none observed" not in message


def test_build_digest_card_says_none_observed_when_no_backup_event_exists() -> None:
    import json

    digest = _load_module()
    card = digest.build_digest_card(
        _summary_with_backup_checks(digest.summarize_backup_checks({})),
        repository="wangzitian0/infra2",
    )

    assert "⚪ none observed" in json.dumps(card, ensure_ascii=False)


def test_build_digest_card_marks_a_check_without_events_as_empty_not_green() -> None:
    """A check with no event shows ⚪. A green icon would hide an empty window (#1699)."""
    import json

    digest = _load_module()
    card = digest.build_digest_card(
        _summary_with_backup_checks(
            {
                "infra2-backup-production": {"ok": 3, "fail": 1},
                "infra2-backup-staging": {"ok": 4, "fail": 0},
                "infra2-restore-rehearsal": {"ok": 0, "fail": 0},
            }
        ),
        repository="wangzitian0/infra2",
    )
    text = json.dumps(card, ensure_ascii=False)

    assert "🔴 生产备份 ok 3/fail 1" in text
    assert "🟢 预发备份 ok 4/fail 0" in text
    assert "⚪ 恢复演练 ok 0/fail 0" in text
    assert "🟢 恢复演练" not in text


def test_fetch_estate_app_health_derives_specs_from_apps_yaml(monkeypatch) -> None:
    from types import SimpleNamespace
    import common.core.registry as reg
    import common.deploy.instance_names as inames

    digest = _load_module()
    fake_rows = (
        SimpleNamespace(id="finance_report", label="report", release_line=None),
        SimpleNamespace(id="new_app", label="newapp", release_line=None),
        SimpleNamespace(id="staging_only", label="stg", release_line=None),
        SimpleNamespace(id="todo_v4_15", label="todo-v4-15", release_line="v4.15"),
    )
    monkeypatch.setattr(inames, "load_app_rows", lambda: fake_rows)
    monkeypatch.setattr(
        reg,
        "service_attrs",
        lambda: {
            "finance_report/app": SimpleNamespace(not_yet_in_production=False),
            "new_app/app": SimpleNamespace(not_yet_in_production=False),
            "staging_only/app": SimpleNamespace(not_yet_in_production=True),
        },
    )
    monkeypatch.setattr(digest, "domain_for_service", lambda _sid: None)

    seen_urls: list[str] = []

    def fake_urlopen(request, timeout=5.0):  # noqa: ARG001
        seen_urls.append(request.full_url)
        return _Response({"status": "healthy", "version": "1.0.0"})

    monkeypatch.setattr(digest, "urlopen", fake_urlopen)
    apps = digest.fetch_estate_app_health("zitian.party")
    assert [a["app"] for a in apps] == ["finance_report", "new_app"]
    assert "https://newapp.zitian.party/api/health" in seen_urls
    assert "https://newapp-staging.zitian.party/api/health" in seen_urls
