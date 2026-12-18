"""The health route of each App in ``harness/repos.yaml``, and the read of its JSON body.

A leaf of the standard library: the release code (``reconcile_iac_inputs``, the scheduled
audit of #2545) reads the served release with it and imports no harness status or
delivery board. ``status`` and ``common.delivery.reality`` import from here.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

# fetcher(url, timeout) returns the decoded JSON body. It raises OSError when nothing
# answers and ValueError when the body is not JSON. `fetch_json` is the real one.
Fetcher = Callable[[str, float], Any]
HEALTH_TIMEOUT_SECONDS = 8.0
MAX_BODY_BYTES = 1024 * 1024
HEALTH_USER_AGENT = (
    "Mozilla/5.0 (compatible; infra2-harness-status/1.0; "
    "+https://github.com/wangzitian0/infra2)"
)
#: The keys of ``health`` in ``repos.yaml``: it maps each to the https URL of a route.
HEALTH_ENVIRONMENTS = ("staging", "production")


def fetch_json(url: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> Any:
    """GET an https URL and decode the JSON body. The only network call of `status`."""
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url!r}")
    origin = urlsplit(url)
    request = urllib.request.Request(url, headers={"User-Agent": HEALTH_USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        final_url = response.geturl()
        if not final_url.startswith("https://"):  # urllib follows redirects
            raise ValueError("redirected to a URL that is not https")
        final = urlsplit(final_url)
        if (final.hostname, final.port) != (origin.hostname, origin.port):
            raise ValueError(f"redirected to another host: {final.netloc!r}")
        body = response.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        raise ValueError("response body is larger than 1 MiB")
    return json.loads(body)


def health_urls(
    manifest: Mapping[str, Any], apps: Iterable[tuple[str, str]]
) -> dict[str, dict[str, str]]:
    """App id to environment to health URL, for each ``(App id, repository)`` of ``apps``.

    ``repos.yaml`` names the route of an App row in ``app_releases.<id>/app.health`` of the
    repository that holds it, or in ``health`` of the repository of the row.
    """
    by_unit: dict[str, Mapping[str, Any]] = {}
    by_repository: dict[str, Mapping[str, Any]] = {}
    for entry in manifest.get("repositories") or ():
        if not isinstance(entry, Mapping):
            continue
        if isinstance(entry.get("health"), Mapping):
            by_repository[str(entry.get("id"))] = entry["health"]
        for unit, spec in (entry.get("app_releases") or {}).items():
            if isinstance(spec, Mapping) and isinstance(spec.get("health"), Mapping):
                by_unit[str(unit)] = spec["health"]
    urls: dict[str, dict[str, str]] = {}
    for app, repository in apps:
        health = by_unit.get(f"{app}/app") or by_repository.get(repository) or {}
        urls[app] = {
            env: str(health[env]) for env in HEALTH_ENVIRONMENTS if env in health
        }
    return urls


def read_health(url: str, fetcher: Fetcher) -> tuple[Mapping[str, Any] | None, str]:
    """The JSON body of a health route, also of a non-2xx answer, or ``None`` and why not."""
    try:
        body = fetcher(url, HEALTH_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"null")
        except (ValueError, OSError):
            return None, f"HTTP {exc.code}"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return None, f"unreachable ({type(exc).__name__})"
    if not isinstance(body, Mapping):
        return None, "no JSON object"
    return body, ""


def body_text(body: Mapping[str, Any] | None, field: str) -> str:
    """The stripped string ``field`` of a health body, or ``""``."""
    value = body.get(field) if body is not None else None
    return value.strip() if isinstance(value, str) else ""
