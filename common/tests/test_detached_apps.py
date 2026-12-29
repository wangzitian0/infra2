"""A detached App keeps its stack, probes and backups, and is not read or released."""

from __future__ import annotations

from common.backup.verification import load_backup_inventory
from common.core import constants
from common.core.registry import service_attrs
from common.deploy import app_manifest_verify, preview_train
from common.deploy.instance_names import load_app_rows
from common.deploy.reconcile_iac_inputs import (
    SOURCE_HASH_FORMULA_PATHS,
    build_plan,
    load_app_release_tags,
)
from common.observability.portal_apps import application_items
from common.observability.probe_specs import render_public_route_spec_text

SERVICE = "finance_report/app"


def test_finance_report_has_no_source_pin_preview_or_manifest_check() -> None:
    assert constants.DETACHED_APPS == {"finance_report"}
    for mapping in (constants.APP_SOURCES, constants.APP_SDK_LOCKS):
        assert SERVICE not in mapping
        assert "truealpha/app" in mapping
    assert "finance_report" not in constants.PROJECT_REPOS
    assert SERVICE not in load_app_release_tags()
    assert SERVICE not in preview_train.preview_apps()
    assert SERVICE not in app_manifest_verify.VERIFIED_SERVICES


def test_the_fallback_without_repos_yaml_detaches_it_too() -> None:
    """The alerting image has no harness/repos.yaml and uses the defaults."""
    for mapping in (constants._DEFAULT_APP_SOURCES, constants._DEFAULT_APP_SDK_LOCKS):
        assert SERVICE not in mapping
        assert "truealpha/app" in mapping
    assert SERVICE not in constants._DEFAULT_APP_REPO_ID_TO_SERVICE.values()


def test_no_change_of_an_app_release_input_selects_it() -> None:
    plan = build_plan(
        [
            "finance_report/finance_report/10.app/compose.yaml",
            "harness/repos.yaml",
            "uv.lock",
        ]
    )
    assert SERVICE not in plan.selected
    assert SERVICE not in plan.staging_services
    assert SERVICE not in plan.prod_services
    assert SERVICE not in plan.app_release_tags
    assert "not iac_pinned" in plan.ignored[SERVICE]


def test_the_train_deploys_none_of_its_services() -> None:
    """A detached App has no smoke of its own, so a deploy of its stack would be proved by
    another App: the train leaves the stack as it runs."""
    plan = build_plan(
        [
            "finance_report/finance_report/01.postgres/compose.yaml",
            "finance_report/finance_report/02.redis/compose.yaml",
            SOURCE_HASH_FORMULA_PATHS[0],
        ]
    )
    for service in ("finance_report/postgres", "finance_report/redis"):
        assert service not in plan.services
        assert "detached App" in plan.ignored[service]
    assert {"truealpha/postgres", "platform/portal"} <= set(plan.services)


def test_the_running_stack_stays_watched_backed_up_and_listed() -> None:
    """To remove any of these is a retirement, not a detach."""
    assert "finance_report" in {row.id for row in load_app_rows()}
    assert SERVICE in service_attrs()
    backed_up = {entry.service_id for entry in load_backup_inventory()}
    assert {"finance_report/postgres", "finance_report/redis"} <= backed_up
    for environment in ("staging", "production"):
        assert SERVICE in render_public_route_spec_text(environment, "zitian.party")
    items = application_items(internal_domain="zitian.party", domain_suffix="")
    assert "report.zitian.party" in str(items)
