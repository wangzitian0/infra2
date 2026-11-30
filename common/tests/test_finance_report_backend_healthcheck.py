"""Verify finance_report backend container healthcheck probes /livez (#2054)."""

from __future__ import annotations

from pathlib import Path

import yaml

from common.deploy.compose_compile import load_stack

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_REL = "finance_report/finance_report/10.app/compose.yaml"


def _assert_livez_healthcheck(doc: dict) -> None:
    healthcheck = (doc.get("services") or {}).get("backend", {}).get(
        "healthcheck"
    ) or {}
    joined = " ".join(str(part) for part in (healthcheck.get("test") or []))
    assert "http://127.0.0.1:8000/livez" in joined
    assert "/health" not in joined
    assert healthcheck.get("start_interval") == "5s"


def test_finance_report_backend_healthcheck_uses_livez() -> None:
    """Assert raw backend compose healthcheck probes /livez with 5s start_interval."""
    raw = yaml.safe_load((ROOT / COMPOSE_REL).read_text(encoding="utf-8"))
    _assert_livez_healthcheck(raw)


def test_compiled_finance_report_stack_preserves_livez_healthcheck() -> None:
    """Assert compiled stack keeps /livez healthcheck and 5s start_interval."""
    compiled = yaml.safe_load(load_stack(COMPOSE_REL).compiled)
    _assert_livez_healthcheck(compiled)
