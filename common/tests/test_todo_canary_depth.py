"""Canary depth for platform/30.todo (#991): the deploy-declaration side.

The app side of these checks moved to infra2-sdk canary/todo/tests/test_canary_depth.py (#247).

The canary exists to prove the platform's real paths. Before #991 it passed on `-NOAUTH`,
on a Postgres `E` reply and on S3 liveness, nobody read its status, and it sent no
telemetry. These tests pin the opposite behaviour:

1. Redis needs a real AUTH, then SETEX/GET/DEL of a random value. NOAUTH fails.
2. Postgres needs a real login as a dedicated role and `SELECT 1`. An `E` reply fails.
3. S3 needs PUT, GET and DELETE of one object under a canary prefix.
4. The probe runner consumes `/api/canary/status` through a ProbeFacet.
5. Only `/api/health` is routed without SSO.
6. The service configures OpenTelemetry from the identity the deploy issues.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from pathlib import Path

from common.tests.conftest import load_repo_module
from urllib.parse import urlsplit

import pytest

from common.deploy import canary_pin

from common.security import registry as secrets_registry
from common.core import registry as reg
from common.observability.probe_specs import render_probe_spec_text
from common.tests.ambient_env import clear_telemetry_env
from common.deploy.canary_lines import canary_lines
from common.tests.compose_env import compose_services, resolve
from common.tests.docker_host import DockerHost
from common.tests.traefik_rules import routers_from_labels, serving_router


ROOT = Path(__file__).resolve().parents[2]


SERVICE_DIR = ROOT / "platform/30.todo"


COMPOSE = SERVICE_DIR / "compose.yaml"


# Credentials are generated per run. A committed literal would trip secret scanners and
# would prove nothing: no test depends on a particular value.
PG_PASSWORD = secrets.token_urlsafe(24)


def _load(name: str, path: Path):
    return load_repo_module(path, name)


def _todo_template() -> str:
    """The Vault template that the deploy compiles into the todo sidecar (#1822)."""
    from common.deploy.compose_compile import vault_template_for

    template = vault_template_for(
        "platform/30.todo/compose.yaml", COMPOSE.read_text(encoding="utf-8")
    )
    assert template, "the todo stack sets x-infra2.vault"
    return template


@pytest.fixture(autouse=True)
def _no_ambient_telemetry_env(monkeypatch):
    """The app starts telemetry while it loads. The shell of a developer must not decide
    whether it loads (#1209)."""
    clear_telemetry_env(monkeypatch)


@pytest.fixture()
def deploy():
    return _load("todo_deploy_depth", SERVICE_DIR / "deploy.py")


def test_todo_declares_a_probe_on_the_internal_canary_status(deploy) -> None:
    attrs = reg.service_attrs()["platform/todo"]
    assert not any(e.check_id == "probes" for e in attrs.exemptions), (
        "the probes exemption said 'self-proving'; nothing read the status (#991)"
    )
    by_name = {probe.name: probe for probe in attrs.probes}
    assert set(by_name) == {
        "todo-v4-14-canary-status",
    }
    probe = by_name["todo-v4-14-canary-status"]
    assert probe.kind == "http"
    assert probe.expected == "200"
    assert probe.severity == "error", (
        "P1 since the staging drill and a full green production day (#991)"
    )
    assert probe.depends_on == ""
    assert probe.service_id == ""

    app_attrs = reg.service_attrs()["todo_v4_15/app"]
    app_by_name = {probe.name: probe for probe in app_attrs.probes}
    assert set(app_by_name) == {"todo-v4-15-app-http"}
    assert app_by_name["todo-v4-15-app-http"].expected == "200"


def test_probe_renders_into_the_probe_runner_specs() -> None:
    lines = [
        line
        for line in render_probe_spec_text().splitlines()
        if line.startswith(("todo-v4-15-app-http|", "todo-v4-14-canary-status|"))
    ]
    assert lines == [
        "todo-v4-14-canary-status|http|http://platform-todo-v4-14${ENV_SUFFIX}:8000/api/canary/status"
        "|200|error|15||platform/todo",
        "todo-v4-15-app-http|http|http://todo_v4_15-app${ENV_SUFFIX}:8000/api/canary/status"
        "|200|error|15||todo_v4_15/app",
    ]
    assert "todo-v4-15-app-http|" in render_probe_spec_text(env="production")


def test_todo_signal_is_a_debounced_minute_alert() -> None:
    from common.observability.signal_entries import render_internal_signal_entries

    entries = [
        entry
        for entry in render_internal_signal_entries()
        if entry["signal"] in {"todo-v4-14-canary-status", "todo-v4-15-app-http"}
    ]
    assert {(e["environment"], e["signal"]) for e in entries} == {
        ("production", "todo-v4-14-canary-status"),
        ("staging", "todo-v4-14-canary-status"),
        ("production", "todo-v4-15-app-http"),
        ("staging", "todo-v4-15-app-http"),
    }
    for entry in entries:
        assert entry["severity"] == "error"
        assert entry["tier"] == "minute" and entry["type"] == "alert"
        assert entry["consecutive_failures"] == 3
        assert entry["renotify_window_sec"] == 0


def test_public_router_does_not_name_the_canary_status() -> None:
    """A second guard on the label itself: the public rule must not mention the path."""
    for compose_path, slot_services in (
        (COMPOSE, ("todo-v4-14",)),
        (ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml", ("app",)),
    ):
        services = compose_services(compose_path)
        for slot_service in slot_services:
            labels = services[slot_service]["labels"]
            public_rules = [
                label
                for label in labels
                if "-public" in label and label.split("=", 1)[0].endswith(".rule")
            ]
            assert len(public_rules) == 1
            assert "canary" not in public_rules[0]


def test_todo_is_registered_with_the_secret_registry_and_templates_are_generated() -> (
    None
):
    from common.security import secrets_render

    service = secrets_registry.lookup("platform", "todo")
    assert service is not None
    assert service.directory == "platform/30.todo"
    assert secrets_render.check((service,)) == []


def test_todo_manifest_sources_each_secret_from_the_right_class() -> None:
    manifest = secrets_registry.merged_manifest(
        secrets_registry.lookup("platform", "todo")
    )
    fields = {field.env: field for field in manifest.fields}

    redis = fields["REDIS_URL"]
    assert redis.source == "runtime"
    assert redis.provided_by == "platform/redis:password"
    assert redis.sensitive
    assert (
        redis.composed_from
        == "redis://:{password}@platform-redis{env:ENV_SUFFIX}:6379/0"
    )

    # One field: Vault key TODO_POSTGRES_PASSWORD holds the generated password (the
    # store_key); only the composed DATABASE_URL enters the process (#1823 N2).
    assert "TODO_POSTGRES_PASSWORD" not in fields
    url = fields["DATABASE_URL"]
    assert url.source == "runtime" and url.sensitive and not url.empty_ok
    assert not url.provided_by, "a generated value, not the Postgres superuser password"
    assert url.store_backed and url.store_key == "TODO_POSTGRES_PASSWORD"
    assert url.composed_keys == ("TODO_POSTGRES_PASSWORD",)
    template = _todo_template()
    assert "TODO_POSTGRES_PASSWORD=" not in template
    assert ".Data.data.TODO_POSTGRES_PASSWORD" in template

    removed = {
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "CANARY_POSTGRES_USER",
        "CANARY_POSTGRES_DATABASE",
        "CANARY_POSTGRES_PASSWORD",
        "TODO_POSTGRES_USER",
        "TODO_POSTGRES_DATABASE",
    }
    assert removed.isdisjoint(fields)
    assert all(not field.aliases for field in manifest.fields)

    for env in ("S3_ACCESS_KEY", "S3_SECRET_KEY"):
        assert fields[env].source == "human"
        assert fields[env].empty_ok and fields[env].sensitive
        assert not fields[env].store_key, "the Vault key is the canonical env name"

    from common.security.manifest_model import EnvironmentField, EnvironmentManifest

    # Every todo field name conforms to shared_env.yaml: no exemption.
    assert manifest.validate_offline() == []
    bad_field = EnvironmentField(
        field="database_url",
        env="database_url",
        source="runtime",
        sensitive=True,
        injected=True,
    )
    bad_manifest = EnvironmentManifest(
        source=manifest.source, fields=(*manifest.fields, bad_field)
    )
    assert any("DATABASE_URL" in issue for issue in bad_manifest.validate_offline())


def test_todo_policy_never_reads_the_superuser_secrets() -> None:
    """The canary is reachable over SSO from the internet. It must not be able to read
    the Postgres or S3 root credentials, only its own path and the Redis password."""
    policy = (SERVICE_DIR / "vault-policy.hcl").read_text(encoding="utf-8")
    paths = set(re.findall(r'path "([^"]+)"', policy))
    assert "secret/data/platform/{{env}}/todo" in paths
    assert "secret/data/platform/{{env}}/redis" in paths
    for forbidden in ("postgres", "minio", "s3", "alerting"):
        assert not any(forbidden in path for path in paths), (forbidden, paths)


def test_compose_runs_a_vault_agent_and_mounts_its_secrets_read_only() -> None:
    services = compose_services(COMPOSE)
    assert set(services) == {"vault-agent", "todo-v4-14"}
    for slot_service in ("todo-v4-14",):
        todo = services[slot_service]
        assert "secrets:/secrets:ro" in todo["volumes"]
        assert "vault-agent" in todo["depends_on"]
        assert "REDIS_PASSWORD" not in todo["environment"], (
            "the password comes from the rendered file, never from compose env"
        )
        entrypoint = " ".join(todo["entrypoint"])
        assert ". /secrets/.env" in entrypoint and 'exec "$$@"' in entrypoint
        assert (
            f"{canary_pin.SCHEMA_MIGRATION_STEP} && {canary_pin.APP_START}"
            in " ".join(todo["command"])
        ), "the image migrates its schema before the app starts"
    agent = services["vault-agent"]
    assert agent["container_name"] == "platform-todo-vault-agent${ENV_SUFFIX}"
    assert agent.get("mem_limit"), "a new container may not add resource-limit debt"
    # The template is inline (VAULT_SECRETS_TEMPLATE), not a mount from the checkout.
    assert agent["volumes"] == ["secrets:/vault/secrets"]
    assert agent["environment"]["VAULT_SECRETS_TEMPLATE"]


def test_secrets_facet_names_the_compose_containers() -> None:
    attrs = reg.service_attrs()["platform/todo"]
    (facet,) = attrs.secrets
    services = compose_services(COMPOSE)
    assert facet.auth_method == "approle"
    assert facet.vault_agent_container == services["vault-agent"]["container_name"]
    assert facet.app_containers == (services["todo-v4-14"]["container_name"],)


def test_todo_role_name_is_one_fact_across_deployer_and_database_url(deploy) -> None:
    manifest = secrets_registry.merged_manifest(
        secrets_registry.lookup("platform", "todo")
    )
    (url,) = [field for field in manifest.fields if field.env == "DATABASE_URL"]
    role = deploy.TodoDeployer.TODO_PG_ROLE
    assert url.composed_from == (
        f"postgresql://{role}:{{TODO_POSTGRES_PASSWORD}}"
        "@platform-postgres{env:ENV_SUFFIX}:5432/postgres"
    )


def test_the_canary_ro_login_is_gone_and_the_prune_removes_its_vault_key(
    deploy,
) -> None:
    deployer = deploy.TodoDeployer
    for name in (
        "CANARY_PG_ROLE",
        "canary_role_sql",
        "_ensure_canary_" + "postgres_role",
    ):
        assert not hasattr(deployer, name), name
    env = compose_services(COMPOSE)["todo-v4-14"]["environment"]
    assert [name for name in env if "POSTGRES" in name] == []
    template = _todo_template()
    assert "CANARY_POSTGRES_PASSWORD" not in template
    # The supply prune deletes a Vault key that the registry does not list. No entry
    # keeps the key of the removed login (#1823).
    service = secrets_registry.lookup("platform", "todo")
    assert service.store_only_keys == ()
    kept = secrets_registry.store_keys(service)
    assert "CANARY_POSTGRES_PASSWORD" not in kept
    assert "TODO_POSTGRES_PASSWORD" in kept, "the key behind DATABASE_URL stays"


class _Run:
    def __init__(self, ok=True, stdout="", stderr=""):
        self.ok, self.failed = ok, not ok
        self.stdout, self.stderr = stdout, stderr


class _Host:
    def __init__(self, ok=True, stderr=""):
        self.commands: list[str] = []
        self.stdin: list[str] = []
        self._ok, self._stderr = ok, stderr

    def run(self, command, in_stream=None, hide=True, warn=True, **kwargs):
        self.commands.append(command)
        self.stdin.append(in_stream.read() if in_stream is not None else "")
        return _Run(self._ok, stderr=self._stderr)


class _Store:
    def __init__(self, values):
        self.values = values

    def get(self, key):
        return self.values.get(key)


def _stub_role_env(monkeypatch, deployer, store_values) -> None:
    monkeypatch.setattr(
        deployer,
        "env",
        classmethod(
            lambda cls: {
                "ENV": "staging",
                "ENV_SUFFIX": "-staging",
                "VPS_HOST": "vps.example",
            }
        ),
    )
    monkeypatch.setattr(
        deployer,
        "secrets_backend",
        classmethod(lambda cls, env=None: _Store(store_values)),
    )


def test_todos_storage_sql_is_idempotent_and_reapplies_the_password(deploy) -> None:
    sql = deploy.TodoDeployer.todos_storage_sql(PG_PASSWORD)
    normalized = " ".join(sql.split())
    create_at = normalized.index("CREATE ROLE")
    guard_at = normalized.index("IF NOT EXISTS")
    assert guard_at < create_at, "CREATE ROLE must sit behind an existence guard"
    assert (
        "ALTER ROLE todo_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
        in normalized
    )
    assert f"PASSWORD '{PG_PASSWORD}'" in normalized, (
        "a rotated password must be re-applied"
    )
    assert "CONNECTION LIMIT 20" in normalized
    assert "canary_ro" not in normalized
    assert "DROP" not in normalized


@pytest.mark.parametrize(
    "password",
    [
        "",
        "short",
        "has'quote0123456789",
        "semi;colon0123456789",
        "back\\slash0123456789",
        "dollar$$0123456789",
    ],
)
def test_todos_storage_sql_rejects_passwords_it_cannot_quote_safely(
    deploy, password
) -> None:
    with pytest.raises(ValueError):
        deploy.TodoDeployer.todos_storage_sql(password)


def test_ensure_role_runs_the_sql_over_stdin_so_the_password_never_hits_argv(
    deploy, monkeypatch
) -> None:
    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD})
    host = _Host()

    assert deployer._ensure_todo_postgres_role(host) is True

    (command,) = host.commands
    assert command.startswith("ssh root@vps.example ")
    assert "docker exec -i platform-postgres-staging psql -U postgres" in command
    assert "ON_ERROR_STOP=1" in command
    assert PG_PASSWORD not in command
    assert PG_PASSWORD in host.stdin[0]
    assert host.stdin[0] == deployer.todos_storage_sql(PG_PASSWORD)


def test_ensure_role_fails_closed_when_the_password_is_not_in_vault(
    deploy, monkeypatch
) -> None:
    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {})
    host = _Host()
    assert deployer._ensure_todo_postgres_role(host) is False
    assert host.commands == []


def test_ensure_role_fails_closed_when_psql_fails(deploy, monkeypatch) -> None:
    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD})
    monkeypatch.setattr(deployer, "PG_RETRY_SECONDS", 0)
    host = _Host(ok=False, stderr="psql: error: connection refused")
    assert deployer._ensure_todo_postgres_role(host) is False
    assert len(host.commands) == deployer.PG_ATTEMPTS == 6


class _FlakyHost(_Host):
    """psql fails ``failures`` times, then succeeds: Postgres still starting."""

    def __init__(self, failures):
        super().__init__()
        self._failures = failures

    def run(self, command, in_stream=None, hide=True, warn=True, **kwargs):
        self.commands.append(command)
        self.stdin.append(in_stream.read() if in_stream is not None else "")
        ok = len(self.commands) > self._failures
        return _Run(ok, stderr="" if ok else "")


def test_ensure_role_waits_for_a_postgres_that_the_same_batch_recreated(
    deploy, monkeypatch
) -> None:
    """Replay of staging v3.2.22: psql failed with an empty stderr right after the
    platform batch recreated platform-postgres. The next tries succeed.

    ### Mutation evidence
    - One try only (``PG_ATTEMPTS = 1``, or no loop) fails this test.
    """
    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD})
    slept: list[float] = []
    monkeypatch.setattr(deploy.time, "sleep", slept.append)
    host = _FlakyHost(failures=2)

    assert deployer._ensure_todo_postgres_role(host) is True

    assert len(host.commands) == 3
    assert len(set(host.commands)) == 1, "every try runs the same command"
    assert host.stdin == [deployer.todos_storage_sql(PG_PASSWORD)] * 3
    assert slept == [deployer.PG_RETRY_SECONDS] * 2
    assert deployer.PG_ATTEMPTS * deployer.PG_RETRY_SECONDS <= 30


def test_the_sql_reaches_psql_in_one_read_and_not_one_character_per_10_ms(
    deploy, monkeypatch
) -> None:
    """Staging v3.2.95 spent 75.1 s in `secrets.postgres_role` (#2194). invoke reads a
    stream that is not a TTY 1 character per 10 ms. A real invoke run of `wc -c` must
    get each character fast.

    ### Mutation evidence
    - `in_stream=io.StringIO(sql)` takes about 64 s here and fails the time bound.
    """
    from invoke import Context

    sql = deploy.TodoDeployer.todos_storage_sql(PG_PASSWORD)
    # At 1 character per 10 ms, 1000 characters take 10 s: twice the bound below.
    assert len(sql) > 1000, "the bound below means nothing for a short text"
    captured: list[object] = []

    class _Capture(_Host):
        def run(self, command, in_stream=None, hide=True, warn=True, **kwargs):
            captured.append(in_stream)
            return _Run(True, stderr="")

    _stub_role_env(
        monkeypatch, deploy.TodoDeployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD}
    )
    assert deploy.TodoDeployer._ensure_todo_postgres_role(_Capture()) is True
    (stream,) = captured
    began = time.monotonic()
    result = Context().run("wc -c", in_stream=stream, hide=True, warn=True)
    seconds = time.monotonic() - began
    assert result.ok and int(result.stdout.split()[0]) == len(sql.encode())
    assert seconds < 5, f"invoke took {seconds:.1f} s to send {len(sql)} characters"


def test_composing_provisions_role_before_super_and_skip_skips_psql(
    deploy, monkeypatch
) -> None:
    from common.deploy.deployer import Deployer

    deployer = deploy.TodoDeployer
    assert deployer.redeploy_on_ref_change is True
    order: list[str] = []

    def supply(cls, c, *, env=None):
        order.append("supply")
        return True

    def parent_composing(cls, c, env_vars):
        order.append("compose")
        return "cmp-todo"

    monkeypatch.setattr(Deployer, "apply_secret_supply", classmethod(supply))
    monkeypatch.setattr(Deployer, "composing", classmethod(parent_composing))
    monkeypatch.setattr(
        deployer,
        "_ensure_todo_postgres_role",
        classmethod(lambda cls, c, env=None: order.append("role") or True),
    )

    assert deployer.apply_secret_supply(object(), env="staging") is True
    assert order == ["supply"], "apply_secret_supply must not run SSH psql on skip"

    order.clear()
    assert deployer.composing(object(), {"ENV": "staging"}) == "cmp-todo"
    assert order == ["role", "compose"]

    order.clear()
    monkeypatch.setattr(
        Deployer,
        "pre_compose",
        classmethod(lambda cls, c: order.append("pre_compose") or {"ENV": "staging"}),
    )
    assert deployer.pre_compose(object()) == {"ENV": "staging"}
    assert order == ["pre_compose", "role"]


def test_composing_and_pre_compose_fail_closed_when_role_provisioning_fails(
    deploy, monkeypatch
) -> None:
    from common.deploy.deployer import Deployer

    deployer = deploy.TodoDeployer
    monkeypatch.setattr(
        Deployer,
        "composing",
        classmethod(
            lambda cls, c, env_vars: (_ for _ in ()).throw(
                AssertionError("super().composing must not run when role fails")
            )
        ),
    )
    monkeypatch.setattr(
        Deployer,
        "pre_compose",
        classmethod(lambda cls, c: {"ENV": "staging"}),
    )
    monkeypatch.setattr(
        deployer,
        "_ensure_todo_postgres_role",
        classmethod(lambda cls, c, env=None: False),
    )
    with pytest.raises(RuntimeError, match="failed to provision Postgres role"):
        deployer.composing(object(), {"ENV": "staging"})
    assert deployer.pre_compose(object()) is None


def test_secret_supply_skips_psql_on_steady_state_and_provisions_on_password_change(
    deploy, monkeypatch
) -> None:
    """Steady-state sync runs no SSH psql; TODO_POSTGRES_PASSWORD rotation/creation and composing both provision the role."""
    from types import SimpleNamespace
    from common.deploy.deployer import Deployer
    from common.security import supply as supply_module

    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD})

    changed_ref: dict[str, tuple[str, ...]] = {"keys": ()}

    def apply(service, env_name, restart=None, resolver=None):
        if changed_ref["keys"] and restart is not None:
            restart(changed_ref["keys"])
        return SimpleNamespace(
            ok=True,
            changed=changed_ref["keys"],
            notes=(),
            missing=(),
            summary=lambda: "ok",
        )

    monkeypatch.setattr(supply_module, "apply", apply)
    host = DockerHost(containers={"platform-postgres-staging"})

    # 1. Steady-state sync (no changes) -> zero SSH psql calls.
    assert deployer.apply_secret_supply(host, env="staging") is True
    assert [cmd for cmd in host.commands if "psql" in DockerHost.remote(cmd)] == []

    # 2. Password creation/rotation -> apply_secret_supply runs psql once.
    changed_ref["keys"] = ("TODO_POSTGRES_PASSWORD",)
    assert deployer.apply_secret_supply(host, env="staging") is True
    psql_after_rotate = [
        (command, stdin)
        for command, stdin in zip(host.commands, host.stdin)
        if "psql" in DockerHost.remote(command)
    ]
    assert len(psql_after_rotate) == 1
    assert psql_after_rotate[0][1] == deployer.todos_storage_sql(PG_PASSWORD)

    # 3. composing() also ensures the role on deploy.
    monkeypatch.setattr(
        Deployer, "composing", classmethod(lambda cls, c, env_vars: "cmp-todo")
    )
    assert deployer.composing(host, {"ENV": "staging"}) == "cmp-todo"
    psql_total = [
        (command, stdin)
        for command, stdin in zip(host.commands, host.stdin)
        if "psql" in DockerHost.remote(command)
    ]
    assert len(psql_total) == 2

    # 4. Password rotation fails closed when role provisioning fails.
    monkeypatch.setattr(
        deployer,
        "_ensure_todo_postgres_role",
        classmethod(lambda cls, c, env=None: False),
    )
    assert deployer.apply_secret_supply(host, env="staging") is False


def test_role_sql_keeps_the_password_out_of_the_server_log(deploy) -> None:
    """A failed ALTER ROLE is logged with its statement text by default. The session turns
    statement logging off before the password statement runs."""
    sql = " ".join(deploy.TodoDeployer.todos_storage_sql(PG_PASSWORD).split())
    alter = sql.index("ALTER ROLE todo_app WITH")
    for setting in (
        "SET log_min_error_statement = 'panic';",
        "SET log_statement = 'none';",
        "SET log_min_duration_statement = -1;",
    ):
        assert setting in sql, setting
        assert sql.index(setting) < alter, f"{setting} must come before the password"
    assert sql.index("SET log_min_error_statement") < sql.index("DO $do$")


def test_a_failed_role_sync_never_prints_the_password(deploy, monkeypatch) -> None:
    """psql prints the failing statement with a caret under the error, and that statement
    holds the password."""
    deployer = deploy.TodoDeployer
    _stub_role_env(monkeypatch, deployer, {"TODO_POSTGRES_PASSWORD": PG_PASSWORD})
    stderr = (
        'psql:<stdin>:12: ERROR:  syntax error at or near "x"\n'
        f"LINE 1: ALTER ROLE todo_app WITH LOGIN PASSWORD '{PG_PASSWORD}';\n"
        "                                                  ^\n"
        f"DETAIL: rejected {PG_PASSWORD}"
    )
    monkeypatch.setattr(deployer, "PG_RETRY_SECONDS", 0)
    host = DockerHost(other_ok=False, other_stderr=stderr)
    printed: list[str] = []
    monkeypatch.setattr(
        deploy,
        "error",
        lambda *args, **kwargs: printed.append(" ".join(map(str, args))),
    )

    assert deployer._ensure_todo_postgres_role(host) is False

    assert printed, "the failure must be reported"
    assert all(PG_PASSWORD not in line for line in printed), printed
    assert any("<redacted>" in line for line in printed), printed
    assert any("syntax error" in line for line in printed), "the cause stays readable"


def test_redaction_removes_any_password_clause_not_only_the_known_value(deploy) -> None:
    redact = deploy.TodoDeployer.redact_password
    text = "x PASSWORD 'some-other-value' y PASSWORD  'and-this' z known-secret-1"
    cleaned = redact(text, "known-secret-1")
    assert "some-other-value" not in cleaned and "and-this" not in cleaned
    assert "known-secret-1" not in cleaned
    assert cleaned.count("<redacted>") == 3


def test_todos_storage_sql_provisions_roles_and_databases_and_writes_no_schema(
    deploy,
) -> None:
    """The Canary image owns its schema: the deploy makes roles and slot databases, and
    gives each slot role its objects. It makes no table, type or grant (`canary_pin`)."""
    sql = deploy.TodoDeployer.todos_storage_sql(PG_PASSWORD)
    normalized = " ".join(sql.split())
    assert "CREATE ROLE todo_app LOGIN NOSUPERUSER" in normalized
    assert "ALTER ROLE todo_app WITH LOGIN NOSUPERUSER" in normalized
    assert f"PASSWORD '{PG_PASSWORD}'" in normalized
    for schema_text in ("CREATE TABLE", "CREATE TYPE", "ADD VALUE", "GRANT", "todos"):
        assert schema_text not in normalized, schema_text
    slots = deploy._active_slots()
    assert slots, "the test needs at least one active slot"
    for s in slots:
        assert f"CREATE ROLE {s.pg_role} LOGIN NOSUPERUSER" in normalized
        assert f"CREATE DATABASE {s.database} OWNER {s.pg_role}" in normalized
        block = sql.split(f"\\connect {s.database}\n", 1)[1].split(
            "\\connect postgres\n", 1
        )[0]
        assert (
            f"'ALTER TABLE %I.%I OWNER TO %I', schemaname, tablename, '{s.pg_role}'"
            in block
        )
        assert f"tableowner <> '{s.pg_role}'" in block
        assert (
            f"'ALTER TYPE %I.%I OWNER TO %I', n.nspname, t.typname, '{s.pg_role}'"
            in block
        )
        assert f"t.typowner <> '{s.pg_role}'::regrole" in block
        # Only the objects of the app: `public` tables and enum types, never the catalog.
        assert "FROM pg_tables WHERE schemaname = 'public' AND tableowner" in block
        assert "WHERE n.nspname = 'public' AND t.typtype = 'e' AND t.typowner" in block
    # The shared `postgres` database is never handed to an app role.
    assert sql.count("OWNER TO %I") == 2 * len(slots)
    assert "\\connect postgres\nDO $own$" not in sql


def test_todo_deployer_compose_env_base_issues_openpanel_and_browser_otel(
    deploy,
) -> None:
    env = deploy.TodoDeployer.compose_env_base(
        {"ENV": "staging", "ENV_SUFFIX": "-staging", "INTERNAL_DOMAIN": "zitian.party"}
    )
    assert env["OPENPANEL_CLIENT_ID"]
    assert env["OPENPANEL_ENVIRONMENT"] == "staging"
    assert env["OPENPANEL_API_URL"] == "https://openpanel.zitian.party/api"
    assert env["OPENPANEL_SCRIPT_URL"] == "https://openpanel.zitian.party/op1.js"
    assert (
        env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]
        == "https://otel.zitian.party/v1/traces"
    )


def test_todo_compose_enables_all_four_app_peer_capabilities() -> None:
    import yaml
    from common.deploy.compose_compile import load_stack

    for rel, slot_services in (
        ("platform/30.todo/compose.yaml", ("todo-v4-14",)),
        ("todo_v4_15/todo_v4_15/10.app/compose.yaml", ("app",)),
    ):
        doc = yaml.safe_load(load_stack(rel).compiled)
        for slot_service in slot_services:
            env = doc["services"][slot_service]["environment"]
            for key in (
                "S3_ENDPOINT",
                "OTEL_EXPORTER_OTLP_ENDPOINT",
                "OPENPANEL_HEALTH_URL",
                "OPENPANEL_CLIENT_ID",
                "OPENPANEL_API_URL",
                "OPENPANEL_ENVIRONMENT",
                "OPENPANEL_SCRIPT_URL",
                "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
                "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
                "NEXT_PUBLIC_GIT_SHA",
            ):
                assert key in env, (rel, key)


def test_todo_runtime_hooks_manifest_declares_all_five_slots(tmp_path) -> None:
    """#1503, #1554, #1608, #1823: platform/30.todo/runtime-hooks.manifest.json is a schema 3
    RuntimeHooksManifest. Each of the 5 train slots fills its own cells, and each check
    delegates to probe_health.py."""
    from common.deploy.app_contract import (
        HOOK_SLOTS,
        execute_app_hook_slot,
        load_hooks_manifest,
        schema3_empty_cells,
    )

    manifest = load_hooks_manifest(SERVICE_DIR / "runtime-hooks.manifest.json")
    assert manifest.schema_version == 3
    assert manifest.service == "platform/todo"
    checks = {check.id: check for check in manifest.checks}
    assert set(checks) == set(HOOK_SLOTS)
    assert {cid: check.resolve_cells() for cid, check in checks.items()} == {
        "smoke": ("preview.operation", "staging.operation", "prod.operation"),
        "preview_gate": ("preview.post",),
        "staging_gate": ("staging.post",),
        "prod_gate": ("prod.post",),
        "scheduled_audit": ("scheduled_audit",),
    }
    assert {cid: check.timeout_seconds for cid, check in checks.items()} == {
        "smoke": 60,
        "preview_gate": 120,
        "staging_gate": 180,
        "prod_gate": 120,
        "scheduled_audit": 300,
    }
    for slot in HOOK_SLOTS:
        assert schema3_empty_cells(manifest, slot) == (), slot
    for cid, check in checks.items():
        command = check.argv[-1]
        assert "python3 probe_health.py" in command, cid
        assert "urllib.request.urlopen" not in command, cid
        assert "EXPECTED_SHA" not in command, cid
    assert "--require-service platform/todo" in checks["staging_gate"].argv[-1]
    for gate in ("staging_gate", "prod_gate"):
        command = checks[gate].argv[-1]
        assert command.endswith(
            ' --gate "${APP_VERSION_REF:?APP_VERSION_REF is not set}"'
        ), gate
        # An empty ref stops the shell before probe_health runs (#1853). probe_health
        # reads CANARY_LINE_VERSION itself and stops when it is empty (#2239).
        empty = subprocess.run(
            ["sh", "-c", command.replace("python3 probe_health.py", "echo")],
            env={
                "PATH": "/usr/bin:/bin",
                "APP_URL": "https://t",
                "APP_VERSION_REF": "",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert empty.returncode != 0, gate
        assert "APP_VERSION_REF is not set" in empty.stderr, gate
    assert "CANARY_LINE_VERSION" in manifest.optional_env
    assert "--gate" not in checks["smoke"].argv[-1]
    assert (SERVICE_DIR / "probe_health.py").is_file()

    for slot in HOOK_SLOTS:
        seen: list[dict[str, str]] = []

        def runner(cmd, **kw):
            seen.append(dict(kw.get("env") or {}))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        res = execute_app_hook_slot(
            manifest,
            slot,
            app_url="https://todo-staging.example.com",
            environment="staging",
            version_ref="v1.0.0",
            cwd=tmp_path,
            ambient_env={"PATH": "/usr/bin:/bin"},
            runner=runner,
        )
        assert res.status == "pass"
        assert seen, slot
        assert seen[-1]["APP_VERSION_REF"] == "v1.0.0", slot


def test_the_compiled_template_label_replaces_the_mount_fingerprints(deploy) -> None:
    """#1822 Slice 2: the compiled sidecar holds the template inline and labels it with
    its SHA-256. The #1503 mount fingerprints of vault-agent.hcl and secrets.ctmpl have
    no reader left, so the deploy no longer issues them."""
    import hashlib

    base = deploy.TodoDeployer.compose_env_base(
        {"ENV": "staging", "ENV_SUFFIX": "-staging", "INTERNAL_DOMAIN": "example.com"}
    )
    assert not [k for k in base if k.startswith("IAC_MOUNT_SHA256_")]
    assert not hasattr(deploy.TodoDeployer, "rendered_mount_fingerprints")
    agent = compose_services(COMPOSE)["vault-agent"]
    assert not [label for label in agent["labels"] if "infra2.mount." in label]
    # The label is the SHA-256 of the template that the manifest renders.
    want = hashlib.sha256(_todo_template().encode()).hexdigest()
    assert f"infra2.vault.template.sha256={want}" in agent["labels"]


def test_probe_health_gate_fails_on_red_canary_and_sha_mismatch(
    monkeypatch,
) -> None:
    """AC3 (#1635): gate mode fails on a red verdict, a missing verdict and a SHA mismatch."""
    from types import SimpleNamespace

    probe = _load("probe_health_gate", SERVICE_DIR / "probe_health.py")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD^{commit}"],
        check=True,
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()
    monkeypatch.chdir(ROOT)
    lines = canary_lines()
    assert probe.pinned_canary_sdks("HEAD") == {line.version for line in lines}
    pinned = lines[0].version
    base = {
        "ok": True,
        "service": "platform/todo",
        "git_sha": sha,
        "sdk_version": pinned,
    }

    def run(body: dict, *flags: str) -> int:
        monkeypatch.setattr(
            probe,
            "poll_until_healthy",
            lambda *a, **k: SimpleNamespace(body=json.dumps(body)),
        )
        return probe.main(["https://x.example", *flags])

    good = {**base, "canary": {"ok": True, "checked_at": _now()}}
    gate = ("--gate", "HEAD", "--sdk-version", pinned)
    assert run(good, *gate) == 0
    # Each line gates its own SDK; a container of one line fails the gate of another.
    for line in lines:
        flags = ("--gate", "HEAD", "--sdk-version", line.version)
        assert run({**good, "sdk_version": line.version}, *flags) == 0
        for other in lines:
            if other.version != line.version:
                with pytest.raises(AssertionError, match="Canary line SDK"):
                    run({**good, "sdk_version": other.version}, *flags)
    # The train gives the line version as CANARY_LINE_VERSION; --sdk-version overrides it.
    monkeypatch.setenv("CANARY_LINE_VERSION", pinned)
    assert run(good, "--gate", "HEAD") == 0
    for empty in ("", "  "):
        monkeypatch.setenv("CANARY_LINE_VERSION", empty)
        with pytest.raises(SystemExit):
            run(good, "--gate", "HEAD")  # --gate requires a line version
    monkeypatch.delenv("CANARY_LINE_VERSION")
    with pytest.raises(SystemExit):
        run(good, "--gate", "HEAD")
    for bad in (
        {**base, "canary": {"ok": False, "checked_at": _now()}},
        dict(base),
        {**good, "git_sha": "0" * 40},
        # the container must run the SDK that the pin names (infra2-sdk#247)
        {**good, "sdk_version": "0.0.0"},
        {key: value for key, value in good.items() if key != "sdk_version"},
    ):
        with pytest.raises(AssertionError):
            run(bad, *gate)
    assert (
        run({**base, "canary": {"ok": False, "checked_at": "t"}}) == 0
    )  # no gate: status only


def test_probe_health_gate_skips_only_git_sha_when_requested(monkeypatch) -> None:
    """#2265: CANARY_SKIP_GIT_SHA_CHECK=1 waives git_sha when Canary did not redeploy."""
    from types import SimpleNamespace

    probe = _load("probe_health_skip_sha", SERVICE_DIR / "probe_health.py")
    monkeypatch.chdir(ROOT)
    pinned = canary_lines()[0].version
    monkeypatch.setenv("CANARY_SKIP_GIT_SHA_CHECK", "1")
    monkeypatch.setenv("CANARY_LINE_VERSION", pinned)
    good = {
        "ok": True,
        "service": "platform/todo",
        "git_sha": "0" * 40,
        "sdk_version": pinned,
        "canary": {"ok": True, "checked_at": _now()},
    }

    def run(body: dict) -> int:
        monkeypatch.setattr(
            probe,
            "poll_until_healthy",
            lambda *a, **k: SimpleNamespace(body=json.dumps(body)),
        )
        return probe.main(["https://x.example", "--gate", "HEAD"])

    assert run(good) == 0
    for bad in (
        {**good, "sdk_version": "0.0.0"},
        {**good, "canary": {"ok": False, "checked_at": _now()}},
        {**good, "canary": {"ok": True, "checked_at": "2000-01-01T00:00:00Z"}},
    ):
        with pytest.raises(AssertionError):
            run(bad)


def test_probe_health_gate_waits_for_a_verdict_not_a_pass(monkeypatch) -> None:
    """#1635: gate mode polls until a verdict exists; a red verdict ends the wait at once."""
    from types import SimpleNamespace

    probe = _load("probe_health_wait", SERVICE_DIR / "probe_health.py")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD^{commit}"],
        check=True,
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()
    monkeypatch.chdir(ROOT)
    sleeps: list[float] = []
    clock = [0.0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(probe.time, "sleep", fake_sleep)
    monkeypatch.setattr(probe.time, "monotonic", lambda: clock[0])

    def serve(canaries: list) -> None:
        calls = iter(canaries)
        monkeypatch.setattr(
            probe,
            "poll_until_healthy",
            lambda *a, **k: SimpleNamespace(
                body=json.dumps(
                    {
                        "ok": True,
                        "git_sha": sha,
                        "sdk_version": canary_lines()[0].version,
                        "canary": next(calls, canaries[-1]),
                    }
                )
            ),
        )

    pending = {"ok": False, "checked_at": None}
    green = {"ok": True, "checked_at": _now()}
    red = {"ok": False, "checked_at": _now()}

    gate = ["--gate", "HEAD", "--sdk-version", canary_lines()[0].version]
    serve([pending, pending, green])
    assert probe.main(["https://x.example", *gate]) == 0
    assert sleeps == [10, 10]

    sleeps.clear()
    serve([red])
    with pytest.raises(AssertionError):
        probe.main(["https://x.example", *gate])
    assert sleeps == []

    serve([pending])
    with pytest.raises(AssertionError, match="no canary verdict after 90s"):
        probe.main(["https://x.example", *gate])
    assert sum(sleeps) >= 90


def _now(offset: float = 0.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))


def test_probe_health_gate_refuses_stale_verdict_and_missing_field_without_wait(
    monkeypatch,
) -> None:
    """#1635: a verdict older than 180 s fails; a missing `canary` field fails with no wait."""
    from types import SimpleNamespace

    probe = _load("probe_health_stale", SERVICE_DIR / "probe_health.py")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD^{commit}"],
        check=True,
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()
    monkeypatch.chdir(ROOT)
    sleeps: list[float] = []
    monkeypatch.setattr(probe.time, "sleep", sleeps.append)

    def run(canary) -> int:
        pinned = canary_lines()[0].version
        body = {"ok": True, "git_sha": sha, "sdk_version": pinned}
        if canary is not None:
            body["canary"] = canary
        monkeypatch.setattr(
            probe,
            "poll_until_healthy",
            lambda *a, **k: SimpleNamespace(body=json.dumps(body)),
        )
        return probe.main(
            ["https://x.example", "--gate", "HEAD", "--sdk-version", pinned]
        )

    assert run({"ok": True, "checked_at": _now(-60)}) == 0
    with pytest.raises(AssertionError, match="stale"):
        run({"ok": True, "checked_at": _now(-400)})
    with pytest.raises(AssertionError):
        run(None)
    assert sleeps == []


# ------------------------------------------------------- deploy side of the app contract
# The app side of these contracts lives in infra2-sdk canary/todo/tests/test_canary_depth.py
# (#247). Both sides pin the same values; the staging canary_verify run proves them end to end.
SERVED_PATHS = {
    "/",
    "/index.html",
    "/api/health",
    "/api/canary/status",
    "/api/todos",
    "/api/todos/{todo_id}",
    "/api/todos/summary",
    "/api/auth/me",
}


def test_the_probe_interval_is_the_sixty_seconds_the_canary_cache_assumes() -> None:
    alerting = compose_services(ROOT / "platform/12.alerting/compose.yaml")
    raw = alerting["infra-probe-runner"]["environment"]["INFRA_PROBE_INTERVAL_SECONDS"]
    assert float(resolve(raw, {})) == 60.0


def test_the_probe_timeout_is_the_fifteen_seconds_the_canary_deadline_assumes() -> None:
    facet = reg.service_attrs()["platform/todo"].probes[0]
    assert facet.timeout_seconds == 15


def test_probe_target_matches_the_compose_container_port_and_app_route() -> None:
    v14_services = compose_services(COMPOSE)
    v15_services = compose_services(ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml")
    for service_key, probe_name, services, svc_key in (
        ("platform/todo", "todo-v4-14-canary-status", v14_services, "todo-v4-14"),
        ("todo_v4_15/app", "todo-v4-15-app-http", v15_services, "app"),
    ):
        by_name = {
            probe.name: probe for probe in reg.service_attrs()[service_key].probes
        }
        probe = by_name[probe_name]
        target = urlsplit(probe.target.replace("${ENV_SUFFIX}", "-staging"))
        service = services[svc_key]
        assert target.scheme == "http", "the probe stays on the Docker network"
        assert target.hostname == service["container_name"].replace(
            "${ENV_SUFFIX}", "-staging"
        )
        assert target.port == int(resolve(service["environment"]["PORT"], {}))
        assert target.path == "/api/canary/status"
        assert target.path in SERVED_PATHS


@pytest.mark.parametrize(
    ("file", "name"),
    [
        ("todo_v4_15/todo_v4_15/10.app/compose.yaml", "app"),
    ],
)
def test_a_4_15_service_names_its_llm_provider_and_model(file, name) -> None:
    """#2181: the 4.15 line of the SDK has no default provider and no default model."""
    env = compose_services(ROOT / file)[name]["environment"]
    assert resolve(env["LLM_PROVIDER"], {}) == "zai"
    assert resolve(env["LLM_SMALL_MODEL"], {}) == "glm-5.3-flash"


@pytest.mark.parametrize(
    ("domain_suffix", "env_suffix"), [("", ""), ("-staging", "-staging")]
)
def test_only_the_health_path_is_served_without_sso(domain_suffix, env_suffix) -> None:
    """Resolve the real routing decision for every path the app serves (Traefik rule
    language and priority order, not substring checks)."""
    service = compose_services(ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml")[
        "app"
    ]
    issued = {
        "ENV_DOMAIN_SUFFIX": domain_suffix,
        "ENV_SUFFIX": env_suffix,
        "INTERNAL_DOMAIN": "zitian.party",
    }
    labels = [resolve(label, issued) for label in service["labels"]]
    routers = routers_from_labels(labels)
    host = f"todo-v4-15{domain_suffix}.zitian.party"

    forward_auth = {
        label.split("=", 1)[0].split(".")[3]
        for label in labels
        if ".forwardauth.address=" in label
    }
    assert forward_auth, "the SSO middleware must be declared"

    candidates = sorted(
        SERVED_PATHS
        | {
            "/api/todos/1",
            "/api/canary/status/",
            "/api/canary/status/extra",
            "/api/health/extra",
            "/api/healthz",
            "/api/canary",
        }
    )
    unauthenticated = set()
    for path in candidates:
        router = serving_router(routers, host=host, path=path)
        assert router is not None, (
            f"no router serves {path}; the SSO router must catch all"
        )
        if not any(m.split("@")[0] in forward_auth for m in router.middlewares):
            unauthenticated.add(path)
    assert unauthenticated == {"/api/health"}


def test_the_probe_runner_sees_the_gap_in_its_observed_text() -> None:
    """The runner keeps the first 128 bytes of the body. The canary status document puts
    its classification first (infra2-sdk canary/todo pins that side)."""
    from common.observability.probes import ProbeSpec, run_probe

    body = (
        '{"ok":false,"failed":[],"unconfigured":["s3"],'
        '"gating":["postgres","redis","s3"],"checks":{}}'
    )
    spec = ProbeSpec(
        name="todo-canary-status",
        kind="http",
        target="http://127.0.0.1/api/canary/status",
        expected="200",
        severity="warning",
        timeout_seconds=5,
    )
    result = run_probe(spec, http_get=lambda _url, _timeout: (503, body[:128]))
    assert result.ok is False, "the gap keeps the probe red"
    assert '"unconfigured":["s3"]' in result.observed
    assert '"failed":[]' in result.observed
    assert '"ok":false' in result.observed


def test_probe_health_gate_fails_closed_for_a_release_without_a_pin(
    monkeypatch,
) -> None:
    """Missing Canary SDK pin must fail closed in --gate mode, never skip."""
    from types import SimpleNamespace

    probe = _load("probe_health_gate_no_pin", SERVICE_DIR / "probe_health.py")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD^{commit}"],
        check=True,
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()
    monkeypatch.chdir(ROOT)
    body = {"ok": True, "git_sha": sha, "canary": {"ok": True, "checked_at": _now()}}
    monkeypatch.setattr(
        probe,
        "poll_until_healthy",
        lambda *a, **k: SimpleNamespace(body=json.dumps(body)),
    )
    gate = ["https://x.example", "--gate", "HEAD", "--sdk-version", "9.9.9"]
    with pytest.raises(AssertionError, match="pins no Canary of SDK 9.9.9"):
        probe.main(gate, pin_reader=lambda _ref: frozenset())
    with pytest.raises(AssertionError, match="pins no Canary of SDK 9.9.9"):
        probe.main(gate, pin_reader=lambda _ref: frozenset({"9.9.8"}))
    with pytest.raises(AssertionError, match="Canary line SDK 9.9.9"):
        probe.main(gate, pin_reader=lambda _ref: frozenset({"9.9.9"}))
    monkeypatch.setattr(
        probe,
        "poll_until_healthy",
        lambda *a, **k: SimpleNamespace(
            body=json.dumps(
                {
                    **body,
                    "sdk_version": "9.9.9",
                    "canary": {"ok": True, "checked_at": _now(120)},
                }
            )
        ),
    )
    with pytest.raises(AssertionError, match="stale or unreadable"):
        probe.main(gate, pin_reader=lambda _ref: frozenset({"9.9.9"}))
    monkeypatch.setattr(
        probe,
        "poll_until_healthy",
        lambda *a, **k: SimpleNamespace(body="not-json"),
    )
    with pytest.raises(AssertionError, match="invalid JSON"):
        probe.main(gate, pin_reader=lambda _ref: frozenset({"9.9.9"}))


def test_probe_health_retries_transient_http_zero_and_fails_when_exhausted(
    monkeypatch,
) -> None:
    """Transient HTTP 0 timeouts retry up to HEALTH_POLL_MAX_ATTEMPTS within smoke budget."""
    probe = _load("probe_health_retry", SERVICE_DIR / "probe_health.py")
    assert probe.HEALTH_POLL_MAX_ATTEMPTS == 3
    worst_case_seconds = (
        probe.HEALTH_POLL_MAX_ATTEMPTS * probe.GATE_REQUEST_TIMEOUT_SECONDS
        + (probe.HEALTH_POLL_MAX_ATTEMPTS - 1) * probe.HEALTH_POLL_RETRY_SECONDS
    )
    assert worst_case_seconds < 60

    calls = 0

    def _transient_get(timeout: float = 10.0):
        def _get(_url: str) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return 0, "timed out"
            return 200, json.dumps({"ok": True, "service": "platform/todo"})

        return _get

    monkeypatch.setattr(probe, "default_http_get", _transient_get)
    assert (
        probe.main(
            [
                "https://x.example",
                "--require-service",
                "platform/todo",
                "--retry-interval",
                "0",
            ]
        )
        == 0
    )
    assert calls == 2

    calls = 0

    def _always_zero_get(timeout: float = 10.0):
        def _get(_url: str) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            return 0, "timed out"

        return _get

    monkeypatch.setattr(probe, "default_http_get", _always_zero_get)
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        probe.main(["https://x.example", "--retry-interval", "0"])
    assert calls == 3

    with pytest.raises(SystemExit):
        probe.main(["https://x.example", "--attempts", "0"])
    with pytest.raises(SystemExit):
        probe.main(["https://x.example", "--retry-interval", "-1"])


def test_probe_health_runs_standalone_with_hook_pythonpath() -> None:
    """Hook runner runs probe_health with cwd=platform/30.todo and PYTHONPATH=. only."""
    import ast
    import os
    import socket
    import sys

    script = SERVICE_DIR / "probe_health.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    imported = [
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    ] + [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    ]
    assert not any(mod == "common" or mod.startswith("common.") for mod in imported), (
        f"probe_health.py must stay standalone under hook PYTHONPATH=.: {imported}"
    )

    proc = subprocess.run(
        [sys.executable, "probe_health.py", "--help"],
        cwd=SERVICE_DIR,
        env={"PYTHONPATH": ".", "PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--gate" in proc.stdout
    assert "ModuleNotFoundError" not in proc.stderr

    probe = _load("probe_health_standalone", script)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    status, detail = probe.default_http_get(timeout=0.5)(
        f"http://127.0.0.1:{closed_port}/api/health"
    )
    assert status == 0
    assert detail

    sleeps: list[float] = []
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        probe.poll_until_healthy(
            "http://127.0.0.1/api/health",
            http_get=lambda _u: (503, "starting"),
            max_attempts=2,
            interval_seconds=1.5,
            sleep=sleeps.append,
        )
    assert sleeps == [1.5]


def test_todo_v4_15_app_compose_env_overrides_preview_uses_staging_bucket() -> None:
    """PR #2293: Preview envs share the staging bucket and Staging Authentik endpoint."""
    deploy_mod = _load(
        "todo_v4_15_app_deploy",
        ROOT / "todo_v4_15/todo_v4_15/10.app/deploy.py",
    )
    deployer = deploy_mod.AppDeployer()
    assert deployer.compose_env_overrides(
        env="pr-123", domain="zitian.party", env_suffix="-pr-123"
    ) == {
        "S3_BUCKET": "todo-v4-15-staging",
        "AUTHENTIK_ENDPOINT": "http://platform-authentik-server-staging:9000/-/health/live/",
    }
    assert deployer.compose_env_overrides(
        env="branch-main", domain="zitian.party", env_suffix="-branch-main"
    ) == {
        "S3_BUCKET": "todo-v4-15-staging",
        "AUTHENTIK_ENDPOINT": "http://platform-authentik-server-staging:9000/-/health/live/",
    }
    assert deployer.compose_env_overrides(
        env="staging", domain="zitian.party", env_suffix="-staging"
    ) == {"S3_BUCKET": "todo-v4-15-staging"}
    assert deployer.compose_env_overrides(
        env="production", domain="zitian.party", env_suffix=""
    ) == {"S3_BUCKET": "todo-v4-15"}
