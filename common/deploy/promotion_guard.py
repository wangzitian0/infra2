"""The production promotion guard: it reads stage records and refuses on any doubt (#1646).

``common/deploy/stage_record_reader.py`` is the generic record reader. This module applies it to one
question: may this tag go to production? The `pre` job of the release train calls
``require_upstream_post`` through ``tools/reconcile_iac_inputs.py``.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from common.core._sdk_wire import sdk_version_from_lock_text
from common.core.constants import APP_HEALTH_PATH, APP_HEALTHY_STATUS, APP_SOURCES
from common.deploy.canary_lines import (
    APP_SDK_RANGE,
    canary_lines,
    in_app_sdk_range,
    read_sdk_pin_verdicts,
)
from common.deploy.dependencies import matches_service_dependencies
from common.deploy.stage_record import CI_ENV
from common.deploy.stage_record_reader import (
    EXIT_UNREADABLE,
    open_url,
    read_record,
    staging_gates_verdict,
)
from common.deploy.stage_hooks import stage_hook_plan

STAGING_NIGHTLY_VERDICT_CHECKS: dict[str, tuple[str, ...]] = {
    "truealpha/app": (
        "output_invariants",
        "report_surface_proof",
        "macro_freshness",
        "market_data_freshness",
        "model_key_health",
        "research_cards",
        "nightly_backtest",
        "topt_baseline",
    ),
}


def _staging_health_url(service: str, repo_root: Path | None = None) -> str:
    """Derive the Staging health URL for ``service`` from ``harness/apps.yaml``."""
    from common.deploy.instance_names import app_row, instance_names

    apps_path = (
        repo_root / "harness" / "apps.yaml"
        if repo_root is not None
        else Path(__file__).resolve().parents[2] / "harness" / "apps.yaml"
    )
    host = instance_names(app_row(service, apps_path), "staging").host
    return f"https://{host}{APP_HEALTH_PATH}"


_STAGING_CRITICAL_VERDICT_PREFIXES = (
    "question_coverage@",
    "datahub_confidence_report@",
)
_STAGING_EXCLUDED_ROLLING_VERDICTS = frozenset({"job_run_health"})
_DEFAULT_STAGING_VERDICT_MAX_AGE_HOURS = 36.0
_EXTENDED_STAGING_VERDICT_MAX_AGE_HOURS = 144.0
_EXTENDED_STAGING_VERDICT_NAMES = frozenset(
    {"market_data_freshness", "nightly_backtest"}
)


def _canary_services_in_checkout(repo_root: Path | None = None) -> set[str]:
    """Canary App services defined in this checkout (``harness/apps.yaml``)."""
    services: set[str] = set()
    root = repo_root or Path(__file__).resolve().parents[2]
    apps_yaml = root / "harness" / "apps.yaml"
    if apps_yaml.is_file():
        try:
            from common.deploy.instance_names import load_app_rows

            services |= {
                f"{row.id}/app"
                for row in load_app_rows(apps_yaml)
                if row.release_line is not None
            }
        except (FileNotFoundError, ValueError):
            pass
    return services


def required_staging_gates(plan: Any, repo_root: Path | None = None) -> dict[str, str]:
    """``gate -> release tag`` of each App or Canary release this promotion carries (#1563).

    A Canary release needs the ``staging_gate`` of each Canary line of that release, read at
    the release tag, not in this checkout (#2239).
    """
    canary_services = _canary_services_in_checkout(repo_root)
    required = {
        svc: tag
        for svc in sorted(plan.selected)
        if svc in APP_SOURCES
        and svc not in canary_services
        and (tag := plan.app_release_tags.get(svc, ""))
    }
    canary_ref = str(getattr(plan, "canary_version_ref", "") or "").strip()
    changed_files = getattr(plan, "changed_files", ()) or ()
    platform_or_shared = any(
        svc in plan.selected or matches_service_dependencies(svc, changed_files)
        for svc in canary_services
    )
    if canary_ref and platform_or_shared:
        lines = (
            canary_lines(ref=canary_ref)
            if repo_root is None
            else canary_lines(repo_root, ref=canary_ref)
        )
        for line in lines:
            required[line.check("staging_gate")] = (
                plan.app_release_tags.get(line.service) or f"v{line.version}"
            )
    return required


def _not_yet_in_production_at_ref(
    service: str,
    repo_root: Path | None,
    ref: str,
    *,
    fallback_to_registry: bool = True,
) -> bool:
    """Read ``not_yet_in_production`` for ``service`` from ``ref``'s deploy.py via AST.

    Falls back to ``service_spec(service).not_yet_in_production`` only when ``fallback_to_registry``
    is True and the git ref cannot be read or carries no deploy.py for ``service`` (e.g. minimal
    test repos).
    """
    import ast

    from common.core.registry import _class_attr
    from common.deploy.contract import service_spec

    root = repo_root or Path(__file__).resolve().parents[2]
    layer, _, svc_name = service.partition("/")
    if ref and layer and svc_name:
        ls = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "--name-only", ref, f"{layer}/"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ls.returncode == 0:
            suffix = f".{svc_name}/deploy.py"
            deploy_rel = next(
                (p for p in sorted(ls.stdout.splitlines()) if p.endswith(suffix)),
                None,
            )
            if deploy_rel:
                shown = subprocess.run(
                    ["git", "-C", str(root), "show", f"{ref}:{deploy_rel}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if shown.returncode == 0:
                    try:
                        tree = ast.parse(shown.stdout)
                        return bool(_class_attr(tree, "not_yet_in_production") or False)
                    except SyntaxError:
                        pass
    if not fallback_to_registry:
        return False
    try:
        return service_spec(service).not_yet_in_production
    except (KeyError, ValueError):
        return False


def check_prod_canary_health(
    *,
    served_ref: str,
    repo_root: Path | None = None,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
) -> None:
    """Require the live production /api/health and canary verdict of each Canary line to pass.

    The lines are those of ``served_ref``, the release that production serves (#2239).
    """
    lines = (
        canary_lines(ref=served_ref)
        if repo_root is None
        else canary_lines(repo_root, ref=served_ref)
    )
    for line in lines:
        if _not_yet_in_production_at_ref(line.service, repo_root, served_ref):
            continue
        _check_prod_canary_url(
            f"https://{line.host('production')}{APP_HEALTH_PATH}", http_get=http_get
        )


def _check_prod_canary_url(
    url: str,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
) -> None:
    try:
        if http_get is not None:
            status, raw = http_get(url, 10.0)
        else:
            req = urllib.request.Request(
                url, headers={"User-Agent": "infra2-promotion-guard/1.0"}
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                status = int(resp.status)
                raw = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            f"::error::upstream_post refused: live prod canary {url} failed ({exc})"
        ) from exc
    if status != 200:
        raise SystemExit(
            f"::error::upstream_post refused: live prod canary {url} returned HTTP {status}"
        )
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise SystemExit(
            f"::error::upstream_post refused: live prod canary {url} returned invalid JSON ({exc})"
        ) from exc
    # The body status is the verdict (infra2-sdk#413). A todo from before the SDK health
    # route (the 4.15 and 4.16 lines) also reports `ok` and `canary.ok`: when a body has
    # them, they must be true too. Drop this branch when the last such line leaves the
    # App table.
    canary = body.get("canary") if isinstance(body, dict) else None
    legacy_unhealthy = isinstance(body, dict) and (
        ("ok" in body and body.get("ok") is not True)
        or (
            "canary" in body
            and (not isinstance(canary, dict) or canary.get("ok") is not True)
        )
    )
    if (
        not isinstance(body, dict)
        or body.get("status") != APP_HEALTHY_STATUS
        or legacy_unhealthy
    ):
        raise SystemExit(
            f"::error::upstream_post refused: live prod canary {url} unhealthy ({body!r})"
        )


def _fetch_health_json(
    url: str,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
) -> tuple[int, str]:
    if http_get is not None:
        return http_get(url, 10.0)
    req = urllib.request.Request(
        url, headers={"User-Agent": "infra2-promotion-guard/1.0"}
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return int(resp.status), resp.read().decode("utf-8", errors="replace")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


def _staging_verdict_max_age_hours(entry: Mapping[str, Any], name: str) -> float:
    raw = entry.get("max_age_hours")
    if (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and math.isfinite(float(raw))
        and raw > 0
    ):
        return float(raw)
    if name in _EXTENDED_STAGING_VERDICT_NAMES:
        return _EXTENDED_STAGING_VERDICT_MAX_AGE_HOURS
    return _DEFAULT_STAGING_VERDICT_MAX_AGE_HOURS


def check_staging_nightly_verdicts(
    required_gates: Mapping[str, str],
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Verify Staging governed_pointers and critical data-plane verdicts (#2251, #2500)."""
    refusals: list[str] = []
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for svc, critical_checks in STAGING_NIGHTLY_VERDICT_CHECKS.items():
        if svc not in required_gates and not any(
            k.startswith(f"{svc}:") for k in required_gates
        ):
            continue
        url = _staging_health_url(svc)
        try:
            status, raw = _fetch_health_json(url, http_get=http_get)
        except Exception as exc:  # noqa: BLE001 - fail closed on transport error
            refusals.append(f"staging nightly_verdicts {svc} {url} failed ({exc})")
            continue
        if status != 200:
            refusals.append(
                f"staging nightly_verdicts {svc} {url} returned HTTP {status}"
            )
            continue
        try:
            body = json.loads(raw)
        except ValueError as exc:
            refusals.append(
                f"staging nightly_verdicts {svc} {url} invalid JSON ({exc})"
            )
            continue
        pointers = body.get("governed_pointers") if isinstance(body, dict) else None
        if not isinstance(pointers, list) or not pointers:
            refusals.append(
                f"staging nightly_verdicts {svc} missing non-empty governed_pointers"
            )
            continue
        bad_pointers = [
            str(item.get("universe_id") or "unknown")
            if isinstance(item, Mapping)
            else "invalid"
            for item in pointers
            if not isinstance(item, Mapping)
            or item.get("freshness") != "fresh"
            or item.get("availability") != "available"
        ]
        if bad_pointers:
            refusals.append(
                f"staging nightly_verdicts {svc} unhealthy governed_pointers: {', '.join(bad_pointers)}"
            )
            continue
        entries = body.get("nightly_verdicts") if isinstance(body, dict) else None
        if not isinstance(entries, list) or not entries:
            refusals.append(
                f"staging nightly_verdicts {svc} missing nightly_verdicts list"
            )
            continue
        by_check = {
            str(item.get("check")): item
            for item in entries
            if isinstance(item, dict) and item.get("check")
        }
        failing: list[str] = []
        for check_name in critical_checks:
            entry = by_check.get(check_name)
            if entry is None:
                failing.append(f"{check_name}=missing")
                continue
            ran_at = _parse_iso_utc(entry.get("ran_at"))
            if ran_at is None or ran_at < current - timedelta(
                hours=_staging_verdict_max_age_hours(entry, check_name)
            ):
                failing.append(f"{check_name}=stale")
            elif entry.get("ok") is not True:
                failing.append(f"{check_name}=fail")
        for prefix in _STAGING_CRITICAL_VERDICT_PREFIXES:
            matched = [
                (name, item)
                for name, item in sorted(by_check.items())
                if name.startswith(prefix)
            ]
            if not matched:
                failing.append(f"{prefix}*=missing")
                continue
            for name, item in matched:
                ran_at = _parse_iso_utc(item.get("ran_at"))
                if ran_at is None or ran_at < current - timedelta(
                    hours=_staging_verdict_max_age_hours(item, name)
                ):
                    failing.append(f"{name}=stale")
                elif item.get("ok") is not True:
                    failing.append(f"{name}=fail")
        # Catch any other non-fact critical verdict present except the 7-day rolling window.
        seen_names = set(critical_checks)
        for name, item in sorted(by_check.items()):
            if (
                name in seen_names
                or any(name.startswith(p) for p in _STAGING_CRITICAL_VERDICT_PREFIXES)
                or name in _STAGING_EXCLUDED_ROLLING_VERDICTS
            ):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            if kind == "fact":
                continue
            ran_at = _parse_iso_utc(item.get("ran_at"))
            if ran_at is None or ran_at < current - timedelta(
                hours=_staging_verdict_max_age_hours(item, name)
            ):
                failing.append(f"{name}=stale")
            elif item.get("ok") is not True:
                failing.append(f"{name}=fail")
        if failing:
            refusals.append(
                f"staging nightly_verdicts {svc} failed: {', '.join(failing)}"
            )
    return refusals


def assert_uv_lock_sdk_verified(
    after: str,
    repo_root: Path,
    *,
    repo: str,
    token: str,
    verdicts: Mapping[str, tuple[bool, str]] | None = None,
) -> None:
    """When ``uv.lock`` exists at ``after``, require the Canary proof of its infra2-sdk version."""
    shown = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{after}:uv.lock"],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        if (repo_root / "uv.lock").is_file():
            raise SystemExit(
                f"::error::upstream_post refused: cannot read {after}:uv.lock ({shown.stderr.strip()})"
            )
        return
    try:
        sdk_ver = sdk_version_from_lock_text(shown.stdout, label=f"{after}:uv.lock")
    except ValueError as exc:
        raise SystemExit(
            f"::error::upstream_post refused: {after}:uv.lock declares no infra2-sdk package"
        ) from exc
    if not in_app_sdk_range(sdk_ver):
        low, high = APP_SDK_RANGE
        raise SystemExit(
            f"::error::upstream_post refused: {after}:uv.lock pins infra2-sdk {sdk_ver}, "
            f"outside range [{low}, {high})"
        )
    found = (
        dict(verdicts)
        if verdicts is not None
        else read_sdk_pin_verdicts(
            [sdk_ver], repo=repo, token=token, opener=open_url, repo_root=repo_root
        )
    )
    ok, reason = found.get(sdk_ver, (False, "no verdict"))
    if not ok:
        raise SystemExit(
            f"::error::upstream_post refused: {after}:uv.lock pins infra2-sdk {sdk_ver}: "
            f"{reason}"
        )


def assert_promoted_apps_canary_in_production(
    after: str,
    repo_root: Path,
    *,
    required: Mapping[str, str],
    sdk_resolver: Callable[[str, str], str] | None = None,
) -> None:
    """Refuse promoting a business App locking SDK line X.Y while that Canary line is staging-only."""
    from common.deploy.canary_lines import canary_line_for_version
    from common.deploy.reconcile_iac_inputs import (
        load_app_release_tags,
        locked_sdk_version_for_app_ref,
    )

    canary_services = _canary_services_in_checkout(repo_root)
    if not canary_services:
        return
    lines = canary_lines(repo_root, ref=after)
    ungraduated = {
        line.line: line
        for line in lines
        if _not_yet_in_production_at_ref(
            line.service, repo_root, after, fallback_to_registry=False
        )
    }
    if not ungraduated:
        return
    pinned_at_after = load_app_release_tags(repo_root, rev=after) or {}
    promoted_in_required = {
        svc.split(":", 1)[0]: tag for svc, tag in required.items() if tag
    }
    merged_targets = {**pinned_at_after, **promoted_in_required}
    app_targets = sorted(
        (svc, tag)
        for svc, tag in merged_targets.items()
        if svc in APP_SOURCES and svc not in canary_services and tag
    )
    if not app_targets:
        return
    resolve_sdk = sdk_resolver or (
        lambda svc, tag: locked_sdk_version_for_app_ref(svc, tag, repo_root=repo_root)
    )
    for svc, app_tag in app_targets:
        try:
            sdk_ver = resolve_sdk(svc, app_tag)
        except Exception as exc:  # noqa: BLE001 - fail closed on unreadable app SDK lock
            raise SystemExit(
                f"::error::upstream_post refused: cannot verify SDK line of {svc}@{app_tag} "
                f"against ungraduated Canary lines {sorted(ungraduated)} ({exc})"
            ) from exc
        governing = canary_line_for_version(sdk_ver, lines)
        if governing is not None and governing.line in ungraduated:
            raise SystemExit(
                f"::error::upstream_post refused: {svc}@{app_tag} locks infra2-sdk {sdk_ver} "
                f"(line {governing.line}), but Canary {governing.service} still sets "
                f"not_yet_in_production=True at {after}; graduate {governing.service} to "
                "production first or in the same release"
            )


def check_staging_prod_digest_continuity(
    required: Mapping[str, str],
    staging_op_records: Sequence[Mapping[str, Any]],
    *,
    resolve_digest: Callable[[str, str], str | None] | None = None,
) -> list[str]:
    """Fail closed when Production candidate digests differ from verified Staging operation digests."""
    from common.deploy.contract import service_spec
    from common.deploy.preflight import resolve_image_component_digest

    digest_checks: dict[tuple[str, str], Mapping[str, Any]] = {}
    has_any_digest_check = False
    for record in staging_op_records:
        for check in record.get("checks") or ():
            if not isinstance(check, Mapping):
                continue
            name = str(check.get("name") or "")
            if not name.startswith("digest:"):
                continue
            has_any_digest_check = True
            parts = name.split(":", 2)
            if len(parts) != 3:
                continue
            _, svc, repo = parts
            # op_window arrives oldest -> newest (releases_between); overwrite so the
            # newest Staging operation digest for each (svc, repo) governs Production.
            digest_checks[(svc, repo)] = check

    if not has_any_digest_check and resolve_digest is None:
        return []

    refusals: list[str] = []
    lookup = resolve_digest or resolve_image_component_digest
    required_versions: dict[str, str] = {}
    for gate, ver in required.items():
        svc = str(gate).split(":", 1)[0].strip()
        if svc and str(ver).strip():
            required_versions[svc] = str(ver).strip()

    for svc, ver in sorted(required_versions.items()):
        try:
            spec = service_spec(svc)
        except KeyError:
            continue
        repos = tuple(getattr(spec, "image_repositories", ()) or ())
        for repo in repos:
            check = digest_checks.get((svc, repo))
            if check is None:
                if has_any_digest_check:
                    refusals.append(
                        f"staging operation missing digest check for {svc}@{ver} ({repo})"
                    )
                continue
            if check.get("ok") is not True:
                refusals.append(
                    f"staging digest check failed for {svc}@{ver} ({repo}): "
                    f"{check.get('detail') or 'red'}"
                )
                continue
            staging_digest = str(check.get("detail") or "").strip()
            try:
                prod_digest = str(lookup(repo, ver) or "").strip()
            except Exception as exc:  # noqa: BLE001 - fail closed on registry lookup error
                refusals.append(
                    f"production digest lookup failed for {svc}@{ver} ({repo}): {exc}"
                )
                continue
            if not prod_digest or prod_digest != staging_digest:
                refusals.append(
                    f"production candidate digest mismatch for {svc}@{ver} ({repo}): "
                    f"prod={prod_digest!r} != staging={staging_digest!r}"
                )
    return refusals


def require_upstream_post(
    after: str,
    repo_root: Path,
    *,
    before: str,
    required: Mapping[str, str],
    releases: Callable[[str, str, Path], list[str]],
    env: Mapping[str, str] = os.environ,
) -> None:
    """Refuse a production promotion unless the records of the stage before are green (#1646).

    Three facts, each read from a post record and none from a run listing: the staging soak of
    this tag (a tag-push run, tag on main), the main CI run of the tag commit, and a green
    ``staging_gate`` of every App release since the last production marker (#1563). The check
    runs in the ``pre`` job, before the owner is asked. It prints each reading, so a refusal
    names the failed check id, and ends with ``SystemExit`` on any doubt.
    """
    repo = env.get("GITHUB_REPOSITORY", "")
    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN", "")
    if not (repo and token):
        raise SystemExit(
            "::error::upstream_post: GITHUB_REPOSITORY and GITHUB_TOKEN are required"
        )
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", f"{after}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    canary_services = _canary_services_in_checkout(repo_root)
    if not any(
        gate.startswith(f"{svc}:") for gate in required for svc in canary_services
    ):
        check_prod_canary_health(served_ref=before or after, repo_root=repo_root)
    assert_uv_lock_sdk_verified(after, repo_root, repo=repo, token=token)
    assert_promoted_apps_canary_in_production(after, repo_root, required=required)
    staging_env = stage_hook_plan("staging").stage_id

    def staging(tag: str):
        return read_record(
            repo,
            token,
            env=staging_env,
            subject=f"tag:{tag}",
            phase="post",
            event="push",
        )

    readings = {
        "staging soak": staging(after),
        "main CI": read_record(
            repo, token, env=CI_ENV, subject=f"sha:{commit}", phase="post", event="push"
        ),
    }
    required = dict(required)
    window: list[dict] = []
    op_window: list[dict] = []
    if required:
        if not before:
            raise SystemExit(
                "::error::upstream_post refused: no production marker (before) "
                f"to bound staging_gate window for {sorted(required)}"
            )
        window_tags = releases(before, after, repo_root)
        pending_tags = [tag for tag in window_tags if tag != after]
        fetched: dict[str, Any] = {}
        if pending_tags:
            with ThreadPoolExecutor(max_workers=min(4, len(pending_tags))) as executor:
                fetched = dict(zip(pending_tags, executor.map(staging, pending_tags)))
        for tag in window_tags:
            reading = readings["staging soak"] if tag == after else fetched[tag]
            if reading.exit_code == EXIT_UNREADABLE:
                readings[f"staging soak {tag}"] = reading
            elif reading.ok and reading.record:
                window.append(reading.record)

        def staging_operation(tag: str):
            return read_record(
                repo,
                token,
                env=staging_env,
                subject=f"tag:{tag}",
                phase="operation",
                event="push",
            )

        with ThreadPoolExecutor(max_workers=min(4, len(window_tags))) as executor:
            for op_reading in executor.map(staging_operation, window_tags):
                if op_reading.ok and op_reading.record:
                    op_window.append(op_reading.record)
    refusals = []
    for name, reading in readings.items():
        print(f"upstream_post: {name}: {reading.detail}")
        if not reading.ok:
            refusals.append(f"{name}: {reading.detail}")
    if required and not refusals:
        from common.deploy.reconcile_iac_inputs import (
            is_zero_sha,
            load_app_release_tags,
        )

        before_tags: dict[str, str] = {}
        if before and not is_zero_sha(before):
            try:
                before_tags = load_app_release_tags(repo_root, rev=before) or {}
            except Exception:  # noqa: BLE001 - fail closed when before_tags cannot be loaded
                before_tags = {}
        changed_gates = (
            {g for g, v in required.items() if before_tags.get(g.split(":", 1)[0]) != v}
            if before_tags
            else set(required)
        )
        gates_ok, gates = staging_gates_verdict(
            window, required, changed_gates=changed_gates
        )
        print(f"upstream_post: staging_gate since {before}: {gates}")
        if not gates_ok:
            refusals.append(f"staging_gate: {gates}")
        verdict_refusals = check_staging_nightly_verdicts(required)
        for detail in verdict_refusals:
            print(f"upstream_post: {detail}")
        refusals.extend(verdict_refusals)
        digest_refusals = check_staging_prod_digest_continuity(required, op_window)
        for detail in digest_refusals:
            print(f"upstream_post: {detail}")
        refusals.extend(digest_refusals)
    if refusals:
        raise SystemExit("::error::upstream_post refused: " + " | ".join(refusals))
