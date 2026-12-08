# Vault 数据库接入 SSOT

> **SSOT Key**: `db.vault`
> **Scope**: how a service gets its database credentials and other secrets from Vault through an AppRole `vault-agent` sidecar. This file owns the AppRole provision procedure (SOP-002).

## 1. 真理来源 (The Source)

| Fact | Upstream |
|------|----------|
| Secret flow (1Password, Vault, `vault-agent`) and the manifest `source` classes | [`bootstrap.vars_and_secrets.md`](./bootstrap.vars_and_secrets.md) §1.4 |
| The one Vault writer at deploy time | `common/security/supply.py` |
| Generation of `secrets.ctmpl` and `vault-policy.hcl` | `common/security/secrets_render.py` |
| Sidecar config and health check of an `x-infra2` stack | `common/deploy/compose_rules.py` |
| CI check of each `vault-agent.hcl` and sidecar health check | `common/gate/ci_runner.py` (job `validate-vault-agent` in `.github/workflows/infra-ci.yml`) |
| AppRole role, policy name, token TTLs, secret id re-issue | `common/security/approle.py`, `bootstrap/05.vault/tasks.py` (`setup_approle`) |
| Deploy stop when AppRole credentials are missing | `common.deploy.steps.app_rollout.assert_approle_creds_present` |
| Read-only live audit and its derived inventory | `tools/vault_audit.py`, `common/security/vault_audit.py`, `common/security/vault_self_refresh_audit.py` |
| Audit schedule | `.github/workflows/ops-checks.yml` (job `vault-self-refresh-audit`) |
| Secret read and write | `invoke --help env.get`, `invoke --help env.set` (`tools/env_tool.py`) |
| Who changes Vault secrets and AppRoles | Workspace tier, section `Identity and credentials` |
| Proofs | `docs/ssot/MANIFEST.yaml`, key `db.vault` |

## 2. 设计约束 (Dos & Don'ts)

- An App service keeps no password or API key in its Dokploy env. Of its credentials, only the AppRole pair (`VAULT_ROLE_ID`, `VAULT_SECRET_ID`) goes there.
- Each path of an app policy names one environment (`secret/data/<project>/<env>/<service>`). Do not use a `+` wildcard across environments.
- App CI and app deploy workflows must not receive `VAULT_ROOT_TOKEN`.

## 3. 标准操作程序 (Playbooks)

<a id="sop-002"></a>

### SOP-002: 排查“Permission Denied”

The first provision and each re-provision use the same task. Other docs link here for this procedure. A run with `DEPLOY_ENV=production` is a production change (Root section `Production reservation`).

- **Trigger**: a service fails a Vault login or read, or `invoke vault-audit.self-refresh` reports a token failure. A rendered-file freshness failure alone is not a trigger.
- **Steps**:
    1. Make sure that no deploy or preview run is in progress. Such a run can write the earlier secret id back.
    2. Export `VAULT_ROOT_TOKEN`. When it is not set, the task prints the 1Password item that holds it.
    3. Run `DEPLOY_ENV=<env> invoke vault.setup-approle --project=<project> --service=<service>`. Options: `invoke --help vault.setup-approle`.
    4. Verify: `invoke vault-audit.self-refresh --env=<env> --service=<project>/<service>`.
