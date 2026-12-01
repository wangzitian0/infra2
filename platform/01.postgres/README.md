# Platform PostgreSQL

> **Category**: Databases (01-09)

Shared PostgreSQL database for all platform applications using vault-init pattern.

## Files

| File | Purpose |
|------|---------|
| `compose.yaml` | x-infra2 source; the compiler adds the vault-agent sidecar (#1822 step B) |
| `deploy.py` | PostgresDeployer with vault-init |
| `env.manifest.json` | Secret keys; the vault-agent template renders from it |
| `shared_tasks.py` | Health check + admin helpers |
| `vault-policy.hcl` | Read-only policy for postgres secrets |

The compiled text has no `vault-agent.hcl` or `secrets.ctmpl` file in git. Read it with
`python -m tools.compose_compile print platform/01.postgres/compose.yaml`.

## Architecture

```
┌─────────────────┐
│ vault-agent     │ ──fetch──> Vault (secret/platform/<env>/postgres)
│ (sidecar)       │            └─ root_password
└────────┬────────┘
         │ render
         ▼
    /secrets/.env ─source─> postgres container
    (tmpfs)
```

## Deployment

```bash
# Deploy through deploy_v2
python -m tools.deploy_v2 --service platform/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/postgres --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed

# Repair/debug only
invoke postgres.pre-compose  # Creates dirs, checks Vault secret
invoke postgres.composing    # Deploys via Dokploy API
invoke postgres.post-compose # Verifies health
```

## Vault Integration

**Secret path**: `secret/platform/<env>/postgres`

**Required keys**:
- `root_password` - PostgreSQL root password

**Policy** (`platform-postgres-app`):
```hcl
path "secret/data/platform/{{env}}/postgres" {
  capabilities = ["read", "list"]
}
```

## Shared Tasks

```bash
invoke postgres.status  # Check if ready
invoke postgres.shared.create-database --name=<db>
invoke postgres.shared.create-user --username=<user> --database=<db> --password=<pass>
```

## Data Path

`${DATA_PATH}` - PostgreSQL data directory (uid=70, chmod=700, staging uses `/data/platform/postgres-staging`)

## Container

- **Name**: `platform-postgres${ENV_SUFFIX}`
- **Image**: `postgres:16-alpine`
- **Port**: 5432 (internal only)
- **Health check**: `pg_isready -U postgres`

## Used By

- `10.authentik` - Requires database `authentik`
