"""Deploy dependency graph: which changed files fan out to which services.

Single source of truth for two things that must agree:
  1. The iac-runner change-detection fan-out (`sync_runner`), and
  2. The Deployer content config-hash (`common/deploy/deployer`).

A service is deploy-dependent on its OWN directory (implicit) plus any EXTRA
build/config artifacts it declares in `docs/ssot/deploy-dependencies.yaml`.

Principle: fan-out follows BUILD/CONFIG dependencies (what a service bakes in),
NOT runtime connections. A shared Postgres config change must not redeploy its
consumers (they reconnect); only declare a dependency a service literally embeds.
Deploy tooling such as `common/` and `tools/` is depended on by no service at
runtime (the runner re-checks-out new code), so it fans out to nothing — this
replaces the old `common/ -> __all__` catch-all that redeployed everything.
"""

from __future__ import annotations

from common.deploy.yaml_text import safe_load_text

import fnmatch
import inspect
from dataclasses import dataclass, field
from pathlib import Path

from common.core.constants import REPO_ROOT

_ROOT = REPO_ROOT
DEFAULT_MANIFEST = _ROOT / "docs" / "ssot" / "deploy-dependencies.yaml"
CANONICAL_SERVICE_ROOTS: tuple[str, ...] = (
    "platform",
    "finance_report",
    "truealpha",
    "bootstrap",
)


def service_key_from_path(file_path: str) -> str | None:
    """Map a changed file under a service directory to its service key.

    Mirrors the layout used by the iac-runner SERVICE_TASK_MAP / ALL_SERVICES:
    platform/<NN>.<svc>/...        -> platform/<svc>
    finance_report/finance_report/<NN>.<svc>/... -> finance_report/<svc>
    finance_report/finance_report/preview/...    -> finance_report/preview
    truealpha/truealpha/<NN>.<svc>/... -> truealpha/<svc>
    truealpha/truealpha/preview/...    -> truealpha/preview
    bootstrap/<NN>.<svc>/...       -> bootstrap/<svc-with-dashes>
    bootstrap/templates/...        -> bootstrap/templates
    Anything else (common/, tools/, docs/, repo root) -> None (no own-dir owner).
    """
    parts = file_path.split("/")
    if parts[0] == "platform" and len(parts) >= 2 and "." in parts[1]:
        return f"platform/{parts[1].split('.', 1)[1]}"
    if parts[0] == "finance_report" and len(parts) >= 3:
        if "." in parts[2]:
            return f"finance_report/{parts[2].split('.', 1)[1]}"
    if parts[0] == "truealpha" and len(parts) >= 3:
        if "." in parts[2]:
            return f"truealpha/{parts[2].split('.', 1)[1]}"
    if parts[0] == "bootstrap" and len(parts) >= 2:
        if "." in parts[1]:
            return f"bootstrap/{parts[1].split('.', 1)[1].replace('_', '-')}"
        if parts[1] == "templates":
            return "bootstrap/templates"
    return None


def load_dependency_manifest(
    path: Path | str = DEFAULT_MANIFEST,
) -> dict[str, list[str]]:
    """Return {service_key: [extra dependency globs]} from the manifest.

    The own-directory dependency is implicit and NOT listed here. Missing file or
    empty manifest -> no extra dependencies for anyone.
    """
    import yaml

    p = Path(path)
    if not p.exists():
        return {}
    raw = safe_load_text(yaml, p.read_text(encoding="utf-8")) or {}
    services = raw.get("services") or {}
    result: dict[str, list[str]] = {}
    for key, spec in services.items():
        deps = (spec or {}).get("depends_on") or []
        result[key] = [str(g) for g in deps]
    return result


def extra_dependency_globs(
    service_key: str, manifest: dict[str, list[str]] | None = None
) -> list[str]:
    """Declared extra dependency globs for one service (excludes its own dir)."""
    m = load_dependency_manifest() if manifest is None else manifest
    return list(m.get(service_key, []))


def matches_service_dependencies(
    service_key: str,
    changed_files,
    *,
    manifest: dict[str, list[str]] | None = None,
) -> bool:
    """Return True when any path in ``changed_files`` matches ``service_key``'s manifest globs."""
    globs = extra_dependency_globs(service_key, manifest)
    return any(
        fnmatch.fnmatch(str(path), pattern)
        for path in changed_files
        for pattern in globs
    )


def match_changed_services(
    changed_files, manifest: dict[str, list[str]] | None = None
) -> set[str]:
    """Services affected by a set of changed files.

    Affected = a changed file is under the service's own directory, OR matches one
    of its declared extra dependency globs, OR is an x-infra2 compiler input (then
    every x-infra2 stack). Other tooling paths (common/, tools/) fan out to nothing.

    One definition: this is the selection of ``explain_fanout``. The runner's own
    diff path uses this function and logs ``explain_fanout``; they must agree
    (review of #1882).
    """
    return set(explain_fanout(changed_files, manifest).selected)


def autodeploy_violations(composes, allowlist: set[str] | None = None) -> list[str]:
    """Names of composes with Dokploy `autoDeploy=true` that are not allowlisted.

    Necessity guard: IaC (the iac-runner) must be the single deploy trigger, so
    Dokploy's native autoDeploy must be off everywhere except an explicit
    allowlist of services intentionally left on Dokploy-native deploy.

    `composes`: iterable of dicts with at least `name` and `autoDeploy`.
    """
    allow = allowlist or set()
    return sorted(
        c.get("name", "<unknown>")
        for c in composes
        if c.get("autoDeploy") and c.get("name") not in allow
    )


# --- Observability -----------------------------------------------------------


@dataclass(frozen=True)
class FanoutDecision:
    """Explained fan-out: which services were selected and why, plus drops.

    `selected` maps each affected service to a human-readable reason. `dropped`
    lists changed files that fanned out to NOTHING (tooling/shared paths no
    service bakes in) — the signal that distinguishes "correctly skipped" from
    "silently under-deployed" when debugging a no-op run.
    """

    selected: dict[str, str]
    dropped: list[str] = field(default_factory=list)


_SDK_COMPILER_PATHS = frozenset({"uv.lock", "tools/sdk_requirement.py"})


def _is_valid_git_ref(ref: str | None) -> bool:
    if not ref:
        return False
    stripped = str(ref).strip()
    return bool(stripped) and set(stripped) != {"0"}


def _call_with_optional_root(fn, *args, repo_root: Path):
    if Path(repo_root).resolve() != _ROOT.resolve():
        try:
            if "root" in inspect.signature(fn).parameters:
                return fn(*args, root=repo_root)
        except (TypeError, ValueError):
            pass
    return fn(*args)


def _select_compiler_affected_stacks(
    compiler_hits: list[str],
    *,
    selected: dict[str, str],
    before_ref: str | None,
    after_ref: str | None,
    repo_root: Path,
) -> bool:
    """Filter x-infra2 stacks by compile equivalence when before/after refs exist."""
    stacks = x_infra2_stacks(repo_root)
    if not (_is_valid_git_ref(before_ref) and _is_valid_git_ref(after_ref)):
        for service_key in stacks:
            selected.setdefault(
                service_key, f"x-infra2 compiler input ({compiler_hits[0]})"
            )
        return bool(stacks)

    from common.deploy import config_drift

    sdk_hits = [f for f in compiler_hits if f in _SDK_COMPILER_PATHS]
    local_hits = [f for f in compiler_hits if f not in _SDK_COMPILER_PATHS]

    if sdk_hits:
        try:
            sdk_before = _call_with_optional_root(
                config_drift.sdk_at_ref, before_ref, repo_root=repo_root
            )
            sdk_after = _call_with_optional_root(
                config_drift.sdk_at_ref, after_ref, repo_root=repo_root
            )
            sdk_changed = (
                sdk_before is None or sdk_after is None or sdk_before != sdk_after
            )
        except Exception:  # noqa: BLE001 - unreadable refs fall back conservatively
            sdk_changed = True
        if sdk_changed:
            for service_key in stacks:
                selected.setdefault(
                    service_key, f"x-infra2 compiler input ({sdk_hits[0]})"
                )
            return bool(stacks)

    if not local_hits:
        return False

    added = False
    for service_key, compose_rel in stacks.items():
        if service_key in selected:
            continue
        changed = False
        try:
            before_files = _call_with_optional_root(
                config_drift.contents_at_ref,
                before_ref,
                [compose_rel],
                repo_root=repo_root,
            )
            after_files = _call_with_optional_root(
                config_drift.contents_at_ref,
                after_ref,
                [compose_rel],
                repo_root=repo_root,
            )
            if compose_rel not in before_files or compose_rel not in after_files:
                changed = True
            else:
                compiled_before = _call_with_optional_root(
                    config_drift.compiled_at_ref,
                    compose_rel,
                    before_files[compose_rel].decode("utf-8"),
                    before_ref,
                    repo_root=repo_root,
                )
                compiled_after = _call_with_optional_root(
                    config_drift.compiled_at_ref,
                    compose_rel,
                    after_files[compose_rel].decode("utf-8"),
                    after_ref,
                    repo_root=repo_root,
                )
                changed = compiled_before != compiled_after
        except Exception:  # noqa: BLE001 - unreadable/uncompilable stacks fall back conservatively
            changed = True
        if changed:
            selected.setdefault(
                service_key, f"x-infra2 compiler input ({local_hits[0]})"
            )
            added = True
    return added


def explain_fanout(
    changed_files,
    manifest: dict[str, list[str]] | None = None,
    *,
    before_ref: str | None = None,
    after_ref: str | None = None,
    repo_root: Path = _ROOT,
) -> FanoutDecision:
    """Like match_changed_services, but records WHY each service was selected.

    Reasons are stable strings: "own-dir (<file>)" or "declared dep (<file>)".
    Own-dir selection wins over a declared-dep reason for the same service.
    """
    files = list(changed_files)
    if manifest is None:
        manifest = load_dependency_manifest()

    selected: dict[str, str] = {}
    matched: set[str] = set()
    for file_path in files:
        key = service_key_from_path(file_path)
        if key:
            selected.setdefault(key, f"own-dir ({file_path})")
            matched.add(file_path)
    # The compiled text of an x-infra2 stack, and so its CONFIGURATION_SHA256, depends on
    # the compiler, not only on the stack directory (infra2#1822 Slice 2).
    from common.deploy.compose_compile import COMPILER_INPUT_PATHS

    compiler_hits = [f for f in files if f in COMPILER_INPUT_PATHS]
    if compiler_hits:
        if _select_compiler_affected_stacks(
            compiler_hits,
            selected=selected,
            before_ref=before_ref,
            after_ref=after_ref,
            repo_root=repo_root,
        ):
            matched.update(compiler_hits)

    for service_key, globs in manifest.items():
        hits = [f for f in files if any(fnmatch.fnmatch(f, g) for g in globs)]
        if hits:
            selected.setdefault(service_key, f"declared dep ({hits[0]})")
            matched.update(hits)

    dropped = [f for f in files if f not in matched]
    return FanoutDecision(selected=selected, dropped=dropped)


def x_infra2_stacks(root: Path = _ROOT) -> dict[str, str]:
    """Service key -> compose path of each stack whose ``compose.yaml`` is x-infra2.

    Derived from the files, so a stack that migrates needs no declaration.
    """
    from common.deploy.compose_compile import has_x_infra2

    stacks: dict[str, str] = {}
    for top in CANONICAL_SERVICE_ROOTS:
        for compose in sorted((root / top).rglob("compose.yaml")):
            rel = compose.relative_to(root).as_posix()
            key = service_key_from_path(rel)
            if key and has_x_infra2(compose.read_text(encoding="utf-8")):
                stacks.setdefault(key, rel)
    return stacks


def _config_hash_inputs(compose_paths, root: Path):
    """Yield (service key, input path) for every file the config hash reads (#1117).

    The config hash reads every file a service's compose builds from or mounts:
    the Dockerfile, its COPY/ADD sources resolved against the build context, and
    each relative bind mount (`config_hash._compose_artifact_files`).

    Raises on a compose file that is not valid YAML or not in a service
    directory: an unread compose has no inputs, and a guard that reads none
    passes while it checks nothing.
    """
    import yaml

    from common.deploy.config_hash import _compose_artifact_files

    for compose in compose_paths:
        compose = Path(compose).resolve()
        key = service_key_from_path(compose.relative_to(root).as_posix())
        if key is None:
            raise ValueError(f"{compose} is not in a service directory")
        text = compose.read_text(encoding="utf-8")
        safe_load_text(yaml, text)
        for path in _compose_artifact_files(str(compose), text):
            # The hash reads through a symlink and labels the input by its target, so
            # the audit checks the target too: a link under a declared tree can point
            # at a file that no glob fans out.
            yield key, Path(path).resolve()


def config_hash_input_count(compose_paths, root: Path = _ROOT) -> int:
    """How many files the config hash reads across `compose_paths`.

    Zero means the audit read nothing, so a pass would prove nothing.
    """
    return sum(1 for _ in _config_hash_inputs(compose_paths, root.resolve()))


def fanout_coverage_violations(
    compose_paths, manifest: dict[str, list[str]] | None = None, root: Path = _ROOT
) -> list[str]:
    """Config-hash inputs that would not fan out to their service (#1117).

    An input outside the service directory that no manifest glob matches changes
    the hash, yet a change to it selects no service, so a release leaves the
    service on stale input. Returns sorted "service_key: repo-relative path".
    """
    root = root.resolve()
    if manifest is None:
        manifest = load_dependency_manifest()
    violations: set[str] = set()
    for key, path in _config_hash_inputs(compose_paths, root):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            violations.add(f"{key}: {path} (outside the repository)")
            continue
        if key not in match_changed_services([rel], manifest=manifest):
            violations.add(f"{key}: {rel}")
    return sorted(violations)
