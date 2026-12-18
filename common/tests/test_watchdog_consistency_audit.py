"""Tests for the watchdog signal ownership consistency audit."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / "common/observability/watchdog_audit.py"
INVENTORY = ROOT / "docs/ssot/watchdog-signals.yaml"


def _load_audit():
    from common.observability import watchdog_audit

    return watchdog_audit


def test_watchdog_signal_inventory_has_required_ownership_fields() -> None:
    """#209: each monitored signal has a stable owner contract."""
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = inventory["signals"]

    assert inventory["version"] == 2
    assert {"internal", "cloudflare", "github", "signoz", "excluded", "self"} == set(
        inventory["owners"]
    )
    assert len({signal["signal_id"] for signal in signals}) == len(signals)

    for signal in signals:
        assert signal["environment"]
        assert signal["component"]
        assert signal["signal"]
        assert signal["primary_owner"] in inventory["owners"]


def test_watchdog_consistency_audit_passes_current_contract() -> None:
    """#209: code-owned watchdog configs must match the signal inventory."""
    audit = _load_audit()

    assert audit.audit() == []


def test_watchdog_consistency_audit_rejects_undocumented_exclusions(
    monkeypatch,
) -> None:
    """#209: exclusions must include a reason and revalidation condition."""
    audit = _load_audit()
    original = audit._load_inventory

    def fake_inventory():
        inventory = original()
        copied = {
            **inventory,
            "signals": [dict(signal) for signal in inventory["signals"]],
        }
        for signal in copied["signals"]:
            if signal["signal_id"] == "staging.dokploy.public-route":
                signal.pop("exclusion_reason", None)
        return copied

    monkeypatch.setattr(audit, "_load_inventory", fake_inventory)

    assert any("excluded signal lacks reason" in error for error in audit.audit())


def test_watchdog_consistency_audit_rejects_empty_worker_targets(monkeypatch) -> None:
    """#209: bad JSON overrides must not silently remove every Worker target."""
    audit = _load_audit()
    monkeypatch.setattr(
        audit,
        "_worker_keys",
        lambda: (set(), {("production", "x")}, {}),
    )

    assert any(
        "effective Cloudflare Worker target list is empty" in error
        for error in audit.audit()
    )


# --- #425 T5: {tier, type} declaration + mandatory alert debounce -----------

_BASE_SIGNAL = {
    "signal_id": "production.docker.example-check",
    "environment": "production",
    "component": "docker",
    "signal": "example-check",
    "primary_owner": "self",
    "severity": "critical",
}


def test_signal_without_tier_or_type_is_not_required_to_declare_either() -> None:
    """#425 T2 (classify/backfill every entry) is explicitly out of scope for T5:
    a signal that declares neither `tier` nor `type` is left alone."""
    audit = _load_audit()

    assert audit._validate_tier_and_type(dict(_BASE_SIGNAL), "x") == []


def test_signal_with_only_tier_or_only_type_is_rejected() -> None:
    """Declaring one half of `{tier, type}` without the other is not allowed."""
    audit = _load_audit()

    tier_only = {**_BASE_SIGNAL, "tier": "minute"}
    errors = audit._validate_tier_and_type(tier_only, "x")
    assert any("must be declared together" in error for error in errors)

    type_only = {**_BASE_SIGNAL, "type": "alert"}
    errors = audit._validate_tier_and_type(type_only, "x")
    assert any("must be declared together" in error for error in errors)


def test_alert_type_missing_debounce_fields_fails_with_clear_message() -> None:
    """The core T5 guardrail: `type: alert` without a structured debounce fails,
    with a message that names the missing field and explains why (#475/#531)."""
    audit = _load_audit()

    signal = {**_BASE_SIGNAL, "tier": "minute", "type": "alert"}
    errors = audit._validate_tier_and_type(signal, "x")

    assert any(
        "consecutive_failures" in error and "#475" in error and "#531" in error
        for error in errors
    )
    assert any(
        "renotify_window_sec" in error and "#475" in error and "#531" in error
        for error in errors
    )


def test_alert_type_with_non_int_or_negative_debounce_fields_fails() -> None:
    """A free-text threshold or a negative window doesn't satisfy the structured
    requirement: consecutive_failures must be an int >= 1, renotify_window_sec an
    int >= 0."""
    audit = _load_audit()

    signal = {
        **_BASE_SIGNAL,
        "tier": "minute",
        "type": "alert",
        "consecutive_failures": "3 consecutive failures",
        "renotify_window_sec": -1,
    }
    errors = audit._validate_tier_and_type(signal, "x")

    assert any("consecutive_failures" in error for error in errors)
    assert any("renotify_window_sec" in error for error in errors)

    zero_failures = {**signal, "consecutive_failures": 0, "renotify_window_sec": 0}
    errors = audit._validate_tier_and_type(zero_failures, "x")
    assert any("consecutive_failures" in error for error in errors)


def test_zero_renotify_window_is_a_declaration_not_an_absence() -> None:
    """#475 / #903: `renotify_window_sec: 0` declares "never re-page an unchanged
    incident on a timer" — what the breakdown watcher and the probe runner actually
    do. Requiring >= 1 forced the registry to state a timer neither runs."""
    audit = _load_audit()

    signal = {
        **_BASE_SIGNAL,
        "tier": "minute",
        "type": "alert",
        "consecutive_failures": 3,
        "renotify_window_sec": 0,
    }

    assert audit._validate_tier_and_type(signal, "x") == []


def test_alert_type_with_valid_debounce_fields_passes() -> None:
    audit = _load_audit()

    signal = {
        **_BASE_SIGNAL,
        "tier": "minute",
        "type": "alert",
        "consecutive_failures": 3,
        "renotify_window_sec": 1800,
    }

    assert audit._validate_tier_and_type(signal, "x") == []


def test_report_type_does_not_require_debounce_fields() -> None:
    """A `type: report` entry never needs consecutive_failures/renotify_window_sec
    -- reports are time-driven, not event-driven, so there is nothing to debounce."""
    audit = _load_audit()

    signal = {**_BASE_SIGNAL, "tier": "day", "type": "report"}

    assert audit._validate_tier_and_type(signal, "x") == []


def test_cross_cutting_invariant_rejects_hour_report_and_day_alert() -> None:
    """#425 §2: the alert/report boundary IS the day line -- tier<=hour must be
    alert, tier>=day must be report. Mismatches are rejected either direction."""
    audit = _load_audit()

    hour_report = {**_BASE_SIGNAL, "tier": "hour", "type": "report"}
    errors = audit._validate_tier_and_type(hour_report, "x")
    assert any("type=report requires tier in" in error for error in errors)

    day_alert = {
        **_BASE_SIGNAL,
        "tier": "day",
        "type": "alert",
        "consecutive_failures": 3,
        "renotify_window_sec": 1800,
    }
    errors = audit._validate_tier_and_type(day_alert, "x")
    assert any("type=alert requires tier in" in error for error in errors)


def test_invalid_tier_and_type_values_are_rejected() -> None:
    audit = _load_audit()

    signal = {**_BASE_SIGNAL, "tier": "fortnight", "type": "page"}
    errors = audit._validate_tier_and_type(signal, "x")

    assert any("invalid tier" in error for error in errors)
    assert any("invalid type" in error for error in errors)


def test_container_breakdown_watch_registered_and_matches_code() -> None:
    """#531-style drift closure: the registered thresholds must match the live
    defaults in common/observability/watchers/breakdown_watch.py (the watcher plugin inside
    the #543 single resident sidecar), not just look plausible."""
    import common.observability.watchers.breakdown_watch as module

    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = {s["signal"]: s for s in inventory["signals"]}
    entry = signals["container-breakdown-watch"]

    assert entry["tier"] == "minute"
    assert entry["type"] == "alert"
    assert entry["primary_owner"] == "self"
    assert entry["consecutive_failures"] == module.DEFAULT_FAILURE_THRESHOLD
    assert entry["renotify_window_sec"] == module.DEFAULT_RENOTIFY
    assert entry["recovery_threshold"] == module.DEFAULT_RECOVERY_THRESHOLD

    audit = _load_audit()
    assert audit._validate_tier_and_type(entry, entry["signal_id"]) == []


def test_deploy_queue_guard_registered_and_matches_code() -> None:
    """#543: the deploy-queue guard's T5 registration (the #542 exemption come
    due) must match the live defaults in common/observability/watchers/deploy_queue_guard.py. Its
    consecutive_failures=1 is ceiling-qualified: a deploy only counts once it
    has been running past DEPLOY_GUARD_CEILING_SECONDS, so the 1800s ceiling is
    the real debounce and one qualifying sweep legitimately fires."""
    import common.observability.watchers.deploy_queue_guard as module

    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = {s["signal"]: s for s in inventory["signals"]}
    entry = signals["deploy-queue-guard"]

    assert entry["tier"] == "minute"
    assert entry["type"] == "alert"
    assert entry["primary_owner"] == "self"
    assert entry["consecutive_failures"] == 1
    assert entry["renotify_window_sec"] == module.DEFAULT_RENOTIFY
    assert entry["cadence"] == f"{module.DEFAULT_INTERVAL}s"
    assert str(module.DEFAULT_CEILING) in entry["alert_threshold"]

    audit = _load_audit()
    assert audit._validate_tier_and_type(entry, entry["signal_id"]) == []


def test_vault_self_refresh_audit_registered_as_day_report() -> None:
    """The daily audit pages Feishu only on a confirmed fail (never on a bare
    schedule tick), and is silent on success -- the same shape this SSOT
    already classifies deploy-guard-audit under. tier=day/type=report, not alert:
    it has no consecutive-poll state to debounce (each scheduled run is an
    independent one-shot audit)."""
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = {s["signal"]: s for s in inventory["signals"]}
    entry = signals["vault-self-refresh-audit"]

    assert entry["tier"] == "day"
    assert entry["type"] == "report"
    assert entry["primary_owner"] == "self"
    assert "consecutive_failures" not in entry
    assert "renotify_window_sec" not in entry

    audit = _load_audit()
    assert audit._validate_tier_and_type(entry, entry["signal_id"]) == []


# --- #902: one pager per failure class ----------------------------------------


def _layering_errors(audit, edit) -> list[str]:
    """Run only the layering rule over an edited copy of the real inventory."""
    inventory = audit._load_inventory()
    copied = {
        **inventory,
        "signals": [dict(signal) for signal in inventory["signals"]],
        "relayering_debt": [dict(entry) for entry in inventory["relayering_debt"]],
    }
    edit(copied, {signal["signal_id"]: signal for signal in copied["signals"]})
    return audit._validate_layers(copied, copied["signals"])


def test_layering_holds_on_the_current_registry() -> None:
    audit = _load_audit()

    assert _layering_errors(audit, lambda inventory, signals: None) == []


def test_layering_rejects_a_second_pager_for_a_class() -> None:
    audit = _load_audit()

    def github_pages_service_health(inventory, signals):
        signals["global.estate-scheduler-liveness.github"]["failure_class"] = (
            "service-health"
        )

    errors = _layering_errors(audit, github_pages_service_health)

    assert errors == [
        "global.estate-scheduler-liveness.github: pages service-health from the "
        "github layer, but service-health is paged only by vps (one pager per "
        "failure class)"
    ]


def test_layering_rejects_debt_that_is_already_paid() -> None:
    """A debt entry for a compliant signal would exempt its next regression."""
    audit = _load_audit()

    def stale_debt(inventory, signals):
        inventory["relayering_debt"].append(
            {
                "signal_id": "global.cloudflare-worker-status.github",
                "phase": "#903",
                "reason": "already compliant",
            }
        )

    assert _layering_errors(audit, stale_debt) == [
        "relayering_debt global.cloudflare-worker-status.github is no longer a "
        "violation; remove the entry"
    ]


def test_layering_debt_names_the_phase_that_pays_it() -> None:
    audit = _load_audit()

    def no_phase(inventory, signals):
        # The registry carries no debt since #904/#908, so the fixture makes its
        # own: a real violation whose debt entry names no phase.
        signals["global.estate-scheduler-liveness.github"]["failure_class"] = (
            "service-health"
        )
        inventory["relayering_debt"].append(
            {
                "signal_id": "global.estate-scheduler-liveness.github",
                "reason": "moved by a later phase",
            }
        )

    errors = _layering_errors(audit, no_phase)

    assert len(errors) == 1
    assert errors[0].endswith("needs a phase issue (#N) and a reason")


def test_layering_lets_a_report_live_in_any_layer() -> None:
    """Turning a misplaced pager into a report is how #903/#904 paid their debt.

    The registry carries no debt since #904/#908, so the fixture makes its own
    misplaced pager, the way the Worker's route checks were before #904: dropping
    its debt without the report flip must fail, with the flip it must pass.
    """
    audit = _load_audit()
    misplaced = "production.dokploy.public-route"

    def misplace(inventory, signals):
        signals[misplaced]["failure_class"] = "service-health"

    def with_debt(inventory, signals):
        misplace(inventory, signals)
        inventory["relayering_debt"].append(
            {"signal_id": misplaced, "phase": "#904", "reason": "fixture"}
        )

    def becomes_a_report(inventory, signals):
        misplace(inventory, signals)
        signals[misplaced].update(type="report", tier="day")
        signals[misplaced].pop("consecutive_failures", None)
        signals[misplaced].pop("renotify_window_sec", None)

    assert _layering_errors(audit, with_debt) == []
    assert _layering_errors(audit, misplace) == [
        f"{misplaced}: pages service-health from the cloudflare layer, but "
        "service-health is paged only by vps (one pager per failure class)"
    ]
    assert _layering_errors(audit, becomes_a_report) == []


def test_the_github_layer_owes_no_relayering_debt() -> None:
    """#908: the daily GitHub audit pages only the classes it owns.

    Its checks for other layers' classes are `type: report`, so nothing from the
    github owner may sit in the debt list again.
    """
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    owner = {
        signal["signal_id"]: signal["primary_owner"] for signal in inventory["signals"]
    }

    debtors = {owner[entry["signal_id"]] for entry in inventory["relayering_debt"]}

    assert "github" not in debtors


def test_layering_requires_self_signals_to_declare_their_layer() -> None:
    audit = _load_audit()

    def drop_layer(inventory, signals):
        signals["production.docker.container-breakdown-watch"].pop("layer")

    assert _layering_errors(audit, drop_layer) == [
        "production.docker.container-breakdown-watch: self-owned signals declare "
        "layer in ['cloudflare', 'github', 'vps']"
    ]


def test_layering_rejects_an_unclassified_signal() -> None:
    audit = _load_audit()

    def unclassified(inventory, signals):
        signals["production.infra2-backup-production.github"].pop("failure_class")

    assert _layering_errors(audit, unclassified) == [
        "production.infra2-backup-production.github: unknown or missing "
        "failure_class None"
    ]


def test_every_failure_class_has_exactly_one_pager_layer() -> None:
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))

    pagers = {
        name: spec["pager"] for name, spec in inventory["failure_classes"].items()
    }

    assert set(pagers.values()) <= {"vps", "cloudflare", "github"}
    assert pagers["service-health"] == "vps"
    assert pagers["host-reachability"] == pagers["alert-pipeline"] == "cloudflare"


def test_audit_enforces_layering_end_to_end(monkeypatch) -> None:
    """The CI entry point, not just the helper, must fail a second pager."""
    audit = _load_audit()
    original = audit._load_inventory

    def fake_inventory():
        inventory = original()
        inventory["signals"] = [dict(signal) for signal in inventory["signals"]]
        for signal in inventory["signals"]:
            if signal["signal_id"] == "global.cloudflare-worker-status.github":
                signal["failure_class"] = "service-health"
        return inventory

    monkeypatch.setattr(audit, "_load_inventory", fake_inventory)

    assert any(
        error.startswith("global.cloudflare-worker-status.github: pages service-health")
        for error in audit.audit()
    )


# --- #904: the Worker keeps three entrypoints; other routes are VPS-owned ------


def _audit_with(monkeypatch, edit) -> list[str]:
    audit = _load_audit()
    original = audit._load_inventory

    def fake_inventory():
        inventory = original()
        inventory["signals"] = [dict(signal) for signal in inventory["signals"]]
        edit({signal["signal_id"]: signal for signal in inventory["signals"]})
        return inventory

    monkeypatch.setattr(audit, "_load_inventory", fake_inventory)
    return audit.audit()


def test_a_vps_route_entry_no_facet_renders_fails(monkeypatch) -> None:
    def ghost(signals):
        signals["production.s3.public-route"]["signal"] = "ghost-public-route"

    assert (
        "VPS public-route signal production.s3.public-route is not rendered by "
        "any PublicRouteFacet in production"
    ) in _audit_with(monkeypatch, ghost)


def test_a_vps_route_entry_for_a_env_shared_service_in_staging_fails(
    monkeypatch,
) -> None:
    """signoz is env_shared: no staging probe exists to own."""

    def staging_signoz(signals):
        signals["production.signoz.public-route"]["environment"] = "staging"

    assert (
        "VPS public-route signal production.signoz.public-route is not rendered by "
        "any PublicRouteFacet in staging"
    ) in _audit_with(monkeypatch, staging_signoz)


def test_a_vps_route_entry_with_another_severity_fails(monkeypatch) -> None:
    def downgraded(signals):
        signals["production.vault.public-route"]["severity"] = "warning"

    assert (
        "VPS public-route signal production.vault.public-route: severity "
        "'warning', but the facet renders 'critical'"
    ) in _audit_with(monkeypatch, downgraded)


def test_a_route_moved_back_to_cloudflare_is_a_second_pager(monkeypatch) -> None:
    """Re-adding a service-health route to the Worker needs a relayering exemption."""

    def back_to_the_worker(signals):
        signal = signals["production.vault.public-route"]
        signal["primary_owner"] = "cloudflare"
        signal.pop("layer")

    errors = _audit_with(monkeypatch, back_to_the_worker)
    assert (
        "production.vault.public-route: pages service-health from the cloudflare "
        "layer, but service-health is paged only by vps (one pager per failure class)"
    ) in errors


def test_public_route_probes_must_follow_the_naming_contract(monkeypatch) -> None:
    """#921: the orphan check keys on `-public-route`, so a facet named outside
    that contract would have escaped it; the audit fails the name instead."""
    audit = _load_audit()
    monkeypatch.setattr(
        audit,
        "_vps_public_routes",
        lambda: {("production", "finance-report-api-full-health-route"): "critical"},
    )

    assert audit._vps_public_route_errors([]) == [
        "public-route probe finance-report-api-full-health-route (production) must "
        "be named '*-public-route' (common/observability/probe_specs.py naming contract)"
    ]


def test_vps_public_route_signals_registered_with_minute_tier_and_debounce() -> None:
    """Verify in-band VPS public-route signals declare minute tier and structured debounce."""
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    vps_route_signals = [
        s
        for s in inventory["signals"]
        if s.get("primary_owner") == "self"
        and s.get("layer") == "vps"
        and str(s.get("signal", "")).endswith("-public-route")
    ]
    audit = _load_audit()
    # Each route that a PublicRouteFacet renders has one owner in the inventory: the VPS
    # probe runner, the Worker, or a documented exclusion. So the filter selects each
    # rendered route that no other owner holds; a new App route needs no edit here.
    other_owners = {
        (s["environment"], s["signal"])
        for s in inventory["signals"]
        if s.get("primary_owner") in ("cloudflare", "excluded")
    }
    assert vps_route_signals
    assert {(s["environment"], s["signal"]) for s in vps_route_signals} == (
        set(audit._vps_public_routes()) - other_owners
    )

    for entry in vps_route_signals:
        signal_id = entry["signal_id"]
        assert entry["tier"] == "minute"
        assert entry["type"] == "alert"
        assert entry["primary_owner"] == "self"
        assert entry["layer"] == "vps"
        assert entry["consecutive_failures"] == 2
        assert entry["renotify_window_sec"] == 0
        assert audit._validate_tier_and_type(entry, signal_id) == []


def test_t2_scheduled_job_signals_registered_with_expected_cadence_tiers() -> None:
    """Verify registered scheduled job signals match expected tiers and signal types."""
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = {s["signal_id"]: s for s in inventory["signals"]}
    audit = _load_audit()

    guard = signals["global.infra2.deploy-guard-audit"]
    assert guard["tier"] == "day"
    assert guard["type"] == "report"
    assert guard["layer"] == "github"
    assert guard["failure_class"] == "config-drift"
    assert audit._validate_tier_and_type(guard, guard["signal_id"]) == []

    leak = signals["global.infra2.preview-leak-check"]
    assert leak["cadence"] == "1d"
    assert leak["tier"] == "day"
    assert leak["type"] == "report"
    assert leak["layer"] == "github"
    assert leak["failure_class"] == "config-drift"
    assert audit._validate_tier_and_type(leak, leak["signal_id"]) == []

    hygiene = signals["global.infra2.host-hygiene-schedule"]
    assert hygiene["tier"] == "day"
    assert hygiene["type"] == "report"
    assert hygiene["layer"] == "github"
    assert hygiene["failure_class"] == "config-drift"
    assert audit._validate_tier_and_type(hygiene, hygiene["signal_id"]) == []


def test_monthly_ops_summary_signal_registered_as_month_report() -> None:
    """Verify monthly ops summary signal registers with month tier and report type."""
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    signals = {s["signal_id"]: s for s in inventory["signals"]}
    audit = _load_audit()

    monthly = signals["global.infra2.monthly-ops-summary"]
    assert monthly["tier"] == "month"
    assert monthly["type"] == "report"
    assert monthly["cadence"] == "30d"
    assert monthly["layer"] == "github"
    assert monthly["failure_class"] == "watchdog-liveness"
    assert audit._validate_tier_and_type(monthly, monthly["signal_id"]) == []


# --- one source pages each condition (#1648) ------------------------------------------


def _signal(signal_id: str, owner: str, type_: str = "alert") -> dict:
    return {"signal_id": signal_id, "primary_owner": owner, "type": type_}


def test_signoz_rows_derive_from_every_alert_rule() -> None:
    from common.observability_dashboards import load_alert_definitions

    audit = _load_audit()
    rows = audit._signoz_signal_entries()

    assert {
        (row["signal"], row["environment"], row["component"], row["severity"])
        for row in rows
    } == {
        (rule.alert_name, rule.environment, rule.service_id, rule.severity)
        for rule in load_alert_definitions()
    }
    assert {row["primary_owner"] for row in rows} == {"signoz"}
    assert audit._validate_inventory(rows) == []  # tier, type and debounce hold
    assert audit.LAYER_OF_OWNER["signoz"] == "vps"


def test_a_condition_with_two_paging_owners_fails() -> None:
    audit = _load_audit()
    signals = [_signal("a", "internal"), _signal("b", "signoz")]
    inventory = {"conditions": {"disk": {"signals": ["a", "b"]}}}

    (error,) = audit._condition_errors(inventory, signals)
    assert error == "condition disk has 2 paging owners: ['internal:a', 'signoz:b']"


def test_a_second_owner_that_only_reports_or_is_excluded_is_allowed() -> None:
    audit = _load_audit()
    signals = [
        _signal("a", "internal"),
        _signal("b", "github", "report"),
        _signal("c", "excluded"),
    ]
    inventory = {"conditions": {"disk": {"signals": ["a", "b", "c"]}}}

    assert audit._condition_errors(inventory, signals) == []


def test_a_condition_naming_an_unknown_signal_fails() -> None:
    audit = _load_audit()
    inventory = {"conditions": {"disk": {"signals": ["missing"]}}}

    assert audit._condition_errors(inventory, []) == [
        "condition disk: unknown signal missing"
    ]


def test_the_current_registry_has_one_pager_per_condition(monkeypatch) -> None:
    """Canary Todo: the probe runner pages; the SigNoz rule PlatformTodoProbeFailures is
    deleted. Putting the rule back is a second pager and fails the audit."""
    audit = _load_audit()
    inventory = audit._load_inventory()

    assert audit._condition_errors(inventory, inventory["signals"]) == []
    assert "PlatformTodoProbeFailures" not in {
        row["signal"] for row in audit._signoz_signal_entries()
    }
    rule = {
        "signal_id": "production.PlatformTodoProbeFailures.signoz",
        "signal": "PlatformTodoProbeFailures",
        "primary_owner": "signoz",
        "type": "alert",
    }
    assert audit._condition_errors(inventory, [*inventory["signals"], rule]) == [
        "condition canary-todo has 2 paging owners: "
        "['internal:production.todo-v4-15-app-http', "
        "'signoz:production.PlatformTodoProbeFailures.signoz']"
    ]


def test_a_handwritten_signoz_row_is_rejected(monkeypatch) -> None:
    import pytest

    audit = _load_audit()
    real = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    real["signals"].append(
        {
            "signal_id": "production.X.signoz",
            "environment": "production",
            "component": "todo",
            "signal": "X",
            "primary_owner": "signoz",
        }
    )
    monkeypatch.setattr(audit.yaml, "safe_load", lambda _text: real)
    with pytest.raises(ValueError, match="derive from the SigNoz alert rule files"):
        audit._load_inventory()


def test_the_iac_runner_condition_has_one_pager_and_the_daily_step_reports() -> None:
    """#1648: the 60 s probe pages; the daily Runner-health step is a registered report.
    A daily step that pages again is a second pager and fails the audit."""
    audit = _load_audit()
    inventory = audit._load_inventory()
    by_id = {signal["signal_id"]: signal for signal in inventory["signals"]}

    assert by_id["production.iac-runner-http"]["type"] == "alert"
    assert by_id["global.infra2.iac-runner-health"]["type"] == "report"
    assert audit._condition_errors(inventory, inventory["signals"]) == []

    daily = {**by_id["global.infra2.iac-runner-health"], "type": "alert"}
    signals = [s for s in inventory["signals"] if s is not by_id[daily["signal_id"]]]
    assert audit._condition_errors(inventory, [*signals, daily]) == [
        "condition iac-runner-health has 2 paging owners: "
        "['internal:production.iac-runner-http', 'self:global.infra2.iac-runner-health']"
    ]


def test_staging_audit_rows_are_reports_and_production_rows_are_alerts() -> None:
    """#1649: staging never pages, so its SigNoz rows are `report`; production pages."""
    rows = _load_audit()._signoz_signal_entries()

    staging = [r for r in rows if r["environment"] == "staging"]
    production = [r for r in rows if r["environment"] == "production"]
    assert staging and production
    assert {r["type"] for r in staging} == {"report"}
    assert {r["type"] for r in production} == {"alert"}
