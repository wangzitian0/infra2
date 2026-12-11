"""Minimal structural validation for checked-in observability definitions (#373)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.observability_dashboards import (
    ALERT_RULES_FILES,
    DASHBOARD_FILES,
    ObservabilityDefinitionError,
    load_alert_definitions,
    load_dashboard,
    load_openpanel_analytics,
    render_alert_payloads,
)


def test_checked_in_dashboards_have_unique_titles_and_valid_v5_structure() -> None:
    assert DASHBOARD_FILES
    titles = [load_dashboard(path)["title"] for path in DASHBOARD_FILES]
    assert len(titles) == len(set(titles))


def test_checked_in_alert_rules_and_openpanel_analytics_parse_and_render() -> None:
    assert ALERT_RULES_FILES
    definitions = load_alert_definitions()
    assert definitions
    names = {d.alert_name for d in definitions}
    assert {
        "FinanceReportLlmCallFailed",
        "FinanceReportLowConfidenceSpike",
    } <= names
    payloads = render_alert_payloads()
    assert len(payloads) == len(definitions)
    spec = load_openpanel_analytics()
    assert spec["funnels"] and spec["events_board"]["events"]


def test_observability_loaders_reject_malformed_definitions(tmp_path: Path) -> None:
    bad_dashboard = tmp_path / "dashboard.json"
    bad_dashboard.write_text(
        json.dumps({"title": "broken", "version": "v4"}), encoding="utf-8"
    )
    with pytest.raises(ObservabilityDefinitionError):
        load_dashboard(bad_dashboard)

    bad_rules = tmp_path / "alert_rules.json"
    bad_rules.write_text(
        json.dumps(
            {
                "service_id": "finance_report/app",
                "environment": "production",
                "rules": [
                    {"alert_name": "x", "service_name": "s", "alert_on_absent": True}
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ObservabilityDefinitionError):
        load_alert_definitions(bad_rules)
