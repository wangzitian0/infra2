"""Unit tests for daily read-only TrueAlpha Production surface check."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from common.observability.truealpha_prod_surface import verify_truealpha_prod_surface

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)


def _health_payload(**overrides):
    base = {
        "status": "healthy",
        "ok": True,
        "governed_pointers": [{"universe_id": "topt", "freshness": "fresh"}],
        "nightly_verdicts": [
            {
                "check": "canary_pit",
                "ok": True,
                "ran_at": (NOW - timedelta(hours=6)).isoformat(),
            }
        ],
    }
    base.update(overrides)
    return json.dumps(base)


def test_truealpha_prod_surface_passes_when_healthy_and_mcp_401() -> None:
    def requester(method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload()
        assert method == "POST" and url.endswith("/api/mcp/")
        return 401, '{"error":"invalid_token"}'

    assert (
        verify_truealpha_prod_surface(
            "https://truealpha.club", requester=requester, now=NOW
        )
        == []
    )


def test_truealpha_prod_surface_fails_on_stale_pointer_red_verdict_or_open_mcp() -> (
    None
):
    def requester_bad_health(_method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload(
                governed_pointers=[{"universe_id": "topt", "freshness": "stale"}],
                nightly_verdicts=[
                    {
                        "check": "canary_pit",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=48)).isoformat(),
                    }
                ],
            )
        return 200, "{}"

    problems = verify_truealpha_prod_surface(
        "https://truealpha.club", requester=requester_bad_health, now=NOW
    )
    assert any("stale governed_pointers: topt" in p for p in problems), problems
    assert any("nightly_verdict 'canary_pit' failed" in p for p in problems), problems
    assert any("nightly_verdict 'canary_pit' expired" in p for p in problems), problems
    assert any("expected 401" in p for p in problems), problems
