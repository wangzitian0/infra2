# 数据库总览 SSOT

> **SSOT Key**: `db.overview`
> **Scope**: the shared platform databases and the rules for the database users of App services.

## 1. 真理来源 (The Source)

- Instances: [`db.platform_pg.md`](./db.platform_pg.md), [`db.redis.md`](./db.redis.md), [`db.clickhouse.md`](./db.clickhouse.md). Users of each instance: [`platform/README.md`](../../platform/README.md).
- Credential flow to the app: [`db.vault-integration.md`](./db.vault-integration.md).
- Database and user of a new App: the App row in `harness/apps.yaml` (`stores.postgres: shared | own`). For `shared`, the deploy provisions the database and role (`Deployer._ensure_shared_stores` in `common/deploy/deployer.py`, `ensure_shared_postgres` in `common/deploy/shared_stores.py`).
- Data directory of each environment: `common/deploy/deployer.py` (`Deployer.data_path_for_env`).
- Proofs: `docs/ssot/MANIFEST.yaml`, key `db.overview`.

## 2. 设计约束 (Dos & Don'ts)

- **反模式 A**: **严禁** 多个应用共用同一数据库用户（除非明确审批）。
- **反模式 B**: **禁止** 复用平台级 root 账号作为业务账号。

## 3. 标准操作程序 (Playbooks)

### SOP-001: 验证数据库可达性

- **Trigger**: an app cannot connect to its database.
- **Steps**:
    1. Check the instance: `DEPLOY_ENV=<env> invoke postgres.shared.status` or `DEPLOY_ENV=<env> invoke redis.shared.status`.
    2. Read the credentials of the app at its own Vault path: `invoke --help env.get`.
