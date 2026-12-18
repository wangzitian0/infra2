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
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from common.core.constants import REPO_ROOT
from common.core.ref_worktree import run_at_ref

_ROOT = REPO_ROOT
MANIFEST_REL_PATH = "docs/ssot/deploy-dependencies.yaml"
DEFAULT_MANIFEST = _ROOT / "docs" / "ssot" / "deploy-dependencies.yaml"


def _app_roots() -> tuple[str, ...]:
    """The id of each App, in the order of the App table (``harness/apps.yaml``)."""
    # Imported here: instance_names needs PyYAML, and this module imports without it.
    from common.deploy.instance_names import app_layers

    return tuple(app_layers(_ROOT))


#: ``{app}`` in a glob of ``deploy-dependencies.yaml`` stands for each App id of the App
#: table; ``{canary}`` in a service key (and in its globs) for each Canary App id (a row
#: with ``release_line``). A new App row then needs no edit of the manifest.
APP_TOKEN = "{app}"
CANARY_TOKEN = "{canary}"


def _app_table() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(each App id, each Canary App id), in the order of the App table."""
    # Imported here: instance_names needs PyYAML, and this module imports without it.
    from common.deploy.instance_names import load_app_rows

    rows = load_app_rows(_ROOT / "harness" / "apps.yaml")
    return tuple(r.id for r in rows), tuple(r.id for r in rows if r.release_line)


def _expand_key(key: str, canaries: tuple[str, ...]) -> list[tuple[str, str | None]]:
    """(service key, Canary id) for one manifest key: one per Canary App for a ``{canary}`` key."""
    if CANARY_TOKEN not in key:
        return [(key, None)]
    return [(key.replace(CANARY_TOKEN, c), c) for c in canaries]


def _expand_globs(
    globs: list[str], apps: tuple[str, ...], canary: str | None
) -> list[str]:
    out: list[str] = []
    for glob in globs:
        if canary is not None:
            glob = glob.replace(CANARY_TOKEN, canary)
        if APP_TOKEN in glob:
            out.extend(glob.replace(APP_TOKEN, a) for a in apps)
        else:
            out.append(glob)
    return out


def canonical_service_roots() -> tuple[str, ...]:
    """Each top directory that holds service stacks: ``platform``, each App, ``bootstrap``."""
    return ("platform", *_app_roots(), "bootstrap")


def _is_ignored_doc_path(file_path: str) -> bool:
    """Markdown documentation edits never alter runtime containers or images."""
    return str(file_path).strip().lower().endswith(".md")


def service_key_from_path(file_path: str) -> str | None:
    """Map a changed file under a service directory to its service key.

    Mirrors the layout used by the iac-runner SERVICE_TASK_MAP / ALL_SERVICES:
    platform/<NN>.<svc>/...        -> platform/<svc>
    <app>/<app>/<NN>.<svc>/...     -> <app>/<svc>
    <app>/<app>/preview/...        -> <app>/preview
    bootstrap/<NN>.<svc>/...       -> bootstrap/<svc-with-dashes>
    bootstrap/templates/...        -> bootstrap/templates
    Anything else (common/, tools/, docs/, *.md, repo root) -> None (no own-dir owner).
    """
    if _is_ignored_doc_path(file_path):
        return None
    parts = file_path.split("/")
    if parts[0] == "platform" and len(parts) >= 2 and "." in parts[1]:
        return f"platform/{parts[1].split('.', 1)[1]}"
    if parts[0] in _app_roots() and len(parts) >= 3:
        if "." in parts[2]:
            return f"{parts[0]}/{parts[2].split('.', 1)[1]}"
        if parts[2] == "preview":
            return f"{parts[0]}/preview"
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
    return manifest_from_raw(raw)


def manifest_from_raw(raw: dict | None) -> dict[str, list[str]]:
    """Convert parsed ``deploy-dependencies.yaml`` mapping into ``{service: [globs]}``."""
    if not isinstance(raw, dict):
        return {}
    services = raw.get("services") or {}
    if not isinstance(services, dict):
        return {}
    entries = [
        (str(key), [str(g) for g in ((spec or {}).get("depends_on") or [])])
        for key, spec in services.items()
    ]
    if not any(
        APP_TOKEN in s or CANARY_TOKEN in s
        for key, deps in entries
        for s in (key, *deps)
    ):
        return dict(entries)
    apps, canaries = _app_table()
    result: dict[str, list[str]] = {}
    for key, deps in entries:
        for service, canary in _expand_key(key, canaries):
            if service in result:
                raise ValueError(
                    f"{MANIFEST_REL_PATH}: service {service!r} is declared twice"
                )
            result[service] = _expand_globs(deps, apps, canary)
    for service, globs in result.items():
        left = [s for s in (service, *globs) if APP_TOKEN in s or CANARY_TOKEN in s]
        if left:
            # `{app}` is for globs and `{canary}` for a key and its globs; any other use
            # would stay a literal that matches nothing.
            raise ValueError(f"{MANIFEST_REL_PATH}: placeholder left in {left!r}")
    return result


def _load_manifest_yaml_at_ref(
    repo_root: Path,
    rev: str | None = None,
    *,
    runner=subprocess.run,
) -> dict | None:
    """Parse ``docs/ssot/deploy-dependencies.yaml`` at ``rev`` (or working tree when None)."""
    import yaml

    text: str | None = None
    if _is_valid_git_ref(rev):
        try:
            shown = runner(
                ["git", "show", f"{rev}:{MANIFEST_REL_PATH}"],
                cwd=repo_root,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if shown.returncode != 0:
            return None
        text = shown.stdout or ""
    elif rev is not None:
        return None
    else:
        target = Path(repo_root) / MANIFEST_REL_PATH
        if not target.is_file():
            return None
        text = target.read_text(encoding="utf-8")

    try:
        parsed = safe_load_text(yaml, text)
    except Exception:  # noqa: BLE001 - malformed YAML falls back fail-closed
        return None
    if parsed is None:
        return {}
    return parsed if isinstance(parsed, dict) else None


def resolve_after_manifest(
    repo_root: Path = _ROOT,
    *,
    after: str | None = None,
    runner=subprocess.run,
) -> tuple[dict | None, dict[str, list[str]]]:
    """Return ``(after_raw, after_manifest)`` preferring ``after`` ref, falling back to working tree."""
    after_raw = _load_manifest_yaml_at_ref(repo_root, after, runner=runner)
    if after_raw is None and after is not None:
        after_raw = _load_manifest_yaml_at_ref(repo_root, None, runner=runner)
    if after_raw is not None:
        return after_raw, manifest_from_raw(after_raw)
    return None, load_dependency_manifest()


def diff_manifest_changed_services(
    repo_root: Path = _ROOT,
    *,
    before: str | None = None,
    after: str | None = None,
    runner=subprocess.run,
) -> tuple[list[str] | None, dict[str, list[str]]]:
    """Return ``(changed_service_keys_or_None, after_manifest)`` for ``deploy-dependencies.yaml``.

    Returns ``None`` for ``changed_service_keys`` (fail-closed -> select all ``iac_pinned``)
    when ``before`` is absent/unreadable, either YAML is invalid/non-mapping, top-level
    non-``services`` keys changed, or ``services`` is not a mapping.
    """
    after_raw, after_manifest = resolve_after_manifest(
        repo_root, after=after, runner=runner
    )
    if not _is_valid_git_ref(before):
        return None, after_manifest
    before_raw = _load_manifest_yaml_at_ref(repo_root, before, runner=runner)
    if before_raw is None or after_raw is None:
        return None, after_manifest
    before_other = {k: v for k, v in before_raw.items() if k != "services"}
    after_other = {k: v for k, v in after_raw.items() if k != "services"}
    if before_other != after_other:
        return None, after_manifest
    before_services = before_raw.get("services")
    after_services = after_raw.get("services")
    if before_services is None:
        before_services = {}
    if after_services is None:
        after_services = {}
    if not isinstance(before_services, dict) or not isinstance(after_services, dict):
        return None, after_manifest
    all_keys = sorted(set(before_services) | set(after_services))
    changed_raw = [
        str(key)
        for key in all_keys
        if before_services.get(key) != after_services.get(key)
    ]
    if not any(CANARY_TOKEN in key for key in changed_raw):
        return changed_raw, after_manifest
    # A changed ``{canary}`` entry changes the dependencies of each Canary App.
    _, canaries = _app_table()
    changed_keys = [s for key in changed_raw for s, _ in _expand_key(key, canaries)]
    return list(dict.fromkeys(changed_keys)), after_manifest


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
    """Names of composes with Dokploy `autoDeploy=true` or unreadable `autoDeploy` not allowlisted.

    Necessity guard: IaC (the iac-runner) must be the single deploy trigger, so
    Dokploy's native autoDeploy must be off everywhere except an explicit
    allowlist of services intentionally left on Dokploy-native deploy. Missing or
    ``None`` ``autoDeploy`` fails closed as ``"<name> (autoDeploy unreadable)"``.

    `composes`: iterable of dicts with at least `name` and `autoDeploy`.
    """
    allow = allowlist or set()
    violations: list[str] = []
    for c in composes:
        raw_name = c.get("name")
        if raw_name in allow:
            continue
        name = raw_name if raw_name is not None else "<unknown>"
        if "autoDeploy" not in c or c.get("autoDeploy") is None:
            violations.append(f"{name} (autoDeploy unreadable)")
        elif c.get("autoDeploy"):
            violations.append(name)
    return sorted(violations)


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


_COMPILE_AT_REF_TIMEOUT_S = 60
_SECRET_ENV_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PRIVATE|WEBHOOK|API_KEY|_KEY$", re.I
)
_COMPILE_AT_REF_SCRIPT = r"""
import hashlib, json, sys
from pathlib import Path

sys.path.insert(0, ".")
from common.deploy.compose_compile import compile_stack, vault_template_for

out = {}
for rel in json.loads(sys.stdin.read()):
    path = Path(rel)
    if not path.is_file():
        out[rel] = None
        continue
    try:
        text = path.read_text(encoding="utf-8")
        vault_template = vault_template_for(rel, text)
        compiled = compile_stack(text, vault_template=vault_template)
        out[rel] = hashlib.sha256(compiled.encode("utf-8")).hexdigest()
    except Exception:
        out[rel] = None
print("REF_COMPILED " + json.dumps(out))
"""


def _is_valid_git_ref(ref: str | None) -> bool:
    if not ref:
        return False
    stripped = str(ref).strip()
    return bool(stripped) and set(stripped) != {"0"}


def _is_ancestor_commit(ref: str, *targets: str, repo_root: Path) -> bool:
    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
    )
    if verify.returncode != 0:
        return False
    for target in targets:
        if not _is_valid_git_ref(target):
            continue
        check = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ref, target],
            cwd=repo_root,
            capture_output=True,
        )
        if check.returncode == 0:
            return True
    return False


def _compiled_hashes_at_ref(
    ref: str,
    compose_rels: list[str],
    *,
    repo_root: Path,
    ancestor_targets: tuple[str, ...],
) -> dict[str, str | None] | None:
    """Compile all x-infra2 stacks using ``ref``'s own code in one subprocess."""
    if not _is_ancestor_commit(ref, *ancestor_targets, repo_root=repo_root):
        return None
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV_RE.search(k)}
    try:
        proc = run_at_ref(
            ref,
            [sys.executable, "-c", _COMPILE_AT_REF_SCRIPT],
            root=repo_root,
            timeout=_COMPILE_AT_REF_TIMEOUT_S,
            env=env,
            stdin=json.dumps(compose_rels),
        )
    except Exception:  # noqa: BLE001 - conservative fallback on git/subprocess failure
        return None
    if proc.returncode != 0:
        return None
    line = next(
        (x for x in proc.stdout.splitlines() if x.startswith("REF_COMPILED ")), None
    )
    if line is None:
        return None
    try:
        parsed = json.loads(line.removeprefix("REF_COMPILED "))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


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
    if not stacks:
        return False
    if not (_is_valid_git_ref(before_ref) and _is_valid_git_ref(after_ref)):
        for service_key in stacks:
            selected.setdefault(
                service_key, f"x-infra2 compiler input ({compiler_hits[0]})"
            )
        return True

    candidates = [
        (service_key, compose_rel)
        for service_key, compose_rel in stacks.items()
        if service_key not in selected
    ]
    if not candidates:
        return False

    compose_rels = [compose_rel for _, compose_rel in candidates]
    ancestor_targets = (str(after_ref), "HEAD", "origin/main", "main")
    before_hashes = _compiled_hashes_at_ref(
        str(before_ref),
        compose_rels,
        repo_root=repo_root,
        ancestor_targets=ancestor_targets,
    )
    after_hashes = _compiled_hashes_at_ref(
        str(after_ref),
        compose_rels,
        repo_root=repo_root,
        ancestor_targets=ancestor_targets,
    )
    if before_hashes is None or after_hashes is None:
        for service_key, _ in candidates:
            selected.setdefault(
                service_key, f"x-infra2 compiler input ({compiler_hits[0]})"
            )
        return True

    added = False
    for service_key, compose_rel in candidates:
        compiled_before = before_hashes.get(compose_rel)
        compiled_after = after_hashes.get(compose_rel)
        if (
            compiled_before is None
            or compiled_after is None
            or compiled_before != compiled_after
        ):
            selected.setdefault(
                service_key, f"x-infra2 compiler input ({compiler_hits[0]})"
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
    for top in canonical_service_roots():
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
