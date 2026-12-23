"""Control-plane stage hook planning, manifest parsing, and cell runner."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from infra2_sdk.delivery import (
    CELL_POLICIES,
    STAGE_METADATA,
    CheckRow,
    RuntimeHooksManifest,
    run_hook_process,
)

from common.core._sdk_wire import (
    FORBIDDEN_HOOK_ENV_NAMES,
    FORBIDDEN_HOOK_ENV_PREFIXES,
    _SECRET_ENV_NAME as _SECRET_ENV_NAME,
    CheckVerdict,
    HookRunResult,
    _execute_cell_steps,
    _finish_hook_run,
    _first_diagnostic_line as _first_diagnostic_line,
    build_hook_env,
    parse_env_manifest_dict,
)
from common.security.manifest_model import EnvironmentManifest

#: App hook manifest schemas this runner accepts (infra2#1823 / #2488).
ACCEPTED_HOOK_SCHEMA_VERSIONS: tuple[int, ...] = (3, 4)
POLICY_VERSION = int(STAGE_METADATA["policy_version"])
BOOTSTRAP_CAP_SECONDS = int(STAGE_METADATA["bootstrap_cap_seconds"])
DEFAULT_STALL_TIMEOUT_SECONDS: float = 90.0
HOOK_CHECKS_FILE = "checks.jsonl"
HOOK_VENV_DIR = ".hook-venv"
HOOK_ARTIFACTS_DIR = ".artifacts/hooks"
_SLOT_TO_CELL: Mapping[str, str] = MappingProxyType(
    {
        "preview_gate": "preview.post",
        "staging_gate": "staging.post",
        "prod_gate": "prod.post",
    }
)


@dataclass(frozen=True)
class StageHookPlan:
    stage: str
    pre_checks: tuple[str, ...]
    operation_slot: str | None
    post_slot: str | None
    stage_id: str = field(kw_only=True)


def _plan(st: str) -> StageHookPlan:
    pre, op = CELL_POLICIES.get(f"{st}.pre"), CELL_POLICIES.get(f"{st}.operation")
    post = CELL_POLICIES["scheduled_audit" if st == "schedule" else f"{st}.post"]
    return StageHookPlan(
        st,
        pre.check_list if pre and isinstance(pre.check_list, tuple) else (),
        op.check_list if op and isinstance(op.check_list, str) else None,
        post.check_list if isinstance(post.check_list, str) else None,
        stage_id=post.stage_id,
    )


STAGE_HOOK_PLANS: Mapping[str, StageHookPlan] = MappingProxyType(
    {st: _plan(st) for st in ("preview", "staging", "prod", "schedule")}
)


def stage_hook_plan(stage: str) -> StageHookPlan:
    if not isinstance(stage, str):
        raise ValueError(f"stage must be a string, got {type(stage).__name__}")
    key = "prod" if (s := stage.strip().lower()) == "production" else s
    if key not in STAGE_HOOK_PLANS:
        raise ValueError(f"unknown stage {stage!r}; allowed: {list(STAGE_HOOK_PLANS)}")
    return STAGE_HOOK_PLANS[key]


def load(path: str | Path, *, root: Path | None = None) -> EnvironmentManifest:
    p = Path(path) if root is None else root / path
    return parse_env_manifest_dict(json.loads(p.read_text(encoding="utf-8")))


def _strip_optional_roles(raw: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in raw.items() if k != "roles"}
    if isinstance(cleaned.get("checks"), list):
        cleaned["checks"] = [
            {k: v for k, v in item.items() if k != "roles"}
            if isinstance(item, Mapping)
            else item
            for item in cleaned["checks"]
        ]
    return cleaned


def parse_hooks_manifest(raw: Any) -> RuntimeHooksManifest:
    """Parse ``raw`` JSON dict into a Schema v3/v4 ``RuntimeHooksManifest``."""
    if not isinstance(raw, Mapping):
        raise ValueError("runtime-hooks manifest must be a JSON object")
    if "schema_version" not in raw:
        raise ValueError("runtime hooks manifest requires 'schema_version'")
    schema_version = raw["schema_version"]
    if schema_version not in ACCEPTED_HOOK_SCHEMA_VERSIONS or isinstance(
        schema_version, bool
    ):
        raise ValueError(
            f"unsupported runtime hooks schema_version {schema_version!r}; "
            f"expected one of {ACCEPTED_HOOK_SCHEMA_VERSIONS}"
        )
    cleaned = _strip_optional_roles(raw)
    # A hooks manifest is written against the SDK version of the repository that owns
    # it (infra2 keeps none of its own): read it tolerantly, whatever the default of
    # the SDK that infra2 pins.
    if schema_version == 4:
        parsed = RuntimeHooksManifest.from_dict(
            {**cleaned, "schema_version": 3}, strict=False
        )
        return parsed.model_copy(update={"schema_version": 4})
    return RuntimeHooksManifest.from_dict(cleaned, strict=False)


def load_hooks_manifest(
    path: str | Path, *, root: Path | None = None
) -> RuntimeHooksManifest:
    p = Path(path) if root is None else root / path
    return parse_hooks_manifest(json.loads(p.read_text(encoding="utf-8")))


def _resolve_cell_id(
    stage_or_cell: str, phase: str | None = None, *, environment: str = ""
) -> str:
    if phase is None:
        key = stage_or_cell.strip().lower()
        if key in ("schedule", "scheduled_audit"):
            return "scheduled_audit"
        if key == "smoke":
            env_k = environment.strip().lower()
            if env_k in ("prod", "production"):
                return "prod.operation"
            if env_k == "staging":
                return "staging.operation"
            raise ValueError(f"smoke has no cell for environment {environment!r}")
        if key in _SLOT_TO_CELL or key in CELL_POLICIES:
            return _SLOT_TO_CELL.get(key, key)
        raise ValueError(f"unknown cell {stage_or_cell!r}")
    st = "prod" if (s := stage_or_cell.strip().lower()) == "production" else s
    ph = phase.strip().lower()
    cid = "scheduled_audit" if (st == "schedule" and ph == "post") else f"{st}.{ph}"
    if cid not in CELL_POLICIES:
        raise ValueError(f"unknown cell ({stage_or_cell!r}, {phase!r})")
    return cid


def _excluded_override(check: CheckRow, cell_id: str) -> Any:
    if check.off is not None:
        return check.off
    return None if isinstance(check.cells, tuple) else check.cells.remove.get(cell_id)


def cell_checks(manifest: RuntimeHooksManifest, cell_id: str) -> list[CheckRow]:
    """The checks of ``manifest`` that run in ``cell_id``, in manifest order."""
    return [c for c in manifest.checks if cell_id in c.resolve_cells()]


def cell_budget_seconds(cell_id: str) -> int:
    """The most time that ``run_cell`` gives the checks of ``cell_id``."""
    return int(CELL_POLICIES[cell_id].budget_seconds)


def run_cell(
    manifest: RuntimeHooksManifest,
    stage_or_cell: str,
    phase: str | None = None,
    *,
    app_url: str = "",
    environment: str = "local_dev",
    version_ref: str = "local",
    cwd: Path | None = None,
    ambient_env: Mapping[str, str] | None = None,
    result_path: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sdk_requirement: str = "",
    stall_timeout_seconds: float = DEFAULT_STALL_TIMEOUT_SECONDS,
    service_id: str = "",
    commit_sha: str = "",
    only: Collection[str] = (),
) -> HookRunResult:
    """Execute checks of ``manifest`` for ``(stage, phase)`` or ``scheduled_audit``.

    ``only`` runs those checks of the cell and no other: one segment of the scheduled audit
    (#2545). A name that is not a check of the cell raises ``ValueError``.
    """
    cid = _resolve_cell_id(stage_or_cell, phase, environment=environment)
    p = CELL_POLICIES[cid]
    slot = p.check_list if isinstance(p.check_list, str) else cid
    if "running_service" in p.capabilities and (not app_url or not app_url.strip()):
        raise ValueError("app_url must be a non-empty string")
    url, start = app_url.strip(), time.monotonic()
    active = cell_checks(manifest, cid)
    if only:
        if unknown := sorted(set(only) - {c.id for c in active}):
            raise ValueError(
                f"{unknown} are not checks of cell {cid} of {manifest.service}"
            )
        active = [c for c in active if c.id in only]
    # An active ``report_only`` check does not fail the cell. Only Preview honours it: both
    # the cell and the run must be Preview. A Staging record feeds the production promotion
    # guard, which reads ``ok`` as a pass, and a dispatch with ``promote_prod`` runs every
    # slot as ``production``.
    # This does not cover its variables on a deploy: ``execute_app_hook_slot`` requires those
    # of every check of the slot before it calls this function, so one that is missing fails
    # the whole slot and no check runs. A direct call records such a check as not run.
    honours_report_only = (
        p.enforcement == "blocks"
        and p.stage == "preview"
        and environment.strip().lower() == "preview"
    )
    report_ids = {
        r.id
        for r in active
        if honours_report_only
        and r.report_only is not None
        and r.report_only.is_active()
    }
    req_env = tuple(
        dict.fromkeys(
            [
                *manifest.required_env,
                *(e for r in active if r.id not in report_ids for e in r.required_env),
            ]
        )
    )
    opt_env = tuple(
        dict.fromkeys(
            e
            for e in [
                *manifest.optional_env,
                *(e for r in active for e in r.optional_env),
                *(e for r in active if r.id in report_ids for e in r.required_env),
            ]
            if e not in req_env
        )
    )
    budget = (
        min(sum(r.timeout_seconds for r in active), p.budget_seconds)
        if active
        else p.budget_seconds
    )
    checks_file = (cwd or Path()) / HOOK_ARTIFACTS_DIR / HOOK_CHECKS_FILE
    checks_file.unlink(missing_ok=True)
    if not active:
        skips = tuple(
            CheckVerdict(
                c.id, False, f"skipped: {ov.reason} ({ov.issue})", skipped=True
            )
            for c in manifest.checks
            if (ov := _excluded_override(c, cid)) is not None
        )
        msg = f"cell {cid} ran 0 active checks"
        res = HookRunResult(
            manifest.service,
            slot,
            environment,
            url,
            version_ref,
            "fail",
            1,
            time.monotonic() - start,
            "run",
            msg,
            checks=skips
            or (CheckVerdict(slot, False, msg, seconds=time.monotonic() - start),),
            cell=cid,
            policy_version=POLICY_VERSION,
        )
        return _finish_hook_run(res, checks_file, result_path)
    extra = {
        "HOOK_CELL": cid,
        "HOOK_POLICY_VERSION": str(POLICY_VERSION),
        **({"HOOK_SCALE": p.scale} if any(r.accepts_scale for r in active) else {}),
    }
    try:
        clean_env = build_hook_env(
            required_env=req_env,
            optional_env=opt_env,
            slot=slot,
            app_url=url,
            environment=environment,
            version_ref=version_ref,
            artifacts_dir=HOOK_ARTIFACTS_DIR,
            ambient_env=os.environ if ambient_env is None else ambient_env,
            extra_env=extra,
            service_id=service_id,
            commit_sha=commit_sha,
        )
    except ValueError as err:
        msg = str(err)
        res = HookRunResult(
            manifest.service,
            slot,
            environment,
            url,
            version_ref,
            "fail",
            2,
            time.monotonic() - start,
            "env",
            msg,
            msg,
            checks=(CheckVerdict(slot, False, msg, seconds=time.monotonic() - start),),
            cell=cid,
            policy_version=POLICY_VERSION,
        )
        return _finish_hook_run(res, checks_file, result_path)
    # A check that lacks a variable does not run: it must not pass without its input.
    not_run = {
        r.id: f"not run: missing required hook env: {', '.join(lacking)}"
        for r in active
        if r.id in report_ids
        and (lacking := [e for e in r.required_env if not clean_env.get(e, "").strip()])
    }
    return _execute_cell_steps(
        report_ids=report_ids,
        not_run=not_run,
        service=manifest.service,
        slot=slot,
        cid=cid,
        environment=environment,
        url=url,
        version_ref=version_ref,
        active=active,
        clean_env=clean_env,
        cwd=cwd,
        runner=runner,
        hook_process_fn=run_hook_process,
        sdk_requirement=sdk_requirement,
        hook_venv_dir=HOOK_VENV_DIR,
        checks_file=checks_file,
        result_path=result_path,
        bootstrap_cap=BOOTSTRAP_CAP_SECONDS,
        budget=budget,
        stop_on_fail=p.stop_on_fail,
        stall_timeout_seconds=stall_timeout_seconds,
        policy_version=POLICY_VERSION,
        start=start,
    )


__all__ = [
    "DEFAULT_STALL_TIMEOUT_SECONDS",
    "FORBIDDEN_HOOK_ENV_NAMES",
    "FORBIDDEN_HOOK_ENV_PREFIXES",
    "HOOK_ARTIFACTS_DIR",
    "HOOK_CHECKS_FILE",
    "HOOK_VENV_DIR",
    "HookRunResult",
    "STAGE_HOOK_PLANS",
    "StageHookPlan",
    "build_hook_env",
    "cell_budget_seconds",
    "cell_checks",
    "load",
    "load_hooks_manifest",
    "parse_hooks_manifest",
    "run_cell",
    "stage_hook_plan",
]
