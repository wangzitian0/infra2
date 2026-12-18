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
        "governed_pointers": [
            {
                "universe_id": "topt",
                "freshness": "fresh",
                "availability": "available",
            }
        ],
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
                        "summary": "R1 provider utilization below floor",
                        "ran_at": (NOW - timedelta(hours=48)).isoformat(),
                    }
                ],
            )
        return 200, "{}"

    problems = verify_truealpha_prod_surface(
        "https://truealpha.club", requester=requester_bad_health, now=NOW
    )
    assert any("topt" in p and "governed_pointers" in p for p in problems), problems
    assert any(
        "nightly_verdict 'canary_pit' failed: R1 provider utilization below floor" in p
        for p in problems
    ), problems
    assert any("nightly_verdict 'canary_pit' expired" in p for p in problems), problems
    assert any("expected 401" in p for p in problems), problems


def test_truealpha_prod_surface_sends_explicit_user_agent_on_both_probes(
    monkeypatch,
) -> None:
    """#2436: Cloudflare WAF rejects urllib's default User-Agent with 403; send explicit UA."""
    from common.observability import truealpha_prod_surface as mod

    seen_headers: list[tuple[str, dict[str, str]]] = []

    def requester(method, url, headers, _body, _timeout):
        seen_headers.append((f"{method} {url}", dict(headers)))
        if url.endswith("/api/health"):
            return 200, _health_payload()
        return 401, '{"error":"invalid_token"}'

    assert (
        mod.verify_truealpha_prod_surface(
            "https://truealpha.club", requester=requester, now=NOW
        )
        == []
    )
    assert len(seen_headers) == 2
    for _target, hdrs in seen_headers:
        assert hdrs.get("User-Agent") == "infra2-ops-audit/1.0"

    captured_ua: list[str | None] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout=15.0):
        captured_ua.append(req.get_header("User-agent"))
        return _FakeResp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    status, _ = mod.default_http_request(
        "GET", "https://truealpha.club/api/health", {}, None
    )
    assert status == 200
    assert captured_ua == ["infra2-ops-audit/1.0"]


def test_truealpha_prod_surface_ignores_fact_failures_and_uses_extended_weekend_window() -> (
    None
):
    """#2485: fact verdicts do not fail on ok=False; trading-day verdicts allow 144h."""

    def requester(_method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload(
                nightly_verdicts=[
                    {
                        "check": "market_data_freshness",
                        "kind": "critical",
                        "ok": True,
                        "ran_at": (NOW - timedelta(hours=65)).isoformat(),
                    },
                    {
                        "check": "nightly_backtest",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=70)).isoformat(),
                    },
                    {
                        "check": "model_key_health",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=6)).isoformat(),
                    },
                    {
                        "check": "research_cards",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=6)).isoformat(),
                    },
                    {
                        "check": "llm_semantic_audit",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=6)).isoformat(),
                    },
                    {
                        "check": "theme_purity@ai",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=6)).isoformat(),
                    },
                    {
                        "check": "custom_fact_check",
                        "kind": "fact",
                        "ok": False,
                        "ran_at": (NOW - timedelta(hours=6)).isoformat(),
                    },
                    {
                        "check": "custom_long_window",
                        "kind": "critical",
                        "ok": True,
                        "max_age_hours": 168,
                        "ran_at": (NOW - timedelta(hours=150)).isoformat(),
                    },
                ]
            )
        return 401, '{"error":"invalid_token"}'

    assert (
        verify_truealpha_prod_surface(
            "https://truealpha.club", requester=requester, now=NOW
        )
        == []
    )


def test_truealpha_prod_surface_enforces_144h_expiry_and_per_item_max_age() -> None:
    def requester(_method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload(
                nightly_verdicts=[
                    {
                        "check": "market_data_freshness",
                        "ok": True,
                        "ran_at": (NOW - timedelta(hours=145)).isoformat(),
                    },
                    {
                        "check": "nightly_backtest",
                        "kind": "critical",
                        "ok": False,
                        "max_age_hours": 72,
                        "ran_at": (NOW - timedelta(hours=73)).isoformat(),
                    },
                    {
                        "check": "output_invariants",
                        "ok": True,
                        "max_age_hours": True,
                        "ran_at": (NOW - timedelta(hours=40)).isoformat(),
                    },
                ]
            )
        return 401, '{"error":"invalid_token"}'

    problems = verify_truealpha_prod_surface(
        "https://truealpha.club", requester=requester, now=NOW
    )
    assert any("nightly_verdict 'market_data_freshness' expired" in p for p in problems)
    assert any("nightly_verdict 'nightly_backtest' failed" in p for p in problems)
    assert any("nightly_verdict 'nightly_backtest' expired" in p for p in problems)
    assert any("nightly_verdict 'output_invariants' expired" in p for p in problems)


def test_truealpha_prod_surface_rejects_unknown_empty_missing_ran_at_and_stale_pending() -> (
    None
):
    def req_unknown(_method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload(
                governed_pointers=[
                    {
                        "universe_id": "topt",
                        "freshness": "fresh",
                        "availability": "unavailable",
                    }
                ],
                nightly_verdicts="unknown",
            )
        return 401, '{"error":"invalid_token"}'

    p_unknown = verify_truealpha_prod_surface(
        "https://truealpha.club", requester=req_unknown, now=NOW
    )
    assert any("governed_pointers" in p for p in p_unknown)
    assert any("nightly_verdicts must be a non-empty list" in p for p in p_unknown)

    def req_bad_items(_method, url, _headers, _body, _timeout):
        if url.endswith("/api/health"):
            return 200, _health_payload(
                nightly_verdicts=[
                    {"check": "output_invariants", "ok": True},
                    {
                        "check": "research_cards",
                        "kind": "critical",
                        "ok": None,
                        "ran_at": (NOW - timedelta(hours=2)).isoformat(),
                        "last_ok_at": (NOW - timedelta(hours=40)).isoformat(),
                    },
                ]
            )
        return 401, '{"error":"invalid_token"}'

    p_items = verify_truealpha_prod_surface(
        "https://truealpha.club", requester=req_bad_items, now=NOW
    )
    assert any(
        "output_invariants" in p and "missing valid ran_at" in p for p in p_items
    )
    assert any(
        "research_cards" in p and "without fresh last_ok_at" in p for p in p_items
    )
