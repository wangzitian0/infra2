"""Tests for the multi-alias preview lifecycle (up/down orchestration).

All Dokploy + HTTP side effects are mocked: NO live control-plane or network call is
made here. The fake client records create/update/deploy/delete so the tests assert the
right calls happen, with the right args, in the right order — the live boot + routing
path itself still needs a real smoke test (see the PR body).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from common.deploy.steps import preview_slot as pl
from common.deploy.steps.preview_slot import (
    PreviewSlotDeps as PreviewDeps,
    PreviewSlotOptions as PreviewOptions,
)
from common.tests.compose_env import container_env

COMPOSE_PATH = (
    Path(__file__).resolve().parents[2]
    / "finance_report/finance_report/10.app/compose.yaml"
)

TRUEALPHA_PREVIEW_COMPOSE = (
    Path(__file__).resolve().parents[2] / "truealpha/truealpha/10.app/compose.yaml"
)

# resolve_to_sha is patched in every test so no `git ls-remote` runs.
FULL_SHA = "1af32e6daf17e2c58383dd2c0bfaea13bc11e517"
SHORT_SHA = "1af32e6"


@pytest.fixture(autouse=True)
def _stub_resolver(monkeypatch):
    monkeypatch.setattr(pl, "resolve_to_sha", lambda code, repo=None: FULL_SHA)
    # Teardown always polls the inventory twice; no test waits for the backoff.
    monkeypatch.setattr(pl.time, "sleep", lambda _s: None)


class FakeDokploy:
    """Records the compose calls the preview lifecycle makes, no real Dokploy."""

    def __init__(
        self,
        *,
        existing=None,
        environment_id="env-preview",
        github_id="gh-1",
        source_app=True,
        source_creds=True,
        deployment_status="done",
    ):
        self._deployment_status = deployment_status
        self._existing = existing  # dict returned by find_compose_by_name, or None
        self._environment_id = environment_id
        self._github_id = github_id
        self._source_app = source_app  # is the source env's app compose present?
        self._source_creds = source_creds  # does it carry the AppRole creds?
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.env_updates: list[tuple[str, dict]] = []
        self.deployed: list[str] = []
        self.deleted: list[tuple[str, bool]] = []
        self.found: list[tuple] = []
        self.ensured: list[tuple] = []
        self.deployment_queries = 0

    def get_containers(self):
        return []  # teardown reads the inventory: the slot has no containers left

    def get_github_provider_id(self):
        return self._github_id

    def get_environment_id(self, project, env_name=None):
        return self._environment_id

    def ensure_environment(self, project, env_name, description=""):
        self.ensured.append((project, env_name))
        # Mirror the real client: it raises ValueError when the project is absent (it does
        # NOT return an env with environmentId=None). environment_id=None models that.
        if self._environment_id is None:
            raise ValueError(f"Project '{project}' not found in Dokploy")
        return {"environmentId": self._environment_id, "name": env_name}, False

    def find_compose_by_name(self, name, project_name=None, env_name=None):
        self.found.append((name, project_name, env_name))
        # The source env's app compose supplies the AppRole creds previews reuse.
        if name == "app" and env_name == "staging":
            return {"composeId": "cmp-source-app"} if self._source_app else None
        return self._existing

    def get_compose_env(self, compose_id):
        if compose_id == "cmp-source-app":
            if not self._source_creds:
                return "OTHER=x\n"  # compose exists but the AppRole creds are absent
            return (
                "VAULT_ADDR=https://vault.test\n"
                "VAULT_ROLE_ID=rid-test\n"
                "VAULT_SECRET_ID=sid-test\n"
            )
        return ""

    def create_compose(self, environment_id, name, **kwargs):
        self.created.append({"environment_id": environment_id, "name": name, **kwargs})
        return {"composeId": "cmp-new"}

    def update_compose(self, compose_id, **kwargs):
        self.updated.append({"composeId": compose_id, **kwargs})
        return {}

    def update_compose_env(
        self, compose_id, env_vars=None, env_str=None, *, replace=False
    ):
        self.env_updates.append((compose_id, dict(env_vars or {})))
        self.replace_flags = getattr(self, "replace_flags", []) + [replace]
        return {}

    def deploy_compose(self, compose_id):
        self.deployed.append(compose_id)
        return {}

    def get_compose_deployments(self, compose_id):
        self.deployment_queries += 1
        records = [{"deploymentId": "dep-old", "status": "done"}]
        if self.deployed:
            records.append(
                {"deploymentId": "dep-this-trigger", "status": self._deployment_status}
            )
        return records

    def delete_compose(self, compose_id, *, delete_volumes=False):
        self.deleted.append((compose_id, delete_volumes))
        if self._existing and self._existing.get("composeId") == compose_id:
            self._existing = None
        return {}


def _ok_get(url, timeout):
    return 200, f'{{"git_sha":"{SHORT_SHA}","version":"{SHORT_SHA}"}}'


def test_up_fast_fails_when_dokploy_reports_deploy_error():
    # An unpublished image / build failure on THIS invocation's deployment record must
    # fail before any public readiness probe can accept the old stack's HTTP 200.
    client = FakeDokploy(existing=None, deployment_status="error")
    polls = {"n": 0}

    def never_healthy(url, timeout):
        polls["n"] += 1
        return 0, "down"

    with pytest.raises(RuntimeError, match="rollout entered error"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            options=PreviewOptions(health_timeout=600, health_interval=10),
            deps=PreviewDeps(
                client=client,
                domain="z.p",
                http_get=never_healthy,
                sleep=lambda _s: None,
                monotonic=iter([0, 700]).__next__,
            ),
        )
    assert polls["n"] == 0  # failed before the first HTTP health poll — no 600s wait


def test_up_recreates_existing_compose_with_delete_volumes_on_rollout_error():
    # #1273: when an existing preview compose fails rollout (e.g. stale ephemeral DB
    # volume credentials from before #1266), up() tears down the compose with
    # delete_volumes=True, recreates it cleanly, and retries once.
    class WedgedVolumeDokploy(FakeDokploy):
        def get_compose_deployments(self, compose_id):
            self.deployment_queries += 1
            records = [{"deploymentId": "dep-old", "status": "done"}]
            if compose_id in self.deployed:
                status = "error" if compose_id == "cmp-wedged" else "done"
                records.append({"deploymentId": f"dep-{compose_id}", "status": status})
            return records

    client = WedgedVolumeDokploy(existing={"composeId": "cmp-wedged"})
    result = pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        deps=PreviewDeps(
            client=client,
            domain="zitian.party",
            http_get=_ok_get,
            sleep=lambda _s: None,
        ),
    )

    assert client.deleted == [("cmp-wedged", True)]
    assert len(client.created) == 1
    assert client.deployed == ["cmp-wedged", "cmp-new"]
    assert result.compose_id == "cmp-new"
    assert result.healthy is True


def test_up_waits_for_own_terminal_rollout_before_public_readiness():
    client = FakeDokploy(existing={"composeId": "cmp-existing"})

    def readiness_get(url, timeout):
        # One pre-trigger snapshot plus at least one post-trigger poll must happen before
        # the old public route is consulted. A bare old-stack 200 is not deploy proof.
        assert client.deployment_queries >= 2
        return _ok_get(url, timeout)

    result = pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=readiness_get),
    )

    assert result.healthy is True
    assert client.deployment_queries >= 2


def test_finance_preview_requires_exact_version_on_backend_and_frontend():
    client = FakeDokploy(existing={"composeId": "cmp-existing"})
    seen: list[str] = []

    def stale_frontend(url, timeout):
        seen.append(url)
        if url.endswith("/api/health"):
            return _ok_get(url, timeout)
        return 200, '{"git_sha":"old0000","version":"old0000"}'

    with pytest.raises(TimeoutError, match="requested deployment identity"):
        pl.execute_preview_up(
            "branch",
            "main",
            code="main",
            options=PreviewOptions(health_timeout=600),
            deps=PreviewDeps(
                client=client,
                domain="zitian.party",
                http_get=stale_frontend,
                sleep=lambda _s: None,
                monotonic=iter([0, 700]).__next__,
            ),
        )

    assert "https://report-branch-main.zitian.party/api/health" in seen
    assert "https://report-branch-main.zitian.party/frontend-version.json" in seen


def test_preview_backend_health_budget_covers_measured_cold_start():
    from common.tests.conftest import assert_backend_cold_start_budget

    assert_backend_cold_start_budget(COMPOSE_PATH, "\n  frontend:")


# --- up: create path -------------------------------------------------------------


def test_up_creates_compose_when_absent_and_deploys():
    client = FakeDokploy(existing=None)
    result = pl.execute_preview_up(
        "pr",
        5,
        code="main",
        deps=PreviewDeps(
            client=client,
            domain="zitian.party",
            http_get=_ok_get,
            now=lambda: 1000,
        ),
    )
    # one compose created with the deterministic alias name — BASIC fields only.
    # Dokploy's compose.create silently drops source/env, so they must NOT be relied on
    # here; passing them to create is the bug that left a first-ever preview source-less.
    assert len(client.created) == 1
    created = client.created[0]
    assert created["name"] == "finance-report-preview-pr-5"
    assert created["app_name"] == "finance-report-preview-pr-5"
    assert created["environment_id"] == "env-preview"
    assert created["source_type"] == "raw"
    assert len(client.updated) == 1
    upd = client.updated[0]
    assert upd["composeId"] == "cmp-new"
    assert upd["source_type"] == "raw"
    assert "finance_report-preview-db" in upd["compose_file"]
    assert "prefect-worker:" not in upd["compose_file"]
    # env applied via update_compose_env (also dropped by compose.create)
    assert len(client.env_updates) == 1 and client.env_updates[0][0] == "cmp-new"
    assert client.replace_flags == [True]
    # then deployed
    assert client.deployed == ["cmp-new"]
    # result identity
    assert result.action == "up"
    assert result.alias == "pr-5"
    assert result.compose_id == "cmp-new"
    assert result.sha == FULL_SHA
    assert result.url == "https://report-pr-5.zitian.party"
    assert result.healthy is True


def test_up_adopts_deterministic_compose_after_create_timeout():
    class CreateTimedOutAfterCommit(FakeDokploy):
        def create_compose(self, environment_id, name, **kwargs):
            created = super().create_compose(environment_id, name, **kwargs)
            self._existing = {"composeId": created["composeId"]}
            raise httpx.ReadTimeout("response lost after create")

    client = CreateTimedOutAfterCommit(existing=None)
    result = pl.execute_preview_up(
        "pr",
        5,
        code="main",
        options=PreviewOptions(wait=False),
        deps=PreviewDeps(client=client, domain="zitian.party"),
    )

    assert len(client.created) == 1
    assert result.compose_id == "cmp-new"
    assert client.deployed == ["cmp-new"]


def test_up_retries_alias_read_after_ambiguous_create_until_commit_is_visible():
    class EventuallyVisibleCreate(FakeDokploy):
        committed = False
        recovery_reads = 0

        def find_compose_by_name(self, name, project_name=None, env_name=None):
            if self.committed and env_name != "staging":
                self.recovery_reads += 1
                if self.recovery_reads >= 2:
                    return {"composeId": "cmp-eventual"}
                return None
            return super().find_compose_by_name(name, project_name, env_name)

        def create_compose(self, environment_id, name, **kwargs):
            super().create_compose(environment_id, name, **kwargs)
            self.committed = True
            raise httpx.ReadTimeout("response lost after create")

    sleeps: list[int] = []
    client = EventuallyVisibleCreate(existing=None)
    result = pl.execute_preview_up(
        "pr",
        5,
        code="main",
        options=PreviewOptions(wait=False),
        deps=PreviewDeps(client=client, domain="zitian.party", sleep=sleeps.append),
    )

    assert len(client.created) == 1
    assert client.recovery_reads == 2
    assert sleeps == [2]
    assert result.compose_id == "cmp-eventual"


def test_up_preserves_create_timeout_when_alias_did_not_appear():
    class CreateTimedOutBeforeCommit(FakeDokploy):
        def create_compose(self, environment_id, name, **kwargs):
            raise httpx.ReadTimeout("create never committed")

    client = CreateTimedOutBeforeCommit(existing=None)
    with pytest.raises(httpx.ReadTimeout, match="create never committed"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            options=PreviewOptions(wait=False),
            deps=PreviewDeps(
                client=client, domain="zitian.party", sleep=lambda _seconds: None
            ),
        )

    assert client.deployed == []


def test_up_env_has_short_sha_suffix_and_ephemeral_db_knobs():
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "branch",
        "feat/test-branch",
        code="abc1234",
        options=PreviewOptions(iac_ref="b" * 40),
        deps=PreviewDeps(
            client=client, domain="zitian.party", http_get=_ok_get, now=lambda: 1000
        ),
    )
    # env is applied via update_compose_env (compose.create drops the env blob), so it is
    # asserted on the env_update, not on create.
    _cid, env = client.env_updates[0]
    assert env["IMAGE_TAG"] == SHORT_SHA
    assert env["GIT_COMMIT_SHA"] == SHORT_SHA
    assert env["ENV_SUFFIX"] == "-branch-feat-test-branch"
    assert env["ENV_DOMAIN_SUFFIX"] == "-branch-feat-test-branch"
    assert (
        env["ENV"] == "branch-feat-test-branch"
    )  # telemetry deployment.environment label
    assert (
        env["NEXT_PUBLIC_APP_URL"]
        == "https://report-branch-feat-test-branch.zitian.party"
    )
    assert env["INTERNAL_DOMAIN"] == "zitian.party"
    # cache-bust is keyed on the RESOLVED sha (short form), not the alias token
    assert "IAC_CONFIG_HASH" not in env
    assert env["CONFIGURATION_SHA256"] == f"preview-{SHORT_SHA}-1000000"
    assert "PREVIEW_DB_USER" not in env
    assert "PREVIEW_DB_NAME" not in env
    # app secrets come from staging's Vault path, fixed in the generated secrets.ctmpl and
    # policy (#637): no knob is injected any more
    assert "PREVIEW_SECRET_ENV" not in env
    assert env["INFRA_IDENTITY_SCHEMA"] == "v1"
    assert env["INFRA_SERVICE_ID"] == "finance_report/app"
    assert env["INFRA_ENVIRONMENT"] == "branch-feat-test-branch"
    assert env["INFRA_SERVICE_VERSION"] == SHORT_SHA
    assert env["INFRA_IAC_REF"] == "b" * 40
    assert (
        "deployment.environment.name=branch-feat-test-branch"
        in env["OTEL_RESOURCE_ATTRIBUTES"]
    )


def test_up_app_domain_override_does_not_leak_into_the_otel_endpoint():
    # truealpha/app routes its own public preview traffic under truealpha.club
    # (Deployer.domain, #550), but SigNoz/OTel is the ONE shared collector
    # (common.core.environ.SHARED_PLATFORM_SERVICES) and must never follow that override —
    # promote.deploy() had this exact leak fixed already; preview.up() carried the same
    # bug (silently no-op telemetry on a throwaway preview, never observed like
    # promote's crash-looping prod symptom).
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "branch",
        "feat/test-branch",
        code="abc1234",
        options=PreviewOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PreviewDeps(
            client=client, domain="truealpha.club", http_get=_ok_get, now=lambda: 1000
        ),
    )
    _cid, env = client.env_updates[0]
    # app's OWN routing: follows the override, unchanged.
    assert env["INTERNAL_DOMAIN"] == "truealpha.club"
    # shared control plane: NEVER follows the override.
    assert (
        env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]
        == "https://otel.zitian.party/v1/traces"
    )


def test_truealpha_preview_llm_container_receives_the_collector_and_the_alias_identity():
    """infra2#906: a truealpha preview alias exports to the same shared collector, under
    the identity this path issues for the alias, so previews are told apart from staging
    and production by deployment.environment.name rather than by a separate collector.
    The compose is resolved against the env the preview actually pushes."""
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "branch",
        "feat/test-branch",
        code="abc1234",
        options=PreviewOptions(service="truealpha/app", iac_ref="b" * 40),
        deps=PreviewDeps(
            client=client, domain="truealpha.club", http_get=_ok_get, now=lambda: 1000
        ),
    )
    _cid, pushed = client.env_updates[0]

    llm = container_env(TRUEALPHA_PREVIEW_COMPOSE, "llm", pushed)
    assert (
        llm["OTEL_EXPORTER_OTLP_ENDPOINT"]
        == "http://platform-signoz-otel-collector:4318"
    )
    assert llm["OTEL_SERVICE_NAME"] == "truealpha-app"
    attributes = dict(
        pair.split("=", 1) for pair in llm["OTEL_RESOURCE_ATTRIBUTES"].split(",")
    )
    assert attributes["deployment.environment.name"] == "branch-feat-test-branch"
    assert attributes["service.name"] == llm["OTEL_SERVICE_NAME"]
    assert attributes["infra.service.id"] == "truealpha/app"
    assert attributes["infra.iac.ref"] == "b" * 40
    # Same invariant as the fixed compose: no container gets the endpoint without the
    # identity, and web (Node, no OTel SDK) gets neither.
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in container_env(
        TRUEALPHA_PREVIEW_COMPOSE, "web", pushed
    )


def test_up_self_provisions_the_preview_environment():
    # The dynamic preview env is created-if-absent (idempotent) so a first-ever preview on
    # a fresh box needs no out-of-band env-ensure step.
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "pr",
        5,
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
    )
    assert ("finance_report", "preview") in client.ensured


def test_up_fails_closed_when_source_env_app_compose_missing():
    # The source env (staging) has no `app` compose to read creds from -> fail closed,
    # never deploy a preview whose vault-agent would crash-loop.
    client = FakeDokploy(existing=None, source_app=False)
    with pytest.raises(RuntimeError, match="cannot source preview Vault creds"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            deps=PreviewDeps(client=client, domain="z.p", http_get=_ok_get),
        )
    assert client.created == [] and client.deployed == []


def test_up_fails_closed_when_source_env_has_no_vault_creds():
    # The source compose exists but carries no VAULT_ROLE_ID/SECRET_ID -> fail closed.
    client = FakeDokploy(existing=None, source_creds=False)
    with pytest.raises(RuntimeError, match="missing Vault creds"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            deps=PreviewDeps(client=client, domain="z.p", http_get=_ok_get),
        )
    assert client.created == [] and client.deployed == []


def test_up_injects_source_env_vault_creds():
    # The preview vault-agent logs in with the SOURCE env's AppRole creds (the same role
    # staging runs with), read off that env's app compose and merged into the preview env.
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "pr",
        5,
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
    )
    _cid, env = client.env_updates[0]
    assert env["VAULT_ADDR"] == "https://vault.test"
    assert env["VAULT_ROLE_ID"] == "rid-test"
    assert env["VAULT_SECRET_ID"] == "sid-test"
    # it read them from the source env's app compose, not the preview alias
    assert ("app", "finance_report", "staging") in client.found


# --- up: update path (idempotent re-deploy of an alias) --------------------------


def test_up_updates_existing_compose_in_place():
    client = FakeDokploy(existing={"composeId": "cmp-existing"})
    result = pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
    )
    # re-run finds + updates the SAME compose; never creates a second one
    assert client.created == []
    assert len(client.updated) == 1
    assert client.updated[0]["composeId"] == "cmp-existing"
    assert client.updated[0]["source_type"] == "raw"
    assert "compose_file" in client.updated[0]
    # env is MERGED (not replaced) so runtime VAULT creds survive a redeploy
    assert len(client.env_updates) == 1
    cid, env_vars = client.env_updates[0]
    assert cid == "cmp-existing"
    assert env_vars["ENV"] == "branch-main"
    assert env_vars["ENV_SUFFIX"] == "-branch-main"
    # #375: every preview alias shares the one "preview" OpenPanel project, injected at
    # runtime so preview analytics actually emits (was missing — only deploy_primitive
    # had it). Non-empty client-id + canonical environment, mirroring staging/prod.
    from common.observability.openpanel import openpanel_env

    assert (
        env_vars["OPENPANEL_CLIENT_ID"]
        == openpanel_env("preview")["OPENPANEL_CLIENT_ID"]
    )
    assert env_vars["OPENPANEL_CLIENT_ID"]  # non-empty: the preview project is issued
    assert env_vars["OPENPANEL_ENVIRONMENT"] == "preview"
    # the source env's AppRole creds are injected on every up (merged on redeploy)
    assert env_vars["VAULT_ROLE_ID"] == "rid-test"
    assert client.deployed == ["cmp-existing"]
    assert result.compose_id == "cmp-existing"
    assert result.url == "https://report-branch-main.zitian.party"


def test_up_looks_up_compose_by_deterministic_preview_name():
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "pr",
        7,
        code="main",
        deps=PreviewDeps(client=client, domain="z.p", http_get=_ok_get),
    )
    # the alias is looked up by its deterministic name in the preview env (alongside the
    # source-app creds lookup, which is a separate find)
    assert ("finance-report-preview-pr-7", "finance_report", "preview") in client.found


# --- up: ordering + gates --------------------------------------------------------


def test_up_no_wait_skips_health_check():
    called = []
    client = FakeDokploy(existing=None)
    result = pl.execute_preview_up(
        "pr",
        5,
        code="main",
        options=PreviewOptions(wait=False),
        deps=PreviewDeps(
            client=client,
            domain="z.p",
            http_get=lambda u, t: called.append(u) or (200, "ok"),
        ),
    )
    assert called == []  # health getter never consulted
    assert result.healthy is None
    assert client.deployed == ["cmp-new"]


def test_up_raises_when_health_never_passes():
    client = FakeDokploy(existing=None)
    with pytest.raises(TimeoutError, match="requested deployment identity"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            options=PreviewOptions(health_timeout=600),
            deps=PreviewDeps(
                client=client,
                domain="z.p",
                http_get=lambda u, t: (503, "down"),
                sleep=lambda _s: None,
                monotonic=iter([0, 700]).__next__,
            ),
        )
    # the deploy still happened; health is a post-deploy gate, not a pre-gate
    assert client.deployed == ["cmp-new"]


def test_up_rejects_bad_domain_before_any_side_effect():
    client = FakeDokploy(existing=None)
    with pytest.raises(ValueError, match="invalid domain"):
        pl.execute_preview_up(
            "pr",
            5,
            code="main",
            deps=PreviewDeps(client=client, domain="z.p\nINJECT=1"),
        )
    assert client.created == []
    assert client.deployed == []


def test_up_fails_closed_without_github_provider(tmp_path):
    from types import SimpleNamespace

    plain_compose = tmp_path / "plain-preview.compose.yaml"
    plain_compose.write_text(
        "services:\n  app:\n    image: alpine:3.20\n", encoding="utf-8"
    )
    client = FakeDokploy(existing=None, github_id=None)
    cfg = SimpleNamespace(compose_path=str(plain_compose))
    with pytest.raises(RuntimeError, match="no GitHub provider"):
        pl._preview_source(
            cfg, PreviewOptions(), PreviewDeps(client=client, domain="z.p")
        )


def test_up_fails_closed_if_environment_cannot_be_ensured():
    # ensure_environment yields no id (e.g. the project itself is absent) -> fail closed,
    # never try to create a compose in a non-existent environment.
    client = FakeDokploy(existing=None, environment_id=None)
    with pytest.raises(RuntimeError, match="could not ensure"):
        pl.execute_preview_up(
            "pr", 5, code="main", deps=PreviewDeps(client=client, domain="z.p")
        )
    assert client.created == []


def test_up_invalid_alias_makes_no_calls():
    client = FakeDokploy(existing=None)
    with pytest.raises(ValueError, match="positive PR number"):
        pl.execute_preview_up(
            "pr", "0", code="main", deps=PreviewDeps(client=client, domain="z.p")
        )
    assert client.created == []
    assert client.deployed == []


def test_up_signature_collapsed_rejects_flat_legacy_kwargs():
    import inspect

    sig = inspect.signature(pl.execute_preview_up)
    assert list(sig.parameters) == ["kind", "value", "code", "options", "deps"]
    client = FakeDokploy(existing=None)
    for bad_kw in (
        {"domain": "z.p"},
        {"client": client},
        {"wait": False},
        {"service": "truealpha/app"},
    ):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            pl.execute_preview_up("pr", 5, code="main", **bad_kw)


# --- down: teardown destroys the ephemeral DB volume -----------------------------


def test_down_deletes_compose_with_volumes():
    client = FakeDokploy(existing={"composeId": "cmp-existing"})
    result = pl.execute_preview_down("pr", 5, domain="zitian.party", client=client)
    assert client.deleted == [("cmp-existing", True)]  # delete_volumes=True
    assert result.action == "down"
    assert result.alias == "pr-5"
    assert result.compose_id == "cmp-existing"


def test_down_is_idempotent_when_alias_absent():
    client = FakeDokploy(existing=None)
    result = pl.execute_preview_down(
        "branch", "feat/test-branch", domain="zitian.party", client=client
    )
    assert client.deleted == []  # nothing to delete -> no call
    assert result.compose_id is None
    assert result.url == "https://report-branch-feat-test-branch.zitian.party"


def test_down_ignores_legacy_bare_pr_compose_in_test_env():
    """Teardown looks up only the canonical preview compose name in preview env."""

    class LegacyTestEnvDokploy(FakeDokploy):
        def find_compose_by_name(self, name, project_name=None, env_name=None):
            self.found.append((name, project_name, env_name))
            if (
                name == "pr-2656"
                and project_name == "finance_report"
                and env_name == "test"
            ):
                return {"composeId": "DSJ7jnbs8zz39s545ahmL"}
            return None

    fake = LegacyTestEnvDokploy(existing=None)
    result = pl.execute_preview_down("pr", 2656, domain="zitian.party", client=fake)

    assert fake.found == [
        ("finance-report-preview-pr-2656", "finance_report", "preview")
    ]
    assert fake.deleted == []
    assert result.compose_id is None
    assert result.alias == "pr-2656"


def test_down_fails_when_container_remains_after_second_read(monkeypatch):
    """#1650 AC6: --down fails non-zero when read 1 sees 0 containers and read 2 sees a survivor."""
    import common.deploy.dokploy_client as dokploy_client
    import common.deploy.v2 as deploy_v2

    class SecondReadSurvivorDokploy(FakeDokploy):
        def __init__(self) -> None:
            super().__init__(existing={"composeId": "cmp-second-read"})
            self.reads = 0

        def get_containers(self):
            self.reads += 1
            if self.reads == 1:
                return []
            return [{"name": "/finance-report-pr-5"}]

    unit_client = SecondReadSurvivorDokploy()
    res = pl.execute_preview_down(
        "pr",
        5,
        domain="zitian.party",
        client=unit_client,
        attempts=2,
        _sleep=lambda _seconds: None,
    )
    assert unit_client.reads == 2
    assert res.containers_cleared is False

    cli_client = SecondReadSurvivorDokploy()
    monkeypatch.setattr(dokploy_client, "get_dokploy", lambda **_kwargs: cli_client)
    monkeypatch.setattr(pl.time, "sleep", lambda _seconds: None)
    rc = deploy_v2.main(
        [
            "--type",
            "preview/pr",
            "--version-ref",
            "5",
            "--iac-ref",
            "main",
            "--domain",
            "zitian.party",
            "--down",
        ]
    )
    assert rc == 1
    assert cli_client.reads == 6


# --- the readiness poller --------------------------------------------------------


@pytest.mark.parametrize("body", ["not-json", "[]"])
def test_versioned_readiness_rejects_unusable_json(body):
    assert (
        pl._wait_for_readiness(
            "https://x",
            (pl.PreviewReadinessProbe("/version", ("git_sha", "version")),),
            expected_versions={"runtime": SHORT_SHA},
            timeout=0,
            interval=10,
            http_get=lambda _u, _t: (200, body),
            _now=lambda: 0,
        )
        is False
    )


def test_versioned_readiness_rejects_unknown_version_source():
    with pytest.raises(ValueError, match="no expected preview version"):
        pl._wait_for_readiness(
            "https://x",
            (
                pl.PreviewReadinessProbe(
                    "/version", ("git_sha",), version_source="invalid"
                ),
            ),
            expected_versions={"runtime": SHORT_SHA},
            timeout=0,
            interval=10,
            http_get=lambda _u, _t: (200, f'{{"git_sha":"{SHORT_SHA}"}}'),
            _now=lambda: 0,
        )


def test_versioned_readiness_accepts_match_from_any_declared_field():
    assert (
        pl._wait_for_readiness(
            "https://x",
            (pl.PreviewReadinessProbe("/version", ("git_sha", "version")),),
            expected_versions={"runtime": SHORT_SHA},
            timeout=0,
            interval=10,
            http_get=lambda _u, _t: (
                200,
                f'{{"git_sha":"{FULL_SHA}","version":"{SHORT_SHA}"}}',
            ),
            _now=lambda: 0,
        )
        is True
    )


def test_http_get_reads_enough_body_for_version_metadata(monkeypatch):
    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, limit):
            assert limit == 4096
            return f'{{"git_sha":"{SHORT_SHA}"}}'.encode()

    monkeypatch.setattr(pl, "urlopen", lambda _request, timeout: Response())

    assert pl._http_get("https://x/version", 10) == (
        200,
        f'{{"git_sha":"{SHORT_SHA}"}}',
    )


def test_up_image_ref_overrides_short_sha_for_releases():
    # a release pulls its retained TAG, not the (pruned) short sha
    client = FakeDokploy(existing=None)
    seen: list[str] = []

    def release_get(url, _timeout):
        seen.append(url)
        version = "v1.2.3" if url.endswith("/api/health") else SHORT_SHA
        return 200, f'{{"git_sha":"{version}","version":"{version}"}}'

    pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        options=PreviewOptions(image_ref="v1.2.3"),
        deps=PreviewDeps(client=client, domain="z.p", http_get=release_get),
    )
    _cid, env = client.env_updates[0]
    assert env["IMAGE_TAG"] == "v1.2.3" and env["GIT_COMMIT_SHA"] == "v1.2.3"
    assert any(url.endswith("/api/health") for url in seen)
    assert any(url.endswith("/frontend-version.json") for url in seen)


def test_compiled_preview_overrides_environment_and_db_after_secrets_env():
    """Compiled mode="preview" sources staging Vault secrets, excludes live DB URLs,
    drops prefect-worker, and overrides DATABASE_URL and ENVIRONMENT after /secrets/.env.
    """
    import yaml
    from common.deploy.compose_compile import SOURCE_RAW, load_stack
    from common.deploy.env_config import preview_alias

    fr_stack = load_stack(COMPOSE_PATH, mode="preview")
    assert fr_stack.source_type == SOURCE_RAW
    source = fr_stack.compiled
    assert "prefect-worker:" not in source
    assert "finance_report-preview-db${ENV_SUFFIX}" in source
    parsed_fr = yaml.safe_load(source)
    fr_tmpl = str(
        parsed_fr["services"]["vault-agent"]["environment"]["VAULT_SECRETS_TEMPLATE"]
    ).replace("$$", "$")
    assert 'printf "secret/data/finance_report/%s/app" "staging"' in fr_tmpl
    assert "DATABASE_URL=" not in fr_tmpl
    assert "REDIS_URL=" not in fr_tmpl
    assert "/pr-" not in source
    assert "/pr-" not in fr_tmpl

    backend_start = source.index("\n  backend:")
    frontend_start = source.index("\n  frontend:")
    backend_block = source[backend_start:frontend_start]

    assert "ENVIRONMENT: ${ENV}" in backend_block
    secrets_source_idx = backend_block.index(". /secrets/.env")
    database_url_idx = backend_block.index(
        'export DATABASE_URL="postgresql+asyncpg://ephemeral:ephemeral@finance_report-preview-db${ENV_SUFFIX}:5432/preview"'
    )
    environment_idx = backend_block.index('export ENVIRONMENT="${ENV}"')
    assert database_url_idx > secrets_source_idx
    assert environment_idx > database_url_idx

    ta_stack = load_stack(TRUEALPHA_PREVIEW_COMPOSE, mode="preview")
    assert ta_stack.source_type == SOURCE_RAW
    ta_source = ta_stack.compiled
    assert "truealpha-preview-db${ENV_SUFFIX}" in ta_source
    parsed_ta = yaml.safe_load(ta_source)
    ta_tmpl = str(
        parsed_ta["services"]["vault-agent"]["environment"]["VAULT_SECRETS_TEMPLATE"]
    ).replace("$$", "$")
    assert 'printf "secret/data/truealpha/%s/app" "staging"' in ta_tmpl
    assert "MIGRATIONS_DATABASE_URL=" not in ta_tmpl
    assert "/pr-" not in ta_source
    assert "/pr-" not in ta_tmpl

    ta_env = pl.build_preview_env_vars(
        preview_alias("pr", "5"),
        service="truealpha/app",
        sha=FULL_SHA,
        domain="truealpha.club",
    )
    assert ta_env["APP_HOST"] == "truealpha-pr-5.truealpha.club"
    assert ta_env["S3_ENDPOINT"] == "http://platform-s3-staging:9000"


def test_up_timeout_reports_last_probe_errors():
    client = FakeDokploy(existing=None)

    def broken_get(url, _timeout):
        return 404, '{"detail":"Not Found"}'

    with pytest.raises(TimeoutError) as exc_info:
        pl.execute_preview_up(
            "pr",
            77,
            code=FULL_SHA,
            options=PreviewOptions(
                service="truealpha/app", health_timeout=0, health_interval=1
            ),
            deps=PreviewDeps(client=client, domain="z.p", http_get=broken_get),
        )
    msg = str(exc_info.value)
    assert "last probe errors:" in msg
    assert "https://truealpha-pr-77.z.p/api/health" in msg
    assert "404" in msg
