"""The one table of standard SigNoz alert rules, and the per-environment expansion.

Standard rules cover every App service from ``harness/apps.yaml``: error-log counts
for all services, plus HTTP 5xx ratio and telemetry-absent (``process.uptime``)
baselines for App web services that do not declare custom overrides in their own
``alert_rules.json``. Production and staging both receive them unless a service
declares ``not_yet_in_production = True`` (staging report-only until promoted).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from common.observability.signoz_queries import ERROR_LOG_LEVELS

ENVIRONMENTS = ("production", "staging")
ENV_PLACEHOLDER = "{env}"
STAGING_NAME_SUFFIX = "Staging"
STANDARD_RUNBOOK_URL = (
    "https://github.com/wangzitian0/infra2/blob/main/docs/ssot/ops.observability.md"
    "#sop-004--sop-004b--sop-004c-应用-otel-错误告警--全栈告警目录-config-as-code"
    "373--1106--1389"
)


def _error_logs(
    alert_name: str,
    service_id: str,
    service_name: str,
    threshold: int,
    *,
    service_name_regex: str = "",
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "signal": "logs",
        "alert_name": alert_name,
        "service_id": service_id,
        "service_name": service_name,
        "severity": "error",
        "threshold": threshold,
        "match_type": "in_total",
        "eval_window": "15m0s",
        "frequency": "1m",
        "summary": (
            f"Severity P1 (15m total > {threshold}): {service_name} emitted more than "
            f"{threshold} {'/'.join(ERROR_LOG_LEVELS)} log lines in 15 minutes."
        ),
    }
    if service_name_regex:
        rule["service_name_regex"] = service_name_regex
    return rule


def _high_5xx_rate(
    alert_name: str,
    service_id: str,
    service_name: str,
    *,
    environments: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    probe_exclusion = "^(/health|/api/health|/livez|/readyz)$"
    all_requests = (
        f'{{"http.server.request.duration.count","service.name"="{service_name}",'
        f'"deployment.environment.name"="{ENV_PLACEHOLDER}",'
        f'"http.route"!~"{probe_exclusion}"}}[5m]'
    )
    five_xx = (
        f'{{"http.server.request.duration.count","service.name"="{service_name}",'
        f'"deployment.environment.name"="{ENV_PLACEHOLDER}",'
        f'"http.route"!~"{probe_exclusion}",'
        f'"http.response.status_code"=~"^5..$"}}[5m]'
    )
    rule: dict[str, Any] = {
        "signal": "metrics",
        "alert_name": alert_name,
        "service_id": service_id,
        "service_name": service_name,
        "severity": "critical",
        "threshold": 0.05,
        "threshold_unit": "%",
        "op": "above",
        "match_type": "at_least_once",
        "eval_window": "5m0s",
        "frequency": "1m",
        "promql": (
            f"(sum(increase({five_xx})) / sum(increase({all_requests}))) "
            f"and on() (sum(increase({five_xx})) >= 5)"
        ),
        "summary": (
            f"Severity P0 (5m ratio > 5% and >= 5 errors): {service_name} HTTP 5xx "
            "ratio exceeded 5% over 5 minutes."
        ),
    }
    if environments is not None:
        rule["environments"] = environments
    return rule


def _telemetry_absent(
    alert_name: str,
    service_id: str,
    service_name: str,
    *,
    environments: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "signal": "metrics",
        "alert_name": alert_name,
        "service_id": service_id,
        "service_name": service_name,
        "severity": "error",
        "threshold": 0,
        "op": "above",
        "match_type": "at_least_once",
        "eval_window": "5m0s",
        "frequency": "1m",
        "promql": (
            f'absent_over_time({{"process.uptime","service.name"="{service_name}",'
            f'"deployment.environment.name"="{ENV_PLACEHOLDER}"}}[15m])'
        ),
        "summary": (
            f"Severity P1 (15m absent): {service_name} exported no telemetry heartbeat "
            "(process.uptime) for 15 minutes."
        ),
    }
    if environments is not None:
        rule["environments"] = environments
    return rule


_APP_ALERT_NAMES: dict[str, str] = {
    "finance_report/app": "FinanceReportBackendErrorLogs",
    "truealpha/app": "TrueAlphaAppErrorLogs",
    "truealpha/data_engine": "TrueAlphaDataEngineErrorLogs",
}


def _pascal_token(raw: str) -> str:
    return "".join(
        part[:1].upper() + part[1:] for part in raw.replace("-", "_").split("_") if part
    )


def _iter_alert_rule_paths() -> list[Path]:
    from common.core.registry import REPO_ROOT, _LAYERS

    paths: list[Path] = []
    seen: set[Path] = set()

    def _add(base: Path) -> None:
        if not base.is_dir():
            return
        for candidate in (
            base / "observability" / "alert_rules.json",
            base / "alert_rules.json",
        ):
            if candidate.is_file() and candidate not in seen:
                seen.add(candidate)
                paths.append(candidate)

    for layer_dir in _LAYERS.values():
        _add(layer_dir)
        if layer_dir.is_dir():
            for child in sorted(layer_dir.iterdir()):
                _add(child)
    apps_dir = REPO_ROOT / "apps"
    if apps_dir.is_dir():
        for child in sorted(apps_dir.iterdir()):
            _add(child)
    return paths


def _custom_metric_overrides(
    paths: Sequence[Path] | None = None,
) -> dict[str, set[str]]:
    overrides: dict[str, set[str]] = {}
    for file_path in paths if paths is not None else _iter_alert_rule_paths():
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        default_sid = str(data.get("service_id") or "").strip()
        for raw in data.get("rules") or ():
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("service_id") or default_sid).strip()
            alert_name = str(raw.get("alert_name") or "").strip()
            if not sid or not alert_name:
                continue
            for kind in ("High5xxRate", "TelemetryAbsent"):
                if alert_name.endswith(kind):
                    overrides.setdefault(sid, set()).add(kind)
    return overrides


def build_app_standard_rules(
    apps_path=None,
    *,
    alert_rules_files: Sequence[Path] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Derive per-App standard alert rules from ``harness/apps.yaml`` (#2245, #2306)."""
    from common.core.registry import service_attrs
    from common.deploy.instance_names import APPS_YAML, instance_names, load_app_rows

    rows = load_app_rows(apps_path or APPS_YAML)
    overrides = _custom_metric_overrides(alert_rules_files)
    service_meta = metadata if metadata is not None else service_attrs()
    rules: list[dict[str, Any]] = []
    for row in rows:
        names = instance_names(row, "production", platform_domain="zitian.party")
        for service in row.services:
            service_id = names.service_key(service)
            telemetry_name = names.telemetry_name(service.replace("_", "-"))
            alert_name = _APP_ALERT_NAMES.get(service_id) or (
                f"{_pascal_token(row.id)}{_pascal_token(service)}ErrorLogs"
            )
            rules.append(_error_logs(alert_name, service_id, telemetry_name, 10))
            if service != "app":
                continue
            meta = service_meta.get(service_id)
            is_staging_only = bool(getattr(meta, "not_yet_in_production", False))
            envs = ("staging",) if is_staging_only else None
            prefix = f"{_pascal_token(row.id)}{_pascal_token(service)}"
            custom = overrides.get(service_id, set())
            if "High5xxRate" not in custom:
                rules.append(
                    _high_5xx_rate(
                        f"{prefix}High5xxRate",
                        service_id,
                        telemetry_name,
                        environments=envs,
                    )
                )
            if "TelemetryAbsent" not in custom:
                rules.append(
                    _telemetry_absent(
                        f"{prefix}TelemetryAbsent",
                        service_id,
                        telemetry_name,
                        environments=envs,
                    )
                )
    return tuple(rules)


@lru_cache(maxsize=1)
def standard_rules() -> tuple[dict[str, Any], ...]:
    """Lazily assemble the baseline SigNoz alert rules from disk manifests."""
    return (
        *build_app_standard_rules(),
        _error_logs(
            "PlatformAlertingErrorLogs", "platform/alerting", "platform-alerting", 5
        ),
    )


def __getattr__(name: str) -> Any:
    if name == "STANDARD_RULES":
        return standard_rules()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def expand_rules(
    rules: Iterable[dict[str, Any]], environment: str
) -> list[dict[str, Any]]:
    """Copy ``rules`` for ``environment``: fill ``{env}``, name staging rules apart."""
    suffix = STAGING_NAME_SUFFIX if environment == "staging" else ""
    expanded = []
    for raw in rules:
        if not isinstance(raw, dict):  # the loader rejects it with the file name
            expanded.append(raw)
            continue
        allowed = raw.get("environments")
        if allowed is not None and environment not in allowed:
            continue
        rule = {
            **{k: v for k, v in raw.items() if k != "environments"},
            "environment": environment,
        }
        rule["alert_name"] = f"{raw.get('alert_name', '')}{suffix}"
        if environment == "staging" and rule.get("summary"):
            rule["summary"] = f"[staging, report only] {rule['summary']}"
        if "promql" in rule:
            rule["promql"] = str(rule["promql"]).replace(ENV_PLACEHOLDER, environment)
        expanded.append(rule)
    return expanded
