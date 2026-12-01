# Platform Automation SSOT

> **SSOT Key**: `platform.automation`  
> **核心定义**: Platform 模块的自动化采用 Deployer 模式 + Invoke tasks（**怎么跑一次部署**的 SOP）。
> **触发 / 发布 / 什么是 live** 不归这里——由 [ops.pipeline.md](./ops.pipeline.md) 拥有;本文只讲服务 deployer 机制与 SOP。

---

## 1. 真理来源 (The Source)

| 维度 | 物理位置 (SSOT) | 说明 |
|------|----------------|------|
| **服务定义** | `platform/{nn}.{service}/compose.yaml` | Docker Compose 配置 |
| **部署任务** | `platform/{nn}.{service}/deploy.py` | pre-compose, composing, post-compose |
| **状态检查** | `platform/{nn}.{service}/shared_tasks.py` | status() 返回 {is_ready, details} |
| **公共库** | `common/` | common/core, common/security, common/backup, common/observability, common/deploy, common/alerting |
| **CLI 工具** | `tools/` | env_tool.py, dokploy_env.py, local_init.py |

> **Note**: 服务部署通过 Dokploy API 完成（需要 `DOKPLOY_API_KEY` 或 1Password 中的对应字段）。`env_tool` 仅管理 1Password/Vault secrets。

### Code as SSOT 索引

- **任务加载器**: [`tasks.py`](https://github.com/wangzitian0/infra2/blob/main/tasks.py)
- **基类与部署引擎**: [`common/deploy/`](https://github.com/wangzitian0/infra2/blob/main/common/deploy/) · [`common/deploy/deployer.py`](https://github.com/wangzitian0/infra2/blob/main/common/deploy/deployer.py)
- **领域核心与公共函数**: [`common/core/`](https://github.com/wangzitian0/infra2/blob/main/common/core/) · [`common/common.py`](https://github.com/wangzitian0/infra2/blob/main/common/common.py)

---

## 2. 架构模型

```mermaid
flowchart TB
    subgraph Common["common/ (领域开发库)"]
        Core[core/]
        Security[security/]
        Backup[backup/]
        Observability[observability/]
        Deploy[deploy/]
        Alerting[alerting/]
    end
    
    subgraph Tools["tools/ (CLI工具)"]
        EnvTool[env_tool.py]
        DokployEnv[dokploy_env.py]
        LocalInit[local_init.py]
    end
    
    subgraph Platform["platform/ (服务)"]
        PG[01.postgres]
        RD[02.redis]
        AUTH[10.authentik]
        PORTAL[21.portal]
    end
    
    Deploy --> PG
    Deploy --> RD
    Deploy --> AUTH
    Security --> EnvTool
    Core --> EnvTool
    Core --> DokployEnv
    PG --> AUTH
    RD --> AUTH
```

### 2.1 环境选择

- **DEPLOY_ENV**: 目标环境。必须显式设置，没有默认值。`INFRA_ENVIRONMENT` 与它等效，且优先于它。两者都未设置（或为空白）时，`get_env()` 抛出 `EnvironmentNotSetError`，任务停止。生产环境同样要显式写 `DEPLOY_ENV=production`。
- **ENV_DOMAIN_SUFFIX**: 域名后缀（production 为空，非生产为 `-<env>`）
- **ENV_SUFFIX**: 可选，仅在需要容器/数据路径隔离时显式设置
- **DATA_PATH**: 优先显式设置；也可用 `{data_path}${ENV_SUFFIX}`（如 `/data/platform/postgres-staging`）
- `ENV` 注入 vault-agent，用于 `secrets.ctmpl` 动态路径
- **Dokploy 环境**: 必须存在与 `DEPLOY_ENV` 同名的 Environment（缺失会阻止部署）

### 目录结构

```
platform/{nn}.{service}/
├── compose.yaml       # Docker Compose
├── deploy.py          # XxxDeployer 类 + @task
├── shared_tasks.py    # status() 检查
└── README.md          # 服务文档
```

---

## 3. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式

- **模式 A**: 使用 Deployer 基类减少重复
  ```python
  class PostgresDeployer(Deployer):
      service = "postgres"
      compose_path = "platform/01.postgres/compose.yaml"
      data_path = "/data/platform/postgres"
  ```

- **模式 B**: status() 使用 check_service()
  ```python
  def status(c):
      return check_service(c, "postgres", "pg_isready")
  ```

### ⛔ 禁止模式

- **反模式 A**: 禁止在 deploy.py 模块级导入 shared_tasks
- **反模式 B**: 禁止硬编码环境变量，使用 get_env()

---

## 4. 标准操作程序 (Playbooks)

### SOP-000: 本地 CLI 就绪检查

```bash
invoke local.check
invoke local.init
invoke local.version
invoke local.bootstrap
invoke local.phase
```

### SOP-001: 部署服务

```bash
# 完整部署
python -m tools.deploy_v2 --service platform/postgres --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed

# Staging
python -m tools.deploy_v2 --service platform/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party

# 分步部署（每条命令都写明环境）
DEPLOY_ENV=staging invoke postgres.pre-compose   # 创建目录、生成密码
DEPLOY_ENV=staging invoke postgres.composing      # 通过 Dokploy API 部署
DEPLOY_ENV=staging invoke postgres.post-compose   # 验证健康状态
```

分步 `invoke` 任务只用于 bootstrap/repair 调试；常规 staging/prod 部署必须走 `deploy_v2`。
不带 `DEPLOY_ENV` 的 `invoke` 任务会立即报错，不会落到生产环境。针对生产环境的分步部署任务是生产部署，需要 owner 授权。

### SOP-002: 检查服务状态

```bash
DEPLOY_ENV=staging invoke postgres.shared.status
DEPLOY_ENV=staging invoke redis.shared.status
DEPLOY_ENV=staging invoke authentik.shared.status
```

检查生产环境时写 `DEPLOY_ENV=production`。

### SOP-003: 管理密钥

```bash
# 读取/设置密钥
invoke env.get KEY --project=platform --env=production --service=postgres
invoke env.set KEY=VALUE --project=platform --env=production --service=postgres
invoke env.get KEY --project=platform --env=staging --service=postgres

# 预览（masked）
invoke env.list-all --project=platform --service=postgres

# init/env_vars
invoke env.init-status
```

### SOP-004: 创建 Dokploy 环境

```bash
# 确保 staging 环境存在
invoke dokploy.env-ensure --project=platform --env=staging --description="staging env"
```

### SOP-005: 部署非 platform 项目（如 finance_report）

> **重要**: 非 platform 项目的 invoke 任务使用前缀避免命名冲突

```bash
# finance_report staging/prod deploys use deploy_v2, not the prefixed setup tasks
python -m tools.deploy_v2 --service finance_report/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service finance_report/redis --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service finance_report/app --type staging --version-ref vX.Y.Z --iac-ref vX.Y.Z --domain zitian.party

# 检查状态
DEPLOY_ENV=staging invoke fr-postgres.shared.status
DEPLOY_ENV=staging invoke fr-redis.shared.status
DEPLOY_ENV=staging invoke fr-app.shared.status

# Vault token 配置（需指定 project 参数）
DEPLOY_ENV=staging invoke vault.setup-approle --project=finance_report
```

**约束**:
- 非 platform 项目的 Deployer 必须设置 `project` 类属性
- 项目目录结构: `{project_name}/{project_name}/{nn}.{service}/`
- Loader 使用 `use_prefix=True` 避免任务命名覆盖

---

## 5. 验证与测试 (The Proof)

| 行为描述 | 测试方式 |
|----------|----------|
| **所有模块加载** | `invoke --list` 无报错 |
| **服务健康** | `DEPLOY_ENV=<env> invoke {service}.shared.status` |
| **Vault 读写** | `invoke env.get POSTGRES_PASSWORD --project=platform --env=<env> --service=postgres` |

---

## Used by

- [platform/README.md](https://github.com/wangzitian0/infra2/blob/main/platform/README.md)
- [common/README.md](https://github.com/wangzitian0/infra2/blob/main/common/README.md)
