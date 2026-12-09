"""Infra2 Core Domain Constants (SSOT)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_REPOS_YAML = REPO_ROOT / "harness" / "repos.yaml"

PRODUCTION = "production"
STAGING = "staging"
PREVIEW = "preview"

DEPLOYMENT_ENV_PRODUCTION = PRODUCTION
DEPLOYMENT_ENV_STAGING = STAGING
DEPLOYMENT_ENV_PREVIEW = PREVIEW
STATEFUL_DEPLOY_ENVIRONMENTS = (
    DEPLOYMENT_ENV_PREVIEW,
    DEPLOYMENT_ENV_STAGING,
    DEPLOYMENT_ENV_PRODUCTION,
)

MANAGED_BY = "infra2"
DOCKER_LABEL_PREFIX = "party.zitian.infra"
IDENTITY_SCHEMA_VERSION = "v1"
PREVIEW_KINDS = ("branch", "pr")

# The health route of an App and of the Canary Todo. It answers GET with no login.
# It is in `infra2_sdk._core.PROBE_PATHS`. That SDK name is private, so this copy stays.
APP_HEALTH_PATH = "/api/health"

# The tries, and the pause between tries, of the public edge and ingress checks.
PUBLIC_PROBE_ATTEMPTS = 4
PUBLIC_PROBE_PAUSE_SECONDS = 3.0

# The production promotion question (`[PROD GATEKEEPER]`), Standing decisions D3 (Workspace tier).
# The train asks it when this many merged PRs wait after the served production release, when the
# oldest of them waits this long, or when this many Staging-verified release tags wait after it.
PROD_PROMPT_PRS = 16
PROD_PROMPT_AGE_HOURS = 48.0
PROD_PROMPT_VERIFIED_TAGS = 4

# The Staging release tag, Standing decisions D3 (Workspace tier). `tools/release_tag.py` cuts it
# when this many merged PRs wait after the newest release tag, or when the oldest of them waits
# this long.
STAGING_TAG_PRS = 4
STAGING_TAG_AGE_HOURS = 4.0

# GitHub Repository Configuration
GITHUB_OWNER = "wangzitian0"
GITHUB_REPO = "infra2"
GITHUB_BRANCH = "main"

_DEFAULT_APP_SOURCES: dict[str, str] = {
    "finance_report/app": "wangzitian0/finance_report",
    "truealpha/app": "wangzitian0/truealpha",
}
_DEFAULT_APP_REPO_ID_TO_SERVICE: dict[str, str] = {
    "finance-report": "finance_report/app",
    "truealpha": "truealpha/app",
}
_DEFAULT_SERVICE_TO_SUBMODULE_PATH: dict[str, str] = {
    "finance_report/app": "repos/finance_report",
    "truealpha/app": "repos/truealpha",
}
_DEFAULT_APP_SDK_LOCKS: dict[str, str] = {
    "finance_report/app": "apps/backend/uv.lock",
    "truealpha/app": "uv.lock",
}


def _repo_slug(raw_source: str) -> str:
    cleaned = raw_source.strip().removesuffix(".git").rstrip("/")
    if cleaned.startswith("https://github.com/"):
        return cleaned.removeprefix("https://github.com/")
    if cleaned.startswith("http://github.com/"):
        return cleaned.removeprefix("http://github.com/")
    return cleaned


def _parse_repos_yaml_stdlib(raw_text: str) -> dict[str, object]:
    """Minimal stdlib parser for ``harness/repos.yaml`` when PyYAML is not installed."""
    repositories: list[dict[str, object]] = []
    repos_map: dict[str, dict[str, str]] = {}
    section = ""
    current_item: dict[str, object] | None = None
    in_app_releases = False
    current_release_service = ""
    current_repo_key = ""

    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1].strip()
            current_item = None
            in_app_releases = False
            current_release_service = ""
            current_repo_key = ""
            continue
        if section == "repositories":
            if indent == 2 and stripped.startswith("- "):
                current_item = {}
                repositories.append(current_item)
                in_app_releases = False
                current_release_service = ""
                kv = stripped[2:].strip()
                if ":" in kv:
                    k, _, v = kv.partition(":")
                    current_item[k.strip()] = v.strip().strip("'\"")
            elif indent == 4 and current_item is not None and ":" in stripped:
                k, _, v = stripped.partition(":")
                key = k.strip()
                val = v.strip().strip("'\"")
                if key == "app_releases" and not val:
                    in_app_releases = True
                    current_release_service = ""
                    current_item.setdefault("app_releases", {})
                else:
                    in_app_releases = False
                    current_release_service = ""
                    if val:
                        current_item[key] = val
            elif (
                indent == 6
                and in_app_releases
                and current_item is not None
                and stripped.endswith(":")
            ):
                current_release_service = stripped[:-1].strip().strip("'\"")
                app_releases = current_item.setdefault("app_releases", {})
                if isinstance(app_releases, dict):
                    app_releases[current_release_service] = {}
            elif (
                indent == 8
                and in_app_releases
                and current_item is not None
                and current_release_service
                and ":" in stripped
            ):
                k, _, v = stripped.partition(":")
                val = v.strip().strip("'\"")
                app_releases = current_item.get("app_releases")
                if val and isinstance(app_releases, dict):
                    entry = app_releases.get(current_release_service)
                    if isinstance(entry, dict):
                        entry[k.strip()] = val
        elif section == "repos":
            if indent == 2 and stripped.endswith(":"):
                current_repo_key = stripped[:-1].strip().strip("'\"")
                repos_map[current_repo_key] = {}
            elif indent >= 4 and current_repo_key and ":" in stripped:
                k, _, v = stripped.partition(":")
                val = v.strip().strip("'\"")
                if val:
                    repos_map[current_repo_key][k.strip()] = val

    out: dict[str, object] = {}
    if repositories:
        out["repositories"] = repositories
    if repos_map:
        out["repos"] = repos_map
    return out


def _load_repos_yaml_data(
    repos_yaml: Path = HARNESS_REPOS_YAML,
) -> Mapping[str, object] | None:
    if not repos_yaml.is_file():
        return None
    try:
        raw_text = repos_yaml.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(raw_text) or {}
    except ModuleNotFoundError:
        data = _parse_repos_yaml_stdlib(raw_text)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, Mapping) else None


def _load_app_sources_from_repos_yaml(
    repos_yaml: Path = HARNESS_REPOS_YAML,
) -> dict[str, str]:
    """Derive ``APP_SOURCES`` from ``harness/repos.yaml`` external-application entries."""
    data = _load_repos_yaml_data(repos_yaml)
    if data is None:
        return dict(_DEFAULT_APP_SOURCES)

    out: dict[str, str] = {}
    repositories = data.get("repositories")
    if isinstance(repositories, list):
        for entry in repositories:
            if not isinstance(entry, Mapping):
                continue
            raw_source = str(entry.get("source") or entry.get("repo") or "").strip()
            slug = _repo_slug(raw_source)
            app_releases = entry.get("app_releases")
            if slug and isinstance(app_releases, Mapping):
                for svc_key in app_releases:
                    svc = str(svc_key).strip()
                    if svc:
                        out[svc if "/" in svc else f"{svc}/app"] = slug
            if (
                entry.get("role") != "external-application"
                and "release_tag" not in entry
            ):
                continue
            raw_path = str(entry.get("path") or "").strip()
            raw_id = str(entry.get("id") or "").strip()
            app_name = Path(raw_path).name if raw_path else raw_id.replace("-", "_")
            if app_name and slug:
                out[f"{app_name}/app"] = slug

    repos_map = data.get("repos")
    if isinstance(repos_map, Mapping):
        for raw_key, entry in repos_map.items():
            if not isinstance(entry, Mapping):
                continue
            raw_source = str(entry.get("repo") or entry.get("source") or "").strip()
            app_name = str(raw_key).strip().replace("-", "_")
            slug = _repo_slug(raw_source)
            if app_name and slug:
                key = app_name if "/" in app_name else f"{app_name}/app"
                out[key] = slug

    return out if out else dict(_DEFAULT_APP_SOURCES)


def _load_app_repo_id_to_service(
    repos_yaml: Path = HARNESS_REPOS_YAML,
) -> dict[str, str]:
    """Derive ``{repo_id: service_id}`` from ``harness/repos.yaml`` external-application entries."""
    data = _load_repos_yaml_data(repos_yaml)
    if data is None:
        return dict(_DEFAULT_APP_REPO_ID_TO_SERVICE)

    out: dict[str, str] = {}
    repositories = data.get("repositories")
    if isinstance(repositories, list):
        for entry in repositories:
            if not isinstance(entry, Mapping):
                continue
            if (
                entry.get("role") != "external-application"
                and "release_tag" not in entry
            ):
                continue
            raw_id = str(entry.get("id") or "").strip()
            raw_path = str(entry.get("path") or "").strip()
            app_name = Path(raw_path).name if raw_path else raw_id.replace("-", "_")
            if raw_id and app_name:
                out[raw_id] = f"{app_name}/app"

    repos_map = data.get("repos")
    if isinstance(repos_map, Mapping):
        for raw_key, entry in repos_map.items():
            if not isinstance(entry, Mapping):
                continue
            repo_id = str(raw_key).strip()
            app_name = repo_id.replace("-", "_")
            if repo_id and app_name:
                key = app_name if "/" in app_name else f"{app_name}/app"
                out[repo_id] = key

    return out if out else dict(_DEFAULT_APP_REPO_ID_TO_SERVICE)


def _load_service_to_submodule_path(
    repos_yaml: Path = HARNESS_REPOS_YAML,
) -> dict[str, str]:
    """Derive ``{service_id: submodule_path}`` from ``harness/repos.yaml`` external-application entries."""
    data = _load_repos_yaml_data(repos_yaml)
    if data is None:
        return dict(_DEFAULT_SERVICE_TO_SUBMODULE_PATH)

    out: dict[str, str] = {}
    repositories = data.get("repositories")
    if isinstance(repositories, list):
        for entry in repositories:
            if not isinstance(entry, Mapping):
                continue
            raw_path = str(entry.get("path") or "").strip()
            app_releases = entry.get("app_releases")
            if raw_path and isinstance(app_releases, Mapping):
                for svc_key in app_releases:
                    svc = str(svc_key).strip()
                    if svc:
                        out[svc if "/" in svc else f"{svc}/app"] = raw_path
            if (
                entry.get("role") != "external-application"
                and "release_tag" not in entry
            ):
                continue
            raw_id = str(entry.get("id") or "").strip()
            app_name = Path(raw_path).name if raw_path else raw_id.replace("-", "_")
            sub_path = raw_path or (f"repos/{app_name}" if app_name else "")
            if app_name and sub_path:
                out[f"{app_name}/app"] = sub_path

    repos_map = data.get("repos")
    if isinstance(repos_map, Mapping):
        for raw_key, entry in repos_map.items():
            if not isinstance(entry, Mapping):
                continue
            app_name = str(raw_key).strip().replace("-", "_")
            raw_path = str(entry.get("path") or f"repos/{app_name}").strip()
            if app_name and raw_path:
                key = app_name if "/" in app_name else f"{app_name}/app"
                out[key] = raw_path

    return out if out else dict(_DEFAULT_SERVICE_TO_SUBMODULE_PATH)


def load_app_sdk_locks(
    repos_yaml: Path = HARNESS_REPOS_YAML,
) -> dict[str, str]:
    """Derive ``{service_id: sdk_lock_relpath}`` from ``harness/repos.yaml`` (#1635)."""
    data = _load_repos_yaml_data(repos_yaml)
    if data is None:
        return dict(_DEFAULT_APP_SDK_LOCKS)

    out: dict[str, str] = {}
    repositories = data.get("repositories")
    if isinstance(repositories, list):
        for entry in repositories:
            if not isinstance(entry, Mapping):
                continue
            if (
                entry.get("role") != "external-application"
                and "sdk_lock" not in entry
                and "release_tag" not in entry
            ):
                continue
            raw_lock = str(entry.get("sdk_lock") or "").strip()
            raw_path = str(entry.get("path") or "").strip()
            raw_id = str(entry.get("id") or "").strip()
            app_name = Path(raw_path).name if raw_path else raw_id.replace("-", "_")
            if app_name and raw_lock:
                out[f"{app_name}/app"] = raw_lock

    return out if out else dict(_DEFAULT_APP_SDK_LOCKS)


APP_SDK_LOCKS: dict[str, str] = load_app_sdk_locks()
APP_SOURCES: dict[str, str] = _load_app_sources_from_repos_yaml()
APP_REPO_ID_TO_SERVICE: dict[str, str] = _load_app_repo_id_to_service()
SERVICE_TO_SUBMODULE_PATH: dict[str, str] = _load_service_to_submodule_path()
PROJECT_REPOS: dict[str, str] = {
    service.split("/", 1)[0]: repo for service, repo in APP_SOURCES.items()
}


def parse_repos_yaml_release_tags(data: Mapping[str, object] | None) -> dict[str, str]:
    """Extract ``{service_id: release_tag}`` from parsed ``harness/repos.yaml`` data."""
    if not isinstance(data, Mapping):
        return {}
    entries = data.get("repositories") or data.get("repos")
    if not isinstance(entries, list):
        return {}
    tags: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        app_releases = entry.get("app_releases")
        if isinstance(app_releases, Mapping):
            for svc_key, meta in app_releases.items():
                if not isinstance(meta, Mapping):
                    continue
                svc = str(svc_key).strip()
                nested_tag = meta.get("release_tag")
                if svc and isinstance(nested_tag, str) and nested_tag.strip():
                    tags[svc] = nested_tag.strip()
        if entry.get("role") != "external-application":
            continue
        repo_id = str(entry.get("id") or "")
        service = APP_REPO_ID_TO_SERVICE.get(repo_id)
        release_tag = entry.get("release_tag")
        if service and isinstance(release_tag, str) and release_tag.strip():
            tags[service] = release_tag.strip()
    return tags


__all__ = [
    "APP_REPO_ID_TO_SERVICE",
    "APP_SDK_LOCKS",
    "APP_SOURCES",
    "load_app_sdk_locks",
    "DEPLOYMENT_ENV_PREVIEW",
    "DEPLOYMENT_ENV_PRODUCTION",
    "DEPLOYMENT_ENV_STAGING",
    "DOCKER_LABEL_PREFIX",
    "GITHUB_BRANCH",
    "GITHUB_OWNER",
    "GITHUB_REPO",
    "HARNESS_REPOS_YAML",
    "IDENTITY_SCHEMA_VERSION",
    "MANAGED_BY",
    "PREVIEW",
    "PREVIEW_KINDS",
    "PRODUCTION",
    "PROJECT_REPOS",
    "REPO_ROOT",
    "SERVICE_TO_SUBMODULE_PATH",
    "STAGING",
    "STATEFUL_DEPLOY_ENVIRONMENTS",
]
