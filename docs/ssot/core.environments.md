# 环境模型 SSOT (Environment Architecture)

> **SSOT Key**: `core.environments`  
> **核心定义**: 本文只定义环境。交付阶段、阶段记录与变更种类见 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases)。
> 
> - **部署环境**：`preview`（PR 临时动态）、`staging`（单例预发）、`production`（单例生产），加目标态 `DR`（异地灾备）。阶段数量只在 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases) 定义，本文不计数。
> - **无状态执行器**：本地开发工作站、GitHub PR CI 虚拟机、宿主机 IaC Runner 仅负责代码测试与编排触发，不持有应用持久化状态。
> - **两大致命七寸 (The Two Critical Choke Points)**：
>   1. **【七寸 1】GitHub PR CI (`github_ci.merge_authority`)**：静态检查、单元测试、配置校验与 Schema 双向比对全绿，**阻断劣质代码合入主干**。
>   2. **【七寸 2】Staging 预发环境 (`staging.release_validation`)**：不可变版本 Tag 驱动部署、真实探针冒烟与浸泡观察，**阻断破坏性变更晋升生产**。

---

## 1. 真理来源 (The Source)

| 维度 | 物理位置 (SSOT) | 说明 |
|------|----------------|------|
| **阶段 id、预算与阶段模型** | stage id 与各 cell 预算来自 SDK `stages.yaml`；阶段模型（问题、阶段、合并阻塞）见 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases) | infra2 不在此保留副本 |
| **门禁清单** | [`docs/ssot/ci-gate-inventory.yaml`](./ci-gate-inventory.yaml) | 七寸 1 (Merge Authority) 的所有阻断门禁 |
| **环境配置与部署** | Dokploy Project/Environment + `deploy_v2` | 远端环境变量和发布前门 |
| **数据与域名隔离** | `DATA_PATH` / `ENV_SUFFIX` / `ENV_DOMAIN_SUFFIX` | 有状态部署环境间的数据与网络隔离 |

---

---

## 3. 执行器与环境定义

### 3.1 Local Development (本地开发)

**位置**: 开发者工作站  
**用途**: 代码编辑、单元测试、快速迭代  
**特点**:
- ✅ **热重载** - Next.js dev server + FastAPI --reload
- ✅ **IDE 集成** - LSP、调试器、类型检查

**配置**:
```bash
# Finance Report 示例
cd apps/frontend
npm run dev  # Next.js dev server (localhost:3000)
```

**测试**: 只跑改动对应的聚焦测试，单进程；各仓库的本地入口见 [`harness/README.md`](../../harness/README.md)。

---

### 3.2 Preview (PR 预览与临时部署环境)

**位置**: VPS (Dokploy 临时隔离项目)  
**用途**: PR 预览、功能验证、临时冒烟测试、0-downtime 验证  
**特点**:
- ✅ **临时部署** - PR 创建/更新时部署，合并或关闭后通过 `--down` 销毁
- ✅ **独立域名** - `report-pr-123.zitian.party`
- ✅ **独立数据** - `ENV_SUFFIX=-pr-123` 确保数据隔离
- ✅ **0帧起手** - 验证从零开始部署的完整流程
- ✅ **快速验证** - 无需等待 staging，直接测试新功能

**配置**:
```bash
# 通过 GitHub Actions 或手动触发 deploy_v2 preview/pr
cd repo
python -m tools.deploy_v2 \
  --service finance_report/app \
  --type preview/pr \
  --version-ref 123 \
  --iac-ref vX.Y.Z \
  --domain zitian.party
```

**数据**: 独立临时 PostgreSQL volume (`preview_db`，随 `--down` 清理)

**域名**: `report-pr-{PR_NUMBER}.zitian.party`

**生命周期**:
- 创建: PR 提交/手动触发 `--type preview/*`
- 销毁: PR 关闭或手动触发 `--type preview/* --down` (`delete_volumes=True`)

**测试点**:
- ✅ 功能正确性
- ✅ UI/UX 验证
- ✅ 基础性能测试
- ✅ 0-downtime bootstrap (新环境从零启动)

---

### 3.3 Staging (集成测试环境)

**位置**: VPS (Dokploy)  
**用途**: 集成测试、回归测试、UAT  
**特点**:
- ✅ **长期运行** - 永久环境，不销毁
- ✅ **生产镜像** - 与 production 相同的配置
- ✅ **数据保留** - 测试数据持久化（用于回归测试）

**配置**:
```bash
cd repo

# Finance Report backing services
python -m tools.deploy_v2 --service finance_report/postgres --type staging --iac-ref vX.Y.Z --domain zitian.party
python -m tools.deploy_v2 --service finance_report/redis --type staging --iac-ref vX.Y.Z --domain zitian.party

# Finance Report app
python -m tools.deploy_v2 --service finance_report/app --type staging --version-ref vX.Y.Z --iac-ref vX.Y.Z --domain zitian.party
```

**数据**: `/data/platform/staging/`, `/data/finance_report/staging/`

**域名**: `{service}-staging.zitian.party`

**测试点**:
- ✅ API 集成测试
- ✅ 数据库迁移测试
- ⏳ 新备份路径的 Staging 全状态恢复测试待验收（见 Infra-022 T2.1/T2.2）

---

### 3.4 Production (生产环境)

**位置**: VPS (Dokploy)  
**用途**: 生产服务、真实用户访问  
**特点**:
- ⏳ **单机韧性** - 监控、告警、备份持续建设；单 VPS 尚无主机级高可用
- ✅ **性能优化** - 缓存、CDN、数据库优化
- ✅ **安全加固** - WAF、Rate limiting、Audit logs
- ⏳ **数据备份** - 当前主机按周上传 Google Drive（rclone crypt 客户端加密）；全状态覆盖和恢复证明待验收，实时状态见 [Infra-022](../project/Infra-022.production_resilience_and_dr.md)

**配置**:
```bash
cd repo

# Finance Report backing services
python -m tools.deploy_v2 --service finance_report/postgres --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed
python -m tools.deploy_v2 --service finance_report/redis --type prod --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed

# Finance Report app
python -m tools.deploy_v2 --service finance_report/app --type prod --version-ref vX.Y.Z --iac-ref vX.Y.Z --domain zitian.party --staging-validated --code-reviewed
```

**数据**: `/data/platform/`, `/data/finance_report/`

**域名**: `{service}.zitian.party` (无后缀)

**部署策略**:
- ✅ 只部署经过 staging 完整测试的版本
- ✅ 使用 Git tags (如 `v1.2.3`)
- ✅ 数据库迁移先在 staging 验证
- ⏳ 滚动切换与快速置换 (in-place fast-swap; Staging 试点已落地，待 W8 迁移解耦后晋升 Prod)

---

### 3.5 DR (灾备环境)

**位置**: Google Drive 异地加密存储；备用 VPS 恢复环境尚未验收\
**用途**: 数据备份、灾难恢复  
**特点**:
- ⏳ **冷备份** - 已有定期异地加密备份；已声明的 17 个 `BackupFacet` 备份项仍待逐项完成生产验收（17/17）
- ⏳ **沙箱演练** - 已有部分数据库的单次恢复证明；新路径需连续两个周周期验证，整机恢复另行演练（见 [ops.recovery.md](./ops.recovery.md) SOP-006A/SOP-006B）
- ⏳ **分级保留** - 代码定义周备保留 60 天、季度快照保留 730 天；运行效果待验收

**配置**:
```bash
# 备份策略 (定时执行，见 ops.recovery.md SOP-006)
# PostgreSQL → pg_dumpall (各服务独立逻辑备份) → Google Drive (rclone crypt E2EE)
# Redis → redis-cli SAVE (密码认证快照) → Google Drive (rclone crypt)
# 数据目录 → tar.gz (crash-consistent) → Google Drive (rclone crypt)
```

**恢复目标**: 整机 RTO < 1 小时；尚无整机演练实测值，数据库沙箱恢复耗时不能代替整机 RTO。
**数据丢失目标**: RPO < 24 小时；当前每周备份计划不能满足该目标。`BackupFacet` 的备份新鲜度判定以各服务 `rpo_hours` 为准（未显式声明时默认 180 小时），运行覆盖与实际 RPO 仍待验证。

---

## 4. 环境隔离策略

### 4.1 容器名隔离

| 环境 | ENV_SUFFIX | 容器名示例 |
|------|-----------|-----------|
| Preview | `-{kind}-{value}` | `finance_report-backend-pr-123` |
| Staging | `-staging` | `platform-postgres-staging` |
| Production | (空) | `platform-postgres` |

### 4.2 域名隔离

| 环境 | ENV_DOMAIN_SUFFIX | 域名示例 |
|------|------------------|---------|
| Local | (localhost) | `localhost:3000` |
| Preview | `-{kind}-{value}` | `report-pr-123.zitian.party` |
| Staging | `-staging` | `report-staging.zitian.party` |
| Production | (空) | `report.zitian.party` |

### 4.3 数据隔离

| 环境 | DATA_PATH / Volume | 说明 |
|------|--------------------|------|
| Preview | 独立 Docker volume (`preview_db`) | `--down` (`delete_volumes=True`) 时自动销毁 |
| Staging | `/data/{project}/{store}-staging` | 持久化 |
| Production | `/data/{project}/{store}` | 持久化 + 备份 |

`Deployer.data_path_for_env` 给出路径（`common/core/stack_preset_facts.py` 定义 `/data/{project}/{store}`，非 production 环境加 `ENV_SUFFIX`）；环境里显式的 `DATA_PATH` 优先。

### 4.4 Vault 密钥隔离

| 环境 | Vault 路径 | 示例 |
|------|----------|------|
| Preview | 复用源环境 (`staging`) AppRole 只读挂载，本地 DB 覆盖 `DATABASE_URL` | `secret/data/finance_report/staging/app` |
| Staging | `secret/data/{project}/staging/{service}` | `secret/data/finance_report/staging/app` |
| Production | `secret/data/{project}/production/{service}` | `secret/data/finance_report/production/app` |

Vault values override rendered fallbacks. For `finance_report/app`, the global
API request limit is environment capacity rather than a shared application
default: staging renders `API_RATE_LIMIT_REQUESTS=2000` for the parallel E2E
runner's shared IP, while production and unknown fixed environments retain
`300`. No authenticated tenant bypass is implied, and operators can still set
an explicit per-environment Vault value.

<a id="telemetry-identity"></a>
### 4.5 遥测标识隔离 (Telemetry identity)

可观测性是**单一全局实例**（SigNoz / OpenPanel，`prod_only`）：所有环境都打到同一套，**靠标识区分**，不靠 per-env 实例。身份由 `common/core/service_identity.py` 一次签发并映射到 IaC、运行时、遥测和告警：

| 语义 | canonical 字段 | 示例 |
|------|----------------|------|
| 服务坐标 | `infra.service.id` / `service.namespace` / `service.name` | `finance_report/app` / `finance-report` / `finance-report-backend` |
| 运行组件 | `infra.component` | `backend` / `worker` / `vault-agent` |
| 环境别名 | `deployment.environment.name` | `production` / `staging` / `pr-123` / `branch-main` |
| 应用版本 | `service.version` | immutable image tag 或 commit SHA |
| IaC 版本 | `infra.iac.ref` | exact 40-character infra2 commit SHA |
| 契约所有权 | `infra.identity.schema=v1`, `infra.managed_by=infra2` | 固定值 |

**Worker identity (#1431):** the finance_report Prefect worker runs the backend image but exports under its own identity: `service.name=finance-report-worker`, `infra.component=worker`, same `infra.service.id`. The promote path issues `OTEL_WORKER_SERVICE_NAME` and `OTEL_WORKER_RESOURCE_ATTRIBUTES` from `ServiceSpec.worker_identity_service_name`; the `prefect-worker` compose service maps them to `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES`. Parse alerts and panels select both `service.name` values.

**签发归 infra2**：Deployer / fixed promote / preview 三个入口从 registry 和已验证部署坐标构建 `ServiceIdentity`；应用与 Vault Agent 只消费签发值，不得从 secret 或自身默认值重定义身份。标准字段是 `deployment.environment.name`；迁移期双写旧 `deployment.environment`，查询和新告警必须使用 `.name`。身份 metadata 不进入运行配置 hash，远端缺失/错误则触发一次 reconcile；部署后校验关键 `INFRA_*` 字段，避免永久重启抖动。OTLP 端点见 [ops.observability.md](ops.observability.md#41-应用接入-otlp)。

对 **preview** 多别名而言，`deployment.environment.name` 的取值就是 alias token（见 §4.6）。同一份签发逻辑由 `common/deploy/steps/preview_slot.py`（经 `tools/deploy_v2 --type preview/*` 触发，非直接调用）注入 compose（vault-agent 与遥测共同消费），与 `common/deploy/env_config.py::preview_alias` 派生的 `env_suffix` 保持同源。

**Label migration state (#1434).** The Finance Report dashboard filters and its `deployment_environment` variable use `deployment.environment.name`. Browser OTLP SDKs emit only the legacy key `deployment.environment`. The `resource` processor in `platform/11.signoz/otel-collector-config.yaml` (action `insert`) is the only source of `.name` on browser spans. Apps and probes still write both keys. `common/tests/test_signoz_config_delivery.py` checks that the rendered collector file holds the rule and that a change to it flips the SigNoz config hash. The dashboard shows frontend panels only after a promotion delivers the collector rule.

<a id="commit-identity"></a>
#### 4.5.1 Commit identity contract (#1211)

`GIT_COMMIT_SHA` is the commit identifier that a running service reports. Its value depends on the service class. The table below is the contract. `common/tests/test_identity_contract.py` parses the table and compares it with the registry, the compose files, and the deploy entry points.

| Class | Services | Compose value | Value in the container | Issued by | Reader |
|---|---|---|---|---|---|
| `platform` | `platform/alerting`, `platform/todo` | `${INFRA_IAC_REF:-unknown}` | The full 40-hex infra2 SHA of the deploy. It is `unknown` when the deploy issues no ref. | `common/deploy/sync_pipeline.py`, `common/core/service_identity.py` | The Canary Todo page (infra2-sdk, canary/todo/app.py) shows the first 7 characters. `platform/30.todo/probe_health.py` compares its `git_sha` with the deployed commit in the staging gate. `platform/alerting` has no reader. |
| `app` | `finance_report/app`, `truealpha/app`, `truealpha/data_engine` | `${GIT_COMMIT_SHA:-unknown}` | The image tag. It is a release tag such as `v0.1.74`, or a 7-hex short SHA for a preview from a commit, branch or pull request. | `common/deploy/steps/app_rollout.py`, `common/deploy/steps/preview_slot.py` | The `git_sha` and `version` fields of the app health payload. The `finance_report/app` preview readiness probe compares them with the image tag (`common/deploy/steps/preview_slot.py`, `common/deploy/env_config.py`). |

An `app` service never receives a 40-hex SHA in `GIT_COMMIT_SHA`. The deploy sets `GIT_COMMIT_SHA` and `IMAGE_TAG` to the same value.

**Decision: the SDK `RuntimeIdentity` is not adopted.** No non-test code in this repository calls `RuntimeIdentity`. `common/tests/test_identity_contract.py` scans non-test Python files and expects zero references.

**Decision: `ServiceIdentity` stays the source of the SigNoz resource attributes.** `Deployer.sync`, fixed promote and preview render `OTEL_RESOURCE_ATTRIBUTES` with `ServiceIdentity.otel_resource_attributes()`. The keys `infra.service.id`, `infra.component`, `infra.iac.ref`, `infra.identity.schema` and `infra.managed_by` exist only there. Services validate issued telemetry coordinates through `init_service(..., require_issued_identity=True)`.

**The round-trip canary follows the same contract (#1452).** `common/observability/observability_roundtrip_probe.py` posts its canary log directly to the collector, so it has no SDK and no issued `OTEL_RESOURCE_ATTRIBUTES`. It builds its resource with `ServiceIdentity.otel_resource_attributes()`. `infra.service.id` is the registered service that declares the probe (`platform/signoz`), and `infra.component` is the probe name (`signoz-roundtrip`). `service.name` stays `infra-observability-canary`. `INFRA_IAC_REF` supplies `service.version` and `infra.iac.ref`; the alerting compose passes it to the probe runner. Without a ref, `service.version` is `unknown`.

**The delivery board follows the same contract (#1644).** `common/observability/delivery_board.py` posts one log record each day from a GitHub Actions job. It builds its resource with `ServiceIdentity.otel_resource_attributes()`: `service.name=infra2-delivery-board`, `infra.service.id=harness/delivery_board`, `infra.component=delivery-board`. It is a report of the harness, not a registry service, and it runs in no deploy environment: `deployment.environment.name` is `ci`. `GITHUB_SHA` supplies `service.version` and `infra.iac.ref`.

---

<a id="manual-deploy-targets"></a>
### 4.6 部署目标与触发 (Deploy targets & triggers)

> **部署触发模型已收敛到单一 owner**:见 [ops.pipeline §2「部署目标与触发」](./ops.pipeline.md#2-部署目标与触发-deploy-targets--triggers)
> + [§3「发布机制」](./ops.pipeline.md#3-发布机制-release-model--infra2-是独立产物)。
> 一句话:**staging/prod 只部署 release tag**(staging 与 prod 钉同一 tag,
> promote-not-rebuild);平台 `iac_pinned` 与 App 服务均由 `reconcile-iac-inputs.yml` 在 **tag 推送**时晋升(`harness/repos.yaml` 为 App release_tag SSOT)。
> 本节只保留**环境定义**侧的 preview 多别名模型;「什么触发什么」不要在这里重述(那正是它和 ops.pipeline 漂移过的原因)。

**preview 多别名模型**（每个别名 = 一套独立的 Dokploy compose 栈）：

每个别名统一是 `<kind>-<value>`（没有裸特例），下游（telemetry label / URL / compose 名）解析方式一致：

| 别名 kind | alias token | ENV_SUFFIX / ENV_DOMAIN_SUFFIX | 域名 | compose 名 (appName slug) | `deployment.environment` |
|-----------|-------------|--------------------------------|------|---------------------------|--------------------------|
| `branch` | `branch-<name>` | `-branch-<name>` | `report-branch-<name>.<domain>` | `finance-report-preview-branch-<name>` | `branch-<name>` |
| `pr` | `pr-<N>` | `-pr-<N>` | `report-pr-<N>.<domain>` | `finance-report-preview-pr-<N>` | `pr-<N>` |

`branch` 默认 `main`（→ `branch-main`，取代旧的裸 `main` 槽），分支名中的点与斜杠变为横线做 DNS-safe slug。真源：`common/deploy/env_config.py::preview_alias(kind, value)`（纯函数，确定性，单测覆盖）。

**preview 关键特性**：
1. **多别名共存**：`branch-<name>` / `pr-<N>` 各自一套独立 compose 栈，互不冲突，也不与 staging/prod 撞容器名或 Host() 规则（靠唯一的 `ENV_SUFFIX`）。
2. **临时数据库**：App compose（`finance_report/finance_report/10.app/compose.yaml`）的 `x-infra2` preview 段声明自己的 `db`（postgres）服务（容器 `finance_report-preview-db${ENV_SUFFIX}`，`common/deploy/compose_rules.py` 编译），数据落在**命名卷**（无 host bind mount）。`DATABASE_URL` 在 backend entrypoint 中、source 完 Vault 渲染的 `/secrets/.env` 之后被覆盖指向这个本地库——因此 preview **绝不读写**共享的 staging/prod 数据库；其它 app secret（AI keys、S3）仍由 Vault 提供，preview 完整可用。迁移在 backend 启动时对新库执行（`alembic upgrade head`）。
3. **生命周期长于 CI**：preview 栈在显式 teardown 前一直存活。`deploy_v2 --type preview/* --down` 通过 `delete_compose(delete_volumes=True)` 销毁该别名的 compose **并删除其临时 DB 命名卷**，不留残余。
4. **路由零额外工作**：`*.zitian.party` 通配 DNS + 通配证书已就绪；任何 `report-<alias>` 主机只要 compose 里有对应 Traefik router label 就自动路由，无需新建 DNS/证书。

---

<a id="deploy-v2-contract"></a>
### 4.7 部署原语契约 (deploy_v2 — 坐标 `(service, type, version_ref, iac_ref)`)

一次部署的**身份**由且仅由**四个正交轴**确定——每个轴独立（谁也推不出谁），合起来对
`preview / staging / prod` 各类目标都充分。`type` 是判别式，`env` / `sub_domain` 由它**派生**，不是输入轴。
契约/校验层 `common/deploy/contract.py` 是**纯函数**（无副作用，单测覆盖）；`tools/deploy_v2.py` 是**执行前门**
（解析 + 分派到 `preview_lifecycle` / `deploy_primitive`，有副作用），两者都有单测。

```
deploy_v2(service, type, version_ref, iac_ref)
```

| 轴 | 含义 | 来源 |
|----|------|------|
| `service` | 部署哪个已注册服务 | `deploy_contract.ServiceSpec` 注册表 |
| `type` | 判别式：场景 + 解释其余轴、决定哪些必填（discriminated union）| `deploy_contract.DEPLOY_TYPES` |
| `version_ref` | 多态版本面，由 `type` 解释：PR 号 / 分支（默认 main）/ tag `vX.Y.Z`；**staging/prod 只收 tag（默认读 `harness/repos.yaml`）** | `common.deploy.git_refs`（执行时解析） |
| `iac_ref` | infra2 的 ref（分支/tag），钉死 compose/env/secret，并驱动 preview clone；**staging/prod 只收 tag，preview 拒绝裸 40-hex sha** | `deploy_v2`（解析为 40-hex 身份） |

**`version_ref` 解析成两样东西**（App 发布契约，`common.deploy.git_refs.resolve_image_ref` / `resolve_pr`）：
commit `sha`（身份）+ `image_ref`（要拉的已发布镜像）——**code 拉短 sha 镜像，release 拉长期保留的 tag `:vX.Y.Z`**
（sha 镜像会被剪，故 prod 必须按 tag 寻址）。`deploy_v2` 只透传 `image_ref` 给后端，不再自己判 sha-vs-tag。
部署前 `deploy_v2` 会按 `ServiceSpec.image_repositories` 等待该 `image_ref` 在所有声明镜像仓库中存在；
这属于运行前 artifact readiness gate，和 `docs/ssot/deploy-dependencies.yaml` 的 build/config fan-out 依赖图不同。

**为什么 `service` 与 `iac_ref` 各自独立**：镜像来自 *app* repo（`version_ref`），compose/env 接线来自
*infra2* repo（`iac_ref`），两者各自漂移；且 infra2 多服务，"部署谁"是独立维度。

**`env` / `sub_domain` / `data` 都不是输入轴**：`env` 与 `sub_domain` 由 `type`(+`version_ref` 派生的槽)推出；
`data` 由 `EnvConfig.data_default` 派生（可被 `iac_ref` 处的 IaC 钉定），只出现在红线谓词里。

**契约谓词**（`deploy_contract` + `deploy_v2`，部署前 fail-closed）：
1. `type` 必须在 `DEPLOY_TYPES` 内（未知即拒）。
2. `version_ref` 的**形态**必须被该 `type` 接受（`accepted_forms` 矩阵）——`staging` / `prod` 只收 release
   `tag`（`vX.Y.Z`），传 `main`/`sha` 当场 fail-closed（`validate_ref_form`）。固定 env 的 `iac_ref` 同样
   只收 `tag`（`validate_iac_ref_form`）——branch/sha 的 IaC ref 进不了 staging/prod；preview 的 `iac_ref` 只收 branch 或 release tag（Dokploy 无法 clone 裸 commit sha）。
3. 固定 env（staging/prod）`sub_domain` = `base` + env 后缀；preview `sub_domain` 统一为 `base-<kind>-<value>`
   （`branch-<name>` / `pr-<N>`），且不等于任何 staging/prod 规范域。
4. `service.prod_only ∧ env ≠ prod` ⇒ 非法（prod_only 服务无 preview 且不部署非 prod）。
5. `version_ref` 解析出的 `sha` 与 `iac_ref` 必须为 40 位小写 hex（短 sha 解析不成完整 commit 会带 surface 级报错）。
6. App-backed 服务在任何 Dokploy side effect 前必须满足声明的镜像 artifact readiness：
   `ServiceSpec.image_repositories[*]:image_ref` 都能通过 registry manifest API 解析。

**门控（单一真相源，不在 type 上重复声明）**：
- **staging-first**：`env_config(env).requires_staging_first`（即 prod）⇒ 需 `staging_validated`（或 `break_glass` / `force_promote` 审计旁路）。App、平台单服务和平台批量三条路径规则相同；`prod_only` 服务没有 staging，不受此限（#2181）。
- **RL-DATA-1**（§5 data-lane，执行层 `deploy_v2.enforce_data_lane_red_lines`）：`env=prod ⇒ data_lane=prod`；
  未评审代码不上 prod 数据——deny-by-default：`code_reviewed` 必须显式为 `True`，缺省(`None`)与 `False` 均 fail-closed。

> **现状边界**：`common.deploy.contract.SERVICES` 中注册的 bespoke app（`finance_report/app`；
> `truealpha/app` 自 #500 起）走 app 后端（`deploy_primitive` / `preview_lifecycle`）；`iac_pinned`
> 服务从 `common.core.registry` 派生并走 iac_runner `/deploy` webhook。`truealpha/app` 已接入
> `preview`（多别名预览栈）、`staging` 与 `prod`（已配置独立 compose ID）。完整 GitHub 评审信号
> （供给 `code_reviewed=True`）可继续增强；snapshot-sync / anonymization / rehearsal 属于
> finance_report#893，但 `data_lane` 已是派生值，不是 deploy_v2 输入轴。

### 4.7.1 `type` 判别式（一个原语，N 场景）

封闭的 type 集合（`deploy_contract.DEPLOY_TYPES`，未知 type 直接拒）。每个 type 声明它的
`accepted_forms`（接受哪些 `version_ref` 形态 = 矩阵那一行）+ alias 槽；`env` 由 type 派生，门控由 env 派生：

| type | 派生 env | alias 槽 | 接受的 version_ref 形态 |
|------|---------|---------|--------------------------|
| `staging` | staging | — | **仅 release tag**（`vX.Y.Z`；同 prod）|
| `prod` | prod | — | **仅 release tag**（`vX.Y.Z`）|
| `preview` | preview | 由 `version_ref` 派生 | `branch`（`main` → `preview/branch`）或 `pr`（`pr-<N>` / `1..999999` → `preview/pr`）|
| `preview/branch` | preview | `branch-<name>`（默认 `main`）| branch |
| `preview/pr` | preview | `pr-<N>` | PR 号 |

**四种正交、两两不相交的 `version_ref` 形态**（`common.deploy.git_refs.classify_ref`）：
1. `branch`：`\Amain\Z`
2. `tag`：`\Av\d+\.\d+\.\d+\Z`
3. `pr`：`\A(?:pr-([1-9]\d*)|([1-9]\d{0,5}))\Z`（至多 6 位正整数，永不与 7–40 位十六进制 SHA 重叠）
4. `sha`：`\A[0-9a-fA-F]{7,40}\Z`

**三条框架护栏（与业务无关，保持稳定）**：
1. **type 选策略/配置，不是内嵌值的扁平枚举**：外层只传正交的 `preview` / `staging` / `prod`，由 `resolve_deploy_type_for_ref(type, version_ref)` 在控制面派生 `preview/branch` 或 `preview/pr`。
2. **公共内核 + per-type 配置**：入口 resolve `type → spec` 一次，并按 `ServiceSpec.artifact_source`（`"infra2"` vs `"app"`，与 `iac_pinned` 解耦）分派；控制面缺省自动推导 `iac_ref`（`staging`/`prod` 取最新 `vX.Y.Z` release tag，`preview` 取 `main`）与 `domain`（`infra_domain()`）。`deploy_v2`、`steps.app_rollout` 与 `steps.preview_slot` 均收敛为 `Options` / `Deps` 参数对象（`<= 6` 参数，拒绝平铺关键字参数）。
3. **fail-closed by construction**：未知 type 拒；形态不匹配当场拒；`artifact_source="infra2"` 在 `staging`/`prod` 只接受单个 ref（`version_ref` 与 `iac_ref` 冲突即拒）；绝不让"参数全空"隐式触发未声明的部署类型。

**version 寻址语义（已落地，不再是 TBD）**：`version_ref` 按 `type` 解释——preview/pr 是 PR 号（`resolve_pr` →
PR head 镜像）；preview/branch 接受分支（默认 main）；staging 与 prod 是 release tag（拉长期保留的 `:vX.Y.Z`，且默认对齐 `harness/repos.yaml`）。`image_ref` 由**形态**决定（code→短 sha、release→tag），
不由 type 决定。`make_target` 仍接收**已解析的 40-hex sha**作为身份；多态的 `version_ref` 在上一层 `deploy_v2` 解析。

### 4.7.2 完备性论证（为什么这 4 轴足够，平台服务无需新轴）

**命题**：坐标 `(service, type, version_ref, iac_ref)` 足以表达本仓库里的**每一次部署**——app 与平台服务都不需要第五个轴。

**关键引理 —— `iac_ref` 钉死「怎么部署」的一切**：给定一个 infra2 commit，该 commit 完全确定每个服务的
compose、env、secret 路径、**外部镜像 tag**、Traefik 路由 label、多容器编排。即「HOW」全在 `iac_ref` 里。

**于是四轴各管一件正交的事**：

| 轴 | 它定 | app (`artifact_source="app"`) | 平台服务 (`artifact_source="infra2"`) |
|----|------|-------------------------------|----------------------------------------|
| `iac_ref` | **HOW**（IaC：compose/env/secret/镜像 pin/路由；缺省由控制面推导）| infra2 commit / release tag | 同单一坐标（与 `version_ref` 等价）|
| `service` | **WHICH**（部署哪个已注册服务）| `finance_report/app` / `truealpha/app` / `truealpha/data_engine` | `platform/redis` / `platform/todo` … |
| `type` | **哪种 env 制度**（`staging` / `prod` / `preview`）| 3 种正交类型 | `staging` / `prod`（已注册 preview 者含 `preview`）|
| `version_ref` | **哪个制品版本**（或 preview 槽）| 代码面（PR / `main` / tag / SHA）| 对 `staging`/`prod` 即单一 infra2 release tag；对 `preview` 为 preview 槽 |

**∴ 任一次部署 = 这个正交坐标里的一个点。** 平台服务（`artifact_source="infra2"`）在 `staging`/`prod` 只需传 `version_ref`（不与 `iac_ref` 冲突）；`truealpha/data_engine`虽由 `iac_pinned` runner 调度，但因 `artifact_source="app"` 而遵循 App 制品语义，外层不再需要写 `pinned_ref == iac_ref` 特判。

> **实现注**：`DeployOptions` 与 `DeployDeps` 收拢了 `deploy_v2` 的策略开关与注入依赖，调用方省略 `iac_ref` 或 `domain` 时由控制面统一派生。

**反例排查（之前扫描标的「gap」其实都不是坐标 gap，全在 `iac_ref` 或 per-service deployer 里）**：

| 担心的「gap」 | 实际归属（非坐标轴）|
|---------------|--------------------|
| 平台服务无 code version | `version_ref` 为空；制品由 `iac_ref` 钉死 |
| `secret_key` / vault 路径 | 内容由 IaC（`iac_ref`）+ per-service deployer 定；路径名的目标（§4.8，#2245）是由 `instance_names()` 从 `(app, env)` 或 `(app, alias)` 派生 |
| openpanel 自带 op-ch，版本 ≠ 平台 clickhouse | 两个镜像 tag 各 pin 在各自 compose（`iac_ref`）；坐标只选「部署 openpanel 这个服务」|
| s3 双端点 / SSO 路由 label | compose 里的 Traefik label（`iac_ref`）|
| 多容器编排 | 服务 compose（`iac_ref`）|

**结论**：坐标和当前实现均已完备，不需要第五轴：

1. **registry**：app 显式登记；所有非 app 服务从 `common.core.registry` 派生为 `iac_pinned`
   `ServiceSpec`（`prod_only` / `web_facing` 不手抄）。App 的跨仓库镜像 artifact
   依赖也登记在 `ServiceSpec.image_repositories`，由 deploy 前门统一执行。
2. **routing**：`deploy_v2` 按 `service` 分派后端——app → `deploy_primitive` / `preview_lifecycle`；
   `iac_pinned` → iac_runner `/deploy`。
3. **execution**：平台后端复用现有 iac_runner/Deployer 路径，不在 deploy_v2 里重写 Context-coupled sync 逻辑。

<a id="instance-names"></a>
### 4.8 Instance names: one App row, one function (#2245)

**Status (2026-12-03): partly built.** Slice 1 of #2245 wrote this section. Slice 2 adds the table `apps:` and `common/deploy/instance_names.py`, and proves that each derived name equals the live name. Slices 3 and 4 move the readers. Until slice 3 merges, each name keeps the source that the column "Source today" names.

**Rule.** On staging and production, `(app, env)` names one instance. On preview, `(app, alias)` names one instance (`alias` is `pr-<N>` or `branch-<name>`, §4.6). `version_ref` selects only the image tag, and `iac_ref` selects only the IaC commit (§4.7). Neither is part of a name. Thus two SDK lines are two Apps (`todo_v4_14`, `todo_v4_15`), not two versions of one App (`platform.canary_todo` §1A).

One function, `instance_names(app, env, alias)`, gives every name of an instance from its App row. After slice 3, no other code writes an instance name. §4.7.2 places names in `iac_ref` and the deployer of each service. That stays true for what a deploy runs. The name of each thing comes from this function.

**Measured state** at `origin/main` ee006fd2 (2026-12-03T16:25:34+08:00): one instance has 31 names. Nine names come from nine different functions. Eleven names are registered by hand. Eleven names are hard-coded. A new App needs entries in nine places (#2245 lists them).

#### 4.8.1 The App row

The table `apps:` in `harness/repos.yaml` holds one row for each App. A row holds these inputs and nothing more:

| Input | Required | Meaning | `finance_report` | `todo_v4_15` |
|---|---|---|---|---|
| `id` | yes | The App id (rules below). The key of the main service is `<id>/app`. | `finance_report` | `todo_v4_15` |
| `repository`, `path` | yes | The id of a row of `repositories:`, and the App directory in that repository. infra2 reads the App manifests in this directory at the release tag. | `finance-report`, `.` | `infra2-sdk`, `canary/todo` |
| `stores` | yes | Each data store that the App uses (`postgres`, `redis`), and its place: `own` (a container of the App) or `shared` (a database and role on the platform Postgres of the environment; a key prefix on the platform Redis). A store that is not listed is not used. | `postgres: own`, `redis: own` | `postgres: shared`, `redis: shared` |
| `images` | yes | The image repositories that the App release builds. The App repository owns these names, so infra2 reads them and does not derive them. | `finance_report-backend`, `finance_report-frontend` | `infra2-canary-todo` |
| `companions` | no | The other services of the App, deployed with the main service at the same release. The key of each is `<id>/<service>`. | none | none |
| `release_line` | no | The release tags that the App deploys. Default: each tag `vX.Y.Z`. A value `vX.Y` accepts only tags `vX.Y.Z`. | default | `v4.15` |
| `host` | no | The host label and the domain. Default: label `<id-dash>`, domain the platform domain. | label `report` | default |

`<id-dash>` is the App id with each `_` replaced by `-`. The coordinate adds two values: `env` (from the deploy type) and `alias` (preview only). The function needs no other information.

**Rules for an App row.** They make each name in §4.8.2 unique:

1. The id pattern is `[a-z][a-z0-9_]*`.
2. No App id is a prefix of another App id at a `_` boundary. This stops these collisions: App `x_staging` in production and App `x` on staging (same host and bucket); App `x_pr_7` and the preview `pr-7` of App `x`; App `finance` with component `report-backend` and App `finance_report` with component `backend` (same telemetry, probe and router names). It also stops an App `todo` next to the Canary Apps `todo_v4_14` and `todo_v4_15`.
3. An App id is not `platform` or `bootstrap` (the Dokploy and Vault projects of infra2) and does not start with `platform_` or `bootstrap_` (for example `platform_canary` would get the bucket `platform-canary` of `platform/todo`). It is not the name of a database of a platform service.
4. A host label (the `host` label of the row, else `<id-dash>`) does not end in `-staging` or `-branch`, and does not contain `-pr-` or `-branch-`. So no label plus an environment suffix equals another label plus a suffix: App `report_staging` (production host `report-staging`) and App `report_branch` (staging host `report-branch-staging`, the preview `branch-staging` of `report`) are refused. Each label is unique, and is not a label that a platform service routes on any environment (its `subdomain` in `common/core/registry.py`, `SERVICE_SUBDOMAINS` and `OTEL_INGEST_SUBDOMAIN` in `common/core/environ.py`, and the `Host()` rules of `platform/*/compose.yaml`; for example `openpanel`, `prefect`, and `todo-v4-15` while the slot of `platform/todo` routes it).
5. A companion is not `app`, `postgres`, `redis` or `preview`. A component is not `postgres`, `redis` or `preview-db`, and does not end in `vault-agent`.

#### 4.8.2 The name table

`<sfx>` is the environment suffix: empty on production, `-staging` on staging, `-<alias>` on preview. `<component>` is a service of a compose file of the App. `<venv>` is `production` or `staging`; a preview reads the `staging` Vault path (§4.4). `<service>` is `app` or a companion. `<store>` is `postgres` or `redis`.

| Name | Formula | `finance_report`, staging, today | `todo_v4_15`, staging, target | Source today |
|---|---|---|---|---|
| Service key | `<id>/<service>` | `finance_report/app` | `todo_v4_15/app` | hand (`SERVICES`, `common/deploy/contract.py`) |
| Dokploy project, environment, compose | project `<id>`, environment `production`, `staging` or `preview` (`PREVIEW_ENVIRONMENT`), compose `<service>`; infra2 looks up the compose id | compose id `A6V-hbJlgHMwgPDoTDnhH` | lookup | hard-coded (`common/deploy/env_config.py` `_ENVIRONMENTS`, `_APP_COMPOSE_OVERRIDES`) |
| Preview compose | `<id-dash>-preview-<alias>` | `finance-report-preview-pr-<N>` | `todo-v4-15-preview-pr-<N>` | hand (`slug_prefix` in `env_config.py` `_PREVIEW_SERVICE_CONFIGS`) |
| Container | `<id>-<component><sfx>` | `finance_report-backend-staging` | `todo_v4_15-app-staging` | hard-coded (each `compose.yaml`; `common/deploy/host_hygiene_schedule.py`) |
| Vault Agent container | `<id>-<service>-vault-agent<sfx>`; for an `own` store `<id>-<store>-vault-agent<sfx>` | `finance_report-app-vault-agent-staging`, `finance_report-postgres-vault-agent-staging` | `todo_v4_15-app-vault-agent-staging` | hard-coded (`x-infra2.vault.name` of each App `compose.yaml`), hand copy (`SecretsFacet` in each `deploy.py`); derived for stores (`stack_preset_facts.py`) |
| Preview database container | `<id>-preview-db<sfx>` (a named volume; §4.6) | `finance_report-preview-db-pr-<N>` | `todo_v4_15-preview-db-pr-<N>` | hard-coded (`x-infra2` preview `db_container` of each App `compose.yaml`) |
| Host | `<label><sfx>.<domain>` | `report-staging.zitian.party` | `todo-v4-15-staging.zitian.party` | hard-coded (each compose `Host()` rule); hand (`base_subdomain`, `PublicRouteFacet`, `_PREVIEW_SERVICE_CONFIGS`, `env_config.py` URLs, `harness/repos.yaml` `health`) |
| Traefik router | `<id-dash>-<route><sfx>` | `finance-report-api-staging` | `todo-v4-15-web-staging` | hard-coded (each `compose.yaml`) |
| Store service key, Vault path, probe (`own`; staging and production only) | `<id>/<store>`; `<id>/<venv>/<store>`; `<id-dash>-<store>-tcp` | `finance_report/postgres`; `finance_report/staging/postgres`; `finance-report-postgres-tcp` | none (`shared`) | derived (`common/core/stack_preset_facts.py`) |
| Data path (`own` store, or a companion with its own data; staging and production only) | `/data/<id>/<store><sfx>`; `/data/<id>/<service><sfx>` | `/data/finance_report/postgres-staging` | none (`shared`) | derived (`stack_preset_facts.py`, `Deployer.data_path_for_env`; a `DATA_PATH` in the environment wins) |
| Database, role (staging and production only) | `own`: database `<id>` in container `<id>-postgres<sfx>`; the role is in the App manifest (`DATABASE_URL`), not a name of infra2. `shared`: database `<id>` and role `<id>_app` on the platform Postgres of the environment | `finance_report` | `todo_v4_15`, `todo_v4_15_app` | hard-coded (`01.postgres/compose.yaml`), hand (`platform/30.todo/slots.yaml`) |
| Redis (staging and production only) | `own`: container `<id>-redis<sfx>`; `shared`: key prefix `<id>:` | `finance_report-redis-staging` | prefix `todo_v4_15:` | hard-coded |
| Vault path | `<id>/<venv>/<service>` | `finance_report/staging/app` | `todo_v4_15/staging/app` | derived (`vault_path`, `common/security/backends.py`) |
| Vault policy, AppRole | `<id>-<venv>-<service>` | `finance_report-staging-app` | `todo_v4_15-staging-app` | derived (`policy_name`), hand (`common/security/registry.py` `SERVICES`) |
| Preview secrets identity | `<id>/preview` | `finance_report/preview` | `todo_v4_15/preview` | hand (`SecretsFacet` in each `deploy.py`) |
| S3 bucket | `<id-dash><sfx>`; a preview uses the staging bucket | `finance-report-staging` | `todo-v4-15-staging` | hand (each `deploy.py`) |
| Telemetry `service.name` | `<id-dash>-<component>`, for each component that exports | `finance-report-backend`, `finance-report-worker`, `finance-report-frontend` | `todo-v4-15-app` | hand (`identity_service_name`, `worker_identity_service_name`) |
| Telemetry `infra.service.id`, `deployment.environment.name` | `<id>/<service>`; `<venv>` or `<alias>` | `finance_report/app`, `staging` | `todo_v4_15/app`, `staging` | derived (`ServiceIdentity`, §4.5) |
| Alert match, dashboard filter | generated from `service.name` | `finance-report-backend` | `todo-v4-15-app` | hard-coded (`alert_rules.json`, `dashboard.json`) |
| Probe | `<id-dash>-<component>-<kind>` | `finance-report-backend-http` | `todo-v4-15-app-status` | hand (probe facets in each `deploy.py`; `todo-canary-status`) |
| Public route probe, watchdog signal | `<id-dash>-<route>-public-route`; `<venv>.<id-dash>-<route>.public-route` | `finance-report-api-public-route`; `staging.finance-report-api.public-route` | `todo-v4-15-web-public-route` | hand (`PublicRouteFacet`; `docs/ssot/watchdog-signals.yaml`) |
| Check name in a stage record | `<id>/<service>:<check>` | `finance_report/app:staging_gate` | `todo_v4_15/app:staging_gate` | hand (the `service` field of the App manifest, `common/deploy/stage_hooks.py`) |
| App manifests | `<path>/runtime-hooks.manifest.json`, `<path>/env.manifest.json` at the release tag | `runtime-hooks.manifest.json` | `canary/todo/runtime-hooks.manifest.json` | hard-coded at the repository root (`common/deploy/app_contract.py` `APP_HOOKS_MANIFEST_PATH`) |

**Check names and the manifest `service` field (target).** infra2 names a check from the App row, not from the `service` field of the App manifest. infra2 refuses a manifest whose `service` differs from the key of the row. One exception: a row with id `<family>_vX_Y` and release line `vX.Y` also accepts `<family>/app`, because one manifest serves each line of that family (rule 2 forbids an App id `<family>`). The service key reaches the code as `INFRA_SERVICE_ID`. `ServiceIdentity.deploy_env()` (`common/core/service_identity.py`) sets it in the compose environment. `build_hook_env` (`common/deploy/stage_hooks.py`) puts it in the environment of each hook row, as it puts `APP_VERSION_REF`. A container gets it when its code reads it: today the Canary containers (`platform/30.todo/compose.yaml`, `preview.compose.yaml`). The SDK Canary still reads `CANARY_SERVICE_ID` and passes the literal `--service platform/todo` to its gates until the next SDK 4.15.x patch (#2239 slice 2).

#### 4.8.3 Exceptions

A live name that differs from its formula is an exception. The exception table pins the live value. Slice 2 adds the table and its test. A new App has no exception, and the Canary Apps have none.

| App | Name | Live value | Formula value |
|---|---|---|---|
| `finance_report` | S3 bucket, production | `statements` | `finance-report` |
| `finance_report` | telemetry `service.name` of component `prefect-worker` | `finance-report-worker` | `finance-report-prefect-worker` |
| `truealpha` | host, production | `truealpha.club` (the bare product domain) | `truealpha.truealpha.club` |
| `truealpha` | S3 bucket | `truealpha-raw` | `truealpha<sfx>` |
| `truealpha` | telemetry `service.name` of component `llm` (the only component that exports) | `truealpha-app` | `truealpha-llm` |
| `truealpha` | telemetry `service.name` of components `dagster-daemon` and `dagster-code-server` (companion `data_engine`) | `truealpha-data-engine` | `truealpha-dagster-daemon`, `truealpha-dagster-code-server` |
| `truealpha` | data path of companion `data_engine` | `/data/truealpha/dagster<sfx>` | `/data/truealpha/data_engine<sfx>` |
| `truealpha` | Vault Agent container of companion `data_engine` | `truealpha-data-engine-vault-agent<sfx>` | `truealpha-data_engine-vault-agent<sfx>` |

Slice 2 measures each name of `finance_report/app`, `truealpha/app` and `truealpha/data_engine` in each file that holds it, and adds each difference to this table.

#### 4.8.4 Proof

| Behavior | Test | State |
|---|---|---|
| `instance_names()` gives each name of `finance_report/app`, `truealpha/app` and `truealpha/data_engine` equal to the value in each file that holds it today, on staging, production and preview. Four names have no second holder today: the Vault path and policy (`instance_names()` calls `vault_path` and `policy_name`), the check name (the App manifest holds it), and `env.manifest.json` (no reader in infra2). Slice 3 makes the readers use these names. | `common/tests/test_instance_names.py::test_each_derived_name_equals_the_live_name` | built |
| The test fails when one exception row is removed, and when an exception equals its formula value. | `common/tests/test_instance_names.py::test_each_exception_is_needed` | built |
| The App table refuses a row that breaks a rule of §4.8.1. Each of the five rules has one test case that fails it (for example `finance`, `platform_canary`, `report_staging`, `openpanel`, a companion `postgres`). | `common/tests/test_instance_names.py::test_a_row_that_breaks_a_rule_is_refused` | built |
| A test adds one App row and gets all its names with no other edit. The compose file of an App stays a file until #1822 compiles it. | slice 3 of #2245 | not built |
| The App path makes the `shared` stores of a row: database, role and its password in Vault, Redis key prefix, bucket and its credentials. | slice 5 of #2239 | not built |

---

## 5. 迭代速度对比

各环境的触发频率见 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases)。

---

## 6. 配置示例

### 6.1 Finance Report Staging 环境

```bash
# Dokploy Environment 配置 (staging)
# DATA_PATH 不设：Deployer.data_path_for_env 给出 /data/finance_report/postgres-staging 与 /data/finance_report/redis-staging
ENV_SUFFIX=-staging
ENV_DOMAIN_SUFFIX=-staging

# Vault 密钥路径
secret/data/finance_report/staging/app/DATABASE_URL
secret/data/finance_report/staging/app/S3_BUCKET
```

### 6.2 Finance Report Production 环境

```bash
# Dokploy Environment 配置 (production)
# DATA_PATH 不设：Deployer.data_path_for_env 给出 /data/finance_report/postgres 与 /data/finance_report/redis
# ENV_SUFFIX 留空
# ENV_DOMAIN_SUFFIX 留空

# Vault 密钥路径
secret/data/finance_report/production/app/DATABASE_URL
secret/data/finance_report/production/app/S3_BUCKET
```

---

## 7. 验证与测试 (The Proof)

| 行为描述 | 验证方式 / 测试锚点 | 状态 |
|----------|---------------------|------|
| **四轴部署原语与环境矩阵契约** | `common/tests/test_deploy_contract.py`, `common/tests/test_reconcile_iac_inputs.py` | ✅ Automated |
| **服务身份与 `GIT_COMMIT_SHA` 签发契约** | `common/tests/test_identity_contract.py` | ✅ Automated |
| **环境后缀与数据路径隔离** | `common/tests/test_env_isolation.py`, `common/tests/test_deploy_env_config.py` | ✅ Automated |

```bash
# 运行时验证域名与版本隔离
curl -fsS https://report-pr-123.zitian.party/api/health
curl -fsS https://report-staging.zitian.party/api/health
curl -fsS https://report.zitian.party/api/health

# 验证 Preview PR 栈一键拉起与拆除
python -m tools.deploy_v2 \
  --service finance_report/app \
  --type preview/pr \
  --version-ref 123 \
  --iac-ref main \
  --domain zitian.party
```

