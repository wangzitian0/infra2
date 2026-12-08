# TrueAlpha Runtime and Environment Isolation SSOT

> **SSOT Key**: `core.truealpha_runtime`
> **Core definition**: TrueAlpha real-source capture is an environment-isolated, digest-pinned Dagster workload whose only recurring-run authority is the Dagster daemon.

## 1. Source of Truth

| Concern | Owner |
|---|---|
| Service topology, network boundary, memory ceiling (`mem_limit`) | `truealpha/truealpha/20.data_engine/compose.yaml` |
| Deployment inputs, CPU weight (`TIER_CPU_SHARES`), S3 loopback ports (`_MINIO_S3_PORTS`), runtime verification | `truealpha/truealpha/20.data_engine/deploy.py` |
| Required Vault fields, boot validation, proof commands | `truealpha/truealpha/20.data_engine/README.md` |
| PostgreSQL environment endpoint | `truealpha/truealpha/01.postgres/deploy.py` |
| Scheduled universes and cadence of each environment | `truealpha` repository, `environment_contract.v1.json` |
| Application capture contracts and assets | `wangzitian0/truealpha` data-engine image |

## 2. Environment Contract

- Staging and Production use different Postgres instances, raw buckets/credentials, Vault paths, Dagster metadata rows, API ledgers, data directories, and loopback ports.
- A Staging scope cannot run under `ENVIRONMENT=production`.
- Host scripts are diagnostics and cannot satisfy scheduled-run evidence.
- `deploy.py` hashes the deploy inputs into `CONFIGURATION_SHA256`. The capture run freezes these values before making source calls.
- A recorded Dokploy config hash alone is not deploy evidence.
- Local SQLite storage is prohibited for deployed runs. Dagster runtime tables stay in the Postgres `dagster` schema, never in `public`.
- The data directory contains only compute logs and IO artifacts. Raw bytes remain in the immutable S3 bucket; normalized evidence and orchestration metadata remain in Postgres. The VPS/archive copy protects against operator mistakes, not as a substitute for those systems of record.
- OpenD and Postgres stay unreachable on non-loopback host interfaces.

## 7. Telemetry & Ops Surface Split (L0–L4)

- **L0–L2 (`infra2`):** Delivery/Watchdog (`StageRecord`, CI gates, availability ledger) and SigNoz OTel metrics/logs (`OTEL_SERVICE_NAME` runtime override preserved) stay in `infra2` (see [ops.observability.md](./ops.observability.md)).
- **L3 (`truealpha` Admin & Ops):** Runtime operations (`/admin`), DataHub facts (`/admin/datahub`), and read-only contract/applicability settings (`/admin/settings`) read Postgres `ops.*` views (`ops.nightly_verdicts`, `ops.output_invariant_results`, `ops.pipeline_trigger_requests`, `ops.head_rollback_requests`) and `app_ops_reader`, governed independently from `mart_readonly` research queries and non-superuser `data_engine_runtime` worker execution. Every Dagster lane schedule resolves its `DefaultScheduleStatus` from `environment_contract.v1.json` (`live_vendor_calls=false` in preview keeps all schedules `STOPPED`).
- **L4 (`truealpha` Research & MCP):** Dual-tier MCP bearer auth separates full admin/trigger access (`MCP_BEARER_TOKEN`) from optional read-only mart access (optional readonly MCP token resolving to `PrincipalKind.MEMBER`).
