# IaC Runner SSOT

> **Scope**: the IaC Runner process in `bootstrap/06.iac_runner/`. It takes signed `/deploy` requests and runs `invoke <service>.sync` at an exact commit. Proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.iac_runner`.

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Triggers, staging tag, production promotion, exact-release rollback | [ops.pipeline.md](./ops.pipeline.md); skills `release-train` and `deploy-evidence` |
| Live train and version state | `python -m tools.harness status --fetch --online` |
| Caller: sign, send, poll `/deploy/status` | `tools/deploy_v2.py --help`; `common/deploy/iac_runner_client.py` |
| Routes, HMAC and nonce check, production OIDC check, deploy records, `/health` fields | `bootstrap/06.iac_runner/webhook_server.py` |
| Checkout, ref venv, child-process env, AppRole login of a sync | `bootstrap/06.iac_runner/sync_runner.py` |
| Fan-out from changed files to services | `common/deploy/reconcile_iac_inputs.py`; [deploy-dependencies.yaml](./deploy-dependencies.yaml) |
| Config hash: deploy or no-op | `common/deploy/config_hash.py` |
| One runner instance per environment (`ENV_SUFFIX`) | `bootstrap/06.iac_runner/deploy.py`; `scripts/deploy_iac_runner_bootstrap.sh` |
| Runner self-update (Wave 0) | `.github/workflows/reconcile-iac-inputs.yml`; `scripts/deploy_iac_runner_bootstrap.sh` |
| Manual runner rebuild, a production path (Root section `Production reservation`) | `bootstrap` job of `.github/workflows/deploy.yml` |
| Runner variables and their source classes | `bootstrap/06.iac_runner/env.manifest.json`; `common.security.registry.SERVICES` |
| Vault policy | `bootstrap/06.iac_runner/vault-policy.hcl`; `common/tests/test_vault_policy_capabilities.py` |
| Setup, health checks, known faults | [`bootstrap/06.iac_runner/README.md`](../../bootstrap/06.iac_runner/README.md) |
| AppRole provision and re-provision | [db.vault-integration.md](./db.vault-integration.md) |
| Alerts | [ops.observability.md](./ops.observability.md) |

## 6. 配置管理

### 6.4 Vault AppRole 架构契约与反环不变量（Implemented, #369）

The runner has one bounded AppRole. The vault-agent sidecar and `resolve_vault_token` in `bootstrap/06.iac_runner/sync_runner.py` log in with it, each on its own.

P0 anti-cycle invariants:

1. The runner does not deploy or rotate itself, Vault or 1Password (`_BOOTSTRAP_TASKS` in `bootstrap/06.iac_runner/sync_runner.py`). Wave 0 and `scripts/deploy_iac_runner_bootstrap.sh` rebuild the runner out of band. Vault and 1Password stay manual.
2. No `.sync` task rotates the `role_id` or `secret_id` of the runner.
3. An operator makes the runner AppRole credentials with the Vault root token (`invoke vault.setup-approle`). They go into the Dokploy compose env only, never into 1Password.
4. A deploy in the runner uses the bounded AppRole token, never the Vault root token. Exception: `scripts/deploy_iac_runner_bootstrap.sh` reads the root token through `op` to sync `bootstrap-${target_env}-iac_runner` from `bootstrap/06.iac_runner/vault-policy.hcl` (for both `staging` and `production`) and to issue AppRole credentials for a staging runner that has none.
5. The deploy token has no `delete` capability. It cannot change bootstrap root credentials.

#### Policy sync on bootstrap / promotion (`bootstrap-${target_env}-iac_runner`)

When bootstrap runs in Wave 0 of `.github/workflows/reconcile-iac-inputs.yml` or in the `bootstrap` job of `.github/workflows/deploy.yml`:

1. `scripts/ci/bootstrap_remote.sh` base64-encodes `bootstrap/06.iac_runner/vault-policy.hcl` into `IAC_RUNNER_VAULT_POLICY_B64` before streaming `scripts/deploy_iac_runner_bootstrap.sh` over `ssh bash -s` (because the script runs before the remote `$INFRA2_DEPLOY_SHA` checkout).
2. `scripts/deploy_iac_runner_bootstrap.sh` decodes `IAC_RUNNER_VAULT_POLICY_B64`, substitutes `{{env}}` with `target_env` (`staging` or `production`), and runs `vault policy write` plus `vault write auth/approle/role/bootstrap-${target_env}-iac_runner` idempotently.
3. On promotion to `production`, `bootstrap-production-iac_runner` updates in place without rotating existing `VAULT_ROLE_ID` / `VAULT_SECRET_ID` in Dokploy compose env, so `iac-runner` picks up newly added secret-path grants automatically without manual `vault.setup-approle`.

### 6.5 Signing secret: one value, two names

- Callers sign with the GitHub Actions secret `IAC_WEBHOOK_SECRET`. The runner checks with `WEBHOOK_SECRET`, which vault-agent renders from Vault.
- No tool copies the value between them. If they differ, each signed `/deploy` gets HTTP 401 and the release train stops. Vault holds the reference value: set `IAC_WEBHOOK_SECRET` to it.
- To rotate, write one new value into the Vault path of each runner with `tools/env_tool.py` and `--break-glass`. Set `IAC_WEBHOOK_SECRET` to the same value. Restart `iac-runner-vault-agent${ENV_SUFFIX}`, then `iac-runner${ENV_SUFFIX}` (names from `bootstrap/06.iac_runner/compose.yaml`). A production secret write follows Root section `Production reservation`.

## 7. 部署与维护

### 7.1 Manual operations

No tool does these steps.

- First install, and recovery when SSH to the VPS fails: the README section Setup.
- `docker restart` does not apply a changed Dokploy compose env. If the runner keeps old AppRole credentials after `invoke vault.setup-approle`, rebuild it with the `bootstrap` job of `.github/workflows/deploy.yml`.
- Rotate `OP_SERVICE_ACCOUNT_TOKEN`:
  1. In 1Password, make a new read-only service account for the `Infra2` vault.
  2. Put its token in the runner item in 1Password (`common.security.backends.op_item`). The manifest source of the variable is `human`.
  3. Write the token into Vault with `tools/env_tool.py` and `--break-glass`.
  4. Restart `iac-runner-vault-agent${ENV_SUFFIX}`, then `iac-runner${ENV_SUFFIX}`.
  5. Check `docker exec iac-runner${ENV_SUFFIX} op whoami` and the `/health` check `op_service_account_token`.

### 7.3 常见问题排查

| Signal | Action |
|--------|--------|
| `GET /health` returns 404 | In Dokploy, check the domain, `serviceName` and source path of the app `bootstrap/iac_runner`. Then read the README known faults. |
| A `python:*` or `binary:*` check in `/health` is `false` | The image is older than `requirements.txt` or the `Dockerfile`. Rebuild the runner. |
| Dokploy log `Compose file not found` | Set `composePath` to the `compose_path` value in `bootstrap/06.iac_runner/deploy.py`. |
| vault-agent log `VAULT_ROLE_ID and VAULT_SECRET_ID are required` | Provision the AppRole again, then rebuild the runner (section 7.1). |
