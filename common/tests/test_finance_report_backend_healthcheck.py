"""Verify finance_report backend container healthcheck probes /health and command delegates to entrypoint.sh."""

from __future__ import annotations

from pathlib import Path

import yaml

from common.deploy.compose_compile import load_stack

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_REL = "finance_report/finance_report/10.app/compose.yaml"


def _assert_health_and_entrypoint(doc: dict) -> None:
    backend = (doc.get("services") or {}).get("backend") or {}
    healthcheck = backend.get("healthcheck") or {}
    joined = " ".join(str(part) for part in (healthcheck.get("test") or []))
    assert "http://127.0.0.1:8000/health" in joined
    assert "--max-time 12" in joined
    assert "/livez" not in joined
    assert healthcheck.get("start_interval") == "5s"
    assert healthcheck.get("timeout") == "15s"
    assert healthcheck.get("retries") == 5
    assert backend.get("command") == ["/bin/bash", "/app/scripts/entrypoint.sh"]


def test_finance_report_backend_healthcheck_uses_health() -> None:
    """Assert raw backend compose healthcheck probes /health and runs entrypoint.sh."""
    raw = yaml.safe_load((ROOT / COMPOSE_REL).read_text(encoding="utf-8"))
    _assert_health_and_entrypoint(raw)


def test_compiled_finance_report_stack_preserves_health_healthcheck() -> None:
    """Assert compiled stack keeps /health healthcheck, 5s start_interval, and entrypoint.sh."""
    compiled = yaml.safe_load(load_stack(COMPOSE_REL).compiled)
    _assert_health_and_entrypoint(compiled)
