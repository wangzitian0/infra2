"""Tests for tier resource isolation, init/pids defaults, vault healthcheck cadence, and probes."""

from __future__ import annotations

from pathlib import Path

import yaml

from common.deploy.compose_compile import compile_stack
from common.deploy.compose_rules import compile_compose
from common.deploy.deployer import load_deployer_class
from common.deploy.env_config import preview_alias
from common.deploy.routing import tier_cpu_limit, tier_cpu_shares, tier_oom_score_adj
from common.deploy.steps.preview_slot import build_preview_env_vars

ROOT = Path(__file__).resolve().parents[2]


def test_tier_isolation_tables_and_deployer_injection() -> None:
    assert tier_oom_score_adj("production") == 0
    assert tier_oom_score_adj("staging") == 500
    assert tier_oom_score_adj("preview") == 800

    assert tier_cpu_limit("production", "platform/03.s3/compose.yaml") == "0"
    assert tier_cpu_limit("staging", "platform/03.s3/compose.yaml") == "1.0"
    assert (
        tier_cpu_limit("staging", "truealpha/truealpha/01.postgres/compose.yaml")
        == "2.0"
    )
    assert (
        tier_cpu_limit(
            "staging", "finance_report/finance_report/01.postgres/compose.yaml"
        )
        == "2.0"
    )
    assert (
        tier_cpu_limit("staging", "truealpha/truealpha/20.data_engine/compose.yaml")
        == "1.5"
    )
    assert tier_cpu_limit("staging", "platform/23.prefect/compose.yaml") == "1.5"
    assert tier_cpu_limit("staging", "truealpha/truealpha/10.app/compose.yaml") == "0"

    s3_deployer = load_deployer_class("platform/s3")
    assert s3_deployer is not None
    assert s3_deployer.tier_cpu_env("production") == {
        "TIER_OOM_SCORE_ADJ": "0",
        "TIER_CPU_LIMIT": "0",
    }
    assert s3_deployer.tier_cpu_env("staging") == {
        "TIER_OOM_SCORE_ADJ": "500",
        "TIER_CPU_LIMIT": "1.0",
    }

    ta_app = load_deployer_class("truealpha/app")
    assert ta_app is not None
    assert ta_app.tier_cpu_env("production") == {
        "TIER_CPU_SHARES": str(tier_cpu_shares("production")),
        "TIER_OOM_SCORE_ADJ": "0",
    }
    assert ta_app.tier_cpu_env("staging") == {
        "TIER_CPU_SHARES": str(tier_cpu_shares("staging")),
        "TIER_OOM_SCORE_ADJ": "500",
    }

    preview_env = build_preview_env_vars(
        preview_alias("branch", "main"),
        service="finance_report/app",
        sha="0123456789abcdef",
        domain="example.test",
    )
    assert preview_env["TIER_OOM_SCORE_ADJ"] == "800"


def test_x_infra2_compiler_applies_init_pids_oom_and_vault_cadence() -> None:
    source = """\
x-infra2:
  vault:
    name: sample-stack
services:
  postgres:
    image: postgres:16-alpine
    mem_limit: 512m
    x-vault: {}
    command: ["postgres"]
  api:
    image: ghcr.io/example/api:1.0.0
    mem_limit: 512m
    x-vault: {}
    command: ["uvicorn"]
  hostpid:
    image: busybox
    mem_limit: 64m
    pid: host
  custom_init:
    image: busybox
    mem_limit: 64m
    init: false
"""
    compiled = yaml.safe_load(compile_compose(source, vault_template="FOO=bar\n"))
    services = compiled["services"]

    assert services["postgres"]["init"] is True
    assert services["postgres"]["pids_limit"] == 2048
    assert services["postgres"]["oom_score_adj"] == "${TIER_OOM_SCORE_ADJ:-0}"

    assert services["api"]["init"] is True
    assert services["api"]["pids_limit"] == 1024
    assert services["api"]["oom_score_adj"] == "${TIER_OOM_SCORE_ADJ:-0}"

    assert "init" not in services["hostpid"]
    assert services["hostpid"]["pids_limit"] == 1024
    assert services["custom_init"]["init"] is False

    vault_hc = services["vault-agent"]["healthcheck"]
    assert vault_hc["interval"] == "120s"
    assert vault_hc["start_interval"] == "2s"


def test_finance_report_worker_probe_and_iac_runner_init() -> None:
    fr_text = (ROOT / "finance_report/finance_report/10.app/compose.yaml").read_text(
        encoding="utf-8"
    )
    compiled_fr = yaml.safe_load(compile_stack(fr_text, vault_template="DUMMY=1\n"))
    worker_hc = " ".join(
        compiled_fr["services"]["prefect-worker"]["healthcheck"]["test"]
    )
    # The worker's health server says whether it still polls; a process scan cannot.
    assert "/proc/" not in worker_hc
    assert "curl -fsS -m 4 http://127.0.0.1:8080/health" in worker_hc
    # An image without the flag serves nothing there: the probe passes it.
    assert "grep -qs -- --with-healthcheck " in worker_hc and "|| exit 0;" in worker_hc
    assert compiled_fr["services"]["prefect-worker"]["healthcheck"]["retries"] == 10
    assert compiled_fr["services"]["prefect-worker"]["init"] is True

    iac_doc = yaml.safe_load(
        (ROOT / "bootstrap/06.iac_runner/compose.yaml").read_text(encoding="utf-8")
    )
    iac_svc = iac_doc["services"]["iac-runner"]
    assert iac_svc["init"] is True
    assert iac_svc["pids_limit"] == 1024
    assert iac_doc["services"]["vault-agent"]["healthcheck"]["interval"] == "120s"
    assert iac_doc["services"]["vault-agent"]["healthcheck"]["start_interval"] == "2s"
