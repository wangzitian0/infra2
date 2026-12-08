# OpenPanel SSOT

> **SSOT Key**: `platform.openpanel`
> **核心定义**：OpenPanel 是一款开源产品分析平台。其在 Dokploy 中的部署复用共享的 PostgreSQL（配置/账户）与 Redis（队列/缓存），但运行**专属、版本匹配的 ClickHouse**（事件存储），并与 Vault 集成以确保密钥安全。

## 1. 真理来源 (The Source)

- Image contract, start order, `/api` routing and the reason for the dedicated ClickHouse `op-ch`: the header comment and the services of [`platform/24.openpanel/compose.yaml`](../../platform/24.openpanel/compose.yaml).
- Deployer, the `openpanel` Postgres database and the probes: [`platform/24.openpanel/deploy.py`](../../platform/24.openpanel/deploy.py). Runtime secrets and their sources: [`platform/24.openpanel/env.manifest.json`](../../platform/24.openpanel/env.manifest.json).
- Client ID of each App and environment, and the `OPENPANEL_*` variables of a deploy: `APP_OPENPANEL_CLIENTS` and `openpanel_env` in `common/observability/openpanel.py`.
- Event API of an App: `track_event` (backend) and `openpanel_script_snippet` (browser, `op1.js`) in infra2-sdk `infra2_sdk.telemetry`. A Next.js App uses `@openpanel/nextjs`.

## 3. 设计约束 (Dos & Don'ts)

- Model B: an App separates its environments by OpenPanel project and client ID, not by OpenPanel instance.
- Do not connect OpenPanel to the shared `platform-clickhouse`. SigNoz owns it, and its ClickHouse version does not agree with the version that OpenPanel needs. Use the dedicated `op-ch`.
- **禁止在 compose 中包含明文密码**：所有账号密码、API Token 必须流经 Vault 并在运行时渲染。
- **禁止跳过 op-api 迁移或省略 /api 路径剥离**：前者导致空 schema，后者导致 `op-api` 找不到 `/api/*` 路由返回 404。
- Do not send OpenPanel events from a periodic health probe of an App or of Canary Todo. The probe `openpanel-roundtrip` is the one continuous write-and-query check of OpenPanel (SOP-004).
- The frontend sends page views and user actions. The backend sends the business facts of the server. Do not send one action from both.
- Each event carries `service`. The SDK does not add it: give it in each call (a property of `track_event`, the `service` argument of `openpanel_script_snippet`).

## 4. 标准操作程序 (Playbooks)

- **SOP-001 首次部署**: `python -m tools.deploy_v2 --help`. Status: `DEPLOY_ENV=<env> invoke openpanel.shared.status`. **首次登录**：临时将 `ALLOW_REGISTRATION` 设为 `true`（compose `environment:`）以创建第一个管理员账号，建号后改回 `false` 并重启 `op-api`，关闭公开注册。
- **SOP-002 数据库迁移与重置** (manual): reset the `openpanel` database in `platform-postgres` and in `op-ch`, or delete the `op-ch` data directory (its volume in `compose.yaml`). Then start the containers again. `op-api` applies the migrations when it starts. In production, this is a production change (Root section `Production reservation`).
- **SOP-003 应用接入**: current: infra2 keeps the client ID of each App and environment by hand in `APP_OPENPANEL_CLIENTS`; target: the App publishes it in its SDK manifest, and infra2 reads it (Standing decisions D1, Workspace tier).
- **SOP-004 查询分析数据**: the query CLI is in the finance_report repository, file `common/observability/openpanel_query.py`. Traces and logs: [`ops.observability.md`](./ops.observability.md). The probe `openpanel-roundtrip` (`platform/24.openpanel/deploy.py`, `common/observability/observability_roundtrip_probe.py`) proves the ingest and storage path only.
- **SOP-005 查询通道 — MCP**: the OpenPanel MCP reads events and sends `/track` events. It cannot make a funnel or a dashboard. Its token is base64(`clientId:clientSecret`) of a `read` or `root` client (OpenPanel: Settings → API Clients). A `write` client cannot use MCP. SigNoz has its own MCP server, `SigNoz/signoz-mcp-server`.
- **SOP-006 基线 funnel + 事件板**: OpenPanel has no write API for funnels and dashboards. In the OpenPanel UI, in the project of each environment, make each funnel and the events board of `finance_report/finance_report/observability/openpanel_analytics.json`. `invoke fr-observability.shared.print-openpanel-analytics` validates and prints that file. Verify: run one real upload-to-report flow, and make sure that each funnel step has a count.
- The tokens of SOP-004 and SOP-005 are operator credentials, not runtime secrets of OpenPanel. Keep them in 1Password (vault `Infra2`). Do not write them into Vault by hand ([`bootstrap.vars_and_secrets.md`](./bootstrap.vars_and_secrets.md) §1.4).

## 5. 验证与测试 (The Proof)

- `common/tests/test_openpanel_clickhouse_files.py`
- The probes of `platform/24.openpanel/deploy.py`, and `DEPLOY_ENV=<env> invoke openpanel.shared.status`.
- The `openpanel` check of `tools/canary_verify.py` (`_evaluate_openpanel_pillar` in `common/observability/canary_verify.py`): the OpenPanel script of the Canary page, and one Canary event in `op-ch` on Staging.
