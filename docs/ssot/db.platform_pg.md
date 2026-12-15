# Platform PostgreSQL SSOT

> **SSOT Key**: `db.platform_pg`
> **Scope**: the shared PostgreSQL of the platform layer.

## 1. 真理来源 (The Source)

- Instance (container name, data path, root user variables): `platform/01.postgres/compose.yaml`.
- Deployer: `platform/01.postgres/deploy.py`. Deploy: `python -m tools.deploy_v2 --help`.
- Secret declaration: `platform/01.postgres/env.manifest.json`.
- Database and user of an App: the App row in `harness/apps.yaml` (`stores.postgres: shared | own`). For `shared`, the deploy provisions the database and role (`Deployer._ensure_shared_stores` in `common/deploy/deployer.py`, `ensure_shared_postgres` in `common/deploy/shared_stores.py`).
- Status: `DEPLOY_ENV=<env> invoke postgres.shared.status`.
- Credential rules: [`db.overview.md`](./db.overview.md).
- Proofs: `docs/ssot/MANIFEST.yaml`, key `db.platform_pg`.
