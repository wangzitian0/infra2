#!/usr/bin/env python3
"""IaC Runner control plane HTTP service (FastAPI).

Receives signed /deploy requests from GitHub Actions and runs invoke {service}.sync.
"""

import base64
import contextlib
import functools
import hashlib
import hmac
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from infra2_sdk.service import ProbeResult, init_service, serve
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,40}\Z")
_TAG_RE = re.compile(r"\Av\d+\.\d+\.\d+\Z")
_PR_RE = re.compile(r"\A(?:pr-[1-9]\d*|[1-9]\d{0,5})\Z")


def classify_ref(ref: str | int) -> str:
    """Classify a deploy ref without importing repo-root packages outside /app."""
    cleaned = str(ref).strip() if ref is not None else ""
    if not cleaned:
        raise ValueError("deploy ref must be non-empty")
    if _TAG_RE.match(cleaned):
        return "tag"
    if cleaned == "main":
        return "branch"
    if _PR_RE.fullmatch(cleaned):
        return "pr"
    if _SHA_RE.match(cleaned):
        return "sha"
    raise ValueError(
        f"unrecognized deploy ref {ref!r}: expected 'main', 'vX.Y.Z', 'pr-<N>', "
        "a 1-6 digit PR number, or a 7-40 hex commit sha"
    )


app = FastAPI(
    title="Infra2 IaC Runner",
    description="GitOps deployment control plane webhook service",
    docs_url="/docs",
    redoc_url=None,
)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
WORKSPACE = Path("/workspace")
GIT_REPO_URL = os.environ.get("GIT_REPO_URL")
SECRETS_FILE = Path("/secrets/.env")
RECENT_DEPLOY_TTL_SECONDS = 600
# Deploy records live on the /workspace volume, beside the repo checkout (#1439).
DEPLOY_STATE_FILE = (
    Path(os.environ.get("IAC_RUNNER_STATE_DIR") or WORKSPACE / ".iac_runner")
    / "deploy_state.json"
)
MAX_PERSISTED_DEPLOYS = 64
SIGNATURE_TTL_SECONDS = 300
MAX_REQUEST_BODY_BYTES = 65536
EXACT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
DEPLOYMENT_ID_RE = re.compile(r"^[0-9a-f]{16}$")
REQUIRED_PYTHON_MODULES = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "pydantic": "pydantic",
    "httpx": "httpx",
    "invoke": "invoke",
    "python-dotenv": "dotenv",
    "PyYAML": "yaml",
    "rich": "rich",
}
REQUIRED_BINARIES = ("git", "op")
# 1Password service-account health is FUNCTIONAL, not presence-only: a deleted/invalid SA
# leaves OP_SERVICE_ACCOUNT_TOKEN set but op broken — the silent-green failure behind the
# #284 outage. `op whoami` actually authenticates the SA token (fails on a deleted/invalid
# SA, the real incident), without assuming vault-access semantics. Throttled (token validity
# is slow-changing; don't call the 1Password API on every /health hit — same reasoning as
# the vault-agent lookup throttle, #292).
OP_HEALTHCHECK_TTL_SECONDS = 300
_op_health_lock = threading.Lock()
# `at` starts at -inf (always stale under monotonic time) so the FIRST /health after process
# start runs the real op check instead of serving the default ok=False — otherwise a fresh
# container whose monotonic clock is < TTL would report a false 503 for up to the TTL window.
_op_health_cache: dict[str, object] = {"ok": False, "at": float("-inf")}

_deploy_state_lock = threading.Lock()
DeploymentKey = tuple[Any, ...]
_in_flight_deploys: set[DeploymentKey] = set()
_recent_deploys: dict[DeploymentKey, tuple[float, dict]] = {}
_seen_nonces: dict[str, float] = {}
_nonce_lock = threading.Lock()

if not GIT_REPO_URL:
    raise RuntimeError("GIT_REPO_URL environment variable must be set")


def verify_iac_signature(
    payload: bytes, signature: str, timestamp: str, nonce: str
) -> bool:
    if not WEBHOOK_SECRET:
        logger.error("WEBHOOK_SECRET is not configured")
        return False
    if not timestamp or not nonce:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", nonce):
        return False
    try:
        timestamp_int = int(timestamp)
    except ValueError:
        return False
    now = int(time.time())
    if abs(now - timestamp_int) > SIGNATURE_TTL_SECONDS:
        return False

    signed_payload = f"{timestamp}.{nonce}.".encode() + payload
    expected = (
        "sha256="
        + hmac.new(WEBHOOK_SECRET.encode(), signed_payload, hashlib.sha256).hexdigest()
    )
    if not signature or not hmac.compare_digest(expected, signature):
        return False

    nonce_key = f"{timestamp}:{nonce}"
    with _nonce_lock:
        expired = [
            key
            for key, seen_at in _seen_nonces.items()
            if now - seen_at > SIGNATURE_TTL_SECONDS
        ]
        for key in expired:
            _seen_nonces.pop(key, None)
        if nonce_key in _seen_nonces:
            return False
        _seen_nonces[nonce_key] = now
    return True


def verify_iac_request(raw_body: bytes, headers: Mapping[str, str]) -> bool:
    return verify_iac_signature(
        raw_body,
        headers.get("X-Hub-Signature-256", ""),
        headers.get("X-IAC-Timestamp", ""),
        headers.get("X-IAC-Nonce", ""),
    )


GITHUB_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_JWKS_URL = f"{GITHUB_OIDC_ISSUER}/.well-known/jwks"
OIDC_ALLOWED_REPO = "wangzitian0/infra2"
OIDC_ALLOWED_AUDIENCE = "iac-runner"
OIDC_REF_RE = re.compile(r"\A(refs/heads/main|refs/tags/v.+)\Z")
OIDC_JWKS_TTL_SECONDS = 3600
_jwks_lock = threading.Lock()
_jwks_cache: dict[str, object] = {"keys": [], "at": float("-inf")}


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _fetch_github_jwks() -> list[dict]:
    now = time.monotonic()
    with _jwks_lock:
        if (
            now - float(_jwks_cache["at"]) < OIDC_JWKS_TTL_SECONDS
            and _jwks_cache["keys"]
        ):
            return list(_jwks_cache["keys"])  # type: ignore[arg-type]
    with urllib.request.urlopen(GITHUB_OIDC_JWKS_URL, timeout=10) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    keys = doc.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ValueError("GitHub OIDC JWKS returned no keys")
    with _jwks_lock:
        _jwks_cache["keys"] = keys
        _jwks_cache["at"] = now
    return keys


def _verify_rs256_jwk(signing_input: bytes, signature: bytes, jwk: dict) -> bool:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if jwk.get("kty") != "RSA":
        return False
    n = int.from_bytes(_b64url_decode(str(jwk["n"])), "big")
    e = int.from_bytes(_b64url_decode(str(jwk["e"])), "big")
    public_key = rsa.RSAPublicNumbers(e, n).public_key()
    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:  # noqa: BLE001
        return False


def verify_github_oidc_token(
    auth_header: str,
    *,
    now=time.time,
    jwks_fetcher=None,
) -> tuple[bool, str, dict]:
    """Verify a GitHub Actions OIDC Bearer token for production deploys (#1126)."""
    if jwks_fetcher is None:
        jwks_fetcher = _fetch_github_jwks
    if not auth_header or not auth_header.startswith("Bearer "):
        return (
            False,
            "Production deploy requires a GitHub Actions OIDC Bearer token",
            {},
        )
    token = auth_header.removeprefix("Bearer ").strip()
    parts = token.split(".")
    if len(parts) != 3:
        return False, "Malformed OIDC token", {}
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        signature = _b64url_decode(parts[2])
    except Exception:  # noqa: BLE001
        return False, "Malformed OIDC token encoding", {}
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return False, "Malformed OIDC token claims", {}
    if header.get("alg") != "RS256" or not header.get("kid"):
        return False, "Unsupported OIDC token algorithm or missing kid", {}

    try:
        keys = jwks_fetcher()
    except Exception as exc:  # noqa: BLE001
        return False, f"OIDC JWKS fetch failed: {exc}", {}

    kid = str(header["kid"])
    jwk = next(
        (k for k in keys if isinstance(k, dict) and str(k.get("kid")) == kid), None
    )
    if jwk is None:
        return False, "OIDC signing key not found in GitHub JWKS", {}

    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    if not _verify_rs256_jwk(signing_input, signature, jwk):
        return False, "Invalid OIDC token signature", {}

    current_time = float(now())
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or current_time >= float(exp):
        return False, "OIDC token has expired", {}
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and current_time + 30 < float(nbf):
        return False, "OIDC token is not yet valid", {}
    if claims.get("iss") != GITHUB_OIDC_ISSUER:
        return False, f"Unexpected OIDC issuer: {claims.get('iss')!r}", {}
    aud_claim = claims.get("aud")
    aud_ok = (
        aud_claim == OIDC_ALLOWED_AUDIENCE
        if isinstance(aud_claim, str)
        else (
            isinstance(aud_claim, list)
            and OIDC_ALLOWED_AUDIENCE in [str(a) for a in aud_claim]
        )
    )
    if not aud_ok:
        return (
            False,
            f"Unexpected OIDC audience: {aud_claim!r} (expected {OIDC_ALLOWED_AUDIENCE!r})",
            {},
        )
    if claims.get("repository") != OIDC_ALLOWED_REPO:
        return False, f"Unexpected OIDC repository: {claims.get('repository')!r}", {}
    if claims.get("environment") != "production":
        return (
            False,
            f"OIDC token environment must be 'production', got {claims.get('environment')!r}",
            {},
        )
    ref_claim = str(claims.get("ref") or "")
    if not OIDC_REF_RE.fullmatch(ref_claim):
        return (
            False,
            f"OIDC token ref {ref_claim!r} does not match refs/heads/main or refs/tags/v*",
            {},
        )
    return True, "", claims


def validate_deploy_ref(ref: str | None) -> str | None:
    if not isinstance(ref, str):
        return None
    normalized = ref.strip().lower()
    return normalized if EXACT_COMMIT_RE.fullmatch(normalized) else None


def parse_bool(value) -> bool:
    """Parse booleans from JSON or common string literals."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off", ""}:
            return False
    raise ValueError("wait must be a boolean")


def _normalize_services(services: list[str] | None) -> tuple[str, ...]:
    """Canonical service-set identity; omitted services means the all-services operation."""
    if services is None:
        return ("__all__",)
    return tuple(sorted({service.strip() for service in services}))


def validate_version_ref(value, *, allow_preview_refs: bool = False) -> str | None:
    """Validate optional version_ref (tag/sha by default, plus branch/pr when preview/rollout)."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("version_ref must be a vX.Y.Z tag or a 7-40 hex commit sha")
    cleaned = value.strip()
    try:
        form = classify_ref(cleaned)
    except ValueError as exc:
        raise ValueError(
            "version_ref must be a vX.Y.Z tag or a 7-40 hex commit sha"
        ) from exc
    allowed = ("tag", "sha", "branch", "pr") if allow_preview_refs else ("tag", "sha")
    if form not in allowed:
        raise ValueError("version_ref must be a vX.Y.Z tag or a 7-40 hex commit sha")
    return cleaned.lower() if form == "sha" else cleaned


DEPLOY_ACTIONS = ("sync", "up", "down")


def _sync_spec_digest(sync_spec: Mapping[str, Any] | None) -> str:
    if not sync_spec:
        return ""
    encoded = json.dumps(
        dict(sync_spec), sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _deployment_key(
    env: str,
    ref: str,
    services: list[str] | None = None,
    version_ref: str | None = None,
    action: str = "sync",
    sync_spec: Mapping[str, Any] | None = None,
) -> DeploymentKey:
    base: tuple[Any, ...] = (
        env,
        ref,
        _normalize_services(services),
        version_ref or "",
        action or "sync",
    )
    spec_digest = _sync_spec_digest(sync_spec)
    return (*base, spec_digest) if spec_digest else base


def _action_kwargs(action: str | None) -> dict:
    """Only a non-default action travels as a kwarg (legacy fakes keep their shape)."""
    return {"action": action} if action and action != "sync" else {}


def _sync_spec_kwargs(sync_spec: Mapping[str, Any] | None) -> dict:
    return {"sync_spec": dict(sync_spec)} if sync_spec is not None else {}


def _deployment_id(key: DeploymentKey) -> str:
    service_identity = ",".join(key[2])
    version_identity = key[3] if len(key) > 3 and key[3] else ""
    seed = f"{key[0]}:{key[1]}:{service_identity}"
    if version_identity:
        seed += f":{version_identity}"
    if len(key) > 4 and key[4] and key[4] != "sync":
        seed += f":{key[4]}"
    if len(key) > 5 and key[5]:
        seed += f":{key[5]}"
    return hashlib.sha256(seed.encode()).hexdigest()[:16]


def _recent_result(key: DeploymentKey) -> dict | None:
    item = _recent_deploys.get(key)
    if not item:
        return None
    completed_at, response = item
    if time.monotonic() - completed_at > RECENT_DEPLOY_TTL_SECONDS:
        _recent_deploys.pop(key, None)
        return None
    return response


# --- Persistent deploy records (#1439) -------------------------------------------------
# A restart used to erase _in_flight_deploys and _recent_deploys, and the client poll then
# got "not_found" (run 41967457003). Now every change is saved to DEPLOY_STATE_FILE under
# _deploy_state_lock (temp file, fsync, os.replace: a reader or a crash sees a whole file).
# The thread of a deploy that was in flight died with the process, so at load its key
# becomes an "interrupted" record: a transient fault that the client may request again.


def _key_to_json(key: DeploymentKey) -> dict:
    payload: dict[str, Any] = dict(
        zip(("env", "ref", "services", "version_ref", "action"), key)
    )
    if len(key) > 5 and key[5]:
        payload["sync_spec_digest"] = key[5]
    return payload


def _key_from_json(raw) -> DeploymentKey:
    env, ref, services = raw["env"], raw["ref"], raw["services"]
    version_ref, action = raw["version_ref"], raw["action"]
    if not all(isinstance(s, str) for s in (env, ref, version_ref, action, *services)):
        raise ValueError("a saved key is malformed")
    spec_digest = raw.get("sync_spec_digest")
    if spec_digest is not None:
        if not isinstance(spec_digest, str):
            raise ValueError("a saved key is malformed")
        if spec_digest:
            return (env, ref, tuple(services), version_ref, action, spec_digest)
    return (env, ref, tuple(services), version_ref, action)


def _interrupted_response(key: DeploymentKey) -> dict:
    return {
        "status": "interrupted",
        "deployment_id": _deployment_id(key),
        "env": key[0],
        "ref": key[1],
        "triggered_by": "unknown",
        "requested_services": list(key[2]),
        "error": (
            "iac_runner restarted while this deployment was in flight, so its outcome "
            "is unknown. Request it again: a service whose config hash matches is skipped."
        ),
    }


def _save_state_locked() -> None:
    """Save the records. The caller holds _deploy_state_lock. A failed save is logged and
    never fails a deploy: the records stay in memory as before."""
    now_monotonic, now_wall = time.monotonic(), time.time()
    for key, (stored_at, _response) in list(_recent_deploys.items()):
        if now_monotonic - stored_at > RECENT_DEPLOY_TTL_SECONDS:
            del _recent_deploys[key]
    oldest_first = sorted(_recent_deploys, key=lambda k: _recent_deploys[k][0])
    payload = {
        "version": 1,
        "in_flight": [_key_to_json(key) for key in sorted(_in_flight_deploys)],
        "recent": [
            {
                "key": _key_to_json(key),
                "completed_at": now_wall - (now_monotonic - _recent_deploys[key][0]),
                "response": _recent_deploys[key][1],
            }
            for key in oldest_first[-MAX_PERSISTED_DEPLOYS:]
        ],
    }
    try:
        DEPLOY_STATE_FILE.parent.mkdir(exist_ok=True)  # never creates /workspace
        fd, tmp_name = tempfile.mkstemp(dir=DEPLOY_STATE_FILE.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, DEPLOY_STATE_FILE)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Deploy records not saved to %s: %s", DEPLOY_STATE_FILE, exc)


def _load_state() -> None:
    """Restore the saved records at start. It never raises: the runner must boot whatever
    the file holds (not UTF-8, nested past the recursion limit, the wrong shape). An
    unusable file is moved to .corrupt and the runner starts empty."""
    try:
        data = json.loads(DEPLOY_STATE_FILE.read_bytes().decode("utf-8"))
        if data["version"] != 1:
            raise ValueError("unknown version")
        now_wall, now_monotonic = time.time(), time.monotonic()
        restored: dict[DeploymentKey, tuple[float, dict]] = {}
        for item in data["recent"]:
            if not isinstance(item["response"], dict):
                raise ValueError("a saved response is malformed")
            age = max(0.0, now_wall - float(item["completed_at"]))
            key = _key_from_json(item["key"])
            restored[key] = (now_monotonic - age, item["response"])
        for raw_key in data["in_flight"]:
            key = _key_from_json(raw_key)
            restored[key] = (now_monotonic, _interrupted_response(key))
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.error("Deploy state file %s is unreadable: %s", DEPLOY_STATE_FILE, exc)
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Deploy state file %s is unusable: %s", DEPLOY_STATE_FILE, exc)
        with contextlib.suppress(OSError):
            os.replace(DEPLOY_STATE_FILE, str(DEPLOY_STATE_FILE) + ".corrupt")
        return
    with _deploy_state_lock:
        _recent_deploys.update(restored)
        _save_state_locked()  # drops what is too old and writes the interrupted records


def _evict_up_deploys_locked(
    env: str, services: tuple[str, ...], version_ref: str | None
) -> None:
    """Evict cached 'up' deploy results for (env, services, version_ref) on 'down'."""
    target_version_ref = version_ref or ""
    to_remove = [
        k
        for k in _recent_deploys
        if k[0] == env
        and k[2] == services
        and k[3] == target_version_ref
        and len(k) > 4
        and k[4] == "up"
    ]
    for k in to_remove:
        _recent_deploys.pop(k, None)
    _save_state_locked()


def _reusable_result(key: DeploymentKey) -> dict | None:
    """A remembered result worth serving INSTEAD of deploying again — a success only.

    The window exists to collapse duplicate requests for work already done. A failure is
    not such work: an operator's natural next move is to fix the cause outside the
    request's coordinates and retry the same coordinates, and serving the remembered
    failure returns the original verbatim — same deployment_id, same message — as if
    nothing had been fixed. v1.1.77's staging soak failed on a stale local tag in the
    runner's workspace; the tag was repaired on the runner and the rerun reported the
    identical failure from memory (2026-09-09). Polling a deployment's status still
    reports the failure (that is how deploy_v2 learns of it); only the "skip the work"
    shortcut is limited to successes.

    Declining to reuse is all this does — it never discards the entry (review on this
    PR). The synchronous path reads the result it just stored AFTER releasing the lock,
    so a concurrent request that removed the failure here would leave the original one
    answering "Deployment finished without a stored result" about its own deploy. The
    entry ages out on the TTL like every other.
    """
    if len(key) > 4 and key[4] == "down":
        return None
    response = _recent_result(key)
    if response is None or response.get("status") == "completed":
        return response
    return None


def _in_progress_response(
    env: str,
    ref: str,
    triggered_by: str = "unknown",
    duplicate: bool = False,
    services: list[str] | None = None,
    version_ref: str | None = None,
    action: str = "sync",
    sync_spec: Mapping[str, Any] | None = None,
) -> dict:
    key = _deployment_key(env, ref, services, version_ref, action, sync_spec=sync_spec)
    response = {
        "status": "in_progress",
        "deployment_id": _deployment_id(key),
        "env": env,
        "ref": ref,
        "triggered_by": triggered_by,
        "requested_services": list(key[2]),
        "status_url": "/deploy/status",
    }
    if version_ref:
        response["version_ref"] = version_ref
    if action and action != "sync":
        response["action"] = action
    if duplicate:
        response["duplicate"] = True
    return response


def _completed_response(
    env: str,
    ref: str,
    triggered_by: str,
    result,
    services: list[str] | None = None,
    version_ref: str | None = None,
    action: str = "sync",
    sync_spec: Mapping[str, Any] | None = None,
) -> dict:
    # Keyed exactly as the deployment was stored so /deploy/status matches its id.
    key = _deployment_key(env, ref, services, version_ref, action, sync_spec=sync_spec)
    result_payload = (
        result.to_public_dict()
        if hasattr(result, "to_public_dict")
        else result.to_dict()
    )
    response = {
        "status": "completed" if result.success else "failed",
        "deployment_id": _deployment_id(key),
        "env": env,
        "ref": ref,
        "triggered_by": triggered_by,
        "requested_services": list(key[2]),
        "result": result_payload,
    }
    if version_ref:
        response["version_ref"] = version_ref
    if action and action != "sync":
        response["action"] = action
    return response


def _version_kwargs(version_ref: str | None) -> dict:
    """Only a set version_ref travels as a kwarg, so callers and fakes that predate
    truealpha#712 keep their exact positional shape."""
    return {"version_ref": version_ref} if version_ref else {}


def _timeout_kwargs(deploy_timeout: int | None) -> dict[str, int]:
    """Only a set deploy_timeout travels as a kwarg, preserving legacy 4-arg fakes."""
    return {"deploy_timeout": deploy_timeout} if deploy_timeout is not None else {}


def _deployment_target(
    version_ref: str | None,
    action: str | None = None,
    sync_spec: Mapping[str, Any] | None = None,
    deploy_timeout: int | None = None,
):
    """The thread target: _run_deployment itself when no optional kwargs are set."""
    kwargs = {
        **_version_kwargs(version_ref),
        **_action_kwargs(action),
        **_sync_spec_kwargs(sync_spec),
        **_timeout_kwargs(deploy_timeout),
    }
    if not kwargs:
        return _run_deployment
    return functools.partial(_run_deployment, **kwargs)


def _run_deployment(
    env: str,
    ref: str,
    triggered_by: str,
    services: list[str] | None = None,
    version_ref: str | None = None,
    action: str = "sync",
    sync_spec: Mapping[str, Any] | None = None,
    deploy_timeout: int | None = None,
) -> None:
    key = _deployment_key(env, ref, services, version_ref, action, sync_spec=sync_spec)
    response: dict | None = None
    try:
        from sync_runner import sync_services_by_version

        extra = {
            **_version_kwargs(version_ref),
            **_action_kwargs(action),
            **_sync_spec_kwargs(sync_spec),
            **_timeout_kwargs(deploy_timeout),
        }
        result = (
            sync_services_by_version(env, ref, triggered_by, services, **extra)
            if extra
            else sync_services_by_version(env, ref, triggered_by, services)
        )
        response = _completed_response(
            env,
            ref,
            triggered_by,
            result,
            services,
            version_ref=version_ref,
            action=action,
            sync_spec=sync_spec,
        )
    except Exception as exc:
        logger.exception("Deployment failed before producing a sync result")
        response = _failed_response(key, env, ref, triggered_by, str(exc))
    except BaseException as exc:
        # SystemExit or KeyboardInterrupt also ends this run. Record it as a failure,
        # let the finally block discard the key, and then let the exception propagate.
        logger.exception("Deployment interrupted before producing a sync result")
        response = _failed_response(
            key,
            env,
            ref,
            triggered_by,
            f"Deployment interrupted by {type(exc).__name__} before it produced a result",
        )
        raise
    finally:
        # Every exit path stores its result and discards the key in one locked step. A
        # poll never sees the key gone before its result exists, and no key stays in
        # flight until a restart (the bootstrap idle wait reads this set, #666).
        with _deploy_state_lock:
            if response is not None:
                _recent_deploys[key] = (time.monotonic(), response)
            _in_flight_deploys.discard(key)
            if action == "down":
                _evict_up_deploys_locked(env, key[2], version_ref)
            else:
                _save_state_locked()


def _failed_response(
    key: DeploymentKey, env: str, ref: str, triggered_by: str, error: str
) -> dict:
    return {
        "status": "failed",
        "deployment_id": _deployment_id(key),
        "env": env,
        "ref": ref,
        "triggered_by": triggered_by,
        "error": error,
        "requested_services": list(key[2]),
    }


def _dependency_checks() -> dict[str, bool]:
    checks = {
        f"python:{name}": importlib.util.find_spec(module) is not None
        for name, module in REQUIRED_PYTHON_MODULES.items()
    }
    checks.update(
        {f"binary:{name}": shutil.which(name) is not None for name in REQUIRED_BINARIES}
    )
    return checks


def op_service_account_works() -> bool:
    """Functionally authenticate the 1Password SA token (`op whoami`), not merely check the
    env var is present. Fail-closed; throttled to OP_HEALTHCHECK_TTL_SECONDS so /health
    doesn't call the op API every cycle. The old bare-presence check reported healthy while a
    deleted SA had silently broken op-gated deploys (#284) — token SET, op dead, green."""
    if not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN", "").strip():
        return False
    # monotonic clock for the TTL interval (matches _recent_result) — wall-clock jumps must
    # not cause extra op calls or an unexpectedly long cache window.
    with _op_health_lock:
        now = time.monotonic()
        if now - float(_op_health_cache["at"]) < OP_HEALTHCHECK_TTL_SECONDS:
            return bool(_op_health_cache["ok"])
        ok = False
        try:
            result = subprocess.run(["op", "whoami"], capture_output=True, timeout=10)
            ok = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        _op_health_cache["ok"] = ok
        _op_health_cache["at"] = time.monotonic()
        return ok


def _file_has_bytes(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


class RunnerErrorResponse(BaseModel):
    error: str
    model_config = ConfigDict(extra="allow")


class RunnerHealthResponse(BaseModel):
    status: str
    checks: Dict[str, bool]
    in_flight_deploys: int
    git_sha: str
    sdk_version: str
    task_sdk: str
    runner_input_sha256: str = ""


def _allowed_deploy_envs() -> frozenset[str] | None:
    raw = os.environ.get("IAC_RUNNER_ALLOWED_ENVS", "").strip()
    if not raw:
        return None
    allowed = frozenset(part.strip() for part in raw.split(",") if part.strip())
    return allowed or None


def _is_env_allowed(env: str, allowed_envs: frozenset[str] | None) -> bool:
    if allowed_envs is None:
        return True
    if env in allowed_envs:
        return True
    # Staging runner accepts ephemeral preview deployments when preview is not explicitly
    # split out, whereas production-only runners never allow staging or preview.
    if env == "preview" and "staging" in allowed_envs:
        return True
    return False


class DeployRequest(BaseModel):
    env: str = "staging"
    ref: str | None = None
    tag: str | None = None
    triggered_by: str = "unknown"
    wait: bool | str = False
    services: List[str] | None = None
    version_ref: str | None = None
    action: str | None = "sync"
    deploy_timeout: int | None = None
    model_config = ConfigDict(extra="allow")


class DeployStatusRequest(BaseModel):
    env: str = "staging"
    ref: str | None = None
    tag: str | None = None
    triggered_by: str = "unknown"
    services: List[str] | None = None
    deployment_id: str | None = None
    version_ref: str | None = None
    action: str | None = "sync"
    model_config = ConfigDict(extra="allow")


class DeployResultResponse(BaseModel):
    status: str
    deployment_id: str | None = None
    env: str | None = None
    ref: str | None = None
    triggered_by: str | None = None
    requested_services: List[str] | None = None
    version_ref: str | None = None
    action: str | None = None
    cached: bool | None = None
    wait: bool | None = None
    error: str | None = None
    output: str | None = None
    services: List[Any] | None = None
    candidate_deployment_ids: List[str] | None = None
    expected_deployment_id: str | None = None
    model_config = ConfigDict(extra="allow")


for _model in (
    RunnerErrorResponse,
    RunnerHealthResponse,
    DeployRequest,
    DeployStatusRequest,
    DeployResultResponse,
):
    _model.model_rebuild(_types_namespace=globals())


def _workspace_repo_path() -> Path:
    """Return the mounted workspace checkout directory for GIT_REPO_URL."""
    repo_name = Path(GIT_REPO_URL).stem if GIT_REPO_URL else "unknown"
    return WORKSPACE / repo_name


def _workspace_git_sha() -> str:
    """Return the live workspace short commit SHA, falling back to GIT_SHA env."""
    repo_path = _workspace_repo_path()
    if repo_path.is_dir():
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            sha = result.stdout.strip()
            if result.returncode == 0 and sha:
                return sha
        except (OSError, subprocess.SubprocessError):
            pass
    return os.environ.get("GIT_SHA", "unknown").strip() or "unknown"


# sync_runner.prepare_ref_env runs each deploy task in a venv of the ref's own uv.lock.
TASK_SDK_SOURCE = "ref_lock"


def _installed_sdk_version() -> str:
    """The infra2-sdk version installed in this image, or ``unknown``.

    The reconcile reads it before a deploy: the runner compiles the composes of a ref with
    this SDK, so a ref that locks a newer SDK must stop early (#1822).
    """
    try:
        return importlib.metadata.version("infra2-sdk")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _runner_checks() -> dict[str, bool]:
    checks = {
        "http": True,
        "vault_secrets": _file_has_bytes(SECRETS_FILE),
        "git_repo_url": bool(GIT_REPO_URL),
        "webhook_secret": bool(WEBHOOK_SECRET),
        "op_service_account_token": op_service_account_works(),
        # Fail closed when DOKPLOY_API_KEY is empty: its Dokploy compose env can be
        # wiped on redeploy, after which every deploy fails with a cryptic "No
        # GitHub provider found". Surfacing it here makes the container unhealthy
        # immediately instead of silently accepting deploys it cannot complete.
        "dokploy_api_key": bool(os.environ.get("DOKPLOY_API_KEY", "").strip()),
    }
    checks.update(_dependency_checks())
    checks["git_workspace"] = _workspace_repo_path().exists()
    return checks


def _runner_readiness_checker() -> ProbeResult:
    checks = _runner_checks()
    failing = [name for name, ok in checks.items() if not ok]
    if failing:
        return ProbeResult(
            name="runner", ok=False, detail=f"failing={','.join(failing)}"
        )
    return ProbeResult(name="runner", ok=True, detail="runner ready")


init_service(
    app,
    name="iac-runner",
    checks={"runner": _runner_readiness_checker},
)
# Replace SDK generic /health with runner's flat boolean checks + in_flight_deploys contract.
app.router.routes[:] = [
    r for r in app.router.routes if getattr(r, "path", None) != "/health"
]

_orig_openapi = app.openapi


def _custom_openapi() -> Dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = _orig_openapi()
    schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    for model in (DeployRequest, DeployStatusRequest):
        model_schema = model.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        defs = model_schema.pop("$defs", None) or {}
        for def_name, def_schema in defs.items():
            schemas.setdefault(def_name, def_schema)
        schemas[model.__name__] = model_schema
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _custom_openapi  # type: ignore[method-assign]


@app.get(
    "/health",
    tags=["Observability"],
    response_model=RunnerHealthResponse,
    responses={503: {"model": RunnerHealthResponse}},
    operation_id="get_health",
)
def health() -> JSONResponse:
    checks = _runner_checks()
    all_healthy = all(checks.values())
    status_code = 200 if all_healthy else 503

    # The bootstrap self-update reads this count and waits for zero before it recreates
    # the container, because a recreate drops this in-memory state (#666). It stays out
    # of `checks`: a count of 0 is falsy and would make the runner report "degraded".
    with _deploy_state_lock:
        in_flight_deploys = len(_in_flight_deploys)

    return JSONResponse(
        content={
            "status": "healthy" if all_healthy else "degraded",
            "checks": checks,
            "in_flight_deploys": in_flight_deploys,
            "git_sha": _workspace_git_sha(),
            "sdk_version": _installed_sdk_version(),
            # A deploy task imports the SDK that the uv.lock of its ref locks, not
            # sdk_version above (sync_runner.prepare_ref_env, #1822).
            "task_sdk": TASK_SDK_SOURCE,
            "runner_input_sha256": os.environ.get("RUNNER_INPUT_SHA256", ""),
        },
        status_code=status_code,
    )


def _keys_for_legacy_status(env: str, ref: str) -> list[DeploymentKey]:
    """Find old-client candidates; more than one is ambiguous and must fail closed."""
    active_recent = {
        key for key in list(_recent_deploys) if _recent_result(key) is not None
    }
    keys = set(_in_flight_deploys) | active_recent
    return sorted(key for key in keys if key[:2] == (env, ref))


def _parse_json_object(raw_body: bytes) -> dict[str, Any] | None:
    if not raw_body.strip():
        return {}
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _validate_sync_spec(
    raw_spec: Any,
    *,
    env: str,
    action: str,
    services: list[str] | None,
) -> tuple[dict[str, Any] | None, tuple[dict[str, Any], int] | None]:
    """Validate optional sync_spec against the authenticated top-level env, action, and services."""
    if raw_spec is None:
        return None, None
    if not isinstance(raw_spec, dict):
        return None, ({"error": "sync_spec must be a JSON object"}, 400)
    spec = dict(raw_spec)
    if not services or len(services) != 1:
        return None, (
            {"error": "sync_spec requires exactly one target service in services"},
            400,
        )
    if (
        "service" in spec
        and str(spec.get("service") or "").strip() != services[0].strip()
    ):
        return None, (
            {
                "error": f"sync_spec.service {spec.get('service')!r} does not match services[0] {services[0]!r}"
            },
            400,
        )
    mode = str(spec.get("mode") or "").strip().lower()
    if env == "preview":
        if mode != "preview" or action not in ("up", "down"):
            return None, (
                {
                    "error": "preview env requires sync_spec.mode='preview' and action in ('up', 'down')"
                },
                403,
            )
        spec_action = str(spec.get("action") or action).strip().lower()
        if spec_action != action:
            return None, (
                {
                    "error": f"sync_spec.action {spec_action!r} does not match action {action!r}"
                },
                400,
            )
        if "env" in spec and str(spec.get("env") or "").strip().lower() not in (
            "",
            "preview",
        ):
            return None, ({"error": "sync_spec.env cannot override preview env"}, 403)
        return spec, None

    if mode != "fixed" or action not in ("sync", "up"):
        return None, (
            {
                "error": "fixed env requires sync_spec.mode='fixed' and action in ('sync', 'up')"
            },
            403 if mode == "fixed" else 400,
        )
    spec_action = str(spec.get("action") or "up").strip().lower()
    if spec_action != "up":
        return None, (
            {"error": f"sync_spec.action {spec_action!r} must be 'up' for fixed env"},
            400,
        )
    raw_spec_env = str(spec.get("env") or "").strip().lower()
    if raw_spec_env not in ("staging", "prod", "production"):
        return None, (
            {
                "error": "sync_spec.env is required and must be staging, prod, or production"
            },
            400,
        )
    canonical_spec_env = "production" if raw_spec_env == "prod" else raw_spec_env
    if canonical_spec_env != env:
        return None, (
            {
                "error": f"sync_spec.env {raw_spec_env!r} is forbidden for runner env {env!r}"
            },
            403,
        )
    return spec, None


class _RequestBodyError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message


async def _read_body_with_limit(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise _RequestBodyError(400, "Invalid Content-Length header") from exc
        if declared < 0:
            raise _RequestBodyError(400, "Invalid Content-Length header")
        if declared > MAX_REQUEST_BODY_BYTES:
            raise _RequestBodyError(413, "Request body exceeds maximum size")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BODY_BYTES:
            raise _RequestBodyError(413, "Request body exceeds maximum size")
        chunks.append(chunk)
    return b"".join(chunks)


def _process_deploy_request(
    raw_body: bytes, headers: Mapping[str, str]
) -> tuple[dict[str, Any], int]:
    if not verify_iac_request(raw_body, headers):
        return {"error": "Invalid signature"}, 401

    payload = _parse_json_object(raw_body)
    if payload is None:
        return {"error": "JSON object required"}, 400
    env = payload.get("env", "staging")
    ref = validate_deploy_ref(payload.get("ref") or payload.get("tag"))
    triggered_by = payload.get("triggered_by", "unknown")
    try:
        wait = parse_bool(payload.get("wait", False))
    except ValueError as exc:
        return {"error": str(exc)}, 400

    if not ref:
        return {"error": "Ref must be an exact 40-character commit SHA"}, 400

    if env not in ("staging", "production", "preview"):
        return {"error": "Invalid env (must be staging, production, or preview)"}, 400
    allowed_envs = _allowed_deploy_envs()
    if not _is_env_allowed(env, allowed_envs):
        return {
            "error": f"Runner does not accept env {env!r} (allowed={sorted(allowed_envs)})"
        }, 403

    services = payload.get("services")
    if env == "production":
        oidc_ok, oidc_err, oidc_claims = verify_github_oidc_token(
            headers.get("Authorization", "")
        )
        if not oidc_ok:
            return {"error": oidc_err}, 403
        actor = str(oidc_claims.get("actor") or "").strip()
        if actor and triggered_by in ("unknown", "deploy_v2"):
            triggered_by = f"github-oidc:{actor}"
    if services is not None:
        if not isinstance(services, list) or not all(
            isinstance(s, str) for s in services
        ):
            return {"error": "services must be a list of strings"}, 400
        if not services or any(not service.strip() for service in services):
            return {
                "error": "services must be a non-empty list of non-empty strings"
            }, 400

    action = payload.get("action") or "sync"
    if action not in DEPLOY_ACTIONS:
        return {"error": f"action must be one of {list(DEPLOY_ACTIONS)}"}, 400
    sync_spec, spec_err = _validate_sync_spec(
        payload.get("sync_spec"), env=env, action=action, services=services
    )
    if spec_err is not None:
        return spec_err
    try:
        version_ref = validate_version_ref(
            payload.get("version_ref"),
            allow_preview_refs=(env == "preview" or action in ("up", "down")),
        )
    except ValueError as exc:
        return {"error": str(exc)}, 400
    deploy_timeout = payload.get("deploy_timeout")
    if deploy_timeout is not None and (
        isinstance(deploy_timeout, bool)
        or not isinstance(deploy_timeout, int)
        or deploy_timeout <= 0
    ):
        return {"error": "deploy_timeout must be a positive integer"}, 400
    logger.info(
        f"Deployment: {ref} to {env} by {triggered_by}"
        + (f" (version_ref {version_ref})" if version_ref else "")
        + (f" (action {action})" if action != "sync" else "")
        + (f" (deploy_timeout {deploy_timeout}s)" if deploy_timeout is not None else "")
    )

    if wait:
        key = _deployment_key(
            env, ref, services, version_ref, action, sync_spec=sync_spec
        )
        with _deploy_state_lock:
            recent = _reusable_result(key)
            if recent:
                return {**recent, "cached": True}, 200
            if key in _in_flight_deploys:
                return (
                    _in_progress_response(
                        env,
                        ref,
                        triggered_by,
                        True,
                        services,
                        version_ref=version_ref,
                        action=action,
                        sync_spec=sync_spec,
                    ),
                    202,
                )
            _in_flight_deploys.add(key)
            if action == "down":
                _evict_up_deploys_locked(env, key[2], version_ref)
            else:
                _save_state_locked()

        _run_deployment(
            env,
            ref,
            triggered_by,
            services,
            **_version_kwargs(version_ref),
            **_action_kwargs(action),
            **_sync_spec_kwargs(sync_spec),
            **_timeout_kwargs(deploy_timeout),
        )
        with _deploy_state_lock:
            response = _recent_result(key) or {
                "status": "failed",
                "env": env,
                "ref": ref,
                "triggered_by": triggered_by,
                "error": "Deployment finished without a stored result",
            }
        status_code = 200 if response.get("status") == "completed" else 500
        return response, status_code

    key = _deployment_key(env, ref, services, version_ref, action, sync_spec=sync_spec)
    with _deploy_state_lock:
        recent = _reusable_result(key)
        if recent:
            return {**recent, "cached": True}, 200
        if key in _in_flight_deploys:
            return (
                _in_progress_response(
                    env,
                    ref,
                    triggered_by,
                    True,
                    services,
                    version_ref=version_ref,
                    action=action,
                    sync_spec=sync_spec,
                ),
                202,
            )
        _in_flight_deploys.add(key)
        if action == "down":
            _evict_up_deploys_locked(env, key[2], version_ref)
        else:
            _save_state_locked()

    if services is not None:
        thread = threading.Thread(
            target=_deployment_target(
                version_ref,
                action,
                sync_spec=sync_spec,
                deploy_timeout=deploy_timeout,
            ),
            args=(env, ref, triggered_by, services),
        )
    else:
        thread = threading.Thread(
            target=_deployment_target(
                version_ref,
                action,
                sync_spec=sync_spec,
                deploy_timeout=deploy_timeout,
            ),
            args=(env, ref, triggered_by),
        )
    thread.daemon = True
    thread.start()

    return (
        {
            **_in_progress_response(
                env,
                ref,
                triggered_by,
                services=services,
                version_ref=version_ref,
                action=action,
                sync_spec=sync_spec,
            ),
            "wait": False,
        },
        202,
    )


@app.post(
    "/deploy",
    tags=["Deploy"],
    response_model=DeployResultResponse,
    responses={
        202: {"model": DeployResultResponse},
        400: {"model": RunnerErrorResponse},
        401: {"model": RunnerErrorResponse},
        403: {"model": RunnerErrorResponse},
        413: {"model": RunnerErrorResponse},
        500: {"model": DeployResultResponse},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/DeployRequest"}
                }
            },
        }
    },
    operation_id="trigger_deploy",
)
async def version_deploy(request: Request) -> JSONResponse:
    try:
        raw_body = await _read_body_with_limit(request)
    except _RequestBodyError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status_code)
    body, status_code = await run_in_threadpool(
        _process_deploy_request, raw_body, request.headers
    )
    return JSONResponse(body, status_code=status_code)


@app.get(
    "/deploy/status/{deployment_id}",
    tags=["Deploy"],
    response_model=DeployResultResponse,
    responses={
        400: {"model": RunnerErrorResponse},
        401: {"model": RunnerErrorResponse},
        404: {"model": DeployResultResponse},
    },
    operation_id="get_deploy_status",
)
def deployment_status_by_id(deployment_id: str, request: Request) -> JSONResponse:
    if not verify_iac_request(b"", request.headers):
        return JSONResponse({"error": "Invalid signature"}, status_code=401)
    if not DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        return JSONResponse(
            {"error": "deployment_id must be 16 lowercase hex characters"},
            status_code=400,
        )
    with _deploy_state_lock:
        for key in _in_flight_deploys:
            if _deployment_id(key) == deployment_id:
                return JSONResponse(
                    _in_progress_response(
                        key[0],
                        key[1],
                        "unknown",
                        services=list(key[2]),
                        version_ref=(key[3] if len(key) > 3 and key[3] else None),
                        action=(key[4] if len(key) > 4 and key[4] else "sync"),
                    ),
                    status_code=200,
                )
        for key in list(_recent_deploys):
            if _deployment_id(key) == deployment_id:
                recent = _recent_result(key)
                if recent:
                    return JSONResponse(recent, status_code=200)
    return JSONResponse(
        {"status": "not_found", "deployment_id": deployment_id},
        status_code=404,
    )


def _process_status_request(
    raw_body: bytes, headers: Mapping[str, str]
) -> tuple[dict[str, Any], int]:
    if not verify_iac_request(raw_body, headers):
        return {"error": "Invalid signature"}, 401

    payload = _parse_json_object(raw_body)
    if payload is None:
        return {"error": "JSON object required"}, 400
    env = payload.get("env", "staging")
    ref = validate_deploy_ref(payload.get("ref") or payload.get("tag"))
    triggered_by = payload.get("triggered_by", "unknown")
    deployment_id = payload.get("deployment_id")
    if not ref:
        return {"error": "Ref must be an exact 40-character commit SHA"}, 400
    if env not in ("staging", "production", "preview"):
        return {"error": "Invalid env (must be staging, production, or preview)"}, 400
    allowed_envs = _allowed_deploy_envs()
    if not _is_env_allowed(env, allowed_envs):
        return {
            "error": f"Runner does not accept env {env!r} (allowed={sorted(allowed_envs)})"
        }, 403

    services = payload.get("services")
    if services is not None:
        if not isinstance(services, list) or not all(
            isinstance(s, str) for s in services
        ):
            return {"error": "services must be a list of strings"}, 400
        if not services or any(not service.strip() for service in services):
            return {
                "error": "services must be a non-empty list of non-empty strings"
            }, 400
    if deployment_id is not None and (
        not isinstance(deployment_id, str)
        or not DEPLOYMENT_ID_RE.fullmatch(deployment_id)
    ):
        return {"error": "deployment_id must be 16 lowercase hex characters"}, 400

    action = payload.get("action") or "sync"
    if action not in DEPLOY_ACTIONS:
        return {"error": f"action must be one of {list(DEPLOY_ACTIONS)}"}, 400
    sync_spec, spec_err = _validate_sync_spec(
        payload.get("sync_spec"), env=env, action=action, services=services
    )
    if spec_err is not None:
        return spec_err
    try:
        version_ref = validate_version_ref(
            payload.get("version_ref"),
            allow_preview_refs=(env == "preview" or action in ("up", "down")),
        )
    except ValueError as exc:
        return {"error": str(exc)}, 400
    with _deploy_state_lock:
        if services is not None:
            key = _deployment_key(
                env, ref, services, version_ref, action, sync_spec=sync_spec
            )
        else:
            candidates = _keys_for_legacy_status(env, ref)
            if len(candidates) > 1:
                return (
                    {
                        "error": "Ambiguous deployment; deployment_id and services are required",
                        "candidate_deployment_ids": [
                            _deployment_id(item) for item in candidates
                        ],
                    },
                    409,
                )
            key = (
                candidates[0]
                if candidates
                else _deployment_key(env, ref, action=action, sync_spec=sync_spec)
            )

        expected_id = _deployment_id(key)
        if deployment_id is not None and deployment_id != expected_id:
            return (
                {
                    "error": "deployment_id does not match env/ref/services",
                    "expected_deployment_id": expected_id,
                },
                409,
            )
        if key in _in_flight_deploys:
            return (
                _in_progress_response(
                    env,
                    ref,
                    triggered_by,
                    services=list(key[2]),
                    version_ref=(key[3] if len(key) > 3 and key[3] else None),
                    action=(key[4] if len(key) > 4 and key[4] else "sync"),
                ),
                200,
            )
        recent = _recent_result(key)
        if recent:
            return recent, 200

    return (
        {
            "status": "not_found",
            "deployment_id": _deployment_id(key),
            "env": env,
            "ref": ref,
        },
        404,
    )


@app.post(
    "/deploy/status",
    tags=["Deploy"],
    response_model=DeployResultResponse,
    responses={
        400: {"model": RunnerErrorResponse},
        401: {"model": RunnerErrorResponse},
        404: {"model": DeployResultResponse},
        409: {"model": RunnerErrorResponse},
        413: {"model": RunnerErrorResponse},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/DeployStatusRequest"}
                }
            },
        }
    },
    operation_id="poll_deploy_status",
)
async def deployment_status(request: Request) -> JSONResponse:
    try:
        raw_body = await _read_body_with_limit(request)
    except _RequestBodyError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status_code)
    body, status_code = await run_in_threadpool(
        _process_status_request, raw_body, request.headers
    )
    return JSONResponse(body, status_code=status_code)


_load_state()


if __name__ == "__main__":
    port = int(os.environ.get("WEBHOOK_PORT", 8080))
    serve(app, host="0.0.0.0", port=port, workers=1, timeout_keep_alive=95)
