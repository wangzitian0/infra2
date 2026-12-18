"""Every vault-agent sidecar carries a cache-bust in its own `environment:` block (#628,
truealpha#447 / infra2#562-followup).

secrets.ctmpl is a single-file bind mount: a checkout that rewrites the file gives it a
new inode, the running agent keeps the old one, and Compose recreates a service only when
its resolved config changes. The Deployer folds every `./`-relative bind mount — the
template included — into CONFIGURATION_SHA256, so an agent that reads the variable is recreated
by exactly the deploy that changed its template. An agent that does not read it ships every
template edit as a silent no-op: on 2026-09-15 thirteen agents fleet-wide (created in
June/July) still rendered June's templates while the file on disk matched HEAD; on 2026-09-07
truealpha/data_engine staging rendered nothing for the `LLM_*` keys v1.1.56 "deployed".

The promote tier (common.deploy.promote.deploy()) additionally sets CONFIGURATION_SHA256 fresh on
every call so a same-digest promote is never a Dokploy no-op — which only holds for the app
services that read it too (truealpha-app-vault-agent-staging kept rendering a template
without SECRET_KEY across two full redeploys until the variable was added).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from common.deploy.compose_compile import load_stack
from common.deploy.instance_names import load_app_rows
from common.tests.compose_env import missing_template_envs

ROOT = Path(__file__).resolve().parents[2]
# Each Canary row of the App table is a compose root of its own (its id is its directory).
COMPOSE_ROOTS = (
    "bootstrap",
    "platform",
    "finance_report",
    "truealpha",
    *(row.id for row in load_app_rows() if row.release_line),
)

# Either the Deployer's hash or a service's own configuration digest recreates the agent.
CACHE_BUST_VARIABLES = ("CONFIGURATION_SHA256",)

# Promote-tier app compose files: the ones common.deploy.promote.deploy() governs for
# finance_report/app and truealpha/app, fixed envs and preview alike. Their app services
# source the rendered file at boot, so they must be recreated alongside the agent.
PROMOTE_TIER_COMPOSE_FILES = (
    "finance_report/finance_report/10.app/compose.yaml",
    "truealpha/truealpha/10.app/compose.yaml",
)


def _services(compose_path: Path) -> dict[str, dict]:
    # The deployed text: an x-infra2 stack gets its sidecar from the compiler (#1822).
    doc = yaml.safe_load(load_stack(compose_path).compiled) or {}
    return {
        name: spec
        for name, spec in (doc.get("services") or {}).items()
        if isinstance(spec, dict)
    }


def _mounts(spec: dict, needle: str) -> bool:
    return any(isinstance(v, str) and needle in v for v in spec.get("volumes") or [])


def _vault_agent_composes() -> list[str]:
    """Every compose whose vault-agent reads a template, repo-relative.

    A hand-written agent bind-mounts secrets.ctmpl. A compiled x-infra2 agent gets the
    template as VAULT_SECRETS_TEMPLATE (#1822 Slice 2).
    """
    found = []
    for top in COMPOSE_ROOTS:
        for compose in sorted((ROOT / top).rglob("compose.yaml")):
            agent = _services(compose).get("vault-agent")
            if agent and (
                _mounts(agent, "secrets.ctmpl")
                or "VAULT_SECRETS_TEMPLATE" in (agent.get("environment") or {})
            ):
                found.append(str(compose.relative_to(ROOT)))
    return found


def _template(compose: Path) -> str:
    """The template that the agent of ``compose`` renders."""
    agent = _services(compose)["vault-agent"]
    inline = (agent.get("environment") or {}).get("VAULT_SECRETS_TEMPLATE")
    if inline is not None:
        return str(inline).replace("$$", "$")
    return (compose.parent / "secrets.ctmpl").read_text(encoding="utf-8")


VAULT_AGENT_COMPOSE_FILES = _vault_agent_composes()


def test_every_vault_agent_is_discovered():
    assert len(VAULT_AGENT_COMPOSE_FILES) >= 14, VAULT_AGENT_COMPOSE_FILES
    assert set(PROMOTE_TIER_COMPOSE_FILES) <= set(VAULT_AGENT_COMPOSE_FILES)
    assert "bootstrap/06.iac_runner/compose.yaml" in VAULT_AGENT_COMPOSE_FILES
    assert "todo_v4_16/todo_v4_16/10.app/compose.yaml" in VAULT_AGENT_COMPOSE_FILES
    assert "todo_v4_17/todo_v4_17/10.app/compose.yaml" in VAULT_AGENT_COMPOSE_FILES


@pytest.mark.parametrize("relative_path", VAULT_AGENT_COMPOSE_FILES)
def test_vault_agent_is_recreated_when_its_template_changes(relative_path):
    environment = (
        _services(ROOT / relative_path)["vault-agent"].get("environment") or {}
    )
    assert any(name in environment for name in CACHE_BUST_VARIABLES), (
        f"{relative_path}: vault-agent reads none of {CACHE_BUST_VARIABLES}, so a "
        "secrets.ctmpl edit never recreates it and ships as a silent no-op (#628). Add "
        "`CONFIGURATION_SHA256: ${CONFIGURATION_SHA256:-}` to its `environment:` block."
    )


@pytest.mark.parametrize("relative_path", VAULT_AGENT_COMPOSE_FILES)
def test_vault_agent_forwards_every_env_its_template_reads(relative_path):
    """`env "X"` in secrets.ctmpl reads the agent container's own environment, not the
    Compose project env. #604 added `env "TA_MINIO_S3_PORT"` to a template while the
    compose kept forwarding only TA_POSTGRES_PORT, so a recreated agent rendered
    S3_ENDPOINT=http://127.0.0.1: (no port) and every raw capture failed (2026-09-07)."""
    compose = ROOT / relative_path
    template = _template(compose)
    forwarded = set(_services(compose)["vault-agent"].get("environment") or {})
    missing = missing_template_envs(template, forwarded)
    assert not missing, (
        f"{relative_path}: secrets.ctmpl reads {missing} but vault-agent does not forward "
        "them — the agent would render them empty"
    )


def test_missing_template_envs_enforces_or_fallback_and_standalone_refs():
    """Falsifiability test: an `or` fallback fails when all branches are absent, and a
    standalone `env "X"` still fails even when the `or` fallback is satisfied."""
    template = (
        '{{- $env := or (env "ENVIRONMENT") (env "ENV") -}}\n'
        'PORT={{ env "TA_MINIO_S3_PORT" }}\n'
    )
    assert missing_template_envs(template, {"ENV", "TA_MINIO_S3_PORT"}) == []
    assert missing_template_envs(template, {"ENVIRONMENT", "TA_MINIO_S3_PORT"}) == []
    assert missing_template_envs(template, {"TA_MINIO_S3_PORT"}) == ["ENVIRONMENT|ENV"]
    assert missing_template_envs(template, {"ENV"}) == ["TA_MINIO_S3_PORT"]
    assert missing_template_envs(template, set()) == [
        "ENVIRONMENT|ENV",
        "TA_MINIO_S3_PORT",
    ]


@pytest.mark.parametrize("relative_path", PROMOTE_TIER_COMPOSE_FILES)
def test_promote_tier_secret_consumers_carry_configuration_sha256(relative_path):
    services = _services(ROOT / relative_path)
    consumers = {
        name: spec
        for name, spec in services.items()
        if _mounts(spec, "secrets.ctmpl") or _mounts(spec, "secrets:/secrets:ro")
    }
    assert consumers, (
        f"{relative_path}: expected at least one service mounting secrets.ctmpl or "
        "the rendered secrets volume — did the compose shape change?"
    )
    missing = sorted(
        name
        for name, spec in consumers.items()
        if not any(k in (spec.get("environment") or {}) for k in CACHE_BUST_VARIABLES)
    )
    assert not missing, (
        f"{relative_path}: service(s) {missing} render/consume Vault-templated "
        f"secrets but don't read any of {CACHE_BUST_VARIABLES}, so common.deploy.promote.deploy()'s "
        "per-call cache-bust can't force Compose to recreate them on a same-tag "
        "redeploy — a secrets.ctmpl change can silently never reach a running "
        "staging/prod stack (truealpha#447). Add "
        "`CONFIGURATION_SHA256: ${CONFIGURATION_SHA256:-}` to its `environment:` block."
    )
