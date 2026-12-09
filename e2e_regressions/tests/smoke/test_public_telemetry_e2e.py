"""Browser and public-route smoke checks for telemetry endpoints (#2311)."""

from __future__ import annotations

import httpx
import pytest
from playwright.async_api import Page

from conftest import TestConfig


def _public_telemetry_urls(config: TestConfig) -> tuple[str, str]:
    """Return the public OpenPanel and OTLP base URLs for the target domain."""
    return (
        f"https://openpanel.{config.BASE_DOMAIN}",
        f"https://otel.{config.BASE_DOMAIN}",
    )


@pytest.mark.smoke
@pytest.mark.e2e
async def test_openpanel_public_health_and_script(config: TestConfig) -> None:
    """Verify public OpenPanel healthcheck and tracker script routes respond."""
    openpanel_url, _ = _public_telemetry_urls(config)
    async with httpx.AsyncClient(
        verify=False, timeout=15.0, follow_redirects=True
    ) as client:
        health = await client.get(f"{openpanel_url}/api/healthcheck")
        assert health.status_code == 200, (
            f"OpenPanel healthcheck returned {health.status_code}"
        )
        payload = health.json()
        assert payload.get("ready") is True, (
            f"OpenPanel healthcheck is not ready: {payload}"
        )

        script = await client.get(f"{openpanel_url}/op1.js")
        assert script.status_code == 200, (
            f"OpenPanel tracker script returned {script.status_code}"
        )
        assert script.text.strip(), "OpenPanel tracker script is empty"


@pytest.mark.smoke
@pytest.mark.e2e
async def test_browser_otlp_cors_post(page: Page, config: TestConfig) -> None:
    """Verify browser-origin OTLP POST succeeds over CORS and Traefik routing."""
    _, otel_url = _public_telemetry_urls(config)
    await page.goto(config.FINANCE_REPORT_URL, wait_until="domcontentloaded")
    status = await page.evaluate(
        """async (endpoint) => {
            const response = await fetch(endpoint, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({resourceSpans: []}),
            });
            return response.status;
        }""",
        f"{otel_url}/v1/traces",
    )
    assert status == 200, f"Browser OTLP POST returned HTTP {status} at {otel_url}"
