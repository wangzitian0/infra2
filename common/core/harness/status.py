"""Read-only checkout/pin/remote status for the multi-repository harness."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from common.core._sdk_wire import sdk_version_from_lock_text
from common.core.constants import (
    PROD_PROMPT_AGE_HOURS,
    PROD_PROMPT_PRS,
    PROD_PROMPT_VERIFIED_TAGS,
    _load_service_to_submodule_path,
    load_app_sdk_locks,
)
from common.core.harness.prod_queue import ProductionQueue, render_queue_lines
from common.core.harness.manifest import (
    HEALTH_ENVIRONMENTS,
    RELEASE_TAG_RE,
    _git,
    _parent_pin,
    _value,
    load_manifest,
)

Runner = Callable[..., subprocess.CompletedProcess]
# fetcher(url, timeout) returns the decoded JSON body. It raises OSError when nothing
# answers and ValueError when the body is not JSON. `fetch_json` is the real one.
Fetcher = Callable[[str, float], Any]
HEALTH_TIMEOUT_SECONDS = 8.0
MAX_BODY_BYTES = 1024 * 1024
HEALTH_USER_AGENT = (
    "Mozilla/5.0 (compatible; infra2-harness-status/1.0; "
    "+https://github.com/wangzitian0/infra2)"
)


@dataclass(frozen=True)
class RepositoryStatus:
    repository_id: str
    path: str
    release_identity: str
    initialized: bool
    checkout_head: str | None = None
    branch: str | None = None
    parent_pin: str | None = None
    pin_matches: bool | None = None
    remote_ref: str | None = None
    remote_head: str | None = None
    ahead: int | None = None
    behind: int | None = None
    dirty_paths: int | None = None
    checkout_release: str | None = None
    contract: str = "pinned"
    error: str = ""
    # Set by `observe_online` only: {"staging", "production", "note"} and the lock tag.
    served: dict[str, str | None] | None = None
    contract_lock: str | None = None

    @property
    def remote_current(self) -> bool:
        return self.ahead == 0 and self.behind == 0

    @property
    def current(self) -> bool:
        if not self.initialized and not self.error:
            return True
        pin_satisfied = (
            True if self.contract == "snapshot" else self.pin_matches is not False
        )
        return (
            self.initialized
            and not self.error
            and self.remote_current
            and pin_satisfied
            and self.dirty_paths == 0
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["remote_current"] = self.remote_current
        payload["current"] = self.current
        if self.served is None:  # offline output keeps its original keys
            del payload["served"], payload["contract_lock"]
        return payload


@dataclass(frozen=True)
class AppReleaseStatus:
    service: str
    parent_repo: str
    release_tag: str
    served: dict[str, str | None] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkspaceStatus:
    repositories: tuple[RepositoryStatus, ...]
    observed_at: str | None = None  # UTC time of the `--online` reads
    train_gate: dict[str, Any] | None = None
    prod_queue: ProductionQueue | None = None
    sdk_locks: dict[str, str] | None = None
    iac_runner: dict[str, str] | None = None
    app_releases: tuple[AppReleaseStatus, ...] = ()

    @property
    def ok(self) -> bool:
        return all(not item.error for item in self.repositories)

    @property
    def current(self) -> bool:
        return bool(self.repositories) and all(
            item.current for item in self.repositories
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "current": self.current,
            **({"observed_at": self.observed_at} if self.observed_at else {}),
            **({"train_gate": self.train_gate} if self.train_gate is not None else {}),
            **(
                {"prod_queue": self.prod_queue.to_dict()}
                if self.prod_queue is not None
                else {}
            ),
            **({"sdk_locks": self.sdk_locks} if self.sdk_locks is not None else {}),
            **({"iac_runner": self.iac_runner} if self.iac_runner is not None else {}),
            **(
                {"app_releases": [item.to_dict() for item in self.app_releases]}
                if self.app_releases
                else {}
            ),
            "repositories": [item.to_dict() for item in self.repositories],
        }


def _remote_ref(checkout: Path, *, runner: Runner) -> str | None:
    upstream = _value(
        checkout,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
        runner=runner,
    )
    if upstream:
        return upstream
    origin_head = _value(
        checkout,
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
        runner=runner,
    )
    if origin_head:
        return origin_head
    for candidate in ("origin/main", "origin/master"):
        if _value(checkout, "rev-parse", "--verify", candidate, runner=runner):
            return candidate
    return None


def repository_status(
    root: Path,
    repository: dict[str, Any],
    *,
    fetch: bool = False,
    submodules_expected: bool = True,
    runner: Runner = subprocess.run,
) -> RepositoryStatus:
    relative = str(repository["path"])
    checkout = (root / relative).resolve()
    role = repository.get("role")
    contract = str(
        repository.get("contract")
        or ("snapshot" if role == "external-application" else "pinned")
    )
    common = {
        "repository_id": str(repository["id"]),
        "path": relative,
        "release_identity": str(repository["release_identity"]),
        "contract": contract,
    }
    uninit_submodule_ok = (
        repository.get("checkout") == "submodule" and not submodules_expected
    )
    if not checkout.is_dir():
        if uninit_submodule_ok:
            return RepositoryStatus(
                **common,
                initialized=False,
                parent_pin=_parent_pin(root, relative, runner=runner),
            )
        return RepositoryStatus(**common, initialized=False, error="checkout missing")
    inside = _value(checkout, "rev-parse", "--is-inside-work-tree", runner=runner)
    if inside != "true":
        if uninit_submodule_ok:
            return RepositoryStatus(
                **common,
                initialized=False,
                parent_pin=_parent_pin(root, relative, runner=runner),
            )
        return RepositoryStatus(
            **common, initialized=False, error="not an initialized git checkout"
        )
    top_level = _value(checkout, "rev-parse", "--show-toplevel", runner=runner)
    if not top_level or Path(top_level).resolve() != checkout:
        if uninit_submodule_ok:
            return RepositoryStatus(
                **common,
                initialized=False,
                parent_pin=_parent_pin(root, relative, runner=runner),
            )
        return RepositoryStatus(
            **common,
            initialized=False,
            error=(
                f"path is not a repository root (Git top-level: {top_level or 'unknown'}); "
                "initialize this checkout with git submodule update --init if it is a submodule"
            ),
        )

    errors: list[str] = []
    if fetch:
        fetched = _git(checkout, "fetch", "--prune", "--tags", "origin", runner=runner)
        if fetched.returncode != 0:
            errors.append(f"fetch failed: {fetched.stderr.strip() or 'git error'}")

    head = _value(checkout, "rev-parse", "HEAD^{commit}", runner=runner)
    branch = _value(
        checkout, "symbolic-ref", "--quiet", "--short", "HEAD", runner=runner
    )
    remote_ref = _remote_ref(checkout, runner=runner)
    remote_head = (
        _value(checkout, "rev-parse", f"{remote_ref}^{{commit}}", runner=runner)
        if remote_ref
        else None
    )
    ahead: int | None = None
    behind: int | None = None
    if head and remote_ref and remote_head:
        relation = _value(
            checkout,
            "rev-list",
            "--left-right",
            "--count",
            f"HEAD...{remote_ref}",
            runner=runner,
        )
        if relation:
            try:
                ahead, behind = (int(value) for value in relation.split())
            except ValueError:
                errors.append(f"invalid ahead/behind result: {relation}")
        else:
            errors.append("ahead/behind relation is unresolved")
    if not head:
        errors.append("HEAD is unresolved")
    if not remote_ref or not remote_head:
        errors.append("remote head is unresolved")

    status_result = _git(checkout, "status", "--porcelain", runner=runner)
    dirty_paths: int | None = None
    if status_result.returncode == 0:
        dirty_paths = len(status_result.stdout.strip().splitlines())
    else:
        errors.append(
            f"working-tree status failed: {status_result.stderr.strip() or 'git error'}"
        )
    checkout_release = _value(checkout, "describe", "--tags", "--always", runner=runner)
    if checkout_release is None:
        errors.append("checkout release identity is unresolved")
    parent_pin = None
    pin_matches = None
    if repository.get("checkout") == "submodule":
        parent_pin = _parent_pin(root, relative, runner=runner)
        pin_matches = bool(parent_pin and head and parent_pin == head.lower())
        if parent_pin is None:
            errors.append("parent submodule pin is unresolved")

    return RepositoryStatus(
        **common,
        initialized=True,
        checkout_head=head.lower() if head else None,
        branch=branch or "(detached)",
        parent_pin=parent_pin,
        pin_matches=pin_matches,
        remote_ref=remote_ref,
        remote_head=remote_head.lower() if remote_head else None,
        ahead=ahead,
        behind=behind,
        dirty_paths=dirty_paths,
        checkout_release=checkout_release,
        error="; ".join(errors),
    )


def workspace_status(
    root: Path,
    manifest: dict[str, Any],
    *,
    fetch: bool = False,
    submodules_expected: bool = True,
    runner: Runner = subprocess.run,
) -> WorkspaceStatus:
    repositories = manifest.get("repositories")
    if not isinstance(repositories, list):
        return WorkspaceStatus(())
    return WorkspaceStatus(
        tuple(
            repository_status(
                root,
                repository,
                fetch=fetch,
                submodules_expected=submodules_expected,
                runner=runner,
            )
            for repository in repositories
            if isinstance(repository, dict)
        )
    )


def fetch_json(url: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> Any:
    """GET an https URL and decode the JSON body. The only network call of `status`."""
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url!r}")
    origin = urlsplit(url)
    request = urllib.request.Request(url, headers={"User-Agent": HEALTH_USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        final_url = response.geturl()
        if not final_url.startswith("https://"):  # urllib follows redirects
            raise ValueError("redirected to a URL that is not https")
        final = urlsplit(final_url)
        if (final.hostname, final.port) != (origin.hostname, origin.port):
            raise ValueError(f"redirected to another host: {final.netloc!r}")
        body = response.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        raise ValueError("response body is larger than 1 MiB")
    return json.loads(body)


def served_release(url: str, fetcher: Fetcher) -> tuple[str, str]:
    """(release, note) of one health URL: `version`, else `git_sha`. `unreachable`: no
    answer. `unknown`: an answer without a usable release."""
    try:
        body = fetcher(url, HEALTH_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        return "unreachable", f"HTTPError({exc.code})"
    except (OSError, http.client.HTTPException) as exc:
        return "unreachable", type(exc).__name__
    except (ValueError, RecursionError) as exc:  # the body is not usable JSON
        return "unknown", type(exc).__name__
    if not isinstance(body, dict):
        return "unknown", "no version or git_sha"
    for field in ("version", "git_sha"):
        value = body.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            return "unknown", f"non-string {field}"
        value = value.strip()
        if value:
            return (
                (value[:80], "")
                if value.isprintable()
                else ("unknown", f"unprintable {field}")
            )
    return "unknown", "no version or git_sha"


def _remote_marker_status(*, repo_root: Path, runner: Runner = subprocess.run) -> Any:
    """Read remote tags (`git ls-remote --tags origin`) for the infra2 row (#1289)."""
    from common.deploy.release_markers import (
        PRODUCTION_MARKER_PREFIX,
        RELEASE_TAG_RE,
        marker_status as read_markers,
        marker_status_from_tags,
    )

    def _fallback():
        if runner is subprocess.run:
            return read_markers(repo_root=repo_root)
        return read_markers(repo_root=repo_root, runner=runner)

    result = runner(
        [
            "git",
            "ls-remote",
            "--tags",
            "--refs",
            "origin",
            "refs/tags/v*.*.*",
            f"refs/tags/{PRODUCTION_MARKER_PREFIX}v*.*.*",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return _fallback()
    releases: list[str] = []
    markers: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split("\t")
        if len(parts) != 2:
            continue
        ref = parts[1].removeprefix("refs/tags/")
        if ref.startswith(PRODUCTION_MARKER_PREFIX):
            cleaned = ref.removeprefix(PRODUCTION_MARKER_PREFIX)
            if RELEASE_TAG_RE.fullmatch(cleaned):
                markers.append(cleaned)
        elif RELEASE_TAG_RE.fullmatch(ref):
            releases.append(ref)
    if not releases or not markers:
        return _fallback()
    return marker_status_from_tags(releases, markers)


def _served(
    entry: dict[str, Any],
    root: Path,
    fetcher: Fetcher,
    marker_status: Callable[..., Any] | None,
    precomputed: dict[str, tuple[str, str]] | None = None,
) -> dict[str, str | None]:
    health = entry.get("health")
    if isinstance(health, dict):  # an App: read its health URLs
        row: dict[str, str | None] = {"staging": None, "production": None}
        notes = []
        for environment in HEALTH_ENVIRONMENTS:
            if environment in health:
                url = health[environment]
                if precomputed is not None and url in precomputed:
                    row[environment], note = precomputed[url]
                else:
                    row[environment], note = served_release(url, fetcher)
                if note:
                    notes.append(f"{environment}: {note}")
        return {**row, "note": "; ".join(notes)}
    if entry.get("checkout") != "root":
        return {"staging": None, "production": None, "note": ""}

    try:
        marker = (marker_status or _remote_marker_status)(repo_root=root)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        note = f"markers: {type(exc).__name__}: {exc}"[:100]
        return {"staging": "unknown", "production": "unknown", "note": note}
    behind = marker.releases_behind
    lag = (
        f"{behind} release{'s' if behind != 1 else ''} behind" if behind else "current"
    )
    return {
        "staging": marker.newest_tag,
        "production": marker.production_marker,
        "note": f"marker {lag}",
    }


def _contract_lock(
    root: Path, repository_path: str, entry: dict[str, Any] | None = None
) -> str | None:
    """Release tag declared for `repository_path` in `harness/repos.yaml` (`release_tag`)."""
    raw_value: Any = None
    has_key = False
    repos_yaml = root / "harness" / "repos.yaml"
    if repos_yaml.is_file():
        try:
            manifest = load_manifest(repos_yaml)
            repositories = manifest.get("repositories")
            if not isinstance(repositories, list):
                return "unknown"
            repo_id = entry.get("id") if isinstance(entry, dict) else None
            matched = next(
                (
                    repo
                    for repo in repositories
                    if isinstance(repo, dict)
                    and (
                        repo.get("path") == repository_path
                        or (repo_id is not None and repo.get("id") == repo_id)
                    )
                ),
                None,
            )
            if matched is not None and "release_tag" in matched:
                has_key = True
                raw_value = matched["release_tag"]
        except Exception:
            return "unknown"
    if not has_key and isinstance(entry, dict) and "release_tag" in entry:
        has_key = True
        raw_value = entry["release_tag"]
    if not has_key or raw_value is None:
        return None
    if (
        isinstance(raw_value, str)
        and raw_value.isprintable()
        and bool(RELEASE_TAG_RE.fullmatch(raw_value))
    ):
        return raw_value
    return "unknown"


def _unpromoted_metrics(
    checkout: Path,
    prod_ref: str | None,
    remote_ref: str | None,
    observed_dt: datetime,
    *,
    runner: Runner = subprocess.run,
) -> tuple[int, float | None] | None:
    """Count first-parent commits in `prod_ref..remote_ref` and age (hours) of the oldest."""
    if not prod_ref or not RELEASE_TAG_RE.fullmatch(prod_ref):
        return None
    if not checkout.is_dir():
        return None
    target = remote_ref or "origin/main"
    proc = _git(
        checkout,
        "log",
        "--first-parent",
        "--format=%ct",
        f"{prod_ref}..{target}",
        runner=runner,
    )
    if proc.returncode != 0:
        return None
    timestamps = [
        int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()
    ]
    if not timestamps:
        return (0, 0.0)
    oldest_ts = min(timestamps)
    age_hours = max(0.0, round((observed_dt.timestamp() - oldest_ts) / 3600.0, 1))
    return (len(timestamps), age_hours)


def _verified_after_production(
    items: list[RepositoryStatus],
    root: Path,
    reader: Callable[[Path], tuple[str, ...] | None],
) -> int | None:
    """Staging-verified release tags after the served production release of the root repository."""
    from common.deploy.release_markers import version_key

    train = next((item for item in items if item.path == "."), None)
    prod_ref = ((train.served or {}).get("production") if train else None) or ""
    if not RELEASE_TAG_RE.fullmatch(prod_ref):
        return None
    tags = reader(root)
    if tags is None:
        return None
    floor = version_key(prod_ref)
    return sum(
        1 for tag in tags if RELEASE_TAG_RE.fullmatch(tag) and version_key(tag) > floor
    )


def _compute_train_gate(
    items: list[RepositoryStatus],
    root: Path,
    observed_dt: datetime,
    *,
    runner: Runner = subprocess.run,
    verified_tags_reader: Callable[[Path], tuple[str, ...] | None] | None = None,
) -> dict[str, Any] | None:
    per_repo: dict[str, dict[str, Any]] = {}
    total_prs = 0
    oldest_hours = 0.0
    for item in items:
        prod_ref = (item.served or {}).get("production")
        checkout = root if item.path == "." else root / item.path
        metrics = _unpromoted_metrics(
            checkout, prod_ref, item.remote_ref, observed_dt, runner=runner
        )
        if metrics is None:
            continue
        count, age = metrics
        per_repo[item.repository_id] = {
            "unpromoted_prs": count,
            "oldest_unpromoted_age_hours": age,
        }
        total_prs += count
        if age is not None and age > oldest_hours:
            oldest_hours = age
    if not per_repo:
        return None
    prompt = total_prs >= PROD_PROMPT_PRS or oldest_hours >= PROD_PROMPT_AGE_HOURS
    gate: dict[str, Any] = {
        "total_unpromoted_prs": total_prs,
        "oldest_unpromoted_age_hours": oldest_hours,
    }
    if verified_tags_reader is not None:
        verified = _verified_after_production(items, root, verified_tags_reader)
        gate["staging_verified_tags"] = verified
        if verified is not None and verified >= PROD_PROMPT_VERIFIED_TAGS:
            prompt = True
    gate["prod_gatekeeper"] = "PROMPT_REQUIRED" if prompt else "SILENT"
    gate["repositories"] = per_repo
    return gate


_ROOT_LOCK_NAME = "uv.lock"
_LOCK_GIT_TIMEOUT_SECONDS = 15
_GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$")


def _normalize_sdk_version(ver: str) -> str:
    cleaned = ver.strip()
    if not cleaned:
        return ""
    return f"v{cleaned}" if cleaned[0].isdigit() else cleaned


def _repo_slug_from_source(source: Any) -> str:
    raw = str(source or "").strip()
    match = _GITHUB_SLUG_RE.search(raw)
    return match.group(1) if match else ""


def _valid_release_tag(candidate: Any) -> str:
    text = str(candidate or "").strip()
    return text if RELEASE_TAG_RE.fullmatch(text) else ""


def _read_locked_sdk_at_tag(
    root: Path,
    checkout: Path,
    rel_path: str,
    tag: str,
    *,
    source: Any = "",
    runner: Runner = subprocess.run,
) -> str | None:
    """Read `infra2-sdk` version from `<tag>:<rel_path>` via local git show, then GitHub API."""
    if (checkout / ".git").exists():
        try:
            shown = runner(
                ["git", "-C", str(checkout), "show", f"{tag}:{rel_path}"],
                capture_output=True,
                text=True,
                timeout=_LOCK_GIT_TIMEOUT_SECONDS,
            )
            if shown.returncode == 0 and shown.stdout.strip():
                return sdk_version_from_lock_text(
                    shown.stdout, label=f"{checkout.name}@{tag}:{rel_path}"
                )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    slug = _repo_slug_from_source(source)
    if slug:
        endpoint = f"repos/{slug}/contents/{rel_path}?ref={tag}"
        try:
            fetched = runner(
                [
                    "gh",
                    "api",
                    endpoint,
                    "-H",
                    "Accept: application/vnd.github.raw",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=_LOCK_GIT_TIMEOUT_SECONDS,
            )
            if fetched.returncode == 0 and fetched.stdout.strip():
                return sdk_version_from_lock_text(
                    fetched.stdout, label=f"{slug}@{tag}:{rel_path}"
                )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None


def _collect_app_releases(
    manifest: Mapping[str, Any],
) -> list[tuple[str, str, dict[str, Any]]]:
    collected: list[tuple[str, str, dict[str, Any]]] = []
    for entry in manifest.get("repositories") or ():
        if not isinstance(entry, Mapping):
            continue
        parent_id = str(entry.get("id") or "")
        app_releases = entry.get("app_releases")
        if not isinstance(app_releases, Mapping):
            continue
        for service, cfg in app_releases.items():
            if isinstance(cfg, Mapping):
                collected.append((parent_id, str(service), dict(cfg)))
    return collected


def _read_sdk_locks(
    root: Path,
    reader: Callable[[Path], str] | None,
    *,
    manifest: Mapping[str, Any] | None = None,
    items: Sequence[RepositoryStatus] = (),
    app_releases: Sequence[AppReleaseStatus] = (),
    runner: Runner = subprocess.run,
) -> dict[str, str] | None:
    if reader is None:
        return None
    repos_yaml = root / "harness" / "repos.yaml"
    locks: dict[str, str] = {}
    root_lock = root / _ROOT_LOCK_NAME
    if root_lock.is_file():
        try:
            ver = _normalize_sdk_version(reader(root_lock))
        except Exception:  # noqa: BLE001 - report malformed lock cleanly without crashing status
            ver = "unknown"
        if ver:
            locks["infra2"] = ver

    yaml_by_path: dict[str, dict[str, Any]] = {}
    if repos_yaml.is_file():
        try:
            loaded = load_manifest(repos_yaml)
            for raw in loaded.get("repositories") or ():
                if isinstance(raw, dict) and raw.get("path"):
                    yaml_by_path[str(raw["path"])] = raw
        except Exception:  # noqa: BLE001 - manifest errors handled elsewhere
            pass
    manifest_by_path: dict[str, Mapping[str, Any]] = {
        str(entry["path"]): entry
        for entry in ((manifest or {}).get("repositories") or ())
        if isinstance(entry, Mapping) and entry.get("path")
    }
    item_by_path: dict[str, RepositoryStatus] = {item.path: item for item in items}

    submodules = _load_service_to_submodule_path(repos_yaml)
    for service, rel_path in load_app_sdk_locks(repos_yaml).items():
        sub_path = submodules.get(service)
        if not sub_path:
            continue
        item = item_by_path.get(sub_path)
        served = (item.served or {}) if item else {}
        manifest_entry = manifest_by_path.get(sub_path) or {}
        yaml_entry = yaml_by_path.get(sub_path) or {}
        target_tag = (
            _valid_release_tag(served.get("staging"))
            or _valid_release_tag(served.get("production"))
            or _valid_release_tag(item.contract_lock if item else None)
            or _valid_release_tag(manifest_entry.get("release_tag"))
            or _valid_release_tag(yaml_entry.get("release_tag"))
        )
        source = manifest_entry.get("source") or yaml_entry.get("source") or ""
        checkout = root / sub_path
        resolved: str | None = None
        if target_tag:
            resolved = _read_locked_sdk_at_tag(
                root,
                checkout,
                rel_path,
                target_tag,
                source=source,
                runner=runner,
            )
        if resolved is None:
            lock_path = checkout / rel_path
            if not lock_path.is_file():
                continue
            try:
                resolved = reader(lock_path).strip()
            except Exception:  # noqa: BLE001 - report malformed lock cleanly without crashing status
                resolved = "unknown"
        ver = _normalize_sdk_version(resolved)
        if ver:
            locks[service] = ver

    for app_rel in app_releases:
        if app_rel.parent_repo != "infra2-sdk":
            continue
        served = app_rel.served or {}
        tag = (
            _valid_release_tag(served.get("staging"))
            or _valid_release_tag(served.get("production"))
            or app_rel.release_tag
        )
        ver = _normalize_sdk_version(str(tag or ""))
        if ver:
            locks[app_rel.service] = ver

    return locks or None


def _probe_iac_runner(url: str | None, fetcher: Fetcher) -> dict[str, str] | None:
    if not url or not str(url).strip():
        return None
    try:
        body = fetcher(str(url).strip(), HEALTH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - network or HTTP error is reported as status=unreachable
        return {"status": "unreachable", "note": type(exc).__name__}
    if not isinstance(body, dict):
        return {"status": "unknown", "note": "invalid health payload"}
    raw_status = str(body.get("status") or "unknown").strip()
    raw_sha = str(body.get("git_sha") or "unknown").strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in raw_status + raw_sha):
        return {"status": "unknown", "note": "unprintable health field"}
    return {"status": raw_status, "git_sha": raw_sha}


def observe_online(
    status: WorkspaceStatus,
    root: Path,
    manifest: dict[str, Any],
    *,
    fetcher: Fetcher,
    marker_status: Callable[..., Any] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    runner: Runner = subprocess.run,
    queue_reader: Callable[[Path], ProductionQueue] | None = None,
    sdk_lock_reader: Callable[[Path], str] | None = None,
    iac_runner_health_url: str | None = None,
    verified_tags_reader: Callable[[Path], tuple[str, ...] | None] | None = None,
) -> WorkspaceStatus:
    """`status` plus what each repository serves online and its contract lock.

    The network is read only through `fetcher`. infra2 is read from origin git tags
    (falling back to local git tags when origin is unavailable).
    """
    entries = {entry["id"]: entry for entry in manifest["repositories"]}
    app_specs = _collect_app_releases(manifest)
    urls: list[str] = []
    for item in status.repositories:
        health = entries[item.repository_id].get("health")
        if isinstance(health, dict):
            for environment in HEALTH_ENVIRONMENTS:
                if environment in health and health[environment] not in urls:
                    urls.append(health[environment])
    for _, _, app_cfg in app_specs:
        health = app_cfg.get("health")
        if isinstance(health, dict):
            for environment in HEALTH_ENVIRONMENTS:
                if environment in health and health[environment] not in urls:
                    urls.append(health[environment])
    precomputed: dict[str, tuple[str, str]] = {}
    if len(urls) > 1:
        with ThreadPoolExecutor(max_workers=len(urls)) as pool:
            futures = {url: pool.submit(served_release, url, fetcher) for url in urls}
            for url, future in futures.items():
                precomputed[url] = future.result()
    elif urls:
        precomputed[urls[0]] = served_release(urls[0], fetcher)
    items = []
    for item in status.repositories:
        entry = entries[item.repository_id]
        served = _served(entry, root, fetcher, marker_status, precomputed)
        lock = _contract_lock(root, item.path, entry)
        items.append(replace(item, served=served, contract_lock=lock))
    app_release_items = tuple(
        AppReleaseStatus(
            service=service,
            parent_repo=parent_id,
            release_tag=str(app_cfg.get("release_tag") or ""),
            served=_served(app_cfg, root, fetcher, marker_status, precomputed),
        )
        for parent_id, service, app_cfg in app_specs
    )
    observed_dt = now().astimezone(timezone.utc)
    observed_at = observed_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    train_gate = _compute_train_gate(
        items,
        root,
        observed_dt,
        runner=runner,
        verified_tags_reader=verified_tags_reader,
    )
    prod_queue = queue_reader(root) if queue_reader is not None else None
    sdk_locks = _read_sdk_locks(
        root,
        sdk_lock_reader,
        manifest=manifest,
        items=items,
        app_releases=app_release_items,
        runner=runner,
    )
    iac_runner = _probe_iac_runner(iac_runner_health_url, fetcher)
    return WorkspaceStatus(
        tuple(items),
        observed_at,
        train_gate=train_gate,
        prod_queue=prod_queue,
        sdk_locks=sdk_locks,
        iac_runner=iac_runner,
        app_releases=app_release_items,
    )


def render_online_table(status: WorkspaceStatus) -> list[str]:
    """The online table as text lines. Empty when `status` has no online reads."""
    if status.observed_at is None:
        return []
    rows = [("repo", "pin", "checkout", "contract(lock)", "staging", "production")]
    notes = [""]
    for item in status.repositories:
        served = item.served or {}
        rows.append(
            (
                item.repository_id,
                (item.parent_pin or "-")[:8],
                (item.checkout_head or "-")[:8],
                item.contract_lock or "-",
                served.get("staging") or "-",
                served.get("production") or "-",
            )
        )
        notes.append(f"({served['note']})" if served.get("note") else "")
    for app_rel in status.app_releases:
        served = app_rel.served or {}
        rows.append(
            (
                app_rel.service,
                "-",
                "-",
                app_rel.release_tag or "-",
                served.get("staging") or "-",
                served.get("production") or "-",
            )
        )
        notes.append(f"({served['note']})" if served.get("note") else "")
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = [f"online (observed {status.observed_at}; infra2 row from local git tags):"]
    for row, note in zip(rows, notes):
        cells = "  ".join(cell.ljust(width) for cell, width in zip(row, widths))
        lines.append(f"{cells}  {note}".rstrip())
    if status.train_gate is not None:
        tg = status.train_gate
        verified = ""
        if "staging_verified_tags" in tg:
            count = tg["staging_verified_tags"]
            verified = (
                f"staging_verified_tags={'unknown' if count is None else count}  "
            )
        lines.append(
            f"train_gate: total_unpromoted_prs={tg['total_unpromoted_prs']}  "
            f"oldest_unpromoted_age={tg['oldest_unpromoted_age_hours']:.1f}h  "
            f"{verified}prod_gatekeeper={tg['prod_gatekeeper']}"
        )
    if status.prod_queue is not None:
        lines.extend(render_queue_lines(status.prod_queue))
    if status.sdk_locks:
        pairs = "  ".join(f"{name}={ver}" for name, ver in status.sdk_locks.items())
        lines.append(f"sdk_locks: {pairs}")
    if status.iac_runner is not None:
        ir = status.iac_runner
        parts = [f"status={ir.get('status', 'unknown')}"]
        if ir.get("git_sha"):
            parts.insert(0, f"git_sha={ir['git_sha']}")
        if ir.get("note"):
            parts.append(f"({ir['note']})")
        lines.append("iac_runner: " + "  ".join(parts))
    return lines


__all__ = [
    "AppReleaseStatus",
    "RepositoryStatus",
    "Runner",
    "WorkspaceStatus",
    "fetch_json",
    "observe_online",
    "render_online_table",
    "repository_status",
    "served_release",
    "workspace_status",
]
