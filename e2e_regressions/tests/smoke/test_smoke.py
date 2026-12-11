"""
End-to-end smoke tests covering deployment completion scenarios.

These tests verify the complete deployment stack is operational.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest
import httpx
from playwright.async_api import Page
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


def _core_services(config: TestConfig):
    services = {
        "Dokploy": config.DOKPLOY_URL,
        "Vault": f"{config.VAULT_URL}/v1/sys/health",
        "SSO": config.SSO_URL,
        "1Password": f"{config.OP_URL}/heartbeat",
        "S3 Console": config.S3_CONSOLE_URL,
    }
    if config.PORTAL_URL:
        services["Portal"] = config.PORTAL_URL
    return services


@dataclass(frozen=True)
class _SmokeTarget:
    name: str
    url_fn: Callable[[TestConfig], str]
    allowed_statuses: frozenset[int]
    follow_redirects: bool = False
    optional: bool = False
    check_health_json: bool = False


_SMOKE_TARGETS: tuple[_SmokeTarget, ...] = (
    _SmokeTarget("Dokploy", lambda c: c.DOKPLOY_URL, frozenset({200})),
    _SmokeTarget(
        "Vault", lambda c: f"{c.VAULT_URL}/v1/sys/health", frozenset({200, 429})
    ),
    _SmokeTarget("SSO", lambda c: c.SSO_URL, frozenset({200, 302})),
    _SmokeTarget("1Password", lambda c: f"{c.OP_URL}/heartbeat", frozenset({200})),
    _SmokeTarget(
        "S3 Console",
        lambda c: c.S3_CONSOLE_URL,
        frozenset({200}),
        follow_redirects=True,
    ),
    _SmokeTarget(
        "Portal",
        lambda c: c.PORTAL_URL,
        frozenset({200, 302}),
        optional=True,
    ),
    _SmokeTarget(
        "Finance Report",
        lambda c: f"{c.FINANCE_REPORT_API_URL.rstrip('/')}/health",
        frozenset({200}),
        check_health_json=True,
    ),
)


@pytest.mark.smoke
@pytest.mark.e2e
async def test_s3_health(config: TestConfig):
    """Verify the S3 Console and S3 API are accessible."""
    async with httpx.AsyncClient(
        verify=True, timeout=10.0, follow_redirects=True
    ) as client:
        # Console should return 200 (HTML login page)
        console_resp = await client.get(config.S3_CONSOLE_URL)
        assert console_resp.status_code == 200, (
            f"S3 Console returned {console_resp.status_code}"
        )

        # S3 API health check
        api_health_url = f"{config.S3_API_URL}/minio/health/live"
        api_resp = await client.get(api_health_url)
        assert api_resp.status_code == 200, (
            f"S3 API health check returned {api_resp.status_code}"
        )


@pytest.mark.smoke
@pytest.mark.e2e
@pytest.mark.parametrize("target", _SMOKE_TARGETS, ids=lambda t: t.name)
async def test_deployment_complete_smoke(config: TestConfig, target: _SmokeTarget):
    """Smoke test: verify each endpoint with strict TLS and exact allowed statuses."""
    url = target.url_fn(config)
    if target.optional and not url:
        pytest.skip(f"{target.name} URL not configured")

    async with httpx.AsyncClient(
        verify=True, timeout=15.0, follow_redirects=target.follow_redirects
    ) as client:
        response = await client.get(url)

    assert response.status_code in target.allowed_statuses, (
        f"{target.name} ({url}) returned {response.status_code}, "
        f"expected one of {sorted(target.allowed_statuses)}"
    )
    if target.check_health_json:
        data = response.json()
        assert data.get("status") == "healthy", (
            f"{target.name} health status is not healthy: {data}"
        )
        checks = data.get("checks")
        assert isinstance(checks, dict) and checks, (
            f"{target.name} health response missing checks"
        )
        unhealthy = sorted(
            name for name, ok in checks.items() if not _is_check_healthy(ok)
        )
        assert not unhealthy, (
            f"{target.name} health response contains unhealthy checks: {unhealthy}"
        )


@pytest.mark.e2e
async def test_deployment_routing(config: TestConfig):
    """Verify routing for core services on the same internal domain."""
    from urllib.parse import urlparse

    services_domains = [(url, name) for name, url in _core_services(config).items()]
    internal_domain = config.INTERNAL_DOMAIN

    async with httpx.AsyncClient(verify=True) as client:
        for url, name in services_domains:
            service_domain = urlparse(url).hostname
            assert service_domain.endswith(internal_domain), (
                f"{name} should be on domain {internal_domain}, got {service_domain}"
            )

            response = await client.get(url, timeout=10.0)
            assert response.status_code < 500, f"{name} returned {response.status_code}"


@pytest.mark.e2e
async def test_deployment_security_headers(page: Page, config: TestConfig):
    """Verify Dokploy includes basic security headers."""
    response = await page.goto(config.DOKPLOY_URL, wait_until="domcontentloaded")
    headers_dict = await response.all_headers() if response else {}
    headers_lower = {k.lower(): v for k, v in headers_dict.items()}

    security_headers = [
        "content-security-policy",
        "x-content-type-options",
        "x-frame-options",
    ]

    found_security_headers = sum(1 for h in security_headers if h in headers_lower)
    # >= 1, not >= 0: a count can never be negative, so >= 0 was a tautology that
    # stayed green even with zero security headers configured.
    assert found_security_headers >= 1, (
        f"Dokploy should send at least one of {security_headers}, got none "
        f"(headers: {sorted(headers_lower)})"
    )


@pytest.mark.e2e
async def test_deployment_error_pages(page: Page, config: TestConfig):
    """Verify error pages are working (404, etc)."""
    await page.goto(
        f"{config.DOKPLOY_URL}/does-not-exist-xyz", wait_until="domcontentloaded"
    )
    title = await page.title()
    # page.title() returns "" (never None) when nothing rendered, so a
    # not-None check was near-tautological; require actual content.
    assert title, "Error page should render a non-empty title"


@pytest.mark.e2e
async def test_deployment_certificate_validation(config: TestConfig):
    """Verify HTTPS certificates are properly installed."""
    async with httpx.AsyncClient() as client:
        for url in _core_services(config).values():
            try:
                await client.get(url, timeout=10.0)
            except httpx.SSLError as e:
                assert "self" in str(e).lower() or "untrusted" in str(e).lower(), (
                    f"SSL error (not self-signed): {e}"
                )
            # No catch-all: a timeout/DNS/connection failure here means the
            # service is unreachable and must fail the test — the previous
            # `except Exception: assert True` let a down service read green.


@pytest.mark.e2e
async def test_deployment_performance_baseline(config: TestConfig):
    """Establish performance baseline for monitoring."""
    import time

    async with httpx.AsyncClient(verify=True) as client:
        metrics = {}

        services = [
            ("Dokploy", config.DOKPLOY_URL),
            ("SSO", config.SSO_URL),
            ("Vault", f"{config.VAULT_URL}/v1/sys/health"),
        ]

        for name, url in services:
            times = []
            for _ in range(3):
                start = time.time()
                await client.get(url, timeout=30.0)
                elapsed = time.time() - start
                times.append(elapsed)

            metrics[name] = {
                "avg_ms": sum(times) / len(times) * 1000,
                "max_ms": max(times) * 1000,
            }

        for name, timing in metrics.items():
            assert timing["avg_ms"] < 5000, (
                f"{name} average response time too high: {timing['avg_ms']:.0f}ms"
            )
            assert timing["max_ms"] < 10000, (
                f"{name} max response time too high: {timing['max_ms']:.0f}ms"
            )


@pytest.mark.e2e
async def test_deployment_data_persistence(page: Page, config: TestConfig):
    """Verify Dokploy UI loads consistently."""
    await page.goto(config.DOKPLOY_URL, wait_until="networkidle")
    first_load_title = await page.title()

    await page.wait_for_timeout(1000)
    await page.reload(wait_until="networkidle")

    second_load_title = await page.title()
    assert first_load_title == second_load_title, "Dokploy should load consistently"
