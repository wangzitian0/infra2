# 核心架构 SSOT

> **SSOT Key**: `core`
> **核心定义**: 定义基础设施的整体分层架构、环境隔离模型及模块间依赖关系。

## 1. 真理来源 (The Source)

| Fact | Upstream |
|---|---|
| Code layers: `infra2-sdk`, `common/`, `tools/` | [`core.harness.md` §5.3](./core.harness.md#53-code-layers) |
| Deploy layers: L1 Bootstrap, L2 Platform, L4 Apps | §2.3 |
| Domain packages of `common/` | [`common/README.md`](../../common/README.md) |
| Task loader | `tasks.py`, `tools/loader.py` |
| Environments and their isolation | [`core.environments.md`](./core.environments.md) |
| Variables, `.env.example` and `.env` | [`bootstrap.vars_and_secrets.md`](./bootstrap.vars_and_secrets.md) |
| Domains and routes | [`platform.domain.md`](./platform.domain.md) |

## 2. 架构模型

### 2.3 层级定义 {#层级定义}

| 层级 | 目录 | 职责 | 部署份数 |
|------|------|------|----------|
| **L1 Bootstrap** | `bootstrap/` | 启动集群，建立 Trust Anchor | 1 (Global) |
| **L2 Platform** | `platform/` | 提供公共服务 (SSO, DB) | 1 or N (Per-env) |
| **L4 Apps** | The stack directory of each App row of `harness/apps.yaml` | App deployers; the invoke task prefix of an App is `task_prefix` of its row | N (Per-env, preview) |

## 3. 设计约束 (Dos & Don'ts)

### ✅ 推荐模式 (Whitelist)

- **模式 A**: 上层模块只能依赖下层模块的**显式交付物**（Vault KV 或 Dokploy 环境变量），禁止隐式依赖。

### ⛔ 禁止模式 (Blacklist)

- **反模式 A**: **禁止** 循环依赖 (如 Bootstrap 依赖 Platform 层服务)。
- **反模式 B**: **禁止** 跨环境直接访问数据库 (如 Prod App 连 Staging DB)。

### 3.1 Repository dependency boundary

Rule: `AGENTS.md` section `Harness scope and precedence`, items 4 and 5. The deploy request of an App: `common/deploy/evidence.py` (`DeployRequest`).

## 4. 目录结构规范 {#4-目录结构规范}

Layout: the directories and their `README.md` files. The task loader `tools/loader.py` reads `deploy.py`, `shared_tasks.py` and `tasks.py` in each `<NN>.<service>/` directory.

## 5. 扩展与生成器契约 {#5-扩展与生成器契约}

- **单常驻监视进程**：新增常驻监视只能作为 `ResidentWatcher` 插件注册到 `common/observability/watchers/resident.py`（由 `platform-alerting-probes` 单进程承载），不得新建 sidecar 或独立 compose 服务；新增定时运维检查挂入 `.github/workflows/ops-checks.yml` 并声明 `# signal:`，目标清单与信号源自服务注册表（`common/core/registry.py`、`docs/ssot/watchdog-signals.yaml`、`tools/watchdog_consistency_audit.py`）。
- **Facet 单源派生**：服务级运维事实（探针、信号、备份、密钥）只声明在该服务 `deploy.py` 的 Facet 上并由 `common/core/registry.py` 派生，不得另建手工清单；凡无法由依赖计算而必须手写的清单，必须配可失败的守护检查。
- **生成器输入即配置**：`tools/gen_ssot_index.py` 由 [`MANIFEST.yaml`](./MANIFEST.yaml) 生成 [`docs/ssot/README.md`](./README.md)（改 MANIFEST，不改生成表）；`.github/workflows/infra-ci.yml` 的 `detect-changes` 将生成器输入文件视作配置而非纯文档（详见 `common/tests/test_docs_lint.py`）。

## 6. 验证与测试 (The Proof)

| 行为描述 | 测试文件 (Test Anchor) | 覆盖率 |
|----------|-----------------------|--------|
| **分层导入与边界守卫** | `common/tests/test_import_boundaries.py`, `common/tests/test_layer_coverage.py` | ✅ Critical |
| **DNS 规则一致性** | [`test_network.py`](https://github.com/wangzitian0/infra2/blob/main/e2e_regressions/tests/bootstrap/network_layer/test_network.py) | ✅ Critical |
| **SDK 契约采用** | `common/tests/test_sdk_contract_adoption.py` | ✅ Critical |
| **App 契约与部署边界** | `common/tests/test_app_contract.py` | ✅ Critical |
| **文档索引、引用与生成器漂移守护** | `common/tests/test_docs_lint.py` | ✅ Critical |
