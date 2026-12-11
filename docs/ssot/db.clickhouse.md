# ClickHouse SSOT

> **SSOT Key**: `db.clickhouse`
> **核心定义**: ClickHouse (SigNoz Storage).

## 1. 真理来源 (The Source)

- Instance (ClickHouse and ZooKeeper): `platform/03.clickhouse/compose.yaml`.
- Deployer (`ClickHouseDeployer`, `env_shared`): `platform/03.clickhouse/deploy.py`. Deploy: `python -m tools.deploy_v2 --help`.
- Server config and memory caps: `platform/03.clickhouse/config.xml`.
- Write-path status: `DEPLOY_ENV=production invoke clickhouse.status`.
- OpenPanel runs a separate ClickHouse: `platform/24.openpanel/compose.yaml`. This file does not cover it.
- Proofs: `docs/ssot/MANIFEST.yaml`, key `db.clickhouse`.
