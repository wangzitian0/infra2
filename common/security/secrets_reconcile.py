#!/usr/bin/env python3
"""Reconcile service Vault stores against manifests and verify capacity quotas."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import shlex
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # runnable as a script

from common.observability.capacity import (
    CLOUDFLARE_FREE_TIER,
    CapacityReading,
    CapacityReport,
    cloudflare_readings,
    evaluate,
)
from common.security.backends import OnePasswordBackend, SecretsError, vault_path

from common.security.registry import SERVICES, Service  # noqa: E402
from common.security.supply import ONEPASSWORD_VAULT, resolver_for, vault_backend  # noqa: E402

# cloudflare/infra-watchdog/wrangler.toml; the token is the worker's own API token.
CLOUDFLARE_ACCOUNT = "6e27b6853de0131bea033d235e0a1139"
CLOUDFLARE_TOKEN_ITEM = ("bootstrap/cloudflare-worker", "CLOUDFLARE_WORKER_API_TOKEN")
# The reading whose daily trend the report carries: the free tier's tightest quota and
# the one the watchdog has tripped (#616; 1198 and 1157 puts on 2026-09-15/16).
TREND_READING = "cloudflare.kv.write"
TREND_DAYS = 7  # complete UTC days before today; today so far is appended
FINDING_KEYS = ("missing", "empty", "unclassified", "stale", "over_privileged", "error")
# The object store's own service: every environment's root credential lives here, and
# nowhere else. #677: three application paths held it, so finance_report could read and
# delete every bucket on the production instance.
MINIO_SERVICE = ("platform", "minio")


def _digest(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def over_privileged(
    documents: Mapping[str, Mapping[str, str]],
    root_credentials: Mapping[str, Mapping[str, str]],
) -> dict[str, list[str]]:
    """Return stores holding credentials matching the object store root account."""
    passwords = {
        _digest(creds.get("root_password", "")): env
        for env, creds in root_credentials.items()
        if creds.get("root_password")
    }
    users = {creds.get("root_user", "") for creds in root_credentials.values()} - {""}
    findings: dict[str, list[str]] = {}
    for coordinate, document in documents.items():
        service = coordinate.partition("|")[0]
        if service == "/".join(MINIO_SERVICE):
            continue  # the object store legitimately holds its own root credential
        hits = sorted(
            key
            for key, value in document.items()
            if isinstance(value, str)
            and value
            and (
                _digest(value) in passwords
                or (key.endswith("ACCESS_KEY") and value in users)
            )
        )
        if hits:
            findings[coordinate] = hits
    return findings


def _not_yet_in_production_ids() -> frozenset[str]:
    """Service IDs whose deploy.py marks ``not_yet_in_production = True``."""
    try:
        from common.core.registry import service_attrs

        return frozenset(
            service_id
            for service_id, meta in service_attrs().items()
            if meta.not_yet_in_production
        )
    except Exception:
        return frozenset()


def _error_row(service: Service, env: str, error: Exception | str) -> dict[str, object]:
    return {
        "service": service.id,
        "env": env,
        "missing": [],
        "empty": [],
        "unclassified": [],
        "stale": [],
        "error": str(error),
        "ok": False,
    }


def reconcile_stores(
    *,
    services: Iterable[Service] = SERVICES,
    environments: tuple[str, ...] | None = None,
    store=None,
    human=None,
) -> list[dict[str, object]]:
    """One row per fixed service × environment; previews read another environment."""
    store = store or vault_backend()
    human = human if human is not None else OnePasswordBackend(ONEPASSWORD_VAULT)
    not_in_prod = _not_yet_in_production_ids()
    rows: list[dict[str, object]] = []
    documents: dict[str, Mapping[str, str]] = {}
    root_credentials: dict[str, Mapping[str, str]] = {}
    for service in services:
        if service.preview:
            continue
        allowed_envs = (
            tuple(e for e in service.environments if e != "production")
            if service.id in not_in_prod
            else service.environments
        )
        target_envs = (
            tuple(e for e in allowed_envs if e in environments)
            if environments is not None
            else allowed_envs
        )
        for env in target_envs:
            resolver = resolver_for(service, env, store=store, human=human)
            note = ""
            held: Mapping[str, str] = {}
            try:
                held = store.read(vault_path(service.project, env, service.service))
            except SecretsError as error:
                if (service.project, service.service) == MINIO_SERVICE:
                    root_credentials[env] = {}
                documents[f"{service.id}|{env}"] = {}
                rows.append(_error_row(service, env, error))
                continue
            if (service.project, service.service) == MINIO_SERVICE:
                root_credentials[env] = held
            try:
                report = resolver.reconcile()
            except SecretsError as error:
                resolver.human = None
                try:
                    report = resolver.reconcile()
                    note = f"1Password unavailable: {error}"
                except SecretsError as store_error:
                    documents[f"{service.id}|{env}"] = held
                    rows.append(_error_row(service, env, store_error))
                    continue
            data = report.to_dict()
            # Operator-only keys are declared in the registry, not in the manifest (the
            # template must not render them): documented, not unknown.
            documents[f"{service.id}|{env}"] = held
            data["unclassified"] = [
                key
                for key in data.get("unclassified", [])
                if key not in service.store_only_keys
            ]
            row: dict[str, object] = {
                "service": service.id,
                "env": env,
                **data,
                "ok": not any(data.get(key) for key in FINDING_KEYS),
            }
            if note:
                row["note"] = note
            rows.append(row)
    for coordinate, keys in over_privileged(documents, root_credentials).items():
        service_id, _, env = coordinate.partition("|")
        for row in rows:
            if (row["service"], row["env"]) == (service_id, env):
                row["over_privileged"] = keys
                row["ok"] = False
    return rows


def cloudflare_token(human=None) -> str:
    """The worker's own API token (analytics read), from 1Password."""
    human = human if human is not None else OnePasswordBackend(ONEPASSWORD_VAULT)
    token = human.read(CLOUDFLARE_TOKEN_ITEM[0]).get(CLOUDFLARE_TOKEN_ITEM[1], "")
    if not token:
        raise SecretsError(
            f"{CLOUDFLARE_TOKEN_ITEM[0]} lacks {CLOUDFLARE_TOKEN_ITEM[1]}"
        )
    return token


def capacity_report(
    *,
    human=None,
    day: dt.date | None = None,
    readings: Callable[[], object] | None = None,
) -> CapacityReport:
    """Yesterday's Cloudflare usage against the free tier; the token comes from 1Password."""
    if readings is None:
        token = cloudflare_token(human)
        day = day or (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1))

        def readings():
            return cloudflare_readings(account=CLOUDFLARE_ACCOUNT, token=token, day=day)

    return evaluate(CLOUDFLARE_FREE_TIER, readings())


def reading_trend(
    readings_for: Callable[[dt.date], Iterable[CapacityReading]],
    *,
    today: dt.date,
    name: str = TREND_READING,
    days: int = TREND_DAYS,
) -> list[dict[str, object]]:
    """Collect daily capacity readings across UTC days."""
    rows: list[dict[str, object]] = []
    for offset in range(days, -1, -1):
        day = today - dt.timedelta(days=offset)
        readings = tuple(readings_for(day))
        used = (
            next((r.used for r in readings if r.name == name), 0) if readings else None
        )
        rows.append({"date": day.isoformat(), "used": used, "partial": offset == 0})
    return rows


def render_trend(trend: Mapping[str, object]) -> str:
    """One line: ``cloudflare.kv.write/day (limit 1000; ! = over): 09-15 1198! · …``."""
    cells = []
    for row in trend["days"]:
        used = row["used"]
        value = "?" if used is None else str(used)
        if used is not None and used >= trend["limit"]:
            value += "!"
        if row["partial"]:
            value += " so far"
        cells.append(f"{str(row['date'])[5:]} {value}")
    return f"{trend['name']}/day (limit {trend['limit']}; ! = over): " + " · ".join(
        cells
    )


def capacity_section(
    *,
    human=None,
    today: dt.date | None = None,
    fetch: Callable[[dt.date], Iterable[CapacityReading]] | None = None,
) -> tuple[CapacityReport, dict[str, object] | None, str | None]:
    """Evaluate free-tier capacity and daily trends."""
    today = today or dt.datetime.now(dt.UTC).date()
    if fetch is None:
        token = cloudflare_token(human)

        def fetch(day: dt.date) -> Iterable[CapacityReading]:
            return cloudflare_readings(account=CLOUDFLARE_ACCOUNT, token=token, day=day)

    cache: dict[dt.date, tuple[CapacityReading, ...]] = {}

    def readings_for(day: dt.date) -> tuple[CapacityReading, ...]:
        if day not in cache:
            cache[day] = tuple(fetch(day))
        return cache[day]

    yesterday = today - dt.timedelta(days=1)
    report = capacity_report(readings=lambda: readings_for(yesterday))
    limit = next(
        item.limit for item in CLOUDFLARE_FREE_TIER if item.name == TREND_READING
    )
    try:
        days = reading_trend(readings_for, today=today)
    except Exception as error:  # noqa: BLE001 - the verdict above still stands
        return report, None, str(error)
    trend: dict[str, object] = {"name": TREND_READING, "limit": limit, "days": days}
    trend["rendered"] = render_trend(trend)
    return report, trend, None


def findings(row: dict[str, object]) -> str:
    return ", ".join(f"{key}={row[key]}" for key in FINDING_KEYS if row.get(key))


def render(
    rows: list[dict[str, object]],
    capacity: CapacityReport | None,
    capacity_error: str | None = None,
    trend: Mapping[str, object] | None = None,
    trend_error: str | None = None,
) -> str:
    bad = [row for row in rows if not row["ok"]]
    lines = [f"secrets reconcile: {len(rows) - len(bad)} ok, {len(bad)} with findings"]
    for row in bad:
        suffix = f" ({row['note']})" if row.get("note") else ""
        lines.append(f"  {row['service']} {row['env']}: {findings(row)}{suffix}")
    if capacity_error:
        lines.append(f"capacity: unavailable ({capacity_error})")
    elif capacity is not None:
        hot = capacity.at_level("warn", "exceeded")
        lines.append(
            "capacity: ok"
            if not hot
            else "capacity: "
            + ", ".join(
                f"{i.name} {i.used}/{i.limit}/{i.window} {i.level}" for i in hot
            )
        )
    if trend:
        lines.append(f"  {trend['rendered']}")
    elif trend_error:
        lines.append(f"  {TREND_READING}/day trend unavailable ({trend_error})")
    return "\n".join(lines)


def build_report(
    *,
    with_capacity: bool = True,
    environments: tuple[str, ...] | None = None,
) -> dict[str, object]:
    rows = (
        reconcile_stores()
        if environments is None
        else reconcile_stores(environments=environments)
    )
    capacity: CapacityReport | None = None
    capacity_error: str | None = None
    trend: dict[str, object] | None = None
    trend_error: str | None = None
    if with_capacity:
        try:
            capacity, trend, trend_error = capacity_section()
        except Exception as error:  # noqa: BLE001 - a quota read must not hide store drift
            capacity_error = str(error)
    exceeded = bool(capacity and capacity.at_level("exceeded"))
    return {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "ok": all(row["ok"] for row in rows) and not exceeded,
        "stores": rows,
        "capacity": capacity.to_dict() if capacity else None,
        "capacity_error": capacity_error,
        "capacity_trend": trend,
        "capacity_trend_error": trend_error,
        "rendered": render(rows, capacity, capacity_error, trend, trend_error),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--no-capacity", action="store_true", help="skip the quota readings"
    )
    parser.add_argument(
        "--env",
        action="append",
        dest="environments",
        help="restrict reconcile to one environment (repeatable)",
    )
    args = parser.parse_args(argv)
    envs = tuple(args.environments) if args.environments else None
    report = build_report(with_capacity=not args.no_capacity, environments=envs)
    print(json.dumps(report, indent=1) if args.json else report["rendered"])
    return 0 if report["ok"] else 1


def remote_script_for_env(target_env: str, *, with_capacity: bool) -> str:
    """Build shell command for docker-exec inside an environment runner container."""
    cap_flag = "" if with_capacity else " --no-capacity"
    cap_py = (
        "try:\n    cap, trend, trend_err = sr.capacity_section()\n"
        "except Exception as exc:\n    cap_err = str(exc)\n"
        if with_capacity
        else ""
    )
    fallback_py = (
        "import datetime as dt, json; "
        "from common.security import secrets_reconcile as sr; "
        "from common.security.registry import SERVICES; "
        f"envs = ({target_env!r},); "
        "svcs = tuple(s for s in SERVICES if not s.preview and set(s.environments) & set(envs)); "
        "rows = sr.reconcile_stores(services=svcs, environments=envs); "
        "cap = cap_err = trend = trend_err = None; "
        f"{cap_py}"
        "exceeded = bool(cap and cap.at_level('exceeded')); "
        "rep = {'generated_at': dt.datetime.now(dt.UTC).isoformat(timespec='seconds'), "
        "'ok': all(r['ok'] for r in rows) and not exceeded, 'stores': rows, "
        "'capacity': cap.to_dict() if cap else None, 'capacity_error': cap_err, "
        "'capacity_trend': trend, 'capacity_trend_error': trend_err, "
        "'rendered': sr.render(rows, cap, cap_err, trend, trend_err)}; "
        "print(json.dumps(rep, indent=1))"
    )
    return (
        "set -a; . /secrets/.env; set +a; cd /workspace/infra2 && "
        "if python3 tools/secrets_reconcile.py --help 2>&1 | grep -q -- --env; then "
        f"python3 tools/secrets_reconcile.py --json --env {shlex.quote(target_env)}{cap_flag}; "
        f"else python3 -c {shlex.quote(fallback_py)}; fi"
    )


def merge_remote_reports(
    reports_by_env: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Merge per-environment reconcile reports from separate runner containers."""
    transport_errors = [
        str(rep["transport_error"])
        for _env, rep in reports_by_env
        if rep.get("transport_error")
    ]
    if transport_errors:
        return {"ok": False, "transport_error": "; ".join(transport_errors)}
    stores_by_key: dict[tuple[Any, Any], dict[str, Any]] = {}
    for _env, rep in reports_by_env:
        for row in rep.get("stores") or []:
            stores_by_key[(row.get("service"), row.get("env"))] = row
    prod = reports_by_env[0][1]
    rendered = "\n".join(
        f"[{env}] {str(rep.get('rendered', '')).strip()}"
        for env, rep in reports_by_env
        if rep.get("rendered")
    )
    return {
        "generated_at": prod.get("generated_at"),
        "ok": all(bool(rep.get("ok")) for _env, rep in reports_by_env),
        "stores": list(stores_by_key.values()),
        "capacity": prod.get("capacity"),
        "capacity_error": prod.get("capacity_error"),
        "capacity_trend": prod.get("capacity_trend"),
        "capacity_trend_error": prod.get("capacity_trend_error"),
        "rendered": rendered,
    }


if __name__ == "__main__":
    sys.exit(main())
