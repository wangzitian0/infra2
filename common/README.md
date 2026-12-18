# Infra2 Internal Libraries (`common/`)

> **Purpose**: Internal domain packages, deployment backends, and platform clients used by deploy scripts, CLI tools, and background workers.
> Stable cross-repository contracts live in [`infra2-sdk`](https://github.com/wangzitian0/infra2-sdk); the `uv.lock` wheel is the release pin (`common/tests/test_sdk_contract_adoption.py`).

## Domain Packages (SSOT)

Each domain package is self-contained with its own local `README.md` (locked by `common/tests/test_docs_lint.py`):

| Domain Package | Role | Local Docs | Key Capabilities |
|----------------|------|------------|------------------|
| [`core/`](./core/README.md) | Domain entities & environment | [core/README.md](./core/README.md) | `ServiceMeta` registry (`service_attrs`), `DeploymentEnvironment`, `with_env_suffix`, estate constants |
| [`security/`](./security/README.md) | Secret supply & Vault lifecycle | [security/README.md](./security/README.md) | `VaultSecrets`, `apply_secret_supply`, token generation, orphan key pruning |
| [`backup/`](./backup/README.md) | Disaster recovery & rehearsal | [backup/README.md](./backup/README.md) | `load_backup_inventory`, manifest verification, `RehearsalSpecification` sandboxed drills |
| [`observability/`](./observability/README.md) | Probes, triage & watchdogs | [observability/README.md](./observability/README.md) | `ProbeSpec`/`run_probes`, `analyze_container_logs`, watchdog issue trail, resident watchers |
| [`deploy/`](./deploy/README.md) | Deployment engine & promotion | [deploy/README.md](./deploy/README.md) | `Deployer`, `execute_fixed_rollout()`, `execute_preview_up()`/`execute_preview_down()`, pre-deploy `schema_gate` |
| [`alerting/`](./alerting/README.md) | SigNoz alerting & Feishu delivery | [alerting/README.md](./alerting/README.md) | `PagerMessage`, `build_feishu_card_payload`, `build_signoz_log_alert_rule_payload`, webhook/app delivery |
| [`gate/`](./gate/README.md) | PR merge gate & lock audit | [gate/README.md](./gate/README.md) | PR merge-gate evaluator (`tools.pr_merge_gate`), `production_contract.py`, review-set direction proofs |
| [`delivery/`](./delivery/README.md) | Run data of each delivery stage | [delivery/README.md](./delivery/README.md) | `harvest()`, `publish()`, the ledger entry of each run attempt (branch `delivery-ledger`) |

## Standalone Modules

| Module | Purpose | Key Exports |
|--------|---------|-------------|
| [`deploy/dokploy_client.py`](./deploy/dokploy_client.py) | Dokploy REST API wrapper | `DokployClient`, `get_dokploy()` |
| [`observability_dashboards.py`](./observability_dashboards.py) | SigNoz alert rules & dashboards loader (`apply-observability.yml`) | `load_alert_definitions()`, `render_alert_payloads()`, `require_rule_channel()` |
| [`signoz_alert_rule_probe.py`](./signoz_alert_rule_probe.py) | Disabled SigNoz alert-rule canary (`tools/signoz_alert_rule_probe.py`; flat module because it imports `observability_dashboards.py`) | `main()` |
| [`console.py`](./console.py) | Pure-leaf Rich CLI formatting (`common/tests/test_import_boundaries.py`) | `header()`, `success()`, `error()`, `prompt_action()` |
| [`common.py`](./common.py) | Operator SSH health check helper | `check_service()` |
| [`ci_plugins/pytest_shard.py`](./ci_plugins/pytest_shard.py) | Pytest plugin for the unit-test shards of `infra-ci.yml`; not a domain package, so it has no README | `parse_shard()`, `load_weights()`, `assign()` |

## Layer & Import Boundaries

- **Rank-ordered AST import guard** (`common/tests/test_import_boundaries.py`, [`docs/ssot/core.harness.md` §5.3](../docs/ssot/core.harness.md#53-code-layers)): domain packages `common.<domain>` and leaf `common.console` (rank 0, zero internal repo imports) -> flat `common/*.py` (rank 1) -> `tools` (rank 2) -> `platform`/`bootstrap` (rank 3) -> `common/tests` (rank 4).
- **SDK-free security bootstrap** (`common/tests/test_sdk_free_import_surface.py`): `common.security` imports zero `infra2_sdk` modules at import time so lightweight workflow jobs without the SDK wheel can load the secrets registry.
