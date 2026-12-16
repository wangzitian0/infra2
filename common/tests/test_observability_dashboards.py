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


def test_importing_standard_rules_performs_zero_disk_reads(monkeypatch) -> None:
    """#2464: importing common.alerting.standard_rules must not scan disk or load JSON."""
    import importlib
    import sys

    reads: list[object] = []
    orig_read_text = Path.read_text

    def spy_read_text(self: Path, *args, **kwargs):
        reads.append(self)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    sys.modules.pop("common.alerting.standard_rules", None)
    mod = importlib.import_module("common.alerting.standard_rules")
    assert reads == []
    assert len(mod.standard_rules()) >= 1
    assert reads  # disk reads occur lazily on demand


def test_apply_alerts_and_dashboard_skip_unchanged_signoz_objects(
    monkeypatch, tmp_path: Path
) -> None:
    """#2464: apply_alerts skips matching SHA256+channel rules; apply_dashboard skips matching data."""
    import hashlib
    import sys
    from types import SimpleNamespace

    from common.core._sdk_wire import canonical_json_bytes
    from common.observability.apply_tasks import make_observability_tasks

    calls: list[tuple[str, str]] = []
    rule_payload = {
        "alert": "FinanceReportTestRule",
        "schemaVersion": "v2alpha1",
        "notificationSettings": {"usePolicy": False},
        "condition": {"thresholds": {"spec": [{"channels": ["feishu-bridge"]}]}},
        "labels": {"source": "fr-test"},
    }
    expected_labels = dict(rule_payload["labels"])
    sha_input = {**rule_payload, "labels": expected_labels}
    digest = hashlib.sha256(canonical_json_bytes(sha_input)).hexdigest()
    live_rule = {
        **rule_payload,
        "id": "r1",
        "disabled": False,
        "labels": {**expected_labels, "infra2_payload_sha256": digest},
    }
    dash_payload = {
        "title": "Test Dash",
        "version": "v5",
        "widgets": [{"id": "w1"}],
        "layout": [{"i": "w1"}],
    }

    class _FakeAlerting:
        _APPLY_ALERTS_DEADLINE_SECONDS = 300

        @staticmethod
        def _monotonic() -> float:
            return 0.0

        @staticmethod
        def _ensure_signoz_channel(_c):
            return "feishu-bridge"

        @staticmethod
        def _signoz_request(_c, *, method: str, path: str, payload=None):
            calls.append((method, path))
            if method == "GET" and path == "/api/v1/rules":
                return {
                    "ok": True,
                    "status": 200,
                    "body": "",
                    "data": {"rules": [live_rule]},
                }
            if method == "GET" and path == "/api/v1/dashboards":
                return {
                    "ok": True,
                    "status": 200,
                    "body": "",
                    "data": {"dashboards": [{"id": "d1", "data": dash_payload}]},
                }
            raise AssertionError(f"unexpected mutating SigNoz call: {method} {path}")

    class _FakeDef:
        alert_name = "FinanceReportTestRule"

        @staticmethod
        def to_signoz_payload(_channels):
            return {
                "alert": rule_payload["alert"],
                "schemaVersion": rule_payload["schemaVersion"],
                "notificationSettings": dict(rule_payload["notificationSettings"]),
                "condition": dict(rule_payload["condition"]),
                "labels": {},
            }

    from common import observability_dashboards as real_catalog

    dash_file = tmp_path / "dashboard.json"
    dash_file.write_text(json.dumps(dash_payload), encoding="utf-8")
    fake_catalog = SimpleNamespace(
        ObservabilityDefinitionError=real_catalog.ObservabilityDefinitionError,
        DASHBOARD_FILES=(dash_file,),
        load_alert_definitions=lambda: [_FakeDef()],
        require_rule_channel=lambda p, _ch: p,
        build_dashboard_import_payload=lambda _p: dash_payload,
        find_stored_dashboards=real_catalog.find_stored_dashboards,
    )
    monkeypatch.setitem(sys.modules, "platform.12.alerting.shared", _FakeAlerting)
    tasks = make_observability_tasks(
        catalog=fake_catalog,  # type: ignore[arg-type]
        managed_alert_source="fr-test",
        task_namespace="fr-observability.shared",
    )
    assert tasks["apply_alerts"](object()) is True
    assert tasks["apply_dashboard"](object()) is True
    assert calls == [("GET", "/api/v1/rules"), ("GET", "/api/v1/dashboards")]
