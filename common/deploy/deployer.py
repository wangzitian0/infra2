"""Base deployer with DRY task generation

Simplified: minimal class attributes, uses new env.py API.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import yaml
from invoke import task

from common.core.environ import (
    EnvironmentNotSetError,
    get_env,
    service_domain,
    validate_env,
)
from common.console import (
    env_vars,
    error,
    header,
    info,
    run_with_status,
    success,
    warning,
)
from common.deploy.config_hash import (
    _artifact_items_from_disk,
    _dependency_items_from_globs,
    config_hash_from_items,
    missing_mount_fingerprints,
)
from common.deploy.discovery import (
    discover_services as _discover_services_pure,
    load_deployer_class as _load_deployer_class_pure,
)
from common.deploy.env_util import (
    RUNTIME_ENV_KEYS_TO_PRESERVE,
    _parse_env_text,
    _preserve_runtime_env,
)
from common.deploy.rollout import TERMINAL_SUCCESS_STATUSES
from common.deploy.step_timing import timed_step
from common.deploy.sync_pipeline import (
    EXACT_COMMIT_RE,
    SOURCE_CONFIG_HASH_VERSION,
    ConsoleLogger,
    SyncAction,
    SyncPipeline,
    SyncResult,
)
from common.deploy.yaml_text import safe_load_text
from common.security.store import get_secrets
from common.core.facets import (
    BackupFacet,
    Exemption,
    ProbeFacet,
    PublicRouteFacet,
    RestartAfterFacet,
    SignalFacet,
)

if TYPE_CHECKING:
    from common.deploy.compose_compile import StackCompose
    from invoke import Context
    from common.deploy.dokploy_client import DokployClient


__all__ = [
    "Deployer",
    "EXACT_COMMIT_RE",
    "RUNTIME_ENV_KEYS_TO_PRESERVE",
    "SOURCE_CONFIG_HASH_VERSION",
    "SyncAction",
    "SyncResult",
    "_artifact_items_from_disk",
    "_dependency_items_from_disk",
    "_parse_env_text",
    "_preserve_runtime_env",
    "config_hash_from_items",
    "discover_services",
    "load_deployer_class",
    "make_tasks",
]


logger = logging.getLogger(__name__)

# infra2#525: like deploy_v2 rollout polling, Dokploy deployment records
# carry no caller-supplied correlation id, so a start-timestamp floor (captured just
# before OUR OWN deploy/redeploy_compose() call) is the only available signal that a
# "new" record belongs to a DIFFERENT, unrelated trigger rather than to us. Small
# margin for clock skew between this process and Dokploy's server.
_CLOCK_SKEW_TOLERANCE_SECONDS = 5


#: The identity labels that compile_compose writes for an x-vault sidecar (#1822).
_RAW_IDENTITY_LABEL_RE = re.compile(
    r"infra2\.vault\.(?:config|template)\.sha256=[0-9a-f]{64}"
)

#: One line per container: its name, a space, and its env as a JSON list (#1893).
RAW_ENV_INSPECT_FORMAT = "{{.Name}} {{json .Config.Env}}"


class _HostStack(NamedTuple):
    """A Dokploy compose project on its host, and a way to ask the host about it."""

    host: str
    project: str
    run: Callable[[str], Any]


class _StackUnobservable(RuntimeError):
    """The host could not be asked about the stack — no evidence either way."""


def close_pid_ssh_control_masters(
    socket_dir: Path = Path("/tmp"),
    pid: int | None = None,
) -> list[Path]:
    """Close PID-scoped ControlPersist SSH masters so child pipe FDs do not linger."""
    target_pid = os.getpid() if pid is None else pid
    prefix = f"infra2-deployer-{target_pid}-"
    closed: list[Path] = []
    try:
        candidates = sorted(socket_dir.glob(f"{prefix}*"))
    except OSError:
        return closed
    for sock in candidates:
        try:
            subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-S",
                    str(sock),
                    "-O",
                    "exit",
                    "dummy",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("ssh control master exit failed for %s: %s", sock, exc)
        with contextlib.suppress(OSError):
            sock.unlink()
        closed.append(sock)
    return closed


def discover_services() -> dict[str, str]:
    from common.core.registry import _LAYERS as layers

    return _discover_services_pure(layers)


def load_deployer_class(service_id: str) -> type[Deployer] | None:
    from common.core.registry import _LAYERS as layers

    return _load_deployer_class_pure(service_id, layers=layers, base_class=Deployer)


def _dependency_items_from_disk(compose_path: str) -> list[tuple[str, bytes]]:
    from common.deploy.dependencies import extra_dependency_globs, service_key_from_path

    key = service_key_from_path(compose_path)
    globs = extra_dependency_globs(key) if key else ()
    return _dependency_items_from_globs(globs)


class Deployer:
    """Base class for service deployment.

    Subclass and set: service, compose_path, data_path
    Optional: secret_key (name in Vault), env_var_name (display name)
    """

    # True: an equal config hash does not skip the deploy when the remote deploy_ref differs
    # from the train's commit (the Canary must run the ref that it verifies, #1635).
    redeploy_on_ref_change: bool = False

    # Required
    service: str = ""
    compose_path: str = ""
    data_path: str = ""
    project: str = "platform"  # Default project

    # Optional with defaults
    uid: str = "999"
    gid: str = "999"
    chmod: str = "755"  # Override to "700" for sensitive services like PostgreSQL
    secret_key: str = "password"
    # Sub-trees of data_path that must run as a DIFFERENT uid/gid than the service's
    # blanket `chown -R {uid}`. Mapping `relative_subpath -> (uid, gid)`. _prepare_dirs
    # re-asserts these AFTER the blanket chown so a service-managed island (e.g. an
    # embedded ClickHouse running as uid 101 inside a uid-1000 service tree) is never
    # clobbered back. Empty for almost every service.
    data_subpath_uids: dict[str, tuple[str, str]] = {}
    env_var_name: str = ""
    # Set True for services that only exist in production. Observability/analytics
    # (signoz, clickhouse, openpanel) have no prod-correctness blast radius and all
    # environments ship their data to the single prod instance, so a staging copy
    # is pure cost — sync() skips these on non-production envs.
    env_shared: bool = False

    # Domain configuration (optional)
    subdomain: str = None  # e.g., "sso" for sso.{INTERNAL_DOMAIN}
    # Override the shared INTERNAL_DOMAIN entirely for this service (e.g. a dedicated
    # product domain instead of the platform's shared one). None = use whatever domain
    # the deploy request/caller passes in (today's behavior for every existing service).
    # Read by common.core.registry / common.deploy.app_contract, not by this class itself —
    # a service with its own compose-level Traefik Host() rules (like subdomain=None
    # above) still needs its INTERNAL_DOMAIN substitution to resolve to the right zone.
    domain: str = None
    service_port: int = None  # Container port
    service_name: str = None  # For multi-service composes
    telemetry_service_name: str = None  # OpenTelemetry service.name override
    telemetry_component: str = None  # OpenTelemetry infra.component override
    # Measured on the VPS (2026-09-07/08): Dokploy takes 45–200 s after `compose.deploy`
    # just to CREATE the deployment record (it clones infra2 from GitHub first), and a few
    # more minutes to reach `done`. 60 s produced a red release lane while the deploy went
    # on — and the redeploy fallback queued a second deployment (#629). 420 s + the 90 s
    # runtime verification stays inside the runner's DEPLOY_TIMEOUT. A record that starts
    # late can use up to 1.5 times this value in the first wait of a deploy
    # (dokploy_adapter.deploy_compose_with_record_check).
    deployment_record_timeout_seconds: int = 420
    deployment_record_interval_seconds: int = 3
    # Keys supplied by a runtime secret backend must affect deployment
    # idempotence, but cannot be reconstructed from a release in read-only CI.
    runtime_only_config_keys: frozenset[str] = frozenset()

    # --- Service facets (#541 convergence): the Deployer subclass is the SINGLE
    # declaration point for per-service operational facts; common.core.registry
    # .service_attrs() is the single derivation function. Declarations must be
    # LITERAL constructor calls (they are read via AST, never imported) — see
    # common/core/facets.py for the constraint and field docs.
    probes: tuple[ProbeFacet, ...] = ()
    public_routes: tuple[PublicRouteFacet, ...] = ()
    signals: tuple[SignalFacet, ...] = ()
    backups: tuple[BackupFacet, ...] = ()
    exemptions: tuple[Exemption, ...] = ()
    # Containers of THIS service to restart after another service is redeployed (#726);
    # the dependency's sync performs the restart (restart_dependents).
    restart_after: tuple[RestartAfterFacet, ...] = ()

    @classmethod
    def env(cls) -> dict[str, str | None]:
        """The deployment config of the process environment.

        Raises ``EnvironmentNotSetError`` when the process has none: production is
        never the default (#1039).
        """
        return get_env()

    @classmethod
    def _env_for(cls, env_name: str | None) -> dict[str, str | None]:
        """The deployment config for a call that may name its target environment.

        The process environment wins when it exists: it carries the operator's
        ENV_SUFFIX and DATA_PATH overrides. A caller that names its target, such as
        fixed-env deploy_v2 (it deploys staging and production from a CI process
        that has no INFRA_ENVIRONMENT), then needs no process environment: the named
        target stands in. With neither, ``EnvironmentNotSetError`` rises (#1039).
        """
        try:
            return cls.env()
        except EnvironmentNotSetError:
            if not env_name:
                raise
            return get_env(env_name)

    @classmethod
    def project_name(cls, env: dict | str | None = None) -> str:
        """Get project name, prioritizing class attribute over env var.

        The class `project` attribute takes precedence. Only uses PROJECT env var
        if the class uses the default 'platform' project (for backward compat).
        """
        if cls.project != "platform":
            # Class explicitly sets a non-default project, use it
            return cls.project
        e = env if isinstance(env, dict) else cls.env()
        return e.get("PROJECT") or cls.project

    @staticmethod
    def _require_env_name(env_map: dict[str, Any]) -> str:
        env_name = str(env_map.get("ENV") or "").strip()
        if not env_name:
            raise EnvironmentNotSetError(
                "Deployment config requires a non-empty 'ENV' key; production is never the default."
            )
        return env_name

    @classmethod
    def data_path_for_env(cls, env: dict | None = None) -> str:
        e = env or cls.env()
        explicit_path = e.get("DATA_PATH")
        if explicit_path:
            return explicit_path
        env_name = cls._require_env_name(e)
        project = cls.project_name(e)
        if env_name == "production" or project == "bootstrap":
            return cls.data_path
        suffix = e.get("ENV_SUFFIX")
        if suffix:
            return f"{cls.data_path}{suffix}" if cls.data_path else ""
        if os.environ.get("ALLOW_SHARED_DATA_PATH") == "1":
            return cls.data_path
        raise ValueError(
            "Non-production requires DATA_PATH or ENV_SUFFIX to avoid data collisions. "
            "Set DATA_PATH (recommended) or ENV_SUFFIX; override with ALLOW_SHARED_DATA_PATH=1 if intentional."
        )

    @classmethod
    def compose_env_base(cls, env: dict | None = None) -> dict[str, str]:
        e = env or cls.env()
        env_name = cls._require_env_name(e)
        base = {
            "ENV": env_name,
            "ENV_DOMAIN_SUFFIX": e.get("ENV_DOMAIN_SUFFIX"),
            "INTERNAL_DOMAIN": e.get("INTERNAL_DOMAIN"),
        }
        data_path = cls.data_path_for_env(e)
        if data_path:
            base["DATA_PATH"] = data_path
        if e.get("ENV_SUFFIX"):
            base["ENV_SUFFIX"] = e.get("ENV_SUFFIX")
        base.update(cls.tier_cpu_env(env_name))
        return {k: v for k, v in base.items() if v is not None}

    @classmethod
    def tier_cpu_env(cls, env_name: str) -> dict[str, str]:
        """Tier isolation env vars read by this stack's compose or ``x-infra2`` defaults.
        A stack that does not read a var gets nothing, so its config hash stays."""
        from common.core.constants import REPO_ROOT
        from common.deploy.compose_compile import has_x_infra2
        from common.deploy.routing import (
            tier_cpu_limit,
            tier_cpu_shares,
            tier_oom_score_adj,
        )

        if not cls.compose_path:
            return {}
        text = (REPO_ROOT / cls.compose_path).read_text(encoding="utf-8")
        result: dict[str, str] = {}
        shares = tier_cpu_shares(env_name)
        if shares is not None and "${TIER_CPU_SHARES" in text:
            result["TIER_CPU_SHARES"] = str(shares)
        oom_adj = tier_oom_score_adj(env_name)
        if oom_adj is not None and (
            "${TIER_OOM_SCORE_ADJ" in text or has_x_infra2(text)
        ):
            result["TIER_OOM_SCORE_ADJ"] = str(oom_adj)
        cpu_limit = tier_cpu_limit(env_name, cls.compose_path)
        if cpu_limit is not None and "${TIER_CPU_LIMIT" in text:
            result["TIER_CPU_LIMIT"] = cpu_limit
        return result

    @classmethod
    def compose_env_overrides(
        cls, *, env: str, domain: str, env_suffix: str
    ) -> dict[str, str]:
        """Extra compose env vars a fixed-app deploy (deploy_v2) should
        merge in beyond its own shared, hardcoded assembly (IMAGE_TAG, INTERNAL_DOMAIN,
        identity.deploy_env(), openpanel_env(), otel_env(), ...). Default: none.

        Deliberately separate from compose_env_base (the iac_pinned/iac-runner sync
        path's hook, which promote.deploy never calls): a fixed-app deploy already has
        `env`/`domain`/`env_suffix` resolved as this call's own explicit parameters, and
        compose_env_base's data_path_for_env validation is irrelevant here. Subclasses
        override this for one-off app-specific Traefik/routing vars promote.py's shared
        assembly has no way to know about (e.g. AppDeployer.APP_HOST, truealpha#474).
        """
        return {}

    @classmethod
    def source_config_env_base(cls, env: dict | None = None) -> dict[str, str]:
        """Return release-recomputable env inputs for source config identity."""
        if cls.runtime_only_config_keys:
            raise NotImplementedError(
                f"{cls.__name__} declares runtime-only config and must implement "
                "source_config_env_base without reading its secret backend"
            )
        result = cls.compose_env_base(env)
        return result

    @classmethod
    def config_env_with_vault_addr(
        cls, env_vars: dict[str, str], env: dict | None = None
    ) -> dict[str, str]:
        """Apply the shared VAULT_ADDR default used by both config identities."""
        e = env or cls.env()
        result = dict(env_vars)
        result["VAULT_ADDR"] = e.get("VAULT_ADDR", "http://vault:8200")
        return result

    @classmethod
    def secrets_backend(cls, env: str | None = None):
        """Get VaultSecrets instance for this service.

        Renamed from ``secrets`` (#543 hotfix): service Deployers declare a
        ``secrets = (SecretsFacet(...),)`` facet attribute (#542), which
        SHADOWED a same-named classmethod at runtime — every sync that hit
        ``ensure_runtime_secrets`` died with "'tuple' object is not callable"
        (v1.1.35 staging reconcile). Facet attribute names must never collide
        with Deployer callables — enforced by
        common/tests/test_service_facets.py.

        ``env`` selects the target environment's Vault store. The deploy path
        that already knows which env it is deploying — e.g. fixed-env
        deploy_v2(), which handles staging THEN prod within
        one process/CLI invocation — must not depend on os.environ["ENV"]
        happening to match, since nothing sets it for that in-process path
        (unlike the legacy invoke <service>.sync subprocess, which always runs
        with ENV pre-set for its whole lifetime). None keeps today's behavior.
        """
        e = cls._env_for(env)
        # Use cls.project if PROJECT env not set
        project = cls.project_name(e)
        service = getattr(cls, "vault_service_name", None) or cls.service
        return get_secrets(
            project=project, service=service, env=env or cls._require_env_name(e)
        )

    @classmethod
    def ensure_runtime_secrets(
        cls, c: "Context" | None = None, *, env: str | None = None
    ) -> bool:
        """Gate runtime-secret readiness before compose deploy or sync.

        Returns True when this service's Vault state is acceptable:
        - Manifest-registered services: True immediately (``apply_secret_supply``
          is the single writer; this method defers to it).
        - Services without a ``secret_key``: True immediately (no Vault
          interaction needed).
        - Unmanifested services with a ``secret_key``: generate-or-verify the
          key in Vault (legacy self-heal path for not-yet-migrated services).

        ``env`` — see secrets_backend(); threaded through so this stays correct
        when called for an env other than the process's own ``ENV``.
        """
        from common.security import registry as secrets_registry

        e = cls._env_for(env)
        effective_env = env or e.get("ENV", "production")
        project = cls.project_name(e)
        vault_service = getattr(cls, "vault_service_name", None) or cls.service

        if secrets_registry.lookup(project, vault_service) is not None:
            # The manifest owns this service's store and apply_secret_supply generates
            # what it declares (PR-E: one writer).
            return True

        # Services without a registered manifest and without an explicit secret_key
        # (e.g. services with empty passwords, or pure proxy/label configs) require
        # no Vault runtime secrets.
        if not cls.secret_key:
            return True

        from common.security import supply as secrets_supply
        from common.security.store import VaultSecrets, generate_password

        secrets_backend = cls.secrets_backend(env=effective_env)
        try:
            resolved = secrets_supply.ensure_store_keys(
                secrets_backend,
                generators={cls.secret_key: lambda: generate_password(24)},
            )
            val = resolved.get(cls.secret_key)
        except (VaultSecrets.VaultAuthError, VaultSecrets.VaultConnectionError):
            raise
        except Exception as exc:  # noqa: BLE001
            error(f"Failed to store secret in Vault: {cls.secret_key} ({exc})")
            return False
        info(
            f"Vault secret verified: {cls.secret_key}"
            if val
            else f"Vault secret empty: {cls.secret_key}"
        )
        return True

    # ---- plan PR-E: the manifest-driven secret supply, applied on every deploy --------
    @classmethod
    def apply_secret_supply(cls, c: "Context", *, env: str | None = None) -> bool:
        """Copy human values from 1Password, generate missing runtime values, mirror the
        ones humans need, and refuse to deploy while the store lacks a required value.

        Services without a registered manifest (common.secrets_registry) are untouched.
        When a value changed, the vault-agent and the app containers are restarted so the
        rendered file and the processes that sourced it agree (RC4, #640).
        """
        from common.security import registry as secrets_registry
        from common.security import supply as secrets_supply

        e = cls._env_for(env)
        env_name = env or e.get("ENV", "production")
        vault_service = getattr(cls, "vault_service_name", None) or cls.service
        service = secrets_registry.lookup(cls.project_name(e), vault_service)
        if service is None:
            return True

        observed_changed: set[str] = set()

        def restart(changed: tuple[str, ...]) -> None:
            observed_changed.update(changed)
            names = cls._secret_consumer_containers(e)
            if not names:
                return
            on_host = cls._on_host(c, e)
            if on_host is None:
                raise RuntimeError(
                    f"VPS_HOST unset; restart by hand: {shlex.join(['docker', 'restart', *names])}"
                )
            # A restart is for a consumer that holds a stale value. On the first deploy of a
            # service its vault-agent and app containers do not exist yet, and `docker
            # restart` of a missing name exits 1: the sync used to fail before it could
            # create them. `ps -a` lists every container that exists, stopped ones too,
            # because `docker restart` starts a stopped consumer with the new value.
            listing = on_host(
                shlex.join(["docker", "ps", "-a", "--format", "{{.Names}}"])
            )
            if not listing.ok:
                # Fail closed: when the host cannot say what exists, consumers could keep
                # a stale value while the store already changed.
                raise RuntimeError(
                    f"could not list containers "
                    f"({(listing.stderr or '').strip() or 'docker ps failed'}); "
                    f"restart by hand: {shlex.join(['docker', 'restart', *names])}"
                )
            existing = {line.strip() for line in listing.stdout.splitlines()}
            present = [name for name in names if name in existing]
            absent = [name for name in names if name not in existing]
            if absent:
                info(
                    f"{cls.service}: not created yet, not restarted: {', '.join(absent)}"
                )
            if not present:
                return
            info(
                f"{cls.service}: {len(changed)} secret value(s) changed; restarting {', '.join(present)}"
            )
            result = on_host(shlex.join(["docker", "restart", *present]))
            if not result.ok:
                # Fail closed (review on #648): consumers would keep running on the
                # previously rendered values while the store already changed.
                raise RuntimeError(
                    f"could not restart {', '.join(present)} after {', '.join(changed)} changed "
                    f"({(result.stderr or '').strip() or 'no output'})"
                )
            success(f"{cls.service}: restarted secret consumers: {', '.join(present)}")

        try:
            report = secrets_supply.apply(service, env_name, restart=restart)
        except Exception as exc:  # noqa: BLE001 - a supply failure must stop the deploy, not crash it
            error(f"{cls.service}: secret supply failed: {exc}")
            return False
        for note in report.notes:
            warning(f"{cls.service}: {note}")
        if not report.ok:
            error(
                f"{cls.service}: Vault still lacks required values: {', '.join(report.missing)}"
            )
            return False
        observed_changed.update(getattr(report, "changed", ()) or ())
        ok, store_changed = cls._ensure_shared_stores(c, env_name)
        if not ok:
            return False
        if store_changed:
            observed_changed.update(store_changed)
            restart(store_changed)
        if not cls._after_secret_supply(
            c, tuple(sorted(observed_changed)), env=env_name
        ):
            return False
        success(f"{cls.service}: secret supply ok ({report.summary()})")
        return True

    @classmethod
    def _ensure_shared_stores(
        cls, c: "Context", env_name: str
    ) -> tuple[bool, tuple[str, ...]]:
        """Provision shared Postgres/S3 stores declared by this service's App row."""
        if getattr(cls, "service", "") != "app":
            return True, ()
        e = cls._env_for(env_name)
        project = cls.project_name(e)
        try:
            from common.deploy.instance_names import app_row, instance_names

            row = app_row(f"{project}/{cls.service}")
        except (FileNotFoundError, KeyError, ValueError):
            return True, ()

        names = instance_names(row, env_name)
        on_host = cls._on_host(c, e)
        if row.stores.get("postgres") == "shared":
            from common.deploy.shared_stores import ensure_shared_postgres

            backend = cls.secrets_backend(env=env_name)
            try:
                password = (
                    backend.get("POSTGRES_PASSWORD")
                    or backend.get("TODO_POSTGRES_PASSWORD")
                    or ""
                )
            except Exception as exc:  # noqa: BLE001 - unreadable store must stop deploy
                error(
                    f"{project}/{cls.service}: cannot read Postgres password from Vault: {exc}"
                )
                return False, ()
            if not password:
                error(
                    f"{project}/{cls.service}: Vault lacks POSTGRES_PASSWORD for shared postgres"
                )
                return False, ()
            if not ensure_shared_postgres(
                c,
                env=env_name,
                pairs=[(names.database_role, names.database)],
                password=password,
                label=f"{project}/{cls.service}",
                on_host=on_host,
            ):
                return False, ()

        changed: list[str] = []
        if row.release_line is not None and getattr(cls, "storage", ()):
            from common.deploy.shared_stores import ensure_shared_s3_bucket

            overrides = cls.compose_env_overrides(
                env=env_name,
                domain=str(e.get("INTERNAL_DOMAIN") or ""),
                env_suffix=str(e.get("ENV_DOMAIN_SUFFIX") or ""),
            )
            for facet in cls.storage:
                bucket = overrides.get("S3_BUCKET") or facet.bucket or names.bucket
                ok, s3_changed = ensure_shared_s3_bucket(
                    c,
                    env=env_name,
                    bucket=bucket,
                    vault_project=project,
                    vault_service=cls.service,
                    on_host=on_host,
                    public_download=bool(getattr(facet, "public_download", False)),
                )
                if not ok:
                    return False, ()
                changed.extend(s3_changed)
        return True, tuple(sorted(set(changed)))

    @classmethod
    def _after_secret_supply(
        cls, c: "Context", changed: tuple[str, ...], *, env: str | None = None
    ) -> bool:
        """Hook called after apply_secret_supply updates the secret store."""
        return True

    @classmethod
    def _secret_consumer_containers(cls, e: dict) -> list[str]:
        names: list[str] = []
        for facet in getattr(cls, "secrets", ()) or ():
            for name in (facet.vault_agent_container, *facet.app_containers):
                names.append(name.replace("${ENV_SUFFIX}", e.get("ENV_SUFFIX", "")))
        return names

    @classmethod
    def _prepare_dirs(cls, c: "Context") -> bool:
        """Create data directories on VPS"""
        if missing := validate_env():
            error(f"Missing: {', '.join(missing)}")
            return False

        e = cls.env()
        try:
            data_path = cls.data_path_for_env(e)
        except ValueError as exc:
            error(str(exc))
            return False
        if not data_path:
            return True
        header(f"{cls.service} pre_compose", f"Preparing ({e['ENV']})")

        host = e["VPS_HOST"]
        run_with_status(
            c, f"ssh root@{host} 'mkdir -p {data_path}'", "Create directory"
        )
        run_with_status(
            c,
            f"ssh root@{host} 'chown -R {cls.uid}:{cls.gid} {data_path}'",
            "Set ownership",
        )
        run_with_status(
            c, f"ssh root@{host} 'chmod -R {cls.chmod} {data_path}'", "Set permissions"
        )
        # Re-assert service-managed sub-tree ownership AFTER the blanket chown above, so a
        # sub-island that must run as a different uid (e.g. op-ch ClickHouse = 101 inside
        # the uid-1000 openpanel tree) is not clobbered back to {cls.uid}. _prepare_dirs
        # runs on every sync (right before composing), so this must win every time.
        for subpath, (sub_uid, sub_gid) in cls.data_subpath_uids.items():
            run_with_status(
                c,
                f"ssh root@{host} 'mkdir -p {data_path}/{subpath} "
                f"&& chown -R {sub_uid}:{sub_gid} {data_path}/{subpath}'",
                f"Set ownership ({subpath} -> {sub_uid}:{sub_gid})",
            )
        return True

    @classmethod
    def pre_compose(cls, c: "Context") -> dict | None:
        """Prepare directories and ensure secrets exist in Vault.

        For vault-init pattern: secrets are fetched at container runtime,
        so we only ensure they exist and return VAULT_ADDR.
        """
        if not cls._prepare_dirs(c):
            return None

        e = cls.env()

        if not cls.ensure_runtime_secrets(c):
            return None
        if not getattr(c, "_secret_supply_applied", False):
            if not cls.apply_secret_supply(c, env=e.get("ENV")):
                return None

        # Return base env vars + VAULT_ADDR for vault-init pattern
        result = cls.compose_env_base(e)
        result["VAULT_ADDR"] = e.get("VAULT_ADDR", "http://vault:8200")

        env_vars("DOKPLOY ENV (vault-init)", result)
        success("pre_compose complete - vault-init will fetch secrets at runtime")
        info(
            "\nNote: AppRole creds (VAULT_ROLE_ID/VAULT_SECRET_ID) auto-configured via 'invoke vault.setup-approle'"
        )
        return result

    @classmethod
    def get_compose_content(cls, c: "Context") -> str:
        """Get compose file content. Default: read from compose_path."""
        try:
            with open(cls.compose_path, "r") as f:
                return f.read()
        except FileNotFoundError:
            error(f"Compose file not found at path: {cls.compose_path}")
            raise
        except OSError as exc:
            error(f"Failed to read compose file at '{cls.compose_path}': {exc}")
            raise

    @classmethod
    def stack_compose(cls, c: "Context") -> "StackCompose":
        """The source and the compiled text of this stack (infra2#1822).

        A plain compose file compiles to the same bytes. The deploy uploads and hashes
        ``compiled``, never ``source``.
        """
        from common.deploy.compose_compile import stack_from_text

        return stack_from_text(cls.compose_path, cls.get_compose_content(c))

    @classmethod
    def composing(cls, c: "Context", env_vars: dict[str, str]) -> str:
        """Deploy via the Dokploy API and return the composeId.

        A plain compose file uses the GitHub provider (``sourceType="github"``). A
        raw-eligible ``x-infra2`` stack uploads its compiled text (``sourceType="raw"``).
        An ``x-infra2`` stack that is not raw-eligible stops here, before any API call.
        """
        # Fail closed (#1438): a host-mounted file without its content fingerprint would
        # leave the old container running after a template change.
        missing = missing_mount_fingerprints(cls.compose_path, env_vars)
        if missing:
            raise ValueError(
                f"{cls.service}: composing() did not set mount fingerprint(s) "
                f"{', '.join(missing)}; the container would keep its old config file"
            )
        from common.deploy.dokploy_client import get_dokploy, ensure_project
        from common.core.constants import GITHUB_OWNER, GITHUB_REPO, GITHUB_BRANCH

        # Resolve branch dynamically to support deploying non-main commits/tags
        branch = cls._checkout_ref() or GITHUB_BRANCH

        e = cls.env()
        env_name = cls._require_env_name(e)
        stack = cls.stack_compose(c)
        source_type = stack.source_type
        header(
            f"{cls.service} composing",
            f"Deploying via Dokploy API ({'raw' if source_type == 'raw' else 'GitHub'})",
        )
        # Deploy via API
        # Priority: ENV > Class Attribute > Default "platform"
        project_name = cls.project_name(e)
        domain = e.get("INTERNAL_DOMAIN")
        host = f"cloud.{domain}" if domain else None

        client = get_dokploy(host=host)

        # Ensure project exists
        project_id, env_id = ensure_project(
            project_name,
            f"Platform services: {project_name}",
            host=host,
            env_name=env_name,
            require_env=env_name != "production",
        )
        if not env_id:
            error("Failed to get environment ID")
            raise ValueError("Failed to get environment ID")

        github_id = None
        if source_type == "github":
            github_id = client.get_github_provider_id()
            if not github_id:
                error(
                    "No GitHub provider configured in Dokploy. Please add one in Settings -> Git Providers."
                )
                raise ValueError("No GitHub provider found")

            info(f"Using GitHub provider: {github_id}")

        # Format env vars
        env_str = "\n".join(f"{k}={v}" for k, v in env_vars.items() if v is not None)

        # Check if compose already exists
        existing = client.find_compose_by_name(
            cls.service, project_name, env_name=env_name
        )

        # autoDeploy=False on every path. These services are deployed by the
        # iac-runner, which already does change detection via the content
        # config-hash gate (compose + env + mounted/build artifacts) — a more
        # precise "minimal restart" than Dokploy's path-based redeploy. Dokploy
        # defaults new composes to autoDeploy=true (with empty watchPaths =>
        # redeploy-on-every-push), which double-triggers with the iac-runner and
        # floods the single-concurrency deploy queue. Keep the iac-runner as the
        # single GitOps trigger; re-assert on update so a manual toggle can't
        # regress it.
        # Resolve the env that will actually be deployed (existing composes
        # preserve runtime creds like VAULT_ROLE_ID from Dokploy). The AppRole
        # fail-closed check moved BELOW the create/update block: creating the
        # compose RECORD triggers no deployment (autoDeploy=False everywhere),
        # and asserting before creation deadlocked every first-time
        # environment — sync refused to create the compose without creds while
        # vault.setup-approle had no compose to inject creds into (hit live on
        # truealpha/data_engine's production graduation, 2026-07-27). Order is
        # now: upsert record -> assert creds -> deploy.
        from common.deploy.dokploy_adapter import (
            source_snapshot,
            upsert_github_compose,
            upsert_raw_compose,
        )

        previous_source: dict | None = None
        if existing:
            compose_id = existing["composeId"]
            existing_record = client.get_compose(compose_id)
            existing_env = existing_record.get("env")
            effective_env = _preserve_runtime_env(env_str, existing_env)
            if existing_env is not None:
                previous_source = source_snapshot(existing_record)
        else:
            effective_env = env_str

        if source_type == "raw":
            compose_id = upsert_raw_compose(
                client,
                service_name=cls.service,
                project_name=project_name,
                env_id=env_id,
                compose_file=stack.compiled,
                effective_env=effective_env,
                existing=existing,
                raw_env_str=env_str,
                log_info=info,
            )
        else:
            compose_id = upsert_github_compose(
                client,
                service_name=cls.service,
                project_name=project_name,
                env_id=env_id,
                github_id=github_id,
                repository=GITHUB_REPO,
                owner=GITHUB_OWNER,
                branch=branch,
                compose_path=cls.compose_path,
                effective_env=effective_env,
                existing=existing,
                raw_env_str=env_str,
                log_info=info,
            )

        try:
            # Deploy
            # Fail closed BEFORE any deployment if an AppRole compose would ship
            # without its role/secret — the #257/#290 foot-gun where the
            # vault-agent crash-loops on "VAULT_ROLE_ID and VAULT_SECRET_ID are
            # required". The compose record now exists either way, so
            # `vault.setup-approle` has a target to inject into and its
            cls._assert_approle_creds_present(effective_env)

            # Prune stale Dokploy-attached domains before deployment.
            # If cls.subdomain is None (the service manages its own routing via compose.yaml Traefik labels, Infra-011.5)
            # or if the compose was adopted from a legacy name (e.g. minio -> s3), Dokploy DB may have domains
            # attached with a serviceName that no longer exists in compose.yaml. Dokploy validates domain attachments
            # during compose deployment and immediately aborts if any domain references a non-existent service.
            if cls.subdomain is None:
                cls._prune_stale_dokploy_domains(client, compose_id)

            # Configure domains BEFORE deploying compose so Dokploy includes domain
            # labels in a single pass (avoiding an expensive second redeploy).
            cls.ensure_compose_domains(client, compose_id, e)

            # Pull immutable ghcr.io images BEFORE acquiring the 1-way Dokploy lock so
            # slow GHCR transfers never stall unrelated deploys in BullMQ (#2386, #2400).
            cls._pre_pull_compose_images(c, stack, e, env_vars)

            info(f"Deploying compose {compose_id}...")
            cls._deploy_compose_with_record_check(client, compose_id)
        except Exception:
            if previous_source is not None:
                try:
                    client.update_compose(compose_id, **previous_source)
                except Exception as restore_exc:  # noqa: BLE001
                    warning(
                        f"Failed to restore previous compose source on {compose_id}: {restore_exc}"
                    )
            raise

        success(f"Deployed {cls.service} (composeId: {compose_id})")
        return compose_id

    @classmethod
    def ensure_compose_domains(
        cls, client: DokployClient, compose_id: str, e: dict[str, str]
    ) -> dict:
        """Ensure Dokploy-managed domains are configured BEFORE compose deployment."""
        from common.deploy.dokploy_adapter import (
            ensure_compose_domains as _ensure_domains,
        )

        return _ensure_domains(
            client,
            compose_id,
            env=e,
            subdomain=cls.subdomain,
            service_port=cls.service_port,
            service_name=cls.service_name,
            service_domain_fn=service_domain,
            log_info=info,
            log_warning=warning,
            log_success=success,
        )

    @classmethod
    def _checkout_ref(cls) -> str | None:
        """The ref Dokploy is told to check out: the highest release tag on HEAD, else HEAD's sha."""
        import subprocess
        from common.deploy.release_markers import RELEASE_TAG_RE, version_key

        try:
            points_at = subprocess.run(
                ["git", "tag", "--points-at", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None
        if points_at.returncode == 0 and points_at.stdout.strip():
            release_tags = [
                tag.strip()
                for tag in points_at.stdout.splitlines()
                if RELEASE_TAG_RE.fullmatch(tag.strip())
            ]
            if release_tags:
                return max(release_tags, key=version_key)

        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        return None

    @classmethod
    def _checkout_sha(cls, ref: str) -> str | None:
        """What `ref` resolves to here; None when this checkout cannot resolve it."""
        import subprocess

        try:
            result = subprocess.run(
                ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    # A deploy Dokploy reports done still has to leave the stack in service before it
    # is reported as a success (#629, #691, #698). Health checks that are still
    # starting get this long; a missing or exited container is a verdict at once.
    IN_SERVICE_DEADLINE_SECONDS = 180
    IN_SERVICE_INTERVAL_SECONDS = 5

    @classmethod
    def verify_in_service(cls, c: "Context", compose_id: str) -> str | None:
        """The containers the deploy left behind, not the record Dokploy wrote about it.

        Two proofs, read on the host over ssh (the same channel `check_service` and the
        secret-consumer restart use), both fail-closed:

        - identity: the compose project's checkout (`/etc/dokploy/compose/<appName>/code`)
          is at the ref this deploy pinned — a clone that failed after the record was
          created leaves prod on the previous code with a green receipt (#629);
        - service: every service the compose declares a healthcheck for has a running,
          not-unhealthy container. `Created` (a dependency never became healthy, #698),
          exited, restarting, or absent (#691) is a failure; `health: starting` is waited
          on up to IN_SERVICE_DEADLINE_SECONDS.

        Returns an error string to fail the deploy, None to pass. Skipped with a warning
        only when VPS_HOST is unset (no host to ask); a checkout that cannot resolve the
        ref it pinned fails, since the identity proof is then impossible.

        The identity proof holds only right after THIS checkout deployed the stack; a
        sync that skipped the deploy asks `verify_still_in_service` instead.

        A raw stack has no checkout. Its file labels change only with the Vault config or
        template, so once the containers settle it also proves they run this release's
        `CONFIGURATION_SHA256` (`_verify_raw_release_binding`, #1893).
        """
        try:
            stack = cls._stack_on_host(c, compose_id)
            if stack is None:
                return None
            identity_error = cls._verify_checkout_identity(stack)
            if identity_error:
                return identity_error
            container_error = cls._verify_containers_in_service(c, stack)
            if container_error or cls._raw_identity_labels() is None:
                return container_error
            return cls._verify_raw_release_binding(stack)
        except _StackUnobservable as exc:
            return str(exc)

    @classmethod
    def verify_still_in_service(
        cls,
        c: "Context",
        compose_id: str,
        compose: Mapping[str, Any] | None = None,
    ) -> str | None:
        """The service half of `verify_in_service`, for a stack sync did not redeploy.

        sync skips a stack whose runtime and source config identities match, so this
        release left it alone and Dokploy's checkout is at the ref of the stack's LAST
        deploy. The identity half would call that a stale clone and force a restart of
        every unchanged service on every release (#718). The config hash already covers
        the compose file, its build context and declared dependencies, so the older
        checkout holds the same inputs; what a skip still has to prove is that the
        containers are up (#691, #698) and that if the compose env records an
        `IAC_DEPLOY_REF` from a prior failed/interrupted sync, the on-disk checkout
        actually matches that recorded `IAC_DEPLOY_REF` (#1247).

        Returns an error string when the stack is not in service (sync redeploys it),
        None when it is. Raises when the host cannot be asked (no appName, `docker ps`
        failed): an unobservable stack is no evidence of a dead one, nor of a live one,
        so sync fails the service and does not skip or redeploy it (#1897).
        """
        stack = cls._stack_on_host(c, compose_id, compose=compose)
        if stack is None:
            return None
        container_error = cls._verify_containers_in_service(c, stack)
        if container_error:
            return container_error
        checkout_error = cls._verify_recorded_deploy_ref_checkout(
            stack, compose=compose
        )
        return checkout_error or cls._verify_newest_deployment_done(compose_id)

    @classmethod
    def _verify_newest_deployment_done(cls, compose_id: str) -> str | None:
        """Skip only when the newest Dokploy record is a success (#1439). A runner killed
        after it wrote the new hash leaves hash, checkout and old containers matching while
        Dokploy's deploy runs or failed. No record, or an unreadable list, keeps the skip."""
        from common.deploy.dokploy_adapter import get_compose_deployments
        from common.deploy.dokploy_client import get_dokploy
        from common.deploy.rollout import TERMINAL_SUCCESS_STATUSES

        domain = cls.env().get("INTERNAL_DOMAIN")
        client = get_dokploy(host=f"cloud.{domain}" if domain else None)
        records = get_compose_deployments(client, compose_id)
        if not records:
            return None
        newest = max(records, key=lambda r: str(r.get("createdAt") or ""))
        status = str(newest.get("status") or "").lower()
        if status in TERMINAL_SUCCESS_STATUSES:
            return None
        return f"the newest Dokploy deployment record is '{status}', not done"

    @classmethod
    def _verify_recorded_deploy_ref_checkout(
        cls,
        stack: _HostStack,
        compose: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Verify that on-disk checkout matches the compose's recorded IAC_DEPLOY_REF (#1247).

        Unlike `_verify_checkout_identity` (which compares against THIS runner's HEAD),
        this compares against the compose's own recorded `IAC_DEPLOY_REF` only when one
        is recorded on the remote compose env, catching half-applied syncs where
        `upsert_github_compose` updated `IAC_DEPLOY_REF` in Dokploy DB before git clone
        completed.

        A raw stack has no checkout, so `git rev-parse` always fails there and this check
        returned a silent None (#1893). A raw stack proves instead that its running
        containers carry the recorded `CONFIGURATION_SHA256`.
        """
        from common.deploy.dokploy_adapter import parse_remote_config_identity

        if cls._raw_identity_labels() is not None:
            return cls._verify_raw_release_binding(stack)
        e = cls.env()
        if compose is not None:
            existing: Mapping[str, Any] | None = compose
        else:
            try:
                existing = cls._find_remote_compose(e)
            except Exception:  # noqa: BLE001
                existing = None
        if not existing:
            return None
        recorded_ref = (
            parse_remote_config_identity(existing).get("deploy_ref") or ""
        ).strip()
        if not EXACT_COMMIT_RE.fullmatch(recorded_ref):
            return None
        code_dir = shlex.quote(f"/etc/dokploy/compose/{stack.project}/code")
        head = stack.run(f"git -C {code_dir} rev-parse HEAD")
        if not getattr(head, "ok", False):
            return None
        deployed_sha = (head.stdout or "").strip().lower()
        if (
            EXACT_COMMIT_RE.fullmatch(deployed_sha)
            and deployed_sha != recorded_ref.lower()
        ):
            return (
                f"Dokploy's checkout for {cls.service} is at {deployed_sha[:12]} "
                f"but compose env records IAC_DEPLOY_REF={recorded_ref[:12]} (#1247)"
            )
        return None

    @staticmethod
    def _on_host(c: "Context", e: dict) -> Callable[..., Any] | None:
        """Run one shell command on VPS_HOST over ssh; None without a host."""
        host = e.get("VPS_HOST")
        if not host:
            return None
        destination = shlex.quote(f"{e.get('VPS_SSH_USER') or 'root'}@{host}")
        control_path = f"/tmp/infra2-deployer-{os.getpid()}-%r@%h:%p"

        def on_host(command: str, *, in_stream: Any = None) -> Any:
            kwargs: dict[str, Any] = {"hide": True, "warn": True}
            if in_stream is not None:
                kwargs["in_stream"] = in_stream
            return c.run(
                f"ssh -o BatchMode=yes -o ControlMaster=auto -o ControlPersist=30 "
                f"-o ControlPath={control_path} {destination} {shlex.quote(command)}",
                **kwargs,
            )

        return on_host

    @classmethod
    def _stack_on_host(
        cls,
        c: "Context",
        compose_id: str,
        compose: Mapping[str, Any] | None = None,
    ) -> _HostStack | None:
        """Where the compose's containers run; None (with a warning) without VPS_HOST."""
        from common.deploy.dokploy_client import get_dokploy

        e = cls.env()
        on_host = cls._on_host(c, e)
        if on_host is None:
            warning(f"{cls.service}: VPS_HOST unset; skipping the in-service check")
            return None
        if compose is not None and "appName" in compose:
            record = compose
        else:
            domain = e.get("INTERNAL_DOMAIN")
            record = get_dokploy(
                host=f"cloud.{domain}" if domain else None
            ).get_compose(compose_id)
        project = str(record.get("appName") or "").strip()
        if not project:
            raise _StackUnobservable(
                f"Dokploy compose {compose_id} reports no appName; its containers cannot be found"
            )
        return _HostStack(host=e["VPS_HOST"], project=project, run=on_host)

    @classmethod
    def restart_dependents(cls, c: "Context", e: dict) -> list[str]:
        """Restart the containers that declared `restart_after` this service (#726).

        Called only after a sync that redeployed this service and proved it in service:
        a recreated Redis starts with an empty Lua script cache, and OpenPanel's
        api/worker (EVALSHA only) and the Authentik worker stay broken until restarted.
        The names come from the registry for this environment (`env_shared` dependents
        only in production), over the same ssh channel as the in-service check.

        A dependent that is not running has no stale connection to shed and is left
        alone (a first deploy of a fresh environment has none yet). Returns the
        containers restarted; raises when the host cannot list or restart them —
        the caller fails the sync, since a retry skips the now-unchanged stack.
        """
        from common.deploy.dependencies import service_key_from_path
        from common.core.registry import restart_after_containers

        service_id = service_key_from_path(cls.compose_path or "")
        if not service_id:
            return []  # not a registry service, so nothing can declare restart_after it
        env_name = e.get("ENV", "production")
        declared = restart_after_containers(
            service_id, env_name, e.get("ENV_SUFFIX") or ""
        )
        names = list(dict.fromkeys(n for group in declared.values() for n in group))
        if not names:
            return []
        by_hand = shlex.join(["docker", "restart", *names])
        on_host = cls._on_host(c, e)
        if on_host is None:
            raise RuntimeError(f"VPS_HOST unset; restart by hand: {by_hand}")
        listing = on_host(shlex.join(["docker", "ps", "--format", "{{.Names}}"]))
        if not listing.ok:
            raise RuntimeError(
                f"could not list running containers "
                f"({(listing.stderr or '').strip() or 'docker ps failed'}); "
                f"restart by hand: {by_hand}"
            )
        running = {line.strip() for line in listing.stdout.splitlines()}
        present = [name for name in names if name in running]
        idle = [name for name in names if name not in running]
        if idle:
            warning(
                f"{cls.service}: dependent(s) not running, not restarted: {', '.join(idle)}"
            )
        if not present:
            return []
        restart = on_host(shlex.join(["docker", "restart", *present]))
        if not restart.ok:
            raise RuntimeError(
                f"docker restart failed "
                f"({(restart.stderr or '').strip() or 'no output'}); "
                f"restart by hand: {shlex.join(['docker', 'restart', *present])}"
            )
        success(
            f"{cls.service}: restarted dependents after redeploy ({env_name}): "
            f"{', '.join(present)}"
        )
        return present

    @classmethod
    def _raw_identity_labels(cls) -> tuple[str, ...] | None:
        """The compiled identity labels of a raw stack; None for a github stack.

        A raw stack has no git checkout on the host: Dokploy wipes ``code/`` and writes
        ``code/docker-compose.yml`` from the record this deploy just updated (#1822).
        """
        from common.core.constants import REPO_ROOT
        from common.deploy.compose_compile import load_stack

        if not (REPO_ROOT / cls.compose_path).is_file():
            return None
        stack = load_stack(cls.compose_path)
        if stack.source_type != "raw":
            return None
        return tuple(sorted(set(_RAW_IDENTITY_LABEL_RE.findall(stack.compiled))))

    @classmethod
    def _verify_raw_identity(
        cls, stack: _HostStack, labels: tuple[str, ...]
    ) -> str | None:
        """Dokploy wrote this deploy's compiled compose for a raw stack (#1822).

        The git-HEAD proof of #629 cannot apply: there is no clone. A raw deploy first
        removes ``code/``, so a file that exists was written by a deploy, and the compiled
        identity labels (Vault agent config and template hashes) must be in it.
        """
        if not labels:
            # Fail closed: a raw stack without an x-vault sidecar compiles no identity
            # label, and a file that only exists proves nothing (review of #1892).
            return (
                f"{cls.service} is raw but its compiled compose has no identity label; "
                "Dokploy's raw file cannot be proven to be this deploy's"
            )
        path = f"/etc/dokploy/compose/{stack.project}/code/docker-compose.yml"
        got = stack.run(f"cat {shlex.quote(path)}")
        if not got.ok:
            return (
                f"Dokploy has no raw compose file for {cls.service} at {path}; "
                "the record reports done on a deploy that wrote nothing"
            )
        missing = [label for label in labels if label not in (got.stdout or "")]
        if missing:
            return (
                f"Dokploy's raw compose for {cls.service} lacks this deploy's identity "
                f"label(s) {', '.join(missing)}; the record reports done on another compose"
            )
        return None

    @classmethod
    def _read_on_host(
        cls,
        stack: _HostStack,
        command: str,
        what: str,
        tool: str,
        *,
        deadline: float | None = None,
    ) -> Any:
        """Run `command` on the host; a failed read is "not settled yet" (#1897 review).

        A one-off ssh failure must not fail the train. The read repeats every
        IN_SERVICE_INTERVAL_SECONDS until `deadline` (default: the first failure plus
        IN_SERVICE_DEADLINE_SECONDS). No successful read by then raises
        `_StackUnobservable` with the last stderr.
        """
        while True:
            result = stack.run(command)
            if result.ok:
                return result
            now = time.monotonic()
            if deadline is None:
                deadline = now + cls.IN_SERVICE_DEADLINE_SECONDS
            if now >= deadline:
                raise _StackUnobservable(
                    f"could not {what} {stack.project}'s containers on {stack.host}: "
                    f"{(result.stderr or '').strip() or f'{tool} failed'}"
                )
            time.sleep(cls.IN_SERVICE_INTERVAL_SECONDS)

    @classmethod
    def _verify_raw_release_binding(cls, stack: _HostStack) -> str | None:
        """The raw stack's running containers carry this release's config hash (#1893).

        The expected value is the compose env `CONFIGURATION_SHA256`. Before each caller
        runs, sync proves it equal to the local hash: `step_verify_and_finalize` after a
        deploy, and the skip condition before `verify_still_in_service`. Every running
        container that sets `CONFIGURATION_SHA256` must hold that value. No such
        container fails closed: nothing then binds the containers to the release.
        """
        import json

        expected = (cls.get_remote_config_hash() or "").strip()
        if not expected:
            return (
                f"{cls.service} is raw but its compose env records no "
                "CONFIGURATION_SHA256; its containers cannot be bound to a release"
            )
        listing = (
            "docker ps -q --filter "
            f"label=com.docker.compose.project={shlex.quote(stack.project)} "
            f"| xargs -r docker inspect --format {shlex.quote(RAW_ENV_INSPECT_FORMAT)}"
        )
        result = cls._read_on_host(stack, listing, "inspect", "docker inspect")
        carried: dict[str, str] = {}
        for line in (result.stdout or "").splitlines():
            name, _sep, env_json = line.strip().partition(" ")
            if not name or not env_json:
                continue
            try:
                env_list = json.loads(env_json)
            except ValueError:
                continue
            for item in env_list if isinstance(env_list, list) else ():
                key, sep, value = str(item).partition("=")
                if sep and key == "CONFIGURATION_SHA256":
                    carried[name.lstrip("/")] = value
        if not carried:
            return (
                f"no running container of {cls.service} sets CONFIGURATION_SHA256; "
                "the raw stack cannot be bound to this release"
            )
        stale = sorted(
            f"{name}={value[:12] or 'empty'}"
            for name, value in carried.items()
            if value != expected
        )
        if stale:
            return (
                f"{cls.service} containers run another release: {', '.join(stale)} "
                f"but the compose env records CONFIGURATION_SHA256={expected[:12]}"
            )
        return None

    @classmethod
    def _verify_checkout_identity(cls, stack: _HostStack) -> str | None:
        """Dokploy's checkout for the stack is at the ref this checkout pinned (#629).

        A raw stack has no checkout; it proves its identity from the compiled compose
        that Dokploy wrote (``_verify_raw_identity``)."""
        raw_labels = cls._raw_identity_labels()
        if raw_labels is not None:
            return cls._verify_raw_identity(stack, raw_labels)
        # Fail-closed: a checkout that cannot say what it pinned cannot prove what Dokploy
        # checked out, and that proof is the point (#629).
        pinned = cls._checkout_ref()
        expected_sha = cls._checkout_sha(pinned) if pinned else None
        if not pinned or not expected_sha:
            return (
                f"this checkout cannot resolve the ref it pinned for {cls.service} "
                f"({pinned or 'no tag or HEAD'}); Dokploy's checkout cannot be proven"
            )
        code_dir = shlex.quote(f"/etc/dokploy/compose/{stack.project}/code")
        head = stack.run(f"git -C {code_dir} rev-parse HEAD")
        deployed_sha = head.stdout.strip() if head.ok else ""
        if deployed_sha != expected_sha:
            return (
                f"Dokploy's checkout for {cls.service} is at "
                f"{deployed_sha[:12] or 'no readable HEAD'} but this deploy pinned "
                f"{pinned} ({expected_sha[:12]}); the record reports done on a stale clone"
            )
        return None

    @classmethod
    def _verify_containers_in_service(
        cls, c: "Context", stack: _HostStack
    ) -> str | None:
        """Every healthchecked service the compose declares has a running, healthy
        container; `health: starting` is waited on up to IN_SERVICE_DEADLINE_SECONDS."""
        from common.deploy.in_service import (
            DOCKER_PS_FORMAT,
            expected_running_services,
            format_health_log_tail,
            in_service_verdict,
            parse_docker_ps,
        )

        # The compiled text holds the vault-agent sidecar of an x-infra2 stack (#1822).
        expected = expected_running_services(cls.stack_compose(c).compiled)
        if not expected:
            return None
        listing = (
            "docker ps -a --filter "
            f"label=com.docker.compose.project={shlex.quote(stack.project)} "
            f"--format {shlex.quote(DOCKER_PS_FORMAT)}"
        )
        deadline = time.monotonic() + cls.IN_SERVICE_DEADLINE_SECONDS
        while True:
            result = cls._read_on_host(
                stack, listing, "list", "docker ps", deadline=deadline
            )
            observed = parse_docker_ps(result.stdout)
            verdict = in_service_verdict(expected, observed)
            if verdict.ok:
                success(f"{cls.service}: in service — {verdict.message}")
                return None
            if not verdict.settling or time.monotonic() >= deadline:
                details: list[str] = []
                for name in expected:
                    found = observed.get(name)
                    if found and found.health in ("unhealthy", "health: starting"):
                        inspect_cmd = (
                            "cid=$(docker ps -aq "
                            f"--filter label=com.docker.compose.project={shlex.quote(stack.project)} "
                            f"--filter label=com.docker.compose.service={shlex.quote(name)} | head -n 1); "
                            '[ -n "$cid" ] && docker inspect --format \'{{json .State.Health}}\' "$cid"'
                        )
                        try:
                            inspected = stack.run(inspect_cmd)
                        except (OSError, RuntimeError):
                            continue
                        tail = (
                            format_health_log_tail(inspected.stdout)
                            if inspected.ok
                            else ""
                        )
                        if tail:
                            details.append(f"{name} health log: {tail}")
                if details:
                    return f"{verdict.message}; {'; '.join(details)}"
                return verdict.message
            time.sleep(cls.IN_SERVICE_INTERVAL_SECONDS)

    @staticmethod
    def _compose_image_refs(
        compiled_yaml: str, env_vars: Mapping[str, Any]
    ) -> list[str]:
        """Resolve unique ghcr.io image references from compiled compose YAML."""
        if not compiled_yaml or not compiled_yaml.strip():
            return []
        try:
            doc = safe_load_text(yaml, compiled_yaml) or {}
        except Exception:  # noqa: BLE001
            return []
        services = doc.get("services") if isinstance(doc, dict) else None
        if not isinstance(services, dict):
            return []

        var_re = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-?]([^}]*))?\}")

        def _subst(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            raw = env_vars.get(name)
            if raw is not None and str(raw) != "":
                return str(raw)
            if (
                default is not None
                and not match.group(0).startswith(f"${{{name}:?")
                and not match.group(0).startswith(f"${{{name}?")
            ):
                return default
            return match.group(0)

        refs: list[str] = []
        seen: set[str] = set()
        for spec in services.values():
            if not isinstance(spec, dict):
                continue
            image = spec.get("image")
            if not isinstance(image, str) or not image.strip():
                continue
            resolved = var_re.sub(_subst, image.strip())
            if "${" in resolved or not resolved.startswith("ghcr.io/"):
                continue
            if resolved not in seen:
                seen.add(resolved)
                refs.append(resolved)
        return refs

    PRE_PULL_TIMEOUT_SECONDS = 180

    @classmethod
    def _pre_pull_compose_images(
        cls,
        c: "Context",
        stack: Any,
        env: Mapping[str, Any],
        env_vars: Mapping[str, Any],
    ) -> None:
        """Warm local Docker cache on VPS outside Dokploy's single-concurrency FIFO queue."""
        host = str(
            env.get("VPS_HOST")
            or os.environ.get("VPS_HOST")
            or os.environ.get("INFRA2_WATCHDOG_SSH_HOST")
            or ""
        ).strip()
        runner = getattr(c, "run", None)
        compiled = getattr(stack, "compiled", "")
        if not host or not callable(runner) or not isinstance(compiled, str):
            return
        merged_env = {**env, **env_vars}
        refs = cls._compose_image_refs(compiled, merged_env)
        if not refs:
            return
        pull_timeout = cls.PRE_PULL_TIMEOUT_SECONDS
        local_timeout = pull_timeout * 2 + 30
        with timed_step("deploy.pre_pull"):
            for ref in refs:
                qref = shlex.quote(ref)
                pull_cmd = f"timeout -k 10 {pull_timeout} docker pull {qref}"
                remote_cmd = (
                    f"docker image inspect {qref} >/dev/null 2>&1 || "
                    f"{pull_cmd} || (sleep 5 && {pull_cmd})"
                )
                try:
                    runner(
                        "ssh -o BatchMode=yes -o ConnectTimeout=10 "
                        "-o ServerAliveInterval=30 -o ServerAliveCountMax=3 "
                        f"root@{host} {shlex.quote(remote_cmd)}",
                        hide=True,
                        warn=True,
                        timeout=local_timeout,
                    )
                except Exception as exc:  # noqa: BLE001
                    warning(f"{cls.service}: pre-pull skipped for {ref} ({exc})")

    @classmethod
    def _deploy_compose_with_record_check(
        cls,
        client: Any,
        compose_id: str,
        *,
        timeout_seconds: int | None = None,
        interval_seconds: int | None = None,
    ) -> None:
        """Trigger deploy and fail fast if Dokploy does not record runtime work."""
        from common.deploy.queue import deployment_start_epoch
        from common.deploy.dokploy_adapter import (
            deploy_compose_with_record_check as _deploy_check,
        )

        _deploy_check(
            client,
            compose_id,
            timeout_seconds=cls._resolve_record_timeout(timeout_seconds),
            interval_seconds=cls._resolve_record_interval(interval_seconds),
            wait_fn=lambda c, cid, prev, to, iv, min_s: (
                cls._wait_for_new_deployment_record(
                    c, cid, prev, to, iv, min_started_at=min_s
                )
            ),
            start_epoch_fn=deployment_start_epoch,
            log_warning=warning,
        )

    @staticmethod
    def _deployment_ids(deployments: list[dict]) -> set[str]:
        from common.deploy.dokploy_adapter import deployment_ids

        return deployment_ids(deployments)

    @staticmethod
    def _get_compose_deployments(client: Any, compose_id: str) -> list[dict]:
        from common.deploy.dokploy_adapter import get_compose_deployments

        return get_compose_deployments(client, compose_id)

    @staticmethod
    def _started_before_trigger(deployment: dict, floor_epoch: float) -> bool:
        from common.deploy.queue import deployment_start_epoch
        from common.deploy.dokploy_adapter import started_before_trigger

        return started_before_trigger(
            deployment,
            floor_epoch,
            start_epoch_fn=deployment_start_epoch,
            clock_skew_tolerance=_CLOCK_SKEW_TOLERANCE_SECONDS,
        )

    _TERMINAL_SUCCESS_STATUSES = TERMINAL_SUCCESS_STATUSES

    @classmethod
    def _wait_for_new_deployment_record(
        cls,
        client: Any,
        compose_id: str,
        previous_ids: set[str],
        timeout_seconds: int,
        interval_seconds: int,
        *,
        min_started_at: float | None = None,
    ) -> bool:
        from common.deploy.queue import deployment_start_epoch
        from common.deploy.dokploy_adapter import wait_for_new_deployment_record

        return wait_for_new_deployment_record(
            client,
            compose_id,
            previous_ids,
            timeout_seconds,
            interval_seconds,
            min_started_at=min_started_at,
            start_epoch_fn=deployment_start_epoch,
            terminal_success_statuses=cls._TERMINAL_SUCCESS_STATUSES,
        )

    @classmethod
    def post_compose(cls, c: "Context", shared_tasks: Any) -> bool:
        """Verify deployment"""
        header(f"{cls.service} post_compose", "Verifying")
        result = shared_tasks.status(c)
        if result["is_ready"]:
            success(f"post_compose complete - {result['details']}")
            return True
        error("Verification failed", result["details"])
        return False

    @classmethod
    def _prune_stale_dokploy_domains(cls, client: Any, compose_id: str) -> None:
        from common.deploy.dokploy_adapter import prune_stale_dokploy_domains

        prune_stale_dokploy_domains(
            client, compose_id, log_info=info, log_warning=warning
        )

    @classmethod
    def _find_remote_compose(cls, e: dict[str, str]) -> dict | None:
        from common.deploy.dokploy_client import get_dokploy
        from common.deploy.dokploy_adapter import find_remote_compose
        from common.deploy.sync_pipeline import _COMPOSE_LOOKUP_CACHE

        env_name = e.get("ENV", "production")
        cache = _COMPOSE_LOOKUP_CACHE.get()
        cache_key = ("find_remote_compose", cls, env_name)
        if cache is not None and cache_key in cache:
            return cache[cache_key]

        client = get_dokploy()
        found = find_remote_compose(
            client,
            cls.service,
            cls.project_name(e),
            env_name=env_name,
        )
        if cache is not None and isinstance(found, dict):
            cache[cache_key] = found
            compose_id = found.get("composeId")
            if compose_id:
                cache[("get_compose", str(compose_id))] = found
        return found

    @classmethod
    def get_remote_config_identity(cls) -> dict[str, str | None]:
        from common.deploy.dokploy_adapter import parse_remote_config_identity

        existing = cls._find_remote_compose(cls.env())
        return parse_remote_config_identity(existing)

    @classmethod
    def get_remote_config_hash(cls) -> str | None:
        """Backward-compatible accessor for the runtime idempotence hash."""
        return cls.get_remote_config_identity()["runtime_hash"]

    @classmethod
    def _resolve_record_timeout(cls, timeout_seconds: int | None = None) -> int:
        return int(
            os.getenv(
                "DOKPLOY_DEPLOYMENT_RECORD_TIMEOUT_SECONDS",
                str(
                    timeout_seconds
                    if timeout_seconds is not None
                    else cls.deployment_record_timeout_seconds
                ),
            )
        )

    @classmethod
    def _resolve_record_interval(cls, interval_seconds: int | None = None) -> int:
        return int(
            os.getenv(
                "DOKPLOY_DEPLOYMENT_RECORD_INTERVAL_SECONDS",
                str(
                    interval_seconds
                    if interval_seconds is not None
                    else cls.deployment_record_interval_seconds
                ),
            )
        )

    @classmethod
    def _await_effective_config_hash(cls, expected_hash: str) -> str | None:
        from common.deploy.dokploy_adapter import await_effective_config_hash

        return await_effective_config_hash(
            cls.get_remote_config_hash,
            expected_hash,
            cls._resolve_record_timeout(),
            cls._resolve_record_interval(),
        )

    @classmethod
    def _assert_approle_creds_present(cls, effective_env: str) -> None:
        """Fail closed if this service's compose uses Vault AppRole auth but the
        env about to be deployed lacks role/secret creds.

        Prevents the #257/#290 foot-gun: an AppRole config change (token_file ->
        approle) lands without VAULT_ROLE_ID/VAULT_SECRET_ID, so the vault-agent
        crash-loops on "VAULT_ROLE_ID and VAULT_SECRET_ID are required" and the
        service never starts. Run `vault.setup-approle` first.
        """
        from common.deploy.compose_compile import load_stack
        from common.deploy.preflight import check_approle_creds

        # The compiled text holds the vault-agent sidecar of an x-infra2 stack.
        compose_text = load_stack(cls.compose_path).compiled
        missing = check_approle_creds(compose_text, effective_env)
        if missing:
            cred_missing = [
                key for key in ("VAULT_ROLE_ID", "VAULT_SECRET_ID") if key in missing
            ]
            if cred_missing:
                e = cls.env()
                raise ValueError(
                    f"{cls.service}: compose uses Vault AppRole auth but "
                    f"{', '.join(cred_missing)} is missing from the deploy env — the vault-agent "
                    "would crash-loop on 'VAULT_ROLE_ID and VAULT_SECRET_ID are required'. "
                    f"Run `DEPLOY_ENV={e['ENV']} invoke vault.setup-approle "
                    f"--project {cls.project_name(e)} --service {cls.service} --deploy` before "
                    "deploying."
                )
            if "VAULT_ADDR" in missing:
                raise ValueError(
                    f"{cls.service}: compose uses Vault AppRole auth but VAULT_ADDR is missing "
                    "from the deploy env — the vault-agent would hang reaching an empty Vault "
                    "address and the service would deadlock on its healthcheck. Set VAULT_ADDR "
                    "(e.g. http://vault:8200) on the compose/project env before "
                    "deploying."
                )

    @classmethod
    def compute_local_config_hash(cls, c: "Context", env_vars: dict[str, str]) -> str:
        """Compute hash of local compose + env vars + declared shared deps.

        Thin adapter: gather the compose/build-context/dependency files from disk (repo-relative
        labels) and delegate to the path-independent :func:`config_hash_from_items`. Declared
        cross-service dependencies are folded in so a change to a shared artifact this service
        bakes in (a contract, pinned config) flips its hash — keeping the iac-runner fan-out and
        the hash gate in agreement.
        """
        # CONFIGURATION_SHA256 comes from the compiled bytes (infra2#1822). A plain file
        # compiles to its own bytes, so its hash does not change.
        compose_content = cls.stack_compose(c).compiled
        return config_hash_from_items(
            compose_content,
            env_vars,
            _artifact_items_from_disk(cls.compose_path, compose_content),
            _dependency_items_from_disk(cls.compose_path),
        )

    @classmethod
    def validate_preflight_env(cls) -> list[str]:
        """Validate required environment variables."""
        return validate_env()

    @classmethod
    def service_id_from_path(cls) -> str | None:
        """Derive service identity key from compose_path."""
        from common.deploy.dependencies import service_key_from_path

        return service_key_from_path(cls.compose_path)

    @classmethod
    def build_service_identity(cls, service_id: str, env: str, deploy_ref: str) -> Any:
        """Construct ServiceIdentity for deployment boundary."""
        from common.core.service_identity import ServiceIdentity

        identity = ServiceIdentity.build(
            service_id,
            env,
            component=cls.service,
            service_name=cls.telemetry_service_name or cls.service,
            version=deploy_ref,
            iac_ref=deploy_ref,
        )
        _ = identity.deploy_env()
        return identity

    @classmethod
    def sync(cls, c: "Context", force: bool = False) -> dict:
        """Sync IaC state - update only if config changed.

        Returns:
            dict with keys: action (skipped|updated|created|failed), details
        """
        logger = ConsoleLogger(
            header=header,
            info=info,
            warning=warning,
            error=error,
            success=success,
        )
        pipeline = SyncPipeline(deployer=cls, context=c, force=force, logger=logger)
        return pipeline.run()

    @classmethod
    def verify_runtime_applied(
        cls, c: "Context", env_vars: dict[str, str]
    ) -> str | None:
        """Optional per-service check that the RUNNING container reflects the
        just-deployed config (not merely that Dokploy recorded the intended
        hash). Return an error string to fail the deploy, or None to pass.

        Default: no-op. Override in services where "recorded" can silently differ
        from "running" (e.g. env-literal changes Dokploy may not recreate on)."""
        return None


def make_tasks(deployer_cls: type[Deployer], shared_tasks: Any) -> dict:
    """Generate live invoke tasks (status and sync) for a deployer."""

    @task
    def status(c):
        """Check service status"""
        return shared_tasks.status(c)

    @task
    def sync(c, force=False):
        """Sync IaC state - deploy only if config changed.

        A FAILED action exits non-zero so the caller sees a real failure instead of a green
        "✅ sync completed". A 'skipped' action — incl. the deliberate fail-closed skip when
        the remote hash is unreadable — stays a success (exit 0).
        """
        result = deployer_cls.sync(c, force=force)
        if isinstance(result, dict) and result.get("action") == "failed":
            from invoke.exceptions import Exit

            raise Exit(
                f"{deployer_cls.service} sync failed: "
                f"{result.get('details', 'unknown')}",
                code=1,
            )
        return result

    return {
        "status": status,
        "sync": sync,
    }
