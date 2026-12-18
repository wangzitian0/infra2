"""Structural SSOT tests for App registries, upstream manifests, and observability discovery (#1504)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
import yaml

from common.core import constants, registry
from common.deploy import app_contract
from common.deploy.instance_names import app_layers, load_app_rows
from common import observability_dashboards as obs

ROOT = Path(__file__).resolve().parents[2]


def _app_table_sources() -> dict[str, str]:
    """``<id>/app`` -> repository slug: each App row with the ``source`` of its repository."""
    repos = yaml.safe_load((ROOT / "harness" / "repos.yaml").read_text("utf-8"))
    slug = {
        repo["id"]: repo["source"].removeprefix("https://github.com/")
        for repo in repos["repositories"]
    }
    return {f"{row.id}/app": slug[row.repository] for row in load_app_rows()}


def test_app_sources_derives_dynamically_from_repos_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When harness/repos.yaml adds a 4th app `alpha_lab`, _load_app_sources_from_repos_yaml
    includes it automatically without editing common/core/constants.py."""
    # harness/repos.yaml gives the sources; they must cover each row of harness/apps.yaml.
    table_sources = _app_table_sources()
    assert table_sources["finance_report/app"] == "wangzitian0/finance_report"
    assert table_sources["truealpha/app"] == "wangzitian0/truealpha"
    assert constants.APP_SOURCES == table_sources
    assert constants.APP_REPO_ID_TO_SERVICE == {
        "finance-report": "finance_report/app",
        "truealpha": "truealpha/app",
    }

    synthetic_repos_yaml = tmp_path / "repos.yaml"
    synthetic_repos_yaml.write_text(
        (ROOT / "harness" / "repos.yaml").read_text(encoding="utf-8")
        + "\n  - id: alpha-lab\n"
        + "    checkout: remote\n"
        + "    role: external-application\n"
        + "    source: https://github.com/wangzitian0/alpha_lab\n"
        + "    release_tag: v0.1.0\n",
        encoding="utf-8",
    )
    derived = constants._load_app_sources_from_repos_yaml(synthetic_repos_yaml)
    assert derived == {**table_sources, "alpha_lab/app": "wangzitian0/alpha_lab"}
    assert constants._load_app_repo_id_to_service(synthetic_repos_yaml) == {
        "finance-report": "finance_report/app",
        "truealpha": "truealpha/app",
        "alpha-lab": "alpha_lab/app",
    }

    # Also supports the compact `repos:` mapping shape
    compact_yaml = tmp_path / "compact_repos.yaml"
    compact_yaml.write_text(
        "repos:\n"
        "  alpha_lab:\n"
        "    repo: wangzitian0/alpha_lab\n"
        "    release_tag: v0.1.0\n",
        encoding="utf-8",
    )
    assert constants._load_app_sources_from_repos_yaml(compact_yaml) == {
        "alpha_lab/app": "wangzitian0/alpha_lab",
    }

    # Pure-stdlib fallback when PyYAML is absent (e.g. in stdlib-only lint CI jobs)
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert (
        constants._load_app_sources_from_repos_yaml(ROOT / "harness" / "repos.yaml")
        == constants.APP_SOURCES
    )
    assert constants._load_app_sources_from_repos_yaml(synthetic_repos_yaml) == derived
    assert constants._load_app_sources_from_repos_yaml(compact_yaml) == {
        "alpha_lab/app": "wangzitian0/alpha_lab",
    }


def test_app_upstream_manifests_derives_from_service_registry() -> None:
    """APP_UPSTREAM_MANIFESTS is derived from ServiceMeta.upstream_manifests across all
    registered App services in common/core/registry.py and harness/repos.yaml."""
    attrs = registry.service_attrs()
    derived = app_contract._derive_app_upstream_manifests(attrs)
    assert derived == app_contract.APP_UPSTREAM_MANIFESTS
    # The upstream manifest of a Canary row is the env manifest under the `path` of the row.
    canary_rows = {
        row.id: ((f"{row.id}/app", f"{row.path}/env.manifest.json"),)
        for row in load_app_rows()
        if row.release_line
    }
    assert canary_rows
    assert derived == {
        "finance_report": (
            ("finance_report/app", "common/runtime/required-env.generated.json"),
        ),
        "truealpha": (
            ("truealpha/app", "apps/app-web/required-env.manifest.json"),
            ("truealpha/app", "apps/llm-service/required-env.generated.json"),
            ("truealpha/data_engine", "apps/data-engine/required-env.generated.json"),
        ),
        **canary_rows,
    }

    # Every App project in PROJECT_REPOS is represented in APP_UPSTREAM_MANIFESTS
    assert set(constants.PROJECT_REPOS) <= set(app_contract.APP_UPSTREAM_MANIFESTS)

    # Adding a synthetic ServiceMeta with upstream_manifests automatically populates the map
    synthetic_meta = registry.ServiceMeta(
        service_id="alpha_lab/app",
        layer="alpha_lab",
        service="app",
        env_shared=False,
        subdomain=None,
        service_port=3000,
        service_name="web",
        telemetry_service_name="alpha-lab-app",
        telemetry_component="app",
        project="alpha_lab",
        upstream_manifests=("apps/alpha-lab/required-env.generated.json",),
    )
    extended = app_contract._derive_app_upstream_manifests(
        {**attrs, "alpha_lab/app": synthetic_meta}
    )
    assert extended["alpha_lab"] == (
        ("alpha_lab/app", "apps/alpha-lab/required-env.generated.json"),
    )


def test_observability_files_are_dynamically_discovered_from_service_dirs(
    tmp_path: Path,
) -> None:
    """DASHBOARD_FILES and ALERT_RULES_FILES are dynamically discovered from service
    directories without static tuple edits."""
    assert obs._discover_alert_rules_files(ROOT) == obs.ALERT_RULES_FILES
    assert obs._discover_dashboard_files(ROOT) == obs.DASHBOARD_FILES
    # Each App row ships both files; the discovery follows the order of the App table.
    apps = tuple(app_layers())
    assert apps[:2] == ("finance_report", "truealpha")
    assert tuple(
        p.relative_to(ROOT).as_posix() for p in obs.ALERT_RULES_FILES
    ) == tuple(f"{app}/{app}/observability/alert_rules.json" for app in apps)
    assert tuple(p.relative_to(ROOT).as_posix() for p in obs.DASHBOARD_FILES) == (
        *(f"{app}/{app}/observability/dashboard.json" for app in apps),
        "platform/12.alerting/observability/dashboard.json",
        "platform/12.alerting/dashboard.json",
    )

    # Synthetic service directory with observability/{dashboard,alert_rules}.json is discovered
    new_service_obs = tmp_path / "platform" / "40.synthetic" / "observability"
    new_service_obs.mkdir(parents=True)
    new_dash = new_service_obs / "dashboard.json"
    new_rules = new_service_obs / "alert_rules.json"
    new_dash.write_text("{}", encoding="utf-8")
    new_rules.write_text("{}", encoding="utf-8")

    app_service_obs = tmp_path / "apps" / "24.alpha_lab" / "observability"
    app_service_obs.mkdir(parents=True)
    app_dash = app_service_obs / "dashboard.json"
    app_rules = app_service_obs / "alert_rules.json"
    app_dash.write_text("{}", encoding="utf-8")
    app_rules.write_text("{}", encoding="utf-8")

    assert obs._discover_dashboard_files(tmp_path) == (new_dash, app_dash)
    assert obs._discover_alert_rules_files(tmp_path) == (new_rules, app_rules)


def test_ast_guard_no_hardcoded_observability_file_tuples() -> None:
    """AST guard: ALERT_RULES_FILES, DASHBOARD_FILES, APP_SOURCES, and APP_UPSTREAM_MANIFESTS
    must be derived via helper calls rather than static tuple/dict literals."""
    obs_tree = ast.parse(
        (ROOT / "common" / "observability_dashboards.py").read_text(encoding="utf-8")
    )
    for node in obs_tree.body:
        target_names: list[str] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_names = [node.target.id]
            value = node.value
        if "ALERT_RULES_FILES" in target_names or "DASHBOARD_FILES" in target_names:
            assert isinstance(value, ast.Call), (
                f"{target_names} must be derived via a discovery call, got {ast.dump(value)}"
            )

    const_tree = ast.parse(
        (ROOT / "common" / "core" / "constants.py").read_text(encoding="utf-8")
    )
    derived_constants = {
        "APP_SOURCES",
        "APP_REPO_ID_TO_SERVICE",
    }
    seen_derived: set[str] = set()
    for node in const_tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in derived_constants
        ):
            seen_derived.add(node.target.id)
            assert isinstance(node.value, ast.Call), (
                f"{node.target.id} must be derived via a loader call in common/core/constants.py"
            )
    assert seen_derived == derived_constants

    reconcile_tree = ast.parse(
        (ROOT / "common" / "deploy" / "reconcile_iac_inputs.py").read_text(
            encoding="utf-8"
        )
    )
    for node in reconcile_tree.body:
        target_names = []
        val = None
        if isinstance(node, ast.Assign):
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            val = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_names = [node.target.id]
            val = node.value
        for forbidden in ("APP_REPO_ID_TO_SERVICE",):
            assert forbidden not in target_names, (
                f"{forbidden} must be imported from common.core.constants, not redefined in reconcile_iac_inputs.py"
            )
        if "LOCAL_SERVICE_HOOK_MANIFESTS" in target_names:
            assert isinstance(val, ast.Call), (
                "LOCAL_SERVICE_HOOK_MANIFESTS must be derived via _discover_local_service_hook_manifests()"
            )
