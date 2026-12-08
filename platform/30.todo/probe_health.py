#!/usr/bin/env python3
"""Verify Canary Todo /api/health endpoint for runtime hook slots (#1554)."""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence

GATE_VERDICT_WAIT_SECONDS = 90
GATE_MAX_VERDICT_AGE_SECONDS = 180
GATE_REQUEST_TIMEOUT_SECONDS = 10
HEALTH_POLL_MAX_ATTEMPTS = 3
HEALTH_POLL_RETRY_SECONDS = 3.0
GATE_POLL_SECONDS = 10
SSO_PROTECTED_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403})
# The Canary image pin of the deployed release (common/deploy/canary_pin.py owns the format).
CANARY_PIN_RE = re.compile(
    r"ghcr\.io/wangzitian0/infra2-canary-todo:v(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}"
)


_SLOT_VERSION_RE = re.compile(r'(?m)^\s*version:\s*["\']?(\d+\.\d+\.\d+)["\']?')
_APP_CANARY_RELEASE_RE = re.compile(
    r"todo_v\d+_\d+/app:\s*\n\s*release_tag:\s*[\"']?v(\d+\.\d+\.\d+)[\"']?"
)


def pinned_canary_sdks(ref: str, runner=subprocess.run) -> frozenset[str]:
    """The SDK version of each Canary slot/app in ``slots.yaml`` and ``repos.yaml`` at ``ref`` (#2239)."""
    found: set[str] = set()
    slots = runner(
        ["git", "show", f"{ref}:platform/30.todo/slots.yaml"],
        capture_output=True,
        text=True,
    )
    if slots.returncode == 0:
        found.update(_SLOT_VERSION_RE.findall(slots.stdout))
    repos = runner(
        ["git", "show", f"{ref}:harness/repos.yaml"],
        capture_output=True,
        text=True,
    )
    if repos.returncode == 0:
        found.update(_APP_CANARY_RELEASE_RE.findall(repos.stdout))
    return frozenset(found)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HealthCheckResult:
    """Result returned by ``poll_until_healthy``."""

    __slots__ = ("attempts", "status_code", "body")

    def __init__(self, attempts: int, status_code: int, body: str) -> None:
        self.attempts = attempts
        self.status_code = status_code
        self.body = body


def default_http_get(
    *, timeout: float = 10.0, follow_redirects: bool = True
) -> Callable[[str], tuple[int, str]]:
    """Return a stdlib GET probe returning ``(status_code, body_text)`` or ``(0, error)``."""
    opener = (
        urllib.request.build_opener()
        if follow_redirects
        else urllib.request.build_opener(_NoRedirectHandler())
    )

    def _http_get(url: str) -> tuple[int, str]:
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": "canary-todo-probe/1.0"},
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                return int(resp.status), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace") if err.fp else ""
            return int(err.code), body
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, str(exc)

    return _http_get


def poll_until_healthy(
    url: str,
    *,
    http_get: Callable[[str], tuple[int, str]],
    max_attempts: int = HEALTH_POLL_MAX_ATTEMPTS,
    interval_seconds: float = HEALTH_POLL_RETRY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> HealthCheckResult:
    """Poll ``url`` until HTTP 200 or raise ``RuntimeError`` after ``max_attempts``."""
    last_status = 0
    for attempt in range(1, max_attempts + 1):
        status_code, body = http_get(url)
        last_status = status_code
        if status_code == 200:
            return HealthCheckResult(
                attempts=attempt, status_code=status_code, body=body
            )
        if attempt < max_attempts:
            sleep(interval_seconds)
    raise RuntimeError(
        f"{url}: did not become healthy after {max_attempts} attempts "
        f"(last status: HTTP {last_status})"
    )


def _default_summary_sso_probe(summary_url: str, timeout: float) -> int:
    """Issue unauthenticated POST /api/todos/summary without following redirects."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(
        summary_url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "canary-todo-probe/1.0",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)


def summary_sso_status(
    probe,
    summary_url: str,
    timeout: float,
    *,
    attempts: int = HEALTH_POLL_MAX_ATTEMPTS,
    interval_seconds: float = HEALTH_POLL_RETRY_SECONDS,
) -> int:
    """The status of the SSO probe; a network timeout or reset gets another try.

    Staging v3.2.9 (run 45585889631) failed on one read timeout of this POST; the next
    three POSTs from a laptop got 302 in 0.1 s. An HTTP status (any code) is an answer
    and never gets another try. The last network error is raised.
    """
    for attempt in range(1, attempts + 1):
        try:
            return probe(summary_url, timeout)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == attempts:
                raise RuntimeError(
                    f"POST {summary_url} got no HTTP answer after {attempts} attempts: {exc!r}"
                ) from exc
            time.sleep(interval_seconds)
    raise AssertionError("unreachable")


def _verdict_age_seconds(checked_at: object) -> float | None:
    try:
        stamp = calendar.timegm(time.strptime(str(checked_at), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    return time.time() - stamp


def main(
    argv: Sequence[str] | None = None,
    *,
    summary_probe: Callable[[str, float], int] | None = None,
    pin_reader: Callable[[str], frozenset[str]] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base_url",
        help="Base service URL (for example https://todo-staging.zitian.party).",
    )
    parser.add_argument(
        "--require-service",
        default="",
        help="Require payload['service'] to equal this value.",
    )
    parser.add_argument(
        "--verify-summary-sso",
        action="store_true",
        help="Verify unauthenticated POST /api/todos/summary stays protected by SSO.",
    )
    parser.add_argument(
        "--gate",
        metavar="REF",
        default="",
        help="Require canary.ok true and git_sha equal to the commit of REF.",
    )
    parser.add_argument(
        "--sdk-version",
        # The train gives each hook row the version of its Canary line (#2239).
        default=os.environ.get("CANARY_LINE_VERSION", ""),
        help="With --gate: require sdk_version to equal this version, pinned at REF "
        "(default: CANARY_LINE_VERSION).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=GATE_REQUEST_TIMEOUT_SECONDS,
        help="HTTP request timeout in seconds.",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=HEALTH_POLL_MAX_ATTEMPTS,
        help="Maximum health poll attempts before failing.",
    )
    parser.add_argument(
        "--retry-interval",
        type=float,
        default=HEALTH_POLL_RETRY_SECONDS,
        help="Seconds to wait between retry attempts.",
    )
    args = parser.parse_args(argv)
    if args.attempts < 1:
        parser.error("--attempts must be >= 1")
    if args.retry_interval < 0:
        parser.error("--retry-interval must be >= 0")
    args.sdk_version = args.sdk_version.strip()
    if args.gate and not args.sdk_version:
        parser.error("--gate requires --sdk-version or CANARY_LINE_VERSION")

    url = f"{args.base_url.rstrip('/')}/api/health"
    deadline = time.monotonic() + GATE_VERDICT_WAIT_SECONDS
    while True:
        response = poll_until_healthy(
            url,
            http_get=default_http_get(timeout=float(args.timeout)),
            max_attempts=args.attempts,
            interval_seconds=args.retry_interval,
        )
        try:
            payload = json.loads(response.body)
        except (ValueError, TypeError) as exc:
            raise AssertionError(f"invalid JSON from {url}: {response.body!r}") from exc
        if not isinstance(payload, dict):
            raise AssertionError(f"expected JSON object from {url}: {payload!r}")
        canary = payload.get("canary")
        # Gate mode waits for a verdict, not for a pass: a red verdict ends the wait.
        pending = (
            args.gate and isinstance(canary, dict) and not canary.get("checked_at")
        )
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"no canary verdict after {GATE_VERDICT_WAIT_SECONDS}s: {canary!r}"
            )
        time.sleep(GATE_POLL_SECONDS)
    if payload.get("ok") is not True:
        raise AssertionError(response.body)
    if args.require_service and payload.get("service") != args.require_service:
        raise AssertionError(response.body)
    if args.verify_summary_sso:
        probe = summary_probe or _default_summary_sso_probe
        summary_url = f"{args.base_url.rstrip('/')}/api/todos/summary"
        status_code = summary_sso_status(
            probe,
            summary_url,
            float(args.timeout),
            attempts=args.attempts,
            interval_seconds=args.retry_interval,
        )
        if status_code not in SSO_PROTECTED_STATUSES:
            raise AssertionError(
                f"unauthenticated POST {summary_url} returned {status_code}; expected SSO redirect/deny"
            )
    if args.gate:
        expected = subprocess.run(
            ["git", "rev-parse", f"{args.gate}^{{commit}}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        canary = payload.get("canary")
        if not isinstance(canary, dict) or canary.get("ok") is not True:
            raise AssertionError(f"canary verdict is not ok: {canary!r}")
        age = _verdict_age_seconds(canary.get("checked_at"))
        if age is None or age < -60 or age > GATE_MAX_VERDICT_AGE_SECONDS:
            raise AssertionError(f"canary verdict is stale or unreadable: {canary!r}")
        if (
            os.environ.get("CANARY_SKIP_GIT_SHA_CHECK") != "1"
            and payload.get("git_sha") != expected
        ):
            raise AssertionError(f"git_sha {payload.get('git_sha')!r} != {expected}")
        # The check name of the train holds the line version; the container must run it
        # and REF must pin it (infra2-sdk#247, #2239).
        pinned = (pin_reader or pinned_canary_sdks)(args.gate)
        if args.sdk_version not in pinned:
            raise AssertionError(
                f"{args.gate!r} pins no Canary of SDK {args.sdk_version} "
                f"(pins: {', '.join(sorted(pinned)) or 'none'})"
            )
        if payload.get("sdk_version") != args.sdk_version:
            raise AssertionError(
                f"sdk_version {payload.get('sdk_version')!r} != Canary line SDK {args.sdk_version}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
