"""Load and validate checked-in observability definitions (alerts + dashboards).

Infra-007 / #373: SigNoz alert rules and dashboards are config-as-code. The
canonical definitions live next to the application they describe
(``finance_report/finance_report/observability/``) as plain JSON so that they are
reviewable in a PR and can be applied idempotently by an invoke task instead of a
one-off manual click in the SigNoz UI.

Core schema/file validators live in :mod:`common.observability.definitions` (Rank 0) so
deploy preflight gates can import them cleanly; this flat module re-exports them
together with the live SigNoz routing and dashboard state checkers.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.alerting import _iter_signoz_items, signoz_rule_channel_problems
from common.core.registry import _LAYERS
from common.observability.definitions import (
    REPO_ROOT,
    SIGNOZ_DASHBOARD_VERSION,
    AlertDefinition,
    LogErrorAlertDefinition,
    MetricAlertDefinition,
    ObservabilityDefinitionError,
    _discover_alert_rules_files,
    _discover_dashboard_files,
    _discover_observability_files,
    require_rule_channel,
)
from common.observability.definitions import (
    build_dashboard_import_payload as _build_dashboard_import_payload_impl,
)
from common.observability.definitions import (
    load_alert_definitions as _load_alert_definitions_impl,
)
from common.observability.definitions import (
    load_dashboard as _load_dashboard_impl,
)
from common.observability.definitions import (
    load_openpanel_analytics as _load_openpanel_analytics_impl,
)
from common.observability.definitions import (
    render_alert_payloads as _render_alert_payloads_impl,
)

# Canonical location of the finance_report observability definitions.
FINANCE_REPORT_OBSERVABILITY_DIR = _LAYERS["finance_report"] / "observability"
ALERT_RULES_FILE = FINANCE_REPORT_OBSERVABILITY_DIR / "alert_rules.json"
TRUEALPHA_OBSERVABILITY_DIR = _LAYERS["truealpha"] / "observability"
PLATFORM_ALERTING_DIR = _LAYERS["platform"] / "12.alerting"
ALERT_RULES_FILES: tuple[Path, ...] = _discover_alert_rules_files()
DASHBOARD_FILE = FINANCE_REPORT_OBSERVABILITY_DIR / "dashboard.json"
# Every dashboard the apply path sends to SigNoz (#1464); the apply upserts by title.
DASHBOARD_FILES: tuple[Path, ...] = _discover_dashboard_files()
OPENPANEL_ANALYTICS_FILE = FINANCE_REPORT_OBSERVABILITY_DIR / "openpanel_analytics.json"

__all__ = [
    "ALERT_RULES_FILE",
    "ALERT_RULES_FILES",
    "AlertDefinition",
    "DASHBOARD_FILE",
    "DASHBOARD_FILES",
    "FINANCE_REPORT_OBSERVABILITY_DIR",
    "LogErrorAlertDefinition",
    "MetricAlertDefinition",
    "OPENPANEL_ANALYTICS_FILE",
    "ObservabilityDefinitionError",
    "PLATFORM_ALERTING_DIR",
    "REPO_ROOT",
    "ROUTING_PROBLEM_KINDS",
    "RoutingProblem",
    "SIGNOZ_DASHBOARD_VERSION",
    "StoredDashboard",
    "TRUEALPHA_OBSERVABILITY_DIR",
    "_discover_alert_rules_files",
    "_discover_dashboard_files",
    "_discover_observability_files",
    "build_dashboard_import_payload",
    "check_alert_routing",
    "check_dashboard_state",
    "find_stored_dashboards",
    "load_alert_definitions",
    "load_dashboard",
    "load_openpanel_analytics",
    "render_alert_payloads",
    "require_rule_channel",
]


def load_alert_definitions(
    path: Path | Sequence[Path] | None = None,
) -> list[AlertDefinition]:
    """Load and validate checked-in alert definitions."""
    return _load_alert_definitions_impl(path, default_paths=ALERT_RULES_FILES)


def render_alert_payloads(
    channel_name: str | None = None,
    *,
    deploy_env: str | None = None,
    path: Path | Sequence[Path] | None = None,
) -> list[dict[str, Any]]:
    """Render every checked-in alert rule bound to the Feishu bridge channel.

    The channel defaults to :func:`common.alerting.signoz_feishu_channel_name`, the same
    definition ``platform/12.alerting`` creates the channel under. Each payload is
    checked with :func:`require_rule_channel` after rendering.
    """
    return _render_alert_payloads_impl(
        channel_name,
        deploy_env=deploy_env,
        path=path,
        default_paths=ALERT_RULES_FILES,
    )


def load_dashboard(path: Path = DASHBOARD_FILE) -> dict[str, Any]:
    """Load and validate the checked-in SigNoz dashboard definition."""
    return _load_dashboard_impl(path)


def build_dashboard_import_payload(path: Path = DASHBOARD_FILE) -> dict[str, Any]:
    """The ``/api/v1/dashboards`` request body: the dashboard map itself, unwrapped."""
    return _build_dashboard_import_payload_impl(path)


def load_openpanel_analytics(path: Path = OPENPANEL_ANALYTICS_FILE) -> dict[str, Any]:
    """Load + validate the checked-in OpenPanel analytics intent (funnels + events board)."""
    return _load_openpanel_analytics_impl(path)


@dataclass(frozen=True)
class RoutingProblem:
    """One reason the managed rules do not all reach the channel.

    ``kind`` says what to do about it: ``channel`` (the channel is not listed exactly
    once), ``missing`` (a catalog rule is absent or duplicated: run ``apply-alerts``),
    ``unbound`` (a rule exists but SigNoz would not deliver it to the channel: run
    ``apply-alerts``), ``stale`` (a managed rule that is no longer in the catalog: run
    ``apply-alerts --prune``).
    """

    kind: str
    subject: str
    detail: str

    def __str__(self) -> str:
        return f"{self.subject}: {self.detail}"


ROUTING_PROBLEM_KINDS = ("channel", "missing", "unbound", "stale")


def check_alert_routing(
    rules_response: Any,
    channels_response: Any,
    *,
    expected_alerts: Iterable[str],
    channel_name: str,
    managed_source: str | None = None,
) -> list[RoutingProblem]:
    """Problems that stop SigNoz from delivering the managed rules to ``channel_name``.

    Reads what ``GET /api/v1/rules`` and ``GET /api/v1/channels`` returned. Empty means
    the channel exists once, every catalog rule exists once, enabled, bound to it, and
    no rule labelled ``source=managed_source`` is left over that the catalog no longer
    has. A stale managed rule is a problem even when bound: the catalog is the source of
    truth, and ``apply-alerts`` only logs it until ``--prune``.
    """
    problems: list[RoutingProblem] = []
    channels = [
        item
        for item in _iter_signoz_items(channels_response, collection_keys=("channels",))
        if isinstance(item, dict)
    ]
    named = [item for item in channels if item.get("name") == channel_name]
    if len(named) != 1:
        problems.append(
            RoutingProblem(
                "channel",
                channel_name,
                f"channel exists {len(named)} times in SigNoz (expected 1)",
            )
        )
    channel_ids = {str(item["id"]) for item in channels if item.get("id")}

    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rule in _iter_signoz_items(rules_response, collection_keys=("rules", "items")):
        if isinstance(rule, dict):
            by_name[str(rule.get("alert") or rule.get("name"))].append(rule)

    def unbound_reasons(rule: dict[str, Any]) -> list[str]:
        reasons = signoz_rule_channel_problems(rule, channel_name)
        if rule.get("disabled"):
            reasons.append("rule is disabled")
        bound_ids = sorted(
            {
                channel
                for spec in _spec_list(rule)
                for channel in (
                    spec.get("channels")
                    if isinstance(spec.get("channels"), list)
                    else []
                )
                if isinstance(channel, str) and channel in channel_ids
            }
        )
        if bound_ids:
            reasons.append(
                f"binds channel id(s) {bound_ids}; SigNoz routes by channel name"
            )
        return reasons

    expected = set(expected_alerts)
    for name in sorted(expected):
        found = by_name.get(name, [])
        if not found:
            problems.append(RoutingProblem("missing", name, "rule is not in SigNoz"))
        elif len(found) > 1:
            problems.append(
                RoutingProblem(
                    "missing", name, f"{len(found)} rules share this name (expected 1)"
                )
            )
        for rule in found:
            problems.extend(
                RoutingProblem("unbound", name, reason)
                for reason in unbound_reasons(rule)
            )
    for name, rules in sorted(by_name.items()):
        if name in expected:
            continue
        for rule in rules:
            labels = rule.get("labels") or {}
            is_canary = labels.get("canary") == "true" or name.startswith(
                "CanarySigNozPromqlPayload-"
            )
            is_managed = bool(managed_source) and labels.get("source") == managed_source
            if not (is_managed or is_canary):
                continue
            if is_canary and not is_managed:
                detail = (
                    "stale canary probe rule, lingering after probe execution "
                    "(`apply-alerts --prune` removes it)"
                )
            else:
                detail = (
                    "stale managed rule, no longer in the catalog "
                    "(`apply-alerts --prune` removes it)"
                )
            reasons = unbound_reasons(rule)
            if reasons:
                detail += "; also not delivering: " + "; ".join(reasons)
            problems.append(RoutingProblem("stale", name, detail))
    return problems


def _spec_list(rule: dict[str, Any]) -> list[dict[str, Any]]:
    thresholds = (rule.get("condition") or {}).get("thresholds") or {}
    specs = thresholds.get("spec") if isinstance(thresholds, dict) else None
    return (
        [spec for spec in specs if isinstance(spec, dict)]
        if isinstance(specs, list)
        else []
    )


@dataclass(frozen=True)
class StoredDashboard:
    """One dashboard row SigNoz lists under a title: its id and how its data is shaped."""

    id: str
    #: True for a row the pre-#934 apply stored: the wrapper ``{"data": dashboard}`` was
    #: saved as the dashboard, so its title sits at ``data.data.title`` and SigNoz sees
    #: an untitled dashboard with no widgets.
    legacy: bool


def find_stored_dashboards(
    dashboards_response: Any, title: str
) -> list[StoredDashboard]:
    """Every dashboard SigNoz lists with exactly ``title``, best update target first."""
    proper: list[StoredDashboard] = []
    legacy: list[StoredDashboard] = []
    for item in _iter_signoz_items(
        dashboards_response, collection_keys=("dashboards",)
    ):
        if not isinstance(item, dict):
            continue
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        dashboard_id = item.get("id") or item.get("uuid")
        if not dashboard_id:
            continue
        if data.get("title") == title:
            proper.append(StoredDashboard(str(dashboard_id), legacy=False))
        elif (
            not data.get("title")
            and isinstance(data.get("data"), dict)
            and data["data"].get("title") == title
        ):
            legacy.append(StoredDashboard(str(dashboard_id), legacy=True))
    return proper + legacy


def check_dashboard_state(
    dashboards_response: Any, dashboard: dict[str, Any]
) -> list[str]:
    """Problems with how SigNoz holds ``dashboard``; empty means one correct copy."""
    title = dashboard["title"]
    stored = find_stored_dashboards(dashboards_response, title)
    problems: list[str] = []
    if len(stored) != 1:
        problems.append(
            f"{len(stored)} dashboards titled {title!r} in SigNoz (expected 1): "
            f"{[entry.id for entry in stored]}"
        )
    if not stored or stored[0].legacy:
        if stored:
            problems.append(
                f"dashboard {stored[0].id} is still stored wrapped in a data envelope"
            )
        return problems
    row = next(
        item
        for item in _iter_signoz_items(
            dashboards_response, collection_keys=("dashboards",)
        )
        if isinstance(item, dict)
        and (item.get("id") or item.get("uuid")) == stored[0].id
    )
    data = row["data"]
    if data.get("version") != dashboard.get("version"):
        problems.append(
            f"stored version {data.get('version')!r}, checked-in {dashboard.get('version')!r}"
        )
    stored_ids = [w.get("id") for w in data.get("widgets") or [] if isinstance(w, dict)]
    wanted_ids = [w["id"] for w in dashboard["widgets"]]
    if stored_ids != wanted_ids:
        problems.append(
            f"stored widgets {stored_ids} differ from checked-in {wanted_ids}"
        )
    if not data.get("layout"):
        problems.append("stored dashboard has no layout, so SigNoz draws no widget")
    return problems
