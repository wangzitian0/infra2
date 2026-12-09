# 环境模型 SSOT (Environment Architecture)

> **SSOT Key**: `core.environments`  
> **核心定义**: 本文只定义环境。交付阶段、阶段记录与变更种类见 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases)。
> - **无状态执行器**：本地开发工作站、GitHub PR CI 虚拟机、宿主机 IaC Runner 仅负责代码测试与编排触发，不持有应用持久化状态。

## 1. 真理来源 (The Source)

| Fact | Upstream |
|---|---|
| Deploy environments and the regime of each: compose, suffix, URL, data default, gates | `common/deploy/env_config.py` (`ENVIRONMENTS`, `EnvConfig`) |
| `ENV_SUFFIX`, `ENV_DOMAIN_SUFFIX`, `DATA_PATH` | `common/core/environ.py` (`get_env`) |
| Data path and Vault path of a platform service | `common/deploy/deployer.py` (`Deployer.data_path_for_env`), `common/core/stack_preset_facts.py`, `common/security/backends.py` (`vault_path`) |
| Each name of an App instance | `common/deploy/instance_names.py` (§4.8) |
| `API_RATE_LIMIT_REQUESTS` of `finance_report/app` in each environment | `finance_report/finance_report/10.app/deploy.py` |
| Backup and restore of each environment | [`ops.recovery.md`](./ops.recovery.md) |

## 4. 环境隔离策略

<a id="telemetry-identity"></a>
### 4.5 遥测标识隔离 (Telemetry identity)

`common/core/service_identity.py` (`ServiceIdentity`) issues these fields:

| 语义 | canonical 字段 | 示例 |
|------|----------------|------|
| 服务坐标 | `infra.service.id` / `service.namespace` / `service.name` | `finance_report/app` / `finance-report` / `finance-report-backend` |
| 运行组件 | `infra.component` | `backend` / `worker` / `vault-agent` |
| 环境别名 | `deployment.environment.name` | `production` / `staging` / `branch-main` |
| 应用版本 | `service.version` | immutable image tag 或 commit SHA |
| IaC 版本 | `infra.iac.ref` | exact 40-character infra2 commit SHA |
| 契约所有权 | `infra.identity.schema=v1`, `infra.managed_by=infra2` | 固定值 |

- Apps and the Vault Agent use only the issued values. They do not make an identity from a secret or from a default value.
- Queries and alerts use `deployment.environment.name`. During the migration, the deploy also writes the legacy key `deployment.environment`.

<a id="commit-identity"></a>
#### 4.5.1 Commit identity contract (#1211)

The table is the contract of `GIT_COMMIT_SHA`. `common/tests/test_identity_contract.py` parses it.

| Class | Services | Compose value | Value in the container | Issued by | Reader |
|---|---|---|---|---|---|
| `platform` | `platform/alerting`, `platform/todo` | `${INFRA_IAC_REF:-unknown}` | The full 40-hex infra2 SHA of the deploy. It is `unknown` when the deploy issues no ref. | `common/deploy/sync_pipeline.py`, `common/core/service_identity.py` | The Canary Todo page (infra2-sdk, canary/todo/app.py) shows the first 7 characters. `platform/30.todo/probe_health.py` compares its `git_sha` with the deployed commit in the staging gate. `platform/alerting` has no reader. |
| `app` | `finance_report/app`, `todo_v4_15/app`, `truealpha/app`, `truealpha/data_engine` | `${GIT_COMMIT_SHA:-unknown}` | The image tag. It is a release tag such as `v0.1.74`, or a 7-hex short SHA for a Preview of App `main` or of a commit on App `main`. | `common/deploy/steps/app_rollout.py`, `common/deploy/steps/preview_slot.py` | The `git_sha` and `version` fields of the app health payload. The `finance_report/app` preview readiness probe compares them with the image tag (`common/deploy/steps/preview_slot.py`, `common/deploy/env_config.py`). |

Senders without an SDK make the same resource with `ServiceIdentity.otel_resource_attributes()`: `common/observability/observability_roundtrip_probe.py` and `common/observability/delivery_board.py`.

<a id="manual-deploy-targets"></a>
### 4.6 部署目标与触发 (Deploy targets & triggers)

- Triggers: [`ops.pipeline.md`](./ops.pipeline.md) and the skill `release-train`.
- Preview versions: App `main` or one commit on App `main`, both in the slot `branch-main` (`DEPLOY_TYPES` in `common/deploy/contract.py`).
- Preview aliases (`<kind>-<value>`): `common/deploy/env_config.py` (`preview_alias`).
- Preview stack, its database and its teardown: `common/deploy/steps/preview_slot.py`.

<a id="deploy-v2-contract"></a>
### 4.7 部署原语契约 (deploy_v2 — 坐标 `(service, type, version_ref, iac_ref)`)

- Coordinate, deploy types and predicates: `common/deploy/contract.py` (`DEPLOY_TYPES`, `ServiceSpec`).
- Forms of a `version_ref`: `common/deploy/git_refs.py` (`classify_ref`).
- Staging-first gate: `EnvConfig.requires_staging_first` (`common/deploy/env_config.py`).
- Data-lane red lines: `common/deploy/preflight.py` (`enforce_data_lane_red_lines`).
- Entry point: `python -m tools.deploy_v2 --help`.

### 4.7.2 完备性论证（为什么这 4 轴足够，平台服务无需新轴）

Platform services: `ServiceSpec.iac_pinned` and `ServiceSpec.artifact_source` (`common/deploy/contract.py`).

<a id="instance-names"></a>
### 4.8 Instance names: one App row, one function (#2245)

The table `apps:` in `harness/apps.yaml` holds one row for each App. `instance_names()` (`common/deploy/instance_names.py`) gives each name of an instance from its row.

#### 4.8.1 The App row

Inputs: `AppRow`. Rules 1 to 5: `validate_rows()`. Both are in `common/deploy/instance_names.py`.

#### 4.8.2 The name table

Formulas: the methods of `InstanceNames` (`common/deploy/instance_names.py`).

#### 4.8.3 Exceptions

Live names that differ from their formula: `EXCEPTIONS` (`common/deploy/instance_names.py`).

## 7. 验证与测试 (The Proof)

| 行为描述 | 验证方式 / 测试锚点 | 状态 |
|----------|---------------------|------|
| **四轴部署原语与环境矩阵契约** | `common/tests/test_deploy_contract.py`, `common/tests/test_reconcile_iac_inputs.py` | ✅ Automated |
| **服务身份与 `GIT_COMMIT_SHA` 签发契约** | `common/tests/test_identity_contract.py` | ✅ Automated |
| **环境后缀与数据路径隔离** | `common/tests/test_env_isolation.py`, `common/tests/test_deploy_env_config.py` | ✅ Automated |
| **App 实例名称与例外** | `common/tests/test_instance_names.py` | ✅ Automated |
| **遥测标识字段** | `common/tests/test_observability_roundtrip_probe.py` | ✅ Automated |
