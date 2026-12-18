"""Read-only validation for the workspace harness repository inventory."""

from __future__ import annotations

import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import yaml

Runner = Callable[..., subprocess.CompletedProcess]

SCHEMA_VERSION = 1
RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
ALLOWED_CHECKOUTS = {"root", "remote"}
ALLOWED_ROLES = {
    "infrastructure-control-plane",
    "cross-repository-contract",
    "external-application",
}
ALLOWED_GOVERNANCE = {"local", "coordinated", "autonomous"}
ALLOWED_CONTRACTS = {"pinned", "snapshot"}
# "none" is the only defined value today: a checkout so declared does not carry a
# Repo-layer rules projection (no AGENTS.md/CLAUDE.md expected there) — its
# constraints travel through a published artifact and its own README/pyproject
# instead (core.harness.md §1; dev_env #51). Absent the key, the default stays
# "a Repo layer exists", so this is opt-out, not opt-in.
ALLOWED_RULES_LAYER = {"none"}
# `health` maps an environment to the https URL of an App health endpoint (`status --online`).
HEALTH_ENVIRONMENTS = ("staging", "production")
#: The App table, relative to the workspace root (`common.deploy.instance_names`).
APP_TABLE = "harness/apps.yaml"


def _git(
    checkout: Path,
    *args: str,
    runner: Runner = subprocess.run,
) -> subprocess.CompletedProcess:
    return runner(
        ["git", "-C", str(checkout), *args],
        capture_output=True,
        text=True,
    )


def _value(
    checkout: Path,
    *args: str,
    runner: Runner = subprocess.run,
) -> str | None:
    completed = _git(checkout, *args, runner=runner)
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


class HarnessManifestError(ValueError):
    """Raised when the inventory cannot be decoded as a mapping."""


@dataclass(frozen=True)
class Finding:
    level: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class CheckResult:
    repository_count: int
    findings: tuple[Finding, ...]

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(item for item in self.findings if item.level == "error")

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(item for item in self.findings if item.level == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "repository_count": self.repository_count,
            "errors": [item.to_dict() for item in self.errors],
            "warnings": [item.to_dict() for item in self.warnings],
        }


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise HarnessManifestError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise HarnessManifestError(f"{path} must contain a YAML mapping")
    return raw


def _inside(base: Path, relative: str) -> Path | None:
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base.resolve())
    except ValueError:
        return None
    return candidate


def _error(findings: list[Finding], code: str, message: str) -> None:
    findings.append(Finding("error", code, message))


def _is_https_url(url: Any) -> bool:
    """True for an https URL with a host, a valid port and no user information."""
    if not isinstance(url, str):
        return False
    if any(ch.isspace() or not ch.isprintable() for ch in url):
        return False
    try:
        u = urlsplit(url)
        _ = u.port  # raises ValueError for a port that is not a number in 0-65535
    except ValueError:
        return False
    return url.startswith("https://") and bool(u.hostname) and "@" not in u.netloc


def _validate_health(
    repository_id: str, checkout: str, health: Any, findings: list[Finding]
) -> None:
    if health is None:
        return
    if checkout == "root":
        _error(
            findings,
            "health",
            f"{repository_id} root checkout cannot declare health URLs",
        )
        return
    if (
        not isinstance(health, dict)
        or set(health) - set(HEALTH_ENVIRONMENTS)
        or not health
    ):
        message = f"{repository_id} health must map staging and/or production to a URL"
        _error(findings, "health", message)
        return
    for environment, url in health.items():
        if not _is_https_url(url):
            message = f"{repository_id} health.{environment} must be an https URL"
            _error(findings, "health-url", message)


def _validate_release_tag(
    repository_id: str, role: str, release_tag: Any, findings: list[Finding]
) -> None:
    if role == "external-application":
        if not isinstance(release_tag, str) or not RELEASE_TAG_RE.fullmatch(
            release_tag
        ):
            _error(
                findings,
                "release-tag",
                f"{repository_id} external-application must declare release_tag matching vX.Y.Z",
            )
        return
    if release_tag is not None and (
        not isinstance(release_tag, str) or not RELEASE_TAG_RE.fullmatch(release_tag)
    ):
        _error(
            findings,
            "release-tag",
            f"{repository_id} release_tag must match vX.Y.Z",
        )


def _validate_app_releases(
    repository_id: str,
    checkout: str,
    app_releases: Any,
    findings: list[Finding],
) -> None:
    if app_releases is None:
        return
    if not isinstance(app_releases, dict):
        _error(
            findings,
            "app-releases",
            f"{repository_id} app_releases must be a mapping",
        )
        return
    for service_id, entry in app_releases.items():
        if not isinstance(service_id, str) or "/" not in service_id:
            _error(
                findings,
                "app-releases",
                f"{repository_id} app_releases key {service_id!r} must be '<app>/app'",
            )
            continue
        if not isinstance(entry, dict):
            _error(
                findings,
                "app-releases",
                f"{repository_id} app_releases.{service_id} must be a mapping",
            )
            continue
        tag = entry.get("release_tag")
        if not isinstance(tag, str) or not RELEASE_TAG_RE.fullmatch(tag):
            _error(
                findings,
                "release-tag",
                f"{repository_id} app_releases.{service_id}.release_tag must match vX.Y.Z",
            )
        _validate_health(
            f"{repository_id}.{service_id}",
            checkout,
            entry.get("health"),
            findings,
        )


def _validate_app_table_binding(
    root: Path, repository_id: str, app_releases: Any, findings: list[Finding]
) -> None:
    """The release rows of a repository name the App rows of ``harness/apps.yaml`` that it
    holds, and each health URL is the one that the App table gives (#2518 slice 1.6).

    A repository with ``app_releases`` (one repository, several Apps) holds a row for each
    App whose ``repository`` is its id, and no other. The URL of an environment is
    ``https://<host>/api/health``, with the host of ``instance_names``.
    """
    if not isinstance(app_releases, dict) or not (root / APP_TABLE).is_file():
        return
    from common.core.environ import infra_domain
    from common.deploy.instance_names import instance_names, load_app_rows

    rows = {
        f"{row.id}/app": row
        for row in load_app_rows(root / APP_TABLE)
        if row.repository == repository_id
    }
    keys = {key for key in app_releases if isinstance(key, str)}
    if missing := sorted(set(rows) - keys):
        _error(
            findings,
            "app-table-drift",
            f"{repository_id} app_releases lacks {missing}: {APP_TABLE} names them for this repository",
        )
    if extra := sorted(keys - set(rows)):
        _error(
            findings,
            "app-table-drift",
            f"{repository_id} app_releases has {extra}: no row of {APP_TABLE} names this repository for them",
        )
    domain = infra_domain()
    for key in sorted(keys & set(rows)):
        health = (app_releases.get(key) or {}).get("health")
        if not isinstance(health, dict):
            continue
        for environment, url in sorted(health.items()):
            if environment not in HEALTH_ENVIRONMENTS:
                continue
            host = instance_names(rows[key], environment, platform_domain=domain).host
            if url != (expected := f"https://{host}/api/health"):
                _error(
                    findings,
                    "health-app-table-drift",
                    f"{repository_id} app_releases.{key}.health.{environment} {url!r} is not {expected!r}, the route of the App table",
                )


def _validate_external_app_registry_binding(
    root: Path,
    repository_id: str,
    relative: str,
    role: str,
    health: Any,
    findings: list[Finding],
) -> None:
    if role != "external-application":
        return
    if not (root / "common" / "core" / "registry.py").is_file():
        return
    from common.core.environ import infra_domain
    from common.core.registry import service_attrs
    from common.observability.probe_specs import render_public_route_spec_text

    app_name = Path(relative).name if relative else repository_id
    service_id = f"{app_name.replace('-', '_')}/app"
    attrs = service_attrs()
    if service_id not in attrs:
        _error(
            findings,
            "app-registry",
            f"{repository_id} external-application has no registered service {service_id!r} in common/core/registry.py",
        )
        return
    if not isinstance(health, dict):
        return
    for environment, url in health.items():
        if environment not in HEALTH_ENVIRONMENTS or not _is_https_url(url):
            continue
        rendered = render_public_route_spec_text(environment, infra_domain())
        expected_urls = [
            row[2]
            for line in rendered.splitlines()
            if len(row := line.split("|")) > 7 and row[7] == service_id
        ]
        if url not in expected_urls:
            _error(
                findings,
                "health-registry-drift",
                f"{repository_id} health.{environment} {url!r} does not match service registry route {expected_urls!r} for {service_id}",
            )


def _validate_workspace_section(
    root: Path, workspace: Any, findings: list[Finding]
) -> dict[str, Any]:
    if not isinstance(workspace, dict):
        _error(findings, "workspace", "workspace must be a mapping")
        return {}
    if not isinstance(workspace.get("id"), str) or not workspace.get("id"):
        _error(findings, "workspace-id", "workspace.id must be a non-empty string")

    preferences = workspace.get("preferences", [])
    if not isinstance(preferences, list) or not all(
        isinstance(item, str) for item in preferences
    ):
        _error(findings, "preferences", "workspace.preferences must be a string list")
    else:
        for relative in preferences:
            path = _inside(root, relative)
            if path is None or not path.is_file():
                _error(findings, "preference-path", f"missing preference: {relative}")
    return workspace


def _validate_repository_entry(
    root: Path,
    repository: Any,
    index: int,
    findings: list[Finding],
) -> tuple[str, str, str, str] | None:
    label = f"repositories[{index}]"
    if not isinstance(repository, dict):
        _error(findings, "repository", f"{label} must be a mapping")
        return None

    required_strings = (
        "id",
        "checkout",
        "role",
        "governance",
        "source",
        "release_identity",
    )
    missing = [
        field
        for field in required_strings
        if not isinstance(repository.get(field), str) or not repository[field]
    ]
    if missing:
        _error(findings, "repository-fields", f"{label} missing: {', '.join(missing)}")
        return None

    repository_id = repository["id"]
    checkout = repository["checkout"]
    role = repository["role"]
    governance = repository["governance"]
    raw_path = repository.get("path")
    relative = ""

    if checkout not in ALLOWED_CHECKOUTS:
        _error(findings, "checkout", f"{repository_id} has unsupported checkout")
        if isinstance(raw_path, str):
            relative = raw_path
    elif checkout == "root":
        if not isinstance(raw_path, str) or raw_path != ".":
            _error(
                findings,
                "root-checkout",
                f"{repository_id} root checkout must use path '.'",
            )
        relative = raw_path if isinstance(raw_path, str) else ""
    elif checkout == "remote":
        if raw_path is not None:
            if not isinstance(raw_path, str) or not raw_path:
                _error(
                    findings,
                    "repository-path",
                    f"{repository_id} path must be a non-empty string when provided",
                )
            elif raw_path == ".":
                _error(
                    findings,
                    "remote-checkout",
                    f"{repository_id} remote checkout cannot use path '.'",
                )
                relative = raw_path
            else:
                relative = raw_path
                if _inside(root, relative) is None:
                    _error(
                        findings,
                        "repository-path",
                        f"{repository_id} escapes workspace root",
                    )

    if role not in ALLOWED_ROLES:
        _error(findings, "role", f"{repository_id} has unsupported role: {role}")
    if governance not in ALLOWED_GOVERNANCE:
        _error(
            findings,
            "governance",
            f"{repository_id} has unsupported governance: {governance}",
        )

    rules_layer = repository.get("rules_layer")
    if rules_layer is not None and (
        not isinstance(rules_layer, str) or rules_layer not in ALLOWED_RULES_LAYER
    ):
        _error(
            findings,
            "rules-layer",
            f"{repository_id} has unsupported rules_layer: {rules_layer!r}",
        )

    contract = repository.get("contract")
    if contract is not None and (
        not isinstance(contract, str) or contract not in ALLOWED_CONTRACTS
    ):
        _error(
            findings,
            "contract",
            f"{repository_id} has unsupported contract: {contract!r}",
        )

    _validate_health(repository_id, checkout, repository.get("health"), findings)
    _validate_release_tag(repository_id, role, repository.get("release_tag"), findings)
    _validate_app_releases(
        repository_id, checkout, repository.get("app_releases"), findings
    )
    _validate_app_table_binding(
        root, repository_id, repository.get("app_releases"), findings
    )
    _validate_external_app_registry_binding(
        root, repository_id, relative, role, repository.get("health"), findings
    )

    expected_gov = {
        "infrastructure-control-plane": "local",
        "cross-repository-contract": "coordinated",
        "external-application": "autonomous",
    }.get(role)
    if expected_gov is not None and governance != expected_gov:
        _error(
            findings,
            "governance-role",
            f"{repository_id} role {role} requires governance {expected_gov}",
        )

    authority = repository.get("authority")
    if (
        not isinstance(authority, list)
        or not authority
        or not all(isinstance(item, str) for item in authority)
    ):
        _error(
            findings,
            "authority",
            f"{repository_id} authority must be a non-empty string list",
        )
        authority = []

    if checkout != "root":
        return repository_id, relative, checkout, role

    checkout_path = _inside(root, relative) if relative else None
    if checkout_path is None:
        if relative:
            _error(
                findings, "repository-path", f"{repository_id} escapes workspace root"
            )
        return repository_id, relative, checkout, role

    if not checkout_path.is_dir():
        _error(
            findings,
            "checkout-missing",
            f"{repository_id} checkout is not initialized: {relative}",
        )
        return repository_id, relative, checkout, role

    for authority_path in authority:
        resolved = _inside(checkout_path, authority_path)
        if resolved is None or not resolved.is_file():
            _error(
                findings,
                "authority-path",
                f"{repository_id} missing authority: {authority_path}",
            )

    return repository_id, relative, checkout, role


def _validate_workspace_focus(
    workspace: dict[str, Any],
    repository_ids: set[str],
    governance_by_id: dict[str, str],
    role_by_id: dict[str, str],
    findings: list[Finding],
) -> None:
    focus = workspace.get("focus")
    if (
        not isinstance(focus, list)
        or not focus
        or not all(isinstance(item, str) for item in focus)
    ):
        _error(findings, "focus", "workspace.focus must be a non-empty string list")
        return
    if len(focus) != len(set(focus)):
        _error(findings, "focus-duplicate", "workspace.focus contains duplicates")
    for repository_id in focus:
        if repository_id not in repository_ids:
            _error(findings, "focus-id", f"unknown focus repository: {repository_id}")
        elif (
            governance_by_id.get(repository_id) == "autonomous"
            or role_by_id.get(repository_id) == "external-application"
        ):
            _error(
                findings,
                "focus-autonomy",
                f"autonomous repository cannot be workspace focus: {repository_id}",
            )


def validate_manifest(
    root: Path,
    manifest: dict[str, Any],
) -> CheckResult:
    findings: list[Finding] = []
    if manifest.get("schema_version") != SCHEMA_VERSION:
        _error(
            findings,
            "schema-version",
            f"schema_version must be {SCHEMA_VERSION}",
        )

    workspace = _validate_workspace_section(root, manifest.get("workspace"), findings)

    repositories = manifest.get("repositories")
    if not isinstance(repositories, list):
        _error(findings, "repositories", "repositories must be a list")
        return CheckResult(0, tuple(findings))

    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    repository_ids: set[str] = set()
    governance_by_id: dict[str, str] = {}
    role_by_id: dict[str, str] = {}
    root_checkouts: list[str] = []

    for index, repository in enumerate(repositories):
        res = _validate_repository_entry(
            root=root,
            repository=repository,
            index=index,
            findings=findings,
        )
        if res is None:
            continue
        repository_id, relative, checkout, role = res
        repository_ids.add(repository_id)
        governance_by_id[repository_id] = repository.get("governance", "")
        role_by_id[repository_id] = role
        if checkout == "root":
            root_checkouts.append(repository_id)

        if repository_id in seen_ids:
            _error(
                findings, "duplicate-id", f"duplicate repository id: {repository_id}"
            )
        if relative and relative in seen_paths:
            _error(findings, "duplicate-path", f"duplicate repository path: {relative}")
        seen_ids.add(repository_id)
        if relative:
            seen_paths.add(relative)

    if len(root_checkouts) != 1:
        _error(
            findings,
            "root-count",
            f"workspace must contain exactly one root checkout, found {len(root_checkouts)}",
        )

    _validate_workspace_focus(
        workspace, repository_ids, governance_by_id, role_by_id, findings
    )

    return CheckResult(len(repositories), tuple(findings))


def check_workspace(
    root: Path,
    manifest_path: Path | None = None,
) -> CheckResult:
    path = manifest_path or root / "harness" / "repos.yaml"
    try:
        manifest = load_manifest(path)
    except HarnessManifestError as exc:
        return CheckResult(0, (Finding("error", "manifest-read", str(exc)),))
    return validate_manifest(root, manifest)


__all__ = [
    "ALLOWED_CHECKOUTS",
    "ALLOWED_CONTRACTS",
    "ALLOWED_GOVERNANCE",
    "ALLOWED_ROLES",
    "ALLOWED_RULES_LAYER",
    "CheckResult",
    "Finding",
    "HEALTH_ENVIRONMENTS",
    "HarnessManifestError",
    "RELEASE_TAG_RE",
    "Runner",
    "SCHEMA_VERSION",
    "check_workspace",
    "load_manifest",
    "validate_manifest",
]
