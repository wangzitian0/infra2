# 变量与密钥管理 SSOT

> **Scope**: where each variable and secret lives, and who writes it. Proofs: `docs/ssot/MANIFEST.yaml`, key `bootstrap.vars_and_secrets`.

## 1. SSOT 来源（按凭证类型区分）

- Static secrets: the 1Password vault `Infra2` is the authority (`AGENTS.md`, section `Security and hard boundaries`). Vault KV holds the runtime copy. vault-agent renders it into `tmpfs`.
- Keep no real variable value or secret on a local disk or in Git. Read and write the remote stores.
- Read and write tool: `tools/env_tool.py`. Its docstring lists the types `bootstrap`, `root_vars` and `app_vars`.
- Vault path and 1Password item names: `common.security.backends.vault_path` and `common.security.backends.op_item`. Python API: [`common/security/README.md`](../../common/security/README.md).

### 1.4 凭证同步方向（1Password ↔ Vault）——由 manifest 的 source 决定

- Each variable declares its source class in a manifest (field `source` of `common.security.manifest_model.EnvironmentField`).
- Vault has one writer: the deploy-time supply, `common.security.supply.apply_secret_supply`. Nobody types a value into Vault.
- To add a value, declare its source in the manifest. Put a `human` value in 1Password; the supply copies it into Vault. The supply generates a missing `runtime` value.
- Do not write a 1Password-to-Vault sync in a `deploy.py`.
- A hand write into Vault is break-glass only (`tools/env_tool.py` with `--break-glass`). The scheduled reconcile reports it.
- Scheduled reconcile: `tools/secrets_reconcile.py`. The job `secrets-reconcile` in `.github/workflows/ops-checks.yml` runs it and holds its cron.
- Keys that a Vault path can hold: `common.security.registry.Service` (`store_only_keys`). Remove orphan keys with `python -m common.security.secrets_prune --help`, not with `env.set`.

### 1.5 Templates and App releases

- `common/security/secrets_render.py` (`--write`) generates each `secrets.ctmpl` and `vault-policy.hcl` from the stack `env.manifest.json`. `common/tests/test_secrets_render.py` compares the files.
- At deploy time, the receiver renders the App Vault template from the deployed App release (`common.deploy.app_contract.APP_UPSTREAM_MANIFESTS`).
- `tools/app_manifest_sync.py` (`--check`, `--write`) generates the `env.manifest.json` and `env.binding.json` of each App stack. Behavior: `common/deploy/app_manifest_sync.py`. Do not edit these files by hand.
- A contract version 3 App manifest states application facts only (`infra2_sdk.config.EnvironmentManifest`). `env.binding.json` states the supply facts of infra2 (`common/security/manifest_model.py`).
- An App release needs a new compose variable or Vault policy path: add it to the stack `compose.yaml`, run `uv run python tools/app_manifest_sync.py --write`, then cut an infra2 release.
- For another stack, edit its `env.manifest.json`, then run `uv run python -m common.security.secrets_render --write`.
- Add the binding entry of a new variable in `env.binding.json` before or when advancing the App tag. `--check` and `--write` preserve declared lead-ahead entries that no manifest at the pinned release declares yet.

## 2. 1Password Vault 结构

- The 1Password vault is named by its id, `OP_VAULT_ID` in `common/security/backends.py`; the owner may rename the vault, the id does not change. A shell command in a README uses `$OP_VAULT_ID`: `export OP_VAULT_ID=$(python3 -c 'from common.security.backends import OP_VAULT_ID; print(OP_VAULT_ID)')`. Then run `invoke local.bootstrap`. It checks `init/env_vars`, and prints the command that makes the item if it is missing.
- Code names these items: `init/env_vars` (`common/core/local_init.py`), `bootstrap/cloudflare` (`bootstrap/02.dns_and_cert/tasks.py`), the Connect files (`bootstrap/04.1password/tasks.py`), `bootstrap/vault/Root Token` and `bootstrap/vault/Unseal Keys` (`bootstrap/05.vault/tasks.py`), and the service items (`common.security.backends.op_item`).
- No code names these items:

| Item | Use | Written by |
|------|-----|------------|
| `Service Account Auth Token: Infra2` | Token of the `op` CLI service account for CI and the IaC Runner | A person |
| `bootstrap/dokploy/admin` | Dokploy Web UI password | A person |

- Prove a Vault token with an HTTP API token lookup, not with a Web UI login. A token that writes KV needs a policy for that path.
- Pairing of the Connect token and the Connect credentials file: [`bootstrap/04.1password/README.md`](../../bootstrap/04.1password/README.md).
