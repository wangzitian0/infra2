"""Infra-009: deploy_v2 contract proof (the 5-axis coordinate).

Proves the SSOT core.environments §4.7 predicates over the existing Infra-009 axes:
the five axes, sub_domain pinning for staging/prod, preview multi-instance addressing
(reusing preview_alias), and the env_shared rules.
"""

from __future__ import annotations

import pytest

from common.deploy.contract import (
    SERVICES,
    DeployTarget,
    ServiceSpec,
    default_version_ref,
    deploy_type_spec,
    make_deploy_target,
    make_target,
    resolve_deploy_type_for_ref,
    service_spec,
    sub_domain_for,
    validate_deploy_target,
    validate_iac_ref_form,
)

SHA_A = "a" * 40
SHA_B = "b" * 40

REPORT = SERVICES["finance_report/app"]
# Synthetic specs to exercise the env_shared / backing branches that the
# seed registry does not yet contain (those services join when the front door unifies).
SIGNOZ = ServiceSpec("platform/signoz", "signoz", web_facing=True, env_shared=True)
REPORT_PG = ServiceSpec("finance_report/postgres", "report-pg", web_facing=False)


def _target(service, env, code=SHA_A, iac=SHA_B, **alias):
    return make_deploy_target(
        service=service, env=env, code_version=code, iac_ref=iac, **alias
    )


# --- sub_domain derivation / pinning --------------------------------------


def test_staging_prod_sub_domain_pinned_by_env():
    assert _target("finance_report/app", "prod").sub_domain == "report"
    assert _target("finance_report/app", "staging").sub_domain == "report-staging"


def test_sub_domain_for_reuses_env_config_and_preview_alias():
    assert sub_domain_for(REPORT, "prod") == "report"
    assert sub_domain_for(REPORT, "staging") == "report-staging"
    assert (
        sub_domain_for(REPORT, "preview", alias_kind="branch", alias_value="main")
        == "report-branch-main"
    )


# --- preview multi-instance addressing ------------------------------------


def test_preview_slots():
    t = _target(
        "finance_report/app", "preview", alias_kind="branch", alias_value="main"
    )
    assert t.env == "preview" and t.sub_domain == "report-branch-main"


@pytest.mark.parametrize(
    "sub_domain",
    [
        "report-pr-5",  # retired alias kind (#2321)
        "report-main",
        "report-branch-",
        "report-branch_main",
        "report-branch-Main",
    ],
)
def test_a_preview_sub_domain_must_be_a_branch_slot(sub_domain):
    validate_deploy_target(
        DeployTarget(
            "finance_report/app", "preview", "report-branch-main", SHA_A, SHA_B
        ),
        REPORT,
    )
    with pytest.raises(ValueError, match="not a valid preview slot"):
        validate_deploy_target(
            DeployTarget("finance_report/app", "preview", sub_domain, SHA_A, SHA_B),
            REPORT,
        )


def test_preview_requires_alias():
    with pytest.raises(ValueError, match="preview requires an alias"):
        _target("finance_report/app", "preview")


def test_preview_rejects_bad_alias_value():
    with pytest.raises(ValueError, match="needs a branch name"):
        _target("finance_report/app", "preview", alias_kind="branch", alias_value="a b")
    with pytest.raises(ValueError, match="unknown preview kind"):
        _target("finance_report/app", "preview", alias_kind="pr", alias_value=5)
    with pytest.raises(ValueError, match="unknown preview kind"):
        _target(
            "finance_report/app", "preview", alias_kind="commit", alias_value="1ab32d5"
        )
    with pytest.raises(ValueError, match="unknown preview kind"):
        _target("finance_report/app", "preview", alias_kind="tag", alias_value="v1.2.3")
    with pytest.raises(ValueError, match="unknown preview kind"):
        _target(
            "finance_report/app", "preview", alias_kind="canary", alias_value="preview"
        )


# --- sha shapes ------------------------------------------------------------


def test_code_version_and_iac_ref_must_be_sha():
    with pytest.raises(ValueError, match="code_version"):
        _target("finance_report/app", "prod", code="main")
    with pytest.raises(ValueError, match="iac_ref"):
        _target("finance_report/app", "prod", iac="v1.2.3")


def test_shas_are_lowercased():
    t = _target("finance_report/app", "prod", code="A" * 40, iac="B" * 40)
    assert t.code_version == SHA_A and t.iac_ref == SHA_B


# --- service registry ------------------------------------------------------


def test_unknown_service_rejected():
    with pytest.raises(ValueError, match="unknown service"):
        _target("platform/nope", "prod")


def test_service_spec_lookup():
    assert service_spec("finance_report/app").base_subdomain == "report"


def test_app_service_declares_image_artifact_dependencies():
    assert service_spec("finance_report/app").image_repositories == (
        "ghcr.io/wangzitian0/finance_report-backend",
        "ghcr.io/wangzitian0/finance_report-frontend",
    )


# --- env_shared (validate_deploy_target directly) ---------------------------


def test_env_shared_rejects_non_prod():
    validate_deploy_target(
        DeployTarget("platform/signoz", "prod", "signoz", SHA_A, SHA_B), SIGNOZ
    )
    with pytest.raises(ValueError, match="prod-only"):
        validate_deploy_target(
            DeployTarget("platform/signoz", "staging", "signoz-staging", SHA_A, SHA_B),
            SIGNOZ,
        )


def test_no_preview_instance_error_not_masked_by_missing_alias():
    # A env_shared service has no preview slot at all. sub_domain_for must
    # report THAT (the real, unfixable reason) rather than failing first on a missing
    # alias_kind — which a caller could never satisfy anyway.
    with pytest.raises(ValueError, match="no preview instances"):
        sub_domain_for(SIGNOZ, "preview")  # alias_kind omitted on purpose
    with pytest.raises(ValueError, match="is prod-only"):
        validate_deploy_target(
            DeployTarget(
                "platform/signoz", "preview", "signoz-branch-main", SHA_A, SHA_B
            ),
            SIGNOZ,
        )


def test_backing_service_pins_like_stack_not_routed():
    assert REPORT_PG.web_facing is False
    validate_deploy_target(
        DeployTarget(
            "finance_report/postgres", "staging", "report-pg-staging", SHA_A, SHA_B
        ),
        REPORT_PG,
    )


def test_wrong_subdomain_for_env_rejected():
    with pytest.raises(ValueError, match="requires sub_domain"):
        validate_deploy_target(
            DeployTarget("finance_report/app", "prod", "report-staging", SHA_A, SHA_B),
            REPORT,
        )


# --- serialization ---------------------------------------------------------


# --- deploy type discriminant ---------------------------------------------


def test_unknown_deploy_type_rejected():
    with pytest.raises(ValueError, match="unknown deploy type"):
        deploy_type_spec("prod-but-typo")


def test_type_first_derives_env_and_sub_domain():
    # `type` is the input; env + sub_domain are DERIVED (env is no longer a separate axis).
    t = make_target(
        "staging", service="finance_report/app", version=SHA_A, iac_ref=SHA_B
    )
    assert (t.env, t.sub_domain) == ("staging", "report-staging")
    p = make_target("prod", service="finance_report/app", version=SHA_A, iac_ref=SHA_B)
    assert (p.env, p.sub_domain) == ("prod", "report")


def test_type_first_preview_aliases():
    t = make_target(
        "preview/branch",
        service="finance_report/app",
        version=SHA_A,
        iac_ref=SHA_B,
        alias_value="main",
    )
    assert t.env == "preview"
    assert t.sub_domain == "report-branch-main"


@pytest.mark.parametrize("retired_type", ["preview/commit", "preview/tag", "canary"])
def test_retired_preview_deploy_types_are_rejected(retired_type):
    with pytest.raises(ValueError, match="unknown deploy type"):
        deploy_type_spec(retired_type)


def test_validate_iac_ref_form_rejects_sha_for_preview():
    validate_iac_ref_form("preview/branch", "branch")
    validate_iac_ref_form("preview/branch", "tag")
    with pytest.raises(ValueError, match="Dokploy cannot clone a bare sha"):
        validate_iac_ref_form("preview/branch", "sha")


@pytest.mark.usefixtures("finance_report_attached")
def test_default_version_ref_reads_repos_yaml(tmp_path):
    repos_dir = tmp_path / "harness"
    repos_dir.mkdir()
    (repos_dir / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.51\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.83\n",
        encoding="utf-8",
    )
    assert default_version_ref("finance_report/app", repo_root=tmp_path) == "v0.2.51"
    assert default_version_ref("truealpha/app", repo_root=tmp_path) == "v0.2.83"
    assert default_version_ref("platform/redis", repo_root=tmp_path) is None


@pytest.mark.parametrize("deploy_type", ["staging", "prod"])
def test_alias_value_rejected_for_fixed_envs(deploy_type):
    # only the fixed envs (staging/prod) carry no alias value — passing one is a caller
    # mistake, rejected rather than silently ignored (keeps the union surface fail-closed).
    with pytest.raises(ValueError, match="takes no alias_value"):
        make_target(
            deploy_type,
            service="finance_report/app",
            version=SHA_A,
            iac_ref=SHA_B,
            alias_value=7,
        )


def test_gates_are_not_re_declared_on_the_type():
    # CF1: requires_staging_first lives on the env (single source), not on the type spec —
    # so the type cannot drift from the env it derives from.
    assert not hasattr(deploy_type_spec("prod"), "requires_staging_first")
    assert not hasattr(deploy_type_spec("prod"), "requires_review")


def test_type_is_fail_closed_like_the_axes():
    # an unknown type never reaches a backend (same fail-closed contract as the axes)
    with pytest.raises(ValueError):
        make_target("staging", service="nope/svc", version=SHA_A, iac_ref=SHA_B)


def test_to_dict():
    assert _target("finance_report/app", "prod").to_dict() == {
        "service": "finance_report/app",
        "env": "prod",
        "sub_domain": "report",
        "code_version": SHA_A,
        "iac_ref": SHA_B,
    }


def test_platform_specs_are_derived_from_service_registry():
    # Infra-013: every non-bespoke service is DERIVED from its deploy.py
    # (service_registry), never hand-copied. env_shared must equal the Deployer's
    # declared value. Bespoke SERVICES entries (finance_report/app; truealpha/app since
    # #500) win over their service_registry Deployer registration — see
    # deploy_contract._iac_pinned_specs' "the app's bespoke spec wins" comment. A bespoke
    # service can still have a (now-dormant, for deploy_v2 purposes) Deployer class
    # registered, e.g. truealpha's AppDeployer, so it's fine for a SERVICES key to also
    # appear in the registry.
    from common.core.registry import service_attrs

    from common.deploy.contract import SERVICES, all_service_keys, service_spec

    reg = service_attrs()
    assert set(all_service_keys()) == set(reg) | set(SERVICES)
    for sid, meta in reg.items():
        if sid in SERVICES:
            continue
        spec = service_spec(sid)
        assert spec.iac_pinned is True
        assert spec.env_shared == meta.env_shared  # derived, not a parallel hand-list


def test_truealpha_app_carries_the_data_engine_as_its_companion():
    """truealpha#712: the data engine is promoted by the same request as the app, so a
    release can no longer leave it behind. Every companion must itself be a deployable
    service the runner knows (iac_pinned), or the receiver would dispatch into a void."""
    from common.deploy.contract import service_spec

    spec = service_spec("truealpha/app")
    assert spec.companions == ("truealpha/data_engine",)
    for companion in spec.companions:
        assert service_spec(companion).iac_pinned is True
    assert service_spec("finance_report/app").companions == ()


def test_preview_capability_is_the_config_registry():
    # T3a (#1647): Preview capability is membership of the config registry, nothing else.
    import dataclasses

    from common.deploy.env_config import (
        _PREVIEW_SERVICE_CONFIGS,
        preview_service_config,
    )

    assert "supports_preview" not in {f.name for f in dataclasses.fields(ServiceSpec)}
    assert "todo_v4_16/app" in _PREVIEW_SERVICE_CONFIGS
    for key in _PREVIEW_SERVICE_CONFIGS:
        assert preview_service_config(key) is _PREVIEW_SERVICE_CONFIGS[key]
        service_spec(key)  # every registered unit is a known service
    with pytest.raises(ValueError, match="no preview config registered"):
        preview_service_config("platform/redis")


def test_preview_type_resolution():
    assert resolve_deploy_type_for_ref("preview", "main").key == "preview/branch"
    assert resolve_deploy_type_for_ref("preview", SHA_A).key == "preview/branch"
    assert resolve_deploy_type_for_ref("staging", "v1.2.3").key == "staging"
    with pytest.raises(ValueError, match="does not accept a 'tag' version_ref"):
        resolve_deploy_type_for_ref("preview", "v1.2.3")
    # The pull-request forms are not deploy refs.
    for retired in ("pr-42", "42"):
        with pytest.raises(ValueError, match="unrecognized deploy ref"):
            resolve_deploy_type_for_ref("preview", retired)


@pytest.mark.parametrize("deploy_type", ["preview", "preview/branch"])
def test_every_preview_type_checks_its_version_ref(deploy_type):
    for ref in (None, "", "main", SHA_A):
        assert resolve_deploy_type_for_ref(deploy_type, ref).key == "preview/branch"
    with pytest.raises(ValueError, match="unrecognized deploy ref"):
        resolve_deploy_type_for_ref(deploy_type, "typo-branch")
    with pytest.raises(ValueError, match="does not accept a 'tag' version_ref"):
        resolve_deploy_type_for_ref(deploy_type, "v1.2.3")


def test_service_spec_artifact_source_and_companion_inheritance():
    assert service_spec("finance_report/app").artifact_source == "app"
    assert service_spec("truealpha/app").artifact_source == "app"
    assert service_spec("truealpha/data_engine").artifact_source == "app"
    assert service_spec("platform/alerting").artifact_source == "infra2"
    assert service_spec("platform/redis").artifact_source == "infra2"
