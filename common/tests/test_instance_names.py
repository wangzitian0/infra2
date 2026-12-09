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
from common.core.registry import all_services, domain_for_service
from common.core.stack_preset_facts import preset_attrs
from common.deploy import instance_names as names_module
from common.deploy.compose_compile import VAULT_SIDECAR, compile_stack
from common.deploy.app_contract import app_hooks_manifest_path
from common.deploy.deployer import load_deployer_class
from common.deploy.env_config import (
    _PREVIEW_SERVICE_CONFIGS,
    app_compose_env_config,
    preview_alias,
)
from common.deploy.instance_names import (
    EXCEPTIONS,
    REPO_ROOT,
    AppRow,
    instance_names,
    load_app_rows,
    platform_database_names,
    platform_host_labels,
    validate_rows,
)
from common.security.registry import SERVICES as SECRET_SERVICES

REPOS_YAML = REPO_ROOT / "harness" / "repos.yaml"

# The stack directory of each owner (an own store or a service) of each App row.
OWNER_DIRS = {
    row.id: {owner: row.stack_directory(owner) for owner in row.owners}
    for row in load_app_rows()
}
FIXED = ("staging", "production")
ENVS = (*FIXED, "preview")
ALIAS = "branch-main"
WATCHDOG_SIGNALS = REPO_ROOT / "docs" / "ssot" / "watchdog-signals.yaml"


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


def _preview_alias(key: str):
    kind, value = ALIAS.split("-", 1)
    return preview_alias(
        kind, value, slug_prefix=_PREVIEW_SERVICE_CONFIGS[key].slug_prefix
    )


def _live_suffix(key: str, env: str) -> str:
    """ENV_SUFFIX and ENV_DOMAIN_SUFFIX as the deploy sets them.

    Fixed: ``EnvConfig.env_suffix`` (``common/deploy/steps/app_rollout.py``). Preview:
    ``preview_alias()``.
    """
    if env == "preview":
        live = _preview_alias(key)
        assert live.domain_suffix == live.env_suffix
        return live.env_suffix
    return app_compose_env_config(key, env).env_suffix


def _environment(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(str(item).split("=", 1) for item in env if "=" in str(item))
    return {str(k): str(v) for k, v in env.items() if v is not None}


def _live_telemetry_name(service: dict, deploy_tree: ast.AST) -> str | None:
    """The ``service.name`` of one compose service, or None when it exports no telemetry.

    ``${VAR:-default}``: the deploy sets ``OTEL_SERVICE_NAME`` from the deployer
    ``telemetry_service_name``. The default is the second holder of the name.
    """
    raw = _environment(service).get("OTEL_SERVICE_NAME")
    if not raw:
        return None
    match = re.fullmatch(r"\$\{(\w+):-([^}]*)\}", raw)
    if not match:
        return raw
    var, default = match.groups()
    resolved = {
        "OTEL_SERVICE_NAME": _class_attr(deploy_tree, "telemetry_service_name"),
    }.get(var)
    values = {v for v in (default, resolved) if v}
    if len(values) != 1:
        return f"<{len(values)} values for {var}: {sorted(values)}>"
    return values.pop()


def _public_route_names(deploy_tree: ast.AST) -> list[str]:
    return sorted(
        kw.value.value
        for node in ast.walk(deploy_tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "PublicRouteFacet"
        for kw in node.keywords
        if kw.arg == "name" and isinstance(kw.value, ast.Constant)
    )


def live_mismatches() -> list[str]:
    """Each difference between a derived name and the value in a file that holds it."""
    out: list[str] = []
    repositories = _repositories()
    domain = infra_domain()
    service_keys = set(all_services())
    signal_data = yaml.safe_load(WATCHDOG_SIGNALS.read_text(encoding="utf-8"))
    signals = {
        str(entry.get("signal_id", ""))
        for entry in (
            signal_data["signals"] if isinstance(signal_data, dict) else signal_data
        )
    }

    def check(what: str, derived: object, live: object) -> None:
        if derived != live:
            out.append(f"{what}: derived {derived!r}, live {live!r}")

    def at_least(what: str, count: int, minimum: int = 1) -> None:
        if count < minimum:
            out.append(f"{what}: {count} compared, expected at least {minimum}")

    for row in load_app_rows():
        app = row.id
        key = f"{app}/app"
        every = {
            env: instance_names(
                row,
                env,
                ALIAS if env == "preview" else None,
                platform_domain=domain,
            )
            for env in ENVS
        }
        fixed = {env: every[env] for env in FIXED}
        preview = every["preview"]
        prod = fixed["production"]
        live_alias = _preview_alias(key)
        preview_config = _PREVIEW_SERVICE_CONFIGS[key]
        app_domain = domain_for_service(key) or domain
        # The stack directories: each directory of the App layer with a deploy.py.
        layer = REPO_ROOT / app / app
        check(
            f"{app} stack directories",
            set(OWNER_DIRS[app].values()),
            {
                p.parent.relative_to(REPO_ROOT).as_posix()
                for p in layer.glob("*/deploy.py")
            },
        )
        app_tree = _deploy_tree(OWNER_DIRS[app]["app"])
        app_deployer = load_deployer_class(key)

        # The coordinate.
        for env, names in every.items():
            check(f"{app} {env} suffix", names.suffix, _live_suffix(key, env))
        check(f"{app} preview alias", preview.alias, live_alias.alias)
        check(
            f"{app} preview telemetry environment",
            preview.telemetry_environment,
            live_alias.deployment_environment,
        )
        check(
            f"{app} preview Vault environment",
            preview.vault_env,
            preview_config.secret_env,
        )

        # Service keys, images and manifests.
        check(
            f"{app} service keys (registry)",
            {prod.service_key(s) for s in row.services}
            | {
                prod.store_service_key(s)
                for s, place in row.stores.items()
                if place == "own"
            },
            {s for s in service_keys if s.split("/", 1)[0] == app},
        )
        check(
            f"{app} hooks manifest",
            prod.hooks_manifest_path,
            app_hooks_manifest_path(key),
        )

        # Dokploy. The compose of a fixed environment is read from Dokploy by its names
        # (common.deploy.compose_id_drift).
        check(
            f"{app} preview compose", preview.dokploy_compose(), live_alias.compose_name
        )
        check(
            f"{app} preview secrets id",
            {preview.preview_secrets_id},
            {s for s in _strings(app_tree) if s.endswith("/preview")},
        )

        # Hosts.
        repo_entry = repositories[row.repository]
        health = (repo_entry.get("app_releases") or {}).get(key, {}).get(
            "health"
        ) or repo_entry.get("health", {})
        for env, names in fixed.items():
            check(
                f"{app} {env} host (repos.yaml health)",
                names.host,
                urlsplit(health[env]).hostname,
            )
        url = live_alias.app_url(
            domain=app_domain, base_subdomain=preview_config.base_subdomain
        )
        check(f"{app} preview host", preview.host, urlsplit(url).hostname)

        # Buckets: the storage facet, then the staging override; a preview reads the
        # staging secrets.
        (storage,) = app_deployer.storage
        for env, names in every.items():
            venv = names.vault_env
            overrides = app_deployer.compose_env_overrides(
                env=venv, domain=app_domain, env_suffix=_live_suffix(key, venv)
            )
            check(
                f"{app} {env} bucket",
                names.bucket,
                overrides.get("S3_BUCKET") or storage.bucket,
            )

        # Owners: containers, Vault Agents, stores, data paths, telemetry, probes.
        secret_pairs = {(s.project, s.service) for s in SECRET_SERVICES}
        exporting = 0
        probes = 0
        for owner_name, owner_dir in OWNER_DIRS[app].items():
            compose_text = (REPO_ROOT / owner_dir / "compose.yaml").read_text(
                encoding="utf-8"
            )
            compose = yaml.safe_load(compose_text)
            compiled = yaml.safe_load(
                compile_stack(compose_text, vault_template="placeholder")
            )
            containers = {
                component: service["container_name"]
                for component, service in compose["services"].items()
                if "container_name" in service
            }
            vault_agent_template = compiled["services"][VAULT_SIDECAR]["container_name"]
            is_store = owner_name in row.stores
            if (app, owner_name) not in secret_pairs:
                out.append(
                    f"{app} {owner_name}: no Vault service ({app}, {owner_name}) in common/security/registry.py"
                )
            # A preview deploys the compose file of the App only.
            envs = every if owner_name == "app" else fixed
            for env, names in envs.items():
                sfx = _live_suffix(key, env)
                check(
                    f"{app} {owner_name} {env} Vault Agent",
                    names.vault_agent_container(owner_name),
                    vault_agent_template.replace("${ENV_SUFFIX}", sfx),
                )
                rendered = {
                    c: name.replace("${ENV_SUFFIX}", sfx)
                    for c, name in containers.items()
                }
                if is_store:
                    check(
                        f"{app} {owner_name} {env} container",
                        [names.store_container(owner_name)],
                        list(rendered.values()),
                    )
                    continue
                at_least(f"{app} {owner_name} {env} containers", len(rendered))
                for component, live in rendered.items():
                    check(
                        f"{app} {owner_name} {env} container of {component}",
                        names.container(component),
                        live,
                    )
            if is_store:
                facts = preset_attrs(owner_name, app)
                for env, names in fixed.items():
                    check(
                        f"{app} {owner_name} {env} service key",
                        names.store_service_key(owner_name),
                        f"{app}/{owner_name}",
                    )
                    check(
                        f"{app} {owner_name} {env} probe",
                        names.store_probe(owner_name),
                        facts["probes"][0].name,
                    )
                    check(
                        f"{app} {owner_name} {env} data path",
                        names.data_path(owner_name),
                        _deployer_data_path(facts["data_path"], app, names),
                    )
                if owner_name == "postgres":
                    (db,) = {
                        _environment(s).get("POSTGRES_DB")
                        for s in compose["services"].values()
                    }
                    for env, names in fixed.items():
                        check(f"{app} {env} database", names.database, db)
                    check(
                        f"{app} preview database", prod.database, preview_config.db_name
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
            for component, service in compiled["services"].items():
                if component in (VAULT_SIDECAR, "db", "redis"):
                    continue
                live = _live_telemetry_name(service, tree)
                if live is None:
                    continue
                exporting += 1
                check(
                    f"{app} {owner_name} telemetry of {component}",
                    prod.telemetry_name(component),
                    live,
                )
            # A probe name holds a component and a kind; the component must be a
            # service of this compose file.
            for probe in sorted(
                s
                for s in _strings(tree)
                if re.fullmatch(rf"{row.dash}-.+-(http|tcp)", s)
            ):
                component, kind = probe.removeprefix(f"{row.dash}-").rsplit("-", 1)
                probes += 1
                check(f"{app} probe", prod.probe(component, kind), probe)
                if component not in containers:
                    out.append(
                        f"{app} probe {probe!r}: {component!r} is not a service of {owner_dir}"
                    )
        at_least(f"{app} telemetry names", exporting)
        at_least(f"{app} probes", probes)
        check(
            f"{app} telemetry name of the service",
            prod.telemetry_name("app"),
            _class_attr(app_tree, "telemetry_service_name"),
        )

        # Preview database.
        app_compose = _compose(OWNER_DIRS[app]["app"])
        check(
            f"{app} preview database container",
            preview.preview_db_container,
            app_compose["x-infra2"]["preview"]["db_container"].replace(
                "${ENV_SUFFIX}", _live_suffix(key, "preview")
            ),
        )

        # Routers: the label of the compiled compose file plus ENV_DOMAIN_SUFFIX.
        raw_app_compose = (
            REPO_ROOT / OWNER_DIRS[app]["app"] / "compose.yaml"
        ).read_text(encoding="utf-8")
        compiled_app_text = compile_stack(raw_app_compose, vault_template="placeholder")
        routers = sorted(
            set(
                re.findall(
                    r"traefik\.http\.routers\.([A-Za-z0-9_-]+)\$\{ENV_DOMAIN_SUFFIX\}\.rule",
                    compiled_app_text,
                )
            )
        )
        at_least(f"{app} routers", len(routers))
        for router in routers:
            route = router.removeprefix(f"{row.dash}-")
            for env, names in every.items():
                check(
                    f"{app} {env} router",
                    names.router(route),
                    router + _live_suffix(key, env),
                )

        # Public route probes and their watchdog signals.
        routes = _public_route_names(app_tree)
        at_least(f"{app} public routes", len(routes))
        is_staging_only = getattr(app_deployer, "not_yet_in_production", False)
        signal_envs = {"staging": fixed["staging"]} if is_staging_only else fixed
        for name in routes:
            route = name.removeprefix(f"{row.dash}-").removesuffix("-public-route")
            check(f"{app} public route probe", prod.public_route_probe(route), name)
            for env, names in signal_envs.items():
                if names.watchdog_signal(route) not in signals:
                    out.append(
                        f"{app} {env}: no watchdog signal {names.watchdog_signal(route)!r}"
                    )
        derived_signals = {
            names.watchdog_signal(
                n.removeprefix(f"{row.dash}-").removesuffix("-public-route")
            )
            for names in signal_envs.values()
            for n in routes
        }
        env_pattern = "staging" if is_staging_only else "production|staging"
        check(
            f"{app} watchdog signals",
            derived_signals,
            {
                s
                for s in signals
                if re.fullmatch(rf"({env_pattern})\.{row.dash}-.+\.public-route", s)
            },
        )
    return out


def test_each_derived_name_equals_the_live_name() -> None:
    assert live_mismatches() == []


def test_an_empty_app_table_is_refused(tmp_path) -> None:
    path = tmp_path / "repos.yaml"
    path.write_text("repositories: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no App row"):
        load_app_rows(path)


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
        ((_row("a"), _row("a")), "rule 2"),
        ((_row("platform"),), "rule 3"),
        ((_row("bootstrap"),), "rule 3"),
        ((_row("platform_canary"),), "rule 3"),
        ((_row("bootstrap_x"),), "rule 3"),
        ((_row("authentik"),), "rule 3"),
        ((_row("postgres"),), "rule 3"),
        ((_row("report_staging"),), "rule 4"),
        ((_row("report_branch"),), "rule 4"),
        ((_row("x_pr_7"),), "rule 4"),
        ((_row("x", host_label="x-branch-y"),), "rule 4"),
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
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    assert any(rule in p for p in problems), problems


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            "  - {id: a, repository: r, path: ., images: [x]}",
            "missing inputs ['stores']",
        ),
        (
            "  - {id: a, repository: r, path: ., stores: {}, images: [x], port: 1}",
            "unknown inputs ['port']",
        ),
        (
            "  - {id: a, repository: r, path: ., stores: {}, images: [x], host: {name: b}}",
            "unknown host inputs ['name']",
        ),
    ],
)
def test_a_row_with_wrong_inputs_is_refused(tmp_path, text: str, message: str) -> None:
    path = tmp_path / "repos.yaml"
    path.write_text(f"apps:\n{text}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(message)):
        load_app_rows(path)


@pytest.mark.parametrize(
    ("row", "name"),
    [
        (_row("a", stores={"postgres": "own"}), "store_probe"),
        (_row("a", stores={"postgres": "own"}), "store_service_key"),
        (_row("a", stores={"postgres": "shared"}), "database_role"),
        (_row("a", stores={"redis": "shared"}), "redis_prefix"),
    ],
)
def test_a_store_name_has_no_preview_form(row: AppRow, name: str) -> None:
    names = instance_names(row, "preview", ALIAS, platform_domain="example.test")
    with pytest.raises(ValueError, match="no preview form"):
        value = getattr(names, name)
        if callable(value):
            value("postgres")


@pytest.mark.parametrize(
    "component", ["postgres", "redis", "preview-db", "app-vault-agent"]
)
def test_a_reserved_component_has_no_container(component: str) -> None:
    names = instance_names(_row("a"), "staging", platform_domain="example.test")
    with pytest.raises(ValueError, match="reserved"):
        names.container(component)


@pytest.mark.parametrize(
    ("env", "alias"),
    [
        ("preview", None),
        ("staging", "branch-main"),
        ("preview", "pr-7"),  # retired alias kind (#2321)
        ("preview", "branchmain"),
        ("preview", "branch-"),
        ("preview", "branch-Main"),
        ("dev", None),
    ],
)
def test_the_coordinate_is_checked(env: str, alias: str | None) -> None:
    with pytest.raises(ValueError):
        instance_names(_row("a"), env, alias, platform_domain="example.test")


@pytest.mark.parametrize(
    ("env", "alias"), [("staging", None), ("preview", "branch-main")]
)
def test_the_telemetry_environment_is_the_vault_environment_or_the_alias(
    env: str, alias: str | None
) -> None:
    names = instance_names(_row("a"), env, alias, platform_domain="example.test")
    assert names.telemetry_environment == (alias or env)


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
    problems = validate_rows(
        (row,),
        repositories=["infra2-sdk"],
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    assert problems == []
    # Platform slot v4-14 still owns database todo_4_14 (rule 3) and host todo-v4-14 (rule 4).
    db_collision = validate_rows(
        (
            _row(
                "todo_4_14",
                repository="infra2-sdk",
                path="canary/todo",
                stores={"postgres": "shared", "redis": "shared"},
                release_line="v4.14",
            ),
        ),
        repositories=["infra2-sdk"],
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    host_collision = validate_rows(
        (
            _row(
                "todo_v4_14",
                repository="infra2-sdk",
                path="canary/todo",
                stores={"postgres": "shared", "redis": "shared"},
                release_line="v4.14",
            ),
        ),
        repositories=["infra2-sdk"],
        platform_labels=platform_host_labels(),
        platform_databases=platform_database_names(),
    )
    assert any("rule 3" in p for p in db_collision)
    assert any("rule 4" in p for p in host_collision)


def test_app_standard_rules_and_observability_match_derived_telemetry_names() -> None:
    """#2245 slice 4: standard rules, alert rules, and dashboards use derived names."""
    import json

    from common.alerting.standard_rules import build_app_standard_rules

    by_id = {rule["service_id"]: rule for rule in build_app_standard_rules()}
    for row in load_app_rows():
        prod = instance_names(row, "production", platform_domain=infra_domain())
        known_telemetry = {
            prod.telemetry_name(svc.replace("_", "-")) for svc in row.services
        }
        for svc in row.services:
            service_key = prod.service_key(svc)
            assert service_key in by_id
            assert by_id[service_key]["service_name"] == prod.telemetry_name(
                svc.replace("_", "-")
            )
            for component in _compose(OWNER_DIRS[row.id][svc])["services"]:
                known_telemetry.add(prod.telemetry_name(component))

        obs_dir = REPO_ROOT / row.id / row.id / "observability"
        rules_file = obs_dir / "alert_rules.json"
        if rules_file.is_file():
            rules_doc = json.loads(rules_file.read_text(encoding="utf-8"))
            for rule in rules_doc["rules"]:
                assert rule["service_name"] in known_telemetry
        dash_file = obs_dir / "dashboard.json"
        if dash_file.is_file():
            dash_text = dash_file.read_text(encoding="utf-8")
            referenced = set(re.findall(r"service\.name\s*=\s*'([^']+)'", dash_text))
            for group in re.findall(r"service\.name\s+IN\s+\[([^\]]+)\]", dash_text):
                referenced.update(re.findall(r"'([^']+)'", group))
            assert referenced and referenced <= known_telemetry


def test_adding_one_app_row_derives_all_names_with_no_other_edit(tmp_path) -> None:
    """#2245 done-when: adding one App row derives layers, prefixes, and alert rules."""
    from common.alerting.standard_rules import build_app_standard_rules

    apps_file = tmp_path / "apps.yaml"
    apps_file.write_text(
        "schema_version: 1\n"
        "apps:\n"
        "  - id: sample_app\n"
        "    repository: sample-repo\n"
        "    path: .\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [sample_app-backend]\n",
        encoding="utf-8",
    )
    rows = load_app_rows(apps_file)
    assert len(rows) == 1
    names = instance_names(rows[0], "staging", platform_domain="zitian.party")
    assert names.host == "sample-app-staging.zitian.party"
    assert names.telemetry_name("app") == "sample-app-app"
    assert names_module.app_layers(REPO_ROOT, apps_file) == {
        "sample_app": REPO_ROOT / "sample_app" / "sample_app"
    }
    assert names_module.task_prefixes(REPO_ROOT, apps_file) == {
        "sample_app": "sample-app-"
    }
    rules = build_app_standard_rules(apps_file)
    assert [r["alert_name"] for r in rules] == [
        "SampleAppAppErrorLogs",
        "SampleAppAppHigh5xxRate",
        "SampleAppAppTelemetryAbsent",
    ]
    assert all(
        r["service_id"] == "sample_app/app" and r["service_name"] == "sample-app-app"
        for r in rules
    )
