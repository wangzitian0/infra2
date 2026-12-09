"""Tests for the internal fixed-compose app deploy backend used by deploy_v2."""

from __future__ import annotations

import functools
from pathlib import Path
from types import SimpleNamespace

import base64

import pytest

from common.deploy.steps import app_rollout as dp
from common.deploy.steps.app_rollout import (
    AppRolloutDeps as PromoteDeps,
    AppRolloutOptions as PromoteOptions,
    ensure_generated_secrets as _real_ensure_generated_secrets,
)
from common.deploy.queue import parse_epoch_seconds
from common.tests.compose_env import container_env
from common.tests.fakes import dokploy_projects

# A realistic full commit sha and its 7-char short form (the tag images are published
# under). resolve_to_sha returns a full sha; IMAGE_TAG must be the short form.
FULL_SHA = "1af32e6daf17e2c58383dd2c0bfaea13bc11e517"
SHORT_SHA = "1af32e6"
FIXED_FINANCE_REPORT_COMPOSE = (
    Path(__file__).parents[2] / "finance_report/finance_report/10.app/compose.yaml"
)
FIXED_TRUEALPHA_COMPOSE = (
    Path(__file__).parents[2] / "truealpha/truealpha/10.app/compose.yaml"
)
COLLECTOR_OTLP_HTTP = "http://platform-signoz-otel-collector:4318"

# These ids are fake Dokploy state of this test, not constants of the repository.
# (project, environment) -> the (compose name, compose id) of each compose.
APP_COMPOSES: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {
    ("finance_report", "staging"): (("app", "A6V-hbJlgHMwgPDoTDnhH"),),
    ("finance_report", "production"): (("app", "lNn9gVS1Zyw79Jzw5dlbu"),),
    ("truealpha", "staging"): (("app", "w4zo_fm9d2PnUY8ULzNO7"),),
    ("truealpha", "production"): (("app", "j-gIAk0GfF0bGOitZN-og"),),
}


class FakeDokploy:
    """Records the compose env-update + deploy calls instead of hitting Dokploy."""

    def __init__(self, deployments=None, env_str=None, composes=None):
        self.updated: list[tuple[str, dict]] = []
        self.replace_flags: list[bool] = []
        self.deployed: list[str] = []
        self.branch_updates: list[tuple[str, str]] = []
        self.source_updates: list[tuple[str, dict]] = []
        # list, or callable(self) -> list, used by wait_for_rollout's rollout poll.
        self._deployments = deployments
        # str/callable override for get_compose_env; if None, reflect the last push.
        self._env_str = env_str
        # The state that list_projects answers: an entry of ``composes`` replaces the
        # APP_COMPOSES entry of the same (project, environment).
        self._composes = {**APP_COMPOSES, **(composes or {})}

    def list_projects(self):
        return dokploy_projects(self._composes)

    def update_compose(self, compose_id, **kwargs):
        if "branch" in kwargs:
            self.branch_updates.append((compose_id, kwargs["branch"]))
        self.source_updates.append((compose_id, dict(kwargs)))
        return {}

    def update_compose_env(
        self, compose_id, env_vars=None, env_str=None, *, replace=False
    ):
        self.updated.append((compose_id, dict(env_vars or {})))
        self.replace_flags.append(replace)
        return {}

    def deploy_compose(self, compose_id):
        self.deployed.append(compose_id)
        return {}

    def get_compose_deployments(self, compose_id):
        d = self._deployments
        return d(self) if callable(d) else (d or [])

    # list, or callable(self) -> list, used by the in-service proof (docker.getContainers).
    # Default: a healthy host — every container_name of every registered app compose,
    # for the fixed envs, Up and healthy.
    _containers = None

    def get_containers(self):
        c = self._containers
        if c is not None:
            return c(self) if callable(c) else c
        return healthy_host()

    def get_compose_env(self, compose_id):
        if self._env_str is not None:
            e = self._env_str
            return e(self) if callable(e) else e
        # reflect the last pushed env as a KEY=VALUE blob (effective-config verify reads it)
        if self.updated:
            return "\n".join(f"{k}={v}" for k, v in self.updated[-1][1].items())
        # Baseline: a realistically-provisioned compose already has its AppRole creds
        # (set once at initial `invoke vault.setup-approle`, never touched by promote's
        # own env push) — assert_approle_creds_present reads this BEFORE any push, so
        # this is the state it sees. Tests exercising the missing-creds case override
        # via env_str=.
        return (
            "VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\nVAULT_ADDR=https://vault.zitian.party"
        )


def healthy_host() -> list[dict]:
    """docker.getContainers as a healthy host answers it, for every registered app
    compose in both fixed environments."""

    from common.deploy.compose_compile import load_stack
    from common.deploy.in_service import expected_running_containers
    from common.core.registry import service_attrs

    rows = []
    for meta in service_attrs().values():
        if not meta.compose_path or "/10.app/" not in meta.compose_path:
            continue
        # The compiled text holds the vault-agent sidecar of an x-infra2 stack (#1822).
        text = load_stack(meta.compose_path).compiled
        for suffix in ("", "-staging"):
            for name in expected_running_containers(text, suffix).values():
                rows.append(
                    {
                        "name": name,
                        "state": "running",
                        "status": "Up 9 seconds (healthy)",
                    }
                )
    return rows


# The fake infra2 ref that most tests below pass as iac_ref reads the working tree.
FAKE_IAC_REF = "b" * 40
pytestmark = pytest.mark.usefixtures("fake_iac_ref_reads_the_working_tree")


@pytest.fixture(autouse=True)
def _stub_secret_provisioning(monkeypatch):
    """deploy() now self-heals missing Vault-generated secrets before mutating
    (truealpha#447 — see ensure_generated_secrets), via a real dynamic import +
    a real Vault-backed secrets_backend() call. That is a different external
    system than the Dokploy `client` this whole file fakes, and none of the
    tests below care about it — so neutralize it by default; the dedicated
    tests in the "generated-secret provisioning" section re-arm it via their
    own monkeypatch.
    """
    monkeypatch.setattr(dp, "ensure_generated_secrets", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _stub_schema_gate(monkeypatch):
    """deploy() now runs the #698 pre-deploy schema gate over SSH before mutating
    (common.deploy.schema_gate) for any registered service (finance_report/app today).
    That is real SSH/docker, a different external system than the Dokploy `client`
    this whole file fakes — neutralize it by default (a passing ROLLBACK_CLASS); the
    dedicated tests in the "pre-deploy schema gate" section re-arm it via their own
    monkeypatch on the schema_gate module itself.

    The host of these tests holds the sidecar of each service (``instance_absent`` is
    false): the first-deploy tests set their own answer.
    """
    monkeypatch.setattr(dp.schema_gate, "run_schema_gate", lambda *a, **k: "A")
    monkeypatch.setattr(dp.schema_gate, "instance_absent", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _stub_public_health(monkeypatch):
    """deploy() with wait=True now polls public /api/health (#569). Neutralize the default
    network HTTP getter so unit tests without an explicit http_get do not hit live DNS;
    dedicated smoke tests pass an explicit http_get or override default_http_get."""

    monkeypatch.setattr(
        dp,
        "default_http_get",
        lambda **_kw: (
            lambda _url: (
                200,
                '{"status": "ok", "version": "deadbeef", "git_sha": "deadbeef"}',
            )
        ),
    )


def test_staging_deploy_assembles_axes_and_triggers():
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )

    # the plan keeps the canonical full sha as the commit identity...
    assert plan.sha == FULL_SHA
    assert plan.compose_id == "A6V-hbJlgHMwgPDoTDnhH"
    assert plan.data == "staging"
    # ...but the pushed env uses the short, image-addressable form (registry tag).
    cid, env = client.updated[0]
    assert cid == "A6V-hbJlgHMwgPDoTDnhH"
    assert env["IMAGE_TAG"] == SHORT_SHA
    assert env["GIT_COMMIT_SHA"] == SHORT_SHA
    assert env["NEXT_PUBLIC_APP_URL"] == "https://report-staging.zitian.party"
    assert env["ENV_SUFFIX"] == "-staging"
    assert env["INFRA_IDENTITY_SCHEMA"] == "v1"
    assert env["INFRA_SERVICE_ID"] == "finance_report/app"
    assert env["INFRA_ENVIRONMENT"] == "staging"
    assert env["INFRA_SERVICE_VERSION"] == SHORT_SHA
    assert env["INFRA_IAC_REF"] == "b" * 40
    assert "deployment.environment.name=staging" in env["OTEL_RESOURCE_ATTRIBUTES"]
    assert client.deployed == ["A6V-hbJlgHMwgPDoTDnhH"]


def test_a_deploy_stops_before_any_write_when_dokploy_has_no_compose_with_the_names():
    # Staging holds only the compose of another service. Production holds an "app".
    client = FakeDokploy(
        composes={("finance_report", "staging"): (("postgres", "other-id"),)}
    )
    with pytest.raises(ValueError, match="Dokploy has 0 composes named"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert client.source_updates == []
    assert client.updated == []
    assert client.deployed == []


def test_a_deploy_stops_before_any_write_when_two_composes_share_the_names():
    # The deploy must not select one of two composes.
    client = FakeDokploy(
        composes={
            ("finance_report", "staging"): (
                ("app", "A6V-hbJlgHMwgPDoTDnhH"),
                ("app", "second-id"),
            )
        }
    )
    with pytest.raises(ValueError, match="Dokploy has 2 composes named"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert client.source_updates == []
    assert client.updated == []
    assert client.deployed == []


def test_fixed_finance_report_backend_health_budget_covers_cold_start():
    """The fixed stack must tolerate the same migration-heavy boot as preview."""
    from common.tests.conftest import assert_backend_cold_start_budget

    assert_backend_cold_start_budget(
        FIXED_FINANCE_REPORT_COMPOSE, "\n  prefect-worker:"
    )


def _plain_app_stack(monkeypatch, compose_path: str) -> None:
    """Point finance_report/app at a plain (non x-infra2) compose file."""
    import dataclasses

    import common.core.registry as registry

    fake = dict(registry.service_attrs())
    fake["finance_report/app"] = dataclasses.replace(
        fake["finance_report/app"], compose_path=compose_path
    )
    monkeypatch.setattr(registry, "service_attrs", lambda: fake)


def test_branch_is_reasserted_on_every_deploy_when_given(monkeypatch):
    # truealpha#447 root cause: a fixed compose's Dokploy github-source ref is whatever
    # it was set to at creation and never advances on its own — deploy_v2's iac_ref was
    # validated/recorded but never reached the actual git source Dokploy clones. branch
    # must be re-asserted on every call for a plain (github) stack.
    _plain_app_stack(monkeypatch, "platform/21.portal/compose.yaml")
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40, branch="v1.1.38"),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert client.source_updates == [
        (
            "A6V-hbJlgHMwgPDoTDnhH",
            {
                "source_type": "github",
                "repository": "infra2",
                "owner": "wangzitian0",
                "composePath": "platform/21.portal/compose.yaml",
                "branch": "v1.1.38",
            },
        )
    ]


def test_branch_omitted_leaves_a_plain_composes_source_untouched(monkeypatch):
    # A plain stack without a branch: no update_compose call at all.
    _plain_app_stack(monkeypatch, "platform/21.portal/compose.yaml")
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert client.source_updates == []


@pytest.mark.parametrize(
    ("service", "compose_id", "compose_path"),
    [
        (
            "finance_report/app",
            "A6V-hbJlgHMwgPDoTDnhH",
            "finance_report/finance_report/10.app/compose.yaml",
        ),
        (
            "truealpha/app",
            "w4zo_fm9d2PnUY8ULzNO7",
            "truealpha/truealpha/10.app/compose.yaml",
        ),
    ],
)
@pytest.mark.parametrize("branch", [None, "v1.1.38"])
def test_an_x_infra2_app_stack_uploads_its_compiled_text_as_raw(
    service, compose_id, compose_path, branch
):
    """#1822 Slice 3: Dokploy has no checkout to compile, so the promote uploads the
    compiled text as sourceType=raw before the deploy. The git branch does not apply."""
    from common.deploy.compose_compile import load_stack

    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service=service, iac_ref="b" * 40, branch=branch),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    compiled = load_stack(compose_path).compiled
    assert "vault-agent:" in compiled and "x-infra2" not in compiled
    assert client.source_updates == [
        (
            compose_id,
            {
                "compose_file": compiled,
                "source_type": "raw",
                "autoDeploy": False,
                "composePath": "./docker-compose.yml",
            },
        )
    ]
    assert client.branch_updates == []
    assert client.deployed == [compose_id]


TAG_SHA = "c" * 40


def test_the_deployed_compose_is_the_stack_file_at_iac_ref_not_the_checkout(
    monkeypatch,
):
    """Deploy provenance (#1822 Slice 3): a production promote runs from main with the
    approved tag as iac_ref. The raw upload must compile the tag's file, not main's."""
    import common.deploy.config_drift as config_drift

    path = "finance_report/finance_report/10.app/compose.yaml"
    root = Path(__file__).parents[2]
    checkout = (root / path).read_text(encoding="utf-8")
    marker = "      DEBUG: ${DEBUG:-false}\n"
    assert marker in checkout
    at_tag = checkout.replace(marker, "      DEBUG: at-the-tag\n", 1)
    real = config_drift.contents_at_ref

    def contents_at_ref(ref, paths):
        if ref != TAG_SHA:
            return real(ref, paths)
        out = {p: (root / p).read_bytes() for p in paths if (root / p).is_file()}
        if path in out:
            out[path] = at_tag.encode()
        return out

    monkeypatch.setattr(config_drift, "contents_at_ref", contents_at_ref)
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref=TAG_SHA),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    uploaded = client.source_updates[0][1]["compose_file"]
    assert "DEBUG: at-the-tag" in uploaded
    assert "${DEBUG:-false}" not in uploaded


def test_a_plain_stack_file_at_iac_ref_keeps_the_github_branch(monkeypatch):
    """A promote of a tag from before the move (for example a rollback) runs that tag's
    plain file: the record goes back to the GitHub source at the tag, with no raw text."""
    import common.deploy.config_drift as config_drift

    path = "finance_report/finance_report/10.app/compose.yaml"
    plain = "services:\n  backend:\n    image: x\n"
    real = config_drift.contents_at_ref
    monkeypatch.setattr(
        config_drift,
        "contents_at_ref",
        lambda ref, paths: (
            {path: plain.encode()} if ref == "v0.0.1" else real(ref, paths)
        ),
    )
    assert dp.rollout_source_fields(
        "finance_report/app", branch="v0.0.1", iac_ref="v0.0.1"
    ) == {
        "source_type": "github",
        "repository": "infra2",
        "owner": "wangzitian0",
        "composePath": path,
        "branch": "v0.0.1",
    }


def test_a_release_template_without_a_compiled_sidecar_stops_the_deploy(monkeypatch):
    import common.deploy.config_drift as config_drift

    path = "finance_report/finance_report/10.app/compose.yaml"
    no_vault = (
        "x-infra2: {}\nservices:\n  frontend:\n    image: x\n"
        "    container_name: finance_report-frontend${ENV_SUFFIX}\n"
    )
    real = config_drift.contents_at_ref

    def contents_at_ref(ref, paths):
        out = real("HEAD", paths) if ref == "v0.0.2" else real(ref, paths)
        if ref == "v0.0.2" and path in paths:
            out[path] = no_vault.encode()
        return out

    monkeypatch.setattr(config_drift, "contents_at_ref", contents_at_ref)
    monkeypatch.setenv("VAULT_SECRETS_TEMPLATE", base64.b64encode(b"K=1\n").decode())
    with pytest.raises(dp.ReleaseTemplateMismatch, match="no x-infra2.vault sidecar"):
        dp.rollout_source_fields("finance_report/app", branch=None, iac_ref="v0.0.2")


def _release_template(service: str) -> str:
    from common.deploy.compose_compile import vault_template_for

    project = service.split("/")[0]
    path = f"{project}/{project}/10.app/compose.yaml"
    text = (Path(__file__).parents[2] / path).read_text(encoding="utf-8")
    template = vault_template_for(path, text)
    assert template
    return template


def test_an_equal_release_template_deploys_the_compiled_stack(monkeypatch):
    template = _release_template("finance_report/app")
    monkeypatch.setenv(
        "VAULT_SECRETS_TEMPLATE", base64.b64encode(template.encode()).decode()
    )
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert client.source_updates[0][1]["source_type"] == "raw"
    assert client.deployed == ["A6V-hbJlgHMwgPDoTDnhH"]


@pytest.mark.parametrize(
    "injected",
    [
        # A release that adds a Vault field the infra2 manifest copy does not have.
        lambda t: base64.b64encode((t + "EXTRA=1\n").encode()).decode(),
        # Not base64.
        lambda t: "%%% not base64 %%%",
    ],
    ids=["template-differs", "not-base64"],
)
@pytest.mark.parametrize("service", ["finance_report/app", "truealpha/app"])
def test_a_release_template_mismatch_stops_before_any_dokploy_write(
    monkeypatch, service, injected
):
    """The compiled sidecar embeds its template and ignores VAULT_SECRETS_TEMPLATE, so a
    release template that differs must stop the deploy before Dokploy is touched."""
    monkeypatch.setenv("VAULT_SECRETS_TEMPLATE", injected(_release_template(service)))
    client = FakeDokploy()
    with pytest.raises(dp.ReleaseTemplateMismatch):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(service=service, iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert client.source_updates == []
    assert client.updated == []
    assert client.deployed == []


def test_truealpha_staging_deploy_resolves_its_own_compose_and_identity():
    # #500: a second bespoke app's fixed-compose deploy, generalized from the
    # finance_report-only path above. Same shape, different service/compose/identity —
    # proves the generalization didn't just special-case finance_report's literals.
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )

    assert plan.compose_id == "w4zo_fm9d2PnUY8ULzNO7"
    cid, env = client.updated[0]
    assert cid == "w4zo_fm9d2PnUY8ULzNO7"
    assert env["IMAGE_TAG"] == SHORT_SHA
    assert env["NEXT_PUBLIC_APP_URL"] == "https://truealpha-staging.zitian.party"
    assert env["ENV_SUFFIX"] == "-staging"
    assert env["INFRA_SERVICE_ID"] == "truealpha/app"
    # the two truealpha images (app-web, llm-service) share one IMAGE_TAG by design
    # (confirmed against the live compose: both read ${IMAGE_TAG:-latest}) — nothing
    # else to assert here since promote.py pushes a single compose-level env, not
    # per-image tags.


def test_app_domain_override_does_not_leak_into_the_shared_control_plane_endpoints():
    # truealpha/app routes its own public traffic under truealpha.club (Deployer.domain,
    # #550) while Vault/SigNoz stay the single shared zitian.party instance. #561 fixed
    # this conflation in tools/deploy_v2.py's Dokploy-client-host build only — promote.py's
    # vault./otel. sites (this test) were NOT part of that fix: a truealpha deploy's OTLP
    # endpoint still pointed at otel.truealpha.club (no collector there — every truealpha
    # deploy silently shipped a broken telemetry endpoint to the frontend), and the same
    # conflation would send the Vault preflight probe to vault.truealpha.club (a Cloudflare
    # 526 — dormant here only because AppRole auth skips that preflight).
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="truealpha.club"),
    )
    cid, env = client.updated[0]
    assert cid == plan.compose_id
    # app's OWN routing: follows the override, unchanged.
    assert env["NEXT_PUBLIC_APP_URL"] == "https://truealpha-staging.truealpha.club"
    assert env["INTERNAL_DOMAIN"] == "truealpha.club"
    # shared control plane: NEVER follows the override.
    assert (
        env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]
        == "https://otel.zitian.party/v1/traces"
    )


def test_truealpha_prod_deploy_resolves_its_own_compose_and_identity():
    # truealpha/app's production compose went live 2026-07-19 (Vault AppRole + app
    # secret + MinIO bucket provisioned, postgres + app deployed and health-checked).
    # It serves on its own domain, as the receiver passes it (Deployer.domain) — mirrors
    # the staging test above, prod env.
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "prod",
        FULL_SHA,
        options=PromoteOptions(
            service="truealpha/app", staging_validated=True, iac_ref="b" * 40
        ),
        deps=PromoteDeps(client=client, domain="truealpha.club"),
    )

    assert plan.compose_id == "j-gIAk0GfF0bGOitZN-og"
    cid, env = client.updated[0]
    assert cid == "j-gIAk0GfF0bGOitZN-og"
    assert env["NEXT_PUBLIC_APP_URL"] == "https://truealpha.club"
    assert env["ENV_SUFFIX"] == ""
    assert env["INFRA_SERVICE_ID"] == "truealpha/app"
    assert env["INFRA_ENVIRONMENT"] == "production"
    assert client.deployed == ["j-gIAk0GfF0bGOitZN-og"]


@pytest.mark.parametrize(
    ("env_type", "deploy_environment", "env_suffix"),
    [("staging", "staging", "-staging"), ("prod", "production", "")],
)
def test_truealpha_llm_container_receives_the_collector_endpoint_and_issued_identity(
    env_type, deploy_environment, env_suffix
):
    """infra2#906: truealpha's llm-service exports telemetry to the shared SigNoz the way
    finance_report's backend does. The deploy issues the identity; the compose hands it to
    the container. Resolving the compose against the env THIS path pushes is the only
    check that proves the container gets it (a deploy-side assertion alone passed while
    truealpha's compose consumed none of it, and the service sent nothing for weeks)."""
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        env_type,
        FULL_SHA,
        options=PromoteOptions(
            service="truealpha/app", staging_validated=True, iac_ref="b" * 40
        ),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    _, pushed = client.updated[0]

    llm = container_env(FIXED_TRUEALPHA_COMPOSE, "llm", pushed)
    assert llm["OTEL_EXPORTER_OTLP_ENDPOINT"] == COLLECTOR_OTLP_HTTP
    assert llm["OTEL_SERVICE_NAME"] == "truealpha-app"
    attributes = dict(
        pair.split("=", 1) for pair in llm["OTEL_RESOURCE_ATTRIBUTES"].split(",")
    )
    assert attributes["deployment.environment.name"] == deploy_environment
    assert attributes["service.name"] == llm["OTEL_SERVICE_NAME"]
    assert attributes["infra.service.id"] == "truealpha/app"
    assert attributes["service.version"] == SHORT_SHA
    assert attributes["infra.iac.ref"] == "b" * 40

    # The endpoint turns export ON and the service refuses to start on it without the
    # identity above, so it must reach no container that is not handed the identity too
    # (finance_report's worker crash-looped staging on exactly this, 2026-09-10).
    for service in ("web", "vault-agent"):
        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in container_env(
            FIXED_TRUEALPHA_COMPOSE, service, pushed
        ), service


def test_truealpha_staging_deploy_sets_app_host():
    """truealpha#474: promote.deploy is the ACTUAL code path a staging/prod
    deploy_v2 run for this fixed app executes (confirmed live: it never calls
    Deployer.compose_env_base at all). AppDeployer.compose_env_overrides was
    previously wired into compose_env_base, which nothing on this path calls --
    APP_HOST silently never reached Dokploy, and the compose's Traefik Host()
    rule rendered as the literal, unmatchable `Host()` on a real deploy despite
    every compose_env_base-level unit test passing. Assert against THIS path."""
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    _, env = client.updated[0]
    assert env["APP_HOST"] == "truealpha-staging.zitian.party"


def test_truealpha_prod_deploy_sets_app_host_to_the_bare_domain():
    """truealpha#474: production has no ENV_SUFFIX to disambiguate, so it must be the
    bare domain, not truealpha.<domain> (the truealpha.truealpha.club bug)."""
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "prod",
        FULL_SHA,
        options=PromoteOptions(
            service="truealpha/app", staging_validated=True, iac_ref="b" * 40
        ),
        deps=PromoteDeps(client=client, domain="truealpha.club"),
    )
    _, env = client.updated[0]
    assert env["APP_HOST"] == "truealpha.club"


def test_finance_report_deploy_has_no_app_host_override():
    """The default Deployer.compose_env_overrides is a no-op: a service with no
    override (finance_report/app) must not gain a stray APP_HOST key."""
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging", FULL_SHA, deps=PromoteDeps(client=client, domain="zitian.party")
    )
    _, env = client.updated[0]
    assert "APP_HOST" not in env


@pytest.mark.parametrize(
    ("env_name", "domain", "expected_match"),
    [
        ("prod", "zitian.party", "requires a staging deploy"),
        ("preview", "zitian.party", "per-PR dynamic env"),
        ("staging", "zitian.party\nINJECT=1", "invalid domain"),
    ],
)
def test_deploy_rejects_invalid_targets_before_any_side_effect(
    env_name: str, domain: str, expected_match: str
):
    client = FakeDokploy()
    with pytest.raises(ValueError, match=expected_match):
        dp.execute_fixed_rollout(
            env_name, "deadbeef", deps=PromoteDeps(client=client, domain=domain)
        )
    assert client.updated == []
    assert client.deployed == []


def test_prod_deploys_a_staging_validated_digest():
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "prod",
        "deadbeef",
        options=PromoteOptions(staging_validated=True),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert plan.compose_id == "lNn9gVS1Zyw79Jzw5dlbu"
    assert plan.data == "prod"
    assert client.updated[0][1]["NEXT_PUBLIC_APP_URL"] == "https://report.zitian.party"
    assert client.deployed == ["lNn9gVS1Zyw79Jzw5dlbu"]


def test_prod_break_glass_overrides_the_staging_gate():
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "prod",
        "deadbeef",
        options=PromoteOptions(break_glass=True),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert plan.env == "prod"
    assert client.deployed == ["lNn9gVS1Zyw79Jzw5dlbu"]


def test_sha_is_lowercased_via_the_resolver():
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging", "DEADBEEF", deps=PromoteDeps(client=client, domain="zitian.party")
    )
    assert plan.sha == "deadbeef"


def test_data_lane_is_derived_from_env_config_not_caller_supplied():
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging", "deadbeef", deps=PromoteDeps(client=client, domain="zitian.party")
    )
    assert plan.data == "staging"


# --- rollout poll (P2 step 4a) ---------------------------------------------------


def _clock(*ticks):
    it = iter(ticks)
    return lambda: next(it)


def test_wait_for_rollout_returns_when_a_new_record_reaches_done():
    # poll 1: the new record is still running; poll 2: it is done.
    snapshots = iter(
        [
            [{"id": "old", "status": "done"}, {"id": "new", "status": "running"}],
            [{"id": "new", "status": "done"}],
        ]
    )
    client = FakeDokploy(deployments=lambda _self: next(snapshots))
    record = dp.wait_for_rollout(
        client, "cmp", {"old"}, interval=0, _sleep=lambda _s: None, _now=_clock(0, 1)
    )
    assert record["id"] == "new"


def test_wait_for_rollout_raises_on_a_new_record_error():
    client = FakeDokploy(deployments=[{"id": "new", "status": "error"}])
    with pytest.raises(RuntimeError, match="rollout entered error"):
        dp.wait_for_rollout(
            client, "cmp", {"old"}, _sleep=lambda _s: None, _now=_clock(0)
        )


def test_wait_for_rollout_times_out_if_no_new_record_finishes():
    # the new record never leaves running; the clock crosses the deadline.
    client = FakeDokploy(deployments=[{"id": "new", "status": "running"}])
    with pytest.raises(TimeoutError, match="did not finish"):
        dp.wait_for_rollout(
            client,
            "cmp",
            {"old"},
            timeout=600,
            _sleep=lambda _s: None,
            _now=_clock(0, 700),
        )


def test_wait_for_rollout_ignores_pre_existing_records():
    # only `before_ids`-excluded records count; an old done record must not satisfy it.
    client = FakeDokploy(deployments=[{"id": "old", "status": "done"}])
    with pytest.raises(TimeoutError):
        dp.wait_for_rollout(
            client,
            "cmp",
            {"old"},
            timeout=600,
            _sleep=lambda _s: None,
            _now=_clock(0, 700),
        )


# --- infra2#525: rollout cross-contamination -------------------------------------


def test_wait_for_rollout_ignores_a_record_from_an_unrelated_concurrent_deploy():
    """infra2#525 finding 2: before_ids alone can't tell an unrelated deploy's rollout
    record apart from our own -- if a second, unrelated deploy_compose() call lands
    between our before_ids snapshot and our own trigger, its resulting record is also
    "not in before_ids" and looks new to us. Dokploy gives no correlation id, so the
    only available signal is the start timestamp: a record that started BEFORE we
    called our own deploy_compose() cannot be ours. Construct exactly that: an
    unrelated record appears first (predates our trigger), then our own record
    appears later -- the function must wait past the unrelated one and return ours,
    not report the unrelated deploy's outcome as our own.
    """
    unrelated = {
        "id": "unrelated-deploy",
        "status": "done",
        "createdAt": "2026-07-18T00:00:00.000Z",
    }
    ours = {
        "id": "our-deploy",
        "status": "done",
        "createdAt": "2026-07-18T00:05:00.000Z",
    }
    # poll 1: only the unrelated record has shown up yet; poll 2: ours has landed too.
    snapshots = iter([[unrelated], [unrelated, ours]])
    client = FakeDokploy(deployments=lambda _self: next(snapshots))
    trigger_epoch = parse_epoch_seconds("2026-07-18T00:04:00.000Z")

    record = dp.wait_for_rollout(
        client,
        "cmp",
        set(),
        interval=0,
        _sleep=lambda _s: None,
        _now=_clock(0, 1),
        min_started_at=trigger_epoch,
    )

    assert record["id"] == "our-deploy"


def test_wait_for_rollout_times_out_if_only_an_unrelated_record_ever_appears():
    """Complements the test above: if the ONLY "new" record is the unrelated one and
    our own never shows up, the function must time out rather than falsely report the
    unrelated deploy's "done" status as our own."""
    unrelated = {
        "id": "unrelated-deploy",
        "status": "done",
        "createdAt": "2026-07-18T00:00:00.000Z",
    }
    client = FakeDokploy(deployments=[unrelated])
    trigger_epoch = parse_epoch_seconds("2026-07-18T00:04:00.000Z")

    with pytest.raises(TimeoutError, match="did not finish"):
        dp.wait_for_rollout(
            client,
            "cmp",
            set(),
            timeout=600,
            interval=0,
            _sleep=lambda _s: None,
            _now=_clock(0, 700),
            min_started_at=trigger_epoch,
        )


def test_wait_for_rollout_does_not_exclude_records_with_no_parseable_timestamp():
    """A record with no createdAt/startedAt/updatedAt is ambiguous, not excluded --
    min_started_at only ever rules a record OUT, never rules one in. This keeps
    behavior unchanged for callers/fakes (like the rest of this suite) that don't
    populate timestamps on their deployment records."""
    client = FakeDokploy(deployments=[{"id": "new", "status": "done"}])

    record = dp.wait_for_rollout(
        client,
        "cmp",
        set(),
        interval=0,
        _sleep=lambda _s: None,
        _now=_clock(0, 1),
        min_started_at=parse_epoch_seconds("2026-07-18T00:04:00.000Z"),
    )

    assert record["id"] == "new"


def test_deploy_with_wait_snapshots_before_then_polls_the_new_record():
    # before deploy: only the old record; after deploy_compose: a new done record.
    def deployments(self):
        if self.deployed:
            return [{"id": "old", "status": "done"}, {"id": "new", "status": "done"}]
        return [{"id": "old", "status": "done"}]

    client = FakeDokploy(deployments=deployments)
    plan = dp.execute_fixed_rollout(
        "staging",
        "deadbeef",
        options=PromoteOptions(wait=True),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert plan.sha == "deadbeef"
    assert client.deployed == ["A6V-hbJlgHMwgPDoTDnhH"]


def test_deploy_without_wait_does_not_poll_deployments():
    # default wait=False: the rollout poll is never consulted. The one read of the
    # deployments is the first-deploy check of the schema gate, before the deploy.
    calls = []
    client = FakeDokploy(
        deployments=lambda self: calls.append(len(self.deployed)) or []
    )
    dp.execute_fixed_rollout(
        "staging", "deadbeef", deps=PromoteDeps(client=client, domain="zitian.party")
    )
    assert calls == [0]


# --- deterministic SHA-256 content hash & skip ------------------------------------


def test_deploy_sets_deterministic_sha256_hash_and_static_infra_keys(monkeypatch):
    import re
    import common.deploy.config_drift as config_drift

    real = config_drift.contents_at_ref
    monkeypatch.setattr(
        config_drift,
        "contents_at_ref",
        lambda ref, paths: real("b" * 40 if ref == "a" * 40 else ref, paths),
    )
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="a" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party", now=lambda: 1000),
    )
    h1 = plan.env_vars["CONFIGURATION_SHA256"]
    assert re.fullmatch(r"[0-9a-f]{64}", h1)
    assert "IAC_CONFIG_HASH" not in plan.env_vars
    assert plan.env_vars["COMPOSE_PROFILES"] == "app"
    assert plan.env_vars["TRAEFIK_ENABLE"] == "true"
    assert plan.env_vars["INTERNAL_DOMAIN"] == "zitian.party"
    assert plan.skipped is False

    # Pure-infra iac_ref change without compiled compose or env change keeps the same hash,
    # while still updating OTEL_RESOURCE_ATTRIBUTES / OTEL_WORKER_RESOURCE_ATTRIBUTES / INFRA_IAC_REF.
    client2 = FakeDokploy()
    plan2 = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client2, domain="zitian.party", now=lambda: 2000),
    )
    assert plan2.env_vars["CONFIGURATION_SHA256"] == h1
    assert plan2.env_vars["INFRA_IAC_REF"] == "b" * 40
    assert "infra.iac.ref=" + ("b" * 40) in plan2.env_vars["OTEL_RESOURCE_ATTRIBUTES"]


def test_content_hash_changes_when_image_tag_or_env_changes():
    c1 = FakeDokploy()
    c2 = FakeDokploy()
    c3 = FakeDokploy()
    h1 = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(image_ref="v1.0.0", iac_ref="b" * 40),
        deps=PromoteDeps(client=c1, domain="zitian.party"),
    ).env_vars["CONFIGURATION_SHA256"]
    h2 = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(image_ref="v1.0.1", iac_ref="b" * 40),
        deps=PromoteDeps(client=c2, domain="zitian.party"),
    ).env_vars["CONFIGURATION_SHA256"]
    h3 = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(image_ref="v1.0.0", iac_ref="b" * 40),
        deps=PromoteDeps(client=c3, domain="other.party"),
    ).env_vars["CONFIGURATION_SHA256"]
    assert h1 != h2
    assert h1 != h3


def test_deploy_replaces_compose_env_and_removes_model_overrides():
    import inspect

    assert not hasattr(dp, "model_overrides_from_env")
    assert list(inspect.signature(dp.execute_fixed_rollout).parameters) == [
        "env",
        "code",
        "options",
        "deps",
    ]
    assert (
        "model_overrides" not in inspect.signature(dp.build_fixed_env_vars).parameters
    )
    for bad_kw in (
        {"domain": "zitian.party"},
        {"client": FakeDokploy()},
        {"wait": True},
        {"iac_ref": "b" * 40},
    ):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            dp.execute_fixed_rollout("staging", FULL_SHA, **bad_kw)

    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        "deadbeef",
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert client.replace_flags == [True]
    assert plan.env_vars["ENV"] == "staging"
    assert plan.env_vars["VAULT_ADDR"] == "http://vault:8200"
    assert "PRIMARY_MODEL" not in plan.env_vars
    assert "OCR_MODEL" not in plan.env_vars
    assert "VISION_MODEL" not in plan.env_vars


# --- #290's fixed staging/prod twin: assert_approle_creds_present ----------------


def test_assert_approle_creds_present_passes_when_all_three_present():
    # finance_report/app's real compose.yaml declares VAULT_ROLE_ID/SECRET_ID; the
    # FakeDokploy default baseline env already carries all three creds.
    dp.assert_approle_creds_present("finance_report/app", FakeDokploy(), "cmp")


def test_assert_approle_creds_present_raises_when_all_missing():
    client = FakeDokploy(env_str="")
    with pytest.raises(ValueError, match="VAULT_ROLE_ID, VAULT_SECRET_ID, VAULT_ADDR"):
        dp.assert_approle_creds_present("truealpha/app", client, "cmp")


def test_assert_approle_creds_present_raises_when_only_addr_missing():
    client = FakeDokploy(env_str="VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s")
    with pytest.raises(ValueError, match="VAULT_ADDR is missing"):
        dp.assert_approle_creds_present("finance_report/app", client, "cmp")


def test_assert_approle_creds_present_skips_a_non_approle_service(
    tmp_path, monkeypatch
):
    compose = tmp_path / "compose.yaml"
    compose.write_text("services:\n  app:\n    image: example\n")
    fake_meta = SimpleNamespace(compose_path=str(compose))
    monkeypatch.setattr(
        "common.core.registry.service_attrs",
        lambda: {"some/service": fake_meta},
    )
    # Empty env would fail closed if this service used AppRole auth — it doesn't.
    dp.assert_approle_creds_present("some/service", FakeDokploy(env_str=""), "cmp")


def test_assert_approle_creds_present_skips_an_unregistered_service():
    # A service absent from service_attrs() (no static compose file to inspect) is
    # left alone rather than raising — same fail-open-on-unknown as the rest of this
    # module's optional lookups.
    dp.assert_approle_creds_present("not/registered", FakeDokploy(env_str=""), "cmp")


def test_deploy_raises_before_any_mutation_when_approle_creds_missing():
    client = FakeDokploy(env_str="")
    with pytest.raises(ValueError, match="VAULT_ROLE_ID"):
        dp.execute_fixed_rollout(
            "staging", "deadbeef", deps=PromoteDeps(client=client, domain="z.p")
        )
    assert client.updated == []
    assert client.deployed == []
    assert client.branch_updates == []


# --- #698 / Infra-022 TODOWRITE:20: deploy() must gate on the pre-deploy schema check --


def test_deploy_calls_schema_gate_before_any_mutation_when_registered(monkeypatch):
    """finance_report/app IS registered in common.deploy.schema_gate._SCHEMA_CHECK_SPECS —
    a blocking gate must stop deploy() before it touches Dokploy at all."""
    calls = []

    def _record_and_block(service, **kwargs):
        calls.append((service, kwargs))
        raise dp.schema_gate.SchemaGateError("blocked: 2 discrepancies")

    monkeypatch.setattr(dp.schema_gate, "run_schema_gate", _record_and_block)
    client = FakeDokploy()
    with pytest.raises(dp.schema_gate.SchemaGateError, match="blocked"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert len(calls) == 1
    service, kwargs = calls[0]
    assert service == "finance_report/app"
    assert kwargs["compose_path"] == "finance_report/finance_report/10.app/compose.yaml"
    assert kwargs["env_suffix"] == "-staging"
    assert kwargs["image_ref"] == SHORT_SHA
    assert client.updated == []
    assert client.deployed == []
    assert client.branch_updates == []


def test_deploy_skips_schema_gate_for_an_unregistered_service(monkeypatch):
    """truealpha/app has no _SCHEMA_CHECK_SPECS entry — it must not be gated (a future
    service needs registering there first, same as the onboarding SOP already says)."""
    calls = []
    monkeypatch.setattr(
        dp.schema_gate,
        "run_schema_gate",
        lambda *a, **k: calls.append((a, k)) or "A",
    )
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert calls == []  # the gate was never even consulted
    assert client.deployed  # yet the deploy proceeded normally to completion


def test_deploy_runs_no_schema_gate_for_a_first_deploy(monkeypatch):
    """No deployment of the compose is done and the host holds no sidecar. No instance
    holds a schema: the gate has nothing to compare, and the deploy goes on."""
    gate_calls, host_calls = [], []
    monkeypatch.setattr(
        dp.schema_gate, "run_schema_gate", lambda *a, **k: gate_calls.append(k) or "A"
    )
    monkeypatch.setattr(
        dp.schema_gate,
        "instance_absent",
        lambda service, **k: host_calls.append((service, k)) or True,
    )
    client = FakeDokploy(deployments=[{"deploymentId": "d1", "status": "error"}])
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert gate_calls == []
    assert host_calls == [
        (
            "finance_report/app",
            {
                "compose_path": "finance_report/finance_report/10.app/compose.yaml",
                "env_suffix": "-staging",
            },
        )
    ]
    assert plan.rollback_class is None
    assert client.deployed


@pytest.mark.parametrize(
    ("deployments", "absent"),
    [
        ([{"deploymentId": "d1", "status": "done"}], True),
        ([], False),
    ],
    ids=["a-done-deployment", "a-sidecar-on-the-host"],
)
def test_deploy_runs_the_schema_gate_when_an_instance_can_hold_a_schema(
    monkeypatch, deployments, absent
):
    """One fact is not sufficient to skip the gate: a done deployment with no sidecar is
    a stopped instance, and a sidecar with no done deployment is a running one."""
    gate_calls = []

    def _block(service, **_kwargs):
        gate_calls.append(service)
        raise dp.schema_gate.SchemaGateError("blocked: 2 discrepancies")

    monkeypatch.setattr(dp.schema_gate, "run_schema_gate", _block)
    monkeypatch.setattr(dp.schema_gate, "instance_absent", lambda *a, **k: absent)
    client = FakeDokploy(deployments=deployments)
    with pytest.raises(dp.schema_gate.SchemaGateError, match="blocked"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert gate_calls == ["finance_report/app"]
    assert client.deployed == []


def test_deploy_stops_when_the_host_gives_no_answer_about_the_instance(monkeypatch):
    """A host that does not answer is not a host with no instance: the deploy stops."""

    def _no_answer(*_a, **_k):
        raise dp.schema_gate.SchemaGateError("no answer from the host")

    monkeypatch.setattr(dp.schema_gate, "instance_absent", _no_answer)
    client = FakeDokploy()
    with pytest.raises(dp.schema_gate.SchemaGateError, match="no answer"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(iac_ref="b" * 40),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert client.deployed == []


def test_deploy_carries_the_gates_rollback_class_into_the_returned_plan(monkeypatch):
    """run_schema_gate's return value (the ROLLBACK_CLASS, Infra-022 T3.2) must reach
    the caller through DeployPlan -- not be computed and dropped on the floor."""
    monkeypatch.setattr(dp.schema_gate, "run_schema_gate", lambda *a, **k: "C")
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert plan.rollback_class == "C"


def test_deploy_plan_rollback_class_is_none_for_an_unregistered_service():
    """truealpha/app is never gated -- its DeployPlan must say so explicitly (None),
    not silently omit or fabricate a class."""
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert plan.rollback_class is None


# --- truealpha#447: deploy() self-heals this service's generated Vault secrets ---


def test_deploy_calls_ensure_generated_secrets_before_any_mutation(monkeypatch):
    # Same "before any mutation" idiom as the AppRole guard above, but for a
    # self-healing call rather than a hard gate: made to raise here purely to
    # prove ordering, not because a real failure raises (it normally doesn't).
    calls = []

    def _record_and_raise(service, env):
        calls.append((service, env))
        raise ValueError("boom")

    monkeypatch.setattr(dp, "ensure_generated_secrets", _record_and_raise)
    client = FakeDokploy()
    with pytest.raises(ValueError, match="boom"):
        dp.execute_fixed_rollout(
            "prod",
            "deadbeef",
            options=PromoteOptions(service="truealpha/app", staging_validated=True),
            deps=PromoteDeps(client=client, domain="truealpha.club"),
        )
    # env is resolved (prod -> production) before the call, matching identity's env.
    assert calls == [("truealpha/app", "production")]
    assert client.updated == []
    assert client.deployed == []
    assert client.branch_updates == []


def test_deploy_calls_ensure_generated_secrets_with_the_unmapped_staging_env(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(
        dp,
        "ensure_generated_secrets",
        lambda service, env: calls.append((service, env)),
    )
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert calls == [("finance_report/app", "staging")]


class _FakeGeneratedSecretsDeployer:
    def __init__(self):
        self.calls: list[str] = []

    def as_class(self):
        calls = self.calls

        class _Deployer:
            @classmethod
            def ensure_runtime_secrets(cls, *, env):
                calls.append(env)
                return True

        return _Deployer


def test_ensure_generated_secrets_calls_the_services_own_deployer(monkeypatch):
    # Uses the directly-imported real function, not dp.ensure_generated_secrets —
    # the autouse fixture above stubs THAT attribute for every test in this file
    # (these three are exactly the tests that want the real body instead).
    recorder = _FakeGeneratedSecretsDeployer()
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        lambda service: recorder.as_class(),
    )
    _real_ensure_generated_secrets("truealpha/app", "production")
    assert recorder.calls == ["production"]


def test_ensure_generated_secrets_raises_when_provisioning_fails(monkeypatch):
    class _FailingDeployer:
        @classmethod
        def ensure_runtime_secrets(cls, *, env):
            return False

    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class", lambda service: _FailingDeployer
    )
    with pytest.raises(ValueError, match="failed to auto-provision"):
        _real_ensure_generated_secrets("truealpha/app", "staging")


def test_ensure_generated_secrets_is_a_noop_when_the_service_has_no_deployer(
    monkeypatch,
):
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class", lambda service: None
    )
    _real_ensure_generated_secrets("unregistered/service", "staging")  # must not raise


@pytest.mark.parametrize(
    "exc_attr",
    ["VaultAuthError", "VaultConnectionError"],
)
def test_ensure_generated_secrets_degrades_when_this_context_has_no_vault_access(
    monkeypatch, exc_attr
):
    # Real bug found via a live deploy (not caught by mocked unit tests): the
    # app-deploy-request receiver — promote.deploy()'s actual caller in
    # production — has no VAULT_ROOT_TOKEN (deliberately: DOKPLOY_API_KEY /
    # IAC_WEBHOOK_SECRET only). VaultSecrets._load() raises VaultAuthError
    # immediately in that context. A deploy must still proceed — this context
    # simply cannot perform the self-heal, which is not the same as the
    # self-heal having failed.
    from common.security.store import VaultSecrets

    exc_cls = getattr(VaultSecrets, exc_attr)

    class _NoVaultAccessDeployer:
        @classmethod
        def ensure_runtime_secrets(cls, *, env):
            raise exc_cls("no route to Vault in this context")

    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        lambda service: _NoVaultAccessDeployer,
    )
    _real_ensure_generated_secrets("truealpha/app", "production")  # must not raise


def test_deploy_proceeds_when_secret_provisioning_has_no_vault_access(monkeypatch):
    """End-to-end: deploy() itself must not fail closed on this — the whole point
    is that a routine staging/prod deploy keeps working even though its receiver
    has no Vault credentials to self-heal with."""
    from common.security.store import VaultSecrets

    class _NoVaultAccessDeployer:
        @classmethod
        def ensure_runtime_secrets(cls, *, env):
            raise VaultSecrets.VaultAuthError("VAULT_ROOT_TOKEN not set")

        @classmethod
        def compose_env_overrides(cls, *, env, domain, env_suffix):
            return {}

    monkeypatch.setattr(dp, "ensure_generated_secrets", _real_ensure_generated_secrets)
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        lambda service: _NoVaultAccessDeployer,
    )
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging", FULL_SHA, deps=PromoteDeps(client=client, domain="zitian.party")
    )
    assert plan.sha == FULL_SHA
    assert client.deployed  # the deploy still happened


def test_real_truealpha_app_deployer_degrades_without_vault_token(monkeypatch):
    """Real AppDeployer._ensure_vault_secret must propagate VaultAuthError (#2093)."""
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.delenv("VAULT_ROOT_TOKEN", raising=False)
    _real_ensure_generated_secrets("truealpha/app", "staging")  # must not raise


# --- bash-parity: post-deploy effective-config verify ----------------------------


def test_verify_effective_config_hash_returns_on_match():
    client = FakeDokploy(env_str="CONFIGURATION_SHA256=deploy-abc-1\nX=y")
    got = dp.verify_effective_config_hash(
        client, "cmp", "deploy-abc-1", _sleep=lambda _s: None, _now=_clock(0)
    )
    assert got == "deploy-abc-1"


def test_verify_effective_config_hash_raises_if_never_advances():
    client = FakeDokploy(env_str="CONFIGURATION_SHA256=deploy-OLD-0")
    with pytest.raises(RuntimeError, match="never advanced"):
        dp.verify_effective_config_hash(
            client,
            "cmp",
            "deploy-NEW-1",
            timeout=600,
            _sleep=lambda _s: None,
            _now=_clock(0, 700),
        )


def test_verify_effective_config_hash_ignores_the_retired_key():
    """#1802: a compose env that holds only IAC_CONFIG_HASH has no effective hash."""
    client = FakeDokploy(env_str="IAC_CONFIG_HASH=deploy-abc-1")
    with pytest.raises(RuntimeError, match="never advanced"):
        dp.verify_effective_config_hash(
            client,
            "cmp",
            "deploy-abc-1",
            timeout=600,
            _sleep=lambda _s: None,
            _now=_clock(0, 700),
        )


def test_verify_effective_config_hash_tolerates_transient_read_error():
    # first read raises, second returns the match -> must not fail on the blip
    calls = {"n": 0}

    def flaky(_self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Dokploy compose.one blip")
        return "CONFIGURATION_SHA256=deploy-abc-1"

    client = FakeDokploy(env_str=flaky)
    got = dp.verify_effective_config_hash(
        client, "cmp", "deploy-abc-1", _sleep=lambda _s: None, _now=_clock(0, 1, 2)
    )
    assert got == "deploy-abc-1"


def test_deploy_verify_config_confirms_pushed_hash_rolled_out():
    import re

    # the reflecting fake echoes the pushed env back, so the effective hash matches.
    client = FakeDokploy()
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(verify_config=True),
        deps=PromoteDeps(client=client, domain="zitian.party", now=lambda: 1000),
    )
    assert re.fullmatch(r"[0-9a-f]{64}", plan.env_vars["CONFIGURATION_SHA256"])
    assert "IAC_CONFIG_HASH" not in plan.env_vars
    assert client.deployed == ["A6V-hbJlgHMwgPDoTDnhH"]


def test_verify_effective_config_hash_rejects_unexpected_stale_keys():
    client = FakeDokploy(
        env_str="CONFIGURATION_SHA256=deploy-abc-1\nVAULT_ROLE_ID=r\nPRIMARY_MODEL=glm-5.2"
    )
    with pytest.raises(RuntimeError, match="PRIMARY_MODEL"):
        dp.verify_effective_config_hash(
            client,
            "cmp",
            "deploy-abc-1",
            expected_keys={"CONFIGURATION_SHA256", "VAULT_ROLE_ID"},
            _sleep=lambda _s: None,
            _now=_clock(0),
        )


def test_staging_deploy_injects_openpanel_client_id():
    """#372: the per-env OpenPanel client id reaches the compose env on the live
    deploy_v2/deploy_primitive path (it previously only lived in the unused
    pre_compose, so analytics never started)."""
    from common.observability.openpanel import OPENPANEL_CLIENTS

    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging", FULL_SHA, deps=PromoteDeps(client=client, domain="zitian.party")
    )
    _, env = client.updated[0]
    assert env["OPENPANEL_CLIENT_ID"] == OPENPANEL_CLIENTS["staging"]
    assert env["OPENPANEL_ENVIRONMENT"] == "staging"


def test_prod_deploy_injects_openpanel_client_id_normalizing_prod_alias():
    """`prod` (deploy_v2 naming) maps to the `production` OpenPanel project."""
    from common.observability.openpanel import OPENPANEL_CLIENTS

    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "prod",
        FULL_SHA,
        options=PromoteOptions(staging_validated=True),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    _, env = client.updated[0]
    assert env["OPENPANEL_CLIENT_ID"] == OPENPANEL_CLIENTS["production"]
    assert env["OPENPANEL_ENVIRONMENT"] == "production"


def test_truealpha_deploy_isolates_openpanel_client_and_uses_platform_domain():
    """truealpha/app must never inherit finance_report's OpenPanel client ID and must
    point OPENPANEL_API_URL / OPENPANEL_SCRIPT_URL at the platform domain rather than
    truealpha.club."""
    client = FakeDokploy()
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(client=client, domain="truealpha.club"),
    )
    _, env = client.updated[0]
    assert env["OPENPANEL_CLIENT_ID"] == ""
    assert env["OPENPANEL_ENVIRONMENT"] == ""
    assert env["OPENPANEL_API_URL"] == "https://openpanel.zitian.party/api"
    assert env["OPENPANEL_SCRIPT_URL"] == "https://openpanel.zitian.party/op1.js"

    from common.observability.openpanel import OPENPANEL_CLIENTS, openpanel_env

    todo_preview = openpanel_env("preview", app="platform/todo", domain="zitian.party")
    assert todo_preview["OPENPANEL_CLIENT_ID"] == OPENPANEL_CLIENTS["preview"]
    assert todo_preview["OPENPANEL_ENVIRONMENT"] == "preview"


def test_deploy_emits_platform_snapshot_on_failure(monkeypatch):
    """#768: a failed deploy emits the platform-health snapshot (keyed on the resolved
    compose id) and re-raises the original error unchanged."""
    emitted: list[str] = []
    monkeypatch.setattr(
        dp,
        "emit_failure_snapshot",
        lambda client, compose_id: emitted.append(compose_id),
    )

    class _Boom(FakeDokploy):
        def deploy_compose(self, compose_id):
            raise RuntimeError("dokploy 500")

    with pytest.raises(RuntimeError, match="dokploy 500"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(wait=False),
            deps=PromoteDeps(client=_Boom(), domain="zitian.party"),
        )

    # snapshot emitted exactly once, keyed on the staging compose id read from Dokploy
    assert len(emitted) == 1
    assert emitted[0]


# --- in service (#698): the record said done, the containers say otherwise ---------


def _rollout_done(self):
    if self.deployed:
        return [{"id": "old", "status": "done"}, {"id": "new", "status": "done"}]
    return [{"id": "old", "status": "done"}]


def test_deploy_with_wait_fails_when_the_frontend_is_left_created(monkeypatch):
    """finance_report v0.1.50: backend migration failed, `depends_on: service_healthy`
    left the frontend `Created` (absent from Dokploy's running list), site 404'd for 13
    minutes with a done record. The deploy now fails and the platform snapshot fires."""
    emitted: list[str] = []
    monkeypatch.setattr(
        dp,
        "emit_failure_snapshot",
        lambda client, compose_id: emitted.append(compose_id),
    )
    broken = [
        dict(row, status="Up 3 minutes (unhealthy)")
        if row["name"] == "finance_report-backend-staging"
        else row
        for row in healthy_host()
        if row["name"] != "finance_report-frontend-staging"
    ]
    client = FakeDokploy(deployments=_rollout_done)
    client._containers = broken
    with pytest.raises(RuntimeError) as excinfo:
        dp.execute_fixed_rollout(
            "staging",
            "deadbeef",
            options=PromoteOptions(wait=True),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    message = str(excinfo.value)
    assert "not in service after deploy of finance_report/app-staging" in message
    assert "no container for frontend" in message
    assert "backend is unhealthy" in message
    assert emitted == ["A6V-hbJlgHMwgPDoTDnhH"]


def test_deploy_with_wait_waits_for_a_health_check_still_starting(monkeypatch):
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    # verify_in_service binds time.sleep when the module loads, so the patch above never
    # reaches it. Hand it a no-op sleep, or the test waits 2 x 5 s in real time (#1453).
    monkeypatch.setattr(
        dp,
        "verify_in_service",
        functools.partial(dp.verify_in_service, _sleep=lambda _s: None),
    )
    reads: list[int] = []

    def containers(self):
        reads.append(1)
        starting = len(reads) < 3
        return [
            dict(row, status="Up 1 second (health: starting)")
            if starting and row["name"] == "finance_report-backend-staging"
            else row
            for row in healthy_host()
        ]

    client = FakeDokploy(deployments=_rollout_done)
    client._containers = containers
    dp.execute_fixed_rollout(
        "staging",
        "deadbeef",
        options=PromoteOptions(wait=True),
        deps=PromoteDeps(client=client, domain="zitian.party"),
    )
    assert len(reads) == 3


def test_deploy_without_wait_never_consults_the_containers():
    client = FakeDokploy()
    client._containers = lambda self: (_ for _ in ()).throw(AssertionError("consulted"))
    dp.execute_fixed_rollout(
        "staging", "deadbeef", deps=PromoteDeps(client=client, domain="zitian.party")
    )


def test_verify_in_service_gives_up_at_the_deadline():
    client = FakeDokploy()
    client._containers = [
        dict(row, status="Up 1 second (health: starting)") for row in healthy_host()
    ]
    clock = iter([0, 0, 1000, 1000])
    with pytest.raises(RuntimeError, match="health still starting"):
        dp.verify_in_service(
            client,
            "finance_report/app",
            "",
            timeout=10,
            _sleep=lambda _s: None,
            _now=lambda: next(clock),
        )


def test_deploy_skips_when_hash_and_image_match_and_live_health_passes(monkeypatch):
    import re
    import common.deploy.config_drift as config_drift

    real = config_drift.contents_at_ref
    monkeypatch.setattr(
        config_drift,
        "contents_at_ref",
        lambda ref, paths: real("b" * 40 if ref == "a" * 40 else ref, paths),
    )
    initial_client = FakeDokploy()
    first = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="a" * 40),
        deps=PromoteDeps(client=initial_client, domain="zitian.party"),
    )
    expected_hash = first.env_vars["CONFIGURATION_SHA256"]
    assert re.fullmatch(r"[0-9a-f]{64}", expected_hash)

    remote_env = (
        f"VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\nVAULT_ADDR=https://vault.zitian.party\n"
        f"IMAGE_TAG={SHORT_SHA}\nCONFIGURATION_SHA256={expected_hash}\n"
    )
    skip_client = FakeDokploy(env_str=remote_env)
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PromoteDeps(
            client=skip_client,
            domain="zitian.party",
            http_get=lambda _u: (
                200,
                f'{{"status": "ok", "version": "{SHORT_SHA}"}}',
            ),
        ),
    )
    assert plan.skipped is True
    assert skip_client.source_updates == []
    assert skip_client.updated == []
    assert skip_client.deployed == []


def test_deploy_falls_through_when_matching_stack_is_unhealthy_or_force_promoted(
    monkeypatch,
):
    import common.deploy.config_drift as config_drift

    real = config_drift.contents_at_ref
    monkeypatch.setattr(
        config_drift,
        "contents_at_ref",
        lambda ref, paths: real("b" * 40 if ref == "a" * 40 else ref, paths),
    )
    initial_client = FakeDokploy()
    first = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="a" * 40),
        deps=PromoteDeps(client=initial_client, domain="zitian.party"),
    )
    expected_hash = first.env_vars["CONFIGURATION_SHA256"]
    remote_env = (
        f"VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\nVAULT_ADDR=https://vault.zitian.party\n"
        f"IMAGE_TAG={SHORT_SHA}\nCONFIGURATION_SHA256={expected_hash}\n"
    )

    # 1. Container unhealthy -> must deploy instead of skipping.
    unhealthy_client = FakeDokploy(env_str=remote_env)
    unhealthy_client._containers = [
        dict(row, status="Up 10 seconds (unhealthy)")
        if row["name"] == "truealpha-web-staging"
        else row
        for row in healthy_host()
    ]
    plan_unhealthy = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40, wait=False),
        deps=PromoteDeps(
            client=unhealthy_client,
            domain="zitian.party",
            http_get=lambda _u: (200, f'{{"status": "ok", "version": "{SHORT_SHA}"}}'),
        ),
    )
    assert plan_unhealthy.skipped is False
    assert unhealthy_client.deployed == ["w4zo_fm9d2PnUY8ULzNO7"]

    # 2. Public /api/health serves stale version -> must deploy instead of skipping.
    stale_http_client = FakeDokploy(env_str=remote_env)
    plan_stale = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40, wait=False),
        deps=PromoteDeps(
            client=stale_http_client,
            domain="zitian.party",
            http_get=lambda _u: (200, '{"status": "ok", "version": "0000000"}'),
        ),
    )
    assert plan_stale.skipped is False
    assert stale_http_client.deployed == ["w4zo_fm9d2PnUY8ULzNO7"]

    # 3. force_promote=True -> must deploy even when unchanged and healthy.
    forced_client = FakeDokploy(env_str=remote_env)
    plan_forced = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(
            service="truealpha/app", iac_ref="b" * 40, wait=False, force_promote=True
        ),
        deps=PromoteDeps(
            client=forced_client,
            domain="zitian.party",
            http_get=lambda _u: (200, f'{{"status": "ok", "version": "{SHORT_SHA}"}}'),
        ),
    )
    assert plan_forced.skipped is False
    assert forced_client.deployed == ["w4zo_fm9d2PnUY8ULzNO7"]


def test_skip_does_not_trust_failed_newest_deployment_record(monkeypatch):
    import common.deploy.config_drift as config_drift

    real = config_drift.contents_at_ref
    monkeypatch.setattr(
        config_drift,
        "contents_at_ref",
        lambda ref, paths: real("b" * 40 if ref == "a" * 40 else ref, paths),
    )
    first = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="a" * 40),
        deps=PromoteDeps(client=FakeDokploy(), domain="zitian.party"),
    )
    expected_hash = first.env_vars["CONFIGURATION_SHA256"]
    remote_env = (
        f"VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\nVAULT_ADDR=https://vault.zitian.party\n"
        f"IMAGE_TAG={SHORT_SHA}\nCONFIGURATION_SHA256={expected_hash}\n"
    )

    # Newest deployment record is error (even with an older done record) -> must deploy.
    failed_client = FakeDokploy(
        env_str=remote_env,
        deployments=[
            {
                "deploymentId": "d-old",
                "status": "done",
                "createdAt": "2026-12-01T00:00:00Z",
            },
            {
                "deploymentId": "d-new",
                "status": "error",
                "createdAt": "2026-12-01T01:00:00Z",
            },
        ],
    )
    plan_failed = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40, wait=False),
        deps=PromoteDeps(
            client=failed_client,
            domain="zitian.party",
            http_get=lambda _u: (200, f'{{"status": "ok", "version": "{SHORT_SHA}"}}'),
        ),
    )
    assert plan_failed.skipped is False
    assert failed_client.deployed == ["w4zo_fm9d2PnUY8ULzNO7"]

    # Newest deployment record is done -> skips cleanly.
    ok_client = FakeDokploy(
        env_str=remote_env,
        deployments=[
            {
                "deploymentId": "d-old",
                "status": "error",
                "createdAt": "2026-12-01T00:00:00Z",
            },
            {
                "deploymentId": "d-new",
                "status": "done",
                "createdAt": "2026-12-01T01:00:00Z",
            },
        ],
    )
    plan_ok = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", iac_ref="b" * 40, wait=False),
        deps=PromoteDeps(
            client=ok_client,
            domain="zitian.party",
            http_get=lambda _u: (200, f'{{"status": "ok", "version": "{SHORT_SHA}"}}'),
        ),
    )
    assert plan_ok.skipped is True
    assert ok_client.deployed == []


def test_same_tag_failed_rollout_restores_previous_config_hash_preventing_false_skip(
    monkeypatch,
):
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    state = {
        "env_str": (
            f"VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\nVAULT_ADDR=https://vault.zitian.party\n"
            f"IMAGE_TAG={SHORT_SHA}\nCONFIGURATION_SHA256=prev-hash-000\n"
        )
    }

    class FailingDeployDokploy(FakeDokploy):
        def update_compose_env(
            self, compose_id, env_vars=None, env_str=None, *, replace=False
        ):
            super().update_compose_env(
                compose_id, env_vars=env_vars, env_str=env_str, replace=replace
            )
            merged = dict(env_vars or {})
            merged.setdefault("VAULT_ROLE_ID", "r")
            merged.setdefault("VAULT_SECRET_ID", "s")
            merged.setdefault("VAULT_ADDR", "https://vault.zitian.party")
            state["env_str"] = "\n".join(f"{k}={v}" for k, v in merged.items())
            return {}

        def deploy_compose(self, compose_id):
            super().deploy_compose(compose_id)
            raise RuntimeError("boom on deploy_compose")

    client = FailingDeployDokploy(env_str=lambda _self: state["env_str"])
    with pytest.raises(RuntimeError, match="boom on deploy_compose"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(service="truealpha/app", wait=False),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert len(client.updated) == 2
    assert client.updated[1][1]["CONFIGURATION_SHA256"] == "prev-hash-000"
    assert len(client.deployed) == 1

    # Re-running the same config must NOT falsely skip after the failed rollout.
    with pytest.raises(RuntimeError, match="boom on deploy_compose"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(service="truealpha/app", wait=False),
            deps=PromoteDeps(client=client, domain="zitian.party"),
        )
    assert len(client.deployed) == 2


def test_automatic_rollback_restores_previous_config_hash(monkeypatch):
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    client = FakeDokploy(
        deployments=_rollout_done,
        env_str=(
            "VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\n"
            "VAULT_ADDR=https://vault.zitian.party\n"
            "IMAGE_TAG=v0.1.40\nCONFIGURATION_SHA256=old-hash-123\n"
        ),
    )
    with pytest.raises(RuntimeError, match="still reporting version 'v0.1.40'"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(image_ref="v0.1.41", wait=True, timeout=5),
            deps=PromoteDeps(
                client=client,
                domain="zitian.party",
                http_get=lambda _u: (200, '{"status": "ok", "version": "v0.1.40"}'),
            ),
        )
    assert len(client.updated) == 2
    assert client.updated[1][1]["IMAGE_TAG"] == "v0.1.40"
    assert client.updated[1][1]["CONFIGURATION_SHA256"] == "old-hash-123"


# --- public /api/health version-identity smoke gate (#569) ------------------------


def test_deploy_with_wait_verifies_public_health_version_identity(monkeypatch):
    """#569: when wait=True, promote.deploy polls the public /api/health endpoint and
    verifies HTTP 200, status=='ok', and the promoted version identity."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    probed_urls: list[str] = []

    def fake_http_get(url: str) -> tuple[int, str]:
        probed_urls.append(url)
        return 200, '{"status": "ok", "git_sha": "v0.0.42"}'

    client = FakeDokploy(deployments=_rollout_done)
    dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(service="truealpha/app", image_ref="v0.0.42", wait=True),
        deps=PromoteDeps(client=client, domain="zitian.party", http_get=fake_http_get),
    )
    assert probed_urls == ["https://truealpha-staging.zitian.party/api/health"]


def test_truealpha_prod_deploy_probes_the_host_that_traefik_routes(monkeypatch):
    """Receiver run 39415761918 (production v0.2.30, 2026-10-20): the public health gate
    probed https://truealpha.truealpha.club/api/health (HTTP 404, the host does not exist)
    and rolled the release back. Production serves on the bare product domain. The probe
    URL and NEXT_PUBLIC_APP_URL must be the APP_HOST that the compose routes."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    probed_urls: list[str] = []

    def fake_http_get(url: str) -> tuple[int, str]:
        probed_urls.append(url)
        return 200, '{"status": "ok", "git_sha": "v0.0.42"}'

    client = FakeDokploy(deployments=_rollout_done)
    dp.execute_fixed_rollout(
        "prod",
        FULL_SHA,
        options=PromoteOptions(
            service="truealpha/app",
            image_ref="v0.0.42",
            staging_validated=True,
            iac_ref="b" * 40,
            wait=True,
        ),
        deps=PromoteDeps(
            client=client, domain="truealpha.club", http_get=fake_http_get
        ),
    )
    _, env = client.updated[0]
    assert env["APP_HOST"] == "truealpha.club"
    assert env["NEXT_PUBLIC_APP_URL"] == "https://truealpha.club"
    assert probed_urls == ["https://truealpha.club/api/health"]


def test_deploy_with_wait_fails_closed_and_emits_snapshot_when_public_health_serves_stale_version(
    monkeypatch,
):
    """#569: a receiver run whose promoted container keeps serving the previous version
    must fail closed and trigger emit_failure_snapshot."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    emitted: list[str] = []
    monkeypatch.setattr(
        dp,
        "emit_failure_snapshot",
        lambda client, compose_id: emitted.append(compose_id),
    )

    def stale_http_get(_url: str) -> tuple[int, str]:
        return 200, '{"status": "ok", "version": "v0.0.41"}'

    client = FakeDokploy(deployments=_rollout_done)
    with pytest.raises(
        RuntimeError, match="still reporting version 'v0.0.41'"
    ) as excinfo:
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(
                service="truealpha/app", image_ref="v0.0.42", wait=True, timeout=10
            ),
            deps=PromoteDeps(
                client=client, domain="zitian.party", http_get=stale_http_get
            ),
        )
    assert "v0.0.42" in str(excinfo.value)
    assert emitted == ["w4zo_fm9d2PnUY8ULzNO7"]


def test_deploy_with_wait_skips_public_health_when_verify_smoke_false():
    """#569: verify_smoke=False bypasses the public /api/health poll."""
    client = FakeDokploy(deployments=_rollout_done)
    dp.execute_fixed_rollout(
        "staging",
        "deadbeef",
        options=PromoteOptions(wait=True, verify_smoke=False),
        deps=PromoteDeps(
            client=client,
            domain="zitian.party",
            http_get=lambda _u: (_ for _ in ()).throw(
                AssertionError("smoke should not run")
            ),
        ),
    )


# --- #722: manual safety brake, circuit breaker, and rollback notifications -------


def test_force_promote_bypasses_false_positive_schema_and_smoke_gates_with_audit_trail(
    monkeypatch, capsys
):
    """#722 AC1: --force-promote bypasses false-positive schema and smoke gates and logs an audit trail."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)

    def failing_schema_gate(*_a, **_kw):
        raise dp.schema_gate.SchemaGateError("simulated false-positive schema block")

    monkeypatch.setattr(dp.schema_gate, "run_schema_gate", failing_schema_gate)

    def failing_smoke(_url: str) -> tuple[int, str]:
        return 503, '{"status": "starting"}'

    client = FakeDokploy(deployments=_rollout_done)
    plan = dp.execute_fixed_rollout(
        "staging",
        FULL_SHA,
        options=PromoteOptions(
            image_ref="v0.1.99", wait=True, timeout=5, force_promote=True
        ),
        deps=PromoteDeps(client=client, domain="zitian.party", http_get=failing_smoke),
    )
    err = capsys.readouterr().err
    assert plan.force_promote is True
    assert plan.rollback_class == "FORCE_PROMOTED"
    assert "[AUDIT] force_promote=True" in err
    assert "bypassing pre-deploy schema gate" in err
    assert "bypassing public /api/health gate" in err


def test_automatic_rollback_restores_previous_version_and_notifies(monkeypatch):
    """#722 AC3: when a post-deploy gate fails and a previous IMAGE_TAG exists with Class A,
    deploy() rolls back to the previous version and emits an immediate notification."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    notifications: list[dict] = []

    client = FakeDokploy(
        deployments=_rollout_done,
        env_str=(
            "VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\n"
            "VAULT_ADDR=https://vault.zitian.party\nIMAGE_TAG=v0.1.40\n"
        ),
    )
    with pytest.raises(RuntimeError, match="still reporting version 'v0.1.40'"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(image_ref="v0.1.41", wait=True, timeout=5),
            deps=PromoteDeps(
                client=client,
                domain="zitian.party",
                http_get=lambda _u: (200, '{"status": "ok", "version": "v0.1.40"}'),
                rollback_notifier=notifications.append,
            ),
        )

    assert len(client.updated) == 2
    assert client.updated[0][1]["IMAGE_TAG"] == "v0.1.41"
    assert client.updated[1][1]["IMAGE_TAG"] == "v0.1.40"
    assert client.updated[1][1]["ROLLBACK_ATTEMPTS"] == "1"
    assert len(client.deployed) == 2
    assert len(notifications) == 1
    event = notifications[0]
    assert event["service"] == "finance_report/app"
    assert event["environment"] == "staging"
    assert event["from_version"] == "v0.1.41"
    assert event["to_version"] == "v0.1.40"
    assert event["action"] == "rolled_back"
    assert event["manual_intervention_required"] is False


def test_pause_rollback_suppresses_automatic_rollback_with_audit_trail(
    monkeypatch, capsys
):
    """#722 AC1: --pause-rollback prevents automatic rollback when rollback would be worse."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    notifications: list[dict] = []
    client = FakeDokploy(
        deployments=_rollout_done,
        env_str=(
            "VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\n"
            "VAULT_ADDR=https://vault.zitian.party\nIMAGE_TAG=v0.1.40\n"
        ),
    )
    with pytest.raises(RuntimeError, match="still reporting version 'v0.1.40'"):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(
                image_ref="v0.1.41", wait=True, timeout=5, pause_rollback=True
            ),
            deps=PromoteDeps(
                client=client,
                domain="zitian.party",
                http_get=lambda _u: (200, '{"status": "ok", "version": "v0.1.40"}'),
                rollback_notifier=notifications.append,
            ),
        )

    err = capsys.readouterr().err
    assert "[AUDIT] pause_rollback=True" in err
    assert len(client.updated) == 2
    assert client.updated[1][1]["IMAGE_TAG"] == "v0.1.41"
    assert "CONFIGURATION_SHA256" not in client.updated[1][1]
    assert len(client.deployed) == 1
    assert len(notifications) == 1
    assert notifications[0]["action"] == "paused"
    assert notifications[0]["manual_intervention_required"] is True


def test_rollback_circuit_breaker_trips_on_third_consecutive_rollback(monkeypatch):
    """#722 AC2: 3 consecutive rollbacks -> the 3rd attempt (exceeding max_rollback_attempts=2)
    trips the circuit breaker, escalates to manual intervention, and emits a P0 alert."""
    monkeypatch.setattr(dp.time, "sleep", lambda _s: None)
    notifications: list[dict] = []
    state = {
        "env_str": (
            "VAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\n"
            "VAULT_ADDR=https://vault.zitian.party\nIMAGE_TAG=v0.1.40\n"
        )
    }

    class StatefulDokploy(FakeDokploy):
        def update_compose_env(
            self, compose_id, env_vars=None, env_str=None, *, replace=False
        ):
            super().update_compose_env(
                compose_id, env_vars=env_vars, env_str=env_str, replace=replace
            )
            merged = dict(env_vars or {})
            merged.setdefault("VAULT_ROLE_ID", "r")
            merged.setdefault("VAULT_SECRET_ID", "s")
            merged.setdefault("VAULT_ADDR", "https://vault.zitian.party")
            state["env_str"] = "\n".join(f"{k}={v}" for k, v in merged.items())
            return {}

    client = StatefulDokploy(
        deployments=lambda self: [
            {"deploymentId": f"dep-{i}", "status": "done"}
            for i in range(len(self.deployed))
        ],
        env_str=lambda _self: state["env_str"],
    )

    for attempt_idx in (1, 2):
        with pytest.raises(RuntimeError, match="still reporting version 'v0.1.40'"):
            dp.execute_fixed_rollout(
                "staging",
                FULL_SHA,
                options=PromoteOptions(
                    image_ref=f"v0.1.4{attempt_idx}",
                    wait=True,
                    timeout=5,
                    max_rollback_attempts=2,
                ),
                deps=PromoteDeps(
                    client=client,
                    domain="zitian.party",
                    http_get=lambda _u: (
                        200,
                        '{"status": "ok", "version": "v0.1.40"}',
                    ),
                    rollback_notifier=notifications.append,
                ),
            )
        assert notifications[-1]["action"] == "rolled_back"
        assert notifications[-1]["attempt"] == attempt_idx

    with pytest.raises(
        RuntimeError, match="automatic rollback circuit breaker tripped"
    ):
        dp.execute_fixed_rollout(
            "staging",
            FULL_SHA,
            options=PromoteOptions(
                image_ref="v0.1.43", wait=True, timeout=5, max_rollback_attempts=2
            ),
            deps=PromoteDeps(
                client=client,
                domain="zitian.party",
                http_get=lambda _u: (200, '{"status": "ok", "version": "v0.1.40"}'),
                rollback_notifier=notifications.append,
            ),
        )

    assert len(notifications) == 3
    third = notifications[2]
    assert third["action"] == "circuit_breaker_tripped"
    assert third["circuit_breaker_tripped"] is True
    assert third["manual_intervention_required"] is True
    assert third["severity"] == "P0"


def test_verify_public_health_accepts_healthy_status_from_fastapi_init_service():
    """#569: FastAPI init_service /api/health returns status='healthy'; verify_public_health
    must accept both 'ok' and 'healthy' while still rejecting 'unhealthy'."""
    dp.verify_public_health(
        "https://report-staging.zitian.party/api/health",
        expected_version="v0.2.11",
        timeout=1,
        interval=1,
        http_get=lambda _u: (
            200,
            '{"status": "healthy", "version": "v0.2.11", "git_sha": "v0.2.11"}',
        ),
        _sleep=lambda _s: None,
    )
    with pytest.raises(RuntimeError, match="did not become healthy"):
        dp.verify_public_health(
            "https://report-staging.zitian.party/api/health",
            expected_version="v0.2.11",
            timeout=1,
            interval=1,
            http_get=lambda _u: (
                200,
                '{"status": "unhealthy", "version": "v0.2.11"}',
            ),
            _sleep=lambda _s: None,
        )


def test_promote_reuses_dokploy_adapter_deployment_ids_ssot():
    """SSOT guard: promote and preview share dokploy_adapter.deployment_ids rather than
    maintaining duplicate _dep_id / _deployment_ids helpers."""
    from common.deploy import dokploy_adapter, release_markers, v2
    from common.deploy.steps import preview_slot as preview

    assert dp._deployment_ids is dokploy_adapter.deployment_ids
    assert preview._deployment_ids is dokploy_adapter.deployment_ids
    assert dp.await_effective_config_hash is dokploy_adapter.await_effective_config_hash
    assert not hasattr(dp, "_dep_id")
    assert not hasattr(dp, "_started_before")
    assert not hasattr(dokploy_adapter, "_TERMINAL_SUCCESS_STATUSES")
    assert not hasattr(release_markers, "_SEMVER_TAG_RE")
    assert "Path" not in v2.__all__


def test_parse_remote_config_identity_ignores_commented_env_lines():
    """SSOT guard: dokploy_adapter.parse_remote_config_identity uses _parse_env_text
    so '#' comment lines are ignored consistently across all .env parsers."""
    from common.deploy.dokploy_adapter import parse_remote_config_identity

    identity = parse_remote_config_identity(
        {"env": "# CONFIGURATION_SHA256=commented\nCONFIGURATION_SHA256=active-hash\n"}
    )
    assert identity["runtime_hash"] == "active-hash"
