#!/usr/bin/env python3
"""Audit watchdog signal ownership against live code-owned configs.

Also enforces (#425 T5) the optional-but-if-present-mandatory `{tier, type}`
declaration on each signal, and, for `type: alert` signals, a structured
debounce (`consecutive_failures` + `renotify_window_sec`) -- see
_validate_tier_and_type() and the YAML inventory's header comment for the
full rule and rationale.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.core.registry import service_id_for_component  # noqa: E402

INVENTORY = ROOT / "docs/ssot/watchdog-signals.yaml"
WRANGLER = ROOT / "cloudflare/infra-watchdog/wrangler.toml"
OUT_OF_BAND = ROOT / "common/observability/out_of_band_watchdog.py"

VALID_OWNERS = {"internal", "cloudflare", "github", "signoz", "excluded", "self"}

# #425 T5: the four cadence tiers + two signal types from ops.observability.md §2
# (the SSOT law landed by #425 T1/#426). `tier`/`type` are OPTIONAL on a signal
# (backfilling every existing entry is #425 T2's classify job, not this gate's) --
# but once a signal declares either, both are required and must be internally
# consistent, and declaring `type: alert` pulls in the mandatory debounce fields
# below. See _validate_inventory() and the YAML header comment for the full rule.
VALID_TIERS = {"minute", "hour", "day", "month"}
VALID_TYPES = {"alert", "report"}
# Cross-cutting invariant (ops.observability.md §2): tiers <= hour are event-driven
# ALERTs, tiers >= day are time-driven REPORTs. The alert/report boundary IS the
# day line -- there is no such thing as an hourly report or a monthly alert.
ALERT_TIERS = {"minute", "hour"}
REPORT_TIERS = {"day", "month"}
# #902: which layer each owner pages from. `self` signals page from their own
# code path, which may run on the VPS or in a GitHub job, so they declare it.
VALID_LAYERS = {"vps", "cloudflare", "github"}
LAYER_OF_OWNER = {
    "internal": "vps",
    "cloudflare": "cloudflare",
    "github": "github",
    "signoz": "vps",
}
PHASE_REF = re.compile(r"^#\d+$")


def run_audit_cli(audit_fn, pass_message: str) -> int:
    errors = audit_fn()
    if errors:
        for err in errors:
            print(f"ERROR: {err}")
        return 1
    print(pass_message)
    return 0


def main() -> int:
    return run_audit_cli(audit, "watchdog consistency audit passed")


def audit() -> list[str]:
    inventory = _load_inventory()
    signals = inventory.get("signals", [])
    errors: list[str] = []
    errors.extend(_validate_inventory(signals))
    errors.extend(_validate_layers(inventory, signals))
    errors.extend(_vps_public_route_errors(signals))
    errors.extend(_condition_errors(inventory, signals))

    internal_specs = _compose_probe_specs()
    prod_internal_specs = _compose_probe_specs(env="production")
    staging_internal_specs = _compose_probe_specs(env="staging")
    worker_targets, worker_heartbeats, worker_identities = _worker_keys()
    github_signals = _github_signal_names()

    expected_internal = _signals_by_owner(signals, "internal")
    expected_cloudflare = _signals_by_owner(signals, "cloudflare")
    expected_github = _signals_by_owner(signals, "github")
    expected_excluded = _signals_by_owner(signals, "excluded")

    specs_by_env = {
        "production": prod_internal_specs,
        "staging": staging_internal_specs,
    }
    errors.extend(
        _missing(
            "internal probe spec",
            {(signal["environment"], signal["signal"]) for signal in expected_internal},
            {
                (signal["environment"], name)
                for signal in expected_internal
                for name in specs_by_env.get(signal["environment"], internal_specs)
                if name == signal["signal"]
            },
        )
    )
    expected_internal_keys = {
        (signal["environment"], signal["signal"]) for signal in expected_internal
    }
    configured_internal_keys = {
        ("production", name) for name in prod_internal_specs
    } | {
        ("staging", name)
        for name in staging_internal_specs
        if not name.startswith("host-")
    }
    for key in sorted(configured_internal_keys - expected_internal_keys):
        errors.append(f"configured internal probe lacks inventory entry: {key}")

    for signal in expected_internal:
        name = signal["signal"]
        if name not in internal_specs:
            continue
        try:
            expected_service_id = service_id_for_component(
                signal["component"], signal=name
            )
        except ValueError as exc:
            errors.append(
                f"cannot resolve service identity for {signal['signal_id']}: {exc}"
            )
            continue
        if internal_specs[name] != expected_service_id:
            errors.append(
                f"internal probe service_id mismatch for {name}: "
                f"expected {expected_service_id}, got {internal_specs[name] or 'missing'}"
            )

    cloudflare_expected_keys = {
        (signal["environment"], signal["signal"])
        for signal in expected_cloudflare
        if signal["signal"].endswith("public-route")
    }
    heartbeat_expected_keys = {
        (signal["environment"], signal["signal"])
        for signal in expected_cloudflare
        if not signal["signal"].endswith("public-route")
    }
    errors.extend(
        _missing("Cloudflare Worker target", cloudflare_expected_keys, worker_targets)
    )
    errors.extend(
        _missing(
            "Cloudflare Worker heartbeat", heartbeat_expected_keys, worker_heartbeats
        )
    )

    configured_cloudflare = worker_targets | worker_heartbeats
    inventory_cloudflare = cloudflare_expected_keys | heartbeat_expected_keys
    for key in sorted(configured_cloudflare - inventory_cloudflare):
        errors.append(f"configured Cloudflare signal lacks inventory entry: {key}")
    for signal in expected_cloudflare:
        key = (signal["environment"], signal["signal"])
        try:
            expected_service_id = service_id_for_component(
                signal["component"], signal=signal["signal"]
            )
        except ValueError:
            continue
        if worker_identities.get(key) != expected_service_id:
            errors.append(
                f"Cloudflare signal service_id mismatch for {key}: expected "
                f"{expected_service_id}, got {worker_identities.get(key) or 'missing'}"
            )

    for signal in expected_github:
        if signal["signal"] not in github_signals:
            errors.append(f"missing GitHub watchdog signal: {signal['signal']}")
    for name in sorted(
        github_signals - {signal["signal"] for signal in expected_github}
    ):
        errors.append(
            f"configured GitHub watchdog signal lacks inventory entry: {name}"
        )

    for signal in expected_excluded:
        key = (signal["environment"], signal["signal"])
        if not signal.get("exclusion_reason") or not signal.get(
            "revalidation_condition"
        ):
            errors.append(f"excluded signal lacks reason or revalidation: {key}")
        if key in configured_cloudflare:
            errors.append(f"excluded signal is still configured in Cloudflare: {key}")

    if not worker_targets:
        errors.append("effective Cloudflare Worker target list is empty")
    if not worker_heartbeats:
        errors.append("effective Cloudflare Worker heartbeat list is empty")

    return errors


def _validate_inventory(signals: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    seen_ids: set[str] = set()
    required = {"signal_id", "environment", "component", "signal", "primary_owner"}
    for signal in signals:
        missing = required - set(signal)
        if missing:
            errors.append(f"signal missing fields {sorted(missing)}: {signal}")
        signal_id = str(signal.get("signal_id", ""))
        if signal_id in seen_ids:
            errors.append(f"duplicate signal_id: {signal_id}")
        seen_ids.add(signal_id)
        owner = signal.get("primary_owner")
        if owner not in VALID_OWNERS:
            errors.append(f"invalid primary_owner for {signal_id}: {owner}")
        try:
            if owner != "signoz":  # a rule carries its own service_id
                service_id_for_component(
                    str(signal.get("component", "")),
                    signal=str(signal.get("signal", "")),
                )
        except ValueError as exc:
            errors.append(f"unresolvable service identity for {signal_id}: {exc}")
        errors.extend(_validate_tier_and_type(signal, signal_id))
    return errors


def _validate_layers(
    inventory: dict[str, Any], signals: list[dict[str, Any]]
) -> list[str]:
    """#902: every failure class is paged by exactly one layer.

    A paging signal (anything not `type: report`) outside its class's pager
    layer is an error unless `relayering_debt` lists it with the phase issue
    that fixes it; a debt entry that is no longer a violation is an error too,
    so the list can only shrink together with the work.
    """
    classes = inventory.get("failure_classes") or {}
    if not classes:
        return ["failure_classes is missing or empty"]
    errors: list[str] = []
    for name, spec in classes.items():
        if (spec or {}).get("pager") not in VALID_LAYERS:
            errors.append(
                f"failure class {name}: pager must be one of {sorted(VALID_LAYERS)}"
            )
    debt: dict[str, dict[str, Any]] = {}
    for entry in inventory.get("relayering_debt") or []:
        signal_id = str(entry.get("signal_id", ""))
        if not PHASE_REF.match(str(entry.get("phase", ""))) or not entry.get("reason"):
            errors.append(
                f"relayering_debt {signal_id}: needs a phase issue (#N) and a reason"
            )
        debt[signal_id] = entry

    violations: set[str] = set()
    for signal in signals:
        owner = signal.get("primary_owner")
        signal_id = str(signal.get("signal_id", ""))
        if owner == "excluded":
            continue
        # Internal entries are rendered from ProbeFacet/SignalFacet (#543): all
        # of them are in-band service checks on the VPS.
        failure_class = signal.get("failure_class") or (
            "service-health" if owner == "internal" else None
        )
        if failure_class not in classes:
            errors.append(
                f"{signal_id}: unknown or missing failure_class {failure_class!r}"
            )
            continue
        if owner == "self":
            layer = signal.get("layer")
            if layer not in VALID_LAYERS:
                errors.append(
                    f"{signal_id}: self-owned signals declare layer in {sorted(VALID_LAYERS)}"
                )
                continue
        else:
            layer = LAYER_OF_OWNER.get(str(owner))
            if "layer" in signal and signal["layer"] != layer:
                errors.append(
                    f"{signal_id}: layer follows primary_owner {owner!r}; drop the field"
                )
        if signal.get("type") == "report" and not signal.get("pages", False):
            continue
        pager = classes[failure_class]["pager"]
        if layer != pager:
            violations.add(signal_id)
            if signal_id not in debt:
                errors.append(
                    f"{signal_id}: pages {failure_class} from the {layer} layer, but "
                    f"{failure_class} is paged only by {pager} (one pager per failure class)"
                )
    for signal_id in sorted(set(debt) - violations):
        errors.append(
            f"relayering_debt {signal_id} is no longer a violation; remove the entry"
        )
    return errors


def _condition_errors(
    inventory: dict[str, Any], signals: list[dict[str, Any]]
) -> list[str]:
    """One source pages each condition.

    ``conditions`` names the signals that watch one real-world condition. At most one
    of them may page (type alert); the others report or are excluded. A condition with
    two pagers fails. ``signoz_conditions`` adds a SigNoz rule row to its condition while
    the rule file holds the rule.
    """
    by_id = {str(signal.get("signal_id")): signal for signal in signals}
    errors: list[str] = []
    members: dict[str, list[str]] = {
        str(name): [str(i) for i in (spec or {}).get("signals") or []]
        for name, spec in (inventory.get("conditions") or {}).items()
    }
    for rule, condition in (inventory.get("signoz_conditions") or {}).items():
        for signal_id, signal in by_id.items():
            if signal.get("primary_owner") == "signoz" and signal.get("signal") == rule:
                members.setdefault(str(condition), []).append(signal_id)
    for name, ids in members.items():
        pagers = []
        for signal_id in ids:
            signal = by_id.get(signal_id)
            if signal is None:
                errors.append(f"condition {name}: unknown signal {signal_id}")
            elif signal.get("primary_owner") != "excluded" and (
                signal.get("type") == "alert"
                or (signal.get("type") == "report" and signal.get("pages", False))
            ):
                pagers.append(signal_id)
        if len(pagers) > 1:
            owners = sorted(
                f"{by_id[signal_id]['primary_owner']}:{signal_id}"
                for signal_id in pagers
            )
            errors.append(f"condition {name} has {len(pagers)} paging owners: {owners}")
    return errors


def _signoz_signal_entries() -> list[dict[str, Any]]:
    """One ``primary_owner: signoz`` signal per SigNoz alert rule in the rule files.

    The rule files are the source: a rule needs no handwritten row, and a rule cannot
    exist outside the registry. A domain package may not import the flat loader
    ``common.observability_dashboards`` (``test_import_boundaries.py``), so this reads
    the files like ``common/core/service_identity_audit.py`` does;
    ``test_signoz_rows_derive_from_every_alert_rule`` holds the two readers together.
    Every rule pages through the bridge from the VPS.
    """
    from common.alerting.delivery import is_report_only_environment
    from common.alerting.standard_rules import (
        ENVIRONMENTS,
        expand_rules,
        standard_rules,
    )

    catalogs: list[dict[str, Any]] = [{"rules": list(standard_rules())}]
    for path in sorted(ROOT.glob("**/alert_rules.json")):
        relative = path.relative_to(ROOT)
        if relative.parts[0] == "repos" or any(
            part.startswith(".") for part in relative.parts
        ):
            continue
        catalogs.append(json.loads(path.read_text(encoding="utf-8")))

    entries: list[dict[str, Any]] = []
    for data in catalogs:
        # No top-level `environment`: the loader expands the catalog for each one.
        declared = str(data.get("environment") or "")
        for environment in (declared,) if declared else ENVIRONMENTS:
            report_only = is_report_only_environment(environment)
            rules = data.get("rules") or []
            for rule in rules if declared else expand_rules(rules, environment):
                name = str(rule["alert_name"])
                entries.append(
                    {
                        "signal_id": f"{environment}.{name}.signoz",
                        "environment": environment,
                        "component": str(
                            rule.get("service_id") or data.get("service_id")
                        ),
                        "signal": name,
                        "primary_owner": "signoz",
                        "failure_class": "service-health",
                        "severity": str(rule.get("severity") or "warning"),
                        # Staging never pages (#904): the bridge sends it as a report.
                        "tier": "day" if report_only else "minute",
                        "type": "report" if report_only else "alert",
                        "consecutive_failures": 1,
                        "renotify_window_sec": 0,
                    }
                )
    return entries


def _vps_public_route_errors(signals: list[dict[str, Any]]) -> list[str]:
    """#904: a VPS-owned public-route entry must be a probe the facets render.

    The in-band probe runner pages these routes from PublicRouteFacet
    declarations; the registry entry only records that ownership. An entry
    for a route no facet renders in its environment, or at another severity,
    would be ownership recorded for nothing.
    """
    rendered = _vps_public_routes()
    errors: list[str] = []
    # #921: the orphan check below keys on the `-public-route` suffix, so a
    # facet named outside that contract would escape it; name it or fail here.
    for environment, name in sorted(rendered):
        if not name.endswith("-public-route"):
            errors.append(
                f"public-route probe {name} ({environment}) must be named "
                f"'*-public-route' (common/observability/probe_specs.py naming contract)"
            )
    for signal in signals:
        if signal.get("primary_owner") != "self" or signal.get("layer") != "vps":
            continue
        name = str(signal.get("signal", ""))
        if not name.endswith("-public-route"):
            continue
        key = (str(signal.get("environment", "")), name)
        signal_id = signal.get("signal_id")
        if key not in rendered:
            errors.append(
                f"VPS public-route signal {signal_id} is not rendered by any "
                f"PublicRouteFacet in {key[0]}"
            )
        elif signal.get("severity") != rendered[key]:
            errors.append(
                f"VPS public-route signal {signal_id}: severity "
                f"{signal.get('severity')!r}, but the facet renders {rendered[key]!r}"
            )
    return errors


def _vps_public_routes() -> dict[tuple[str, str], str]:
    """(environment, probe name) -> severity of every in-band public-route probe."""
    from common.observability.probe_specs import render_public_route_spec_text

    routes: dict[tuple[str, str], str] = {}
    for environment in ("production", "staging"):
        # the domain only shapes the URLs, which this check does not read
        text = render_public_route_spec_text(environment, "example.invalid")
        for line in text.splitlines():
            fields = [field.strip() for field in line.split("|")]
            if len(fields) > 4 and fields[0]:
                routes[(environment, fields[0])] = fields[4]
    return routes


def _validate_tier_and_type(signal: dict[str, Any], signal_id: str) -> list[str]:
    """#425 T5: enforce the `{tier, type}` declaration and, for alerts, its debounce.

    `tier`/`type` are optional per-signal (see the module-level comment for why),
    so a signal that declares neither is left alone -- that is #425 T2's backlog,
    not a failure here. But once EITHER is declared, both must be present, both
    must be valid, and they must agree with the alert<=hour/report>=day invariant.

    For `type: alert` specifically, this also enforces the debounce/threshold this
    issue's comment thread calls out as the actual point of T5: "an alert-tier
    check must declare not only {tier, type} but, for type=alert, a
    debounce/threshold = what distinguishes a real failure from a transient
    blip." `container_breakdown_watch.py` (#475) and the route-canary's single-shot
    30s-timeout page (also #425) are the two concrete incidents this line is
    closing -- both were exactly a check with no declared debounce paging on a
    transient blip.
    """
    tier = signal.get("tier")
    type_ = signal.get("type")
    if tier is None and type_ is None:
        return []

    errors: list[str] = []
    if tier is None or type_ is None:
        errors.append(
            f"{signal_id}: tier and type must be declared together "
            f"(got tier={tier!r}, type={type_!r})"
        )
        return errors

    tier_valid = tier in VALID_TIERS
    type_valid = type_ in VALID_TYPES
    if not tier_valid:
        errors.append(
            f"{signal_id}: invalid tier {tier!r} (must be one of {sorted(VALID_TIERS)})"
        )
    if not type_valid:
        errors.append(
            f"{signal_id}: invalid type {type_!r} (must be one of {sorted(VALID_TYPES)})"
        )
    if not (tier_valid and type_valid):
        return errors

    if type_ == "alert" and tier not in ALERT_TIERS:
        errors.append(
            f"{signal_id}: type=alert requires tier in {sorted(ALERT_TIERS)} "
            f"(#425 cross-cutting invariant: alert/report boundary is the day "
            f"line), got tier={tier!r}"
        )
    if type_ == "report" and tier not in REPORT_TIERS:
        errors.append(
            f"{signal_id}: type=report requires tier in {sorted(REPORT_TIERS)} "
            f"(#425 cross-cutting invariant: alert/report boundary is the day "
            f"line), got tier={tier!r}"
        )

    if type_ == "alert":
        consecutive_failures = signal.get("consecutive_failures")
        if (
            not isinstance(consecutive_failures, int)
            or isinstance(consecutive_failures, bool)
            or consecutive_failures < 1
        ):
            errors.append(
                f"{signal_id}: type=alert requires an int consecutive_failures >= 1 "
                f"(the debounce that distinguishes a real failure from a transient "
                f"blip -- #425 T5 / #475 / #531), got {consecutive_failures!r}"
            )
        # 0 is a declaration, not an absence: "never re-page an unchanged incident
        # on a timer" (#475 for the breakdown watcher, #903 for the probe runner) —
        # the incident re-pages on a change and a daily REPORT digest carries it.
        renotify_window_sec = signal.get("renotify_window_sec")
        if (
            not isinstance(renotify_window_sec, int)
            or isinstance(renotify_window_sec, bool)
            or renotify_window_sec < 0
        ):
            errors.append(
                f"{signal_id}: type=alert requires an int renotify_window_sec >= 0 "
                f"seconds, 0 = never re-page on a timer (#425 T5 / #475 / #531), "
                f"got {renotify_window_sec!r}"
            )
    return errors


def _signals_by_owner(
    signals: list[dict[str, Any]], owner: str
) -> list[dict[str, Any]]:
    return [signal for signal in signals if signal.get("primary_owner") == owner]


def _missing(
    label: str, expected: set[tuple[str, str]], actual: set[tuple[str, str]]
) -> list[str]:
    return [f"missing {label}: {key}" for key in sorted(expected - actual)]


def _load_inventory() -> dict[str, Any]:
    """The YAML (cross-plane, handwritten) + the derived internal plane (#543).

    `primary_owner: internal` entries are generated from each service's
    ProbeFacet/SignalFacet declarations, so the internal set-equality and
    identity checks in audit() hold by construction; what this gate still
    buys on the internal plane is _validate_inventory()'s tier/type/debounce
    enforcement over the DERIVED entries — a deploy.py declaring a bad
    SignalFacet fails CI here.
    """
    from common.observability.signal_entries import render_internal_signal_entries

    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    handwritten = inventory.get("signals", [])
    stray = [
        s["signal_id"] for s in handwritten if s.get("primary_owner") == "internal"
    ]
    if stray:
        raise ValueError(
            f"handwritten `primary_owner: internal` entries in {INVENTORY.name}: "
            f"{stray} — the internal plane is derived from ProbeFacet/SignalFacet "
            f"declarations (#543); declare facets on the service's deploy.py instead"
        )
    stray = [s["signal_id"] for s in handwritten if s.get("primary_owner") == "signoz"]
    if stray:
        raise ValueError(
            f"handwritten `primary_owner: signoz` entries in {INVENTORY.name}: "
            f"{stray} -- the rows derive from the SigNoz alert rule files"
        )
    inventory["signals"] = (
        handwritten + render_internal_signal_entries() + _signoz_signal_entries()
    )
    return inventory


def _compose_probe_specs(*, env: str | None = None) -> dict[str, str]:
    """Probe name -> service_id of the internal probe set.

    #541 cutover: the specs are no longer a compose.yaml literal — they are
    rendered from each service's ProbeFacet declarations via the registry, so
    this audit reads the same single derivation the deploy renders from."""
    from common.observability.probe_specs import render_probe_spec_text

    specs: dict[str, str] = {}
    for line in render_probe_spec_text(env=env).splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        fields = [field.strip() for field in line.split("|")]
        specs[fields[0]] = fields[7] if len(fields) > 7 else ""
    return specs


def _worker_keys() -> tuple[
    set[tuple[str, str]], set[tuple[str, str]], dict[tuple[str, str], str]
]:
    config = tomllib.loads(WRANGLER.read_text(encoding="utf-8"))
    vars_config = config.get("vars", {})
    targets = json.loads(vars_config.get("WATCHDOG_TARGETS_JSON", "[]"))
    heartbeats = json.loads(vars_config.get("WATCHDOG_HEARTBEATS_JSON", "[]"))
    target_keys = {(target["environment"], target["name"]) for target in targets}
    heartbeat_keys = {
        (heartbeat["environment"], heartbeat["name"]) for heartbeat in heartbeats
    }
    identities = {
        (item["environment"], item["name"]): str(item.get("service_id", ""))
        for item in targets + heartbeats
    }
    return target_keys, heartbeat_keys, identities


def _github_signal_names() -> set[str]:
    module = _load_module("out_of_band_watchdog", OUT_OF_BAND)
    http_targets = module.parse_http_targets("")
    ssh_targets = module.parse_ssh_targets("")
    names = {target.name for target in http_targets}
    names.update(target.name for target in ssh_targets)
    names.add(module.WORKER_STATUS_CHECK)
    names.add(module.DOKPLOY_STATUS_CHECK)
    names.add(module.ESTATE_SCHEDULER_LIVENESS_CHECK)
    names.add(module.SCHEDULED_JOB_START_CHECK)
    names.update(name for name, _ in module.BACKUP_CHECKS)
    names.add(module.RESTORE_REHEARSAL_CHECK)
    return names


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    raise SystemExit(main())
