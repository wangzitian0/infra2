# Redis SSOT

> **SSOT Key**: `db.redis`
> **Scope**: the shared platform Redis.

## 1. 真理来源 (The Source)

- Instance (container name, data path, password variable): `platform/02.redis/compose.yaml`.
- Deployer: `platform/02.redis/deploy.py`. Deploy: `python -m tools.deploy_v2 --help`.
- Secret declaration: `platform/02.redis/env.manifest.json`.
- Status: `DEPLOY_ENV=<env> invoke redis.shared.status`.
- Proofs: `docs/ssot/MANIFEST.yaml`, key `db.redis`.

## 2. 标准操作程序 (Playbooks)

### SOP-001: 手工重启 Redis

A sync that redeploys Redis restarts the dependents of Redis (`Deployer.restart_dependents` in `common/deploy/deployer.py`). The dependents of each environment come from `common.core.registry.restart_after_containers`. A manual Redis restart (`docker restart`, Dokploy UI) does not restart them. The restart that the secret supply makes (`Deployer.apply_secret_supply`) does not restart them either; the sync restarts them only in its step `verify.dependents`, after it deploys Redis. After a manual restart, or after a supply restart in a sync that stops before `verify.dependents` (any skip or failure after the secret supply), restart each dependent container too.
