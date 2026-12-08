"""Todo service deployment — the Canary Infrastructure Verification Tool."""

from __future__ import annotations

import time

from pathlib import Path
from types import SimpleNamespace

from invoke import task
from invoke.exceptions import Exit
from common.common import check_service
from common.deploy.routing import CANARY_SLOT

from common.console import error, header, info, run_with_status, success
from common.deploy.canary_pin import (
    CanarySlot,
    canary_todo_facets,
    load_canary_slots,
    primary_canary_slot,
)
from common.deploy.deployer import Deployer, make_tasks
from common.deploy.shared_stores import (
    PG_ATTEMPTS as _SHARED_PG_ATTEMPTS,
    PG_CONNECTION_LIMIT as _SHARED_PG_CONNECTION_LIMIT,
    PG_RETRY_SECONDS as _SHARED_PG_RETRY_SECONDS,
    ensure_shared_postgres,
    redact_password as _redact_shared_password,
    shared_postgres_sql,
)
from common.deploy.step_timing import timed_step
from common.core.constants import APP_HEALTH_PATH
from common.core.facets import SignalFacet


def _active_slots() -> tuple[CanarySlot, ...]:
    return load_canary_slots()


class TodoDeployer(Deployer):
    service = "todo"
    compose_path = "platform/30.todo/compose.yaml"
    data_path = ""

    subdomain = None
    service_port = 8000
    canary_slot = CANARY_SLOT
    secret_key = ""
    # Canary proves live git_sha on every main push (#1635).
    redeploy_on_ref_change = True

    backups = ()

    # Each slot emits OTEL_SERVICE_NAME=platform-todo-<slot> and SERVICE_VERSION=vX.Y.Z.
    telemetry_service_name = "platform-todo"

    signals = (
        SignalFacet(
            tier="minute",
            type="alert",
            consecutive_failures=3,
            renotify_window_sec=0,
        ),
    )

    TODO_PG_ROLE = "todo_app"
    PG_ATTEMPTS = _SHARED_PG_ATTEMPTS
    PG_RETRY_SECONDS = _SHARED_PG_RETRY_SECONDS
    TODO_PG_CONNECTION_LIMIT = _SHARED_PG_CONNECTION_LIMIT

    @classmethod
    def compose_env_base(cls, env: dict | None = None) -> dict[str, str]:
        """Include OpenPanel client settings and browser OTLP endpoint alongside base env."""
        from common.core.environ import infra_domain
        from common.deploy.env_config import otel_env
        from common.observability.openpanel import openpanel_env

        e = env or cls.env()
        base = super().compose_env_base(e)
        domain = str(e.get("INTERNAL_DOMAIN") or infra_domain())
        base.update(openpanel_env(base["ENV"], domain=infra_domain()))
        base.update(otel_env(domain=domain))
        return base

    @classmethod
    def todos_storage_sql(
        cls,
        password: str,
        *,
        slots: tuple[CanarySlot, ...] | None = None,
    ) -> str:
        """Idempotent SQL for the roles, the slot databases and the owner of their objects."""
        active = _active_slots() if slots is None else slots
        pairs = [(cls.TODO_PG_ROLE, "postgres")] + [
            (s.pg_role, s.database) for s in active
        ]
        return shared_postgres_sql(
            pairs, password, connection_limit=cls.TODO_PG_CONNECTION_LIMIT
        )

    @staticmethod
    def redact_password(text: str, password: str) -> str:
        """Remove password literals and SQL PASSWORD clauses before printing."""
        return _redact_shared_password(text, password)

    @classmethod
    def _ensure_todo_postgres_role(cls, c, env: str | None = None) -> bool:
        """Create or refresh the Canary roles and slot databases in platform Postgres."""
        e = cls.env()
        backend = cls.secrets_backend(env=env)
        try:
            password = backend.get("TODO_POSTGRES_PASSWORD")
        except Exception as exc:  # noqa: BLE001 - an unreadable store is a deploy failure
            error(
                f"{cls.service}: cannot read TODO_POSTGRES_PASSWORD from Vault: {exc}"
            )
            return False
        if not password:
            error(
                f"{cls.service}: Vault holds no TODO_POSTGRES_PASSWORD; run the secret supply first"
            )
            return False
        active = _active_slots()
        pairs = [(cls.TODO_PG_ROLE, "postgres")] + [
            (s.pg_role, s.database) for s in active
        ]
        return ensure_shared_postgres(
            c,
            env=env,
            pairs=pairs,
            password=password,
            label=cls.service,
            attempts=cls.PG_ATTEMPTS,
            retry_seconds=cls.PG_RETRY_SECONDS,
            env_dict=e,
            sleep_fn=time.sleep,
            error_fn=error,
            info_fn=info,
        )

    @classmethod
    def _after_secret_supply(
        cls, c, changed: tuple[str, ...], *, env: str | None = None
    ) -> bool:
        """Provision Postgres role when TODO_POSTGRES_PASSWORD changes (#2193)."""
        if "TODO_POSTGRES_PASSWORD" not in changed:
            return True
        with timed_step("secrets.postgres_role"):
            return cls._ensure_todo_postgres_role(c, env=env)

    @classmethod
    def composing(cls, c, env_vars: dict[str, str]) -> str:
        """Provision Postgres roles, then deploy (`sync` skips pre_compose)."""
        env_name = env_vars.get("ENV") or cls.env().get("ENV")
        with timed_step("deploy.postgres_role"):
            if not cls._ensure_todo_postgres_role(c, env=env_name):
                raise RuntimeError(
                    f"{cls.service}: failed to provision Postgres role {cls.TODO_PG_ROLE}"
                )
        return super().composing(c, env_vars)

    @classmethod
    def pre_compose(cls, c) -> dict | None:
        """Ensure secrets and Postgres role before manual compose."""
        result = super().pre_compose(c)
        if result is None:
            return None
        env_name = result.get("ENV") or cls.env().get("ENV")
        with timed_step("secrets.postgres_role"):
            if not cls._ensure_todo_postgres_role(c, env=env_name):
                return None
        return result


TodoDeployer.service_name, TodoDeployer.probes, TodoDeployer.secrets = (
    canary_todo_facets(Path(__file__).resolve().parents[2])
)


@task
def sso_setup(c):
    """Register Canary Todo in Authentik SSO (One-time or idempotent)"""
    from common.deploy.routing import derive_preview_coordinates
    from infra2_sdk.config import resolve_tier

    env = TodoDeployer.env()
    internal_domain = env.get("INTERNAL_DOMAIN")

    if not internal_domain:
        error("Missing INTERNAL_DOMAIN")
        raise Exit(code=1)

    tier = resolve_tier(env.get("ENVIRONMENT") or env.get("ENV") or "production")
    coords = derive_preview_coordinates("todo", tier, base_domain=internal_domain)
    suffix = coords.env_suffix
    domain_suffix = coords.env_domain_suffix
    todo_url = coords.preview_url
    primary = primary_canary_slot()
    internal_host = f"{primary.container_prefix}{suffix}"
    app_name = f"Canary Todo{(' (' + domain_suffix.lstrip('-') + ')') if domain_suffix else ''}"
    app_slug = f"canary-todo{domain_suffix}"

    header("Todo SSO Setup", f"Registering {todo_url} in Authentik")

    res = run_with_status(
        c, "invoke authentik.shared.create-root-token", "Ensure Root Token"
    )
    if not res.ok:
        raise Exit(code=1)

    res = run_with_status(
        c, "invoke authentik.shared.setup-admin-group", "Ensure Admin Group"
    )
    if not res.ok:
        raise Exit(code=1)

    cmd = (
        f"invoke authentik.shared.create-proxy-app "
        f"--name='{app_name}' "
        f"--slug='{app_slug}' "
        f"--external-host='{todo_url}' "
        f"--internal-host='{internal_host}' "
        f"--port=8000"
    )
    res = run_with_status(c, cmd, "Create SSO Application")
    if not res.ok:
        raise Exit(code=1)

    success("Todo SSO setup complete")


def _check_status(c):
    """Check local todo canary status."""
    return check_service(
        c,
        primary_canary_slot().container_prefix,
        f"python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000{APP_HEALTH_PATH}')\"",
    )


_tasks = make_tasks(TodoDeployer, SimpleNamespace(status=_check_status))
status = _tasks["status"]
sync = _tasks["sync"]
