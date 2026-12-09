"""Tests for the per-env deploy config (the env axis, finance_report#883 P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from common.deploy import env_config as ec

ROOT = Path(__file__).resolve().parents[2]


def test_staging_config():
    cfg = ec.env_config("staging")
    assert cfg.env_suffix == "-staging"
    assert cfg.data_default == "staging"
    assert cfg.gates_prod is True
    assert cfg.requires_staging_first is False
    app_cfg = ec.app_compose_env_config("finance_report/app", "staging")
    assert (
        app_cfg.app_url(domain="zitian.party") == "https://report-staging.zitian.party"
    )


def test_prod_config():
    cfg = ec.env_config("prod")
    assert cfg.env_suffix == ""
    assert cfg.data_default == "prod"  # prod is always real prod data
    assert cfg.requires_staging_first is True
    app_cfg = ec.app_compose_env_config("finance_report/app", "prod")
    assert app_cfg.app_url(domain="zitian.party") == "https://report.zitian.party"


def test_production_alias_is_normalized_to_prod():
    cfg = ec.env_config("production")
    assert cfg.name == "prod"
    assert cfg == ec.env_config("prod")

    app_cfg = ec.app_compose_env_config("truealpha/app", "production")
    assert app_cfg.name == "prod"
    assert app_cfg == ec.app_compose_env_config("truealpha/app", "prod")

    target = ec.app_compose_target("truealpha/app", "production")
    assert target.env == "prod"
    assert target == ec.app_compose_target("truealpha/app", "prod")


def test_preview_is_dynamic_and_defaults_to_staging_data():
    cfg = ec.env_config("preview")
    assert cfg.dynamic is True
    assert cfg.data_default == "staging"  # non-prod default (operator choice)
    app_cfg = ec.app_compose_env_config("finance_report/app", "preview")
    assert (
        app_cfg.app_url(domain="zitian.party", number=42)
        == "https://report-pr-42.zitian.party"
    )


def test_a_bare_env_config_has_no_app_url():
    # The URL comes from the App row. The env regime has none.
    with pytest.raises(ValueError, match="has no App URL"):
        ec.env_config("staging").app_url(domain="zitian.party")


def test_unknown_env_raises():
    with pytest.raises(ValueError, match="unknown deploy env"):
        ec.env_config("qa")


# --- app_compose_targets (#524, #2245): the Dokploy names of each App compose -------


def test_app_compose_targets_name_each_app_in_staging_and_prod():
    # The module holds no compose id: a target is the Dokploy names only.
    assert ec.app_compose_targets() == (
        ec.ComposeTarget(
            service="finance_report/app",
            env="staging",
            project_name="finance_report",
            compose_name="app",
            dokploy_env_name="staging",
        ),
        ec.ComposeTarget(
            service="finance_report/app",
            env="prod",
            project_name="finance_report",
            compose_name="app",
            dokploy_env_name="production",
        ),
        ec.ComposeTarget(
            service="truealpha/app",
            env="staging",
            project_name="truealpha",
            compose_name="app",
            dokploy_env_name="staging",
        ),
        ec.ComposeTarget(
            service="truealpha/app",
            env="prod",
            project_name="truealpha",
            compose_name="app",
            dokploy_env_name="production",
        ),
        ec.ComposeTarget(
            service="todo_v4_15/app",
            env="staging",
            project_name="todo_v4_15",
            compose_name="app",
            dokploy_env_name="staging",
        ),
        ec.ComposeTarget(
            service="todo_v4_15/app",
            env="prod",
            project_name="todo_v4_15",
            compose_name="app",
            dokploy_env_name="production",
        ),
    )


def test_app_compose_target_refuses_preview_and_a_service_that_is_not_an_app():
    # Preview is per-PR: it has no fixed compose.
    with pytest.raises(ValueError, match="per-PR dynamic env"):
        ec.app_compose_target("finance_report/app", "preview")
    # Only the service "app" of an App row has a target.
    with pytest.raises(ValueError, match="no compose target for service"):
        ec.app_compose_target("platform/redis", "staging")
    with pytest.raises(ValueError, match="no compose target for service"):
        ec.app_compose_target("finance_report/postgres", "staging")


# --- preview alias model (multi-alias preview env) -------------------------------


def test_preview_alias_branch_main():
    a = ec.preview_alias("branch", "main")
    assert a.kind == "branch"
    assert a.value == "main"
    assert a.alias == "branch-main"  # uniform <kind>-<value>, no bare special case
    assert a.env_suffix == "-branch-main"
    assert a.domain_suffix == "-branch-main"
    assert a.compose_name == "finance-report-preview-branch-main"
    assert a.deployment_environment == "branch-main"
    assert a.app_url(domain="zitian.party") == "https://report-branch-main.zitian.party"


def test_preview_alias_branch_defaults_to_main():
    assert ec.preview_alias("branch").alias == "branch-main"


def test_preview_alias_pr():
    a = ec.preview_alias("pr", 5)
    assert a.alias == "pr-5"
    assert a.env_suffix == "-pr-5"
    assert a.compose_name == "finance-report-preview-pr-5"
    assert a.deployment_environment == "pr-5"
    assert a.app_url(domain="zitian.party") == "https://report-pr-5.zitian.party"


def test_preview_alias_pr_accepts_string_value():
    assert ec.preview_alias("pr", "42").alias == "pr-42"


@pytest.mark.parametrize("bad", ["0", "-3", "abc", "", "1.5"])
def test_preview_alias_pr_rejects_non_positive_int(bad):
    with pytest.raises(ValueError, match="positive PR number"):
        ec.preview_alias("pr", bad)


@pytest.mark.parametrize("retired", ["commit", "tag", "canary", "release"])
def test_preview_alias_unknown_or_retired_kind_raises(retired):
    with pytest.raises(ValueError, match="unknown preview kind"):
        ec.preview_alias(retired, "v1.0.0")


def test_preview_aliases_are_unique_per_kind_value():
    # the coexisting kinds must never collide on suffix / compose name
    names = {
        ec.preview_alias("branch", "main").compose_name,
        ec.preview_alias("pr", 5).compose_name,
    }
    assert len(names) == 2


def test_preview_alias_is_frozen():
    a = ec.preview_alias("pr", 5)
    with pytest.raises(Exception):
        a.alias = "pr-6"  # type: ignore[misc]


def test_app_compose_env_config_rejects_unregistered_service():
    with pytest.raises(
        ValueError, match="no compose target for service 'unregistered_service'"
    ):
        ec.app_compose_env_config("unregistered_service", "staging")
    with pytest.raises(
        ValueError, match="no compose target for service 'platform/redis'"
    ):
        ec.app_compose_env_config("platform/redis", "staging")


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_truealpha_app_url_is_the_host_that_the_deployer_routes(environment):
    """One hostname, one formula. ``AppDeployer.compose_env_overrides`` computes APP_HOST
    (the Traefik Host() rule). The URL that the health gate, the serving query and
    NEXT_PUBLIC_APP_URL use must name the same host (production: the bare domain)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "truealpha_app_deploy_for_env_config",
        ROOT / "truealpha/truealpha/10.app/deploy.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    domain = module.AppDeployer.domain
    assert domain == "truealpha.club"
    cfg = ec.app_compose_env_config("truealpha/app", environment)
    routed = module.AppDeployer.compose_env_overrides(
        env=environment, domain=domain, env_suffix=cfg.env_suffix
    )["APP_HOST"]
    assert cfg.app_url(domain=domain) == f"https://{routed}"


def test_cors_allowed_origins_includes_truealpha():
    origins = ec.cors_allowed_origins("zitian.party")
    assert "https://truealpha.club" in origins
    assert "https://truealpha-staging.truealpha.club" in origins
    assert "https://truealpha-branch-main.truealpha.club" in origins
    assert "https://truealpha-pr-*.truealpha.club" in origins
    assert "https://truealpha.zitian.party" not in origins
    assert "https://truealpha-staging.zitian.party" not in origins
    assert "https://todo-v4-15-staging.zitian.party" in origins
    assert "https://todo-v4-14-staging.zitian.party" in origins
    assert "https://todo-staging.zitian.party" not in origins
    assert "https://report-canary-preview.zitian.party" not in origins
    assert "https://report-commit-*.zitian.party" not in origins
