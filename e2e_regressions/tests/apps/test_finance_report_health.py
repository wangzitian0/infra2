"""
Finance Report application health checks.

Validates the app endpoint and dependency health for PR-test/staging/production.
"""

import pytest
import httpx
from conftest import TestConfig


_HEALTHY_CHECK_STATUSES = frozenset({"present", "healthy", "ok"})


def _is_check_healthy(value: object) -> bool:
    """Accept legacy bool True, K4 structured check dicts (`status`), and SDK v4.15 `ok` dicts."""
    if value is True:
        return True
    if isinstance(value, dict):
        has_ok = "ok" in value
        has_status = "status" in value
        ok_healthy = value.get("ok") is True
        status_healthy = str(value.get("status", "")).lower() in _HEALTHY_CHECK_STATUSES
        if has_ok and has_status:
            return ok_healthy and status_healthy
        if has_ok:
            return ok_healthy
        if has_status:
            return status_healthy
    return False


def _health_url(config: TestConfig) -> str:
    return f"{config.FINANCE_REPORT_API_URL.rstrip('/')}/health"


@pytest.mark.smoke
@pytest.mark.app
async def test_finance_report_health_endpoint(config: TestConfig):
    """Verify Finance Report /api/health returns healthy with dependency checks."""
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        response = await client.get(_health_url(config))
        assert response.status_code == 200, (
            f"Health check failed: {response.status_code}"
        )

        data = response.json()
        assert data.get("status") == "healthy", f"Health status is not healthy: {data}"

        checks = data.get("checks")
        assert isinstance(checks, dict) and checks, "Health response missing checks"
        unhealthy = sorted(
            name for name, ok in checks.items() if not _is_check_healthy(ok)
        )
        assert not unhealthy, f"Health response contains unhealthy checks: {unhealthy}"


@pytest.mark.app
async def test_finance_report_frontend_available(config: TestConfig):
    """Verify Finance Report frontend is reachable."""
    async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
        response = await client.get(config.FINANCE_REPORT_URL)
        assert response.status_code < 500, f"Frontend returned {response.status_code}"
