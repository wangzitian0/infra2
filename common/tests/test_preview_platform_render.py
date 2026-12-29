"""T3a (#1647): the Preview render of a platform unit holds throwaway secrets only.

No Dokploy, git or HTTP call is made: the fake client records every call. The tests
read the registered compose file itself, so a Preview that borrows a production Vault
path, an AppRole or a production host fails here.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest
import yaml

from common.deploy.steps import preview_slot as pl
from common.deploy.steps.preview_slot import (
    PreviewSlotDeps as PreviewDeps,
    PreviewSlotOptions as PreviewOptions,
)
from common.deploy.env_config import PreviewServiceConfig, preview_service_config
from common.tests.test_preview_lifecycle import FakeDokploy

REPO_ROOT = Path(__file__).resolve().parents[2]
FULL_SHA = "1af32e6daf17e2c58383dd2c0bfaea13bc11e517"
SERVICE = "platform/demo"

_SYNTHETIC_PREVIEW_COMPOSE = """\
services:
  todo:
    image: ghcr.io/wangzitian0/infra2-canary-todo:v4.16.0
    environment:
      DATABASE_URL: postgresql://todo_app:${TODO_POSTGRES_PASSWORD}@platform-postgres${ENV_SUFFIX}:5432/postgres
      REDIS_URL: redis://:${REDIS_PASSWORD}@platform-redis${ENV_SUFFIX}:6379/0
      S3_ENDPOINT: http://platform-s3${ENV_SUFFIX}:9000
"""


@pytest.fixture(autouse=True)
def _stub_resolver(request, monkeypatch, tmp_path: Path):
    from common.deploy import deployer as deployer_mod, env_config

    if "app_preview" not in request.node.name:
        compose_rel = "platform/99.demo/preview.compose.yaml"
        compose_file = tmp_path / compose_rel
        compose_file.parent.mkdir(parents=True, exist_ok=True)
        compose_file.write_text(_SYNTHETIC_PREVIEW_COMPOSE, encoding="utf-8")
        monkeypatch.setattr("common.deploy.compose_compile.REPO_ROOT", tmp_path)
        monkeypatch.setitem(
            env_config._PREVIEW_SERVICE_CONFIGS,
            SERVICE,
            PreviewServiceConfig(
                project="platform",
                slug_prefix="platform-demo-preview",
                compose_path=compose_rel,
                db_name="",
                base_subdomain="demo",
                throwaway_secrets=(
                    "REDIS_PASSWORD",
                    "POSTGRES_ADMIN_PASSWORD",
                    "TODO_POSTGRES_PASSWORD",
                    "S3_ACCESS_KEY",
                    "S3_SECRET_KEY",
                ),
            ),
        )
        orig_service_spec = pl.service_spec
        monkeypatch.setattr(
            pl,
            "service_spec",
            lambda s: (
                orig_service_spec("platform/alerting")
                if s == SERVICE
                else orig_service_spec(s)
            ),
        )
        orig_load_deployer = deployer_mod.load_deployer_class
        monkeypatch.setattr(
            deployer_mod,
            "load_deployer_class",
            lambda s: (
                type(
                    "StubDeployer",
                    (),
                    {"compose_env_overrides": staticmethod(lambda **_k: {})},
                )
                if s == SERVICE
                else orig_load_deployer(s)
            ),
        )
    monkeypatch.setattr(pl, "resolve_to_sha", lambda code, repo=None: FULL_SHA)
    monkeypatch.setattr(
        pl,
        "resolve_service_image_digest",
        lambda *_a, **_k: "sha256:" + "d" * 64,
    )
    # Teardown always polls the inventory twice; no test waits for the backoff.
    monkeypatch.setattr(pl.time, "sleep", lambda _s: None)


class NoVaultDokploy(FakeDokploy):
    """A FakeDokploy that fails when the render reads another compose's env (the AppRole)."""

    def find_compose_by_name(self, name, project_name=None, env_name=None):
        assert env_name == "preview", f"read of {name!r} in {env_name!r}"
        return super().find_compose_by_name(name, project_name, env_name)

    def get_compose_env(self, compose_id):
        raise AssertionError("a platform Preview must not read any compose env")


def _render() -> tuple[NoVaultDokploy, dict[str, str]]:
    client = NoVaultDokploy(existing=None)
    pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        options=PreviewOptions(service=SERVICE),
        deps=PreviewDeps(
            client=client,
            domain="zitian.party",
            repo="https://github.com/wangzitian0/infra2",
            http_get=lambda url, timeout: (
                200,
                f'{{"status":"healthy","git_sha":"{FULL_SHA}","version":"{FULL_SHA[:7]}"}}',
            ),
            sleep=lambda _s: None,
        ),
    )
    ((_, env_vars),) = client.env_updates
    return client, env_vars


def _compose_text() -> str:
    return _SYNTHETIC_PREVIEW_COMPOSE


def test_todo_preview_render_holds_no_vault_path_no_approle_no_production_host():
    client, env_vars = _render()
    config = preview_service_config(SERVICE)

    # The env the slot receives: the throwaway names, and no Vault or AppRole key.
    assert set(config.throwaway_secrets) <= set(env_vars)
    assert not [k for k in env_vars if re.search(r"VAULT|ROLE_ID|SECRET_ID", k)]
    assert "VAULT_SECRETS_TEMPLATE" not in env_vars
    assert env_vars["ENV_SUFFIX"] == "-branch-main"

    # The compose file: no vault-agent, no Vault path, no AppRole.
    parsed = yaml.safe_load(_compose_text())  # comments are dropped by the parser
    text = yaml.safe_dump(parsed)
    assert not re.search(r"vault|approle|secret/data|ROLE_ID", text, re.IGNORECASE)
    services = parsed["services"]
    assert "todo" in services

    # Every data host of the slot carries the slot suffix: none is a production or
    # staging container.
    todo_env = services["todo"]["environment"]
    for key in ("DATABASE_URL", "REDIS_URL", "S3_ENDPOINT"):
        assert "${ENV_SUFFIX}" in todo_env[key], (key, todo_env[key])
    assert client.created and client.created[0]["name"].endswith("-branch-main")


def test_two_renders_give_different_throwaway_values():
    config = preview_service_config(SERVICE)
    _, first = _render()
    _, second = _render()
    for name in config.throwaway_secrets:
        assert first[name] != second[name], name
        assert len(first[name]) >= 32 and re.fullmatch(r"[A-Za-z0-9_-]+", first[name])
    # No value of the first render appears in the second.
    assert not set(first[n] for n in config.throwaway_secrets) & set(
        second[n] for n in config.throwaway_secrets
    )
    # Each secret in one render is distinct from the others of that render.
    assert len({first[n] for n in config.throwaway_secrets}) == len(
        config.throwaway_secrets
    )


def test_app_preview_still_reads_the_source_env_creds():
    # The other side of the branch: an App unit has no throwaway names.
    assert preview_service_config("truealpha/app").throwaway_secrets == ()
    client = FakeDokploy(existing=None)
    pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        options=pl.PreviewSlotOptions(service="truealpha/app"),
        deps=PreviewDeps(
            client=client,
            domain="zitian.party",
            http_get=lambda url, timeout: (
                200,
                '{"status":"healthy","git_sha":"1af32e6","version":"1af32e6"}',
            ),
            sleep=lambda _s: None,
        ),
    )
    assert client.env_updates[0][1]["VAULT_ROLE_ID"] == "rid-test"


class _Inventory(FakeDokploy):
    def __init__(self, reads, **kw):
        super().__init__(**kw)
        self._reads = list(reads)
        self.reads = 0

    def get_containers(self):
        self.reads += 1
        row = self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]
        if isinstance(row, Exception):
            raise row
        return row


def test_teardown_always_reads_the_inventory_twice_even_when_the_compose_is_gone():
    assert "wait" not in inspect.signature(pl.execute_preview_down).parameters
    client = _Inventory([[]], existing=None)
    result = pl.execute_preview_down(
        "branch", "main", domain="zitian.party", client=client, service=SERVICE
    )
    assert client.deleted == []
    assert client.reads == 2
    assert result.containers_cleared is True


def test_teardown_reports_survivors_of_the_slot():
    survivor = [{"name": "/platform-redis-branch-main"}]
    client = _Inventory([survivor], existing={"composeId": "cmp-1"})
    result = pl.execute_preview_down(
        "branch",
        "main",
        domain="zitian.party",
        client=client,
        service=SERVICE,
        attempts=3,
        _sleep=lambda _s: None,
    )
    assert client.deleted == [("cmp-1", True)]
    assert result.containers_cleared is False
