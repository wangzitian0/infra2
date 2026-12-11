"""Idempotent Authentik forward-auth proxy application provisioning."""

from __future__ import annotations

import traceback
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from common.console import error, header, info, success, warning
from common.core.environ import infra_domain, service_domain
from common.deploy.instance_names import app_row, instance_names
from common.security.store import VaultSecrets, get_secrets


def _verify_authentik_auth(client: Any, base_url: str) -> bool:
    """Verify the Authentik admin token against `/api/v3/core/users/me/`."""
    info("Verifying Authentik Root Token...")
    resp = client.get(f"{base_url}/api/v3/core/users/me/")
    if resp.status_code != 200:
        error(f"Root token auth failed: {resp.status_code}")
        return False
    user_data = resp.json()
    user = user_data.get("user", user_data)
    success(f"Authenticated as: {user['username']}")
    return True


def _ensure_authentik_groups(
    client: Any, base_url: str, group_list: list[str]
) -> list[str] | None:
    """Ensure every group in `group_list` exists and return their PKs."""
    info(f"Checking groups: {', '.join(group_list)}...")
    group_pks: list[str] = []
    for group_name in group_list:
        resp = client.get(f"{base_url}/api/v3/core/groups/?name={group_name}")
        if resp.status_code != 200:
            error(f"Failed to query groups: {resp.status_code}")
            return None

        results = resp.json()["results"]
        if not results:
            warning(f"Group '{group_name}' not found, creating...")
            resp = client.post(
                f"{base_url}/api/v3/core/groups/", json={"name": group_name}
            )
            if resp.status_code != 201:
                error(f"Failed to create group: {resp.status_code}")
                return None
            group_pks.append(resp.json()["pk"])
            success(f"Created group: {group_name}")
        else:
            group_pks.append(results[0]["pk"])
            info(f"Found group: {group_name}")
    return group_pks


def _get_authentik_flows(client: Any, base_url: str) -> tuple[str, str] | None:
    """Resolve implicit-consent authorization and invalidation flow UUIDs."""
    resp = client.get(
        f"{base_url}/api/v3/flows/instances/?slug=default-provider-authorization-implicit-consent"
    )
    if resp.status_code != 200 or not resp.json()["results"]:
        error("Default authorization flow not found")
        return None
    auth_flow_uuid = resp.json()["results"][0]["pk"]

    resp = client.get(
        f"{base_url}/api/v3/flows/instances/?slug=default-provider-invalidation-flow"
    )
    if resp.status_code != 200 or not resp.json()["results"]:
        resp = client.get(
            f"{base_url}/api/v3/flows/instances/?slug=default-invalidation-flow"
        )
        if resp.status_code != 200 or not resp.json()["results"]:
            error("Invalidation flow not found")
            return None
    invalidation_flow_uuid = resp.json()["results"][0]["pk"]
    return auth_flow_uuid, invalidation_flow_uuid


def _ensure_access_policies(
    client: Any, base_url: str, slug: str, group_list: list[str]
) -> dict[str, str] | None:
    """Ensure expression policies exist for each group in `group_list`."""
    info(f"Creating access policies (groups: {', '.join(group_list)})...")
    policy_pks: dict[str, str] = {}

    for group_name in group_list:
        policy_name = f"{slug}-require-{group_name}"
        resp = client.get(f"{base_url}/api/v3/policies/expression/?name={policy_name}")
        if resp.status_code == 200 and resp.json()["results"]:
            policy_pks[group_name] = resp.json()["results"][0]["pk"]
            info(f"Policy already exists: {policy_name}")
        else:
            safe_group_name = group_name.replace("'", "\\'")
            resp = client.post(
                f"{base_url}/api/v3/policies/expression/",
                json={
                    "name": policy_name,
                    "execution_logging": False,
                    "expression": f"return ak_is_group_member(request.user, name='{safe_group_name}')",
                },
            )
            if resp.status_code != 201:
                error(
                    f"Failed to create policy for group {group_name}: {resp.status_code} - {resp.text}"
                )
                return None
            policy_pks[group_name] = resp.json()["pk"]
            success(f"Created policy: require {group_name} membership")
    return policy_pks


def _ensure_proxy_provider(
    client: Any,
    base_url: str,
    slug: str,
    external_host: str,
    internal_url: str,
    auth_flow_uuid: str,
    invalidation_flow_uuid: str,
) -> str | None:
    """Ensure the `forward_single` proxy provider exists for `slug`."""
    provider_name = f"{slug}-proxy"
    resp = client.get(f"{base_url}/api/v3/providers/proxy/")
    if resp.status_code == 200:
        for provider in resp.json()["results"]:
            if provider["name"] == provider_name:
                provider_id = provider["pk"]
                info(f"Provider already exists: {provider_name} (pk: {provider_id})")
                return provider_id

    info(f"Creating proxy provider for {external_host}...")
    resp = client.post(
        f"{base_url}/api/v3/providers/proxy/",
        json={
            "name": provider_name,
            "authorization_flow": auth_flow_uuid,
            "invalidation_flow": invalidation_flow_uuid,
            "mode": "forward_single",
            "external_host": external_host,
            "internal_host": internal_url,
        },
    )
    if resp.status_code != 201:
        error(f"Failed to create provider: {resp.status_code} - {resp.text}")
        return None
    provider_id = resp.json()["pk"]
    success(f"Created proxy provider: {provider_id}")
    return provider_id


def _ensure_application(
    client: Any, base_url: str, name: str, slug: str, provider_id: str
) -> tuple[str, str] | None:
    """Ensure the Authentik Application exists for `slug` and `provider_id`."""
    resp = client.get(f"{base_url}/api/v3/core/applications/")
    if resp.status_code == 200:
        for app in resp.json()["results"]:
            if app["slug"] == slug:
                info(f"Application already exists: {name} (slug: {app['slug']})")
                return app["slug"], app["pk"]

    info(f"Creating application: {name}...")
    resp = client.post(
        f"{base_url}/api/v3/core/applications/",
        json={
            "name": name,
            "slug": slug,
            "provider": provider_id,
        },
    )
    if resp.status_code != 201:
        error(f"Failed to create application: {resp.status_code} - {resp.text}")
        return None
    app_data = resp.json()
    success(f"Created application: {name} (slug: {app_data['slug']})")
    return app_data["slug"], app_data["pk"]


def _bind_policies_to_app(
    client: Any, base_url: str, app_pk: str, policy_pks: dict[str, str]
) -> bool:
    """Bind every group policy. False when one binding fails: the app has no group gate."""
    info("Binding access policies to application...")
    bound = True
    for group_name, policy_pk in policy_pks.items():
        found = client.get(
            f"{base_url}/api/v3/policies/bindings/?target={app_pk}&policy={policy_pk}"
        )
        if found.status_code == 200 and found.json().get("results"):
            info(f"Policy binding already exists: {group_name}")
            continue
        resp = client.post(
            f"{base_url}/api/v3/policies/bindings/",
            json={
                "policy": policy_pk,
                "target": app_pk,
                "enabled": True,
                "order": 0,
                "timeout": 30,
            },
        )
        text = resp.text.lower()
        if resp.status_code == 201:
            success(f"Bound policy: {group_name} → application")
        elif resp.status_code == 400 and (
            "already exists" in text or "unique set" in text
        ):
            info(f"Policy binding already exists: {group_name}")
        else:
            error(f"Failed to bind policy {group_name}: {resp.status_code}")
            bound = False
    return bound


def _configure_embedded_outpost(client: Any, base_url: str, provider_id: str) -> bool:
    """Add the provider to the embedded outpost. False when forward auth cannot work."""
    info("Configuring embedded outpost...")
    resp = client.get(
        f"{base_url}/api/v3/outposts/instances/?managed=goauthentik.io/outposts/embedded"
    )
    if resp.status_code != 200:
        error(f"Failed to read the embedded outpost: {resp.status_code}")
        return False
    results = resp.json()["results"]
    if not results:
        error("Embedded outpost not found - forward auth cannot work")
        return False
    outpost = results[0]
    current_providers = outpost.get("providers", [])
    if provider_id in current_providers:
        info("Provider already in outpost")
        return True
    current_providers.append(provider_id)
    resp = client.patch(
        f"{base_url}/api/v3/outposts/instances/{outpost['pk']}/",
        json={
            "providers": current_providers,
            "config": {"authentik_host": base_url},
        },
    )
    if resp.status_code != 200:
        error(f"Failed to update outpost: {resp.status_code}")
        return False
    success("Added provider to embedded outpost")
    return True


_DEFAULT_HOOKS: dict[str, Callable[..., Any]] = {
    "_verify_authentik_auth": _verify_authentik_auth,
    "_ensure_authentik_groups": _ensure_authentik_groups,
    "_get_authentik_flows": _get_authentik_flows,
    "_ensure_access_policies": _ensure_access_policies,
    "_ensure_proxy_provider": _ensure_proxy_provider,
    "_ensure_application": _ensure_application,
    "_bind_policies_to_app": _bind_policies_to_app,
    "_configure_embedded_outpost": _configure_embedded_outpost,
}


def ensure_proxy_app(
    *,
    env_map: Mapping[str, Any],
    name: str,
    slug: str,
    external_host: str,
    internal_host: str,
    port: int | None = None,
    allowed_groups: str = "admins",
    env_name: str | None = None,
    hooks: Mapping[str, Callable[..., Any]] | None = None,
    secrets_reader: Callable[[str, str, str], Any] | None = None,
) -> bool:
    """Idempotently register a forward-auth proxy application and outpost binding."""
    header(f"Creating SSO App: {name}", "Proxy Provider + Access Policy")

    raw_env = str(
        env_name or env_map.get("ENVIRONMENT") or env_map.get("ENV") or "production"
    ).strip()
    resolved_env = "production" if raw_env == "prod" else raw_env

    reader = secrets_reader or get_secrets
    authentik_secrets = reader("platform", "authentik", resolved_env)
    try:
        root_token = authentik_secrets.get("root_token") or authentik_secrets.get(
            "api_token"
        )
    except VaultSecrets.VaultSecretNotFoundError:
        root_token = None
    except VaultSecrets.VaultError as exc:
        error(f"Failed to read Authentik Root Token from Vault: {exc}")
        return False

    if not root_token:
        error("Authentik Root Token not found in Vault")
        info("\nRun first: invoke authentik.shared.create-root-token")
        return False

    effective_env = {**dict(env_map), "ENV": resolved_env}
    base_host = service_domain("sso", effective_env)
    if not base_host:
        error("INTERNAL_DOMAIN not set")
        return False
    base_url = f"https://{base_host}"
    effective_port = port or 8080
    internal_url = f"http://{internal_host}:{effective_port}"
    group_list = [g.strip() for g in allowed_groups.split(",") if g.strip()]

    step_hooks = {**_DEFAULT_HOOKS, **(dict(hooks) if hooks else {})}
    client = httpx.Client(
        verify=True,
        timeout=30.0,
        headers={"Authorization": f"Bearer {root_token}"},
    )
    try:
        if not step_hooks["_verify_authentik_auth"](client, base_url):
            return False

        if step_hooks["_ensure_authentik_groups"](client, base_url, group_list) is None:
            return False

        flows = step_hooks["_get_authentik_flows"](client, base_url)
        if not flows:
            return False
        auth_flow_uuid, invalidation_flow_uuid = flows

        policy_pks = step_hooks["_ensure_access_policies"](
            client, base_url, slug, group_list
        )
        if policy_pks is None:
            return False

        provider_id = step_hooks["_ensure_proxy_provider"](
            client,
            base_url,
            slug,
            external_host,
            internal_url,
            auth_flow_uuid,
            invalidation_flow_uuid,
        )
        if not provider_id:
            return False

        app_info = step_hooks["_ensure_application"](
            client, base_url, name, slug, provider_id
        )
        if not app_info:
            return False
        app_slug, app_pk = app_info

        if not step_hooks["_bind_policies_to_app"](
            client, base_url, app_pk, policy_pks
        ):
            return False
        if not step_hooks["_configure_embedded_outpost"](client, base_url, provider_id):
            return False

        info(f"\n✨ SSO protection enabled for {external_host}")
        info(f"Access control: Only users in [{', '.join(group_list)}] can access")
        info(f"Admin URL: {base_url}/if/admin/#/core/applications/{app_slug}")
        return True

    except Exception as exc:
        error(f"API error: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return False
    finally:
        client.close()


def ensure_canary_sso_app(
    *,
    service_id: str,
    display_line: str,
    env_name: str,
    env_map: Mapping[str, Any],
    port: int = 8000,
) -> bool:
    """Ensure Authentik proxy protection is provisioned for a Canary line on fixed deploys."""
    raw_env = str(env_name).strip()
    deploy_env = "production" if raw_env == "prod" else raw_env
    if deploy_env not in ("production", "staging"):
        return True

    internal_domain = str(
        env_map.get("INTERNAL_DOMAIN") or infra_domain() or ""
    ).strip()
    if not internal_domain:
        error("INTERNAL_DOMAIN not set")
        return False

    names = instance_names(
        app_row(service_id), deploy_env, platform_domain=internal_domain
    )
    domain_suffix = "" if deploy_env == "production" else f"-{deploy_env}"
    slug_prefix = service_id.split("/", 1)[0].replace("_", "-")
    app_name = (
        f"Canary Todo {display_line}"
        f"{(' (' + domain_suffix.lstrip('-') + ')') if domain_suffix else ''}"
    )
    app_slug = f"{slug_prefix}{domain_suffix}"
    # Authentik rejects underscores in URL hostnames; forward_single routes via Traefik labels.
    internal_host = names.container("app").replace("_", "-")
    effective_env = {
        **dict(env_map),
        "ENV": deploy_env,
        "ENV_DOMAIN_SUFFIX": domain_suffix,
        "INTERNAL_DOMAIN": internal_domain,
    }
    return ensure_proxy_app(
        env_map=effective_env,
        env_name=deploy_env,
        name=app_name,
        slug=app_slug,
        external_host=f"https://{names.host}",
        internal_host=internal_host,
        port=port,
    )
