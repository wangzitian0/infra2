"""Single source of truth for OpenPanel client configuration (#840).

Canonical domain location for per-app, per-environment OpenPanel client IDs and
compose-env contributions. Previously located in tools/openpanel_clients.py.
"""

from __future__ import annotations

# One OpenPanel project per (app, environment). Empty/missing => analytics is a no-op
# (the component config-gates on a non-empty client id).
APP_OPENPANEL_CLIENTS: dict[str, dict[str, str]] = {
    "finance_report": {
        "production": "28bfa625-8751-4424-9514-29c967f77550",
        "staging": "62d5cfe0-2480-4b6e-b76f-8eabbcaf698f",
        # #375: the "preview" OpenPanel project (project id `finance-preview`,
        # client "preview web") — all preview aliases (main / pr-N / commit-<sha7>)
        # share this one project; alias granularity lives in event attributes.
        "preview": "6e8f9d85-4456-4dcb-bc2b-7b68298f22dd",
    },
    "truealpha": {
        "production": "",
        "staging": "",
        "preview": "",
    },
}

OPENPANEL_CLIENTS: dict[str, str] = APP_OPENPANEL_CLIENTS["finance_report"]

# The two deploy paths name prod differently: deploy_v2/deploy_primitive uses
# `prod`, the legacy `ENV` uses `production`. Normalize to the map's canonical keys.
_ENV_ALIASES = {"prod": "production"}
_APP_ALIASES = {"platform": "finance_report"}


def openpanel_env(
    env_name: str,
    *,
    app: str = "finance_report",
    domain: str = "",
) -> dict[str, str]:
    """Return the OpenPanel compose-env contribution for ``(app, env_name)``.

    Accepts either naming convention (`prod`/`production`) and full service names
    such as ``truealpha/app``. `OPENPANEL_ENVIRONMENT` is set only when a real client
    id exists — mirroring the config-gate (no client id => analytics stays inert).
    When ``domain`` is provided (typically ``infra_domain()``), emits platform-hosted
    ``OPENPANEL_API_URL`` and ``OPENPANEL_SCRIPT_URL`` so custom-domain apps like
    ``truealpha.club`` do not resolve OpenPanel against their own product domain.
    """
    canonical = _ENV_ALIASES.get(env_name, env_name)
    raw_app = app.split("/", 1)[0].strip().lower() or "finance_report"
    app_key = _APP_ALIASES.get(raw_app, raw_app)
    if app_key.startswith("todo_v"):
        app_key = "finance_report"
    client_id = APP_OPENPANEL_CLIENTS.get(app_key, {}).get(canonical, "")
    env_vars = {
        "OPENPANEL_CLIENT_ID": client_id,
        "OPENPANEL_ENVIRONMENT": canonical if client_id else "",
    }
    cleaned_domain = domain.strip()
    if cleaned_domain:
        env_vars["OPENPANEL_API_URL"] = f"https://openpanel.{cleaned_domain}/api"
        env_vars["OPENPANEL_SCRIPT_URL"] = f"https://openpanel.{cleaned_domain}/op1.js"
    return env_vars


__all__ = [
    "APP_OPENPANEL_CLIENTS",
    "OPENPANEL_CLIENTS",
    "openpanel_env",
]
