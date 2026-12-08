"""Tests for common/deploy/compose_id_drift.py (#524, #2245).

A fake Dokploy client answers ``list_projects``, so no test reads the live Dokploy.
"""

from __future__ import annotations

import pytest

from common.deploy import compose_id_drift as drift
from common.deploy.env_config import ComposeTarget, app_compose_targets
from common.tests.fakes import FakeDokployProjects

STAGING = ("finance_report", "staging")


def _target(
    *,
    service="finance_report/app",
    env="staging",
    project_name="finance_report",
    compose_name="app",
    dokploy_env_name="staging",
) -> ComposeTarget:
    return ComposeTarget(
        service=service,
        env=env,
        project_name=project_name,
        compose_name=compose_name,
        dokploy_env_name=dokploy_env_name,
    )


class RaisingClient:
    def list_projects(self):
        raise RuntimeError("Dokploy API request failed: 500")


def test_one_compose_with_the_names_passes_silently():
    # Only one compose has the project, the environment and the name of the target.
    client = FakeDokployProjects(
        {
            STAGING: [("postgres", "other-name-id"), ("app", "live-id")],
            ("finance_report", "production"): [("app", "other-environment-id")],
            ("truealpha", "staging"): [("app", "other-project-id")],
        }
    )
    row = drift.check_target(client, _target())
    assert row.verdict == "ok"
    assert row.live_compose_id == "live-id"

    rows = [row]
    assert drift.blockers(rows) == []
    report = drift.format_report(rows)
    assert "🔴" not in report  # no DRIFT/MISSING row line was emitted
    assert "each App service has one Dokploy compose with its names" in report


def test_two_composes_with_one_name_are_drift_and_the_note_gives_each_id():
    client = FakeDokployProjects({STAGING: [("app", "first-id"), ("app", "second-id")]})
    row = drift.check_target(client, _target())
    assert row.verdict == "DRIFT"
    assert row.live_compose_id is None  # the check selects none of the two
    # The note gives the names and each id, so an operator can remove one compose.
    assert "finance_report/staging/app" in row.note
    assert "first-id" in row.note
    assert "second-id" in row.note

    rows = [row]
    assert drift.blockers(rows) == [row]
    report = drift.format_report(rows)
    assert "DRIFT" in report
    assert "finance_report/app" in report
    assert "first-id" in report
    assert "second-id" in report


def test_missing_compose_fails_with_a_clear_message():
    target = _target(service="truealpha/app", project_name="truealpha")
    client = FakeDokployProjects(
        {
            ("truealpha", "staging"): [("postgres", "other-name-id")],
            ("truealpha", "production"): [("app", "other-environment-id")],
        }
    )
    row = drift.check_target(client, target)
    assert row.verdict == "missing"
    assert row.live_compose_id is None
    assert "truealpha/staging/app" in row.note
    assert drift.blockers([row]) == [row]


def test_lookup_error_is_reported_as_error_not_drift():
    row = drift.check_target(RaisingClient(), _target())
    assert row.verdict == "error"
    assert "live lookup failed" in row.note
    assert drift.blockers([row]) == [row]
    # A bare lookup error is a CI-visible blocker (retried tomorrow) but is NOT
    # confirmed drift — it must never page Feishu on its own (#425/#475: don't alert
    # on a transient blip you can't distinguish from a real failure).
    assert drift.confirmed_drift([row]) == []


def test_confirmed_drift_includes_only_drift_and_missing():
    ok_row = drift.check_target(
        FakeDokployProjects({STAGING: [("app", "live-id")]}), _target()
    )
    drift_row = drift.check_target(
        FakeDokployProjects({STAGING: [("app", "first-id"), ("app", "second-id")]}),
        _target(),
    )
    missing_row = drift.check_target(FakeDokployProjects({STAGING: []}), _target())
    error_row = drift.check_target(RaisingClient(), _target())
    assert [r.verdict for r in (ok_row, drift_row, missing_row, error_row)] == [
        "ok",
        "DRIFT",
        "missing",
        "error",
    ]

    result = drift.confirmed_drift([ok_row, drift_row, missing_row, error_row])
    assert result == [drift_row, missing_row]


def test_scan_checks_each_target_of_app_compose_targets():
    # scan() must not skip the compose of an App service: each target gets its own id.
    targets = app_compose_targets()
    assert targets
    client = FakeDokployProjects(
        {
            (t.project_name, t.dokploy_env_name): [
                (t.compose_name, f"id-of-{t.service}-{t.env}")
            ]
            for t in targets
        }
    )
    rows = drift.scan(client)
    assert [r.target for r in rows] == list(targets)
    assert [r.verdict for r in rows] == ["ok"] * len(targets)
    assert [r.live_compose_id for r in rows] == [
        f"id-of-{t.service}-{t.env}" for t in targets
    ]


def test_resolve_compose_id_reads_the_id_by_the_names_of_the_app_service():
    client = FakeDokployProjects(
        {
            STAGING: [("postgres", "other-name-id"), ("app", "staging-id")],
            ("finance_report", "production"): [("app", "production-id")],
            ("truealpha", "staging"): [("app", "other-project-id")],
        }
    )
    assert drift.resolve_compose_id(client, "finance_report/app", "staging") == (
        "staging-id"
    )
    assert drift.resolve_compose_id(client, "finance_report/app", "prod") == (
        "production-id"
    )


def test_an_environment_with_a_blank_or_invalid_name_is_no_target():
    # A blank name must not count as production, and an invalid name must not stop the lookup.
    client = FakeDokployProjects(
        {
            ("finance_report", ""): [("app", "blank-name-id")],
            ("finance_report", "scratch env"): [("app", "invalid-name-id")],
            ("finance_report", "production"): [("app", "production-id")],
        }
    )
    assert drift.resolve_compose_id(client, "finance_report/app", "prod") == (
        "production-id"
    )


@pytest.mark.parametrize("ids", [(), ("first-id", "second-id")], ids=["zero", "two"])
def test_resolve_compose_id_refuses_zero_composes_and_two_composes(ids):
    # A deploy must not select one of two composes, and must not continue with none.
    client = FakeDokployProjects(
        {
            STAGING: [("app", compose_id) for compose_id in ids],
            ("finance_report", "production"): [("app", "production-id")],
        }
    )
    with pytest.raises(ValueError, match=f"Dokploy has {len(ids)} composes named"):
        drift.resolve_compose_id(client, "finance_report/app", "staging")
