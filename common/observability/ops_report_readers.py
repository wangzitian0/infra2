"""Shared JSON report readers for scheduled ops-checks alert presets (#2394).

Kept strictly inside Rank-0 ``common.observability`` with zero imports from
``common.deploy`` or ``tools`` so ``page_dedup`` satisfies ``test_import_boundaries``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from common.core._sdk_wire import (
    APP_HOOK_KEY_PREFIX,
    StageRecord,
    failed_hook_line,
)

RECORD_DIR = "stage-records"
SCHEDULED_AUDIT_ENV = "staging.provider_regression"

# -- Deploy-guard audit report ------------------------------------------------

DEPLOY_GUARD_REPORT_ENV = "DEPLOY_GUARD_AUDIT_REPORT"
DEPLOY_GUARD_DEFAULT_REPORT_PATH = "deploy-guard-audit-report.json"
STATIC_GUARD_KEYS = (
    "guard:fanout-sufficiency",
    "guard:webhook-delivery",
    "guard:production-marker-lag",
    "guard:app-hooks-manifest",
    "guard:dokploy-autodeploy",
    "guard:preview-tips",
)
RUNTIME_GUARD_KEYS = ("guard:canary-verify-staging",)
ALL_GUARD_KEYS = (*STATIC_GUARD_KEYS, *RUNTIME_GUARD_KEYS)
SCHEDULED_AUDIT_STEP_KEY = "guard:scheduled-app-audit"


def deploy_guard_report_path(env: Mapping[str, str] | None = None) -> Path:
    current = os.environ if env is None else env
    return Path(
        current.get(DEPLOY_GUARD_REPORT_ENV) or DEPLOY_GUARD_DEFAULT_REPORT_PATH
    )


def load_deploy_guard_report(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = deploy_guard_report_path(env)
    if not path.exists():
        return {"checks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"checks": {}}
    return data if isinstance(data, dict) else {"checks": {}}


def _split_version_prefix(detail: str) -> tuple[str, str]:
    text = detail.strip()
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            return text[1:end].strip(), text[end + 1 :].strip()
    return "", text


def _hook_items_from_stage_record(record: StageRecord) -> list[dict[str, Any]]:
    return _hook_items_from_checks(record.checks)


def _hook_items_from_checks(checks: Sequence[Any]) -> list[dict[str, Any]]:
    """One item per service from the checks of one or more scheduled-audit records."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    versions: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    for chk in checks:
        if ":" not in chk.name:
            items.append(
                {
                    "service": chk.name,
                    "slot": "scheduled_audit",
                    "environment": "staging",
                    "version_ref": "?",
                    "status": "pass" if chk.ok else "fail",
                    "summary": chk.detail or "scheduled_audit failed",
                }
            )
            continue
        svc, raw_sub = chk.name.split(":", 1)
        sub_name = raw_sub.split("#", 1)[0]
        vref, clean_detail = _split_version_prefix(chk.detail)
        if vref and svc not in versions:
            versions[svc] = vref
        grouped.setdefault(svc, []).append(
            {
                "name": sub_name,
                "ok": chk.ok,
                "skipped": chk.skipped,
                "detail": clean_detail,
            }
        )
    for svc, entries in grouped.items():
        active = [e for e in entries if not e["skipped"]]
        svc_ok = bool(active) and all(bool(e["ok"]) for e in active)
        vref = versions.get(svc, "?")
        if len(entries) == 1 and entries[0]["name"] == "scheduled_audit":
            summary = str(entries[0]["detail"] or ("ok" if svc_ok else "hook failed"))
            items.append(
                {
                    "service": svc,
                    "slot": "scheduled_audit",
                    "environment": "staging",
                    "version_ref": vref,
                    "status": "pass" if svc_ok else "fail",
                    "summary": summary,
                }
            )
            continue
        failed_details = [
            str(e["detail"])
            for e in entries
            if not e["skipped"] and not e["ok"] and e["detail"]
        ]
        summary = (
            failed_details[0]
            if failed_details
            else ("ok" if svc_ok else "scheduled_audit failed")
        )
        items.append(
            {
                "service": svc,
                "slot": "scheduled_audit",
                "environment": "staging",
                "version_ref": vref,
                "status": "pass" if svc_ok else "fail",
                "summary": summary,
                "checks": entries,
            }
        )
    return items


def _load_hook_results(
    env: Mapping[str, str] | None = None,
    *,
    hook_result_path: Path | None = None,
) -> list[dict[str, Any]] | None:
    """The hook items of every scheduled-audit post record under the record directory.

    Each audit segment writes one record, and the report job downloads each into its own
    directory (#2545), so the search is recursive. One unreadable record makes the whole
    result unknown (None): a page of its service must not resolve on a partial view.
    """
    current = os.environ if env is None else env
    base = (
        hook_result_path
        if hook_result_path is not None
        else Path(current.get("STAGE_RECORD_DIR") or RECORD_DIR)
    )
    if base.is_dir():
        targets = sorted(base.rglob(f"stage-{SCHEDULED_AUDIT_ENV}-post-*.json"))
        if not targets:
            return None
    elif base.is_file():
        targets = [base]
    else:
        return None
    checks: list[Any] = []
    for target in targets:
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            record = StageRecord.from_dict(raw)
        except (OSError, ValueError):
            return None
        if record.env != SCHEDULED_AUDIT_ENV:
            return None
        checks.extend(record.checks)
    return _hook_items_from_checks(checks)


def app_hook_pair(item: Mapping[str, Any]) -> tuple[str, str]:
    """The ``(identity_key, detail_line)`` of one App hook result."""
    svc = str(item.get("service") or "?")
    slot = str(item.get("slot") or "scheduled_audit")
    norm_env = (
        "production"
        if str(item.get("environment") or "staging") in ("prod", "production")
        else "staging"
    )
    return (
        f"{APP_HOOK_KEY_PREFIX}{svc}:{slot}:{norm_env}",
        failed_hook_line(item, default_slot="scheduled_audit"),
    )


def deploy_guard_confirmed_finding_pairs(
    env: Mapping[str, str] | None = None,
    *,
    hook_result_path: Path | None = None,
    keys: Sequence[str] = ALL_GUARD_KEYS,
    include_hooks: bool = True,
) -> list[tuple[str, str]]:
    """Return ``(identity_key, detail_line)`` pairs for confirmed deploy-guard and App hook failures."""
    report = load_deploy_guard_report(env)
    checks = report.get("checks") if isinstance(report.get("checks"), Mapping) else {}
    pairs: list[tuple[str, str]] = []
    for key in keys:
        entry = checks.get(key)
        if isinstance(entry, Mapping) and entry.get("status") == "fail":
            findings = entry.get("findings")
            red = (
                {f"{key}:{name}": text for name, text in findings.items()}
                if isinstance(findings, Mapping) and findings
                else {key: entry.get("summary")}
            )
            for finding, text in red.items():
                summary = (str(text or "").splitlines() or [finding])[0][:200]
                pairs.append((finding, f"- {finding}: {summary or finding}"))
    if not include_hooks:
        return pairs
    hook_items = _load_hook_results(env, hook_result_path=hook_result_path) or []
    hook_pairs: list[tuple[str, str]] = []
    for item in sorted(hook_items, key=lambda r: str(r.get("service") or "")):
        if item.get("status") == "pass":
            continue
        hook_pairs.append(app_hook_pair(item))
    pairs.extend(hook_pairs)
    sched_entry = checks.get(SCHEDULED_AUDIT_STEP_KEY)
    if isinstance(sched_entry, Mapping) and sched_entry.get("status") == "fail":
        lost = sched_entry.get("findings")
        if isinstance(lost, Mapping) and lost:
            # Each lost audit segment is a finding, whatever the other segments found (#2545).
            for name, text in lost.items():
                finding = f"{SCHEDULED_AUDIT_STEP_KEY}:{name}"
                line = (str(text or "").splitlines() or [finding])[0][:200]
                pairs.append((finding, f"- {finding}: {line or finding}"))
        elif not hook_pairs:
            summary = str(
                sched_entry.get("summary") or SCHEDULED_AUDIT_STEP_KEY
            ).splitlines()[0][:200]
            pairs.append(
                (SCHEDULED_AUDIT_STEP_KEY, f"- {SCHEDULED_AUDIT_STEP_KEY}: {summary}")
            )
    return pairs


def deploy_guard_unevaluated_prefixes(
    env: Mapping[str, str] | None = None,
    *,
    hook_result_path: Path | None = None,
    keys: Sequence[str] = ALL_GUARD_KEYS,
    include_hooks: bool = True,
) -> list[str]:
    """Return finding key prefixes that this audit run did not evaluate.

    A merged report names its own in ``unevaluated``: the App hook key and the audit key of
    each lost audit segment, or ``""`` for a failed plan (#2545).
    """
    report = load_deploy_guard_report(env)
    checks = report.get("checks") if isinstance(report.get("checks"), Mapping) else {}
    hook_items = (
        _load_hook_results(env, hook_result_path=hook_result_path)
        if include_hooks
        else None
    )
    relevant = any(isinstance(checks.get(key), Mapping) for key in keys)
    if not relevant and hook_items is None:
        return [""]
    prefixes = [
        key
        for key in keys
        if not isinstance(checks.get(key), Mapping)
        or checks[key].get("status") not in ("pass", "fail")
    ]
    if include_hooks and hook_items is None:
        prefixes.append(APP_HOOK_KEY_PREFIX)
    named = report.get("unevaluated")
    if include_hooks and isinstance(named, list):
        prefixes.extend(str(p) for p in named if str(p) not in prefixes)
    return prefixes


def deploy_guard_observed_all_clean(
    env: Mapping[str, str] | None = None,
    *,
    hook_result_path: Path | None = None,
    keys: Sequence[str] = ALL_GUARD_KEYS,
    include_hooks: bool = True,
) -> bool:
    """True when every evaluated check passed and at least one check ran."""
    report = load_deploy_guard_report(env)
    checks = report.get("checks") if isinstance(report.get("checks"), Mapping) else {}
    hook_items = (
        _load_hook_results(env, hook_result_path=hook_result_path)
        if include_hooks
        else None
    )
    relevant = any(isinstance(checks.get(key), Mapping) for key in keys)
    if not relevant and hook_items is None:
        return False
    return not deploy_guard_confirmed_finding_pairs(
        env,
        hook_result_path=hook_result_path,
        keys=keys,
        include_hooks=include_hooks,
    )


# -- Vault self-refresh audit report ------------------------------------------

VAULT_REPORT_ENV = "VAULT_SELF_REFRESH_AUDIT_REPORT"
CAN_FAIL_BUT_REPORT_INFO = ("deployed-template",)


def vault_confirmed_finding_pairs(report: dict[str, Any]) -> list[tuple[str, str]]:
    """``(identity key, display line)`` per confirmed ``fail`` result (#962)."""
    return [
        (
            f"{r['service_id']}::{r['check_id']}",
            f"- {r['severity']} {r['service_id']}::{r['check_id']} - {r['summary']}",
        )
        for r in report["results"]
        if r["status"] == "fail"
    ]


def vault_unevaluated_keys(report: dict[str, Any]) -> list[str]:
    """Key prefixes of checks that reported ``info`` instead of pass/fail (#962)."""
    return [
        f"{r['service_id']}::{r['check_id']}"
        for r in report["results"]
        if r["status"] == "info" and r["check_id"] in CAN_FAIL_BUT_REPORT_INFO
    ]


def load_vault_report(env: Mapping[str, str]) -> dict[str, Any] | None:
    """Return the JSON report written by ``main_check()``, or None if missing/invalid."""
    path = (env.get(VAULT_REPORT_ENV) or "").strip()
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_vault_unevaluated(env: Mapping[str, str]) -> list[str]:
    """Return unevaluated prefixes from the last report, or ``[""]`` when unreadable."""
    path = (env.get(VAULT_REPORT_ENV) or "").strip()
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        if report["status"] == "pass":
            return vault_unevaluated_keys(report)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return [""]


# -- Secrets reconcile report -------------------------------------------------

SECRETS_DEFAULT_REPORT_PATH = "secrets-reconcile-report.json"
PAGING_FINDINGS = ("missing", "empty", "stale", "over_privileged", "error")


def _secrets_page_worthy(
    report: Mapping[str, Any],
) -> list[tuple[tuple[str, ...], str]]:
    """``(identity keys, display text)`` per page-worthy finding (#962)."""
    findings: list[tuple[tuple[str, ...], str]] = []
    for row in report.get("stores") or []:
        if row.get("ok"):
            continue
        parts = [f"{k}={row[k]}" for k in PAGING_FINDINGS if row.get(k)]
        if not parts:
            continue
        keys: list[str] = []
        for kind in PAGING_FINDINGS:
            held = row.get(kind)
            if not held:
                continue
            names = held if isinstance(held, (list, tuple, set)) else [""]
            keys += [
                f"store:{row.get('service')}:{row.get('env')}:{kind}:{name}"
                for name in sorted(str(name) for name in names)
            ]
        findings.append(
            (
                tuple(keys),
                f"- {row.get('service')} {row.get('env')}: {', '.join(parts)}",
            )
        )
    trend = report.get("capacity_trend") or {}
    for item in (report.get("capacity") or {}).get("items") or []:
        if item.get("level") == "exceeded":
            text = (
                f"- quota {item.get('name')} {item.get('used')}/{item.get('limit')} "
                f"per {item.get('window')} exceeded"
            )
            if trend.get("name") == item.get("name") and trend.get("rendered"):
                text += f"\n  {trend['rendered']}"
            findings.append(((f"quota:{item.get('name')}:{item.get('window')}",), text))
    return findings


def secrets_page_worthy_summary(report: Mapping[str, Any]) -> str:
    """Findings worth a page, or ''."""
    return "\n".join(text for _keys, text in _secrets_page_worthy(report))


def secrets_page_worthy_keys(report: Mapping[str, Any]) -> list[str]:
    """Identity keys of page-worthy findings (#962)."""
    return [key for keys, _text in _secrets_page_worthy(report) for key in keys]


def secrets_unevaluated_prefixes(report: Mapping[str, Any]) -> list[str]:
    """Key prefixes of what this report did not observe (#962)."""
    if report.get("transport_error") or not isinstance(report.get("stores"), list):
        return [""]
    prefixes: list[str] = []
    if not isinstance(report.get("capacity"), Mapping):
        prefixes.append("quota:")
    prefixes += [
        f"store:{row.get('service')}:{row.get('env')}:"
        for row in report["stores"]
        if row.get("note")
    ]
    return prefixes


def secrets_report_path(env: Mapping[str, str]) -> Path:
    return Path(env.get("SECRETS_RECONCILE_REPORT") or SECRETS_DEFAULT_REPORT_PATH)


def load_secrets_report(env: Mapping[str, str]) -> dict[str, Any]:
    path = secrets_report_path(env)
    if not path.exists():
        return {"ok": False, "transport_error": f"no report at {path}"}
    return json.loads(path.read_text(encoding="utf-8"))
