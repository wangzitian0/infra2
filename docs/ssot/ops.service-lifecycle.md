# 服务生命周期管理 SSOT (Service Lifecycle Management)

> **SSOT Key**: `ops.service_lifecycle`
> **Scope**: onboarding and offboarding of a service on infra2. Developer steps: [`docs/onboarding/07.new-service-sop.md`](../onboarding/07.new-service-sop.md).

## 1. 核心架构设计与原则

`infra2` 平台坚持**工业级零安全降级**原则：即使对于 95% 的轻量化微服务，其安全防御强度（Vault AppRole 凭据隔离、tmpfs 内存挂载 `.env`、PostgreSQL 独立限流用户、SigNoz APM 观测）也必须保持 100% 完备。

A run with `--env production` writes production secrets and data. It is a production change (Root section `Production reservation`).

## 2. 服务接入原子 Saga (Onboarding Saga)

An external App does not use this saga. It onboards through its row in `harness/apps.yaml` and [`07.new-service-sop.md`](../onboarding/07.new-service-sop.md).

Retired monolith services only (#2306): steps, order and limits are in `common/core/service_onboard.py`. Options: `python -m common.core.service_onboard --help`. The same task runs as `invoke service.onboard`.

## 3. 动态 Vault 目标发现契约 (Dynamic Discovery Contract)

The AppRole targets come from the file tree, not from a fixed list: `_vault_token_targets` in `bootstrap/05.vault/tasks.py`. Base `vault-agent` config: `bootstrap/05.vault/templates/vault-agent.base.hcl`.

## 4. 服务安全退役与注销 (Offboarding Teardown)

Steps of the default mode and of `--purge-data`: `common/core/service_offboard.py`. Options: `python -m common.core.service_offboard --help`. The same task runs as `invoke service.offboard`. The default mode keeps the database, the volumes and the Vault secrets. `--purge-data` deletes them permanently.

## 5. 证据与防漂移守卫 (Proofs & Guards)

Proof files: key `ops.service_lifecycle` in [`MANIFEST.yaml`](MANIFEST.yaml).
