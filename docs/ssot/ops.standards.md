# 运维标准 SSOT

> **SSOT Key**: `ops.standards`
> **Scope**: naming, labels, the defensive operation rules, and the resource rules of the shared host.

---

## 1. 命名与标签规范

- Names of each instance (container, Dokploy app, domain, database, bucket): `common/deploy/instance_names.py` (`instance_names()`).
- Service directories use the form `{nn}.{service}` (for example `01.postgres`, `10.authentik`).
- Service identity contract: `common/core/service_identity.py`. Compose label rules: `common/deploy/compose_rules.py`.
- 对外服务必须配置 Traefik labels（`traefik.enable`, router rule, entrypoints, tls）。
- 内部服务必须显式 `traefik.enable=false`，避免误暴露。
- `service_id/environment/component/severity/failure_domain` 可参与告警路由和去重；
  container ID、nonce、时间戳、错误详情只能放 annotations/log body，禁止成为 label。
- Docker 观察器无法唯一解析归属的旧容器必须标为 `infra/unregistered`，不得猜测归属。

---

## 3. 防御性运维守则 (Defensive Maintenance)

### Rule 3: 漂移检测优先 (Drift Detection First)
针对外部服务（Vault, Authentik），优先在部署前执行 `invoke <service>.shared.status` 或 Dokploy 健康检查，避免在运行期才暴露问题。
只读观测必须保留三态：“有数据”、“确认为空”、“观测失败/未知”。API、认证或
传输失败不得转成空集合后继续计算 drift；应使检测段失败，但不伪造 confirmed finding。

### Rule 4: 状态不一致协议 (State Discrepancy Protocol)
如果部署过程中出现“资源已存在/状态不一致”，禁止盲目重试。
- **步骤**：1. 查询 Dokploy 应用状态；2. `docker ps`/日志确认实际运行；3. 必要时手动清理。
- The daily GitHub audit classifies a Dokploy `error` record against the containers of the same unit: `common/observability/out_of_band_watchdog.py`.

### Rule 5: 传播冷却 (Cooldown Period)
在部署 DNS 或证书后，必须在健康检查前加入等待窗口（建议 60s+），以应对解析延迟。

### Rule 6: 镜像必须钉版本 (Pin Images)
platform compose 中的镜像禁止浮动 tag。至少钉具体版本，推荐钉 digest（`image: repo:tag@sha256:...`）。
The mechanical guard covers a bare `:latest` only: `common/deploy/compose_rules.py`. Review checks the other floating tags.

### Rule 7: Pre-deploy schema gate
- current: infra2 runs the schema gate before it replaces a container (`common.deploy.schema_gate`). It runs the SDK command `check-schema` in the image to deploy; its docstring names the module of each SDK line. Its exit codes and blocking cases are in that module. The rollback classes `A` and `C` are in infra2-sdk `src/infra2_sdk/_schema_gate.py`.
- schema declaration: an App declares `"schema_check"` in its own `runtime-hooks.manifest.json` (`resolve_schema_check_spec`). The `_SCHEMA_CHECK_SPECS` table in `common/deploy/schema_gate.py` is the fallback for releases without that declaration. A new App does not add a row to the table.
- raw SQL Apps: a `schema_check` with no `metadata` and no `alembic_config` names nothing to compare with the live database, so the deploy gate does not run for it (`SchemaCheckSpec.compares_live_schema`). From SDK 4.18.0 such an App judges its migrations by the catalog before and after them in its own CI (`check-schema --write-snapshot` and `--against`; infra2-sdk#428). Until it adopts 4.18 it has no catalog check: the SQL text scan that it ran judged 25 of 25 commits class A.
- first deploy: with no sidecar, `schema_gate.database_url_from_store` composes the URL from the service's own secret store, and the same check runs. A URL from another service's store stops the deploy.
- target: the App runs its own schema check as an App task (Standing decisions D1, Workspace tier).

### Rule 8: 写入非幂等禁止盲目重试与幂等键铁律 (Safe Retries & Idempotency)
网络抖动重试仅限幂等操作：
- **安全重试**：仅只读 GET 及具备状态收敛性质的幂等写（如 `compose.update` 覆盖声明）允许在 502/503/504 时退避重试。
- **禁止盲目重试**：所有创建、部署触发、资源删除（非幂等 POST/DELETE）在发生请求超时或无响应时，**严禁**盲目发起重试；若需重试，必须由客户端携带 `Idempotency-Key` 并在服务端做防重校验，杜绝幽灵重复部署。

---

## 4. 变量与密钥链条守则

- Static secrets: 1Password (`AGENTS.md`, section "Security and hard boundaries"). Runtime secrets: Vault.
- **滚动重启生效（Rolling Restart）**：密钥轮转不具备进程内存级零停机热加载能力，密码/凭据更新必须通过触发容器重建生效。

---

## 5. 资源治理 (Resource Governance)

单台 VPS 上 prod / staging / preview / playground 共存。**每个容器必须声明资源限额**。CI 不在本机（GitHub runner），不参与本机配额。

### 5.1 隔离原则

- 控制/平台面（Dokploy、Vault、SigNoz、Authentik、S3、Prefect）一份 + 逻辑租户；数据/工作负载面（app 容器 + 其逻辑库/bucket）per-(env×app) 隔离。

### 5.2 资源 tier

- staging 跑最低资源 tier。The `cpu_shares` value of each tier: `common/deploy/routing.py` `CPU_SHARES_BY_TIER`. Every deploy path passes it to compose as `TIER_CPU_SHARES`. Guard for memory limits: `tools/lint_compose_resource_limits.py`.
- **天花板必须设在观测峰值之上**——限到峰值以下会触发 OOM 重启循环,比不限更糟。
- **prod ≤ 50% 是封顶**,配 `mem_reservation` 保底;overcommit 允许,只要 reservation 之和 ≤ 整机。其余 tier 不设 reservation。
- 新增服务的 compose **必须**带 `mem_limit` + `cpu_shares`;禁止无限额服务上 prod。
