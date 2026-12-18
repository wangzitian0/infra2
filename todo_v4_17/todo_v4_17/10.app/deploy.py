"""Canary Todo v4.17 Application Deployer (infra2-sdk Canary App)."""

from __future__ import annotations

from types import SimpleNamespace

from invoke import task
from invoke.exceptions import Exit

from common.console import header, run_with_status, success
from common.core.environ import infra_domain
from common.core.facets import (
    ProbeFacet,
    PublicRouteFacet,
    SecretsFacet,
    SignalFacet,
    StorageFacet,
)
from common.deploy.deployer import Deployer, make_tasks
from common.deploy.env_config import otel_env
from common.observability.openpanel import openpanel_env


class AppDeployer(Deployer):
    """Canary Todo v4.17 Application Deployer on the standard App path."""

    service = "app"
    compose_path = "todo_v4_17/todo_v4_17/10.app/compose.yaml"
    upstream_manifests = ("canary/todo/env.manifest.json",)
    data_path = None
    secret_key = ""
    project = "todo_v4_17"
    subdomain = None
    service_port = 8000
    service_name = "app"
    telemetry_service_name = "todo-v4-17-app"
    health_path = "/health"
    # A new Canary line starts in Staging only, until its promotion (onboarding SOP).
    not_yet_in_production = True

    probes = (
        ProbeFacet(
            name="todo-v4-17-app-http",
            kind="http",
            target="http://todo_v4_17-app${ENV_SUFFIX}:8000/api/canary/status",
            expected="200",
            severity="error",
            timeout_seconds=15,
        ),
    )
    public_routes = (
        PublicRouteFacet(
            name="todo-v4-17-api-public-route",
            subdomain="todo-v4-17",
            path="/api/health",
            severity="error",
        ),
    )
    signals = (
        SignalFacet(
            tier="minute",
            type="alert",
            consecutive_failures=3,
            renotify_window_sec=0,
        ),
    )
    storage = (
        StorageFacet(
            bucket="todo-v4-17",
            lifecycle_days=0,
            versioning=False,
            encryption=True,
        ),
    )
    secrets = (
        SecretsFacet(
            service_id="todo_v4_17/app",
            compose_path="todo_v4_17/todo_v4_17/10.app/compose.yaml",
            vault_agent_container="todo_v4_17-app-vault-agent${ENV_SUFFIX}",
            app_containers=(
                "todo_v4_17-app${ENV_SUFFIX}",
                "todo_v4_17-worker${ENV_SUFFIX}",
            ),
            auth_method="approle",
        ),
        SecretsFacet(
            service_id="todo_v4_17/preview",
            compose_path="todo_v4_17/todo_v4_17/10.app/compose.yaml",
            vault_agent_container="todo_v4_17-app-vault-agent${ENV_SUFFIX}",
            app_containers=("todo_v4_17-app${ENV_SUFFIX}",),
            auth_method="approle",
        ),
    )

    @classmethod
    def compose_env_overrides(
        cls, *, env: str, domain: str, env_suffix: str
    ) -> dict[str, str]:
        """Set environment-scoped S3 bucket and Preview Authentik endpoint."""
        bucket = "todo-v4-17" if env in ("production", "prod") else "todo-v4-17-staging"
        overrides = {"S3_BUCKET": bucket}
        if env not in ("production", "prod", "staging"):
            overrides["AUTHENTIK_ENDPOINT"] = (
                "http://platform-authentik-server-staging:9000/-/health/live/"
            )
        return overrides

    @classmethod
    def compose_env_base(cls, env: dict | None = None) -> dict[str, str]:
        """Include OpenPanel, browser OTLP, and bucket overrides."""
        e = env or cls.env()
        base = super().compose_env_base(e)
        deploy_env = base.get("ENV") or e.get("ENV") or "production"
        domain = str(e.get("INTERNAL_DOMAIN") or infra_domain())
        base.update(openpanel_env(deploy_env, app="todo_v4_17", domain=infra_domain()))
        base.update(otel_env(domain=domain))
        base.update(
            cls.compose_env_overrides(
                env=deploy_env,
                domain=domain,
                env_suffix=str(base.get("ENV_DOMAIN_SUFFIX") or ""),
            )
        )
        return base

    @classmethod
    def _after_secret_supply(
        cls, c, changed: tuple[str, ...], *, env: str | None = None
    ) -> bool:
        """Idempotently ensure Authentik proxy provider + embedded outpost on fixed deploys."""
        from common.deploy.authentik_sso import ensure_canary_sso_app

        e = cls._env_for(env)
        deploy_env = env or e.get("ENVIRONMENT") or e.get("ENV") or "production"
        return ensure_canary_sso_app(
            service_id="todo_v4_17/app",
            display_line="v4.17",
            env_name=str(deploy_env),
            env_map=e,
            port=cls.service_port,
        )


@task
def sso_setup(c):
    """Register Canary Todo v4.17 in Authentik SSO."""
    from common.deploy.instance_names import app_row, instance_names

    env = AppDeployer.env()
    deploy_env = env.get("ENVIRONMENT") or env.get("ENV") or "production"
    internal_domain = env.get("INTERNAL_DOMAIN") or infra_domain()
    names = instance_names(
        app_row("todo_v4_17/app"), deploy_env, platform_domain=internal_domain
    )
    domain_suffix = "" if deploy_env == "production" else f"-{deploy_env}"
    app_name = f"Canary Todo v4.17{(' (' + domain_suffix.lstrip('-') + ')') if domain_suffix else ''}"
    app_slug = f"todo-v4-17{domain_suffix}"
    # Authentik rejects underscores in URL hostnames; forward_single routes via Traefik labels.
    internal_host = names.container("app").replace("_", "-")

    header("Todo v4.17 SSO Setup", f"Registering {names.host} in Authentik")
    for cmd, label in (
        ("invoke authentik.shared.create-root-token", "Ensure Root Token"),
        ("invoke authentik.shared.setup-admin-group", "Ensure Admin Group"),
        (
            f"invoke authentik.shared.create-proxy-app "
            f"--name='{app_name}' "
            f"--slug='{app_slug}' "
            f"--external-host='https://{names.host}' "
            f"--internal-host='{internal_host}' "
            f"--port=8000",
            "Create SSO Application",
        ),
    ):
        res = run_with_status(c, cmd, label)
        if not res.ok:
            raise Exit(code=1)
    success("Todo v4.17 SSO setup complete")


_tasks = make_tasks(AppDeployer, SimpleNamespace())
status = _tasks["status"]
sync = _tasks["sync"]
