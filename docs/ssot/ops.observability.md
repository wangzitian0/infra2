# 可观测性 SSOT (采集 · 告警 · 报告)

> **SSOT Key**: `ops.obs`
> **Scope**: telemetry collection, alerts and reports of infra2, and the cadence tiers that separate alerts from reports.

## 1. 真理来源 (The Source)

| 维度 | 物理位置 (SSOT) |
|------|----------------|
| **采集 - 存储** | [platform/03.clickhouse](../../platform/03.clickhouse/) |
| **采集 - 应用** | [platform/11.signoz](../../platform/11.signoz/) |
| **告警 - 规则** | `common.observability_dashboards.ALERT_RULES_FILES` and `common/alerting/standard_rules.py`; loader `common.observability_dashboards.load_alert_definitions` |
| **告警 - 通知** | [platform/12.alerting](../../platform/12.alerting/) (bridge and in-band probe runner) |
| **带外 watchdog** | [`cloudflare/infra-watchdog`](../../cloudflare/infra-watchdog/), `.github/workflows/watchdog.yml`, `.github/workflows/ops-checks.yml` |
| **信号清单** | [`watchdog-signals.yaml`](watchdog-signals.yaml) |
| **报告 - 账本** | `common/observability/local_ledger.py`, `common/observability/ledger.py`, `tools/stability_report.py --daily`, `tools/watchdog_weekly_digest.py` (§6) |
| **看板入口** | `platform/21.portal`; Applications group: `common/observability/portal_apps.py` |

- App rules and dashboards: current: `common.observability_dashboards.ALERT_RULES_FILES` and `common.observability_dashboards.DASHBOARD_FILES` include App files that infra2 keeps; target: each App publishes them in its SDK manifest (Standing decisions D1, Workspace tier).
- Division of work between infra2 and the Apps: Standing decisions D1. Weight of gates and checks: Standing decisions D7 (shared rules).
- In-band 告警路径恒为:`component/app → OTLP Collector → SigNoz → platform/12.alerting → Feishu/Lark`。
- Group each metric and alert rule by service and environment. Do not calculate a success rate over all services together. Show a muted alert as muted, not as healthy.

### 1.1 分层职责与唯一报警层 (#901 / #902)

- Each failure class pages from one layer. The other layers only report it. Layers and map: `failure_classes` in [`watchdog-signals.yaml`](watchdog-signals.yaml). `tools/watchdog_consistency_audit.py` enforces the map.
- Out-of-band checks run outside the VPS. They send to Feishu directly, not through the bridge.
- Cloudflare budget, the Healthchecks.io dead-man check of the Worker cron, and the free-quota limits: [`cloudflare/infra-watchdog/README.md`](../../cloudflare/infra-watchdog/README.md) and `common/tests/test_cloudflare_watchdog_kv_budget.py`. A run over the budget is a design defect, not a reason to pay.
- Availability: the VPS counts each probe result. The Worker records only the edges of a VPS outage (§6).

## 2. 信号模型与时间尺度分层 (Signal model & cadence tiers)

**不变式**:
- **ALERT**(事件驱动)——**只在真故障时发**;cadence = `f(故障时间尺度)`。
- **REPORT**(时间驱动)——**周期性汇总**;cadence = 人的复盘节奏。
- **铁律:任何定时器发出的东西都是报告,绝不是告警。** 推论:**一份报告自身的成功送达,就是投递链路的自证**——无需单独的合成告警。

**分层(cadence = 1 / 故障时间尺度;每个 check 落且只落一档 = 它"在造成伤害前还能抓住"的最粗 cadence)**:

| 尺度 | 性质 | 干什么 |
|------|------|--------|
| **分钟级** | **告警** | 真 liveness / 写路径 / 公网 5xx / Vault sealed —— **分钟内伤用户的** |
| **小时级** | **告警** + **带外兜底** | 慢失效:证书/token 临期、备份新鲜度、路由创建能力;**整机失联** |
| **天级** | **报告** | **健康日报**(探针绿/红、今日 fire/resolve、备份新鲜度、drift/未发布增量)——**其送达即投递自证** |
| **月级** | **报告/演练** | **DR 全量恢复演练**(不可逆数据兜底)、凭据轮换审计、容量趋势、SLA 月度 rollup |

**横切不变式**:**≤小时 = 告警,≥天 = 报告;告警/报告的分界线就是"天"。** `common/observability/watchdog_audit.py` enforces the tiers.

## 3. 告警分级 (Severity)

| 等级 | 响应时效 | 定义 |
|------|----------|------|
| **P0 (Critical)** | 立即 (24x7) | 核心服务不可用 (Vault, SSO, DB Down) |
| **P1 (Error)** | 30分钟 | 部分功能受损，核心链路仍通 |
| **P2 (Warning)** | 工作日 | 资源使用率高，非关键错误 |

- `severity` label to level: `common.alerting.types.pager_level`. A push takes the highest level of its items: `common.observability.probes.group_severity`.
- Give each probe the level of the harm that its failure causes. If the failure loses data, use the level of that data loss.
- A cascade root must not have a lower level than a probe that it suppresses.
- Do not give P0 to a metric that changes for a short time only.

### 3.1 推送格式(#905)

- Fields, order, labels and level text: `common.alerting.types.PAGER_FIELDS`, `common.alerting.types.pager_level`, `common.alerting.types.since_text` and `common.alerting.types.format_time`.
- Card body, size limits and shrink order: `common.alerting.card.build_feishu_alert_card` and `common.alerting.card._shrink_plans`.
- Every push is a card. `common/tests/test_alerting.py::test_only_the_private_fallback_sends_text` fails on a new text sender.
- The Worker keeps a JavaScript copy in `cloudflare/infra-watchdog/worker.js`. `common/tests/test_cloudflare_watchdog.py` compares its render with the Python render.
- Text language: `common/tests/test_pager_format.py`. One condition has at most one pager: `conditions` in [`watchdog-signals.yaml`](watchdog-signals.yaml). Each page gets one RESOLVED card: `common/tests/test_alert_resolution.py`.

## 4. 采集 (Collection / OTLP)

### 4.1 架构与数据流

Components and ports: the `compose.yaml` files of `platform/03.clickhouse`, `platform/11.signoz` and `platform/12.alerting`. Send telemetry only by OTLP through the collector. Do not write to ClickHouse directly. Do not export secrets or personal data. Do not send the stdout of all containers to ClickHouse.

### 4.2 应用接入 OTLP

- The SDK owns the `OTEL_*` variable names and the start-up: `infra2_sdk.telemetry.Telemetry` and `infra2_sdk.service.init_service`. infra2 issues the values at deploy.
- One SigNoz instance serves all environments. `deployment.environment.name` separates them: [core.environments.md](core.environments.md) section 4.5. `GIT_COMMIT_SHA` of each service class: [core.environments.md](core.environments.md#commit-identity).
- `OTEL_SERVICE_NAME` of a service: `telemetry_service_name` of its Deployer (`common/deploy/deployer.py`). A compose file only references the issued values. `common/tests/compose_env.py` proves that each container gets them.

### 4.3 finance_report 接入(BE + 浏览器 FE,Infra-014)

Backend and browser settings: `finance_report/finance_report/10.app/compose.yaml`. The browser sends to the public ingest of §4.4.

### 4.4 公网浏览器 OTLP ingest:`otel.${INTERNAL_DOMAIN}`(Infra-014)

This domain is the one public surface of the collector. It has no bearer token. Design, CORS and abuse limits: [`platform/11.signoz/README.md`](../../platform/11.signoz/README.md).

### 4.5 查询 + synthetic round-trip(分钟级,采集自证)

- Query SigNoz: `python -m tools.diagnose --help`.
- Round-trip probes: `common/observability/observability_roundtrip_probe.py`. The canary log takes its resource from `common.observability.observability_roundtrip_probe._canary_resource`.
- Failure lanes and the never-green escalation: `common/observability/infra_probe_runner.py`.

### 4.5b Host and container pressure facts (one point per minute)

- These are facts, not alerts and not a report: no pager and no card read them (§2, §1.1). The one host reader is `common.observability.probes.collect_host_facts`, run by the production probe runner each round (60 s); `common/observability/host_pressure.py` reads the cgroup files of the containers in `MEASURED_CONTAINERS` and sends all of it to SigNoz as OTLP metrics over the runner's collector path (`SIGNOZ_OTLP_METRICS_URL`, default `platform-signoz-otel-collector:4318`). The runner's log line prints `pressure sent, <n> points, containers <k>/<all>` and names each unreadable file. Facts no longer ride in the Cloudflare heartbeat: nothing read them there.
- Series (`signoz_metrics`): `pressure.stall.total` (cumulative stalled microseconds), `pressure.stall.avg60` and `pressure.stall.avg300` (percent), with `pressure.scope` (`host`, `container`), `pressure.resource` (`cpu`, `io`, `memory`), `pressure.kind` (`some`, `full`) and, for a container, `container.name`. For the containers in `MEASURED_CONTAINERS` (both App stacks and the platform Postgres, each with its `-staging` twin) also `container.cpu.usage`, `container.io.read_bytes`, `container.io.write_bytes` (cumulative) and `container.memory.current`. `deployment.environment.name` is `host` for the shared host, `staging` for names ending in `-staging`, else `production`. No other container has a series.
- Question it answers: was the host or a measured container under CPU or IO pressure in a window. Read `pressure.stall.avg60` (one point per minute) between the window's start and end; the difference of `pressure.stall.total` is the exact stalled time.
- Container files come from the read-only mount `/sys/fs/cgroup/system.slice` at `/host-cgroup` in `platform/12.alerting/compose.yaml`; without it the host series still flow and the log line names the containers it could not read. The host PSI files (`/proc/pressure/*`) are global and need no mount.

### 4.6 告警/仪表盘 config-as-code(#373 / #1389)

- Rule and dashboard files: the lists of §1. Each rule file holds the threshold, window, severity and no-data decision of each of its rules.
- Constraints of a rule: the loader `common/observability_dashboards.py` and `common/tests/test_observability_dashboards.py` refuse a rule that SigNoz accepts but never fires. Their docstrings give the reasons. The Staging copy of a rule: `common/alerting/standard_rules.py` (`STAGING_NAME_SUFFIX`).
- Steps: SOP-004 / SOP-004B / SOP-004C (§7).

## 5. 告警覆盖目录 (Alert Coverage Catalog)

The catalog has three upstreams. Read them. Do not copy their rows here.

- In-band probes and their `severity`: the `ProbeFacet` and `PublicRouteFacet` of each `deploy.py`. `common.observability.probe_specs.render_probe_spec_text` and `common.observability.probe_specs.render_public_route_spec_text` render them. The public route of an App row at `APP_HEALTH_PATH` renders as a `health` probe: it passes on HTTP 200 with the body `status` equal to `APP_HEALTHY_STATUS`.
- SigNoz rules: §1.
- Out-of-band signals: [`watchdog-signals.yaml`](watchdog-signals.yaml).
- Health route contract: `infra2_sdk.service`. A probe with `depends_on` stays quiet while its root fails (`common/observability/infra_probe_runner.py`).

## 6. 报告与可用率账本 (Reporting & Availability Ledger)

> 故障流告警**证明不了"它一直是好的"**。账本是闭环的正向一半:**成功也记,且绝不能把降级信号报成健康**。

- VPS ledger: `common.observability.local_ledger.record_probe_round`. Worker outage edges: `GET /outages` ([`cloudflare/infra-watchdog/README.md`](../../cloudflare/infra-watchdog/README.md)).
- Merge of both: `common.observability.ledger.apply_unavailability`. Positive and negative cases: `common/tests/test_availability_ledger.py`.
- Daily report: `tools/stability_report.py --daily` (job `watchdog` of `.github/workflows/watchdog.yml`). Dry run: `tools/stability_report.py --help`.
- Weekly and monthly digest: `tools/watchdog_weekly_digest.py` (job `digest`). Delivery section: `common/observability/delivery_section.py`.
- Delivery board: `tools/delivery_board.py`. Its metrics and windows: `common.observability.delivery_board`. Production starter and approver row: `common.delivery.production_approvals`.

## 7. 标准操作程序 (Playbooks)

<a id="sop-001"></a>

### SOP-001: 响应 P0 告警
Find the impact. Then use the [P0 runbook](../runbooks/infra022-p0.md). For an infrastructure failure, use [ops.recovery.md](./ops.recovery.md).

<a id="sop-002"></a>

### SOP-002: 接入飞书自定义机器人通道
Steps: [`platform/12.alerting/README.md`](../../platform/12.alerting/README.md) (Deployment, SigNoz Channel, Verification). Secrets: `tools/env_tool.py`. Production promotion goes through `reconcile-iac-inputs.yml promote_prod=true` (Root `Production reservation`; skill `deploy-evidence`).

<a id="sop-003"></a>

### SOP-003: 接入飞书 App Bot 通道
1. In the Feishu open platform, enable the bot of the app, publish the `im:message` permission, and get the `chat_id` of the target chat. No tool does these steps.
2. Steps and keys: [`platform/12.alerting/README.md`](../../platform/12.alerting/README.md) (Deployment, Secrets).

<a id="sop-004b"></a>

### SOP-004 / SOP-004B / SOP-004C: 应用 OTEL 错误告警 + 全栈告警目录 config-as-code(#373 / #1106 / #1389)
1. Change a rule file or a dashboard file of §1 (constraints: §4.6). Channel routing: `common/alerting/signoz.py`.
2. The threshold, window, severity and no-data decision of a rule are in its rule file, for example `finance_report/finance_report/observability/alert_rules.json`.
3. Read the payload offline: `uv run python -m invoke fr-observability.shared.print-alerts`.
4. Before an apply, run `.github/workflows/apply-observability.yml` with `mode=canary` (`tools/signoz_alert_rule_probe.py`). It is a `production` environment run, so the owner approves it. It sends one disabled rule and deletes it again. Cleanup contract (#1435): the docstring of `common/signoz_alert_rule_probe.py`.
5. Apply in production with the owner present (Root section `Production reservation`). Apply a rule only after the App emits each metric name that the rule reads. When a catalog file changes, the production promotion (`reconcile-iac-inputs.yml`, `promote_prod=true`) runs `fr-observability.shared.apply-alerts` and `fr-observability.shared.apply-dashboard`. The manual path is `mode=apply` of the same workflow, after the canary of step 4.
6. Check: run `fr-observability.shared.verify-alert-routing`, `fr-observability.shared.verify-dashboard` and `fr-observability.shared.test-alert-channel`. Each must exit 0. Then find the test card in Feishu.
7. Remove a rule that left the catalog with `mode=prune-alerts`. Remove duplicate dashboards with `fr-observability.shared.apply-dashboard --delete-duplicates`. Both are production changes.

Task behavior: `common.observability.apply_tasks.make_observability_tasks`.

<a id="sop-005"></a>

### SOP-005: Cloudflare 带外 watchdog(轻量带外,边缘 30min;#904)
Behavior, secrets, budget and first setup: [`cloudflare/infra-watchdog/README.md`](../../cloudflare/infra-watchdog/README.md). Deploy with `.github/workflows/deploy-cloudflare-watchdog.yml` and `approved_sha`. This is a production change (Root section `Production reservation`).

<a id="sop-005b"></a>

### SOP-005B: GitHub 兜底带外 watchdog(日级)
- Entry `tools/out_of_band_watchdog.py`; logic `common/observability/out_of_band_watchdog.py`. §1.1 sets which checks page.
- Page dedup across runs: `common/observability/page_dedup.py`. Issue trail: `tools/watchdog_issue_trail.py` and `common.observability.issue_trail.issue_trail_mode`.
- Peer schedulers: `common/observability/estate_scheduler_liveness.py`. Scheduler heartbeat: `common/observability/scheduler_heartbeat.py`.
- Known limit: if the watchdog and all Feishu channels fail together, no third channel tells a person.

<a id="sop-006"></a>

### SOP-006: In-band 服务探针(分钟级)
- Probe specs come from the `ProbeFacet` of each `deploy.py` (`common.observability.probe_specs.render_probe_spec_text`). Public routes come from `PublicRouteFacet`.
- Runner: `common/observability/infra_probe_runner.py`. Environment: `common/observability/probe_environment.py`. Dry run: [`platform/12.alerting/README.md`](../../platform/12.alerting/README.md) (Infra Service Probes).
- Internal signal entries: `common/observability/signal_entries.py`. Resident watchers: `common/observability/watchers/`.

## 8. 部署与容量

部署顺序:clickhouse → signoz → alerting。Deploy commands: `tools/deploy_v2.py --help`. Production promotion goes through `reconcile-iac-inputs.yml promote_prod=true` (Root `Production reservation`; skill `deploy-evidence`). 容量:ClickHouse 磁盘 100GB+ / 内存 8GB+。

## 9. 验证与测试 (The Proof)

Proof files: key `ops.obs` in [`MANIFEST.yaml`](MANIFEST.yaml).

## 10. 故障排查

Steps: section Troubleshooting of [`docs/onboarding/signoz.md`](../onboarding/signoz.md). ClickHouse data path and permissions: [`platform/03.clickhouse/README.md`](../../platform/03.clickhouse/README.md).
