# Homer Portal

> **Category**: Portal (20-29)

Static homepage for platform services, powered by Homer. Protected by Authentik SSO.

## Files

| File | Purpose |
|------|---------|
| `compose.yaml` | Docker Compose + SSO forward auth labels |
| `deploy.py` | PortalDeployer and status checks |
| `config.yml.tmpl` | Homer config template (rendered before deploy) |

## Source of Truth

- `platform/21.portal/compose.yaml` - service definition + SSO labels
- `platform/21.portal/config.yml.tmpl` - Homer links and layout
- `common/observability/portal_apps.py` - items of the `Applications` group and the Canary links, derived from the registry and the App table
- `${DATA_PATH}/config.yml` - rendered config on VPS

## Deployment

```bash
# Deploy Staging through deploy_v2 (Production promotes via reconcile-iac-inputs.yml promote_prod=true)
python -m tools.deploy_v2 --service platform/portal --type staging --iac-ref vX.Y.Z --domain zitian.party

# Repair/debug only
invoke portal.sync --force
```

`pre_compose` will:
- create `${DATA_PATH}`
- render `config.yml.tmpl` with `INTERNAL_DOMAIN` + `ENV_DOMAIN_SUFFIX` and the derived `Applications` items and Canary links
- upload `${DATA_PATH}/config.yml`

## SSO Protection

Portal is protected by Authentik forward auth. Only users in `admins` group can access.

### Key Configuration

> **重要**：SSO 保护的服务必须禁用 Dokploy 自动域名配置，否则 compose.yaml 中的 forwardauth 中间件会被覆盖。

`deploy.py` 中设置 `subdomain = None`，让 compose.yaml 的 Traefik labels 生效。

### Setup SSO (Automated)

Run the one-time setup task to register Portal in Authentik:

```bash
invoke portal.sso-setup
```

This task will:
1. Ensure Authentik Root Token exists
2. Ensure `admins` group exists
3. Create the Proxy Provider and Application with correct domains

### Setup SSO (Manual - Legacy)

If you prefer manual setup:

```bash
# 1. Create Authentik Root Token
export VAULT_ROOT_TOKEN=<vault-admin-token>
invoke authentik.shared.create-root-token

# 2. Setup admin group
invoke authentik.shared.setup-admin-group

# 3. Create Portal SSO application
invoke authentik.shared.create-proxy-app \
  --name="Portal" \
  --slug="portal" \
  --external-host="https://home${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}" \
  --internal-host="platform-portal${ENV_SUFFIX}" \
  --port=8080
```

### Access Control

| User State | Result |
|-----------|--------|
| Not logged in | Redirect to `sso${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}` login |
| Logged in, not in `admins` | 403 Forbidden |
| Logged in, in `admins` | Access granted |

### Logout

Homer 页面右上角有 "Logout" 链接，指向 Authentik 的 end-session endpoint：
`https://sso${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}/application/o/portal/end-session/`

### Forward Auth Labels

The `compose.yaml` includes Traefik middleware labels for forward auth:

```yaml
labels:
  - "traefik.http.middlewares.portal-auth${ENV_DOMAIN_SUFFIX}.forwardauth.address=http://platform-authentik-server${ENV_SUFFIX}:9000/outpost.goauthentik.io/auth/traefik"
  - "traefik.http.middlewares.portal-auth${ENV_DOMAIN_SUFFIX}.forwardauth.trustForwardHeader=true"
  - "traefik.http.middlewares.portal-auth${ENV_DOMAIN_SUFFIX}.forwardauth.authResponseHeaders=X-authentik-username,X-authentik-groups,X-authentik-email,X-authentik-name,X-authentik-uid"
  - "traefik.http.routers.portal${ENV_DOMAIN_SUFFIX}.middlewares=portal-auth${ENV_DOMAIN_SUFFIX}@docker"
```

## Domain

`home${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}` - Portal homepage (SSO protected)

## Data Path

`${DATA_PATH}/config.yml` - Rendered Homer configuration

`config.yml` is mounted read-only to avoid accidental overwrites. If you need custom assets (logos/css), mount a writable `${DATA_PATH}/assets` to `/www/assets`.

## Environment Variables

`INTERNAL_DOMAIN` and `ENV_DOMAIN_SUFFIX` are injected into the Dokploy compose environment during `pre_compose` so the Traefik labels resolve. `INIT_ASSETS=0` is set to prevent Homer from overwriting the custom config.

## Updating Links

Edit `config.yml.tmpl` and re-run `invoke portal.sync --force` to regenerate the config.

## Applications Group

The `Applications` group is not hand-written. `deploy.py::_render_config` fills the
`# {{APPLICATION_ITEMS}}` placeholder line from the service registry
(`common/observability/portal_apps.py`):

- One link for each key of `common.core.constants.APP_SOURCES`. The link is the web-root
  public route of the application Deployer. `public_route_host` builds the host, so the
  staging portal shows staging hosts and the production portal shows production hosts.
- One dashboard link for an application only when `<layer>/observability/dashboard.json`
  exists. It opens the SigNoz dashboard list, filtered by the title of that file. SigNoz is
  `env_shared`, so both portals use the `signoz` host.
- One Canary link in `Platform Services` for each row of the App table (`harness/apps.yaml`)
  that has a `release_line`. `deploy.py::_render_config` fills the `# {{CANARY_ITEMS}}`
  placeholder line. The host is the one of the public route of the row's Deployer, the host
  that its public-route probe reads. A new Canary row needs no edit of the template.
- A missing registry fact makes `_render_config` return none. The deploy then stops before
  it uploads a partial file.

The hash of the portal reads the files that shape this group (`docs/ssot/deploy-dependencies.yaml`,
key `platform/portal`). A change to one of them recreates only the portal container on the next
promotion.

## Related

- [SSOT: Platform SSO](../../docs/ssot/platform.sso.md)
- [Authentik shared tasks](../10.authentik/shared_tasks.py)
