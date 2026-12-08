# SSOT 文档索引

> **Scope**: `docs/ssot/` holds the facts that no code, tool, skill, live system or issue holds (`AGENTS.md`, "Core mandatory principles"). Navigation: [`docs/README.md`](../README.md).
>
> The topic tables below are generated from [`MANIFEST.yaml`](./MANIFEST.yaml) by `tools/gen_ssot_index.py`. Change MANIFEST, not this file. Template: [`template.md`](./template.md).

<!-- BEGIN GENERATED SSOT INDEX (tools/gen_ssot_index.py) -->

## Core - 核心 (必读)

| 文件 | SSOT Key | 关键内容 |
|------|----------|----------|
| [core.md](./core.md) | `core` | 部署分层与层间依赖约束 |
| [core.engineering.md](./core.engineering.md) | `core.engineering` | 代码风格、文档准则、运营准则 |
| [core.environments.md](./core.environments.md) | `core.environments` | 环境隔离、遥测标识与提交标识契约 |
| [core.harness.md](./core.harness.md) | `core.harness` | Workspace harness scope, repository autonomy, and coordination boundary |
| [core.truealpha_runtime.md](./core.truealpha_runtime.md) | `core.truealpha_runtime` | TrueAlpha data-engine environment isolation and ops surface split |

---

## Bootstrap - 引导层

| 文件 | SSOT Key | 关键内容 |
|------|----------|----------|
| [bootstrap.nodep.md](./bootstrap.nodep.md) | `bootstrap.nodep` | Bootstrap 组件（Dokploy、1Password、Vault） |
| [bootstrap.vars_and_secrets.md](./bootstrap.vars_and_secrets.md) | `bootstrap.vars_and_secrets` | 变量与密钥管理、.env 结构 |
| [bootstrap.dns_and_cert.md](./bootstrap.dns_and_cert.md) | `bootstrap.dns_and_cert` | DNS 与证书自动化 |
| [bootstrap.iac_runner.md](./bootstrap.iac_runner.md) | `bootstrap.iac_runner` | IaC Runner GitOps 自动化、Vault-Agent 模式 |

---

## Platform - 平台层

| 文件 | SSOT Key | 关键内容 |
|------|----------|----------|
| [platform.domain.md](./platform.domain.md) | `platform.domain` | 域名架构、Traefik 路由、Dokploy 配置规范 |
| [platform.sso.md](./platform.sso.md) | `platform.sso` | Authentik SSO |
| [platform.automation.md](./platform.automation.md) | `platform.automation` | Deployer 自动化 |
| [platform.openpanel.md](./platform.openpanel.md) | `platform.openpanel` | OpenPanel 产品分析部署 |
| [platform.canary_todo.md](./platform.canary_todo.md) | `platform.canary_todo` | Canary Todo 平台基建校验工具 |

---

## Data - 数据层

| 文件 | SSOT Key | 关键内容 |
|------|----------|----------|
| [db.overview.md](./db.overview.md) | `db.overview` | 数据库总览、Vault 机制 |
| [db.vault-integration.md](./db.vault-integration.md) | `db.vault` | Per-App Token、故障排查 |
| [db.platform_pg.md](./db.platform_pg.md) | `db.platform_pg` | Platform PG (L2) |
| [db.redis.md](./db.redis.md) | `db.redis` | Redis 缓存 |
| [db.clickhouse.md](./db.clickhouse.md) | `db.clickhouse` | ClickHouse (SigNoz Storage) |

---

## Ops - 运维

| 文件 | SSOT Key | 关键内容 |
|------|----------|----------|
| [ops.standards.md](./ops.standards.md) | `ops.standards` | 命名/标签规范、资源评估、防御性运维守则 |
| [ops.pipeline.md](./ops.pipeline.md) | `ops.pipeline` | 部署触发、发布机制与交付流程 |
| [ops.e2e-regressions.md](./ops.e2e-regressions.md) | `ops.e2e` | 部署验证、E2E 测试 |
| [ops.test_coverage.md](./ops.test_coverage.md) | `ops.test_coverage` | common/tools 单测覆盖率 no-regression 门禁 |
| [ops.recovery.md](./ops.recovery.md) | `ops.recovery` | 故障恢复、Vault 解封、备份与还原演练 |
| [ops.storage.md](./ops.storage.md) | `ops.storage` | 数据目录、磁盘扩容与宿主机隔离回收 |
| [deploy-dependencies.yaml](./deploy-dependencies.yaml) | `ops.deploy_dependencies` | 部署扇出 + content-hash 依赖清单 |
| [ci-gate-inventory.yaml](./ci-gate-inventory.yaml) | `ops.ci_gate_inventory` | infra CI gate 坐标清单（(stage,task_category)→workflow:job） |
| [ops.merge-gate.md](./ops.merge-gate.md) | `ops.merge_gate` | 合流门禁的运行、独立核验评论、review set、生产锁 |
| [ops.observability.md](./ops.observability.md) | `ops.obs` | 可观测性单一 owner：采集(SigNoz/日志/链路)+ 告警(规则/分级/watchdog)+ 报告(可用率账本)+ 时间尺度分层 |
| [watchdog-signals.yaml](./watchdog-signals.yaml) | `watchdog.signals` | Active watchdog signal inventory and ownership |
| [ops.service-lifecycle.md](./ops.service-lifecycle.md) | `ops.service_lifecycle` | 服务准入与退役：安全原则与代码入口 |

---

<!-- END GENERATED SSOT INDEX -->
