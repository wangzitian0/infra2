#!/usr/bin/env python3
"""Guard the deploy dependency graph against silent under-fan-out.

Static audit (no live API): for every service compose file, enumerates the
files its config hash reads (Dockerfile, COPY/ADD sources against the build
context, bind mounts) and verifies that each one outside the service directory
fans out to the service through docs/ssot/deploy-dependencies.yaml. An input
that fans out to nothing is an under-fan-out landmine: a change to it would not
redeploy the service, leaving it on stale input (#267's alerting gap, #1117).

Exits non-zero on violation, so it serves as both a PR gate (infra-ci) and a
scheduled monitor (ops-checks deploy-guard-audit task alerts on the non-zero exit).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.core._sdk_wire import APP_HOOK_KEY_PREFIX  # noqa: E402
from common.deploy.config_hash import (  # noqa: E402
    _compose_artifact_files,
    _compose_has_build,
    compose_host_mount_files,
    compose_mount_fingerprint_gaps,
    mount_fingerprint_var,
    parse_compose_services,
)
from common.deploy.dependencies import (  # noqa: E402
    canonical_service_roots,
    config_hash_input_count,
    fanout_coverage_violations,
    service_key_from_path,
)
from common.deploy.instance_names import load_app_rows  # noqa: E402
from common.observability.ops_report_readers import (  # noqa: E402, F401
    ALL_GUARD_KEYS,
    RUNTIME_GUARD_KEYS,
    SCHEDULED_AUDIT_STEP_KEY,
    STATIC_GUARD_KEYS,
    _hook_items_from_stage_record,
    _load_hook_results,
    _split_version_prefix,
    app_hook_pair,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    DEPLOY_GUARD_DEFAULT_REPORT_PATH as DEFAULT_REPORT_PATH,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    DEPLOY_GUARD_REPORT_ENV as REPORT_ENV,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    deploy_guard_confirmed_finding_pairs as confirmed_finding_pairs,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    deploy_guard_observed_all_clean as observed_all_clean,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    deploy_guard_report_path as report_path,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    deploy_guard_unevaluated_prefixes as unevaluated_prefixes,
)
from common.observability.ops_report_readers import (  # noqa: E402, F401
    load_deploy_guard_report as load_report,
)

# Canonical service roots whose layout service_key_from_path understands: `platform`,
# each App of the App table (`harness/apps.yaml`), then `bootstrap`.
_CANONICAL_SERVICE_ROOTS = canonical_service_roots()
_SERVICE_ROOTS = _CANONICAL_SERVICE_ROOTS
_REQUIRED_SERVICE_ROOTS = _CANONICAL_SERVICE_ROOTS
_COMPOSE_GLOB = "*compose*.y*ml"

# Minimum (compose_count, input_count) of the two roots that are not Apps (#1123).
# Prevents silent drop when a service directory is renamed without a dot,
# `_SERVICE_ROOTS` is truncated, or bind mounts/contexts are rewritten to bare `${VAR}`.
# An App root has no entry: `service_root_floors` takes its floor from the App table.
_SERVICE_ROOT_FLOORS: dict[str, tuple[int, int]] = {
    "platform": (11, 117),
    "bootstrap": (4, 12),
}


def service_root_floors() -> dict[str, tuple[int, int]]:
    """The floor of each root: its entry, or the floor that the App table gives.

    An App root needs one compose file for each stack directory of its row
    (`AppRow.owners`) and no local input: each App stack runs prebuilt GHCR images,
    also for mode="preview" off 10.app/compose.yaml.
    """
    floors = dict(_SERVICE_ROOT_FLOORS)
    for row in load_app_rows():
        floors[row.id] = (len(row.owners), 0)
    return floors


def unlisted_app_roots(root: Path = ROOT) -> list[str]:
    """Top directories laid out as an App that are not a service root.

    The audit reads the roots of the App table only. Without this check, a directory
    `<name>/<name>/<nn>.<stack>/` with a compose file that has no row is skipped with
    no finding.
    """
    unlisted: list[str] = []
    for base in sorted(root.iterdir()):
        if base.name in _SERVICE_ROOTS or base.name.startswith("."):
            continue
        if any((base / base.name).glob(f"[0-9][0-9].*/{_COMPOSE_GLOB}")):
            unlisted.append(base.name)
    return unlisted


def _iter_compose_files(root: Path, service_roots: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for service_root in service_roots:
        base = root / service_root
        if not base.is_dir():
            continue
        for compose in sorted(base.rglob(_COMPOSE_GLOB)):
            if compose.is_file():
                found.append(compose)
    return found


def find_service_composes(root: Path = ROOT) -> list[Path]:
    """Every compose file in a service directory (including `*compose*.y*ml` templates)."""
    return [
        compose
        for compose in _iter_compose_files(root, _SERVICE_ROOTS)
        if service_key_from_path(compose.relative_to(root).as_posix())
    ]


def find_unmapped_composes(root: Path = ROOT) -> list[str]:
    """Compose files under `_REQUIRED_SERVICE_ROOTS` that `service_key_from_path` maps to None."""
    return [
        compose.relative_to(root).as_posix()
        for compose in _iter_compose_files(root, _REQUIRED_SERVICE_ROOTS)
        if service_key_from_path(compose.relative_to(root).as_posix()) is None
    ]


def service_root_counts(
    composes: list[Path], root: Path = ROOT
) -> dict[str, tuple[int, int]]:
    """Return `{service_root: (compose_count, input_count)}` across `composes`."""
    resolved_root = root.resolve()
    by_root: dict[str, list[Path]] = {sr: [] for sr in _REQUIRED_SERVICE_ROOTS}
    for compose in composes:
        try:
            rel = Path(compose).resolve().relative_to(resolved_root)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] in by_root:
            by_root[rel.parts[0]].append(Path(compose).resolve())
    return {
        sr: (
            len(paths),
            config_hash_input_count(paths, root=resolved_root) if paths else 0,
        )
        for sr, paths in by_root.items()
    }


def dockerfile_canary_violations(composes: list[Path], root: Path = ROOT) -> list[str]:
    """Ensure every deployed service with a `Dockerfile` or `build:` section reads at least one config-hash input (#1123)."""
    if not composes:
        return ["dockerfile canary checked 0 composes; nothing to scan"]
    resolved_root = root.resolve()
    violations: list[str] = []
    by_dir: dict[Path, list[Path]] = {}
    for compose in composes:
        resolved_compose = Path(compose).resolve()
        by_dir.setdefault(resolved_compose.parent, []).append(resolved_compose)
    for service_dir, dir_composes in sorted(by_dir.items()):
        texts = [c.read_text(encoding="utf-8") for c in dir_composes]
        has_dockerfile_or_build = (service_dir / "Dockerfile").is_file() or any(
            _compose_has_build(text) for text in texts
        )
        if not has_dockerfile_or_build:
            continue
        total_inputs = sum(
            len(_compose_artifact_files(str(c), text))
            for c, text in zip(dir_composes, texts, strict=True)
        )
        if total_inputs < 1:
            rel_dir = service_dir.relative_to(resolved_root).as_posix()
            violations.append(
                f"{rel_dir}: has Dockerfile but config hash reads 0 inputs"
            )
    return violations


def host_mount_violations(composes: list[Path], root: Path = ROOT) -> list[str]:
    """Every `${DATA_PATH}/file.ext` host mount needs a hash input and a fingerprint (#1438).

    The service must also read the fingerprint of the rendered file in a label. Without
    it, `docker compose up -d` keeps the running container after a template change.

    The service deploy.py renders such a file from a template in the service directory.
    A template change must change the config hash, or `sync` skips the deploy.
    """
    violations: list[str] = []
    for compose in composes:
        compose = Path(compose).resolve()
        text = compose.read_text(encoding="utf-8")
        rel = compose.relative_to(root.resolve()).as_posix()
        try:
            parse_compose_services(text)
        except ValueError as exc:
            violations.append(f"{rel}: host mount check read nothing: {exc}")
            continue
        inputs = {
            path.name
            for path in _compose_artifact_files(str(compose), text)
            if path.parent == compose.parent
        }
        for name in sorted(set(compose_host_mount_files(text))):
            if name not in inputs and f"{name}.tmpl" not in inputs:
                violations.append(
                    f"{rel}: host mount {name!r} has no config-hash input; "
                    f"add {name!r} or {name + '.tmpl'!r} to the service directory"
                )
        for service, name in compose_mount_fingerprint_gaps(text):
            violations.append(
                f"{rel}: service {service!r} mounts host file {name!r} without a "
                f"fingerprint label; add a label that reads "
                f"${{{mount_fingerprint_var(name)}:-}}"
            )
    return violations


def floor_violations(
    composes: list[Path],
    root: Path = ROOT,
    *,
    counts: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    """Check unmapped composes, `_SERVICE_ROOTS` completeness, per-root floors, and Dockerfile canary."""
    violations: list[str] = []
    if tuple(_REQUIRED_SERVICE_ROOTS) != _CANONICAL_SERVICE_ROOTS:
        violations.append(
            f"_REQUIRED_SERVICE_ROOTS is missing canonical roots: {list(_REQUIRED_SERVICE_ROOTS)}"
        )
    missing_roots = [sr for sr in _CANONICAL_SERVICE_ROOTS if sr not in _SERVICE_ROOTS]
    if missing_roots:
        violations.append(
            f"_SERVICE_ROOTS is missing required service roots: {', '.join(missing_roots)}"
        )
    floors = service_root_floors()
    missing_floors = [sr for sr in _CANONICAL_SERVICE_ROOTS if sr not in floors]
    if missing_floors:
        violations.append(
            f"_SERVICE_ROOT_FLOORS is missing required service roots: {', '.join(missing_floors)}"
        )
    non_positive_floors = [
        sr for sr, (min_c, min_i) in floors.items() if min_c < 1 or min_i < 0
    ]
    if non_positive_floors:
        violations.append(
            f"_SERVICE_ROOT_FLOORS has non-positive floors: {', '.join(sorted(non_positive_floors))}"
        )
    for rel in find_unmapped_composes(root=root):
        violations.append(
            f"{rel}: compose file does not map to a service key in service_key_from_path"
        )
    for name in unlisted_app_roots(root):
        violations.append(
            f"{name}: laid out as an App, but harness/apps.yaml has no row for it; "
            "the audit does not read its compose files"
        )
    resolved_counts = (
        service_root_counts(composes, root=root) if counts is None else counts
    )
    for sr, (min_composes, min_inputs) in floors.items():
        actual_composes, actual_inputs = resolved_counts.get(sr, (0, 0))
        if actual_composes < min_composes:
            violations.append(
                f"{sr}: found {actual_composes} compose files, below floor {min_composes}"
            )
        if actual_inputs < min_inputs:
            violations.append(
                f"{sr}: read {actual_inputs} config-hash inputs, below floor {min_inputs}"
            )
    violations.extend(dockerfile_canary_violations(composes, root=root))
    violations.extend(host_mount_violations(composes, root=root))
    return violations


def _collect_violations(
    composes: list[Path],
    root: Path = ROOT,
    *,
    counts: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    """Single violation collection pipeline shared by `audit()` and `main()`."""
    try:
        coverage = (
            fanout_coverage_violations(composes)
            if root == ROOT
            else fanout_coverage_violations(composes, root=root)
        )
        structural = floor_violations(composes, root=root, counts=counts)
    except (FileNotFoundError, ValueError) as exc:
        return [str(exc)]
    return sorted(set(coverage) | set(structural))


def audit(root: Path = ROOT) -> list[str]:
    composes = (
        find_service_composes() if root == ROOT else find_service_composes(root=root)
    )
    return _collect_violations(composes, root=root)


def main(root: Path = ROOT) -> int:
    composes = (
        find_service_composes() if root == ROOT else find_service_composes(root=root)
    )
    if not composes:
        # A scan that finds no service reads no input. Reporting "passed" would hide it.
        print("ERROR: no service compose file found; the audit checked nothing.")
        return 1
    try:
        inputs = (
            config_hash_input_count(composes)
            if root == ROOT
            else config_hash_input_count(composes, root=root)
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: invalid compose or Dockerfile config-hash source: {exc}")
        return 1
    if inputs == 0:
        # Compose files that yield no config-hash input leave nothing to check.
        print("ERROR: the compose files yield no config-hash input; checked nothing.")
        return 1
    counts = service_root_counts(composes, root=root)
    all_violations = _collect_violations(composes, root=root, counts=counts)
    breakdown = ", ".join(
        f"{sr}: {c} compose files / {i} inputs" for sr, (c, i) in counts.items()
    )
    if not all_violations:
        print(
            "deploy fan-out coverage audit passed "
            f"({len(composes)} compose files, {inputs} inputs)"
        )
        for sr, (c, i) in counts.items():
            print(f"  {sr}: {c} compose files, {i} inputs")
        return 0

    print("ERROR: config-hash inputs that fan out to no service (under-fan-out risk):")
    for violation in all_violations:
        print(f"  - {violation}")
    print(f"Per-root summary: {breakdown}")
    print(
        "\nFix: add a glob that matches the file to the service's depends_on in "
        "docs/ssot/deploy-dependencies.yaml (e.g. `- common/**` or `- uv.lock`)."
    )
    return 1


#: A recorded check can write its findings to the file that this variable names.
FINDINGS_ENV = "RECORDED_CHECK_FINDINGS"


def write_findings(findings: Mapping[str, str]) -> None:
    """Give the recorded check that runs this process one finding for each red part.

    Each name becomes part of the identity of a page: a new red part is a new page, also
    when the check was red before (#2181). Without a recorded check, this does nothing.
    """
    path = os.environ.get(FINDINGS_ENV)
    if path:
        Path(path).write_text(json.dumps(dict(findings)), encoding="utf-8")


def _read_findings(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(name): str(summary) for name, summary in raw.items() if name}


def record_check(
    key: str,
    status: str,
    summary: str = "",
    *,
    findings: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    path = report_path(env)
    report = load_report(env)
    checks = report.setdefault("checks", {})
    if not isinstance(checks, dict):
        checks = {}
        report["checks"] = checks
    checks[key] = {"status": status, "summary": summary}
    if findings:
        checks[key]["findings"] = dict(findings)
    path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")


#: A merged check takes the first of these statuses that any segment gave it.
_MERGE_PRECEDENCE = ("fail", "pass")


def merge_reports(reports: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """One report from the reports of the audit segments, keyed by segment label (#2545).

    A check fails when any segment failed it, else passes when any segment passed it, else
    keeps the status of its first segment. Its summary joins the distinct summaries of the
    segments with that status, its findings are the union, and ``segments`` keeps the entry
    of each segment.
    """
    entries: dict[str, dict[str, Mapping[str, Any]]] = {}
    for label, report in reports.items():
        checks = report.get("checks")
        for key, entry in (checks if isinstance(checks, Mapping) else {}).items():
            if isinstance(entry, Mapping):
                entries.setdefault(str(key), {})[label] = entry
    merged: dict[str, Any] = {}
    for key, by_segment in entries.items():
        statuses = [str(e.get("status") or "") for e in by_segment.values()]
        status = next(
            (s for s in _MERGE_PRECEDENCE if s in statuses), statuses[0] or "skipped"
        )
        same = [e for e in by_segment.values() if e.get("status") == status]
        summaries = [str(e.get("summary") or "") for e in same]
        findings: dict[str, str] = {}
        for entry in same:
            if isinstance(entry.get("findings"), Mapping):
                findings.update({str(k): str(v) for k, v in entry["findings"].items()})
        merged[key] = {
            "status": status,
            "summary": "; ".join(dict.fromkeys(s for s in summaries if s)),
            "segments": {label: dict(e) for label, e in by_segment.items()},
        }
        if findings:
            merged[key]["findings"] = findings
    return {"checks": merged}


#: The report artifact of the segment at ``position`` of the plan, in run attempt
#: ``attempt``, is ``<prefix><position>-<attempt>``; its stage record artifact ends in
#: ``-<position>-<attempt>`` (`ops-checks.yml`, #2545). A re-run reads only its own.
SEGMENT_ARTIFACT_PREFIX = "scheduled-audit-segment-"


def _audit_unevaluated(service: object) -> set[str]:
    """The key prefixes that an unevaluated segment of ``service`` leaves unknown."""
    return {f"{APP_HOOK_KEY_PREFIX}{service}:", SCHEDULED_AUDIT_STEP_KEY}


def record_unevaluated(
    reasons: Mapping[str, str], *, env: Mapping[str, str] | None = None
) -> None:
    """Mark each service of ``reasons`` unevaluated in the report of this segment: its
    release moved during the audit, or Staging served none, so its checks did not run
    (#2545). Not red, not green."""
    path = report_path(env)
    report = load_report(env)
    named = report.get("unevaluated")
    prefixes = set(named) if isinstance(named, list) else set()
    for service in reasons:
        prefixes |= _audit_unevaluated(service)
    report["unevaluated"] = sorted(prefixes)
    known = report.get("unevaluated_reasons")
    report["unevaluated_reasons"] = {
        **(known if isinstance(known, dict) else {}),
        **reasons,
    }
    path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _planned_segments(plan_text: str) -> list[dict[str, Any]]:
    """The segments of the plan output, or [] for a failed, empty or unreadable plan."""
    try:
        plan = json.loads(plan_text)
    except ValueError:
        return []
    if not isinstance(plan, list) or not all(isinstance(s, dict) for s in plan):
        return []
    return plan


def merge_report_files(
    reports_dir: Path,
    records_dir: Path,
    plan_text: str,
    *,
    attempt: str = "1",
    env: Mapping[str, str] | None = None,
) -> int:
    """Merge the report of each planned segment into the report of this job (#2545).

    Only the artifacts of run attempt ``attempt`` count. A planned segment whose report or
    stage record did not arrive, or does not read, is lost: ``guard:scheduled-app-audit``
    fails with a finding that names it, and the App hook key of its service and that check
    are unevaluated, so no page resolves on half the data. A segment whose release moved
    (``record_unevaluated``) writes no stage record: it stays unevaluated, with no finding.
    A failed or empty plan leaves everything unevaluated.
    """
    name = Path(DEFAULT_REPORT_PATH).name
    plan = _planned_segments(plan_text)
    records = {
        tuple(path.parent.name.rsplit("-", 2)[-2:])
        for path in Path(records_dir).rglob("stage-*-post-*.json")
    }
    reports: dict[str, Mapping[str, Any]] = {}
    lost: dict[str, str] = {}
    unevaluated: set[str] = set()
    reasons: dict[str, str] = {}
    if not plan:
        lost["plan"] = "the plan of the audit segments failed or is empty"
        unevaluated.add("")
    for index, segment in enumerate(plan):
        position = str(segment.get("position", index))
        label = str(segment.get("label") or position)
        report = _read_json(
            Path(reports_dir) / f"{SEGMENT_ARTIFACT_PREFIX}{position}-{attempt}" / name
        )
        named = report.get("unevaluated") if isinstance(report, dict) else None
        if isinstance(report, dict) and (
            (position, attempt) in records or isinstance(named, list)
        ):
            reports[label] = report
            if isinstance(named, list):
                unevaluated.update(str(prefix) for prefix in named)
                known = report.get("unevaluated_reasons")
                reasons.update(known if isinstance(known, dict) else {})
            continue
        missing = "report" if not isinstance(report, dict) else "stage record"
        lost[label.replace(" ", "#")] = (
            f"segment {label}: no readable {missing} arrived"
        )
        unevaluated.update(_audit_unevaluated(segment.get("service")))
    merged = merge_reports(reports)
    if lost:
        entry = merged["checks"].setdefault(SCHEDULED_AUDIT_STEP_KEY, {})
        entry["status"] = "fail"
        entry["findings"] = {**entry.get("findings", {}), **lost}
        entry["summary"] = "; ".join(
            s for s in (f"{len(lost)} segment(s) lost", entry.get("summary")) if s
        )
    if unevaluated:
        merged["unevaluated"] = sorted(unevaluated)
    if reasons:
        merged["unevaluated_reasons"] = reasons
    target = report_path(env)
    target.write_text(json.dumps(merged, indent=2, sort_keys=True), encoding="utf-8")
    print(
        f"merged {len(reports)} of {len(plan)} planned segment report(s) of attempt "
        f"{attempt} into {target}"
    )
    for service, reason in reasons.items():
        print(f"unevaluated: {service}: {reason}")
    for finding, text in lost.items():
        print(f"ERROR: {finding}: {text}")
    return 1 if lost else 0


def _tee_run(
    argv: Sequence[str], *, env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    """Stream child stdout/stderr live while capturing text for summary recording."""
    proc = subprocess.Popen(
        argv,
        env=None if env is None else dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    out_lines: list[str] = []
    err_lines: list[str] = []

    def _pump(stream: Any, target: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            for line in stream:
                bucket.append(line)
                target.write(line)
                target.flush()
        finally:
            stream.close()

    t_out = threading.Thread(
        target=_pump, args=(proc.stdout, sys.stdout, out_lines), daemon=True
    )
    t_err = threading.Thread(
        target=_pump, args=(proc.stderr, sys.stderr, err_lines), daemon=True
    )
    t_out.start()
    t_err.start()
    rc = proc.wait()
    t_out.join()
    t_err.join()
    return int(rc), "".join(out_lines), "".join(err_lines)


def run_recorded_check(
    key: str,
    label: str,
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    runner=subprocess.run,
) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        findings_path = Path(tmp) / "findings.json"
        child_env = {**os.environ, FINDINGS_ENV: str(findings_path)}
        if runner is subprocess.run:
            returncode, stdout_text, stderr_text = _tee_run(argv, env=child_env)
        else:
            proc = runner(
                argv, text=True, capture_output=True, check=False, env=child_env
            )
            returncode = int(proc.returncode)
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
            if stdout_text:
                sys.stdout.write(stdout_text)
            if stderr_text:
                sys.stderr.write(stderr_text)
        findings = _read_findings(findings_path)
    if returncode == 0:
        record_check(key, "pass", label, env=env)
        return 0
    combined = (stderr_text + "\n" + stdout_text).strip()
    first = combined.splitlines()[-1][:200] if combined else f"exited {returncode}"
    record_check(key, "fail", f"{label}: {first}", findings=findings, env=env)
    return returncode


def cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--merge-reports"]:
        if len(args) != 4:
            raise SystemExit(
                "usage: deploy_guard_audit.py --merge-reports <reports dir> "
                "<stage records dir> <plan json>"
            )
        return merge_report_files(
            Path(args[1]),
            Path(args[2]),
            args[3],
            attempt=os.environ.get("GITHUB_RUN_ATTEMPT") or "1",
        )
    if args[:1] == ["--skip-check"] and len(args) >= 2:
        reason = args[2] if len(args) >= 3 else "skipped"
        record_check(args[1], "skipped", reason)
        return 0
    if args[:1] == ["--record-check"] and "--" in args:
        sep = args.index("--")
        if sep < 2 or not args[sep + 1 :]:
            raise SystemExit(
                "usage: deploy_guard_audit.py --record-check <key> [label] -- <cmd...>"
            )
        key = args[1]
        label = args[2] if sep >= 3 else key
        return run_recorded_check(key, label, args[sep + 1 :])
    rc = main()
    if os.environ.get(REPORT_ENV):
        record_check(
            "guard:fanout-sufficiency",
            "pass" if rc == 0 else "fail",
            "deploy fan-out coverage sufficiency",
        )
    return rc


if __name__ == "__main__":
    raise SystemExit(cli())
