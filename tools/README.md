# Infra2 CLI Tools (`tools/`)

> **Scope**: Entry points only. Reusable domain logic belongs in [`common/`](../common/README.md) per [`docs/ssot/core.harness.md` §5.3](../docs/ssot/core.harness.md#53-code-layers) (example: `tools/deploy_guard_audit.py` -> `common/deploy/deploy_guard_audit.py`). Pass `--help` to any CLI script or invoke task for flags and usage.

Two entry-point classes exist:
1. **Invoke namespaces** — interactive CLI tasks loaded by `tools/loader.py` (`uv run invoke <namespace>.<task>`).
2. **Standalone scripts** — non-interactive entry points executed by CI gates, deploy pipelines, or scheduled workflows (`uv run python tools/<script>.py` or `python -m tools.<script>`).

## Single Resident Entry Point

`tools/infra_probe_runner.py` (`common.observability.infra_probe_runner`, container `platform-alerting-probes`) is the only long-running resident process shipped by this repository. New resident checks must be added as `ResidentWatcher` plugins in `common/observability/watchers/resident.py` (`docs/ssot/core.md` §5), and alert signals registered in [`docs/ssot/watchdog-signals.yaml`](../docs/ssot/watchdog-signals.yaml).

## Key Standalone Entry Points

| Script | Upstream Logic / Doc | Role |
|---|---|---|
| `tools/deploy_v2.py` | [`common/deploy/`](../common/deploy/README.md) | Unified service/app deploy front door (`--type` `staging`, `prod` or `preview`; `--down`) |
| `tools/reconcile_iac_inputs.py` | `common.deploy.reconcile_iac_inputs` | Release-train orchestrator (`reconcile-iac-inputs.yml`) |
| `tools/release_tag.py` | `common.deploy.release_tag` | D3 Staging release-tag batcher |
| `tools/openpanel_provision.py` | `common.observability.openpanel_provision` | Make the missing OpenPanel project and client of an App and store the secret in 1Password |
| `tools/harness.py` | [`harness/README.md`](../harness/README.md) | Read-only workspace inventory & release-train status (`check`, `status`, `prod-queue`) |
| `tools/pr_merge_gate.py` | [`docs/ssot/ops.merge-gate.md`](../docs/ssot/ops.merge-gate.md) | PR merge-gate evaluator (`--policy either --merge`) & production-lock verifier |
| `tools/ci_runner.py` | `common.gate.ci_runner` | Unified local/CI gate runner (`unit-tests`, preflight, compose checks) |
| `tools/compose_compile.py` | `common.deploy.compose_compile` | `x-infra2` compose compiler and equivalence/`compose config` validator |
| `tools/app_manifest_sync.py` | `common.deploy.app_manifest_sync` | Sync/check pinned App stack copies against `harness/repos.yaml` |
| `tools/host_backup.sh` | [SOP-006](../docs/ssot/ops.recovery.md#sop-006-on-host-scheduled-backup-runner-logical-dumps--tiered-retention) | On-host weekly backup runner covering declared `BackupFacet` targets |
| `tools/run_restore_rehearsal.py` | `common.backup.restore_rehearsal_cli` | Sandboxed `rclone crypt` backup restore rehearsal (`RESTORE_PROOF`) |
| `tools/out_of_band_watchdog.py` | `common.observability.out_of_band_watchdog` | Daily out-of-band GitHub audit (SOP-005B) |
| `tools/watchdog_issue_trail.py` | `common.observability.watchdog_issue_trail_cli` | Reconciles `ops-checks watchdog is red: <check>` issues |
| `tools/dokploy_config_drift.py` | `common.deploy.config_drift` | Read-only config-hash & promotion-marker drift audit |
| `tools/service_identity_audit.py` | `common.core.service_identity_audit` | Blocking cross-plane service identity & watchdog signal audit |
| `tools/doc_link_check.py` | `common.core.doc_link_check` | Relative Markdown link checker (`docs.yml`) |

## Invoke Namespaces

Run `uv run invoke --list` to inspect tasks, or `uv run invoke <namespace>.<task> --help` for arguments. Task output uses `common.console`.

| Namespace | Entry | Purpose |
|---|---|---|
| `env` | `tools/env_tool.py` | Remote-first 1Password (`root_vars`) / Vault env & secret operations |
| `dokploy` | `tools/dokploy_env.py` | Dokploy project/environment helpers |
| `local` | `common/core/local_init.py` | Local CLI readiness checks and bootstrap detection |
| `vault-audit` | `tools/vault_audit.py` | Read-only Vault app-token self-refresh audit (`SecretsFacet` inventory) |
| `service` | `common/deploy/app_retire.py` | App retirement tasks (`service.offboard`) |
| (root) `check-env` | `tools/loader.py` | Checks the required environment variables |

## References

- [文档索引](../docs/README.md) · [SSOT 索引](../docs/ssot/README.md) · [AI 行为准则](../AGENTS.md)
