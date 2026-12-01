# Platform Module

> **Purpose**: Stateful applications and shared infrastructure using vault-init pattern.

## Architecture

Platform services use **vault-init pattern**:
- Secrets stored in Vault (`secret/platform/<env>/{service}`)
- Fetched at container runtime via vault-agent sidecar
- No secrets in Dokploy env vars or disk

## Structure

| Range | Category | Services |
|-------|----------|----------|
| `01-09` | **Databases** | `01.postgres`, `02.redis`, `03.clickhouse`, `03.s3` |
| `10-19` | **Auth, Observability & Alerting** | `10.authentik`, `11.signoz`, `12.alerting` |
| `20-29` | **Portal & Applications** | `21.portal`, `23.prefect`, `24.openpanel`, `25.free` |
| `30-39` | **Canary & Verification** | `30.todo` |

## Service Directory

```
platform/{nn}.{service}/
├── compose.yaml       # Docker Compose with vault-agent sidecar
├── deploy.py          # XxxDeployer + tasks
├── shared_tasks.py    # status() check
├── vault-agent.hcl    # Vault agent config
├── vault-policy.hcl   # Vault policy for service
├── secrets.ctmpl      # Template for secrets file
└── README.md          # Service docs
```

## Service Index

- [Postgres](./01.postgres/README.md) - Database for Authentik, Prefect
- [Redis](./02.redis/README.md) - Cache for Authentik; Messaging for Prefect (DB 1)
- [ClickHouse](./03.clickhouse/README.md) - SigNoz storage
- [S3 Object Storage](./03.s3/README.md) - S3-compatible object storage
- [Authentik](./10.authentik/README.md) - SSO provider
- [SigNoz](./11.signoz/README.md) - Observability platform
- [Alerting Bridge](./12.alerting/README.md) - SigNoz to Feishu alert delivery
- [Portal](./21.portal/README.md) - Internal dashboard
- [Prefect](./23.prefect/README.md) - Workflow orchestration (Prefect)
- [OpenPanel](./24.openpanel/README.md) - Product analytics (shared Postgres/Redis; dedicated `op-ch` ClickHouse 25.10)
- [Free Gateway](./25.free/README.md) - Gateway service for free.zitian.party
- [Canary Todo](./30.todo/README.md) - Canary infrastructure validation service (todo.zitian.party)

## Prerequisites

1. **Vault ready**: `DEPLOY_ENV=production invoke vault.status` should return healthy
2. **Enable KV engine**: `vault secrets enable -path=secret kv-v2` (one-time)
3. **Setup AppRole**: `export VAULT_ROOT_TOKEN=<token> && DEPLOY_ENV=<env> invoke vault.setup-approle`

## Environments

- `DEPLOY_ENV` selects the target environment. It has no default: with neither `DEPLOY_ENV` nor `INFRA_ENVIRONMENT` set, a task stops with `EnvironmentNotSetError`. Write `DEPLOY_ENV=production` to choose production
- `ENV_DOMAIN_SUFFIX` is derived from `DEPLOY_ENV` (`""` for production, `-<env>` for non-prod)
- `ENV_SUFFIX` is optional and must be explicitly set when you need container/data isolation
- Data paths use `${DATA_PATH}` (recommended) or `{data_path}${ENV_SUFFIX}` if set
- Public domains use `<subdomain>${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}`
- Dokploy project must have an Environment named the same as `DEPLOY_ENV`

Example:
```bash
python -m tools.deploy_v2 --service platform/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party
```

## Quick Start

```bash
# Deploy through the deploy_v2 front door (dependency order)
# 1. Database tier
python -m tools.deploy_v2 --service platform/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/redis --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/clickhouse --type prod --iac-ref vX.Y.Z --domain zitian.party --code-reviewed

# 2. Auth & Observability tier
python -m tools.deploy_v2 --service platform/authentik --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/signoz --type prod --iac-ref vX.Y.Z --domain zitian.party --code-reviewed
python -m tools.deploy_v2 --service platform/alerting --type staging --iac-ref vX.Y.Z --domain zitian.party

# 3. Application tier
python -m tools.deploy_v2 --service platform/portal --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service platform/prefect --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed

# Check status (requires explicit DEPLOY_ENV or INFRA_ENVIRONMENT)
DEPLOY_ENV=staging invoke postgres.status
DEPLOY_ENV=staging invoke redis.status
DEPLOY_ENV=production invoke clickhouse.status
DEPLOY_ENV=staging invoke authentik.status
DEPLOY_ENV=production invoke signoz.status
DEPLOY_ENV=staging invoke alerting.status
DEPLOY_ENV=staging invoke portal.status
DEPLOY_ENV=production invoke prefect.status
```

## Deployment Order

Services must be deployed in order due to dependencies:

```
postgres ─┐
          ├──► authentik ──► portal
redis ────┘

clickhouse ──► signoz ──► alerting
```

| Service | Dependencies | Notes |
|---------|--------------|-------|
| postgres | vault | Database for authentik, prefect |
| redis | vault | Cache for authentik |
| clickhouse | - | Storage for signoz |
| authentik | postgres, redis | SSO provider |
| signoz | clickhouse | Observability platform |
| alerting | signoz, vault | Internal Feishu notification bridge |
| portal | authentik | Protected by SSO |
| prefect | postgres, authentik | Workflow orchestration, protected by SSO |
| openpanel | postgres, redis | Product analytics; runs its own `op-ch` ClickHouse (SigNoz pins the shared one to 25.5) |

## Adding New Service

Follow [`docs/onboarding/07.new-service-sop.md`](../docs/onboarding/07.new-service-sop.md) and scaffold the service via `tools.scaffold` (moved out of `infra2-sdk`):

```bash
uv run python -m tools.scaffold \
  <service> \
  --project platform \
  --port 8000 \
  --template fastapi \
  --db postgres \
  --profile infra2 \
  --out-dir .
```

Each platform service declares its metadata and facets on its `Deployer` subclass in `platform/{nn}.{service}/deploy.py` (collected via AST by `common.core.registry.service_attrs()`):

```python
from common.core.facets import ProbeFacet, SecretsFacet
from common.deploy.deployer import Deployer, make_tasks

class NewDeployer(Deployer):
    service = "new"
    compose_path = "platform/30.new/compose.yaml"
    data_path = "/data/platform/new"  # env suffix appended automatically outside prod
    subdomain = "new"  # or None for Traefik-labeled SSO routes
    service_port = 8000
    secrets = (
        SecretsFacet(
            vault_agent_container="platform-new-vault-agent${ENV_SUFFIX}",
            app_containers=("platform-new${ENV_SUFFIX}",),
        ),
    )
    probes = (
        ProbeFacet(name="http", kind="http", target="http://127.0.0.1:8000/livez"),
    )

_tasks = make_tasks(NewDeployer)
status = _tasks["status"]
pre_compose = _tasks["pre_compose"]
composing = _tasks["composing"]
post_compose = _tasks["post_compose"]
setup = _tasks["setup"]
sync = _tasks["sync"]
```

Deploy through `tools.deploy_v2`:
`python -m tools.deploy_v2 --service platform/new --type staging --iac-ref vX.Y.Z --domain zitian.party`

## SSO Protection

Services can be protected by Authentik SSO using Traefik forward auth:

1. Set `subdomain = None` in deploy.py to disable Dokploy auto-domain
2. Add forwardauth middleware labels in compose.yaml:
   ```yaml
   labels:
     - "traefik.http.middlewares.{service}-auth${ENV_DOMAIN_SUFFIX}.forwardauth.address=http://platform-authentik-server${ENV_SUFFIX}:9000/outpost.goauthentik.io/auth/traefik"
     - "traefik.http.middlewares.{service}-auth${ENV_DOMAIN_SUFFIX}.forwardauth.trustForwardHeader=true"
     - "traefik.http.middlewares.{service}-auth${ENV_DOMAIN_SUFFIX}.forwardauth.authResponseHeaders=X-authentik-username,X-authentik-groups,X-authentik-email,X-authentik-name,X-authentik-uid"
     - "traefik.http.routers.{service}${ENV_DOMAIN_SUFFIX}.middlewares={service}-auth${ENV_DOMAIN_SUFFIX}@docker"
   ```
3. Configure access control: `invoke authentik.shared.create-proxy-app --name={service} --slug={service} --external-host=https://{service}${ENV_DOMAIN_SUFFIX}.{domain} --internal-host=platform-{service}${ENV_SUFFIX} --allowed-groups=admins`

See [docs/ssot/platform.sso.md](../docs/ssot/platform.sso.md) for details.

## References

- **文档索引**: [docs/README.md](../docs/README.md)
- **Project Portfolio**: [docs/project/README.md](../docs/project/README.md)
- **AI 行为准则**: [AGENTS.md](../AGENTS.md)
- **SSOT**: [docs/ssot/platform.automation.md](../docs/ssot/platform.automation.md)
- **Vault SSOT**: [docs/ssot/db.vault-integration.md](../docs/ssot/db.vault-integration.md)
- **common**: [common/README.md](../common/README.md)
- **Tools**: [tools/README.md](../tools/README.md)
