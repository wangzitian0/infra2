"""Declarative synchronization pipeline for service deployment.

Part of common.deploy domain decomposition (#955, #1009).
Deconstructs procedural deployment synchronization into discrete verifiable steps.
"""

from __future__ import annotations

import argparse
import contextvars
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from common.core.service_identity import ServiceIdentity
from common.deploy.contract import worker_telemetry_env
from common.deploy.step_timing import format_steps, record_steps, timed_step

if TYPE_CHECKING:
    from invoke import Context

logger = logging.getLogger(__name__)

SOURCE_CONFIG_HASH_VERSION = "v1"
EXACT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_IDENTITY_FIELDS: tuple[tuple[str, str], ...] = (
    ("identity_schema", "INFRA_IDENTITY_SCHEMA"),
    ("managed_by", "INFRA_MANAGED_BY"),
    ("service_id", "INFRA_SERVICE_ID"),
    ("environment", "INFRA_ENVIRONMENT"),
)
_COMPOSE_LOOKUP_CACHE: contextvars.ContextVar[dict[Any, Any] | None] = (
    contextvars.ContextVar("_COMPOSE_LOOKUP_CACHE", default=None)
)


@contextmanager
def compose_lookup_scope() -> Iterator[dict[Any, Any]]:
    """Scope an in-memory Dokploy compose lookup cache to one SyncPipeline pre-deploy run."""
    cache: dict[Any, Any] = {}
    token = _COMPOSE_LOOKUP_CACHE.set(cache)
    try:
        yield cache
    finally:
        cache.clear()
        _COMPOSE_LOOKUP_CACHE.reset(token)


def clear_compose_lookup_cache() -> None:
    """Clear any active compose lookup cache without leaving stale entries behind."""
    cache = _COMPOSE_LOOKUP_CACHE.get()
    if cache is not None:
        cache.clear()


class SyncAction:
    """Deployment sync action types for Deployer.sync results.

    ``common.deploy.deployer`` and this module import without infra2-sdk (#1016)
    because invoke loads every task module at discovery time.
    """

    SKIPPED = "skipped"
    FAILED = "failed"
    CREATED = "created"
    UPDATED = "updated"


class SyncResult(dict):
    """Backward-compatible dictionary mapping for Deployer.sync result."""

    def __init__(self, action: str, details: str, **extra: Any):
        super().__init__(action=action, details=details, **extra)
        self.action = action
        self.details = details

    @property
    def is_success(self) -> bool:
        return self.action != SyncAction.FAILED


@dataclass
class ConsoleLogger:
    """Pluggable console logging callbacks for sync pipeline execution."""

    header: Any = None
    info: Any = None
    warning: Any = None
    error: Any = None
    success: Any = None

    def log_header(self, title: str, subtitle: str = "") -> None:
        if callable(self.header):
            self.header(title, subtitle)
        else:
            logger.info("=== %s: %s ===", title, subtitle)

    def log_info(self, message: str) -> None:
        if callable(self.info):
            self.info(message)
        else:
            logger.info("%s", message)

    def log_warning(self, message: str) -> None:
        if callable(self.warning):
            self.warning(message)
        else:
            logger.warning("%s", message)

    def log_error(self, message: str, details: str = "") -> None:
        if callable(self.error):
            self.error(message, details) if details else self.error(message)
        else:
            logger.error("%s: %s", message, details)

    def log_success(self, message: str) -> None:
        if callable(self.success):
            self.success(message)
        else:
            logger.info("SUCCESS: %s", message)


@dataclass
class SyncContext:
    """State context for a single sync pipeline execution."""

    deployer: Any
    context: Context
    force: bool = False
    logger: ConsoleLogger = field(default_factory=ConsoleLogger)
    env: dict[str, str] = field(default_factory=dict)
    env_vars_dict: dict[str, str] = field(default_factory=dict)
    source_env_vars: dict[str, str] = field(default_factory=dict)
    local_hash: str | None = None
    source_hash: str | None = None
    deploy_ref: str = ""
    service_id: str = ""
    runtime_identity: Any = None
    remote_identity: dict[str, str | None] = field(default_factory=dict)
    remote_hash: str | None = None
    compose_id: str = ""
    restarted_dependents: list[str] = field(default_factory=list)


class SyncPipeline:
    """Declarative execution pipeline for Deployer synchronization."""

    def __init__(
        self,
        deployer: Any,
        context: Context,
        force: bool = False,
        logger: ConsoleLogger | None = None,
    ):
        self.ctx = SyncContext(
            deployer=deployer,
            context=context,
            force=force,
            logger=logger or ConsoleLogger(),
        )

    def run(self) -> SyncResult:
        """Run the steps, and report the seconds of each step.

        The runner shows the ✅ lines of a service. A failed sync reports its seconds as
        plain output, so no ✅ line comes after its error.
        """
        began = time.monotonic()
        result: SyncResult | None = None
        with record_steps() as steps:
            try:
                result = self._run_steps()
                return result
            finally:
                try:
                    from common.deploy.deployer import close_pid_ssh_control_masters

                    close_pid_ssh_control_masters()
                except Exception as exc:  # noqa: BLE001 - mux teardown must not mask sync
                    logger.warning("could not close ssh control masters: %s", exc)
                ok = result is not None and result.action != SyncAction.FAILED
                log = self.ctx.logger
                try:
                    (log.log_success if ok else log.log_info)(
                        f"{self.ctx.deployer.service}: step seconds "
                        f"{format_steps(steps, time.monotonic() - began)}"
                    )
                except Exception as exc:  # noqa: BLE001 - a report must not change the sync
                    logger.warning("could not report the step seconds: %s", exc)

    def _run_steps(self) -> SyncResult:
        """Execute all synchronization steps sequentially under compose write lock."""
        compose_id = ""
        with compose_lookup_scope():
            with timed_step("check"):
                preflight_res = self.step_check_preflight()
            if preflight_res is not None:
                return preflight_res

            with timed_step("secrets"):
                vault_res = self.step_vault_preflight()
            if vault_res is not None:
                return vault_res

            with timed_step("compare"):
                drift_res = self.step_identities_and_drift()
            if drift_res is not None:
                return drift_res

            with timed_step("find"):
                try:
                    existing = self.ctx.deployer._find_remote_compose(self.ctx.env)
                    if isinstance(existing, dict):
                        compose_id = str(existing.get("composeId") or "")
                except Exception:  # noqa: BLE001
                    compose_id = ""

        # Compose lookup cache is strictly pre-deploy; clear before deploy/verify so
        # _await_effective_config_hash and post-deploy checks always read live state.
        clear_compose_lookup_cache()

        if compose_id:
            from common.deploy.compose_lock import compose_write_lock

            lock_cm: Any = compose_write_lock(compose_id)
        else:
            from contextlib import nullcontext

            lock_cm = nullcontext()

        with lock_cm:
            with timed_step("deploy"):
                deploy_res = self.step_prepare_and_deploy()
            if deploy_res is not None:
                return deploy_res

            with timed_step("verify"):
                return self.step_verify_and_finalize()

    @classmethod
    def run_fixed(
        cls,
        env: str,
        code: str,
        *,
        options: Any = None,
        deps: Any = None,
    ) -> Any:
        """Execute unified SyncPipeline v2 fixed-compose app rollout."""
        from common.deploy.steps.app_rollout import (
            AppRolloutDeps,
            AppRolloutOptions,
            execute_fixed_rollout,
        )

        return execute_fixed_rollout(
            env,
            code,
            options=options or AppRolloutOptions(),
            deps=deps or AppRolloutDeps(),
        )

    @classmethod
    def run_preview_up(
        cls,
        kind: str,
        value: int | str | None,
        *,
        code: str,
        options: Any = None,
        deps: Any = None,
    ) -> Any:
        """Execute unified SyncPipeline v2 dynamic preview slot up."""
        from common.deploy.steps.preview_slot import (
            PreviewSlotDeps,
            PreviewSlotOptions,
            execute_preview_up,
        )

        return execute_preview_up(
            kind,
            value,
            code=code,
            options=options or PreviewSlotOptions(),
            deps=deps or PreviewSlotDeps(),
        )

    @classmethod
    def run_preview_down(
        cls,
        kind: str,
        value: int | str | None,
        *,
        domain: str,
        client: Any,
        service: str = "finance_report/app",
        attempts: int = 6,
        _sleep: Any = None,
    ) -> Any:
        """Execute unified SyncPipeline v2 dynamic preview slot teardown."""
        from common.deploy.steps.preview_slot import execute_preview_down

        return execute_preview_down(
            kind,
            value,
            domain=domain,
            client=client,
            service=service,
            attempts=attempts,
            _sleep=_sleep,
        )

    def step_check_preflight(self) -> SyncResult | None:
        """Verify environment pre-conditions and prod-only constraints."""
        deployer = self.ctx.deployer
        log = self.ctx.logger
        log.log_header(f"{deployer.service} sync", "Checking for changes")

        e = deployer.env()
        self.ctx.env = e

        if deployer.env_shared and e.get("ENV") != "production":
            log.log_info(
                f"{deployer.service} is prod-only; skipping {e.get('ENV')} sync"
            )
            return SyncResult(
                action=SyncAction.SKIPPED,
                details=f"prod-only service; not deployed to {e.get('ENV')}",
            )

        missing = deployer.validate_preflight_env()
        if missing:
            details = f"Missing env: {', '.join(missing)}"
            log.log_error(f"Error: {details}")
            return SyncResult(
                action=SyncAction.FAILED,
                details=details,
            )

        return None

    def step_vault_preflight(self) -> SyncResult | None:
        """Ensure runtime secrets readiness and apply secret supply."""
        deployer = self.ctx.deployer
        c = self.ctx.context
        e = self.ctx.env
        log = self.ctx.logger

        if not deployer.ensure_runtime_secrets(c):
            details = f"Failed to ensure runtime secrets for {deployer.service}"
            log.log_error(f"Error: {details}")
            return SyncResult(
                action=SyncAction.FAILED,
                details=details,
            )

        if not deployer.apply_secret_supply(c, env=e.get("ENV")):
            details = "secret supply left required values missing"
            log.log_error(f"Error: {details}")
            return SyncResult(
                action=SyncAction.FAILED,
                details=details,
            )
        try:
            setattr(c, "_secret_supply_applied", True)
        except Exception:  # noqa: BLE001
            pass

        return None

    def step_identities_and_drift(self) -> SyncResult | None:
        """Compute configuration hashes and detect remote drift."""
        deployer = self.ctx.deployer
        c = self.ctx.context
        e = self.ctx.env
        force = self.ctx.force
        log = self.ctx.logger

        env_vars_dict = deployer.config_env_with_vault_addr(
            deployer.compose_env_base(e), e
        )
        source_env_vars = deployer.config_env_with_vault_addr(
            deployer.source_config_env_base(e), e
        )
        self.ctx.env_vars_dict = env_vars_dict
        self.ctx.source_env_vars = source_env_vars

        local_hash = deployer.compute_local_config_hash(c, env_vars_dict)
        source_hash = f"{SOURCE_CONFIG_HASH_VERSION}:{deployer.compute_local_config_hash(c, source_env_vars)}"
        self.ctx.local_hash = local_hash
        self.ctx.source_hash = source_hash

        deploy_ref = (os.getenv("IAC_DEPLOY_REF") or "").strip().lower()
        if not deploy_ref:
            try:
                res = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                deploy_ref = res.stdout.strip().lower() if res.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                deploy_ref = ""

        if not EXACT_COMMIT_RE.fullmatch(deploy_ref):
            return SyncResult(
                action=SyncAction.FAILED,
                details="Deployment identity requires an exact 40-character IAC_DEPLOY_REF",
            )
        self.ctx.deploy_ref = deploy_ref

        service_id = deployer.service_id_from_path()
        if not service_id:
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Could not derive service identity from {deployer.compose_path}",
            )
        self.ctx.service_id = service_id

        runtime_identity = ServiceIdentity.build(
            service_id,
            str(e.get("ENV") or ""),
            component=deployer.service,
            service_name=deployer.telemetry_service_name or deployer.service,
            version=deploy_ref,
            iac_ref=deploy_ref,
        )
        self.ctx.runtime_identity = runtime_identity

        try:
            remote_identity = deployer.get_remote_config_identity()
            remote_hash = remote_identity["runtime_hash"]
        except Exception as exc:  # noqa: BLE001
            if not force:
                log.log_warning(
                    f"{deployer.service}: remote config hash unreadable ({exc}); "
                    "skipping deploy (fail-closed) to avoid load-amplifying redeploys"
                )
                return SyncResult(
                    action=SyncAction.SKIPPED,
                    details=f"Remote config unreadable; fail-closed: {exc}",
                )
            log.log_warning(
                f"{deployer.service}: remote config unreadable ({exc}); "
                "proceeding because --force was requested"
            )
            remote_identity = {
                "runtime_hash": None,
                "source_hash": None,
                "deploy_ref": None,
                "identity_schema": None,
                "managed_by": None,
                "service_id": None,
                "environment": None,
            }
            remote_hash = None

        self.ctx.remote_identity = remote_identity
        self.ctx.remote_hash = remote_hash

        log.log_info(f"Local config hash: {local_hash}")
        log.log_info(f"Remote config hash: {remote_hash or 'not found'}")

        remote_ref = remote_identity["deploy_ref"] or ""
        expected_deploy_identity = runtime_identity.deploy_env()
        remote_source_identity_valid = remote_identity[
            "source_hash"
        ] == source_hash and bool(EXACT_COMMIT_RE.fullmatch(remote_ref))
        remote_service_identity_valid = all(
            remote_identity.get(remote_key) == expected_deploy_identity[env_key]
            for remote_key, env_key in _IDENTITY_FIELDS
        )

        if (
            not force
            and local_hash == remote_hash
            and remote_source_identity_valid
            and remote_service_identity_valid
            and not (deployer.redeploy_on_ref_change and remote_ref != deploy_ref)
        ):
            try:
                existing = deployer._find_remote_compose(e)
                in_service_error = (
                    deployer.verify_still_in_service(
                        c, existing["composeId"], compose=existing
                    )
                    if existing and existing.get("composeId")
                    else None
                )
            except Exception as exc:  # noqa: BLE001
                # Fail closed, as verify_in_service does after a deploy (#1897): an
                # unchecked stack is not a skip. No redeploy either: the host or the
                # Dokploy API the redeploy and its proof need did not answer.
                log.log_error(
                    f"{deployer.service}: could not check the unchanged stack is in "
                    f"service ({exc}); failing this service's sync (fail-closed, "
                    "no skip, no redeploy)"
                )
                return SyncResult(
                    action=SyncAction.FAILED,
                    details=f"Unchanged stack not proven in service: {exc}",
                )

            if in_service_error:
                log.log_warning(
                    f"{deployer.service}: config unchanged but containers not in-service "
                    f"({in_service_error}); forcing redeploy"
                )
            else:
                log.log_success(
                    f"{deployer.service}: config unchanged, skipping deploy"
                )
                return SyncResult(
                    action=SyncAction.SKIPPED,
                    details="Runtime and source config identities match",
                )

        return None

    def step_prepare_and_deploy(self) -> SyncResult | None:
        """Prepare disk directories, inject identity metadata, and trigger deploy."""
        clear_compose_lookup_cache()
        try:
            return self._step_prepare_and_deploy_impl()
        finally:
            clear_compose_lookup_cache()

    def _step_prepare_and_deploy_impl(self) -> SyncResult | None:
        deployer = self.ctx.deployer
        c = self.ctx.context
        e = self.ctx.env
        force = self.ctx.force
        log = self.ctx.logger
        local_hash = self.ctx.local_hash
        remote_hash = self.ctx.remote_hash
        source_hash = self.ctx.source_hash
        deploy_ref = self.ctx.deploy_ref
        runtime_identity = self.ctx.runtime_identity
        env_vars_dict = self.ctx.env_vars_dict

        if remote_hash is None:
            log.log_info("No remote config found, creating new deployment")
        elif force:
            log.log_warning("Force sync requested")
        elif local_hash == remote_hash:
            log.log_info(
                "Runtime config unchanged but release identity is missing or stale; reconciling"
            )
        else:
            log.log_info(f"Config changed ({remote_hash} -> {local_hash}), deploying")

        if not deployer._prepare_dirs(c):
            return SyncResult(
                action=SyncAction.FAILED, details="Failed to prepare directories"
            )

        env_vars_dict["CONFIGURATION_SHA256"] = local_hash or ""
        env_vars_dict["IAC_SOURCE_CONFIG_HASH"] = source_hash or ""
        env_vars_dict["IAC_DEPLOY_REF"] = deploy_ref
        env_vars_dict.update(runtime_identity.deploy_env())
        from common.deploy.platform_images import auto_image_env

        env_vars_dict.update(auto_image_env(self.ctx.service_id))
        if deployer.telemetry_service_name:
            telemetry_identity = ServiceIdentity.build(
                self.ctx.service_id,
                str(e.get("ENV") or ""),
                component=deployer.telemetry_component or deployer.service,
                service_name=deployer.telemetry_service_name,
                version=deploy_ref,
                iac_ref=deploy_ref,
            )
            env_vars_dict["OTEL_SERVICE_NAME"] = telemetry_identity.service_name
            env_vars_dict["OTEL_RESOURCE_ATTRIBUTES"] = (
                telemetry_identity.otel_resource_attributes()
            )
            env_vars_dict.update(
                worker_telemetry_env(
                    self.ctx.service_id,
                    str(e.get("ENV") or ""),
                    version=deploy_ref,
                    iac_ref=deploy_ref,
                )
            )

        try:
            compose_id = deployer.composing(c, env_vars_dict)
            self.ctx.compose_id = compose_id
        except Exception as exc:  # noqa: BLE001
            log.log_error(f"Deploy failed: {exc}")
            return SyncResult(action=SyncAction.FAILED, details=str(exc))

        return None

    def step_verify_and_finalize(self) -> SyncResult:
        """Verify effective remote config, container health, and restart dependents."""
        deployer = self.ctx.deployer
        c = self.ctx.context
        e = self.ctx.env
        log = self.ctx.logger
        local_hash = self.ctx.local_hash
        source_hash = self.ctx.source_hash
        deploy_ref = self.ctx.deploy_ref
        runtime_identity = self.ctx.runtime_identity
        compose_id = self.ctx.compose_id
        env_vars_dict = self.ctx.env_vars_dict

        try:
            with timed_step("verify.config_hash"):
                effective_hash = deployer._await_effective_config_hash(local_hash)
        except Exception as exc:  # noqa: BLE001
            log.log_error(
                f"Post-deploy verification could not read effective config: {exc}"
            )
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Post-deploy verification failed: {exc}",
            )

        if effective_hash != local_hash:
            log.log_error(
                "Post-deploy verification failed: effective CONFIGURATION_SHA256 is stale "
                f"(expected {local_hash}, got {effective_hash or 'none'})"
            )
            return SyncResult(
                action=SyncAction.FAILED,
                details=(
                    "Effective remote config is stale after deploy "
                    f"(expected {local_hash}, got {effective_hash or 'none'}); "
                    "runtime may still be running prior config"
                ),
            )

        try:
            with timed_step("verify.identity"):
                effective_identity = deployer.get_remote_config_identity()
        except Exception as exc:  # noqa: BLE001
            log.log_error(f"Post-deploy identity verification failed: {exc}")
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Post-deploy identity verification failed: {exc}",
            )

        expected_deploy_identity = runtime_identity.deploy_env()
        identity_mismatches: list[str] = []
        if effective_identity["source_hash"] != source_hash:
            identity_mismatches.append(
                "IAC_SOURCE_CONFIG_HASH "
                f"expected {source_hash}, got {effective_identity['source_hash'] or 'none'}"
            )
        if deploy_ref and effective_identity["deploy_ref"] != deploy_ref:
            identity_mismatches.append(
                "IAC_DEPLOY_REF "
                f"expected {deploy_ref}, got {effective_identity['deploy_ref'] or 'none'}"
            )
        for remote_key, env_key in _IDENTITY_FIELDS:
            expected_val = expected_deploy_identity[env_key]
            if effective_identity.get(remote_key) != expected_val:
                identity_mismatches.append(
                    f"{env_key} expected {expected_val}, "
                    f"got {effective_identity.get(remote_key) or 'none'}"
                )

        if identity_mismatches:
            details = "; ".join(identity_mismatches)
            log.log_error(f"Post-deploy identity verification failed: {details}")
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Effective remote identity is stale after deploy: {details}",
            )

        with timed_step("verify.runtime"):
            runtime_error = deployer.verify_runtime_applied(c, env_vars_dict)
        if runtime_error:
            log.log_error(
                f"{deployer.service}: runtime verification failed: {runtime_error}"
            )
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Runtime verification failed: {runtime_error}",
            )

        try:
            with timed_step("verify.in_service"):
                in_service_error = deployer.verify_in_service(c, compose_id)
        except Exception as exc:  # noqa: BLE001
            in_service_error = f"could not verify: {exc}"
        if in_service_error:
            log.log_error(
                f"{deployer.service}: not in service after deploy: {in_service_error}"
            )
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Not in service after deploy: {in_service_error}",
            )

        try:
            with timed_step("verify.dependents"):
                restarted = deployer.restart_dependents(c, e)
        except Exception as exc:  # noqa: BLE001
            log.log_error(
                f"{deployer.service}: deployed, but its dependents were not restarted: {exc}"
            )
            return SyncResult(
                action=SyncAction.FAILED,
                details=f"Deployed, but dependents were not restarted: {exc}",
            )

        log.log_success(f"{deployer.service}: deployed with hash {local_hash}")
        result = SyncResult(
            action=SyncAction.UPDATED if self.ctx.remote_hash else SyncAction.CREATED,
            details=f"composeId: {compose_id}",
        )
        if restarted:
            result["restarted_dependents"] = restarted
        return result


def _supply_fixed_service_secrets(service: str, env_name: str) -> None:
    """Apply 1Password -> Vault secret supply before fixed-compose rollout."""
    from invoke import Context

    from common.deploy.deployer import load_deployer_class
    from common.security.store import VaultSecrets

    deployer_cls = load_deployer_class(service)
    if deployer_cls is None:
        return
    try:
        ok = deployer_cls.apply_secret_supply(Context(), env=env_name)
    except (VaultSecrets.VaultAuthError, VaultSecrets.VaultConnectionError) as exc:
        logger.warning(
            "%s: skipping secret supply for %s (%s)",
            service,
            env_name,
            exc.__class__.__name__,
        )
        return
    if not ok:
        raise RuntimeError(
            f"{service}: secret supply left required values missing for env {env_name!r}"
        )


def run_sync_spec(
    spec: dict[str, Any],
    *,
    client: Any = None,
    expected_env: str | None = None,
) -> dict[str, Any]:
    """Execute one unified SyncPipeline v2 fixed/preview spec for ``iac-runner``."""
    from common.core.environ import infra_domain
    from common.deploy.dokploy_client import get_dokploy

    mode = str(spec.get("mode") or "").strip().lower()
    action = str(spec.get("action") or "up").strip().lower()
    service = str(spec.get("service") or "finance_report/app").strip()
    domain = str(spec.get("domain") or infra_domain()).strip()
    vault_template = str(spec.get("vault_secrets_template") or "").strip()
    effective_client = (
        client if client is not None else get_dokploy(host=f"cloud.{infra_domain()}")
    )

    prev_template = os.environ.get("VAULT_SECRETS_TEMPLATE")
    injected_template = False
    if vault_template and prev_template is None:
        os.environ["VAULT_SECRETS_TEMPLATE"] = vault_template
        injected_template = True
    try:
        if mode == "fixed":
            env_name = str(spec.get("env") or "").strip()
            if not env_name:
                raise ValueError("SyncPipeline fixed spec requires non-empty 'env'")
            deploy_env = "production" if env_name == "prod" else env_name
            if expected_env is not None:
                canonical_expected = (
                    "production"
                    if expected_env.strip() == "prod"
                    else expected_env.strip()
                )
                if deploy_env != canonical_expected:
                    raise ValueError(
                        f"SyncPipeline fixed env {env_name!r} disagrees with expected_env {expected_env!r}"
                    )
            _supply_fixed_service_secrets(service, deploy_env)
            from common.deploy.steps.app_rollout import (
                AppRolloutDeps,
                AppRolloutOptions,
            )

            plan = SyncPipeline.run_fixed(
                env_name,
                str(spec["code"]),
                options=AppRolloutOptions(
                    service=service,
                    staging_validated=bool(spec.get("staging_validated", False)),
                    break_glass=bool(spec.get("break_glass", False)),
                    force_promote=bool(spec.get("force_promote", False)),
                    pause_rollback=bool(spec.get("pause_rollback", False)),
                    max_rollback_attempts=int(spec.get("max_rollback_attempts", 2)),
                    image_ref=spec.get("image_ref"),
                    iac_ref=str(spec.get("iac_ref") or ""),
                    branch=spec.get("branch"),
                    wait=bool(spec.get("wait", True)),
                    timeout=int(spec.get("timeout", 600)),
                    verify_config=bool(spec.get("verify_config", True)),
                    verify_smoke=bool(spec.get("verify_smoke", True)),
                    verify_ingestion=bool(spec.get("verify_ingestion", False)),
                ),
                deps=AppRolloutDeps(
                    client=effective_client,
                    domain=domain,
                    repo=spec.get("repo"),
                ),
            )
            return {
                "mode": "fixed",
                "action": "skipped" if plan.skipped else "up",
                "skipped": plan.skipped,
                "env": plan.env,
                "sha": plan.sha,
                "compose_id": plan.compose_id,
                "data": plan.data,
                "rollback_class": plan.rollback_class,
                "force_promote": plan.force_promote,
                "pause_rollback": plan.pause_rollback,
                "max_rollback_attempts": plan.max_rollback_attempts,
            }

        if mode == "preview":
            if expected_env is not None and expected_env.strip() != "preview":
                raise ValueError(
                    f"SyncPipeline preview mode disagrees with expected_env {expected_env!r}"
                )
            kind = str(spec.get("alias_kind") or "branch")
            value = spec.get("alias_value")
            if action == "down":
                res = SyncPipeline.run_preview_down(
                    kind,
                    value,
                    domain=domain,
                    client=effective_client,
                    service=service,
                )
                return asdict(res)
            from common.deploy.steps.preview_slot import (
                PreviewSlotDeps,
                PreviewSlotOptions,
            )

            res = SyncPipeline.run_preview_up(
                kind,
                value,
                code=str(spec["code"]),
                options=PreviewSlotOptions(
                    service=service,
                    image_ref=spec.get("image_ref"),
                    iac_ref=str(spec.get("iac_ref") or ""),
                    branch=str(spec.get("branch") or "main"),
                    wait=bool(spec.get("wait", True)),
                    health_timeout=int(spec.get("timeout", 600)),
                    walk_env=tuple(
                        (str(name), str(value))
                        for name, value in (spec.get("walk_env") or {}).items()
                    ),
                ),
                deps=PreviewSlotDeps(
                    client=effective_client,
                    domain=domain,
                    repo=spec.get("repo"),
                ),
            )
            return asdict(res)

        raise ValueError(f"Unsupported SyncPipeline spec mode {mode!r}")
    finally:
        if injected_template:
            os.environ.pop("VAULT_SECRETS_TEMPLATE", None)


def run_service_sync(target: str, *, force: bool = False) -> SyncResult:
    """Load one Deployer class and run SyncPipeline directly without Invoke discovery."""
    from invoke import Context

    from common.console import error, header, info, success, warning
    from common.deploy.deployer import discover_services, load_deployer_class

    cleaned = target.strip()
    if "/" in cleaned:
        service_id = cleaned
    else:
        by_task = {v: k for k, v in discover_services().items()}
        if cleaned not in by_task:
            raise ValueError(f"Unknown service or sync task {target!r}")
        service_id = by_task[cleaned]
    deployer_cls = load_deployer_class(service_id)
    if deployer_cls is None:
        raise ValueError(f"No Deployer class found for {service_id!r}")
    console_logger = ConsoleLogger(
        header=header,
        info=info,
        warning=warning,
        error=error,
        success=success,
    )
    return SyncPipeline(
        deployer=deployer_cls,
        context=Context(),
        force=force,
        logger=console_logger,
    ).run()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint invoked by iac-runner inside a ref-locked venv."""
    parser = argparse.ArgumentParser(
        description="Execute SyncPipeline service or v2 spec"
    )
    parser.add_argument(
        "--service",
        default="",
        help="Service ID (e.g. platform/postgres) or sync target to run directly via SyncPipeline",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force deploy even when configuration hash matches",
    )
    parser.add_argument(
        "--spec-env",
        default="IAC_SYNC_SPEC",
        help="Environment variable holding JSON spec (default: IAC_SYNC_SPEC)",
    )
    args = parser.parse_args(argv)
    if args.service:
        try:
            svc_res = run_service_sync(args.service, force=args.force)
        except Exception as exc:  # noqa: BLE001
            print(
                f"ERROR: SyncPipeline failed ({type(exc).__name__}): {exc}",
                file=sys.stderr,
            )
            return 1
        if svc_res.action == SyncAction.FAILED:
            print(
                f"{args.service} sync failed: {svc_res.get('details', 'unknown')}",
                file=sys.stderr,
            )
            return 1
        return 0
    raw = os.environ.get(args.spec_env, "").strip()
    if not raw:
        print(
            f"ERROR: SyncPipeline spec env {args.spec_env!r} is empty",
            file=sys.stderr,
        )
        return 1
    try:
        spec = json.loads(raw)
        expected_env = os.environ.get("IAC_SYNC_EXPECTED_ENV", "").strip() or None
        result = run_sync_spec(spec, expected_env=expected_env)
    except Exception as exc:  # noqa: BLE001
        print(
            f"ERROR: SyncPipeline failed ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    if result.get("action") == "down" and not result.get("containers_cleared"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
