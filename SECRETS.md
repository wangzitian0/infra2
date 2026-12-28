# Secrets — infra2's role

infra2 owns only the deployed secret layer: Vault KV v2, rendered into containers by the vault-agent sidecar. It does **not** own:

- local developer secrets — those live in 1Password, injected by `with-env` from `cornerstone`;
- the app's variable schema or defaults — the app owns them and fails at boot when a required deployed secret is missing.

The cross-repo secret contract is `common.security.backends`, `infra2_sdk.config` (`EnvironmentManifest`), and
[`docs/ssot/bootstrap.vars_and_secrets.md`](docs/ssot/bootstrap.vars_and_secrets.md).
