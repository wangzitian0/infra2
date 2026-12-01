# Authentik (Platform SSO)

> **Category**: Auth & Gateway (10-19)

Identity Provider for Single Sign-On across platform services using vault-init pattern.

## Dependencies

- `01.postgres` must be deployed and healthy
- `02.redis` must be deployed and healthy
- Vault must have KV secrets engine enabled

## Files

| File | Purpose |
|------|---------|
| `compose.yaml` | x-infra2 source (server + worker + token-init with its inline script); the compiler adds the vault-agent sidecar (#1822 step B) |
| `deploy.py` | AuthentikDeployer with custom pre-compose |
| `env.manifest.json` | Secret keys; the vault-agent template renders from it |
| `shared_tasks.py` | Health check status() and `create-root-token` |
| `vault-policy.hcl` | Read-only policy for all required secrets |

The compiled text has no `vault-agent.hcl` or `secrets.ctmpl` file in git. Read it with
`python -m tools.compose_compile print platform/10.authentik/compose.yaml`.

## Architecture

```
┌─────────────────┐
│ vault-agent     │ ──fetch──> Vault (3 paths)
│ (sidecar)       │            ├─ secret/platform/<env>/postgres (root_password)
└────────┬────────┘            ├─ secret/platform/<env>/redis (password)
         │ render              └─ secret/platform/<env>/authentik (secret_key)
         ▼
    /secrets/.env ─source─> server + worker containers
    (tmpfs)
```

## Deployment

```bash
# Ensure dependencies are ready
invoke postgres.status
invoke redis.status

# Deploy through deploy_v2
python -m tools.deploy_v2 --service platform/authentik --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/authentik --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed

# Repair/debug only
invoke authentik.pre-compose
invoke authentik.composing
invoke authentik.post-compose
```

**pre-compose** will:
1. Check postgres/redis secrets exist in Vault
2. Create data directories (`${DATA_PATH}/{media,certs}`)
3. Create `authentik` database in postgres
4. Generate and store `AUTHENTIK_SECRET_KEY` in Vault

## Vault Integration

**Secret paths**:
- `secret/platform/<env>/postgres` (reads `root_password`)
- `secret/platform/<env>/redis` (reads `password`)
- `secret/platform/<env>/authentik` (reads `secret_key`)

**Policy** (`platform-authentik-app`):
```hcl
path "secret/data/platform/{{env}}/postgres" {
  capabilities = ["read"]
}
path "secret/data/platform/{{env}}/redis" {
  capabilities = ["read"]
}
path "secret/data/platform/{{env}}/authentik" {
  capabilities = ["read", "list"]
}
```

## Domain

**URL**: `https://sso${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}`

Configured via Dokploy domain settings in `deploy.py` (compose.yaml only enables Traefik).

## Data Path

`${DATA_PATH}` (uid=1000, gid=1000, chmod=755; staging uses `/data/platform/authentik-staging`)
- `media/` - User uploads and generated assets
- `certs/` - Custom certificates
- `custom-templates/` - Template overrides

## Containers

- **vault-agent**: Fetches secrets, renders to `/secrets/.env`
- **server**: Web UI and API (`platform-authentik-server${ENV_SUFFIX}`)
  - Port: 9000
  - Health: `ak healthcheck`
- **worker**: Background tasks (`platform-authentik-worker${ENV_SUFFIX}`)
  - No exposed ports
  - Health: `ak healthcheck`
- **token-init**: One-time root token creation (`platform-authentik-token-init${ENV_SUFFIX}`)
  - Runs its inline `command` script via `/bin/sh` (no checkout mount, #1822) and waits for `platform-authentik-server` `/-/health/live/`
  - Stores `root_token` in Vault when `VAULT_INIT_TOKEN` is provided

## Initial Setup

1. Visit `https://sso${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}/if/flow/initial-setup/`
2. Create admin user
3. Configure applications and flows

## Used By

- All platform services requiring authentication
