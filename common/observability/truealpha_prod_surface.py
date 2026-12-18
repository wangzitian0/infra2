"""Daily read-only Production smoke check for https://truealpha.club (#2394).

Checks two secret-free invariants on TrueAlpha Production without any login credentials:
1. GET /api/health returns HTTP 200, healthy status, non-empty non-stale governed_pointers,
   and no failed critical nightly_verdicts or expired nightly_verdicts.
2. Unauthenticated POST /api/mcp/ returns HTTP 401 (MCP surface never left open).
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_TRUEALPHA_PROD_URL = "https://truealpha.club"
DEFAULT_VERDICT_MAX_AGE_HOURS = 36.0
DEFAULT_TRADING_VERDICT_MAX_AGE_HOURS = 144.0
DEFAULT_USER_AGENT = "infra2-ops-audit/1.0"
_LEGACY_FACT_VERDICTS = frozenset(
    {
        "model_key_health",
        "research_cards",
        "nightly_backtest",
        "llm_semantic_audit",
    }
)
_LEGACY_EXTENDED_AGE_VERDICTS = frozenset({"market_data_freshness", "nightly_backtest"})
_MCP_INIT_BODY = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "infra2-prod-surface", "version": "1.0"},
        },
    }
).encode("utf-8")

HttpRequester = Callable[
    [str, str, dict[str, str], bytes | None, float], tuple[int, str]
]


def default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float = 15.0,
) -> tuple[int, str]:
    req_headers = {"User-Agent": DEFAULT_USER_AGENT, **headers}
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), raw


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )


def _verdict_max_age_hours(item: Mapping[str, Any], name: str, default: float) -> float:
    raw = item.get("max_age_hours")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val > 0:
            return val
    elif isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            val = 0.0
        if math.isfinite(val) and val > 0:
            return val
    if name in _LEGACY_EXTENDED_AGE_VERDICTS:
        return DEFAULT_TRADING_VERDICT_MAX_AGE_HOURS
    return default


def verify_truealpha_prod_surface(
    base_url: str = DEFAULT_TRUEALPHA_PROD_URL,
    *,
    requester: HttpRequester = default_http_request,
    timeout: float = 15.0,
    now: datetime | None = None,
    verdict_max_age_hours: float = DEFAULT_VERDICT_MAX_AGE_HOURS,
) -> list[str]:
    """Return a list of invariant failure descriptions (empty when healthy)."""
    base = base_url.strip().rstrip("/")
    if not base:
        return ["base_url is required"]

    problems: list[str] = []
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    health_url = f"{base}/api/health"
    health_headers = {"User-Agent": DEFAULT_USER_AGENT}
    try:
        status, body = requester("GET", health_url, health_headers, None, timeout)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"{health_url} request failed: {type(exc).__name__}: {exc}")
        status, body = 0, ""

    if status != 0:
        if status != 200:
            problems.append(f"{health_url} returned HTTP {status}, expected 200")
        else:
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                problems.append(f"{health_url} returned invalid JSON: {exc}")
                payload = None
            if not isinstance(payload, dict):
                if payload is not None:
                    problems.append(f"{health_url} payload is not a JSON object")
            else:
                health_ok = (
                    payload.get("ok") is True or payload.get("status") == "healthy"
                )
                if not health_ok or payload.get("status") not in (None, "healthy"):
                    problems.append(
                        f"{health_url} unhealthy status={payload.get('status')!r} ok={payload.get('ok')!r}"
                    )
                pointers = payload.get("governed_pointers")
                if not isinstance(pointers, list) or not pointers:
                    problems.append(
                        f"{health_url} governed_pointers must be a non-empty list, got {pointers!r}"
                    )
                else:
                    bad_pointers = [
                        f"{item.get('universe_id') or 'unknown'}(freshness={item.get('freshness')!r}, availability={item.get('availability')!r})"
                        if isinstance(item, dict)
                        else f"invalid_entry({item!r})"
                        for item in pointers
                        if not isinstance(item, dict)
                        or item.get("freshness") != "fresh"
                        or item.get("availability") != "available"
                    ]
                    if bad_pointers:
                        problems.append(
                            f"{health_url} unhealthy/stale governed_pointers: {', '.join(bad_pointers)}"
                        )
                verdicts = payload.get("nightly_verdicts")
                if not isinstance(verdicts, list) or not verdicts:
                    problems.append(
                        f"{health_url} nightly_verdicts must be a non-empty list, got {verdicts!r}"
                    )
                else:
                    for item in verdicts:
                        if not isinstance(item, dict):
                            problems.append(
                                f"{health_url} nightly_verdicts entry must be an object, got {item!r}"
                            )
                            continue
                        name = str(item.get("check") or item.get("name") or "unknown")
                        kind = str(item.get("kind") or "").strip().lower() or (
                            "fact"
                            if name in _LEGACY_FACT_VERDICTS
                            or name.startswith("theme_purity@")
                            else "critical"
                        )
                        max_age_hours = _verdict_max_age_hours(
                            item, name, verdict_max_age_hours
                        )
                        ran_at = _parse_iso_utc(item.get("ran_at"))
                        if ran_at is None:
                            problems.append(
                                f"{health_url} nightly_verdict {name!r} missing valid ran_at"
                            )
                        elif ran_at < current - timedelta(hours=max_age_hours):
                            problems.append(
                                f"{health_url} nightly_verdict {name!r} expired ({item.get('ran_at')})"
                            )
                        if kind == "fact":
                            continue
                        ok_val = item.get("ok")
                        if ok_val is False:
                            # The App's own reason, so the page names the cause (truealpha#2139).
                            summary = str(item.get("summary") or "").strip()[:200]
                            problems.append(
                                f"{health_url} nightly_verdict {name!r} failed"
                                + (f": {summary}" if summary else "")
                            )
                        elif ok_val is None:
                            last_ok = _parse_iso_utc(item.get("last_ok_at"))
                            if last_ok is None or last_ok < current - timedelta(
                                hours=max_age_hours
                            ):
                                problems.append(
                                    f"{health_url} nightly_verdict {name!r} pending without fresh last_ok_at"
                                )
                        elif ok_val is not True:
                            problems.append(
                                f"{health_url} nightly_verdict {name!r} has non-boolean ok={ok_val!r}"
                            )

    mcp_url = f"{base}/api/mcp/"
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    try:
        mcp_status, _ = requester("POST", mcp_url, mcp_headers, _MCP_INIT_BODY, timeout)
        if mcp_status != 401:
            problems.append(
                f"{mcp_url} unauthenticated POST returned HTTP {mcp_status}, expected 401"
            )
    except Exception as exc:  # noqa: BLE001
        problems.append(f"{mcp_url} request failed: {type(exc).__name__}: {exc}")

    return problems
