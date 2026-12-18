"""Is the host behind an environment reachable through its Cloudflare edge? (#2517)

The edge check of ``pre`` (``probe_public_edge``) reads ``/cdn-cgi/trace``, which the edge
answers itself. It passes when the host is down. A deploy then starts and fails in
``operation`` on an error such as ``Cannot connect to the Docker daemon``, and the release tag
is spent: the two Staging trains v4.10.26 and v4.10.27 ended that way on 2026-12-16.

This probe asks for ``/api/health`` of a Canary host, which the edge forwards to the origin.
Cloudflare answers 521, 522 or 523 when it cannot reach the origin: the host or the proxy on
it is down. No application sends these statuses. Any other answer passes, a 5xx of a broken
Canary included, so a deploy that repairs the Canary is not stopped (#2194).

522 comes only after the TCP handshake of the edge to the origin timed out, which Cloudflare
documents as 19 seconds. A host that is off, or drops packets, answers 522 and not 521, so the
timeout of one attempt must be longer than that, or the probe reads "timed out" and passes.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from collections.abc import Callable

from common.core.constants import (
    APP_HEALTH_PATH,
    PUBLIC_PROBE_ATTEMPTS,
    PUBLIC_PROBE_PAUSE_SECONDS,
)
from common.observability.canary_verify import _NoRedirectHandler

#: The statuses of Cloudflare for an origin that it cannot reach (web server is down, connection
#: timed out, origin is unreachable). 524 and 520 are not here: the origin answered or the
#: reason is not known.
ORIGIN_DOWN_STATUSES = frozenset({521, 522, 523})
HEALTH_PATH = APP_HEALTH_PATH
#: Longer than the 19 seconds that the edge waits for the handshake before it answers 522.
ORIGIN_TIMEOUT_SECONDS = 25.0


def origin_status(domain: str, timeout: float = ORIGIN_TIMEOUT_SECONDS) -> int | str:
    """The HTTP status of ``GET /api/health`` on ``domain``, or the reason that there is none."""
    request = urllib.request.Request(
        f"https://{domain}{HEALTH_PATH}",
        headers={"User-Agent": "infra2-origin-ready/1.0"},
    )
    try:
        with urllib.request.build_opener(_NoRedirectHandler()).open(
            request, timeout=timeout
        ) as response:
            return int(response.status)
    except urllib.error.HTTPError as err:
        return int(err.code)
    except Exception as err:  # noqa: BLE001 - no answer: the reason is the evidence
        return str(err)


def probe_origin(
    domain: str,
    *,
    attempts: int = PUBLIC_PROBE_ATTEMPTS,
    pause_seconds: float = PUBLIC_PROBE_PAUSE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    status: Callable[[str], int | str] = origin_status,
) -> tuple[bool, str]:
    """``(False, detail)`` when the edge of ``domain`` answers 521, 522 or 523 on every attempt.

    An answer of another status, or no answer at all, passes: no answer is the case of
    ``probe_public_edge``, and the detail names what was read."""
    answer: int | str = ""
    for attempt in range(1, attempts + 1):
        answer = status(domain)
        if not (isinstance(answer, int) and answer in ORIGIN_DOWN_STATUSES):
            return (
                True,
                f"{domain}: GET {HEALTH_PATH} answered {answer} (attempt {attempt} of {attempts})",
            )
        if attempt < attempts:
            sleep(pause_seconds)
    return (
        False,
        f"{domain}: the edge cannot reach the host (GET {HEALTH_PATH} answered {answer} "
        f"on each of {attempts} attempts)",
    )
