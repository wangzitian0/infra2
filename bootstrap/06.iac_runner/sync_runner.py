#!/usr/bin/env python3
"""
Sync Runner - executes invoke sync tasks for changed services.
"""

import concurrent.futures
import contextvars
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

WORKSPACE = Path("/workspace")
GIT_REPO_URL = os.environ["GIT_REPO_URL"]
GIT_BRANCH = os.environ.get("GIT_BRANCH") or "main"
DEPLOY_TIMEOUT = int(os.environ.get("DEPLOY_TIMEOUT") or "900")
MAX_RESULT_OUTPUT_CHARS = 4000
EXACT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")

REPO_NAME = Path(urlparse(GIT_REPO_URL).path).stem

# The iac-runner image bakes only this directory (build context = here), so
# `common/` is NOT importable from /app. Resolve the target lane's checkout
# dynamically per call so preview (/workspace/infra2-preview) never imports
# common.* from staging/prod (/workspace/infra2), and isolated container imports
# stay free of `common` at module load time.
_COMMON_IMPORT_LOCK = threading.Lock()
_ACTIVE_REPO_PATH: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "_ACTIVE_REPO_PATH", default=None
)
_SERVICE_CONCURRENCY = threading.BoundedSemaphore(4)

WORKSPACE_LOCK_FILE = Path("/tmp/workspace.lock")
DEPLOYMENT_LOCK_FILE = Path("/tmp/deployment.lock")
PREVIEW_WORKSPACE_LOCK_FILE = Path("/tmp/workspace-preview.lock")
PREVIEW_DEPLOYMENT_LOCK_FILE = Path("/tmp/deployment-preview.lock")
REF_ENV_LOCK_FILE = Path("/tmp/infra2-ref-venv.lock")
SYNC_PIPELINE_MODULE = "common.deploy.sync_pipeline"

# A deploy task runs in a venv that `uv sync --locked` builds from the uv.lock of the
# checked-out ref, so the task imports the infra2-sdk that the ref locks, not the SDK of
# this image (#1822). The venvs and the uv cache are on the /workspace volume, outside the
# git checkout, so `git clean` keeps them and a container recreate keeps them too.
REF_ENV_ROOT = WORKSPACE / ".ref-envs"
UV_CACHE_DIR = WORKSPACE / ".uv-cache"
REF_ENV_SYNC_TIMEOUT = 600  # seconds; a cold sync took 11 s in the replay
REF_ENV_KEEP = 8
REF_ENV_MARKER = ".infra2-synced"

# The bootstrap/* layer has no deploy.py (it's not a deploy.py-driven service), so its
# explicit "no sync task" entries are stated here; everything else is DERIVED.
_BOOTSTRAP_TASKS = {
    "bootstrap/vault": None,
    "bootstrap/1password": None,
    "bootstrap/iac-runner": None,
    "bootstrap/templates": None,
}


def _repo_root_for_imports(repo_path: Path | None = None) -> Path:
    """Resolve which checkout provides `common.*` for the current lane or test."""
    here = Path(__file__).resolve()
    repo_root = (
        here.parents[2]
        if len(here.parents) > 2 and (here.parents[2] / "common").is_dir()
        else None
    )
    candidate = repo_path or _ACTIVE_REPO_PATH.get()
    if candidate is not None:
        resolved = Path(candidate).resolve()
        if (resolved / "common").is_dir():
            return resolved
        if repo_root is not None and not resolved.name.endswith("-preview"):
            return repo_root
        return resolved
    default_checkout = WORKSPACE / REPO_NAME
    if (default_checkout / "common").is_dir():
        return default_checkout.resolve()
    if repo_root is not None:
        return repo_root
    return default_checkout.resolve()


@contextmanager
def _repo_common_context(repo_path: Path | None = None):
    """Temporarily bind `sys.path` and `sys.modules['common*']` to `repo_path`."""
    explicit_repo = repo_path or _ACTIVE_REPO_PATH.get()
    target_root = _repo_root_for_imports(repo_path)
    target_common = (target_root / "common").resolve()
    target_str = str(target_root)
    with _COMMON_IMPORT_LOCK:
        loaded_common = sys.modules.get("common")
        loaded_file = (
            getattr(loaded_common, "__file__", None) if loaded_common else None
        )
        same_loaded = False
        if loaded_file:
            try:
                same_loaded = Path(loaded_file).resolve().parent == target_common
            except OSError:
                same_loaded = False
        elif loaded_common is not None:
            loaded_paths = getattr(loaded_common, "__path__", None)
            if loaded_paths:
                same_loaded = any(
                    Path(p).resolve() == target_common for p in loaded_paths
                )

        if same_loaded:
            yield target_root
            return

        if explicit_repo is not None and not target_common.is_dir():
            raise ImportError(f"common package not found in {target_root}")

        saved_modules = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "common" or name.startswith("common.")
        }
        for name in saved_modules:
            sys.modules.pop(name, None)

        old_sys_path = list(sys.path)
        sys.path = [target_str, *[p for p in old_sys_path if p != target_str]]
        try:
            yield target_root
        finally:
            for name in [
                n for n in list(sys.modules) if n == "common" or n.startswith("common.")
            ]:
                sys.modules.pop(name, None)
            sys.modules.update(saved_modules)
            sys.path = old_sys_path


def _service_task_map(repo_path: Path | None = None) -> dict[str, "str | None"]:
    """service_id -> invoke sync task, DERIVED from common.deploy.deployer.discover_services (the single
    source) instead of a hand-maintained parallel list (Infra-013, same as deploy_contract).

    Lazy import: in the iac-runner image `common/` is resolved per lane checkout after
    checkout update, and every caller runs post-checkout or in the repo root.
    """
    with _repo_common_context(repo_path):
        from common.deploy.deployer import discover_services

        return {**discover_services(), **_BOOTSTRAP_TASKS}


def _all_services(repo_path: Path | None = None) -> list[str]:
    """Every deployable service_id (= common.deploy.deployer.discover_services keys), sorted."""
    with _repo_common_context(repo_path):
        from common.deploy.deployer import discover_services

        return sorted(discover_services())


_WAVE1_STATEFUL_SUFFIXES: frozenset[str] = frozenset(
    {"vault", "postgres", "redis", "s3", "authentik", "prefect"}
)


def partition_sync_waves(services: list[str] | set[str]) -> list[list[str]]:
    """Order stateful foundation services (Wave 1) ahead of consumers and apps (Wave 2)."""
    ordered = sorted(services)
    wave1 = [svc for svc in ordered if svc.split("/")[-1] in _WAVE1_STATEFUL_SUFFIXES]
    wave2 = [
        svc for svc in ordered if svc.split("/")[-1] not in _WAVE1_STATEFUL_SUFFIXES
    ]
    return [wave for wave in (wave1, wave2) if wave]


def _tail_text(value: str, limit: int = MAX_RESULT_OUTPUT_CHARS) -> str:
    if len(value) <= limit:
        return value
    return f"...<truncated {len(value) - limit} chars>...\n{value[-limit:]}"


def _first_matching_line(text: str, patterns: tuple[str, ...]) -> str:
    for line in text.splitlines():
        if any(pattern in line for pattern in patterns):
            return line.strip()
    return text.strip().splitlines()[-1].strip() if text.strip() else ""


def diagnose_failure(stderr: str, stdout: str = "") -> dict[str, str]:
    """Classify a failed invoke task into a one-look diagnostic."""
    combined = f"{stderr}\n{stdout}"
    missing_module_match = re.search(
        r"ModuleNotFoundError:\s+No module named ['\"]([^'\"]+)['\"]", combined
    )
    if missing_module_match:
        module_name = missing_module_match.group(1)
        return {
            "error_kind": "missing_python_dependency",
            "summary": f"IaC Runner runtime is missing Python module: {module_name}",
            "next_action": (
                "Rebuild or redeploy bootstrap/iac-runner from the current "
                "requirements.txt, then rerun the deployment."
            ),
        }

    if "Non-production requires DATA_PATH or ENV_SUFFIX" in combined:
        return {
            "error_kind": "missing_environment_isolation",
            "summary": "Child invoke task is missing DATA_PATH or ENV_SUFFIX for a non-production deploy.",
            "next_action": "Check IaC Runner child env: DEPLOY_ENV, ENV_SUFFIX, and ENV_DOMAIN_SUFFIX.",
        }

    secret_match = re.search(r"Secret not found:\s*([^\n]+)", combined)
    if secret_match:
        secret_path = secret_match.group(1).strip()
        return {
            "error_kind": "vault_secret_missing",
            "summary": f"Vault secret path is missing: {secret_path}",
            "next_action": f"Create or repair secret/data/{secret_path} before rerunning deploy.",
        }

    if "VAULT_TOKEN not set" in combined or "VAULT_ROOT_TOKEN not set" in combined:
        return {
            "error_kind": "vault_token_missing",
            "summary": "Child invoke task could not find VAULT_TOKEN.",
            "next_action": (
                "Check the IaC Runner AppRole login: VAULT_ROLE_ID/VAULT_SECRET_ID "
                "must be present in the runner env and `vault write auth/approle/login` "
                "must succeed (re-run setup-approle if the secret_id was wiped)."
            ),
        }

    # A record that did not end in time. It must be checked before the 1Password rule:
    # the output of a deploy can name a service account in a normal line, and that rule
    # then reported an invalid token for a slow Dokploy deployment (v3.2.72).
    if re.search(r"Dokploy deployment \S+ is still '[^']*' after \d+s", combined):
        return {
            "error_kind": "dokploy_record_timeout",
            "summary": _first_matching_line(combined, ("Dokploy deployment",)),
            "next_action": (
                "Read the deployment record in Dokploy and its log, then run the release "
                "again. A record that ended 'done' does not prove that the service runs the "
                "new release: the checks after the record did not run."
            ),
        }

    # Dokploy auth must be checked BEFORE the generic Vault rule below: a failed
    # Dokploy API call surfaces as "No GitHub provider found" (the provider lookup
    # silently swallows the 401), while unrelated "permission denied"/"vault"
    # strings elsewhere in the output would otherwise mis-route this to
    # vault_permission_denied — exactly the red herring that masked an empty
    # DOKPLOY_API_KEY on the runner.
    lower = combined.lower()
    if (
        "no github provider" in lower
        or "no git provider" in lower
        or ("dokploy" in lower and ("unauthorized" in lower or "401" in lower))
    ):
        return {
            "error_kind": "dokploy_auth_failed",
            "summary": (
                "Dokploy deploy could not resolve a GitHub provider — either an "
                "empty/invalid DOKPLOY_API_KEY or no GitHub provider configured."
            ),
            "next_action": (
                "Check in order: (1) the runner's DOKPLOY_API_KEY is populated — its "
                "Dokploy compose env can be wiped on redeploy; (2) a GitHub provider "
                "exists in Dokploy (github.githubProviders). Fix whichever is missing "
                "and redeploy the runner."
            ),
        }

    if "permission denied" in lower and "vault" in lower:
        return {
            "error_kind": "vault_permission_denied",
            "summary": "Vault rejected the token for the requested path.",
            "next_action": "Check the IaC Runner Vault policy and target env secret path.",
        }

    if "Service Account" in combined or "1Password to Vault sync failed" in combined:
        return {
            "error_kind": "onepassword_auth_failed",
            "summary": _first_matching_line(
                combined, ("Service Account", "1Password to Vault sync failed")
            ),
            "next_action": (
                "OP_SERVICE_ACCOUNT_TOKEN is invalid (e.g. the 1Password service "
                "account was deleted). Recreate the service account, update the "
                "iac-runner's OP_SERVICE_ACCOUNT_TOKEN secret, and redeploy it."
            ),
        }

    if "Timeout after" in combined:
        return {
            "error_kind": "invoke_timeout",
            "summary": _first_matching_line(combined, ("Timeout after",)),
            "next_action": "Inspect the service deploy logs and Dokploy deployment status for the timed-out task.",
        }

    # #810: a TLS/connection blip mid a secrets-supply Vault call (SSL EOF, a reset or
    # aborted connection) -- common/secrets_supply.py's retrying_transport already retried
    # this with #759's backoff before giving up, so an operator does not need to open a
    # container to see "it failed once"; they need to know it's a network blip, not a
    # config problem, and how many times it already retried.
    # The first marker is the retry wrapper's OWN phrase, and it is the reliable one:
    # `_is_transient_transport_error` retries `ConnectionResetError` /
    # `ConnectionAbortedError` on an isinstance check, but Python renders those as
    # "[Errno 104] Connection reset by peer" / "Software caused connection abort" --
    # neither carries "ECONNRESET" or "Connection aborted". Scanning only for the OS's
    # wording therefore missed exactly the errors the layer below had just retried, and
    # they fell through to unknown_invoke_failure, which is what #810 set out to remove.
    # Keying on what `retrying_transport` itself emits does not depend on how any
    # particular platform words an errno. The literal markers stay as a second net for
    # a blip that surfaces without having gone through the wrapper.
    _TRANSIENT_WRAPPER_PHRASE = "transient transport error"
    _TRANSIENT_TRANSPORT_MARKERS = (
        _TRANSIENT_WRAPPER_PHRASE,
        "UNEXPECTED_EOF",
        "ECONNRESET",
        "Connection aborted",
        "Connection reset by peer",
    )
    if any(marker in combined for marker in _TRANSIENT_TRANSPORT_MARKERS):
        retried_match = re.search(r"retried (\d+) time", combined)
        # No count in the text means the failure did not carry one, not that it was
        # retried zero times -- say so in words rather than rendering "(severalx)".
        retried = f"{retried_match.group(1)}x" if retried_match else "several times"
        return {
            "error_kind": "transient_transport",
            "summary": _first_matching_line(
                combined, (*_TRANSIENT_TRANSPORT_MARKERS, "SSL:")
            ),
            "next_action": (
                f"Already retried automatically ({retried}) and still failed -- a "
                "longer-lived network blip (Vault/Cloudflare edge), not a config "
                "problem. Re-run the deploy; escalate only if it keeps recurring."
            ),
        }

    _DOKPLOY_DEPLOYMENT_ERROR_MARKERS = (
        "Dokploy deployment record entered error",
        "deploy rollout entered error",
    )
    if any(marker in combined for marker in _DOKPLOY_DEPLOYMENT_ERROR_MARKERS):
        matched_line = _first_matching_line(combined, _DOKPLOY_DEPLOYMENT_ERROR_MARKERS)
        log_path_match = re.search(r"logPath=([^,)\s]+)", combined)
        log_path = log_path_match.group(1) if log_path_match else "logPath"
        fix_hint = (
            f"Inspect the Dokploy compose build or pull log at {log_path} "
            "on the Dokploy host and retry the deployment if the failure is transient."
        )
        return {
            "error_kind": "dokploy_deployment_error",
            "summary": matched_line,
            "fix_hint": fix_hint,
            "next_action": fix_hint,
        }

    summary = _first_matching_line(
        combined,
        (
            "Traceback",
            "Error:",
            "ERROR:",
            "ValueError:",
            "RuntimeError:",
            "Exception:",
        ),
    )
    return {
        "error_kind": "unknown_invoke_failure",
        "summary": summary or "Invoke task failed without a recognizable diagnostic.",
        "next_action": "Inspect this service stderr tail and the corresponding container/Dokploy logs.",
    }


VERDICT_MARKERS = ("✅", "❌", "⚠️")
MAX_VERDICT_LINES = 12


def verdict_lines(stdout: str, limit: int = MAX_VERDICT_LINES) -> list[str]:
    """The deployer's own verdict lines — what common.console prints as ✅ / ❌ / ⚠️
    (`in service — 2 service(s) running and healthy`, `deployed with hash …`,
    `not in service after deploy: …`). A green sync used to carry none of them
    anywhere: the record said done and the runner said "sync completed", and the
    proofs that ran in between were visible only on failure (#702 review)."""
    lines: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if line.startswith(VERDICT_MARKERS):
            lines.append(line)
    return lines[-limit:]


@dataclass
class ServiceSyncResult:
    service: str
    task: str | None
    success: bool
    skipped: bool = False
    stdout: str = ""
    stderr: str = ""

    @property
    def verdict(self) -> list[str]:
        return verdict_lines(self.stdout)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["stdout"] = _tail_text(self.stdout)
        data["stderr"] = _tail_text(self.stderr)
        data["verdict"] = self.verdict
        if not self.success and not self.skipped:
            data["diagnostic"] = diagnose_failure(self.stderr, self.stdout)
        return data

    def to_public_dict(self) -> dict:
        data = {
            "service": self.service,
            "task": self.task,
            "success": self.success,
            "skipped": self.skipped,
            "verdict": self.verdict,
        }
        if not self.success and not self.skipped:
            data["diagnostic"] = diagnose_failure(self.stderr, self.stdout)
        return data


@dataclass
class SyncResult:
    env: str
    ref: str | None
    requested_services: list[str]
    results: list[ServiceSyncResult] = field(default_factory=list)
    repo_updated: bool = True
    error: str = ""
    ref_env: dict = field(default_factory=dict)

    @property
    def succeeded(self) -> int:
        return sum(
            1 for result in self.results if result.success and not result.skipped
        )

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if not result.success)

    @property
    def skipped(self) -> int:
        return sum(1 for result in self.results if result.skipped)

    @property
    def success(self) -> bool:
        return self.repo_updated and self.failed == 0 and not self.error

    def to_dict(self) -> dict:
        failure_summary = [
            {
                "service": result.service,
                "task": result.task,
                **diagnose_failure(result.stderr, result.stdout),
            }
            for result in self.results
            if not result.success
        ]
        return {
            "success": self.success,
            "env": self.env,
            "ref": self.ref,
            "requested_services": self.requested_services,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "error": self.error,
            "failure_summary": failure_summary,
            "ref_env": self.ref_env,
            "results": [result.to_dict() for result in self.results],
        }

    def to_public_dict(self) -> dict:
        failure_summary = [
            {
                "service": result.service,
                "task": result.task,
                **diagnose_failure(result.stderr, result.stdout),
            }
            for result in self.results
            if not result.success
        ]
        return {
            "success": self.success,
            "env": self.env,
            "ref": self.ref,
            "requested_services": self.requested_services,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "error": self.error,
            "failure_summary": failure_summary,
            "ref_env": {k: v for k, v in self.ref_env.items() if k != "python"},
            "results": [result.to_public_dict() for result in self.results],
        }


@contextmanager
def file_lock(lock_path: Path, description: str):
    """Acquire exclusive file lock to prevent concurrent operations."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(lock_path, "w")
    logger.info(f"Acquiring {description} lock...")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        logger.info(f"{description} lock acquired")
        yield
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()
        logger.info(f"{description} lock released")


GIT_COMMAND_TIMEOUT_SECONDS = 120
GIT_COMMAND_ATTEMPTS = 2


def run_git_command(
    args: list[str],
    repo_path: Path,
    description: str,
    *,
    attempts: int = GIT_COMMAND_ATTEMPTS,
    timeout: int = GIT_COMMAND_TIMEOUT_SECONDS,
) -> bool:
    """Run a git command with proper error handling.

    A network git command can hang when GitHub is unreachable from the VPS (2026-09-07: two
    prod promotes died on `fetch --tags --prune` timing out at 120 s, and the unhandled
    TimeoutExpired took the gunicorn worker down with exit 141 — infra2#629). A timeout is
    retried once, then reported as an ordinary failed git step so the sync ends with a
    diagnostic instead of "Deployment failed before producing a sync result".
    """
    for attempt in range(1, attempts + 1):
        try:
            result = subprocess.run(
                ["git"] + args,
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            if attempt < attempts:
                logger.warning(
                    f"Git {description} timed out after {timeout}s "
                    f"(attempt {attempt}/{attempts}); retrying"
                )
                continue
            logger.error(
                f"Git {description} failed: timed out after {timeout}s on "
                f"{attempts} attempts (git_command_timeout)"
            )
            return False
        if result.returncode != 0:
            logger.error(f"Git {description} failed: {result.stderr}")
            return False
        return True
    return False


def resolve_checkout_ref(repo_path: Path, target_ref: str) -> str | None:
    """Resolve a deploy ref to an immutable commit SHA after fetch."""
    candidates = []
    if EXACT_COMMIT_RE.fullmatch(target_ref):
        candidates.append(target_ref)
    else:
        candidates.extend(
            [
                f"refs/remotes/origin/{target_ref}^{{commit}}",
                f"refs/tags/{target_ref}^{{commit}}",
                f"{target_ref}^{{commit}}",
            ]
        )

    for candidate in candidates:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", candidate],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def _deploy_target(deploy_env: str) -> tuple[Path, Path, Path]:
    """Return ``(repo_path, workspace_lock, deployment_lock)`` for ``deploy_env`` (#2428)."""
    if deploy_env.strip().lower() == "preview":
        return (
            WORKSPACE / f"{REPO_NAME}-preview",
            PREVIEW_WORKSPACE_LOCK_FILE,
            PREVIEW_DEPLOYMENT_LOCK_FILE,
        )
    return (
        WORKSPACE / REPO_NAME,
        WORKSPACE_LOCK_FILE,
        DEPLOYMENT_LOCK_FILE,
    )


def _service_lock_spec(
    lane: str, service: str, fallback_lock: Path
) -> tuple[Path, str]:
    slug = (
        re.sub(r"[^a-zA-Z0-9_.-]+", "__", service.replace("/", "__")).strip("_.")
        or "service"
    )
    return (
        fallback_lock.parent / f"deployment-{lane}-{slug}.lock",
        f"deployment ({lane}:{service})",
    )


def _service_lock_specs(
    deploy_env: str, services: Iterable[str], fallback_lock: Path
) -> list[tuple[Path, str]]:
    """Return deterministic sorted per-service lock specs for non-preview, else fallback."""
    lane = deploy_env.strip().lower() or "staging"
    resolved = sorted({s for s in services if s and s != "__all__"})
    if lane != "preview" and resolved:
        specs: dict[Path, str] = {}
        for service in resolved:
            lock_path, desc = _service_lock_spec(lane, service, fallback_lock)
            specs.setdefault(lock_path, desc)
        return sorted(specs.items(), key=lambda item: str(item[0]))
    return [(fallback_lock, f"deployment ({deploy_env})")]


def _service_lock_path(
    deploy_env: str, services: set[str], fallback_lock: Path
) -> tuple[Path, str]:
    """Return per-service lock for non-preview single-service requests, else fallback lock."""
    lane = deploy_env.strip().lower() or "staging"
    if lane != "preview" and len(services) == 1 and "__all__" not in services:
        return _service_lock_spec(lane, next(iter(services)), fallback_lock)
    return fallback_lock, f"deployment ({deploy_env})"


@contextmanager
def _service_locks(deploy_env: str, services: Iterable[str], fallback_lock: Path):
    """Acquire sorted per-service locks for non-preview runs (no-op for preview)."""
    if deploy_env.strip().lower() == "preview":
        yield
        return
    with ExitStack() as stack:
        for lock_path, desc in _service_lock_specs(deploy_env, services, fallback_lock):
            stack.enter_context(file_lock(lock_path, desc))
        yield


def _is_checkout_clean(repo_path: Path) -> bool:
    """Return True when ``repo_path`` has a clean working tree (no tracked/untracked changes)."""
    try:
        probe = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and not probe.stdout.strip()


def _checkout_matches_exact_ref(repo_path: Path, target_ref: str | None) -> bool:
    """Return True when ``target_ref`` is an exact 40-hex SHA already clean at HEAD."""
    return bool(
        target_ref
        and EXACT_COMMIT_RE.fullmatch(target_ref)
        and repo_path.exists()
        and resolve_checkout_head(repo_path) == target_ref.lower()
        and _is_checkout_clean(repo_path)
    )


def _open_flock(lock_path: Path, mode: int):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")
    try:
        fcntl.flock(handle.fileno(), mode)
    except BaseException:
        handle.close()
        raise
    return handle


def _close_flock(handle) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextmanager
def _checkout_read_lock(
    repo_path: Path,
    workspace_lock: Path,
    target_ref: str | None,
    *,
    update_fn: Callable[[], bool] | None = None,
    update_fn_is_default: bool | None = None,
):
    """Hold a shared checkout lock across reads/subprocesses, updating exclusively when needed.

    Never upgrades ``LOCK_SH`` to ``LOCK_EX`` while holding ``LOCK_SH`` (avoids AB-AB
    deadlocks). Uses a companion ``.checkout.lock`` file so ``update_fn`` can still take
    ``workspace_lock`` via ``file_lock`` without self-deadlock.
    """
    checkout_lock = workspace_lock.with_suffix(".checkout.lock")
    if update_fn is None:

        def _default_update() -> bool:
            return _update_repo_checkout(repo_path, workspace_lock, ref=target_ref)

        update_fn = _default_update
        if update_fn_is_default is None:
            update_fn_is_default = (
                _update_repo_checkout is _DEFAULT_UPDATE_REPO_CHECKOUT
            )
    elif update_fn_is_default is None:
        update_fn_is_default = False

    exact_default = bool(
        update_fn_is_default and target_ref and EXACT_COMMIT_RE.fullmatch(target_ref)
    )

    for _attempt in range(3):
        sh_handle = _open_flock(checkout_lock, fcntl.LOCK_SH)
        try:
            if exact_default and _checkout_matches_exact_ref(repo_path, target_ref):
                yield True
                return
        finally:
            _close_flock(sh_handle)

        ex_handle = _open_flock(checkout_lock, fcntl.LOCK_EX)
        try:
            if exact_default and _checkout_matches_exact_ref(repo_path, target_ref):
                ok = True
            else:
                ok = bool(update_fn())
            if not ok:
                yield False
                return
        finally:
            _close_flock(ex_handle)

        sh_handle = _open_flock(checkout_lock, fcntl.LOCK_SH)
        try:
            if not exact_default or _checkout_matches_exact_ref(repo_path, target_ref):
                yield True
                return
        finally:
            _close_flock(sh_handle)

    logger.error(
        "Checkout did not match exact ref %s under shared lock after 3 attempts; failing closed",
        target_ref,
    )
    yield False


def _update_repo_checkout(
    repo_path: Path, workspace_lock: Path, ref: str | None = None
) -> bool:
    """Clone or update ``repo_path`` under ``workspace_lock`` to ``ref``."""
    target_ref = ref if ref is not None else GIT_BRANCH

    with file_lock(workspace_lock, f"workspace ({repo_path.name})"):
        if _checkout_matches_exact_ref(repo_path, target_ref):
            logger.info(
                "Checkout %s already clean at %s; skipping git update",
                repo_path.name,
                target_ref[:12],
            )
            return True
        if not repo_path.exists():
            logger.info(f"Cloning {GIT_REPO_URL} to {repo_path}")
            result = subprocess.run(
                # Same reason as the fetch below: the runner needs infra2's own tree only.
                [
                    "git",
                    "clone",
                    "--no-recurse-submodules",
                    GIT_REPO_URL,
                    str(repo_path),
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode != 0:
                logger.error(f"Clone failed: {result.stderr}")
                return False

        logger.info(f"Checking out {target_ref}")

        if not run_git_command(["reset", "--hard", "HEAD"], repo_path, "reset"):
            return False

        if not run_git_command(["clean", "-fd"], repo_path, "clean"):
            return False

        skip_fetch = False
        if EXACT_COMMIT_RE.fullmatch(target_ref):
            probe = subprocess.run(
                ["git", "rev-parse", "-q", "--verify", f"{target_ref}^{{commit}}"],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if probe.returncode == 0:
                skip_fetch = True
                logger.info(
                    "Commit %s already present locally; skipping git fetch",
                    target_ref,
                )

        if not skip_fetch and not run_git_command(
            # `--no-recurse-submodules`: this workspace is infra2's OWN tree — every deploy
            # runs `invoke <service>.sync` from it and nothing here reads repos/truealpha or
            # repos/finance_report. Git's on-demand recursion still tries them whenever a
            # fetched commit moves a submodule pointer, and on 2026-09-08 that turned a
            # successful fetch of infra2 main into `Could not access submodule
            # 'repos/finance_report'` -> "Failed to update repo, aborting sync", which
            # blocked truealpha's v0.0.49 staging release with nothing wrong on either side.
            # `--force --prune-tags`: this workspace is a MIRROR of origin, never a place
            # where a local ref means anything. Without them a tag that was ever re-cut
            # wedges the runner permanently — plain `--tags` refuses to move an existing
            # tag and the whole fetch fails, so every later deploy aborts with "Failed to
            # update repo". On 2026-09-09 a v1.1.77 left over from an aborted release
            # (70af582f) blocked v1.1.77's own staging soak (9295e440); the repair fetch
            # also pruned v1.1.15 and v1.1.16, deleted upstream long before.
            [
                "fetch",
                "--no-recurse-submodules",
                "--tags",
                "--force",
                "--prune",
                "--prune-tags",
                "origin",
            ],
            repo_path,
            "fetch",
        ):
            return False

        checkout_ref = resolve_checkout_ref(repo_path, target_ref)
        if not checkout_ref:
            logger.error("Unable to resolve deploy ref to a commit: %s", target_ref)
            return False

        if not run_git_command(
            ["checkout", "--detach", checkout_ref], repo_path, "checkout"
        ):
            return False

        if not run_git_command(
            ["reset", "--hard", checkout_ref], repo_path, "reset to target"
        ):
            return False

        logger.info("Repo checked out to %s (%s)", target_ref, checkout_ref[:12])
        return True


_DEFAULT_UPDATE_REPO_CHECKOUT = _update_repo_checkout


def update_repo(ref: str | None = None) -> bool:
    """Clone or update the repo to a specific ref (branch/tag/commit)."""
    return _update_repo_checkout(WORKSPACE / REPO_NAME, WORKSPACE_LOCK_FILE, ref=ref)


_DEFAULT_UPDATE_REPO = update_repo


def _approle_login(env: dict[str, str], role_id: str, secret_id: str) -> str | None:
    """Exchange AppRole role_id/secret_id for a short-TTL bounded Vault token.

    secret_id is passed on stdin (`secret_id=-`), never argv, so it cannot leak
    via the process table. VAULT_TOKEN is stripped so the login is unauthenticated.
    """
    if not env.get("VAULT_ADDR"):
        logger.error("VAULT_ADDR not set; cannot perform AppRole login")
        return None

    login_env = {key: value for key, value in env.items() if key != "VAULT_TOKEN"}
    try:
        result = subprocess.run(
            [
                "vault",
                "write",
                "-format=json",
                "auth/approle/login",
                f"role_id={role_id}",
                "secret_id=-",
            ],
            input=secret_id,
            capture_output=True,
            text=True,
            env=login_env,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("AppRole login subprocess failed: %s", exc)
        return None

    if result.returncode != 0:
        logger.error("AppRole login failed: %s", result.stderr.strip())
        return None

    try:
        token = json.loads(result.stdout)["auth"]["client_token"]
    except (ValueError, KeyError, TypeError) as exc:
        logger.error("AppRole login returned an unparseable response: %s", exc)
        return None

    logger.info("AppRole login succeeded; bounded deploy token acquired")
    return token


def resolve_vault_token(env: dict[str, str]) -> str | None:
    """Resolve the Vault token for infrastructure sync subprocesses.

    Order:
      1. An explicit VAULT_TOKEN (operator/manual override; tests).
      2. AppRole login with the Dokploy-injected VAULT_ROLE_ID/VAULT_SECRET_ID,
         yielding a short-TTL bounded token (no delete, no root — see
         bootstrap/06.iac_runner/vault-policy.hcl).

    The legacy static VAULT_APP_TOKEN fallback is removed: iac-runner is on
    AppRole (docs/ssot/bootstrap.iac_runner.md §6.4). The credential is never read
    from 1Password — role_id/secret_id come from Dokploy env, not `op read`.
    """
    if token := env.get("VAULT_TOKEN") or env.get("VAULT_ROOT_TOKEN"):
        return token

    role_id = env.get("VAULT_ROLE_ID")
    secret_id = env.get("VAULT_SECRET_ID")
    if role_id and secret_id:
        return _approle_login(env, role_id, secret_id)

    logger.warning(
        "No VAULT_TOKEN and no VAULT_ROLE_ID/VAULT_SECRET_ID for AppRole login"
    )
    return None


def deploy_env_overrides(deploy_env: str) -> dict[str, str]:
    """Build deterministic environment isolation variables for invoke tasks."""
    if not isinstance(deploy_env, str):
        raise ValueError("deploy env must be a string")
    env_name = deploy_env.strip().lower()
    if not env_name:
        raise ValueError("deploy env must not be empty")
    if "-" in env_name or "/" in env_name:
        raise ValueError("deploy env name must not include '-' or '/' (use '_')")
    if env_name in ("prod", "production"):
        env_name = "production"

    env_dns = env_name.replace("_", "-")
    suffix = "" if env_name == "production" else f"-{env_dns}"
    return {
        "DEPLOY_ENV": env_name,
        "ENV_SUFFIX": suffix,
        "ENV_DOMAIN_SUFFIX": suffix,
    }


def resolve_checkout_head(repo_path: Path) -> str | None:
    """Resolve an exact checkout identity without raising on an absent workspace."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except OSError:
        return None
    value = result.stdout.strip().lower() if result.returncode == 0 else ""
    return value if EXACT_COMMIT_RE.fullmatch(value) else None


def safe_invoke_env_summary(env: dict[str, str]) -> str:
    """Summarize child env without logging secret values."""
    keys = [
        "DEPLOY_ENV",
        "ENV_SUFFIX",
        "ENV_DOMAIN_SUFFIX",
        "IAC_DEPLOY_REF",
        "DEPLOY_VERSION_REF",
        "VAULT_TOKEN",
        "VAULT_ROLE_ID",
        "VAULT_SECRET_ID",
        "OP_SERVICE_ACCOUNT_TOKEN",
    ]
    # role_id/secret_id are secret-equivalent (the AppRole login material), so
    # mask them alongside tokens — never print their values.
    secret_suffixes = ("TOKEN", "ROLE_ID", "SECRET_ID")
    parts = []
    for key in keys:
        value = env.get(key)
        if key.endswith(secret_suffixes):
            value = "set" if value else "unset"
        parts.append(f"{key}={value if value is not None else 'unset'}")
    return " ".join(parts)


@dataclass
class RefEnv:
    """The venv that runs the deploy tasks of one checkout, keyed by its uv.lock hash."""

    python: str = ""
    lock_sha256: str = ""
    sdk_version: str = ""
    seconds: float = 0.0
    reused: bool = False
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _prune_ref_envs(keep: Path) -> None:
    """Keep the newest REF_ENV_KEEP venvs (``keep`` included); remove the others."""
    envs = sorted(
        (p for p in REF_ENV_ROOT.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in [p for p in envs if p != keep][REF_ENV_KEEP - 1 :]:
        shutil.rmtree(old, ignore_errors=True)


def prepare_ref_env(repo_path: Path) -> RefEnv:
    """Build (or reuse) the venv of ``repo_path/uv.lock`` and return its interpreter.

    A sync failure returns ``error``: the caller fails the deploy and never falls back to
    the SDK of this image.
    """
    started = time.monotonic()
    env = RefEnv()
    try:
        lock_bytes = (repo_path / "uv.lock").read_bytes()
    except OSError as exc:
        env.error = f"cannot read uv.lock of the checkout: {exc}"
        return env
    env.lock_sha256 = hashlib.sha256(lock_bytes).hexdigest()
    venv = REF_ENV_ROOT / env.lock_sha256[:16]
    python = venv / "bin" / "python"
    marker = venv / REF_ENV_MARKER
    with file_lock(REF_ENV_LOCK_FILE, "ref-venv"):
        if marker.is_file() and python.is_file():
            env.reused = True
        else:
            # A venv without the marker is partial (a timeout or a crash): build it again.
            REF_ENV_ROOT.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(venv, ignore_errors=True)
            uv_env = {
                **os.environ,
                "UV_PROJECT_ENVIRONMENT": str(venv),
                "UV_CACHE_DIR": str(UV_CACHE_DIR),
                "UV_PYTHON_DOWNLOADS": "never",
                "UV_LINK_MODE": "copy",
            }
            try:
                result = subprocess.run(
                    [
                        "uv",
                        "sync",
                        "--locked",
                        "--no-dev",
                        "--no-install-project",
                        "--python",
                        sys.executable,
                    ],
                    cwd=repo_path,
                    capture_output=True,
                    text=True,
                    env=uv_env,
                    timeout=REF_ENV_SYNC_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                env.error = f"uv sync --locked timed out after {REF_ENV_SYNC_TIMEOUT}s"
            except OSError as exc:
                env.error = f"uv sync --locked could not start: {exc}"
            else:
                if result.returncode != 0:
                    env.error = (
                        f"uv sync --locked failed (exit {result.returncode}): "
                        f"{_tail_text(result.stderr.strip(), 1500)}"
                    )
            if env.error:
                env.seconds = round(time.monotonic() - started, 3)
                return env
        try:
            probe = subprocess.run(
                [
                    str(python),
                    "-c",
                    "import importlib.metadata as m; print(m.version('infra2-sdk'))",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            env.error = f"the ref venv interpreter does not run: {exc}"
        else:
            env.sdk_version = probe.stdout.strip()
            if probe.returncode != 0 or not env.sdk_version:
                env.error = (
                    f"the ref venv has no infra2-sdk: {probe.stderr.strip()[-500:]}"
                )
        if not env.error:
            marker.write_text(env.lock_sha256 + "\n", encoding="utf-8")
            os.utime(venv)
            env.python = str(python)
            try:
                _prune_ref_envs(venv)
            except OSError as exc:
                logger.warning("ref venv prune failed: %s", exc)
    env.seconds = round(time.monotonic() - started, 3)
    return env


def _resolve_timeout(raw: Any) -> int:
    """Honor requested timeout up to 3600s so outer budgets are not killed at 900s."""
    if isinstance(raw, bool) or raw is None:
        return DEPLOY_TIMEOUT
    try:
        requested = int(raw)
    except (TypeError, ValueError):
        return DEPLOY_TIMEOUT
    if requested <= 0:
        return DEPLOY_TIMEOUT
    return min(3600, max(DEPLOY_TIMEOUT, requested + 120))


def _run_in_process_group(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run cmd in its own session and SIGKILL the entire process group on timeout."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def run_invoke_task(
    task_name: str,
    repo_path: Path,
    deploy_env: str = "staging",
    deploy_ref: str | None = None,
    version_ref: str | None = None,
    action: str | None = None,
    python: str | None = None,
    deploy_timeout: int | None = None,
) -> dict:
    """Run direct SyncPipeline service sync in the ref venv with timeout and return result.

    ``python`` is the interpreter of the ref venv (``prepare_ref_env``).
    """
    effective_timeout = _resolve_timeout(deploy_timeout)
    logger.info(
        f"Running: SyncPipeline {task_name} (env={deploy_env}, timeout={effective_timeout}s)"
    )

    env_vars = {
        **os.environ,
        **deploy_env_overrides(deploy_env),
    }
    if deploy_ref:
        if not EXACT_COMMIT_RE.fullmatch(deploy_ref):
            raise ValueError("deploy_ref must be an exact 40-character commit SHA")
        env_vars["IAC_DEPLOY_REF"] = deploy_ref.lower()
    if version_ref:
        env_vars["DEPLOY_VERSION_REF"] = version_ref
    if vault_root_token := resolve_vault_token(env_vars):
        # The bounded AppRole token travels as VAULT_TOKEN (common.env, infra2-sdk); the old
        # name is kept for one release so a child at an older iac_ref still finds it.
        env_vars["VAULT_TOKEN"] = vault_root_token
        env_vars["VAULT_ROOT_TOKEN"] = vault_root_token
    repo_root = str(Path(repo_path).resolve())
    existing_pp = env_vars.get("PYTHONPATH", "").strip()
    env_vars["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root
    # The child prints through rich, which wraps at 80 columns when stdout is a pipe;
    # a wrapped verdict line is a fragment. Give it room.
    env_vars.setdefault("COLUMNS", "200")
    logger.info("Sync child env: %s", safe_invoke_env_summary(env_vars))

    try:
        result = _run_in_process_group(
            [
                python or sys.executable,
                "-P",
                "-m",
                SYNC_PIPELINE_MODULE,
                "--service",
                task_name,
            ],
            cwd=repo_path,
            env=env_vars,
            timeout=effective_timeout,
        )
        return {
            "task": task_name,
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    except subprocess.TimeoutExpired:
        logger.error(f"Task {task_name} timed out after {effective_timeout}s")
        return {
            "task": task_name,
            "success": False,
            "stdout": "",
            "stderr": f"Timeout after {effective_timeout}s",
        }


def run_sync_pipeline_spec(
    sync_spec: dict[str, Any],
    repo_path: Path,
    deploy_env: str = "staging",
    deploy_ref: str | None = None,
    *,
    python: str | None = None,
    deploy_timeout: int | None = None,
) -> dict[str, Any]:
    """Execute unified ``common.deploy.sync_pipeline`` for one app/preview spec."""
    mode = str(sync_spec.get("mode") or "").strip().lower()
    if deploy_env == "preview":
        if mode != "preview":
            raise ValueError(
                f"preview runner deploy requires sync_spec.mode='preview', got {mode!r}"
            )
    else:
        if mode != "fixed":
            raise ValueError(
                f"{deploy_env} runner deploy requires sync_spec.mode='fixed', got {mode!r}"
            )
        raw_spec_env = str(sync_spec.get("env") or "").strip().lower()
        canonical_spec_env = "production" if raw_spec_env == "prod" else raw_spec_env
        if canonical_spec_env != deploy_env:
            raise ValueError(
                f"sync_spec.env {raw_spec_env!r} does not match deploy_env {deploy_env!r}"
            )
    env_vars = {
        **os.environ,
        **deploy_env_overrides(deploy_env),
        "IAC_SYNC_EXPECTED_ENV": deploy_env,
        "IAC_SYNC_SPEC": json.dumps(sync_spec, separators=(",", ":")),
    }
    if deploy_ref:
        if not EXACT_COMMIT_RE.fullmatch(deploy_ref):
            raise ValueError("deploy_ref must be an exact 40-character commit SHA")
        env_vars["IAC_DEPLOY_REF"] = deploy_ref.lower()
    if vault_root_token := resolve_vault_token(env_vars):
        env_vars["VAULT_TOKEN"] = vault_root_token
        env_vars["VAULT_ROOT_TOKEN"] = vault_root_token
    repo_root = str(Path(repo_path).resolve())
    existing_pp = env_vars.get("PYTHONPATH", "").strip()
    env_vars["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root
    env_vars.setdefault("COLUMNS", "200")
    effective_timeout = max(
        _resolve_timeout(sync_spec.get("timeout")),
        _resolve_timeout(deploy_timeout),
    )
    try:
        result = _run_in_process_group(
            [
                python or sys.executable,
                "-P",
                "-m",
                "common.deploy.sync_pipeline",
                "--spec-env",
                "IAC_SYNC_SPEC",
            ],
            cwd=repo_path,
            env=env_vars,
            timeout=effective_timeout,
        )
        return {
            "task": f"sync_pipeline:{sync_spec.get('mode', 'fixed')}:{sync_spec.get('action', 'up')}",
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    except subprocess.TimeoutExpired:
        return {
            "task": f"sync_pipeline:{sync_spec.get('mode', 'fixed')}:{sync_spec.get('action', 'up')}",
            "success": False,
            "stdout": "",
            "stderr": f"Timeout after {effective_timeout}s",
        }


def get_changed_services_from_files(
    changed_files: list[str], repo_path: Path | None = None
) -> set[str]:
    """Map changed files to affected services via the deploy dependency graph.

    Affected = a changed file is under the service's own directory OR matches a
    declared extra dependency (docs/ssot/deploy-dependencies.yaml). Deploy
    tooling such as common/ and tools/ fans out to NOTHING — this replaces the old
    `common/ -> __all__` catch-all that redeployed every service on any
    shared-tooling change (the over-fan-out behind the recurring mass redeploys).
    """
    try:
        with _repo_common_context(repo_path):
            from common.deploy.dependencies import match_changed_services

            return match_changed_services(changed_files)
    except Exception as exc:  # checked-out common/ not importable yet
        logger.warning(
            "common.deploy.dependencies unavailable (%s); own-dir-only fan-out", exc
        )
        return _own_dir_services(changed_files)


def _own_dir_services(changed_files: list[str]) -> set[str]:
    """Self-contained own-directory fan-out (no manifest, no catch-all) used as a
    safe fallback when the checked-out common/ is not importable. common/ and tools/
    map to nothing."""
    services: set[str] = set()
    for file_path in changed_files:
        if file_path.strip().lower().endswith(".md"):
            continue
        parts = file_path.split("/")
        if parts[0] == "platform" and len(parts) >= 2 and "." in parts[1]:
            services.add(f"platform/{parts[1].split('.', 1)[1]}")
        elif (
            parts[0]
            in ("finance_report", "truealpha", "todo_v4_15", "todo_v4_16", "todo_v4_17")
            and len(parts) >= 3
        ):
            if "." in parts[2]:
                services.add(f"{parts[0]}/{parts[2].split('.', 1)[1]}")
        elif parts[0] == "bootstrap" and len(parts) >= 2:
            if "." in parts[1]:
                services.add(f"bootstrap/{parts[1].split('.', 1)[1].replace('_', '-')}")
            elif parts[1] == "templates":
                services.add("bootstrap/templates")
    return services


def _log_fanout_decision(
    changed_files: list[str],
    services: set[str],
    repo_path: Path | None = None,
) -> None:
    """Log WHY each service was selected and which changed files fanned out to
    nothing, so a no-op deploy is debuggable (correctly-skipped vs under-deployed).
    """
    try:
        with _repo_common_context(repo_path):
            from common.deploy.dependencies import explain_fanout

            decision = explain_fanout(changed_files)
    except Exception as exc:  # logging is best-effort; never fail the sync
        logger.warning("fan-out explain unavailable (%s)", exc)
        return
    logger.info(
        "Fan-out: %d changed file(s) -> %d service(s): %s",
        len(changed_files),
        len(decision.selected),
        services,
    )
    for service, reason in sorted(decision.selected.items()):
        logger.info("  selected %s: %s", service, reason)
    if decision.dropped:
        # Expected for pure tooling/shared changes; surfaced so an UNEXPECTED
        # drop (a service that should have been baked in) is visible in the log.
        logger.info(
            "  %d changed file(s) fanned out to nothing (tooling/shared): %s",
            len(decision.dropped),
            ", ".join(sorted(decision.dropped)),
        )


def sync_services(
    services: set[str],
    ref: str | None = None,
    deploy_env: str = "staging",
    version_ref: str | None = None,
    action: str | None = None,
    sync_spec: dict[str, Any] | None = None,
    deploy_timeout: int | None = None,
) -> SyncResult:
    """Sync the specified services with strict lock hierarchy."""
    requested_services = sorted(services)
    repo_path, workspace_lock, deployment_lock = _deploy_target(deploy_env)
    is_preview = deploy_env.strip().lower() == "preview"
    outer_lock = (
        file_lock(deployment_lock, f"deployment ({deploy_env})")
        if is_preview
        else nullcontext()
    )
    with outer_lock:
        logger.info(
            f"Starting sync for services: {services} (env={deploy_env}, ref={ref})"
        )

        current_head = resolve_checkout_head(repo_path) if repo_path.exists() else None

        use_checkout_helper = is_preview and update_repo is _DEFAULT_UPDATE_REPO

        def _do_update() -> bool:
            if use_checkout_helper:
                return _update_repo_checkout(repo_path, workspace_lock, ref=ref)
            return update_repo(ref=ref)

        update_fn_is_default = (
            _update_repo_checkout is _DEFAULT_UPDATE_REPO_CHECKOUT
            if use_checkout_helper
            else (
                not is_preview
                and update_repo is _DEFAULT_UPDATE_REPO
                and _update_repo_checkout is _DEFAULT_UPDATE_REPO_CHECKOUT
            )
        )

        with _checkout_read_lock(
            repo_path,
            workspace_lock,
            ref,
            update_fn=_do_update,
            update_fn_is_default=update_fn_is_default,
        ) as updated:
            if not updated:
                logger.error("Failed to update repo, aborting sync")
                return SyncResult(
                    env=deploy_env,
                    ref=ref,
                    requested_services=requested_services,
                    repo_updated=False,
                    error="Failed to update repo",
                )

            resolved_head = resolve_checkout_head(repo_path)
            if ref and EXACT_COMMIT_RE.fullmatch(ref):
                if resolved_head != ref.lower():
                    logger.error(
                        "Checked-out HEAD does not match requested ref: expected=%s actual=%s",
                        ref.lower(),
                        resolved_head or "unavailable",
                    )
                    return SyncResult(
                        env=deploy_env,
                        ref=ref,
                        requested_services=requested_services,
                        repo_updated=False,
                        error="Checked-out HEAD does not match requested exact ref",
                    )

            repo_token = _ACTIVE_REPO_PATH.set(repo_path)
            try:
                if "__all__" in services:
                    services = set(_all_services())
                    logger.info("Syncing all services due to common/ change")
                elif not services:
                    # If services set is empty, determine changes dynamically via git diff
                    if current_head and resolved_head and current_head != resolved_head:
                        res_diff = subprocess.run(
                            [
                                "git",
                                "diff",
                                "--name-only",
                                current_head,
                                resolved_head,
                            ],
                            cwd=repo_path,
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        if res_diff.returncode == 0:
                            changed_files = res_diff.stdout.splitlines()
                            services = get_changed_services_from_files(changed_files)
                            _log_fanout_decision(changed_files, services)
                            if "__all__" in services:
                                services = set(_all_services())

                    if not services:
                        # If still empty (fresh clone or no detected changes), fallback to all
                        services = set(_all_services())
                        logger.info(
                            "No changes detected or fresh clone; syncing all services"
                        )

                ref_env = prepare_ref_env(repo_path)
                if ref_env.error:
                    logger.error(
                        "Ref venv failed; no deploy task runs: %s", ref_env.error
                    )
                    return SyncResult(
                        env=deploy_env,
                        ref=ref,
                        requested_services=requested_services,
                        error=f"ref venv (uv sync --locked) failed: {ref_env.error}",
                        ref_env=ref_env.to_dict(),
                    )
                logger.info(
                    "Ref venv: infra2-sdk %s, lock %s, %s in %.1fs",
                    ref_env.sdk_version,
                    ref_env.lock_sha256[:12],
                    "reused" if ref_env.reused else "synced",
                    ref_env.seconds,
                )

                if sync_spec is not None and action in ("up", "down"):
                    target_service = str(
                        sync_spec.get("service") or next(iter(services), "")
                    )
                    spec_kwargs: dict[str, Any] = {"python": ref_env.python}
                    if deploy_timeout is not None:
                        spec_kwargs["deploy_timeout"] = deploy_timeout
                    with _service_locks(
                        deploy_env,
                        [target_service] if target_service else (),
                        deployment_lock,
                    ):
                        with _SERVICE_CONCURRENCY:
                            spec_res = run_sync_pipeline_spec(
                                sync_spec,
                                repo_path,
                                deploy_env,
                                resolved_head,
                                **spec_kwargs,
                            )
                    results = [
                        ServiceSyncResult(
                            service=target_service,
                            task=str(spec_res["task"]),
                            success=bool(spec_res["success"]),
                            stdout=str(spec_res.get("stdout", "")),
                            stderr=str(spec_res.get("stderr", "")),
                        )
                    ]
                    return SyncResult(
                        env=deploy_env,
                        ref=ref,
                        requested_services=requested_services,
                        results=results,
                        ref_env=ref_env.to_dict(),
                    )

                results: list[ServiceSyncResult] = []
                task_map = (
                    _service_task_map()
                )  # discovered once; reused for every service below
                ordered_services = sorted(services)

                def _invoke_for_service(
                    service_name: str, task_name: str
                ) -> dict[str, object]:
                    extra: dict[str, Any] = {"python": ref_env.python}
                    if version_ref:
                        extra["version_ref"] = version_ref
                    if action and action != "sync":
                        extra["action"] = action
                    if deploy_timeout is not None:
                        extra["deploy_timeout"] = deploy_timeout
                    with _SERVICE_CONCURRENCY:
                        if resolved_head:
                            return run_invoke_task(
                                task_name, repo_path, deploy_env, resolved_head, **extra
                            )
                        return run_invoke_task(
                            task_name, repo_path, deploy_env, **extra
                        )

                with _service_locks(deploy_env, ordered_services, deployment_lock):
                    for wave_services in partition_sync_waves(ordered_services):
                        futures_by_service: dict[str, concurrent.futures.Future] = {}
                        max_workers = min(4, max(1, len(wave_services)))
                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=max_workers
                        ) as executor:
                            for service in wave_services:
                                task_name = task_map.get(service)
                                if task_name is not None:
                                    futures_by_service[service] = executor.submit(
                                        _invoke_for_service, service, task_name
                                    )

                            for service in wave_services:
                                task_name = task_map.get(service)

                                if task_name is None:
                                    logger.info(
                                        f"Skipping {service} (no sync task configured)"
                                    )
                                    results.append(
                                        ServiceSyncResult(
                                            service=service,
                                            task=None,
                                            success=True,
                                            skipped=True,
                                        )
                                    )
                                    continue

                                result = futures_by_service[service].result()
                                service_result = ServiceSyncResult(
                                    service=service,
                                    task=task_name,
                                    success=bool(result["success"]),
                                    stdout=str(result.get("stdout", "")),
                                    stderr=str(result.get("stderr", "")),
                                )
                                results.append(service_result)

                                if service_result.success:
                                    logger.info(f"✅ {service}: sync completed")
                                    for line in service_result.verdict:
                                        logger.info(f"   {service}: {line}")
                                else:
                                    logger.error(f"❌ {service}: sync failed")
                                    diagnostic = diagnose_failure(
                                        service_result.stderr, service_result.stdout
                                    )
                                    logger.error(
                                        "Diagnostic: service=%s task=%s kind=%s summary=%s next=%s",
                                        service,
                                        task_name,
                                        diagnostic["error_kind"],
                                        diagnostic["summary"],
                                        diagnostic["next_action"],
                                    )
                                    logger.error(_tail_text(service_result.stderr))

                sync_result = SyncResult(
                    env=deploy_env,
                    ref=ref,
                    requested_services=requested_services,
                    results=results,
                    ref_env=ref_env.to_dict(),
                )
                logger.info(
                    "Sync complete: "
                    f"{sync_result.succeeded} succeeded, "
                    f"{sync_result.failed} failed, "
                    f"{sync_result.skipped} skipped"
                )
                for failure in sync_result.to_dict()["failure_summary"]:
                    logger.error(
                        "Failure summary: service=%s task=%s kind=%s summary=%s next=%s",
                        failure["service"],
                        failure["task"],
                        failure["error_kind"],
                        failure["summary"],
                        failure["next_action"],
                    )
                return sync_result
            finally:
                _ACTIVE_REPO_PATH.reset(repo_token)


def sync_services_by_version(
    env: str,
    ref: str,
    triggered_by: str,
    services: list[str] | None = None,
    version_ref: str | None = None,
    action: str | None = None,
    sync_spec: dict[str, Any] | None = None,
    deploy_timeout: int | None = None,
) -> SyncResult:
    """Deploy targeted services to a specific environment using a git ref."""
    logger.info("=== Deployment Started ===")
    logger.info(f"Environment: {env}")
    logger.info(f"Ref: {ref}")
    logger.info(f"Triggered by: {triggered_by}")
    if services:
        logger.info(f"Targeted Services: {services}")

    if action and action != "sync":
        logger.info(f"Action: {action}")
    target_services = set(services) if services else set()
    extra: dict[str, Any] = {"version_ref": version_ref} if version_ref else {}
    if action and action != "sync":
        extra["action"] = action
    if sync_spec is not None:
        extra["sync_spec"] = sync_spec
    if deploy_timeout is not None:
        extra["deploy_timeout"] = deploy_timeout
    result = sync_services(target_services, ref=ref, deploy_env=env, **extra)

    logger.info(
        "=== Deployment Complete: "
        f"{'success' if result.success else 'failed'} "
        f"({result.succeeded} succeeded, {result.failed} failed) ==="
    )
    return result


if __name__ == "__main__":
    if len(sys.argv) > 1:
        services = set(sys.argv[1:])
    else:
        services = {"__all__"}

    sync_services(services)
