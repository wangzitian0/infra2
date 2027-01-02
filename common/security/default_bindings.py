"""Convention-over-configuration env.binding.json defaults for App services (#2306)."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from common.deploy.instance_names import APPS_YAML, load_app_rows

_INJECTED_SHARED_KEYS = (
    "AUTHENTIK_ENDPOINT",
    "ENVIRONMENT",
    "INFRA_SERVICE_ID",
    "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
    "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
    "OPENPANEL_API_URL",
    "OPENPANEL_CLIENT_ID",
    "OPENPANEL_ENVIRONMENT",
    "OPENPANEL_HEALTH_URL",
    "OPENPANEL_SCRIPT_URL",
    "PORT",
    "S3_BUCKET",
    "S3_ENDPOINT",
    "S3_PUBLIC_ENDPOINT",
    "SIGNOZ_OTEL_COLLECTOR",
)
_RELEASE_INJECTED_KEYS = (
    "CONFIGURATION_SHA256",
    "NEXT_PUBLIC_GIT_SHA",
)
_RUNTIME_SECRET_KEYS = (
    "AUTH_TOKEN_SECRET",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
)
_HUMAN_SECRET_KEYS = (
    "GITHUB_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "NOTIFY_URLS",
    "OPENPANEL_CLIENT_SECRET",
    "OTEL_EXPORTER_OTLP_HEADERS",
)


def default_app_binding(
    service_id: str,
    *,
    apps_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Derive standard ``env.binding.json`` entries for ``service_id`` from conventions."""
    app_id, _, component = service_id.partition("/")
    if component != "app":
        return {}

    defaults: dict[str, dict[str, Any]] = {
        key: {"injected": True} for key in _INJECTED_SHARED_KEYS
    }
    for key in _RELEASE_INJECTED_KEYS:
        defaults[key] = {"injected": True, "source": "release"}
    for key in _RUNTIME_SECRET_KEYS:
        defaults[key] = {"source": "runtime"}
    for key in _HUMAN_SECRET_KEYS:
        defaults[key] = {"source": "human"}

    row = next(
        (item for item in load_app_rows(apps_path or APPS_YAML) if item.id == app_id),
        None,
    )
    if row is not None:
        if row.stores.get("postgres") == "shared":
            defaults["DATABASE_URL"] = {
                "source": "runtime",
                "composed_from": (
                    f"postgresql://{row.id}_app:{{POSTGRES_PASSWORD}}"
                    f"@platform-postgres{{env:ENV_SUFFIX}}:5432/{row.id}"
                ),
                "store_key": "POSTGRES_PASSWORD",
            }
        if row.stores.get("redis") == "shared":
            defaults["REDIS_URL"] = {
                "source": "runtime",
                "provided_by": "platform/redis:password",
                "composed_from": "redis://:{password}@platform-redis{env:ENV_SUFFIX}:6379/0",
            }
    return defaults


def _needs_supply_by_env(manifest: Mapping[str, Any] | str | bytes) -> dict[str, bool]:
    raw: Any = json.loads(manifest) if isinstance(manifest, str | bytes) else manifest
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, bool] = {}
    for entry in raw.get("fields") or ():
        if not isinstance(entry, Mapping):
            continue
        env = str(entry.get("env") or "").strip()
        if env:
            raw_req_in = entry.get("required_in")
            deployed_req_in = isinstance(raw_req_in, list | tuple) and bool(
                set(raw_req_in) & {"preview", "staging", "prod", "production"}
            )
            out[env] = bool(
                entry.get("required")
                or not entry.get("has_default", True)
                or entry.get("sensitive")
                or deployed_req_in
            )
    return out


def effective_binding(
    service_id: str,
    explicit: Mapping[str, Mapping[str, Any]],
    *,
    manifest: Mapping[str, Any] | str | bytes | None = None,
    apps_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge convention defaults (for fields needing supply) with explicit overrides."""
    defaults = default_app_binding(service_id, apps_path=apps_path)
    if manifest is not None:
        needed = _needs_supply_by_env(manifest)
        merged = {
            key: entry for key, entry in defaults.items() if needed.get(key, False)
        }
    else:
        merged = dict(defaults)
    for key, entry in explicit.items():
        merged[str(key)] = dict(entry)
    return merged


def minimal_binding(
    service_id: str,
    full_binding: Mapping[str, Mapping[str, Any]],
    *,
    manifest: Mapping[str, Any] | str | bytes | None = None,
    apps_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Strip entries that ``effective_binding`` restores so round-trips are lossless."""
    restorable = effective_binding(
        service_id, {}, manifest=manifest, apps_path=apps_path
    )
    return {
        str(key): dict(entry)
        for key, entry in full_binding.items()
        if dict(entry) != restorable.get(str(key))
    }


__all__ = [
    "default_app_binding",
    "effective_binding",
    "minimal_binding",
]
