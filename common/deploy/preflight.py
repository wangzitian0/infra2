"""Deployment preflight guards and credential checks.

Consolidates token and AppRole verification from common.deploy.deployer onto
infra2_sdk.storage, plus GitHub ref reachability and registry image dependency checks.
"""

from __future__ import annotations

import logging
import math
import os
import time
from pathlib import Path

import httpx
from common.core.ci_contract import parse_github_time
from common.deploy.git_refs import (
    ReleaseError,
    assert_after_on_main,
    classify_ref,
    resolve_image_digest,
)

from common.core.constants import APP_SOURCES, REPO_ROOT
from common.deploy.contract import (
    DeployTarget,
    default_version_ref,
    is_tag_only_iac_env,
)
from common.deploy.env_config import env_config
from common.deploy.env_util import _parse_env_text

_INFRA2_REPO = "https://github.com/wangzitian0/infra2"
_DEFAULT_IMAGE_WAIT_SECONDS = 300.0
_DEFAULT_IMAGE_POLL_SECONDS = 10.0
_RATE_LIMIT_MAX_WAIT_SECONDS = 120
_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 15


def parse_env_var(env_text: str | None, key: str) -> str | None:
    """Read one KEY=VALUE from a Dokploy compose env string.

    Returns None if absent or empty. Comments starting with '#' are ignored.
    """
    val = _parse_env_text(env_text or "").get(key, "").strip()
    return val or None


def check_approle_creds(compose_text: str, env_text: str | None) -> list[str]:
    """Return missing AppRole credentials if the compose uses AppRole auth."""
    if "VAULT_ROLE_ID" not in compose_text and "VAULT_SECRET_ID" not in compose_text:
        return []

    return [
        key
        for key in ("VAULT_ROLE_ID", "VAULT_SECRET_ID", "VAULT_ADDR")
        if not parse_env_var(env_text, key)
    ]


def _infra2_owner_name(repo: str) -> str:
    """`https://github.com/wangzitian0/infra2[.git]` -> `wangzitian0/infra2`."""
    return repo.rstrip("/").removesuffix(".git").split("github.com/")[-1]


def _rate_limited(resp) -> bool:
    """403/429 whose headers or body say the GitHub budget is spent."""
    if getattr(resp, "status_code", 200) not in (403, 429):
        return False
    headers = getattr(resp, "headers", None) or {}
    if str(headers.get("X-RateLimit-Remaining", "")).strip() == "0" or headers.get(
        "Retry-After"
    ):
        return True
    return "rate limit" in str(getattr(resp, "text", "") or "").lower()


def _rate_limit_wait_seconds(resp, now: float) -> float:
    headers = getattr(resp, "headers", None) or {}
    retry_after = str(headers.get("Retry-After", "")).strip()
    if retry_after.isdigit():
        return max(1.0, float(retry_after))
    reset = str(headers.get("X-RateLimit-Reset", "")).strip()
    if reset.isdigit():
        return max(1.0, float(reset) - now)
    return float(_RATE_LIMIT_DEFAULT_WAIT_SECONDS)


_TRANSIENT_COMPARE_STATUS_CODES = (500, 502, 503, 504)


def _transient_backoff_seconds(attempt: int) -> float:
    return min(float(2 ** (attempt - 1)), 8.0)


def _github_compare_status(
    url: str,
    headers: dict[str, str],
    *,
    anonymous: bool,
    transport,
    sleep,
    now,
    max_attempts: int,
) -> str | None:
    """GitHub's compare ``status`` for ``url``; raise when the API cannot answer."""
    resp = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = transport(url, headers=headers, timeout=30)
        except httpx.TransportError:
            if attempt < max_attempts:
                sleep(_transient_backoff_seconds(attempt))
                continue
            raise
        if _rate_limited(resp):
            wait = _rate_limit_wait_seconds(resp, now())
            if attempt < max_attempts and wait <= _RATE_LIMIT_MAX_WAIT_SECONDS:
                sleep(wait)
                continue
            why = (
                "the call was UNAUTHENTICATED -- export GITHUB_TOKEN (github.token) in the deploy "
                "step; anonymous calls share GitHub's 60/hour budget per runner IP"
                if anonymous
                else "the token's GitHub API budget is spent"
            )
            raise RuntimeError(
                f"GitHub compare API rate-limited (HTTP {resp.status_code}) for {url}: {why}; "
                f"budget resets in ~{wait:.0f}s (attempt {attempt}/{max_attempts}, #635)"
            )
        if getattr(resp, "status_code", 200) in _TRANSIENT_COMPARE_STATUS_CODES:
            if attempt < max_attempts:
                sleep(_transient_backoff_seconds(attempt))
                continue
            resp.raise_for_status()
        break
    assert resp is not None
    resp.raise_for_status()
    return (resp.json() or {}).get("status")


def assert_iac_ref_on_main(
    iac_ref: str,
    deploy_type: str,
    *,
    repo: str = _INFRA2_REPO,
    token: str | None = None,
    transport=httpx.get,
    sleep=time.sleep,
    now=time.time,
    max_attempts: int = 3,
    repo_root: Path | None = None,
) -> None:
    """Fail-closed: a fixed-env (staging/prod) iac_ref must be an ON-MAIN release tag.

    GitHub's compare API decides whenever it answers. When it cannot answer (HTTP error,
    transport failure, exhausted rate limit), local git in ``repo_root`` (default: this
    checkout) decides through ``assert_after_on_main``: the commit and ``origin/main``
    must both be present and the commit must be an ancestor. When local git cannot
    prove it either, the guard raises and names both failures (#616 item 3).
    """
    if not is_tag_only_iac_env(deploy_type):
        return
    ref = iac_ref.strip()
    url = (
        f"https://api.github.com/repos/{_infra2_owner_name(repo)}/compare/main...{ref}"
    )
    headers = {"Accept": "application/vnd.github+json"}
    tok = (
        token
        if token is not None
        else (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    )
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    try:
        status = _github_compare_status(
            url,
            headers,
            anonymous=not tok,
            transport=transport,
            sleep=sleep,
            now=now,
            max_attempts=max_attempts,
        )
    except Exception as api_error:  # noqa: BLE001 - no answer: ask local git instead
        try:
            assert_after_on_main(ref, repo_root or REPO_ROOT)
        except SystemExit as local_failure:
            local_reason = str(local_failure.code).removeprefix("::error::")
            raise RuntimeError(
                f"cannot prove iac_ref {iac_ref!r} is on infra2 main: the GitHub compare "
                f"API failed ({type(api_error).__name__}: {api_error}) and local git did "
                f"not confirm it ({local_reason}) (#616)"
            ) from api_error
        return
    if status not in ("behind", "identical"):
        raise ValueError(
            f"iac_ref {iac_ref!r} is not on infra2 main (compare status={status!r}); "
            f"staging/prod require an on-main release tag (#465 -- the app-side twin of the "
            f"reconcile off-main guard). Re-cut/use a tag on main."
        )


def assert_app_version_ref_on_main(
    version_ref: str,
    deploy_type: str,
    *,
    service: str,
    repo: str | None = None,
    token: str | None = None,
    transport=httpx.get,
    sleep=time.sleep,
    now=time.time,
    max_attempts: int = 3,
    repo_root: Path | None = None,
) -> None:
    """Fail-closed: the App ``version_ref`` of a staging or prod deploy, and the commit of a
    Preview, must be on the App repo's ``main`` (or its release branch)."""
    ref = version_ref.strip()
    if not is_tag_only_iac_env(deploy_type) and not (
        ref and classify_ref(ref) == "sha"
    ):
        return
    target_repo = repo or f"https://github.com/{APP_SOURCES.get(service, '')}"
    owner_name = _infra2_owner_name(target_repo)
    if not owner_name or "/" not in owner_name:
        raise ValueError(
            f"cannot resolve GitHub repository for service {service!r} (repo={repo!r})"
        )
    allowed_bases = ["main"]
    try:
        from common.deploy.instance_names import app_row

        row = app_row(service)
        if row.release_line:
            allowed_bases.append(f"release/{row.release_line.removeprefix('v')}")
    except (FileNotFoundError, KeyError, ValueError):
        pass

    status = ""
    for base_branch in allowed_bases:
        url = f"https://api.github.com/repos/{owner_name}/compare/{base_branch}...{ref}"
        headers = {"Accept": "application/vnd.github+json"}
        tok = (
            token
            if token is not None
            else (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
        )
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            status = _github_compare_status(
                url,
                headers,
                anonymous=not tok,
                transport=transport,
                sleep=sleep,
                now=now,
                max_attempts=max_attempts,
            )
            if status in ("behind", "identical"):
                return
        except Exception as api_error:  # noqa: BLE001 - fall back to local git if provided
            if base_branch != allowed_bases[-1]:
                continue
            fallback_root = repo_root
            if fallback_root is None:
                candidate_sub = REPO_ROOT / "repos" / service.split("/", 1)[0]
                if (candidate_sub / ".git").exists():
                    fallback_root = candidate_sub
            if fallback_root is None:
                raise RuntimeError(
                    f"cannot prove version_ref {version_ref!r} is on {owner_name} main: "
                    f"the GitHub compare API failed ({type(api_error).__name__}: {api_error}) "
                    f"and no local checkout is available (#1500)"
                ) from api_error
            try:
                assert_after_on_main(ref, fallback_root)
            except SystemExit as local_failure:
                local_reason = str(local_failure.code).removeprefix("::error::")
                raise RuntimeError(
                    f"cannot prove version_ref {version_ref!r} is on {owner_name} main: "
                    f"the GitHub compare API failed ({type(api_error).__name__}: {api_error}) "
                    f"and local git did not confirm it ({local_reason}) (#1500)"
                ) from api_error
            return
    bases_label = allowed_bases[0] if len(allowed_bases) == 1 else str(allowed_bases)
    raise ValueError(
        f"version_ref {version_ref!r} is not on {owner_name} {bases_label} "
        f"(compare status={status!r}); a staging/prod tag or a Preview commit must be on main "
        f"or the release branch (#1500, #2239, #2321)."
    )


def assert_app_version_ref_matches_train(
    service: str,
    version_ref: str,
    deploy_type: str,
    *,
    bootstrap: bool = False,
    iac_ref: str | None = None,
    repo_root: Path = REPO_ROOT,
) -> None:
    """Fail-closed when a fixed-env App deploy ``version_ref`` drifts from ``harness/repos.yaml`` unless ``bootstrap`` is set."""
    if bootstrap or not is_tag_only_iac_env(deploy_type):
        return
    try:
        expected = default_version_ref(service, repo_root=repo_root, iac_ref=iac_ref)
    except TypeError:
        expected = default_version_ref(service, repo_root=repo_root)
    if expected is None:
        return
    actual = str(version_ref or "").strip()
    if actual != expected:
        raise ValueError(
            f"version_ref {actual!r} for {service} ({deploy_type}) does not match "
            f"harness/repos.yaml release_tag {expected!r}; update harness/repos.yaml "
            f"via the release train or pass --bootstrap for an emergency override (#1500)"
        )


def _env_number(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {value}")
    return value


def _registry_image_parts(image: str) -> tuple[str, str]:
    registry, sep, repository = image.partition("/")
    if not sep or not registry or not repository:
        raise ValueError(
            f"image repository must include registry and repository path, got {image!r}"
        )
    return registry, repository


def resolve_image_component_digest(image: str, image_ref: str) -> str | None:
    """Resolve the ``sha256:...`` digest of ``image:image_ref``, or ``None`` if absent."""
    registry, repository = _registry_image_parts(image)
    try:
        digest = resolve_image_digest(
            image=repository,
            reference=image_ref,
            registry=registry,
        )
        cleaned = str(digest or "").strip()
        if not cleaned.startswith("sha256:"):
            raise RuntimeError(
                f"registry returned malformed digest for {image}:{image_ref}: {cleaned!r}"
            )
        return cleaned
    except ReleaseError as exc:
        message = str(exc)
        if "does not exist in the registry" in message or "404" in message:
            return None
        raise RuntimeError(
            f"registry refused manifest check for {image}:{image_ref} ({exc})"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"registry connection failed for {image}:{image_ref} ({exc})"
        ) from exc


def _image_manifest_exists(image: str, image_ref: str) -> bool:
    """Return whether image:image_ref exists in the registry using the SDK release resolver."""
    return resolve_image_component_digest(image, image_ref) is not None


_ORIGINAL_IMAGE_MANIFEST_EXISTS = _image_manifest_exists


def _wait_for_image_dependencies(
    spec,
    image_ref: str,
    *,
    timeout: float | None = None,
    poll_seconds: float | None = None,
) -> dict[str, str]:
    """Wait until the service's declared image artifacts expose image_ref and return digests."""
    repositories = tuple(getattr(spec, "image_repositories", ()) or ())
    if not repositories:
        # No declared image artifact: nothing is waited for or proved. Name that in the log;
        # a silent {} read as "the image exists" (#2519 R6).
        logging.getLogger("deploy_v2").warning(
            "image existence of %s at %s not evaluated: no image repository is declared",
            getattr(spec, "service", "") or getattr(spec, "name", "") or "the service",
            image_ref,
        )
        return {}
    max_wait = _env_number("DEPLOY_V2_IMAGE_WAIT_SECONDS", _DEFAULT_IMAGE_WAIT_SECONDS)
    interval = _DEFAULT_IMAGE_POLL_SECONDS
    if timeout is not None:
        max_wait = float(timeout)
    if poll_seconds is not None:
        interval = float(poll_seconds)
    if not math.isfinite(max_wait) or not math.isfinite(interval):
        raise ValueError("image wait timeout and poll interval must be finite")
    if max_wait < 0 or interval < 0:
        raise ValueError("image wait timeout and poll interval must be non-negative")
    if max_wait > 0 and interval == 0:
        raise ValueError(
            "image poll interval must be positive when image wait is enabled"
        )

    deadline = time.monotonic() + max_wait
    last_missing: list[str] = []
    last_errors: list[str] = []
    use_digest_lookup = _image_manifest_exists is _ORIGINAL_IMAGE_MANIFEST_EXISTS
    while True:
        missing: list[str] = []
        errors: list[str] = []
        digests: dict[str, str] = {}
        for image in repositories:
            try:
                if use_digest_lookup:
                    digest = resolve_image_component_digest(image, image_ref)
                    if not digest:
                        missing.append(image)
                    else:
                        digests[image] = digest
                elif not _image_manifest_exists(image, image_ref):
                    missing.append(image)
            except (RuntimeError, httpx.HTTPError, OSError) as exc:
                errors.append(f"{image}: {exc}")
        if not missing and not errors:
            return digests
        last_missing = missing
        last_errors = errors
        if time.monotonic() >= deadline:
            parts = []
            if last_missing:
                parts.append(
                    "missing " + ", ".join(f"{i}:{image_ref}" for i in last_missing)
                )
            if last_errors:
                parts.append("errors " + "; ".join(last_errors))
            detail = "; ".join(parts) or "unknown registry readiness state"
            raise RuntimeError(
                f"required image artifacts for {spec.key} image_ref {image_ref!r} "
                f"not published after {max_wait:g}s: {detail}"
            )
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))


def resolve_data_lane(target: DeployTarget) -> str:
    """The data source for a target -- derived from the env, not a separate input axis."""
    return env_config(target.env).data_default


def enforce_data_lane_red_lines(
    target: DeployTarget, *, code_reviewed: bool | None = None
) -> str:
    """Fail closed on the data red lines, returning the resolved data_lane."""
    data_lane = resolve_data_lane(target)
    if target.env == "prod" and data_lane != "prod":
        raise ValueError(f"env=prod must use prod data, got data_lane={data_lane!r}")
    if data_lane == "prod" and code_reviewed is not True:
        raise ValueError(
            "prod data requires an explicit code-reviewed signal (RL-DATA-1); "
            f"got code_reviewed={code_reviewed!r}"
        )
    if target.service == "finance_report/app" and target.env in ("staging", "prod"):
        manifest_path = Path("/data/backups/anonymized/manifest.json")
        if manifest_path.exists():
            try:
                import json
                from datetime import datetime, timezone

                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                gen_at = m.get("generated_at")
                dt = parse_github_time(gen_at) if isinstance(gen_at, str) else None
                if dt is not None:
                    age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400
                    if age_days > 7.0:
                        logging.getLogger("deploy_v2").warning(
                            "Anonymized snapshot for %s is older than 7 days (age=%.1f days)",
                            target.env,
                            age_days,
                        )
            except Exception as exc:
                logging.getLogger("deploy_v2").debug(
                    "Failed to evaluate anonymized snapshot freshness: %s", exc
                )
    return data_lane
