"""Dokploy API integration adapter for service deployment.

Part of common.deploy domain decomposition (#955, #1009).
This module communicates with Dokploy API endpoints and tracks deployment records.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import logging
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from common.deploy.env_util import _parse_env_text
from common.deploy.rollout import (
    TERMINAL_SUCCESS_STATUSES,
    RolloutError,
    wait_for_deployment,
)
from common.deploy.step_timing import timed_step

logger = logging.getLogger(__name__)

_CLOCK_SKEW_TOLERANCE_SECONDS = 5
_DOKPLOY_LOG_PREFIXES = ("/etc/dokploy/logs/", "/var/lib/dokploy/")
_SAFE_REMOTE_LOG_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_DEFAULT_RUNTIME_SSH_KEY_PATH = Path("/root/.ssh_runtime/id_ed25519")


def _ssh_args_for_log_tail(
    host: str,
    *,
    runtime_key_path: Path = _DEFAULT_RUNTIME_SSH_KEY_PATH,
) -> list[str]:
    """Build SSH arguments to read a Dokploy log tail from the host."""
    args = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    key_path = os.environ.get("INFRA2_WATCHDOG_SSH_KEY_PATH", "").strip()
    try:
        has_runtime_key = runtime_key_path.is_file()
    except OSError:
        has_runtime_key = False
    if not key_path and has_runtime_key:
        key_path = str(runtime_key_path)
    if key_path:
        args += ["-i", key_path]
    port = os.environ.get("INFRA2_WATCHDOG_SSH_PORT", "").strip()
    if port:
        args += ["-p", port]
    user = os.environ.get("INFRA2_WATCHDOG_SSH_USER", "").strip() or "root"
    return [*args, f"{user}@{host}"]


def read_deployment_log_tail(
    deployment: Mapping[str, Any] | None,
    *,
    max_lines: int = 30,
    max_chars: int = 2000,
    allowed_prefixes: tuple[str, ...] = _DOKPLOY_LOG_PREFIXES,
) -> str:
    """Read the last lines of a Dokploy deployment log file.

    Returns an empty string on missing, unsafe, or unreadable paths.
    """
    try:
        if max_lines <= 0 or max_chars <= 0:
            return ""
        log_path = str((deployment or {}).get("logPath") or "").strip()
        if not log_path or ".." in log_path:
            return ""
        if not log_path.startswith(allowed_prefixes):
            return ""
        path_obj = Path(log_path)
        if ".." in path_obj.parts:
            return ""
        if path_obj.is_file():
            lines = path_obj.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = "\n".join(lines[-max_lines:]).strip()
            return tail[-max_chars:] if len(tail) > max_chars else tail

        if not _SAFE_REMOTE_LOG_PATH_RE.fullmatch(log_path):
            return ""
        host = (
            os.environ.get("INFRA2_WATCHDOG_SSH_HOST", "").strip()
            or os.environ.get("VPS_HOST", "").strip()
        )
        if not host:
            return ""
        cmd = f"tail -n {int(max_lines)} -- {shlex.quote(log_path)}"
        res = subprocess.run(
            [*_ssh_args_for_log_tail(host), cmd],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return ""
        tail = "\n".join((res.stdout or "").splitlines()[-max_lines:]).strip()
        return tail[-max_chars:] if len(tail) > max_chars else tail
    except Exception:  # noqa: BLE001
        return ""


def format_deployment_error_details(
    deployment: Mapping[str, Any] | None,
    *,
    log_tail: str = "",
) -> str:
    """Format deployment identifier, log path, error message, and log tail."""
    dep = deployment or {}
    dep_id = str(dep.get("deploymentId") or dep.get("id") or "").strip()
    log_path = str(dep.get("logPath") or "").strip()
    error_msg = str(dep.get("errorMessage") or "").strip()
    parts: list[str] = []
    if dep_id:
        parts.append(f"deploymentId={dep_id}")
    if error_msg:
        parts.append(f"errorMessage={error_msg}")
    if log_path:
        parts.append(f"logPath={log_path}")
    if log_tail:
        compact_tail = " | ".join(
            line.strip() for line in log_tail.splitlines() if line.strip()
        )
        if compact_tail:
            parts.append(f"log_tail={compact_tail}")
    if not parts:
        return ""
    return " (" + ", ".join(parts) + ")"


def deployment_ids(deployments: list[dict]) -> set[str]:
    """Extract deployment identifiers from a list of deployment records."""
    return {
        str(deployment.get("deploymentId") or deployment.get("id") or "")
        for deployment in deployments
        if deployment.get("deploymentId") or deployment.get("id")
    }


def get_compose_deployments(client: Any, compose_id: str) -> list[dict]:
    """Retrieve compose deployment records from Dokploy client."""
    get_fn = getattr(client, "get_compose_deployments", None)
    deployments: Any = None
    if callable(get_fn):
        try:
            deployments = get_fn(compose_id)
        except Exception:  # noqa: BLE001
            deployments = None
    if deployments is None:
        try:
            comp = client.get_compose(compose_id)
            deployments = comp.get("deployments") if isinstance(comp, dict) else None
        except Exception:  # noqa: BLE001
            deployments = None
    return (
        [d for d in deployments if isinstance(d, dict)]
        if isinstance(deployments, list)
        else []
    )


def started_before_trigger(
    deployment: dict,
    floor_epoch: float,
    *,
    start_epoch_fn: Callable[[dict], float | None] | None = None,
    clock_skew_tolerance: int = _CLOCK_SKEW_TOLERANCE_SECONDS,
) -> bool:
    """Return true if deployment started before the trigger floor timestamp."""
    if start_epoch_fn is None:
        return False
    started = start_epoch_fn(deployment)
    if started is None:
        return False
    return started < floor_epoch - clock_skew_tolerance


# A record that Dokploy creates late is not a stuck record: openpanel started minutes after
# its request, ran 190 s, and failed a 420 s wait (v3.2.72). During the first wait of a
# deploy this holds a hard end of 1.5 timeouts, and a late record gets its window inside it.
# With the 420 s default the end is 630 s, which leaves 270 s of the 900 s task limit for the
# in-service proof. The retry and a wait outside a deploy keep one window.
_RECORD_WAIT_END: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "dokploy_record_wait_end", default=None
)
_DEFAULT_DOKPLOY_LOCK_PATH = "/tmp/infra2-dokploy-deploy.lock"
_UNSET = object()


@contextlib.contextmanager
def _dokploy_deploy_lock(lock_path: Path | str | None = _UNSET) -> Iterator[None]:
    """Serialize Dokploy compose submissions across processes on the runner container."""
    raw = (
        os.environ.get("INFRA2_DOKPLOY_DEPLOY_LOCK", _DEFAULT_DOKPLOY_LOCK_PATH)
        if lock_path is _UNSET
        else lock_path
    )
    resolved = str(raw or "").strip()
    if not resolved:
        yield
        return
    path = Path(resolved)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _active_dokploy_running_deployments(
    client: Any, exclude_compose_id: str
) -> list[tuple[str, str]]:
    """Return [(compose_label, deployment_id)] for other composes currently running in Dokploy."""
    list_projects_fn = getattr(client, "list_projects", None)
    if not callable(list_projects_fn):
        return []
    try:
        projects = list_projects_fn() or []
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(projects, list):
        return []
    busy: list[tuple[str, str]] = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        for env in project.get("environments") or []:
            if not isinstance(env, dict):
                continue
            for compose in env.get("compose") or []:
                if not isinstance(compose, dict):
                    continue
                cid = str(compose.get("composeId") or "")
                if not cid or cid == exclude_compose_id:
                    continue
                deployments = compose.get("deployments")
                if not isinstance(deployments, list):
                    deployments = get_compose_deployments(client, cid)
                for dep in deployments:
                    if not isinstance(dep, dict):
                        continue
                    if str(dep.get("status") or "").strip().lower() == "running":
                        dep_id = str(dep.get("deploymentId") or dep.get("id") or "")
                        label = str(
                            compose.get("name") or compose.get("appName") or cid
                        )
                        busy.append((label, dep_id))
                        break
    return busy


def wait_for_new_deployment_record(
    client: Any,
    compose_id: str,
    previous_ids: set[str],
    timeout_seconds: int,
    interval_seconds: int,
    *,
    min_started_at: float | None = None,
    start_epoch_fn: Callable[[dict], float | None] | None = None,
    terminal_success_statuses: frozenset[str] = TERMINAL_SUCCESS_STATUSES,
    sleep_fn: Callable[[float], None] | None = None,
    time_fn: Callable[[], float] | None = None,
) -> bool:
    """Wait for new deployment record to finish with a terminal status.

    Returns true on success. Returns false when no record appears before deadline.
    Raises RuntimeError on error status or timeout with in-progress record.
    """
    if sleep_fn is None:
        sleep_fn = time.sleep
    if time_fn is None:
        time_fn = time.monotonic
    filter_fn = (
        (
            lambda d: started_before_trigger(
                d, min_started_at, start_epoch_fn=start_epoch_fn
            )
        )
        if min_started_at is not None
        else None
    )
    try:
        result = wait_for_deployment(
            lambda: get_compose_deployments(client, compose_id),
            previous_ids,
            timeout_seconds=timeout_seconds,
            interval_seconds=max(1, interval_seconds),
            require_terminal=True,
            terminal_success_statuses=terminal_success_statuses,
            raise_on_error=True,
            raise_on_timeout=False,
            is_filtered_fn=filter_fn,
            latest_deadline=_RECORD_WAIT_END.get(),
            _sleep=sleep_fn,
            _now=time_fn,
        )
    except RolloutError as exc:
        dep = getattr(exc, "deployment", None) or {}
        log_tail = read_deployment_log_tail(dep)
        suffix = format_deployment_error_details(dep, log_tail=log_tail)
        raise RuntimeError(f"Dokploy deployment record entered error{suffix}") from exc

    if result.status == "done":
        return True

    if result.status == "timeout":
        if result.deployment:
            dep_id = str(
                result.deployment.get("deploymentId")
                or result.deployment.get("id")
                or ""
            )
            dep_status = str(result.deployment.get("status") or "unknown")
            raise RuntimeError(
                f"Dokploy deployment {dep_id} is still "
                f"'{dep_status}' after {timeout_seconds}s; not re-triggering. "
                "Raise DOKPLOY_DEPLOYMENT_RECORD_TIMEOUT_SECONDS if this Dokploy "
                "is slow (#629)."
            )
        return False

    return False


def deploy_compose_with_record_check(
    client: Any,
    compose_id: str,
    *,
    timeout_seconds: int = 180,
    interval_seconds: int = 2,
    wait_fn: Callable[..., bool] | None = None,
    start_epoch_fn: Callable[[dict], float | None] | None = None,
    log_warning: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    time_fn: Callable[[], float] | None = None,
    lock_path: Path | str | None = _UNSET,
) -> None:
    """Trigger deploy and verify Dokploy creates a deployment record.

    Serializes submissions per runner container and avoids enqueueing duplicate
    `redeploy_compose` requests when Dokploy's 1-way queue is busy with another compose.
    """
    if sleep_fn is None:
        sleep_fn = time.sleep
    if time_fn is None:
        time_fn = time.monotonic
    warn = log_warning or logger.warning
    waiter = wait_fn or (
        lambda c, cid, prev, to, iv, min_s: wait_for_new_deployment_record(
            c,
            cid,
            prev,
            to,
            iv,
            min_started_at=min_s,
            start_epoch_fn=start_epoch_fn,
            sleep_fn=sleep_fn,
            time_fn=time_fn,
        )
    )

    def _wait(before_ids: set[str], trigger_epoch: float) -> bool:
        with timed_step("deploy.record_wait"):
            return waiter(
                client,
                compose_id,
                before_ids,
                timeout_seconds,
                interval_seconds,
                trigger_epoch,
            )

    with _dokploy_deploy_lock(lock_path):
        started = time_fn()
        before_ids = deployment_ids(get_compose_deployments(client, compose_id))
        trigger_epoch = time.time()
        client.deploy_compose(compose_id)
        try:
            # Only this first wait can give a late record more time (see _RECORD_WAIT_END).
            token = _RECORD_WAIT_END.set(started + 1.5 * max(0, timeout_seconds))
            try:
                if _wait(before_ids, trigger_epoch):
                    return
            finally:
                _RECORD_WAIT_END.reset(token)

            busy = _active_dokploy_running_deployments(client, compose_id)
            if busy:
                busy_desc = ", ".join(
                    f"{name}:{dep_id}" if dep_id else name for name, dep_id in busy[:3]
                )
                warn(
                    "Dokploy deploy did not produce a new deployment record while queue "
                    f"is busy ({busy_desc}); waiting for queued deploy without redeploying"
                )
                if _wait(before_ids, trigger_epoch):
                    return
                raise RuntimeError(
                    "Dokploy deploy did not produce a new deployment record while "
                    f"queue was busy ({busy_desc}); runtime may still be running stale code"
                )

            warn(
                "Dokploy deploy did not produce a new deployment record; retrying with compose.redeploy"
            )
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, RolloutError) and not str(exc).startswith(
                "Dokploy deployment record entered error"
            ):
                raise
            if time_fn() - started > timeout_seconds:
                # The error of a late record: one window earlier the deploy failed here too,
                # and a retry would leave less than a window before the task limit.
                raise
            warn(f"Dokploy deploy failed ({exc}); retrying once with compose.redeploy")
            sleep_fn(max(1, interval_seconds))

        before_ids = deployment_ids(get_compose_deployments(client, compose_id))
        trigger_epoch = time.time()
        client.redeploy_compose(compose_id)
        if _wait(before_ids, trigger_epoch):
            return

        raise RuntimeError(
            "Dokploy deploy/redeploy did not produce a new deployment record; "
            "runtime may still be running stale code"
        )


def prune_stale_dokploy_domains(
    client: Any,
    compose_id: str,
    *,
    log_info: Callable[[str], None] | None = None,
    log_warning: Callable[[str], None] | None = None,
) -> None:
    """Delete Dokploy-attached domains that reference non-existent services."""
    if not hasattr(client, "delete_domain"):
        return
    info_log = log_info or logger.info
    warn_log = log_warning or logger.warning
    domains: list[dict] = []
    if hasattr(client, "_request"):
        try:
            res = client._request("GET", f"domain.byComposeId?composeId={compose_id}")
            if isinstance(res, list):
                domains = [d for d in res if isinstance(d, dict)]
        except Exception:  # noqa: BLE001
            domains = []
    if not domains and hasattr(client, "get_compose"):
        try:
            comp = client.get_compose(compose_id)
            if isinstance(comp, dict):
                raw = comp.get("domains")
                if isinstance(raw, list):
                    domains = [d for d in raw if isinstance(d, dict)]
        except Exception:  # noqa: BLE001
            domains = []
    for d in domains:
        d_id = d.get("domainId")
        if d_id:
            try:
                info_log(
                    f"Pruning stale Dokploy domain attachment: {d.get('host')} "
                    f"(serviceName={d.get('serviceName')})"
                )
                client.delete_domain(d_id)
            except Exception as err:  # noqa: BLE001
                warn_log(
                    f"Failed to delete stale Dokploy domain {d.get('host')}: {err}"
                )


def find_remote_compose(
    client: Any,
    service: str,
    project_name: str,
    env_name: str = "production",
) -> dict | None:
    """Find Dokploy compose record by current service name."""
    return client.find_compose_by_name(service, project_name, env_name=env_name)


def upsert_github_compose(
    client: Any,
    *,
    service_name: str,
    project_name: str,
    env_id: str,
    github_id: str,
    repository: str,
    owner: str,
    branch: str,
    compose_path: str,
    effective_env: str,
    existing: dict | None,
    raw_env_str: str,
    log_info: Callable[[str], None] | None = None,
) -> str:
    """Create or update a Dokploy GitHub compose service and return compose_id."""
    info_log = log_info or logger.info
    if existing:
        compose_id = existing["composeId"]
        info_log("Updating existing compose service")
        client.update_compose(
            compose_id,
            source_type="github",
            githubId=github_id,
            repository=repository,
            owner=owner,
            branch=branch,
            composePath=compose_path,
            env=effective_env,
            autoDeploy=False,
        )
    else:
        info_log("Creating new compose service with GitHub provider")
        result = client.create_compose(
            environment_id=env_id,
            name=service_name,
            app_name=f"{project_name}-{service_name}",
            source_type="github",
            githubId=github_id,
            repository=repository,
            owner=owner,
            branch=branch,
            composePath=compose_path,
            env=effective_env,
            autoDeploy=False,
        )
        compose_id = result["composeId"]
        client.update_compose(
            compose_id,
            source_type="github",
            githubId=github_id,
            repository=repository,
            owner=owner,
            branch=branch,
            composePath=compose_path,
            env=raw_env_str,
            autoDeploy=False,
        )
    return compose_id


#: The compose path of a raw Dokploy record: the file Dokploy writes the raw text to.
RAW_COMPOSE_PATH = "./docker-compose.yml"


#: The record fields that ``upsert_github_compose`` and ``upsert_raw_compose`` write,
#: as ``compose.update`` keyword arguments by Dokploy field name.
_SOURCE_FIELD_ARGS = {
    "sourceType": "source_type",
    "composeFile": "compose_file",
    "composePath": "composePath",
    "githubId": "githubId",
    "repository": "repository",
    "owner": "owner",
    "branch": "branch",
    "env": "env",
}


def source_snapshot(record: dict) -> dict[str, Any]:
    """The ``compose.update`` arguments that put ``record``'s source back.

    A failed deploy restores this snapshot. An upsert can change the source type,
    the compose text and the compose path, not only the env (infra2#1822).
    """
    snapshot: dict[str, Any] = {
        arg: record[field]
        for field, arg in _SOURCE_FIELD_ARGS.items()
        if record.get(field) is not None
    }
    snapshot["autoDeploy"] = False
    return snapshot


def raw_source_fields(compose_file: str) -> dict[str, Any]:
    """The ``compose.update`` fields that make a record run ``compose_file`` (raw source).

    One definition for every raw upload: ``upsert_raw_compose`` and the preview slot.
    """
    # composePath must point at the raw file: Dokploy writes the raw compose to
    # code/docker-compose.yml but writes .env to dirname(composePath)/.env with no mkdir,
    # after it wipes code/. A record switched from github keeps e.g.
    # "platform/02.redis/compose.yaml", so .env was never written and the stack ran with no
    # ENV/ENV_SUFFIX (staging v3.1.142, #1889). Dokploy source: builders/compose.ts
    # getCreateEnvFileCommand; db/schema/compose.ts default "./docker-compose.yml".
    return {
        "compose_file": compose_file,
        "source_type": "raw",
        "autoDeploy": False,
        "composePath": RAW_COMPOSE_PATH,
    }


def upsert_raw_compose(
    client: Any,
    *,
    service_name: str,
    project_name: str,
    env_id: str,
    compose_file: str,
    effective_env: str,
    existing: dict | None,
    raw_env_str: str,
    log_info: Callable[[str], None] | None = None,
    app_name: str | None = None,
) -> str:
    """Create or update a Dokploy compose service with ``sourceType="raw"``.

    ``compose_file`` is the compiled compose text (infra2#1822). Dokploy stores it as
    ``composeFile`` and runs it with no checkout. The env follows the same order as
    :func:`upsert_github_compose`: ``compose.create`` does not reliably store ``env``
    or ``composeFile``, so a follow-up ``compose.update`` sets both again.
    ``app_name`` defaults to ``<project_name>-<service_name>``.
    """
    info_log = log_info or logger.info
    fields = raw_source_fields(compose_file)
    if existing:
        compose_id = existing["composeId"]
        info_log("Updating existing compose service (raw source)")
        client.update_compose(compose_id, env=effective_env, **fields)
        return compose_id
    info_log("Creating new compose service with raw source")
    result = client.create_compose(
        environment_id=env_id,
        name=service_name,
        app_name=app_name or f"{project_name}-{service_name}",
        env=effective_env,
        **fields,
    )
    compose_id = result["composeId"]
    client.update_compose(compose_id, env=raw_env_str, **fields)
    return compose_id


def parse_remote_config_identity(existing: dict | None) -> dict[str, str | None]:
    """Parse configuration identity from Dokploy compose env string."""
    if not existing:
        return {
            "runtime_hash": None,
            "source_hash": None,
            "deploy_ref": None,
            "identity_schema": None,
            "managed_by": None,
            "service_id": None,
            "environment": None,
        }
    values = {
        key: value.strip()
        for key, value in _parse_env_text(existing.get("env", "")).items()
    }
    return {
        "runtime_hash": values.get("CONFIGURATION_SHA256"),
        "source_hash": values.get("IAC_SOURCE_CONFIG_HASH"),
        "deploy_ref": values.get("IAC_DEPLOY_REF"),
        "identity_schema": values.get("INFRA_IDENTITY_SCHEMA"),
        "managed_by": values.get("INFRA_MANAGED_BY"),
        "service_id": values.get("INFRA_SERVICE_ID"),
        "environment": values.get("INFRA_ENVIRONMENT"),
    }


def await_effective_config_hash(
    read_hash_fn: Callable[[], str | None],
    expected_hash: str,
    timeout_seconds: int,
    interval_seconds: int,
    *,
    _sleep=None,
    _now=None,
) -> str | None:
    """Poll Dokploy effective CONFIGURATION_SHA256 until it matches expected hash.

    ``_sleep`` and ``_now`` default to ``time.sleep`` and ``time.monotonic`` at call time.
    A default bound at import time ignores a clock that a test puts on the ``time``
    module, and the poll then waits the full timeout in real time (#1453).
    """
    if _sleep is None:
        _sleep = time.sleep
    if _now is None:
        _now = time.monotonic
    deadline = _now() + max(0, timeout_seconds)
    interval = max(1, interval_seconds)
    last_value: str | None = None
    last_error: Exception | None = None
    while True:
        try:
            last_value = read_hash_fn()
            last_error = None
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if last_value == expected_hash:
            return last_value
        if _now() >= deadline:
            if last_value is None and last_error is not None:
                raise last_error
            return last_value
        _sleep(interval)


def ensure_compose_domains(
    client: Any,
    compose_id: str,
    *,
    env: dict[str, str],
    subdomain: str | None = None,
    service_port: int | str | None = None,
    service_name: str | None = None,
    service_domain_fn: Callable[[str, dict[str, str]], str | None] | None = None,
    log_info: Callable[[str], None] | None = None,
    log_warning: Callable[[str], None] | None = None,
    log_success: Callable[[str], None] | None = None,
) -> dict:
    """Configure Dokploy routing domains for a compose service."""
    info_log = log_info or logger.info
    warn_log = log_warning or logger.warning
    ok_log = log_success or logger.info

    if subdomain and service_port:
        domain_host = (
            service_domain_fn(subdomain, env)
            if service_domain_fn
            else (
                f"{subdomain}.{env.get('INTERNAL_DOMAIN')}"
                if env.get("INTERNAL_DOMAIN")
                else None
            )
        )
        if not domain_host:
            warn_log("Domain configuration skipped: INTERNAL_DOMAIN missing")
            return {"created": 0, "skipped": 0, "conflicts": [], "errors": []}
        info_log(f"Ensuring domain: {domain_host}")
        desired_domains = [{"host": domain_host, "port": service_port, "https": True}]
        result = client.ensure_domains(
            compose_id=compose_id,
            desired_domains=desired_domains,
            service_name=service_name,
        )
        if result.get("created", 0) > 0:
            ok_log(f"Domain configured: https://{domain_host}")
        elif result.get("skipped", 0) > 0:
            info_log(f"Domain already configured: {domain_host}")
        if result.get("conflicts"):
            for c in result["conflicts"]:
                warn_log(
                    f"Domain conflict: {c['host']} exists with port {c['existing_port']}, need {c['desired_port']}"
                )
        return result

    return {"created": 0, "skipped": 0, "conflicts": [], "errors": []}
