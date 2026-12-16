"""Rank-0 loader and offline validator for checked-in observability definitions (#373, #2464)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.alerting import (
    build_signoz_log_alert_rule_payload,
    build_signoz_metric_alert_rule_payload,
    signoz_feishu_channel_name,
    signoz_rule_channel_problems,
)
from common.alerting.standard_rules import (
    ENVIRONMENTS,
    STANDARD_RUNBOOK_URL,
    expand_rules,
    standard_rules,
)
from common.core.registry import _LAYERS

# Repository root: common/observability/definitions.py -> repo root is parents[2].
REPO_ROOT = Path(__file__).resolve().parents[2]


def _discover_observability_files(
    filename: str,
    repo_root: Path = REPO_ROOT,
) -> tuple[Path, ...]:
    """Discover checked-in ``filename`` across registered layers (#1504)."""
    found: list[Path] = []
    seen: set[Path] = set()

    def _add_candidates(base: Path) -> None:
        if not base.is_dir():
            return
        for candidate in (base / "observability" / filename, base / filename):
            if candidate.is_file() and candidate not in seen:
                seen.add(candidate)
                found.append(candidate)

    layer_order = [
        *(k for k in _LAYERS if k != "platform"),
        *(("platform",) if "platform" in _LAYERS else ()),
    ]
    for layer in layer_order:
        default_path = _LAYERS[layer]
        try:
            layer_dir = repo_root / default_path.relative_to(REPO_ROOT)
        except ValueError:
            layer_dir = default_path
        _add_candidates(layer_dir)
        if layer_dir.is_dir():
            for child in sorted(layer_dir.iterdir()):
                _add_candidates(child)

    apps_dir = repo_root / "apps"
    if apps_dir.is_dir():
        for child in sorted(apps_dir.iterdir()):
            _add_candidates(child)

    return tuple(found)


def _discover_alert_rules_files(repo_root: Path = REPO_ROOT) -> tuple[Path, ...]:
    """Discover all ``alert_rules.json`` files across registered service layers (#1504)."""
    return _discover_observability_files("alert_rules.json", repo_root=repo_root)


def _discover_dashboard_files(repo_root: Path = REPO_ROOT) -> tuple[Path, ...]:
    """Discover all ``dashboard.json`` files across registered service layers (#1504)."""
    return _discover_observability_files("dashboard.json", repo_root=repo_root)


class ObservabilityDefinitionError(Exception):
    """Raised when a checked-in alert or dashboard definition is invalid."""


@dataclass(frozen=True)
class LogErrorAlertDefinition:
    """Declarative SigNoz OTEL log-error alert rule definition."""

    alert_name: str
    service_name: str
    summary: str
    service_id: str
    environment: str
    severity: str = "error"
    threshold: int = 0
    match_type: str = "at_least_once"
    eval_window: str = "5m0s"
    frequency: str = "1m"
    runbook_url: str = ""
    service_name_regex: str = ""

    def to_signoz_payload(self, channel_names: list[str]) -> dict[str, Any]:
        """Render this definition into a SigNoz threshold-rule payload."""
        return build_signoz_log_alert_rule_payload(
            alert_name=self.alert_name,
            service_name=self.service_name,
            channel_names=channel_names,
            summary=self.summary,
            severity=self.severity,
            threshold=self.threshold,
            match_type=self.match_type,
            eval_window=self.eval_window,
            frequency=self.frequency,
            service_id=self.service_id,
            environment=self.environment,
            runbook_url=self.runbook_url,
            service_name_regex=self.service_name_regex,
        )


@dataclass(frozen=True)
class MetricAlertDefinition:
    """Declarative PromQL metric alert rule definition."""

    alert_name: str
    promql: str
    summary: str
    service_id: str
    environment: str
    severity: str = "warning"
    threshold: float = 0
    threshold_unit: str = ""
    op: str = "above"
    match_type: str = "at_least_once"
    eval_window: str = "5m0s"
    frequency: str = "1m"
    service_name: str = ""
    group_by: list[str] | None = None
    runbook_url: str = ""

    def to_signoz_payload(self, channel_names: list[str]) -> dict[str, Any]:
        """Render this definition into a SigNoz metric threshold-rule payload."""
        return build_signoz_metric_alert_rule_payload(
            alert_name=self.alert_name,
            promql=self.promql,
            channel_names=channel_names,
            summary=self.summary,
            severity=self.severity,
            threshold=self.threshold,
            threshold_unit=self.threshold_unit,
            op=self.op,
            match_type=self.match_type,
            eval_window=self.eval_window,
            frequency=self.frequency,
            service_name=self.service_name,
            group_by=self.group_by,
            service_id=self.service_id,
            environment=self.environment,
            runbook_url=self.runbook_url,
        )


AlertDefinition = LogErrorAlertDefinition | MetricAlertDefinition


def _load_json(path: Path) -> Any:
    if not path.exists():
        raise ObservabilityDefinitionError(f"Definition file is missing: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ObservabilityDefinitionError(
            f"Definition file is not valid JSON: {path} ({exc})"
        ) from exc


def load_alert_definitions(
    path: Path | Sequence[Path] | None = None,
    *,
    default_paths: Sequence[Path] | None = None,
) -> list[AlertDefinition]:
    """Load and validate checked-in alert definitions."""
    if path is None:
        paths: Sequence[Path] = (
            default_paths
            if default_paths is not None
            else _discover_alert_rules_files()
        )
    elif isinstance(path, Path):
        paths = [path]
    else:
        paths = list(path)

    # The standard table joins the discovered catalogs only; an explicit path is read alone.
    sources: list[tuple[Path | str, Any]] = (
        [
            (
                "common/alerting/standard_rules.py",
                {"rules": list(standard_rules()), "runbook_url": STANDARD_RUNBOOK_URL},
            )
        ]
        if path is None
        else []
    )
    sources += [(file_path, _load_json(file_path)) for file_path in paths]

    definitions: list[AlertDefinition] = []
    seen: set[str] = set()
    for file_path, data in sources:
        rules = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(rules, list) or not rules:
            raise ObservabilityDefinitionError(
                f"Alert definition must contain a non-empty 'rules' list: {file_path}"
            )

        default_service_id = str(data.get("service_id") or "").strip()
        catalog_runbook_url = str(data.get("runbook_url") or "").strip()
        # A catalog without a top-level `environment` serves every environment.
        declared = str(data.get("environment") or "").strip()
        pairs = (
            [(declared, rule) for rule in rules]
            if declared
            else [(e, r) for e in ENVIRONMENTS for r in expand_rules(rules, e)]
        )
        for environment, raw in pairs:
            if not isinstance(raw, dict):
                raise ObservabilityDefinitionError(
                    f"Each rule must be an object: {file_path}"
                )
            alert_name = str(raw.get("alert_name") or "").strip()
            signal = str(raw.get("signal") or "logs").strip()
            service_name = str(raw.get("service_name") or "").strip()
            rule_service_id = str(
                raw.get("service_id") or default_service_id or ""
            ).strip()
            if not alert_name:
                raise ObservabilityDefinitionError(
                    f"Each rule needs alert_name: {file_path}"
                )
            if signal not in {"logs", "metrics"}:
                raise ObservabilityDefinitionError(
                    f"Invalid signal {signal!r} for alert '{alert_name}' in {file_path}"
                )
            if not service_name:
                raise ObservabilityDefinitionError(
                    f"Alert '{alert_name}' needs service_name: {file_path}"
                )
            if alert_name in seen:
                raise ObservabilityDefinitionError(
                    f"Duplicate alert_name '{alert_name}' in {file_path}"
                )
            seen.add(alert_name)
            if "alert_on_absent" in raw:
                raise ObservabilityDefinitionError(
                    f"Alert '{alert_name}' sets alert_on_absent in {file_path}: SigNoz ignores "
                    "it on PromQL rules, and an error-log count has no data when healthy. "
                    "Express 'no data is an outage' in the query with absent_over_time()."
                )
            raw_threshold = raw.get("threshold", 0)
            if signal == "metrics":
                summary = _required_text(
                    raw.get("summary"), "summary", alert_name, file_path
                )
                promql = _required_text(
                    raw.get("promql"), "promql", alert_name, file_path
                )
                threshold = _float_threshold(raw_threshold, alert_name, file_path)
                match_type = str(raw.get("match_type") or "at_least_once")
                _require_dotted_metric_selectors(promql, alert_name, file_path)
                _reject_in_total_over_range_vectors(
                    promql, match_type, alert_name, file_path
                )
                _require_alert_identity(rule_service_id, environment, file_path)
                definitions.append(
                    MetricAlertDefinition(
                        alert_name=alert_name,
                        promql=promql,
                        summary=summary,
                        service_id=rule_service_id,
                        environment=environment,
                        severity=str(raw.get("severity") or "warning"),
                        threshold=threshold,
                        threshold_unit=str(raw.get("threshold_unit") or ""),
                        op=str(raw.get("op") or "above"),
                        match_type=match_type,
                        eval_window=str(raw.get("eval_window") or "5m0s"),
                        frequency=str(raw.get("frequency") or "1m"),
                        service_name=service_name,
                        group_by=_string_list(
                            raw.get("group_by"), "group_by", alert_name, file_path
                        ),
                        runbook_url=str(raw.get("runbook_url") or catalog_runbook_url),
                    )
                )
                continue

            summary = _required_text(
                raw.get("summary")
                or f"{service_name} emitted ERROR/FATAL logs in the last 5 minutes",
                "summary",
                alert_name,
                file_path,
            )
            try:
                threshold = int(raw_threshold)
            except (TypeError, ValueError) as exc:
                raise ObservabilityDefinitionError(
                    f"Invalid 'threshold' {raw_threshold!r} for alert '{alert_name}' in "
                    f"{file_path}: must be an integer."
                ) from exc
            _require_alert_identity(rule_service_id, environment, file_path)
            definitions.append(
                LogErrorAlertDefinition(
                    alert_name=alert_name,
                    service_name=service_name,
                    summary=summary,
                    service_id=rule_service_id,
                    environment=environment,
                    severity=str(raw.get("severity") or "error"),
                    threshold=threshold,
                    match_type=str(raw.get("match_type") or "at_least_once"),
                    eval_window=str(raw.get("eval_window") or "5m0s"),
                    frequency=str(raw.get("frequency") or "1m"),
                    runbook_url=str(raw.get("runbook_url") or catalog_runbook_url),
                    service_name_regex=str(raw.get("service_name_regex") or ""),
                )
            )
    return definitions


def require_rule_channel(payload: dict[str, Any], channel_name: str) -> dict[str, Any]:
    """Return ``payload`` if SigNoz would route it to ``channel_name``, else raise."""
    problems = signoz_rule_channel_problems(payload, channel_name)
    if problems:
        raise ObservabilityDefinitionError(
            f"Alert '{payload.get('alert')}' would not be delivered to channel "
            f"{channel_name!r}: " + "; ".join(problems)
        )
    return payload


def render_alert_payloads(
    channel_name: str | None = None,
    *,
    deploy_env: str | None = None,
    path: Path | Sequence[Path] | None = None,
    default_paths: Sequence[Path] | None = None,
) -> list[dict[str, Any]]:
    """Render every checked-in alert rule bound to the Feishu bridge channel."""
    name = channel_name or signoz_feishu_channel_name(deploy_env)
    return [
        require_rule_channel(definition.to_signoz_payload([name]), name)
        for definition in load_alert_definitions(path, default_paths=default_paths)
    ]


_PROMQL_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_BARE_METRIC_SELECTOR = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*\s*\{")
_RANGE_SELECTOR = re.compile(r"\[\s*\d+(?:ms|[smhdwy])")


def _require_dotted_metric_selectors(promql: str, alert_name: str, path: Path) -> None:
    """Reject the Prometheus-normalized selector form (`http_server_request_count{`)."""
    unquoted = _PROMQL_STRING.sub('""', promql)
    bare = _BARE_METRIC_SELECTOR.search(unquoted)
    if bare:
        raise ObservabilityDefinitionError(
            f"Alert '{alert_name}' in {path} selects a metric by bare name "
            f"({bare.group(0).rstrip('{').strip()!r}); SigNoz stores OTel metrics under "
            'dotted names, so write the selector as {"metric.name", "label.key"="value"}.'
        )


def _reject_in_total_over_range_vectors(
    promql: str, match_type: str, alert_name: str, path: Path
) -> None:
    """Reject ``in_total`` on a query whose points each cover a trailing window."""
    if match_type == "in_total" and _RANGE_SELECTOR.search(promql):
        raise ObservabilityDefinitionError(
            f"Alert '{alert_name}' in {path} uses match_type in_total on a range "
            "vector: SigNoz sums every 60s step, and each step already covers the "
            "whole window. Compare the windowed value with at_least_once instead."
        )


def _require_alert_identity(service_id: str, environment: str, path: Path) -> None:
    if not service_id or not environment:
        raise ObservabilityDefinitionError(
            f"Alert definition needs top-level service_id and environment: {path}"
        )


def _required_text(value: Any, field: str, alert_name: str, path: Path) -> str:
    text = str(value or "").strip()
    if not text:
        raise ObservabilityDefinitionError(
            f"Alert '{alert_name}' needs non-empty {field}: {path}"
        )
    return text


def _float_threshold(value: Any, alert_name: str, path: Path) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ObservabilityDefinitionError(
            f"Invalid 'threshold' {value!r} for alert '{alert_name}' in {path}: "
            "must be a number."
        ) from exc


def _all_nonempty_strings(items: Iterable[Any]) -> bool:
    return all(isinstance(item, str) and item.strip() for item in items)


def _string_list(
    value: Any, field: str, alert_name: str, path: Path
) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not _all_nonempty_strings(value):
        raise ObservabilityDefinitionError(
            f"Alert '{alert_name}' field {field} must be a list of strings: {path}"
        )
    return [item.strip() for item in value]


SIGNOZ_DASHBOARD_VERSION = "v5"
_V4_QUERY_KEYS = (
    "aggregateOperator",
    "aggregateAttribute",
    "filters",
    "temporality",
    "timeAggregation",
    "spaceAggregation",
    "reduceTo",
    "seriesAggregation",
)
_LAYOUT_KEYS = ("i", "x", "y", "w", "h")


def load_dashboard(path: Path) -> dict[str, Any]:
    """Load and validate a checked-in SigNoz v5 dashboard definition."""
    data = _load_json(path)
    if not isinstance(data, dict):
        raise ObservabilityDefinitionError(
            f"Dashboard definition must be a JSON object: {path}"
        )

    title = str(data.get("title") or "").strip()
    if not title:
        raise ObservabilityDefinitionError(f"Dashboard needs a title: {path}")

    if data.get("version") != SIGNOZ_DASHBOARD_VERSION:
        raise ObservabilityDefinitionError(
            f"Dashboard version must be {SIGNOZ_DASHBOARD_VERSION!r}, got "
            f"{data.get('version')!r}: SigNoz migrates other versions' queries on "
            f"create only, so create and update would store different dashboards: {path}"
        )

    widgets = data.get("widgets")
    if not isinstance(widgets, list) or not widgets:
        raise ObservabilityDefinitionError(
            f"Dashboard needs a non-empty 'widgets' list: {path}"
        )

    widget_ids: list[str] = []
    for widget in widgets:
        if not isinstance(widget, dict) or not str(widget.get("title") or "").strip():
            raise ObservabilityDefinitionError(
                f"Each dashboard widget needs a title: {path}"
            )
        widget_id = str(widget.get("id") or "").strip()
        if not widget_id or widget_id in widget_ids:
            raise ObservabilityDefinitionError(
                f"Each dashboard widget needs a unique id (got {widget_id!r}): {path}"
            )
        widget_ids.append(widget_id)
        _require_v5_builder_queries(widget, widget_id, path)

    _require_layout_places_every_widget(data.get("layout"), widget_ids, path)
    return data


def _require_v5_builder_queries(
    widget: dict[str, Any], widget_id: str, path: Path
) -> None:
    query = widget.get("query")
    builder = query.get("builder") if isinstance(query, dict) else None
    queries = builder.get("queryData") if isinstance(builder, dict) else None
    if not isinstance(queries, list) or not queries:
        raise ObservabilityDefinitionError(
            f"Widget '{widget_id}' needs query.builder.queryData: {path}"
        )
    for query_data in queries:
        if not isinstance(query_data, dict):
            raise ObservabilityDefinitionError(
                f"Widget '{widget_id}' has a malformed query: {path}"
            )
        stale = [key for key in _V4_QUERY_KEYS if key in query_data]
        if stale:
            raise ObservabilityDefinitionError(
                f"Widget '{widget_id}' still uses v4 query keys {stale} in {path}; "
                "write the v5 shape (aggregations[] + filter.expression)."
            )
        aggregations = query_data.get("aggregations")
        if not isinstance(aggregations, list) or not aggregations:
            raise ObservabilityDefinitionError(
                f"Widget '{widget_id}' query has no aggregations[] in {path}: SigNoz's "
                "v4 migration drops a bare `count` aggregation, leaving a query that "
                "aggregates nothing."
            )
        if query_data.get("dataSource") == "metrics":
            for agg in aggregations:
                metric_name = agg.get("metricName") if isinstance(agg, dict) else None
                if not isinstance(metric_name, str) or not metric_name.strip():
                    raise ObservabilityDefinitionError(
                        f"Widget '{widget_id}' metrics query aggregation needs a "
                        f"non-empty 'metricName' in {path} (got {agg!r})."
                    )
        filter_expression = (query_data.get("filter") or {}).get("expression")
        if not isinstance(filter_expression, str) or not filter_expression.strip():
            raise ObservabilityDefinitionError(
                f"Widget '{widget_id}' query needs filter.expression in {path}"
            )


def _require_layout_places_every_widget(
    layout: Any, widget_ids: list[str], path: Path
) -> None:
    if not isinstance(layout, list) or not layout:
        raise ObservabilityDefinitionError(
            f"Dashboard needs a non-empty 'layout': SigNoz draws only widgets with a "
            f"layout entry: {path}"
        )
    placed: list[str] = []
    for entry in layout:
        if not isinstance(entry, dict) or any(key not in entry for key in _LAYOUT_KEYS):
            raise ObservabilityDefinitionError(
                f"Each layout entry needs {_LAYOUT_KEYS}: {path}"
            )
        placed.append(str(entry["i"]))
    if sorted(placed) != sorted(widget_ids):
        raise ObservabilityDefinitionError(
            f"Dashboard layout must place each widget exactly once: layout has "
            f"{sorted(placed)}, widgets are {sorted(widget_ids)}: {path}"
        )


def build_dashboard_import_payload(path: Path) -> dict[str, Any]:
    """The ``/api/v1/dashboards`` request body: the dashboard map itself, unwrapped."""
    return load_dashboard(path)


def load_openpanel_analytics(path: Path) -> dict[str, Any]:
    """Load and validate checked-in OpenPanel analytics intent (funnels + events board)."""
    data = _load_json(path)
    if not isinstance(data, dict):
        raise ObservabilityDefinitionError(
            f"OpenPanel analytics must be a JSON object: {path}"
        )

    funnels = data.get("funnels")
    if not isinstance(funnels, list) or not funnels:
        raise ObservabilityDefinitionError(
            f"OpenPanel analytics needs a non-empty 'funnels' list: {path}"
        )
    for funnel in funnels:
        steps = funnel.get("steps") if isinstance(funnel, dict) else None
        if not isinstance(steps, list) or len(steps) < 2:
            raise ObservabilityDefinitionError(
                f"Each funnel needs a name and >=2 steps: {path}"
            )
        if not _all_nonempty_strings(steps):
            raise ObservabilityDefinitionError(
                f"Each funnel step must be a non-empty string: {path}"
            )
        if not str(funnel.get("name") or "").strip():
            raise ObservabilityDefinitionError(f"Each funnel needs a name: {path}")

    board = data.get("events_board")
    if (
        not isinstance(board, dict)
        or not isinstance(board.get("events"), list)
        or not board["events"]
    ):
        raise ObservabilityDefinitionError(
            f"OpenPanel analytics needs an 'events_board' with a non-empty 'events' list: {path}"
        )
    if not _all_nonempty_strings(board["events"]):
        raise ObservabilityDefinitionError(
            f"Each events_board event must be a non-empty string: {path}"
        )
    return data


def assert_observability_dry_run(repo_root: Path) -> None:
    """Validate checked-in SigNoz alerts/dashboards and OpenPanel analytics offline (#2189, #2464)."""
    ignored_roots = {"repos"}
    for pattern, validator in (
        ("observability/dashboard*.json", build_dashboard_import_payload),
        ("observability/openpanel_analytics.json", load_openpanel_analytics),
    ):
        for path in sorted(repo_root.glob(f"**/{pattern}")):
            rel = path.relative_to(repo_root)
            if rel.parts[0] in ignored_roots or any(
                p.startswith(".") for p in rel.parts
            ):
                continue
            validator(path)
    platform_dash = repo_root / "platform" / "12.alerting" / "dashboard.json"
    if platform_dash.is_file():
        build_dashboard_import_payload(platform_dash)
    if (repo_root / "harness" / "apps.yaml").is_file() and (
        repo_root / "platform"
    ).is_dir():
        alert_files = _discover_alert_rules_files(repo_root)
        render_alert_payloads("production", default_paths=alert_files)
        render_alert_payloads("staging", default_paths=alert_files)
