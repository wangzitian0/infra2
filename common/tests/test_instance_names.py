"""instance_names() gives the live names of each App (core.environments §4.8, #2245).

``live_mismatches()`` compares each derived name with the value in each file that holds
it today. It must be empty. With one exception removed, it must not be empty: so each
exception is real and used.
"""

from __future__ import annotations

import ast
import re
from urllib.parse import urlsplit

import pytest
import yaml

from common.core.environ import infra_domain
from common.core.stack_preset_facts import preset_attrs
from common.deploy import instance_names as names_module
from common.deploy.app_contract import APP_HOOKS_MANIFEST_PATH
from common.deploy.contract import SERVICES
from common.deploy.env_config import _PREVIEW_SERVICE_CONFIGS, app_compose_env_config
from common.deploy.instance_names import (
    EXCEPTIONS,
    REPO_ROOT,
    REPOS_YAML,
    AppRow,
    instance_names,
    load_app_rows,
    platform_database_names,
    platform_host_labels,
    validate_rows,
)
from common.security.registry import SERVICES as SECRET_SERVICES

# The directory of each owner (a service or an own store) of each App today.
OWNER_DIRS = {
    "finance_report": {
        "app": "finance_report/finance_report/10.app",
        "postgres": "finance_report/finance_report/01.postgres",
        "redis": "finance_report/finance_report/02.redis",
    },
    "truealpha": {
        "app": "truealpha/truealpha/10.app",
        "postgres": "truealpha/truealpha/01.postgres",
        "data_engine": "truealpha/truealpha/20.data_engine",
    },
}
FIXED = ("staging", "production")
ALIAS = "pr-7"


def _compose(owner_dir: str) -> dict:
    return yaml.safe_load(
        (REPO_ROOT / owner_dir / "compose.yaml").read_text(encoding="utf-8")
    )


def _deploy_tree(owner_dir: str) -> ast.Module:
    return ast.parse((REPO_ROOT / owner_dir / "deploy.py").read_text(encoding="utf-8"))


def _strings(tree: ast.AST) -> set[str]:
    return {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }


def _class_attr(tree: ast.AST, attr: str) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if (
                isinstance(target, ast.Name)
                and target.id == attr
                and isinstance(node.value, ast.Constant)
            ):
                return node.value.value
    return None


def _repositories() -> dict[str, dict]:
    data = yaml.safe_load(REPOS_YAML.read_text(encoding="utf-8"))
    return {entry["id"]: entry for entry in data["repositories"]}


def _deployer_data_path(base: str, project: str, names: object) -> str:
    """The data path that ``Deployer.data_path_for_env`` gives in the environment of ``names``."""
    from common.deploy.deployer import Deployer

    probe = type("_Probe", (Deployer,), {"data_path": base, "project": project})
    return probe.data_path_for_env({"ENV": names.env, "ENV_SUFFIX": names.suffix})


def live_mismatches() -> list[str]:
    """Each difference between a derived name and the value in a file that holds it."""
    out: list[str] = []
    repositories = _repositories()
    domain = infra_domain()

    def check(what: str, derived: object, live: object) -> None:
        if derived != live:
            out.append(f"{what}: derived {derived!r}, live {live!r}")

    for row in load_app_rows():
        app = row.id
        key = f"{app}/app"
        spec = SERVICES[key]
        owner = repositories[row.repository]["source"].rstrip("/").split("/")[-2]
        fixed = {env: instance_names(row, env, platform_domain=domain) for env in FIXED}
        preview = instance_names(row, "preview", ALIAS, platform_domain=domain)
        prod = fixed["production"]

        check(f"{app} service key", prod.service_key(), spec.key)
        check(
            f"{app} companions",
            tuple(prod.service_key(c) for c in row.companions),
            spec.companions,
        )
        check(
            f"{app} images",
            tuple(f"ghcr.io/{owner}/{i}" for i in row.images),
            spec.image_repositories,
        )
        check(
            f"{app} hooks manifest", prod.hooks_manifest_path, APP_HOOKS_MANIFEST_PATH
        )
        check(
            f"{app} preview compose",
            preview.dokploy_compose(),
            f"{_PREVIEW_SERVICE_CONFIGS[key].slug_prefix}-{ALIAS}",
        )
        check(
            f"{app} preview secrets id",
            {preview.preview_secrets_id},
            {
                s
                for s in _strings(_deploy_tree(OWNER_DIRS[app]["app"]))
                if s.endswith("/preview")
            },
        )

        health = repositories[row.repository]["health"]
        for env, names in fixed.items():
            check(
                f"{app} {env} host (repos.yaml health)",
                names.host,
                urlsplit(health[env]).hostname,
            )
            url = app_compose_env_config(key, env).app_url(domain=row.domain or domain)
            check(f"{app} {env} host (env_config)", names.host, urlsplit(url).hostname)

        app_strings = _strings(_deploy_tree(OWNER_DIRS[app]["app"]))
        for env, names in fixed.items():
            if names.bucket not in app_strings:
                out.append(
                    f"{app} {env} bucket {names.bucket!r} is not a literal of the App deploy.py"
                )

        secret_pairs = {(s.project, s.service) for s in SECRET_SERVICES}
        for owner_name, owner_dir in OWNER_DIRS[app].items():
            compose = _compose(owner_dir)
            containers = [
                s["container_name"]
                for s in compose["services"].values()
                if "container_name" in s
            ]
            vault_name = compose["x-infra2"]["vault"]["name"]
            is_store = owner_name in row.stores
            if (app, owner_name) not in secret_pairs:
                out.append(
                    f"{app} {owner_name}: no Vault service ({app}, {owner_name}) in common/security/registry.py"
                )
            for env, names in fixed.items():
                rendered = [
                    c.replace("${ENV_SUFFIX}", names.suffix) for c in containers
                ]
                check(
                    f"{app} {owner_name} {env} Vault Agent",
                    names.vault_agent_container(owner_name),
                    f"{vault_name}-vault-agent{names.suffix}",
                )
                if is_store:
                    check(
                        f"{app} {owner_name} {env} container",
                        [names.store_container(owner_name)],
                        rendered,
                    )
                    continue
                for live in rendered:
                    component = live.removesuffix(names.suffix).removeprefix(f"{app}-")
                    check(
                        f"{app} {owner_name} {env} container",
                        names.container(component),
                        live,
                    )
            if is_store:
                facts = preset_attrs(owner_name, app)
                check(
                    f"{app} {owner_name} probe",
                    prod.store_probe(owner_name),
                    facts["probes"][0].name,
                )
                for env, names in fixed.items():
                    check(
                        f"{app} {owner_name} {env} data path",
                        names.data_path(owner_name),
                        _deployer_data_path(facts["data_path"], app, names),
                    )
                continue

            tree = _deploy_tree(owner_dir)
            if owner_name != "app":
                for env, names in fixed.items():
                    check(
                        f"{app} {owner_name} {env} data path",
                        names.data_path(owner_name),
                        _deployer_data_path(_class_attr(tree, "data_path"), app, names),
                    )
            # Telemetry: each live service.name is the name of a component that runs here.
            components = {
                c.removesuffix("${ENV_SUFFIX}").removeprefix(f"{app}-")
                for c in containers
            }
            candidates = components | ({owner_name} if owner_name != "app" else set())
            live_names = {_class_attr(tree, "telemetry_service_name")}
            if owner_name == "app":
                live_names |= {
                    spec.identity_service_name,
                    spec.worker_identity_service_name,
                }
            for live in sorted(n for n in live_names if n):
                ok = any(
                    prod.telemetry_name(c) == live
                    and (
                        # A companion may carry one name for the whole service.
                        (owner_name != "app" and c == owner_name)
                        or prod.container(c)
                        in {x.replace("${ENV_SUFFIX}", "") for x in containers}
                    )
                    for c in sorted(candidates | {live.removeprefix(f"{row.dash}-")})
                    if not c.endswith("vault-agent")
                )
                if not ok:
                    out.append(
                        f"{app} {owner_name}: no component gives the telemetry name {live!r}"
                    )
            for probe in sorted(
                s
                for s in _strings(tree)
                if re.fullmatch(rf"{row.dash}-.+-(http|tcp)", s)
            ):
                component, kind = probe.removeprefix(f"{row.dash}-").rsplit("-", 1)
                check(f"{app} probe", prod.probe(component, kind), probe)
                if prod.container(component) not in {
                    x.replace("${ENV_SUFFIX}", "") for x in containers
                }:
                    out.append(
                        f"{app} probe {probe!r}: no container of component {component!r}"
                    )

        app_compose = _compose(OWNER_DIRS[app]["app"])
        check(
            f"{app} preview database",
            preview.preview_db_container,
            app_compose["x-infra2"]["preview"]["db_container"].replace(
                "${ENV_SUFFIX}", preview.suffix
            ),
        )
        text = (REPO_ROOT / OWNER_DIRS[app]["app"] / "compose.yaml").read_text(
            encoding="utf-8"
        )
        for router in sorted(
            set(
                re.findall(
                    r"traefik\.http\.routers\.([A-Za-z0-9_-]+)\$\{ENV_DOMAIN_SUFFIX\}\.rule",
                    text,
                )
            )
        ):
            route = router.removeprefix(f"{row.dash}-")
            check(f"{app} router", fixed["staging"].router(route), f"{router}-staging")

    signals = yaml.safe_load(
        (REPO_ROOT / "docs" / "ssot" / "watchdog-signals.yaml").read_text(
            encoding="utf-8"
        )
    )
    rows = {row.dash: row for row in load_app_rows()}
    for entry in signals["signals"] if isinstance(signals, dict) else signals:
        signal = str(entry.get("signal_id", ""))
        match = re.fullmatch(r"(production|staging)\.(.+)\.public-route", signal)
        if not match:
            continue
        env, name = match.groups()
        dash = next((d for d in rows if name.startswith(f"{d}-")), None)
        if dash is None:
            continue
        names = instance_names(rows[dash], env, platform_domain=domain)
        check(
            f"signal {signal}",
            names.watchdog_signal(name.removeprefix(f"{dash}-")),
            signal,
        )
    return out


def test_each_derived_name_equals_the_live_name() -> None:
    assert live_mismatches() == []


@pytest.mark.parametrize("key", sorted(EXCEPTIONS), ids=lambda k: "-".join(k))
def test_each_exception_is_needed(
    monkeypatch: pytest.MonkeyPatch, key: tuple[str, str, str]
) -> None:
    without = {k: v for k, v in EXCEPTIONS.items() if k != key}
    monkeypatch.setattr(names_module, "EXCEPTIONS", without)
    assert live_mismatches() != []


def test_the_app_table_keeps_the_rules() -> None:
    data = yaml.safe_load(REPOS_YAML.read_text(encoding="utf-8"))
    problems = validate_rows(
        load_app_rows(),
        repositories=[entry["id"] for entry in data["repositories"]],
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    assert problems == []


def _row(app_id: str, **kwargs: object) -> AppRow:
    fields = {
        "repository": "finance-report",
        "path": ".",
        "stores": {},
        "images": ("x",),
    }
    fields.update(kwargs)
    return AppRow(id=app_id, **fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("rows", "rule"),
    [
        ((_row("Finance"),), "rule 1"),
        ((_row("finance"), _row("finance_report")), "rule 2"),
        ((_row("platform_canary"),), "rule 3"),
        ((_row("authentik"),), "rule 3"),
        ((_row("report_staging"),), "rule 4"),
        ((_row("report_branch"),), "rule 4"),
        ((_row("x_pr_7"),), "rule 4"),
        ((_row("openpanel"),), "rule 4"),
        ((_row("a", host_label="b"), _row("b")), "rule 4"),
        ((_row("a", companions=("postgres",)),), "rule 5"),
    ],
)
def test_a_row_that_breaks_a_rule_is_refused(
    rows: tuple[AppRow, ...], rule: str
) -> None:
    problems = validate_rows(
        rows,
        repositories=["finance-report"],
        platform_labels={"openpanel"},
        platform_databases={"authentik"},
    )
    assert any(rule in p for p in problems), problems


@pytest.mark.parametrize(
    "component", ["postgres", "redis", "preview-db", "app-vault-agent"]
)
def test_a_reserved_component_has_no_container(component: str) -> None:
    names = instance_names(_row("a"), "staging", platform_domain="example.test")
    with pytest.raises(ValueError, match="reserved"):
        names.container(component)


@pytest.mark.parametrize(
    ("env", "alias"),
    [("preview", None), ("staging", "pr-7"), ("preview", "pr7"), ("dev", None)],
)
def test_the_coordinate_is_checked(env: str, alias: str | None) -> None:
    with pytest.raises(ValueError):
        instance_names(_row("a"), env, alias, platform_domain="example.test")


def test_a_canary_row_gets_the_names_of_the_ssot_example() -> None:
    row = _row(
        "todo_v4_15",
        repository="infra2-sdk",
        path="canary/todo",
        stores={"postgres": "shared", "redis": "shared"},
        release_line="v4.15",
    )
    staging = instance_names(row, "staging", platform_domain="zitian.party")
    production = instance_names(row, "production", platform_domain="zitian.party")
    assert production.host == "todo-v4-15.zitian.party"
    assert staging.host == "todo-v4-15-staging.zitian.party"
    assert (staging.database, staging.database_role) == ("todo_v4_15", "todo_v4_15_app")
    assert staging.vault_path() == "todo_v4_15/staging/app"
    assert staging.check_name("staging_gate") == "todo_v4_15/app:staging_gate"
    assert staging.hooks_manifest_path == "canary/todo/runtime-hooks.manifest.json"
    assert staging.bucket == "todo-v4-15-staging"
    assert staging.redis_prefix == "todo_v4_15:"
    # The slot v4-15 of platform/todo owns these names today: rules 3 and 4 refuse the row.
    problems = validate_rows(
        (row,),
        repositories=["infra2-sdk"],
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    assert any("rule 3" in p for p in problems) and any("rule 4" in p for p in problems)
