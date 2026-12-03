# 可观测性 SSOT (采集 · 告警 · 报告)

> **SSOT Key**: `ops.obs`
> **核心定义**: infra2 可观测性的**唯一 owner**——遥测采集(logs/metrics/traces)、**告警**(规则/分级/飞书路由)、
> **报告/可用率账本**(正向证明),以及把这三者统一起来的**时间尺度分层模型**。
>
> 收敛自原 SSOT key `ops.alerting` + `ops.availability_ledger`(已并入本文)。`watchdog-signals.yaml` 作为信号数据
> registry 保留;遥测**标识**(env identity)归 [core.environments.md](./core.environments.md#telemetry-identity)。
>
> **第一性原理(本文的脊梁)**:**告警 = 事件驱动**(真出事才发);**报告 = 时间驱动**(周期发)。
> 二者绝不混——尤其**不能周期性地发告警**。详见 §2。

---

## 1. 真理来源 (The Source)

| 维度 | 物理位置 (SSOT) | 说明 |
|------|----------------|------|
| **采集 - 存储** | [platform/03.clickhouse](../../platform/03.clickhouse/) | ClickHouse + ZooKeeper |
| **采集 - 应用** | [platform/11.signoz](../../platform/11.signoz/) | Query Service + Frontend + OTLP Collector |
| **告警 - 规则** | **SigNoz Alert Manager** + `finance_report/finance_report/observability/alert_rules.json`、`truealpha/truealpha/observability/alert_rules.json`、`platform/30.todo/alert_rules.json`、`common/alerting/standard_rules.py`(标准错误日志规则表;config-as-code,`common/observability_dashboards.py::load_alert_definitions` 为 `production` 与 `staging` 各展开一份,staging 规则名加 `Staging` 后缀,只发 report 不呼出,#1649) | 告警规则 |
| **告警 - 通知** | [platform/12.alerting](../../platform/12.alerting/) | SigNoz webhook → Feishu custom bot / app bot bridge(飞书交互卡片,格式见 §3.1);in-band probe runner |
| **告警 - 密钥源头** | 1Password `platform/{env}/alerting` → 运行时镜像 Vault `secret/platform/{env}/alerting` | Feishu 凭据 + 可选 bridge basic auth |
| **带外 watchdog** | [`cloudflare/infra-watchdog`](../../cloudflare/infra-watchdog/)(轻量带外,边缘 30min)+ [`.github/workflows/watchdog.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/watchdog.yml) + [`.github/workflows/ops-checks.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/ops-checks.yml)(日级带外审计) | 只判 VPS 自己报告不了的:整机/整栈失联、告警链路自身失效;分工见 §1.1 |
| **信号清单** | [`watchdog-signals.yaml`](watchdog-signals.yaml) | 按信号(非组件)追踪 watchdog 归属 |
| **报告 - 账本** | VPS probe runner 账本文件(35 天,`common/observability/local_ledger.py`)+ Worker 心跳失联边沿(`/outages`)·`common/observability/ledger.py`(聚合)·`tools/stability_report.py --daily`(日报,GitHub `watchdog.yml` `watchdog` job) + `tools/watchdog_weekly_digest.py`(周报 7d / 月报 30d,`watchdog.yml` `digest` job,内聚 `common/observability/digest.py::collect_weekly_stability_section`) | 正向证明,见 §6 |
| **部署指南** | [Infra-007](../project/archive/README.md#infra-007) | SigNoz 安装 |

In-band 告警路径恒为:`component/app → OTLP Collector → SigNoz → platform/12.alerting → Feishu/Lark`。
整体遵循**一套监控、三个防静默失效模块**：VPS 自有 OTel 接收与探测节点承担重活，Cloudflare Worker 边缘心跳看护整机与网关出网，GitHub Actions 定时巡检与周报看护调度器与数据备份，三者同时失效概率极低。
带外检测**独立于 VPS**(SigNoz 与 bridge 都在单台机器上,会和宿主一起挂),故走 Cloudflare 边缘 cron 直发 Feishu。

> [!WARNING]
> **单机共因失效与带外最高仲裁原则**：由于 SigNoz、ClickHouse、OTel Collector 与业务组件均单机共存，当宿主机遭遇物理死锁、网卡断联、磁盘打满时，带内监控将整体静默，监控大屏会虚假呈现“0 告警发生”。系统健康最高仲裁权由独立于 VPS 的带外通道持有（Cloudflare Worker 边缘 watchdog + 外部死人开关心跳），带外失联即刻升级为 P0 级整机灾难告警。

Cloudflare Worker watchdog 的定时执行也由外部 Healthchecks.io 独立监控：每次
30 分钟 cron 完成后 ping 成功；执行异常则发送 `/fail`，任务根本未启动则停止
ping。`WATCHDOG_DEADMAN_PING_URL` 是 Cloudflare Worker secret，不入库、不出日志，
其外部通知不能依赖 VPS、SigNoz、Alert Bridge 或同一个 Worker。按 30 分钟
周期设置外部检查的 grace 和通知窗口，并通过暂停 cron 的受控演练实测送达时间；
不能把宿主机一分钟心跳的 10 分钟时限套给此检查。Worker 目录合入 main 会触发
生产部署的旧工作流，因此该目录的部署工作流必须改为手动 dispatch，并校验
owner 批准的当前 head SHA，才能满足 `AGENTS.md` 的生产权限边界。
>
> **防假绿与维度下钻铁律**：所有业务指标与告警规则必须按 `(service_namespace, environment)` 维度分组计算，严禁在无标签的全局均值上计算成功率。单策略/单任务池故障时禁止被大盘平均值稀释覆盖。告警静默（Cooldown/Snooze）期必须在看板中明确标记为“已静音”而非“健康正常”。

### 1.1 分层职责与唯一报警层 (#901 / #902)

**重活在 VPS,Cloudflare 只做 VPS 自己报告不了的判定。** 容量不是问题:按这个体量,各家免费额度都绰绰有余(#901 实测
日配额用量 5–38%)。#901 审计发现的问题是**职责错位**:Worker 每次 cron 重做 VPS 已经在做的 15 条路由检查、
可用率台账与 R2 归档,单次 CPU 超过免费档 10 ms;同一故障又被 in-band、Worker、GitHub 各报一遍,三种格式三种诊断——
这正是 30 天 2,445 条飞书消息只对应 57 个不同告警对象的放大器。

| 层 | 承担 | 不承担 |
|----|------|--------|
| **VPS**(重活,主告警面) | 全部探测(内部、公网路由、容器、资源、部署队列)· 去重/防抖/聚合/分级 · 卡片渲染 · 唯一告警出口(bridge)· 可用率成功计数 · 日报 | — |
| **Cloudflare Worker**(轻、稳,带外) | 只判 VPS 自己报告不了的:VPS 心跳过期(整机/出网断)、探测循环与投递失效(心跳字段携带)、每个产品 1 个公网入口的外部可达性;直发飞书 | 路由清单、run 内 sleep 重试、台账累加、R2 归档、可用率计算、报告 |
| **GitHub Actions**(日级带外审计) | Worker 自身存活 · 备份与恢复演练 · 配置/密钥漂移 · 对等调度器 · 定时 job 未启动 · 周报 | VPS 已在做的实时探测(降为报告行) |
| **Healthchecks.io**(可选) | 看守 Worker 的 cron(谁来看守看守者) | — |

- **每类故障只由一层报警**,其余层只能报告。"故障类别 → 报警层"的映射**只**维护在
  [`watchdog-signals.yaml`](watchdog-signals.yaml) 的 `failure_classes`;每个信号标 `failure_class`,层随 `primary_owner`
  (`self` 显式声明 `layer`)。`tools/watchdog_consistency_audit.py` 让报警层不符的信号失败,除非它在 `relayering_debt`
  里挂着清偿它的阶段 issue;已不再违规的欠账条目同样失败——欠账只能随修复一起缩短。
- **Cloudflare 预算(#904 验收)**:cron CPU p99 < 5 ms、每次运行子请求 8–11(常规 8、告警 10、email 兜底 11)、KV 只在状态变化时写(≤ 200/天),留在免费档。
  超出是设计缺陷,不是升级付费的理由。
- **可用率(#904 起为现状)**:成功计数与每 5 分钟的在场由 VPS 探针记录(重活,空槽即不可用);VPS 失联区间由 Worker 只在心跳过期/恢复两个边沿各写一次
  KV(每次事故 2 次写);二者合算可用率。VPS 无法记录自己宕机期间的状态,这部分仍必须在带外——但只记边沿,不做累加。见 §6。

### 1.2 宏观全局看板与门禁治理原则 (Macro Dashboard & Gate Rationalization) (#1195)

> 核心准则：**重看板、轻门禁；重跑通、轻反复扣细节**。以全局高维视角解决系统健康可视性问题，避免无意义的微观告警疲劳与阻塞性门禁摩擦。

1. **重看板 (Macro Status Single-Pane-of-Glass)**:
   - 生产环境统一入口由 Homer Portal (`platform/21.portal`) 提供，清晰分层：
     - **Applications**：业务应用入口（`finance_report`、`truealpha`）及其 SigNoz 看板（#1467）。规则 (rules):
       - `_render_config` derives this group from the service registry. The template holds a `# {{APPLICATION_ITEMS}}` placeholder line and no application host. `common/observability/portal_apps.py` builds the items.
       - The applications are the keys of `common.core.constants.APP_SOURCES`. Each link is the web-root `PublicRouteFacet` of the Deployer. `public_route_host` in `common/observability/probe_specs.py` builds the host. The public-route probes use the same function. The staging portal links the staging host. The production portal links the production host.
       - An application gets a dashboard link only when `<layer>/observability/dashboard.json` exists. The link target is the SigNoz dashboard list, filtered by the `title` of that file through the `search` query parameter (SigNoz v0.105.1 reads it on the list page). SigNoz is `prod_only`, so both portals link the one `signoz` host.
       - A missing registry fact makes the render fail. The portal then keeps its last delivered file. Deploy dependencies of the portal are in `deploy-dependencies.yaml` (`platform/portal`).
     - **Platform Services**：底层控制面与鉴权（Dokploy、Vault、Authentik、1Password、Canary Todo）。
     - **Observability & Dashboards**：遥测与看板中心（SigNoz APM、SigNoz Dashboards、OpenPanel、Prefect、S3 Console）。
     - **Out-of-Band & Health**：带外与边缘防线（Cloudflare Edge Watchdog status）。
   - 离线批处理与周期性任务状态（如数据处理、周同步流水线）聚合至每日健康正向证明与周报，不升级为夜间 P0/P1 呼叫。

2. **轻门禁 (De-escalation of Pedantic Gates)**:
   - 门禁守卫核心代码安全契约、关键路径连通性与数据完整性，不阻断瞬态网络波动或无害的冷启动延迟抖动。
   - 稳定性周报（`tools/stability_report.py`）严格遵循 7 天滚动窗口（默认 `--days 7`），彻底杜绝把 35 天账本内的历史已恢复故障计入当前周可用率的统计漂移。

3. **重跑通 (End-to-End Viability over Detail Grinding)**:
   - 严禁将 97 个容器的全部 stdout 日志未经筛选倾泻至 ClickHouse，防止单机线程池与磁盘 I/O 恶化。
   - 以端到端合成金丝雀（如 `infra_observability_roundtrip_canary` 与 Canary Todo）的物理通畅自证整条链路（API → Redis → Worker → DB/ClickHouse），跑通即通过。

4. **L0–L4 跨仓库看板与遥测分层契约 (Dashboard & Telemetry Boundary)**:
   > CI 与基础设施看板归属于 `infra2`；运行时业务与数据质量真相归属于业务应用自身（`truealpha` Q02 决议）。

   | Layer | Plane & Owner | Canonical Surface | Scope (Owns) | Explicit Non-Scope (Does Not Own) |
   |-------|---------------|-------------------|--------------|-----------------------------------|
   | **L0–L1** | CI & Delivery (`infra2`) | `infra2` Watchdog / `StageRecord` / GitHub Actions | CI step results, image digest/release train state, Cloudflare edge heartbeat, VPS availability ledger | TrueAlpha factor/backtest/datahub metrics, UI card checks |
   | **L2** | Infra & APM Telemetry (`infra2`) | SigNoz (`platform/11.signoz`) + OTLP Collector | Container CPU/memory, HTTP/DB span latency, structured OTLP logs, `alert_rules.json` thresholds | Analytical business correctness, Postgres `mart` facts |
   | **L3** | App Runtime Ops & Settings (`truealpha`) | `/admin`, `/admin/datahub`, `/admin/settings` + admin MCP (`MCP_BEARER_TOKEN`) | Live Ops queues (`ops.*`: triggers, rollbacks, nightly verdicts), manual `<BacktestTriggerButton />`, DataHub coverage/confidence/`critical (fact)` invariants, read-only `environment_contract` settings | Container-host CPU/memory metrics, CI workflow status, R&D construction progress matrices |
   | **L4** | Quantitative Research (`truealpha`) | `/research/rankings`, `/research/backtest`, `/research/entities/*` + readonly MCP (`PrincipalKind.MEMBER`) | Published `mart.served_head` rankings, backtest curves, company/ETF/supply-chain research | Operational trigger controls, un-evaluated `not_evaluated` noise, raw/staging rows |

---

## 2. 信号模型与时间尺度分层 (Signal model & cadence tiers)

> 统一框架。立论与 MECE 论证见 issue #425;本节是其 SSOT 落地。

**不变式**:
- **ALERT**(事件驱动)——**只在真故障时发**;cadence = `f(故障时间尺度)`。
- **REPORT**(时间驱动)——**周期性汇总**;cadence = 人的复盘节奏。
- **铁律:任何定时器发出的东西都是报告,绝不是告警。** 推论:**一份报告自身的成功送达,就是投递链路的自证**——无需单独的合成告警。

**分层(cadence = 1 / 故障时间尺度;每个 check 落且只落一档 = 它"在造成伤害前还能抓住"的最粗 cadence)**:

| 尺度 | 性质 | 干什么 | 为什么这个频率 |
|------|------|--------|----------------|
| **分钟级** | **告警** | 真 liveness / 写路径 / 公网 5xx / Vault sealed —— **分钟内伤用户的** | 用户面故障第 1 分钟就疼 → 分钟级抓 |
| **小时级** | **告警** + **带外兜底** | 慢失效:证书/token 临期(TTL 6/24h)、备份新鲜度、路由创建能力;**整机失联**(Cloudflare 边缘 30min)| 小时尺度发展;整机挂也快不过人响应 |
| **天级** | **报告** | **健康日报**(探针绿/红、今日 fire/resolve、备份新鲜度、drift/未发布增量)——**其送达即投递自证** | 投递配置/drift 在天尺度变;人天级复盘 |
| **月级** | **报告/演练** | **DR 全量恢复演练**(不可逆数据兜底)、凭据轮换审计、容量趋势、SLA 月度 rollup | 重、且守的东西变得慢,但必须**真跑** |

**横切不变式**:**≤小时 = 告警,≥天 = 报告;告警/报告的分界线就是"天"。**

---

## 3. 告警分级 (Severity)

| 等级 | 颜色 | 响应时效 | 定义 |
|------|------|----------|------|
| **P0 (Critical)** | 🔴 Red | 立即 (24x7) | 核心服务不可用 (Vault, SSO, DB Down) |
| **P1 (Error)** | 🟠 Orange | 30分钟 | 部分功能受损，核心链路仍通 |
| **P2 (Warning)** | 🟡 Yellow | 工作日 | 资源使用率高，非关键错误 |

**`severity` 标签 ↔ 等级**:告警等级只有这三个值——`critical` = P0,`error` = P1,`warning` = P2(`ProbeFacet` 默认 `critical`;
`info` 只出现在已恢复的推送与 CI 里禁用的 SigNoz schema canary,不是告警等级)。§5 的 Severity 列就是对应探针/规则**声明**的值,二者不一致即 SSOT 漂移。
probe runner 一次推送覆盖一组内所有失败探针,整条推送的 severity 取其中**最高**的一个(`common/observability/probes.group_severity`;
未知值按 `critical` 计并以 `critical` 发出),每条 alert 的 label 仍是各自声明值。

### 3.1 推送格式(#905)

**统一转换的三个面**——bridge 发的**飞书交互卡片**(`common/alerting/card.py::build_feishu_alert_card`)、Cloudflare Worker 交互卡片、
以及 GitHub 日级 watchdog 报告卡片——全部使用同一套 `PAGER_FIELDS` 字段、同一顺序、中文标签(见 §3.2「没有文本推送」)。

| # | 字段 | 内容 |
|---|------|------|
| 1 | 级别 | P0 / P1 / P2,按 §3 由 `severity` 映射(`critical`/`error`/`warning`,P0/P1/P2 原样;未知 = P0) |
| 2 | 环境 | `environment` |
| 3 | 对象 | 完整 `service_id` + 探针 / 容器 / compose / 检查名 |
| 4 | 现象 | 探针:kind + target → 期望 vs 实际;来源写了 `symptom` 就用它;其余:`summary` 加上 `description`(证据) |
| 5 | 开始于 | 开始时间,按 owner 时区显示:`2026-09-24 15:48（UTC+8）`,+ 已持续;RESOLVED 为起止时间与总时长(payload 内时间仍是 UTC) |
| 6 | 影响 | `[failure_domain]` + 该域影响一句(一域一句) |
| 7 | 下一步 | 按告警名 / failure domain 的第一步;Worker 与 GitHub 沿用各自的 action map |
| 8 | Runbook | 按告警名 / failure domain 的具体锚点;没有更具体的就指向 §7 |
| 9 | 日志 | 仅容器 breakdown:原因所在行 + 最后几行,截断、脱敏 |

- **中文**:标签、标题、影响、下一步,以及各来源自己写的固定描述(Worker 的故障摘要、恢复语句与详情模板,breakdown 原因,部署队列
  与每日摘要的现象)一律中文;命令、路径、标识符原样写在反引号里,Worker 引用的证据也放在反引号里。原样保留的只有证据:探针读数与
  异常文本、HTTP body、日志行、runner 心跳 `detail`、SigNoz 规则文本(归 #906)、GitHub 各检查的 `detail`(它同时是 issue 留痕、
  结构化日志与日报里的判定记录)。测试把反引号与 URL 之外、产品名白名单(Cloudflare、Dokploy、Vault …)之外"两个以上连续英文词"
  判为回归(`common/tests/test_pager_format.py::english_prose`),覆盖各面的标题与来源行。
- **唯一定义**:`common/alerting/types.py` 的 `PAGER_FIELDS` / `pager_level` / `since_text` / `format_time` 与 `common/alerting/card.py` 的 `_shrink_plans`。Worker 是
  JS,保留一份副本,由 `common/tests/test_cloudflare_watchdog.py` 以**渲染结果**对齐(字段顺序、级别映射、时间格式、单字段 300 字符、
  至多 20 行摘要、溢出顺序);GitHub watchdog 直接调用 `common.alerting` 的文本渲染。三种级别词汇在渲染文本里只剩 P0/P1/P2;Worker
  的入口与心跳级别取其配置的 `severity`(`warning` = P2)。
- **failure domain**:探针 `service-or-route` / `probe-client-blocked`;宿主机资源探针 `host-disk` / `host-mem` / `host-cpu`
  (影响、下一步与 runbook 各自对应宿主机,磁盘指向 `infra022-p0.md#disk-full`);breakdown `runtime` / `host-memory`;部署队列
  `deploy-queue`;备份核验 `backup`(runbook `ops.recovery.md` SOP-004)。
- **标题**:页 `🔴 [P0 告警] <告警名> · <环境> · N 项`(🟠 P1 / 🟡 P2,卡片头红 / 橙 / 黄,取最高级别,最严重的项排在前);
  恢复 `✅ [已恢复] …`(绿)。**报告**——`delivery=report` 推送(含每日摘要)、`deliver_infra2_report` 发出的日报(含 GitHub
  日报)、周报——一律以 `[报告]` 开头(卡片蓝色),紧凑布局一项一行;报告投到报告群还是回落告警群都一样。
- **RESOLVED 写明恢复了什么、坏了多久**:probe runner 的恢复推送为此前呼出的每个探针带一条 resolved alert(`startsAt` =
  该探针本次首次失败,存于 runner state 的 `failing_since`;`endsAt` = 恢复时刻);breakdown 的恢复带容器首次被看到坏的
  时间;Worker 用故障身份的 `since`;SigNoz 自带 `startsAt`/`endsAt`。
- **长度有界,按投递方式计**:飞书请求体上限 webhook 20 KB、app bot 30 KB(生产与 staging 都走 app bot)。请求体一律是 UTF-8 JSON
  (`Content-Type: application/json; charset=utf-8`;ASCII 转义会让一个汉字占 6 字节),卡片按**发送它的那种方式**实际发出的字节
  计,留 1 KiB 余量。收缩顺序(`_shrink_plans`,Worker 同):先减少完整展示的项(5 → 1),再把恢复项改为摘要行,再从每段**末尾**
  减摘要行(20 → 0,被减掉的计数为"…及另外 N 项")——`✅ 已恢复` 一段永远不先丢。单字段 300 字符、摘要行 240、日志 800、
  标题里的告警名 80;超长或非 http(s) 的 `runbook_url` / `externalURL` 不用。仍放不下(或文本仍超 3,500 字符)才走最后的硬上限:
  卡片换成**简化卡片**,文本截断。
- **推送永不因渲染丢失**:`startsAt`/`endsAt` 可为 RFC 3339 或 epoch 数字(> 1e12 视为毫秒);2001 年前、2100 年后、非有限值与
  读不懂的值记为"未知"。渲染中任何异常都改发**简化卡片**(每条:级别 · 环境 · 对象 · 原始 summary,纯文本,同样受大小上限)并记
  错误日志,bridge 照常返回 2xx。
- **值只显示、不解释**:卡片里每个值都是 `plain_text`,`<at>`、markdown 链接或加粗都原样显示;只有我们自己的 runbook 链接是
  `lark_md`,且 URL 须是不含空白与括号类字符的 http(s) 地址。日志尾与证据先脱敏(`redact_secrets`:DSN 里的密码、Bearer
  token、飞书 hook,以及 secret / token / password / api key 后面的值;名字本身保留),GitHub 面还有更严的规则(其文本也进公开
  issue)。
- **payload 契约**(来源 → bridge):labels `severity`、`environment`、`service_id`、`component`、`failure_domain`、
  `probe_kind`;`startsAt` / `endsAt`;annotations `symptom`、`target` / `expected` / `observed`、`description` / `summary`、
  `container` / `compose`、`impact`、`next_step`、`runbook_url`、`log_tail`。SigNoz 规则加 `runbook_url` annotation 即得具体
  锚点(规则本身归 #906)。

### 3.2 一切都是卡片;一个来源只呼一个条件(#1648)

- **没有文本推送**:Worker、每日 watchdog、报告原语(`deliver_infra2_report`)、deploy 回滚、摘要与稳定性报告全部发交互卡片
  (`common/alerting/card.py::text_to_card`、`build_feishu_report_card`)。唯一保留的文本是 `delivery.py` 里私有的
  `_deliver_text_fallback`(卡片发送失败时同一内容)和 thread 回复。Worker 的回落是邮件,不是文本。
  `common/tests/test_alerting.py::test_only_the_private_fallback_sends_text` 守住这一条。
- **卡片标准**:标题最多 40 字符;首行是现象;正文最多 12 行;一个链接;颜色随级别(恢复为绿,报告为蓝)。
- **一个条件一个呼出者**:`watchdog-signals.yaml` 的 `conditions` 列出盯同一条件的信号,其中至多一个 `type: alert`。
  `primary_owner: signoz` 的行不手写,由 `watchdog_audit.py` 读 `alert_rules.json` 目录逐规则派生(测试保证它与
  `load_alert_definitions` 相等)。多出的呼出者让 `common/observability/watchdog_audit.py` 失败,没有豁免清单。
  目录删掉一条规则后,SigNoz 里仍留着它,直到 `apply-observability.yml` 以 `mode=prune-alerts` 运行(production 步骤)。
- **每条呼出都会恢复**:失败告警走 `dedup_page`,配对一个 `resolve_page_state` 步骤;测试
  `common/tests/test_alert_resolution.py` 逐个作业验证一次红、一次绿恰好发出一张"已恢复"卡片。

---

## 4. 采集 (Collection / OTLP)

### 4.1 架构与数据流

```mermaid
graph LR
    Apps[Applications] -->|OTLP| Collector[OTLP Collector]
    Collector -->|Export| ClickHouse[(ClickHouse)]
    QueryService[Query Service] -->|Query| ClickHouse
    Frontend[Web UI] -->|API| QueryService
    QueryService -->|Alert webhook| Alerting[Feishu Alert Bridge]
    Alerting -->|Interactive card| Feishu[Feishu Group]
```

| 组件 | 位置 | 端口 | 用途 |
|------|------|------|------|
| **ClickHouse** | platform/03.clickhouse | 9000, 8123 (内部) | 时序数据存储 |
| **ZooKeeper** | platform/03.clickhouse | 2181 (内部) | 集群协调 |
| **OTLP Collector** | platform/11.signoz | 4317, 4318(内部) | 数据采集 |
| **Query Service** | platform/11.signoz | 8080 (内部) | 查询引擎 |
| **Frontend** | platform/11.signoz | 3301 (Traefik) | Web 界面 |
| **Alert Bridge** | platform/12.alerting | 8080 (内部) | SigNoz 告警转飞书 |

数据流:应用 OTLP → Collector(4317/4318, Docker 网络内)→ ClickHouse → Query Service → Frontend
(`https://signoz${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}`);告警 SigNoz Alertmanager webhook → `platform-alerting${ENV_SUFFIX}` → Feishu。

**采集设计约束**:OTLP SDK 埋点 · 结构化(JSON)日志 · 发送前脱敏(密码/Token/PII)· 统一 OTLP 协议。
**禁止**:日志/trace 输出原始敏感信息 · 私有协议 · 绕过 Collector 直写 ClickHouse。

### 4.2 应用接入 OTLP

前置:SigNoz 已部署健康;应用在 `dokploy-network`;端点 `platform-signoz-otel-collector:4317`(gRPC)/`:4318`(HTTP),**仅 Docker 网络内、不对外暴露**。

> **单一全局实例**:SigNoz 是 `prod_only` 单实例。preview/staging/production **全部**打到这个**无后缀** collector,靠 `deployment.environment.name` 区分环境(无 per-env collector)。标识规则见 [core.environments.md](core.environments.md#telemetry-identity)。

The infra2-sdk [app integration contract](https://github.com/wangzitian0/infra2-sdk/blob/main/docs/app-integration-contract.md) owns the `OTEL_*` variable names and the `init_service` start-up. infra2 sets the values. The endpoint is `http://platform-signoz-otel-collector:4318` in all environments. [core.environments.md](core.environments.md#telemetry-identity) defines the `OTEL_RESOURCE_ATTRIBUTES` keys.

> 表层别名与底层 commit 由 infra2 部署时签发,应用只消费、对缺失 fast-fail。The alert bridge (`platform/alerting`) is the one exception: it pages people, so it keeps running and logs a bad OTEL value (todo refuses to start). The value of `GIT_COMMIT_SHA` for each service class is in [core.environments.md](core.environments.md#commit-identity).

**签发范围(#906)**:端点与身份只给"进程里真有 OTel SDK 的 Python 服务";`OTEL_SERVICE_NAME` 是**整个 compose 一个值**(由部署签发),所以一个 compose 里只有一个服务能用它。

| 服务 | 容器 | `OTEL_SERVICE_NAME` | 端点 | 说明 |
|------|------|---------------------|------|------|
| `finance_report/app` | backend | `finance-report-backend` | 签发 | 主 API 服务；Prefect worker（`finance_report-prefect-worker`）另在同栈以 `OTEL_SERVICE_NAME=finance-report-worker` 独立签发导出 |
| `truealpha/app` | llm | `truealpha-app` | 签发(app 与 preview 两份 compose) | `ta-app.sync`(`AppDeployer.telemetry_service_name`)、固定 compose promote、preview 三入口同名;`component=app` |
| `truealpha/app` | web | — | 不签发 | Node/Next.js,无 OTel SDK;且一个 compose 的 `OTEL_SERVICE_NAME` 不能同时命名两个服务 |
| `platform/todo` | `todo-<slot>`（如 `todo-v4-14`） | `platform-todo-<slot>` | 签发 | 按 `slots.yaml` 多槽位签发（`OTEL_SERVICE_NAME_V4_14=platform-todo-v4-14` 等），compose 为各槽位传入端点与 `OTEL_RESOURCE_ATTRIBUTES`。The app passes `require_issued_identity=True`, so the service refuses to start on an active endpoint without `OTEL_SERVICE_NAME` and the four issued attributes. [platform.canary_todo.md](platform.canary_todo.md#5-telemetry) defines an active endpoint. The SDK takes the tier from `deployment.environment.name`, not from `ENV` (#991, #1242, #1246) |
| `platform/alerting` | feishu-alert-bridge | `platform-alerting` | 签发 | `AlertingDeployer.telemetry_service_name` makes `Deployer.sync` issue the identity; the compose passes it with the endpoint and `ENV`; the image installs the OpenTelemetry packages (#1209). The probe runner container shares the image and gets no endpoint and no `OTEL_RESOURCE_ATTRIBUTES`. Its `signoz-roundtrip` canary log carries its own `ServiceIdentity` resource (§4.5) |
| `truealpha/data_engine` | `dagster-daemon`, `dagster-code-server` | `truealpha-data-engine` | 签发 (`http://127.0.0.1:14318`) | 两个角色使用 `network_mode: host`(为 OpenD)，无法解析 Docker DNS 名 `platform-signoz-otel-collector`；collector 仅在宿主机回环绑定 `127.0.0.1:14318:4318`(#1231)，供 host-network 容器上报 OTLP HTTP，不暴露公网网卡 |

compose 里 `OTEL_SERVICE_NAME` / `OTEL_RESOURCE_ATTRIBUTES` 只写成 `${…:-}`(不硬编码、不给默认):身份只有部署一个签发方。`common/tests/compose_env.py` 把 compose 对着各入口真实推送的 env 解析一遍,证明**容器**拿到的是签发值,而不只是"部署签发了"或"compose 引用了"。

### 4.3 finance_report 接入(BE + 浏览器 FE,Infra-014)

后端(Docker 网络内 OTLP HTTP)由 `10.app/compose.yaml` 编译出的 Vault 模板 / `preview/secrets.ctmpl` 按环境渲染
`OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME=finance-report-backend` / 由部署入口签发的 `OTEL_RESOURCE_ATTRIBUTES`。Vault template 只转交进程环境；不得从 Vault secret 覆盖服务、环境、版本或 IaC 身份。迁移期 payload 同时含 `deployment.environment.name=<alias>` 与旧 `deployment.environment=<alias>`。

浏览器前端走**唯一公网 ingest** `otel.${INTERNAL_DOMAIN}`(§4.4),运行时(非 build-time)env 注入
`NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT=https://otel.${INTERNAL_DOMAIN}/v1/traces`、`NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT=${ENV}`、`NEXT_PUBLIC_GIT_SHA=${GIT_COMMIT_SHA}`(promote-not-rebuild:同一镜像跨环境提升保持环境无关)。

### 4.4 公网浏览器 OTLP ingest:`otel.${INTERNAL_DOMAIN}`(Infra-014)

collector 4317/4318 在 Docker 网络内 `expose`，另将 4318 仅绑定宿主机回环 `127.0.0.1:14318:4318`(#1231，供 `network_mode: host` 服务上报)，**永不绑定 `0.0.0.0` 或公网网卡**。唯一公网面是 **Dokploy 托管**域名 `otel.${INTERNAL_DOMAIN}` → `:4318`(`SigNozDeployer.composing()` 通过 `ensure_domains(..., service_name="otel-collector")` 注册,无手写 Traefik 标签)。

**没有 bearer token**:浏览器无法保管秘密,下发到页面的静态 token 不是凭据。决策记录:

| 方案 | 想法 | 为何否决 |
|---|---|---|
| **A. 静态 bearer**(#360 初版) | 给公网 ingest 加"凭据"门槛 | 浏览器无法保密;token 进 JS 即被 DevTools 拿到 → 假凭据、只是障眼法 |
| **B. CORS 门控 + collector 限额**(现状) | 承认公网 ingest 本质不可鉴权,**约束滥用**而非鉴权 | 选中 |

> ⚠️ **CORS 不是鉴权**:它只约束*浏览器*跨域,挡不住 curl/脚本直接 POST。这是**有意为之的未鉴权公网 ingest**,靠 collector `memory_limiter` 限额 + 边缘按 IP 限流(TODO,须 Dokploy 托管 Traefik ratelimit,禁手写标签)兜底。CORS 允许列表在 `otel-collector-config.yaml`,须与 FE 域名同步。`otel.${INTERNAL_DOMAIN}` 在泛域名内,无需新增 DNS。

### 4.5 查询 + synthetic round-trip(分钟级,采集自证)

- **查询(勿重造)**:SigNoz 诊断 `python -m tools.diagnose <service> --env staging|production --since 30m`(错误日志、最慢 trace、5xx 率、窗口内部署;经 SSH 读 ClickHouse,无需 key);OpenPanel 查询 CLI 在 app 仓库 `common/observability/openpanel_query.py`(本仓库只引用)。
- **synthetic round-trip**(`infra-probe-runner`,写读探针节流):
  - `signoz-roundtrip`:每 5min 写一条 OTLP log,再从 `signoz_logs.distributed_logs_v2` 按 nonce 查回 → 证 collector→ClickHouse ingest/storage 可用。
  - `openpanel-roundtrip`:每 5min 向 OpenPanel `/track` 写,再从 `openpanel.events` 查回 → 证 API→worker/storage 可用。
  - **Identity of the canary log (#1452).** The `signoz-roundtrip` probe builds its OTLP resource with `ServiceIdentity` (`common/observability/observability_roundtrip_probe.py::_canary_resource`), the same builder as the deployed services. The log carries these resource keys: `service.name=infra-observability-canary`, `infra.service.id=platform/signoz` (the service that declares the probe), `infra.component=signoz-roundtrip`, `service.namespace`, `deployment.environment.name`, the dual-write key `deployment.environment`, `infra.identity.schema`, `infra.managed_by`, `service.version`, `infra.iac.ref` and `infra.canary.nonce`. `service.version` and `infra.iac.ref` come from `INFRA_IAC_REF`, which the deploy issues and the alerting compose passes to the probe runner. When no release ref exists, `service.version` is `unknown` and `infra.iac.ref` is absent. A malformed ref stops the probe with `EX_CONFIG`. The probe writes logs only: it writes no span and no metric. Any new OTLP signal of the probe must take its resource from `_canary_resource`.
  - 窗口由 `OBS_ROUNDTRIP_INTERVAL_SECONDS` / `OBS_ROUNDTRIP_QUERY_WAIT_SECONDS` 控制;成功后节流 5min,失败的 round-trip 在 runner 的每一轮(60s)重跑。
  - **声明的 severity 按"失败是否丢数据"定**(§3/§5):`signoz-roundtrip` = `critical`(P0,遥测 ingest);`openpanel-roundtrip` 与它的
    cascade root `openpanel-api-http` = `error`(P1,产品分析事件)。API 挂时 round-trip 被 cascade 抑制、由 api-http 出面,
    所以 root 必须同级,否则整条 ingest 丢失反而按 P2 发。单次抖动仍不会发:runner 的 3 轮去抖 + 下面的 3 次 / 15min 升级规则(#734)照旧。
- **失败分道(#726)**:round-trip 失败有两条出口,措辞不同:
  - `InfraServiceProbeFailed`(该组正常流,按 ProbeFacet **声明的** severity):曾经成功过的探针一失败就走这里(照常 3 轮去抖);
    **从 runner 启动起从未成功过**的探针,在连续失败 ≥3 次且跨度 ≥15min(`INFRA_PROBE_NEVER_GREEN_ESCALATION_{FAILURES,SECONDS}`,
    默认 3 / 900)后也升级到这里——`/healthcheck` 为绿不代表能写入(OpenPanel 在 NOSCRIPT 期间 `/healthcheck` 一直 200,事件丢了 17h)。
  - `InfraProbeMisconfigured`(`<group>:misconfigured`,固定 warning):探针自报配置缺失(退出码 `EX_CONFIG`=78,如 OpenPanel client id
    缺失、URL 非法)**永远**留在这里,不论历史——它没测到目标;从未成功过、仍在 15min 宽限期内的失败也暂留这里,描述写明
    "自 probe runner 启动以来从未通过 … 后转为 InfraServiceProbeFailed",而不是"探针坏了"。

### 4.6 告警/仪表盘 config-as-code(#373 / #1389)

定义签入 `finance_report/finance_report/observability/alert_rules.json`(RED/business/遥测缺失规则；同目录含 `dashboard.json` 与 `shared_tasks.py`;任务体在 `common/observability/apply_tasks.py::make_observability_tasks`,#1825)、`truealpha/truealpha/observability/alert_rules.json`、`platform/30.todo/alert_rules.json`、`common/alerting/standard_rules.py`(标准错误日志规则表，含 `FinanceReportBackendErrorLogs`,#1649/#1675;`common/observability_dashboards.py::load_alert_definitions` 合并,#1389)，**不在 UI 手点**;声明式 apply 见 SOP-004B/C 与 [ops.pipeline.md](./ops.pipeline.md)(已接入 `reconcile-iac-inputs.yml` `promote_prod=true` 流程)。

**Staging(#1649)**:标准规则表与各服务目录里的规则都为 `production` 和 `staging` 各生成一份(PromQL 中的 `{env}` 由加载器填入);staging 规则名加 `Staging` 后缀,桥按 `environment=staging` 标签只发 report 到报告群,从不呼出。`PlatformTodoProbeFailures` 由 `apply-alerts --prune` 删除(#1648)。staging 心跳过期(>90 分钟)在每日 watchdog 报告里是一条 note,不呼出。每日生产 e2e 冒烟(`e2e-regressions-smoke`)红灯时开一个 `prod.e2e-smoke` 状态 issue,每日 watchdog 报告把它列在最前,绿灯关闭。

SigNoz dashboards (#1464). `common/observability_dashboards.py::DASHBOARD_FILES` lists every dashboard. `apply-dashboard` and `verify-dashboard` handle each file by its `title`:

| Dashboard file | Services | Metrics (truealpha and platform names read from SigNoz on 2026-11-10) |
|---|---|---|
| `finance_report/finance_report/observability/dashboard.json` | `finance-report-backend`, `finance-report-worker`, `finance-report-frontend` | `finance.*` application metrics, plus trace and log panels |
| `truealpha/truealpha/observability/dashboard.json` | `truealpha-app`, `truealpha-data-engine` | `http.server.request.duration.*` (stable HTTP convention), `http.server.active_requests`. `truealpha-data-engine` exports no metrics: its panel reads logs. |
| `platform/12.alerting/dashboard.json` | `platform-alerting` | `http.server.request.duration.*` (new HTTP convention), `http.server.active_requests` |
| `platform/30.todo/dashboard.json` | 多槽位 `platform-todo-<slot>`（按 `slots.yaml` 当前活跃槽位） | `http.server.request.duration.*` (new HTTP convention), `http.server.active_requests`, `canary.probe.*`, and the LLM panels of #1807 Slice 3: `gen_ai.client.token.usage.sum` by `gen_ai.token.type`, `gen_ai.client.operation.duration.bucket` by `infra.llm.call_site`, and `chat` span attributes `operation.cost`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` by `infra.llm.call_site` (`operation.cost` is a span attribute, not a metric; the token metric has no `infra.llm.call_site` label) |

- Every query filters on `deployment.environment.name IN $deployment_environment` and on `service.name`. The legacy key `deployment.environment` is not allowed.
- `common/tests/test_observability_dashboards.py` holds the catalog of metrics per service and fails on a metric the service does not export.
- The portal "Applications" group links a dashboard for each business application whose `<layer>/observability/dashboard.json` exists (`finance_report` and `truealpha`, built by `common/observability/portal_apps.py`). Platform dashboards have no portal link.
- Merge deploys nothing. The observability apply is a production job that waits for the owner.

**规则能否触发由下列 SigNoz 行为决定(#906 按 v0.105.1 源码核实;违反任一条,规则照样被 API 接受、状态显示 inactive,但永远不会触发)**:

- **PromQL 必须用点号名**:SigNoz 开着 `DOT_METRICS_ENABLED`,collector 以 OTel 原名落库(直方图为 `<name>.bucket`),PromQL 适配器按原样匹配 `metric_name` 与 label key。只有 `{"http.server.request.count","service.name"="…"}` 这种带引号的 UTF-8 写法能匹配到数据;`http_server_request_count{service_name=…}` 匹配不到任何序列。`common/observability_dashboards.py` 加载时拒绝裸名选择器。
- **正则 matcher 写 `^…$`**:适配器把 `=~`/`!~` 翻成 ClickHouse `match()`,是子串匹配,不是 Prometheus 的全锚定语义。
- **v5 规则的 query 只能放在 `compositeQuery.queries[]`**:`version: v5` 的规则只从 `queries[]` 取 query,SigNoz 也不会对它跑 v3→v5 迁移;只带旧 `builderQueries` 的 v5 规则执行时没有任何 query。
- **`alertOnAbsent` 只对 builder `threshold_rule` 生效**:PromQL 规则从不读这个字段(v0.105 到 v0.143 都是)。PromQL 规则要在"没数据"时告警,就在 query 里写 `absent_over_time(...)`;加载器拒绝 `alert_on_absent` 键。
- **`in_total` 不能套在区间向量上**:PromQL 规则按 60s 步长跑 range query,`in_total` 把每个点相加;`increase(x[15m])` 的每个点已覆盖 15 分钟,一次事件会被重复计约 15 次。计数类规则用 `at_least_once` 比较窗口值;加载器拒绝 `in_total` + `[…]`。
- **规则按渠道*名字*路由,不是 id(#973,v0.105.1 源码)**:`schemaVersion: v2alpha1` 的规则从 `condition.thresholds.spec[].channels` 取渠道(`BasicRuleThreshold.Channels`,`pkg/types/ruletypes/threshold.go`),且只在 `notificationSettings.usePolicy=false` 时生效;创建规则时把它们写成 route policy(`GetRuleRouteRequest`,`manager.go:CreateRule`),投递时 dispatcher 把这些字符串直接当 alertmanager receiver 名(`alertmanagerserver/dispatcher.go:getOrCreateRoute`)。渠道的 receiver 名就是渠道 `name`。写成渠道 id(旧 apply 的做法)或写错名,API 照收,投递时报 `stage for receiver missing`,告警永远送不出去;一个渠道都没有则创建即被拒(`route_policy` 校验 "at least one channel is required")。顶层 `preferredChannels` 只在 `schemaVersion: v1` 规则里被转成阈值渠道(`processRuleDefaults`);它另外只用来把 ruleId 写进 alertmanager 配置里各渠道子路由的 `ruleId=~"…"` matcher(`GetMatchers` → `CreateRuleIDMatcher`),而 dispatcher 不读这些子路由,所以该 matcher 一直是占位值 `-1` 不是故障(子路由的作用只是让渠道的 receiver 被构建)。**渠道名只在 `common/alerting/signoz.py::signoz_feishu_channel_name` 定义一处**:`platform/12.alerting` 建渠道、规则渲染都用它;`require_rule_channel` 拒绝渲染后没有该渠道的规则。
- **dashboard 请求体就是 dashboard map 本身,版本必须是 `v5`(#934,v0.105.1 源码)**:`POST/PUT /api/v1/dashboards` 把请求体原样解码并存储(`PostableDashboard = StorableDashboardData = map[string]interface{}`,`dashboardtypes/dashboard.go`;`impldashboard/handler.go:Create`),所以 `title`/`widgets`/`layout` 必须在顶层,外面包 `{"data":…}` 会存成一个无标题、无 widget 的空看板(每次 apply 还多一份)。`Create` 在 `version != "v5"` 时会跑有损的 v4→v5 查询迁移(它会丢掉没有 `aggregateAttribute` 的 `count`),`Update` 从不迁移,所以 `dashboard.json` 直接写 v5 查询(`aggregations[]` + `filter.expression`),创建与更新存下同样的字节;UI 只画 `layout` 里有条目的 widget,所以每个 widget 必须在 `layout` 里出现一次。加载器拒绝以上任一偏差。

---

## 5. 告警覆盖目录 (Alert Coverage Catalog)

> 层级编号沿用 [core.md#层级定义](./core.md#层级定义)(L1 Bootstrap / L2 Platform),`L3` 为应用层。

| Layer | Component | Signal | Severity | Status |
|------|-----------|--------|----------|--------|
| L1 Bootstrap | 1Password Connect | `/health` not active or sync not active | P0 | Live (`op-connect-http`) |
| L1 Bootstrap | Vault | sealed / unreachable / token validation fails | P0 | Live probe + vault audit |
| L1 Bootstrap | IaC Runner | `/health` fails before deploy webhook | P2 | Live (`iac-runner-http`, `iac-runner-public-http`) |
| L1 Bootstrap | Dokploy | deployment control-plane API/UI unreachable or deploy webhooks fail; app health alerts remain app-owned | P1 | Live probe |
| Cross-cutting | Docker container health | any container `unhealthy`/`starting`/`Restarting` outside a deploy window | P0/P1 | `container-breakdown-watch`(VPS);GitHub 日审计 `infra2-docker-health` 只报告(#908) |
| L2 Platform | platform Postgres | TCP readiness fails / restart loop | P0 | Live probe |
| L2 Platform | platform Redis | TCP readiness fails / restart loop | P1 | Live probe |
| L2 Platform | ClickHouse | data dir unwritable / ingestion broken | P0 | Write-path healthcheck + `signoz-roundtrip` |
| L2 Platform | platform s3 (S3-compatible storage) | live endpoint unavailable | P1 | Live probe |
| L2 Platform | Authentik | health endpoint fails | P0 | Live probe |
| L2 Platform | SigNoz | frontend/query fails or synthetic OTLP nonce cannot be queried back | P0 | `signoz-internal-http`, `otel-collector-http`, `signoz-roundtrip` |
| L2 Platform | Alert Bridge | `/health` fails / Feishu unreachable | P0 | `alert-bridge-http`, `lark-delivery-http` + Cloudflare 读 probe-runner 心跳(v2 下 bridge 投递失败即 `ok=false`,Worker page,#903);GitHub 日审计 bridge `/health` 只报告(#908) |
| L2 Platform | OpenPanel API | `/healthcheck` fails or synthetic `/track` nonce not queryable | P1 | `openpanel-api-http`, `openpanel-roundtrip` |
| L2 Platform | OpenPanel ClickHouse (op-ch) | data dir unwritable / event store broken | P1 | Write-path healthcheck + `openpanel-roundtrip` |
| L2 Platform | OpenPanel Worker / Dashboard | `/healthcheck` / `/api/healthcheck` fails | P2 / P2 | Live probes (`openpanel-worker-http`, `openpanel-dashboard-http`);worker 停止落库时由 `openpanel-roundtrip` 以 P1 发 |
| L2 Platform | Portal / Prefect | static dashboard (exempt) / server-health unavailable | — / P0 | Exempt (`21.portal`) / Live (`prefect-internal-http`) |
| L2 Platform | Canary Todo | a write path is red: Redis AUTH+SETEX/GET/DEL, Postgres login as `todo_app` + `SELECT 1`, S3 PUT/GET/DELETE (`fail`), or a missing canary credential (`unconfigured`). SigNoz/OpenPanel/Authentik liveness is informational and never gates | P1 (staging: report) | Live (`todo-canary-status`, internal URL, 3-round debounce, #991) |
| L3 Finance Report | fr-postgres / fr-redis | app db / cache health fails | P0 / P0 | Live (`finance-report-postgres-tcp`, `finance-report-redis-tcp`) |
| L3 Finance Report | fr-app backend | OTEL ERROR/CRITICAL/FATAL > 10 in 15m | P1 | code (`FinanceReportBackendErrorLogs`) |
| L3 Finance Report | fr-app backend | RED SLO: ≥5 5xx and >5% of non-probe requests in 5m / non-probe p95 > 3000ms for 10m | P0/P1 | code (`FinanceReportHigh5xxRate`, `FinanceReportP95LatencyHigh`, #1465) |
| L3 Finance Report | fr-app backend | business anomaly: parse spike / rate-limit / async failure | P1/P2/P1 | code (`FinanceReport{StatementParseFailureSpike,RateLimitSaturation,AsyncTaskFailures}`) |
| L3 Finance Report | fr-app backend | no request metrics from production for 10m (backend down or OTLP export stopped) | P1 | code (`FinanceReportBackendTelemetryAbsent`) |
| L3 TrueAlpha | truealpha-app llm | 端点与身份已签发(#906);`truealpha/truealpha/observability/alert_rules.json` 签入错误日志、RED SLO 与遥测缺失规则(#1389);`common/alerting/standard_rules.py` 签入平台层错误日志规则(`PlatformAlertingErrorLogs`, `PlatformTodoErrorLogs`) | P0/P1 | code (`TrueAlphaAppErrorLogs`, `TrueAlphaHigh5xxRate`, `TrueAlphaP95LatencyHigh`, `TrueAlphaAppTelemetryAbsent`);签发 ✅ `test_truealpha_app.py` |
| L3 TrueAlpha | data_engine(Dagster) | host 网络容器经 `http://127.0.0.1:14318` 上报 OTLP(#1231, §4.2);错误日志规则签入 `truealpha/truealpha/observability/alert_rules.json`(#1389),存活同时由容器 healthcheck + breakdown watch 守卫 | P1 | code (`TrueAlphaDataEngineErrorLogs`) |
| L3 Finance Report | fr-app public route | `report[-staging].zitian.party/` (web) or `/api/health` fails | P0 prod / P2 staging | Live in-band public-route probes (`finance-report-{web,api}-public-route`);prod web 另由 Cloudflare 作为产品外部入口(2 次连续失败)|
| Cross-cutting | Vault app tokens / rendered env | missing / malformed / invalid / low-TTL / `<no value>` | P0/P1 | Docker healthcheck + `vault-audit.self-refresh` |
| Cross-cutting | Backup freshness | latest off-host backup missing/stale/empty/no-checksum | P1 | backup manifest verifier |
| Cross-cutting | Infra2 host reachability / probe heartbeat | prod heartbeat stale(P0 VPS 或出网断)/ 心跳 `ok=false`(P1 探测循环或投递失效)/ 3 个产品外部入口连续 2 次不可达(P0) | P0/P1 | Cloudflare out-of-band watchdog(SOP-005)|
| Cross-cutting | SSH host diagnostics | external SSH bridge health fails | — (report) | GitHub 日审计只报告;整机失联由 Cloudflare 报警(#908) |
| Cross-cutting | Deploy queue | 部署卡在 `running` 超过 ceiling(默认 30min;单并发 FIFO 会阻塞所有后续部署) | P0 | Live (`DeployQueueStuck`,probe-runner 常驻进程内的 ResidentWatcher 插件 `common/observability/watchers/deploy_queue_guard.py`,#543 单 sidecar 合并;仅 production runner 运行,#903;观测默认开,`DEPLOY_GUARD_REMEDIATE=1` 才 opt-in 走 Dokploy API kill/clean + 复查升级,绝不直接动 Redis/BullMQ) |

**设计约束**:告警含 actionable runbook 链接 · 聚合避免风暴 · Feishu 凭据只在 1Password(Vault 仅运行时镜像)· SigNoz webhook 只指向内部 bridge URL。
**禁止**:为瞬时波动指标设 P0 · 忽略 Critical · SigNoz webhook 直指飞书自定义机器人。

### 5.1 健康检查接口规范与 Anti-Puppet 铁律 (Liveness & Readiness SSOT)

为杜绝组件假绿（GREEN-WHILE-EMPTY / 吞异常返回 200），所有接入 infra2 的应用服务统一遵循分级探针协议：

1. **`/livez`（存活探针 - Liveness，只在锁定 SDK 4.14 的 App）**：
   - SDK 4.15.3 起 `init_service` 只注册 `/health`，不注册 `/livez`；原先读 `/livez` 的容器健康检查和 `ProbeFacet` 改读 `/health`。
   - 目标：检测容器进程与核心事件循环是否存活。
   - 判据：进程无死锁即返回 HTTP 200。**严禁在 `/livez` 内部检查外部下游依赖（如远程数据库或外部 API）**，防止外部故障引发容器级联驱逐与无限重启风暴。

2. **`/health`（就绪与聚合探针 - Readiness & Health）**：
   - 目标：检测服务是否具备对外处理流量的完整业务能力（SDK 4.15.3 起 `init_service` 只注册 `/health`；锁定 4.14 的 App 仍注册 `/livez` 与 `/health`；旧槽位镜像仍可保留 `/readyz`）。
   - 判据：检查本服务必需的核心运行时依赖（Postgres 连接握手、Redis 可写、S3 连通、本地配置加载完成），响应格式必须为结构化 JSON：`{"status": "healthy"|"degraded"|"unhealthy", "checks": {...}}`。
   - **失败即阻断**：任一必需依赖不可达时，**必须返回 HTTP 503 (Service Unavailable)**，并在响应体 JSON 中明确列出未就绪的具体原因，供上层 Ingress / Load Balancer 安全切断流量。**严禁使用 `try...except pass` 吞咽异常并假装 200 返回**。

3. **探针级联依赖抑制 (`depends_on`)**：
   - 当上游服务（如 Web/LLM）依赖下游基础组件（如 Postgres/Redis）时，上游探针在 `ProbeFacet` 中必须显式声明 `depends_on="<下游探针名>"`。
   - 当下游基础组件挂掉引发告警时，探针引擎自动抑制上游级联失效探针，只向值班人员投递根因告警，从物理层消除告警风暴。

---

## 6. 报告与可用率账本 (Reporting & Availability Ledger)

> 故障流告警**证明不了"它一直是好的"**。账本是闭环的正向一半:**成功也记,且绝不能把降级信号报成健康**。

- **分工(#904,§1.1)**:成功/失败计数是重活,在 VPS;VPS 失联期间它什么也记不了,这一段只能在带外——Worker 只记心跳的
  失联/恢复**边沿**,不做累加。
- **记账(VPS)**:probe runner 每轮一次调用 `common/observability/local_ledger.py::record_probe_round`,把每个探针(含公网路由探针,
  取级联抑制**之前**的原始结果)的 ok/fail 累加进本环境**一个**账本文件的当日条目,保留 35 天,原子替换写入;文件在宿主机
  `/var/lib/infra2-availability-ledger${ENV_SUFFIX}/availability-ledger.json`(compose bind mount,跨重部署保留)。账本写失败只打日志,
  绝不打断探测循环(循环失败会被心跳报成告警链路故障)。
- **最近一次结果时间(#1223)**:每个信号的当日条目另记 `lastOkAt` / `lastFailAt`(最近一次 ok / fail 那一轮的 epoch 秒,整数)。一轮只写自己结果对应的那个字段,绝不清掉另一个;从未出现该结果时字段缺省。旧账本没有这两个字段,读者必须把「缺字段」当作「时间未知」而不是「很久以前」(`tools/canary_verify.py` 即如此判:有失败而缺时间一律失败)。`ok` / `fail` 计数含义不变,`schema` 仍为 2。
- **在场(VPS)**:每轮还把所在的 5 分钟槽标记为在场(每环境每天 288 bit)。**没有任何一轮的槽就是不可用**——整机宕机、runner 崩溃、
  以及**部署重启**只要留下一个空槽,都照实计为不可用;这正是 Worker 边沿抓不到的那部分:短于心跳过期窗口(90 min)的中断。槽取 5 分钟
  而非 1 分钟,因为循环约 66 s 起一轮、全部超时的慢轮可达数分钟,1 分钟槽会把健康循环读成缺席;代价是短于一个槽的中断可能看不到。
- **失联边沿(Worker)**:production 心跳过期时开一条 outage(`start` = 最后一次记录到的联系,保守),恢复时以第一条新鲜心跳的时间
  收口(`end`);每次事故 2 次 KV 写,保留最近 50 条,`GET /outages`(与 `/status` 同一 token)。
- **合算**只在 `common/observability/ledger.py`(纯函数,CLI 与测试共用):`apply_unavailability` 取空槽与失联区间的**并集**(重叠只计一次),
  按天、按探测周期(60 s)折算为该环境**每个**信号的失败次数——没有这一步,一台自己宕机的 VPS 会把幸存的日子报成 100%。读不懂的
  outage 记录计数并写进报告,不静默丢弃。
- **日报与周报/月报(#1385 / #1392)**:`tools/stability_report.py --daily` 在 GitHub `watchdog.yml` 的 `watchdog` job 每日运行;7d 周报与 30d 月报(每月 1 日 `--monthly`)在 `watchdog.yml` 的 `digest` job 由 `tools/watchdog_weekly_digest.py`(内聚 `common/observability/digest.py::collect_weekly_stability_section`)统一执行,经 SSH 读两个环境的账本文件(同
  `common/observability/out_of_band_watchdog.py` 读备份 manifest 的方式),再取 Worker `/outages` → Lark。**production** 账本缺失、为空、超过 6 h 未更新或
  `/outages` 读不到,一律让任务失败并由该 job 的失败告警发出——不出报告好过出一份虚高的报告;**staging** 单独一行,缺失或过期只在报告里
  写明,不阻塞 production 报告。
- **Delivery section (#1645).** The weekly and monthly digest has a section "Delivery". For each env (`preview`, `staging`,
  `prod`) and each change kind (`app`, `sdk`, `infra`, `harness`) it gives the runs, the pass rate with a Wilson 95% interval,
  p50 and p90 of the `operation` and `post` seconds, and the 3 check ids that fail most. A run is the records of one env
  that one workflow run wrote; it passes when every record passes and it has a `post` record. The `operation` job of a
  production promotion uploads only its `operation` record, so the reader gets no `post` record of that run: such a run
  passes on the `production_marker` check of its `operation` record. The source is
  `python -m common.deploy.stage_record_reader list` (artifacts `stage-<env>-<phase>-<subject>`; see `ops.pipeline.md` §4.3), passed to
  `common/observability/digest.py` by `tools/watchdog_weekly_digest.py`; the maths is `common/observability/delivery_section.py`.
  A failed read shows as one line "stage records unavailable" and the digest still goes out.
- **Delivery board (#1644 Q1).** Each day at 21:00 UTC+8, `tools/delivery_board.py` sends one card with five delivery
  numbers and writes one SigNoz log record (`service.name = infra2-delivery-board`). [ops.pipeline.md](./ops.pipeline.md)
  section 2.0 defines the numbers and section 4.2 the card and the record.
- **账本文件的完整性**:类型不对的合法 JSON 与非法 JSON 一样视为损坏,移到 `*.corrupt.json` 后重新开始(否则每轮都会抛错、账本静默冻结);
  写入先 `fsync` 临时文件再原子 `rename`。
- **禁止**:把 `fail>0` 计入 100%/perfect · 信任畸形 day/signal/outage 抬高可用率 · 空账本报 100% · 在 Worker 里累加。
- **账本备份与留存**:原 R2 冷归档随 Worker 瘦身删除,在线账本保留 35 天热数据;宿主机账本目录存在时由 `tools/host_backup.sh` 归档为 `observability/availability_ledger` 并随离机备份长期留存。

> **天级日报(目标态,#425 T3)**:统一健康日报(探针绿/红、今日 fire/resolve、备份新鲜度、drift)发 Feishu,**其送达即投递自证**;"投递真断了"的硬信号留给独立带外 watchdog。6h 合成 `alert-delivery-canary` 已退役(它把投递自证做成了周期性告警);当前 bridge→Feishu 路径由 `lark-delivery-http`(配置有效 + Feishu 可达,不真发)、带外 watchdog 的 bridge `/health`、日报自身投递、以及真实告警共同覆盖。

---

## 7. 标准操作程序 (Playbooks)

### SOP-001: 响应 P0 告警
确认影响范围 → 按 [Infra-022 五类 P0 Runbook](../runbooks/infra022-p0.md)
30 秒定位（磁盘满、部署失败、容器 kill、Schema 分叉、Watchdog 报死）→
基础设施故障参考 [Recovery SSOT](./ops.recovery.md) → 状态页更新 Incident。
Runbook 入库仅交付操作路径；#723 要求的一次现场演练、完整告警分级与路由、
低流量 Canary 防误报及行动率 KPI 仍须单独验收。

### SOP-002: 接入飞书自定义机器人通道
1. 飞书群建自定义机器人,复制 webhook URL。
2. 写 1Password root vars + setup-approle:
   ```bash
   uv run invoke env.set FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/<token> --project=platform --env=production --service=alerting --type=root_vars
   DEPLOY_ENV=<env> uv run invoke vault.setup-approle --project=platform --service=alerting
   ```
3. 部署 bridge:经 `reconcile-iac-inputs.yml promote_prod=true`（由发布火车调 `tools.deploy_v2`）部署 `platform/alerting` → `DEPLOY_ENV=production uv run invoke alerting.status`。
4. 建 SigNoz channel:`invoke signoz.shared.create-api-key` → `invoke alerting.create-signoz-channel`。
5. 测试:`invoke alerting.test-feishu --message="Infra2 alert test"`。

### SOP-003: 接入飞书 App Bot 通道
开放平台启用机器人 + 发布 `im:message` 权限 + 拿 `chat_id`,写 1Password root vars(`ALERT_DELIVERY_MODE=feishu_app`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_CHAT_ID`)→ setup-approle → deploy_v2 → `alerting.test-feishu`。
可选 `FEISHU_REPORT_CHAT_ID`(#903,仅 app 模式):带 `delivery=report` 标签的推送(见 SOP-006)改投这个报告群;未设置时仍投告警群,不丢消息。报告卡片无论投到哪都以 `[报告]` 开头(§3.1)。bridge `/health` 的 `report_route` 显示当前走 `report-chat` 还是 `pager-fallback`。

### SOP-004 / SOP-004B / SOP-004C: 应用 OTEL 错误告警 + 全栈告警目录 config-as-code(#373 / #1106 / #1389)
1. bridge 健康 + SigNoz API key + Feishu channel(SOP-002/004 步骤)。config-as-code 告警规则目录跨 `finance_report/finance_report/observability/alert_rules.json`、`truealpha/truealpha/observability/alert_rules.json`、`platform/30.todo/alert_rules.json` 与 `common/alerting/standard_rules.py`(`common/observability_dashboards.py::load_alert_definitions`,#1389)统一加载与校验。
2. 应用定义(幂等):
   ```bash
   uv run python -m invoke fr-observability.shared.apply-alerts
   uv run python -m invoke fr-observability.shared.apply-dashboard
   uv run python -m invoke fr-observability.shared.print-alerts   # 离线看 payload
   ```
   **Apply and retry contract (#1550).** `apply-alerts` re-applies each rule by delete, then create.
   - A transient create failure (HTTP 502, 503, 504, 520 to 524, or no status) makes the task wait 2 s, then 5 s. After each wait, it lists the rules and creates again only when no new rule with that name exists. It makes at most 3 creates. An unreadable list, or one that holds no rule collection, never triggers a second create.
   - In the request helper, `GET`, `PUT` and `DELETE` retry the same way. `POST` never retries there. Each curl call is limited to 30 s.
   - If all creates fail, the rule stays missing and the task exits 1. The next apply restores it.
   - The task stops before the next rule's delete once 1200 s have passed. It leaves the remaining rules unchanged, names them in an error and exits 1.
3. **finance_report 规则目录(#1106 / #906)**:metric 规则渲染为 SigNoz v5 PromQL(`alertType=METRIC_BASED_ALERT`, `ruleType=promql_rule`, `condition.compositeQuery.queries[]`),error-log 规则渲染为 v5 builder `threshold_rule`(`queries[]` 里的 `builder_query`, `signal=logs`);SigNoz 拒任一规则即 fail 整个 apply(部分 apply 不算成功 GitOps)。写法约束见 §4.6。每条规则的判定(阈值、窗口、无数据):

   | 规则 | 触发条件 | 等级 | 无数据时 | 理由 |
   |------|----------|------|----------|------|
   | `FinanceReportBackendErrorLogs` | 15 分钟内 ERROR/CRITICAL/FATAL 日志 > 10 条(`in_total`,按分钟桶求和) | P1 | 不告警:没有错误日志就是健康 | #901 实测 backend 24h 约 626k 次调用中有 35 次错误;按每次错误约 1 条 ERROR 日志估算,平均每 15 分钟约 0.4 条(错误日志的真实条数未实测,apply 后需复核);单个失败请求或一次用户重试不会越线,持续失败(每分钟 ≥1 条持续 10 分钟以上)或爆发会越线。阈值 0 时每条孤立 ERROR 都会产生一对 FIRING/RESOLVED |
   | `FinanceReportHigh5xxRate` | 5 分钟内非探针请求中 5xx ≥ 5 次**且**占比 > 5%(`at_least_once`, 读 FastAPI 稳定 HTTP 指标 `http.server.request.duration.count`, 标签 `http.route` / `http.response.status_code`) | P0 | PromQL 规则不支持 `alertOnAbsent`;由下面的遥测缺失规则覆盖 | 分母不做 `clamp_min`,低流量时整体宕机也会触发;最少 5 次这个下限挡住偶发 5xx。探针路由 `/health`、`/livez`、`/readyz` (`infra2_sdk.service` probe routes) 同时从分子分母排除,否则健康的探针流量会把面向用户的故障稀释到 5% 以下 (#1465 已统一至稳定指标并移除 `*Stable` 过渡规则;#1816 删除已退役的 `/ping`、`/ping/toggle`) |
   | `FinanceReportP95LatencyHigh` | 非探针请求的 p95 > 3000ms,且在 10 分钟窗口的**每个点**都超出(`all_times`,5m rate, 读 `http.server.request.duration.bucket` 秒 * 1000) | P1 | 同上 | 2026-09-24 在线上只读实测 24h:排除探针路由后,持续 10 分钟超 3000ms 的次数为 0。SigNoz 会先丢掉 NaN 点再判 `all_times`,所以 query 用 `>= 0` 去掉 NaN,再用 `or on() vector(0)` 补 0:空闲的分钟会打断"持续"。#1816:排除探针路由与重路由 `/statements`、`/statements/[^/]+/approvals`、`/statements/[^/]+/runs`、`/reconciliation/runs`、`/chat`、`/chat/suggestions`、`/workflow/events`、`/workflow/status`。路由正则分不出方法,所以第二个选择器按 `http.request.method!="POST"` 把 `/statements` 与 `/statements/[^/]+/runs` 的 GET 读请求加回,只排除慢的 POST(上传与重跑);每个 `http.route` 记号必须匹配锁定的 finance_report `openapi.json` 路由或 `PROBE_PATHS`(`common/tests/test_alerting.py` 守护) |
   | `FinanceReportStatementParseFailureSpike` | 最近 15 分钟解析失败 > 3(`at_least_once`) | P1 | 同上 | 原先用 `in_total` 对重叠窗口求和,一次失败就会计成约 15 次 |
   | `FinanceReportRateLimitSaturation` | 最近 5 分钟限流拒绝 > 10(`at_least_once`) | P2 | 同上 | 同上,原先 3 次拒绝就会越线 |
   | `FinanceReportAsyncTaskFailures` | 最近 5 分钟有异步解析任务失败(> 0) | P1 | 同上 | 每次失败对应一个用户上传失败,需要处理 |
   | `FinanceReportInvariantViolation` | 最近 15 分钟 `finance.invariant.violation` > 0(`at_least_once`;backend 与 worker) | P1 | 同上 | 财务不变量被破坏表示解析结果的数据不正确,每次都要处理 (#1816) |
   | `FinanceReportClassificationFailureSpike` | 最近 15 分钟 `finance.statement_classification.outcome` 中 `failed` 或 `timed_out` > 3(`at_least_once`) | P1 | 同上 | 与解析失败规则用同一阈值;outcome 取值来自 finance_report `ClassifyOutcome` (#1816) |
   | `FinanceReportOutboxDeadLetter` | 最近 15 分钟 `finance.outbox.dead_letter` > 0(`at_least_once`) | P1 | 同上 | 进入死信的事件不会再投递,需要人工处理。`Outbox relay pass failed` 只有日志没有指标,由 `FinanceReportBackendErrorLogs` 覆盖 (#1816) |
   | `FinanceReportMarketDataSyncFailure` | 最近 15 分钟 `finance.market_data.sync_failure` > 0(`at_least_once`) | P2 | 同上 | 每日同步失败后汇率与价格会过期;该指标与 `Daily market data sync failed` 日志同时记录 (#1816) |
   | `FinanceReportStorageSweepFailure` | 最近 15 分钟 `finance.storage_sweep.failure` > 0(`at_least_once`) | P2 | 同上 | 孤儿 S3 对象清理失败只增加存储,不影响用户 (#1816) |
   | `FinanceReportBackendTelemetryAbsent` | 10 分钟内生产 backend 没有 `db.pool.size` 心跳样本(`absent_over_time`;#1465) | P1 | 本规则就是无数据告警 | `db.pool.size` 不依赖请求存在，连续 10 分钟没有样本说明 backend 挂了或 OTLP 导出断了。backend 整体宕机时由 `finance-report-api-public-route` 负责 P0 |
   | `TrueAlphaAppTelemetryAbsent` | 15 分钟内生产 `truealpha-app` 没有 `process.uptime` 心跳样本(`absent_over_time`;#1465) | P1 | 本规则就是无数据告警 | `process.uptime` 是 `truealpha_runtime.init_telemetry()` 注册的心跳(单位 s)，不依赖请求；稳定 HTTP 指标在安静的服务上无序列(探针路径被排除) |

   已知限制:cumulative counter 的某个 attribute 组合只在第一次计数后才出现,序列一出现就是 1,`increase()` 看不到这第一次;所以进程重启后第一次失败/5xx 不计入。`increase()` 会按窗口外推,值可能略高于真实次数(3 次拒绝可能算成约 3.75)。非探针流量很少,p95 可能只由几个请求决定;规则要求连续 10 分钟每分钟都超线,正是为了应对这一点。backend 健康检查自身的 p95 偏高(中位约 1.4s,最高 10s),另记在 #906。`FinanceReportReconciliationAnomaly` 已移出目录:它过滤 `outcome=~"failed|error|anomaly"`,而 app 只会发出 `auto_accepted|pending_review|accepted|rejected|superseded`,永远不会触发;app 发出真正的失败 outcome 后再恢复。apply 默认只记录不 prune,线上那条旧规则会保留(它本来就不会触发),需要时用 `--prune` 删除。
4. 先跑 schema canary:`gh workflow run apply-observability.yml --ref <ref> -f mode=canary`(建一条 disabled PromQL 规则验 v5 信封再删)。apply 应在 app 发完所有引用 metric 名后。
   **Canary cleanup contract (#1435).** The canary prints "passed" only after it reads the cleanup back:
   1. After a DELETE, it reads `GET /api/v1/rules`. The rule id and the rule name must be absent.
   2. It then reads `GET /api/v1/route_policies`. No route policy may have `name` equal to the rule id, or contain the rule id in its `expression`.
   3. A DELETE status is not proof. A read error, or an OK answer that is not a list, is a failure.
   4. If the rule is still listed, the canary sends the DELETE again, at most 3 attempts. It then fails with a message that names the rule id and the rule name.
   5. The canary never turns on `--prune`. A rule that the canary leaves stays until an owner-approved run of `apply-alerts --prune` removes it (see step 7). The steady-state apply only logs "would prune".

   SigNoz v0.105.1 facts, read from its source: (a) The only rule DELETE route is `DELETE /api/v1/rules/{id}`. `/api/v2/rules/{id}` has no route, and the web catch-all answers it with `200` and `index.html`. (b) `POST /api/v1/rules` stores the route policy of a rule with `name` equal to the rule id. (c) `DELETE /api/v1/rules/{id}` removes the rule row, the notification config and all route policies with that name in one database transaction. So the rule DELETE removes the route policy, and the canary still reads it back to catch an orphan. The canary before #1435 sent the v2 DELETE first and accepted its `200`. That matches the leftover rule `CanarySigNozPromqlPayload-39390600682`. It was not reproduced against production.
5. **投递自证(#973;apply 后必跑,只读 → 显式发一条)**:
   ```bash
   uv run python -m invoke fr-observability.shared.verify-alert-routing   # 只读:受管规则都绑定了飞书渠道名,渠道存在且唯一,目录之外没有遗留的受管规则
   uv run python -m invoke fr-observability.shared.verify-dashboard       # 只读:SigNoz 里恰有一份正确的看板(顶层 title、v5、widget 与 layout 齐全)
   uv run python -m invoke fr-observability.shared.test-alert-channel     # 显式:经该渠道真实发一条测试通知(POST /api/v1/testChannel),到飞书确认
   ```
   `verify-alert-routing` 失败(退出码 1)时按类别逐条列出:`unbound`(规则存在但 SigNoz 不会投递:没绑渠道名、绑了渠道 id、`usePolicy=true`、被禁用)、`missing`(目录里的规则缺失或重名)、`channel`(渠道不是恰好一个)、`stale`(带受管标签但已不在目录里的规则)。`unbound`/`missing` 用 `apply-alerts` 修;`stale` 只用 `apply-alerts --prune` 删。它证明"绑定已存下",不证明消息到达;到达要看飞书里的测试卡片,以及 `docker logs platform-signoz | grep "stage for receiver missing"` 在之后 24 小时内为 0。
6. **看板去重(#934)**:`apply-dashboard` 按精确标题查找并原地更新(PUT);旧 apply 存的套了 `data` 外壳的行也算同一个看板(顶层没有可用 `title`、`data.data.title` 是目录标题),原地改写成正确形状,不再新增。同标题的多余副本**默认只报告 id,不删**;owner 批准后用 `apply-dashboard --delete-duplicates` 删除,只删标题完全相同的多余行,更新成功之后才删,并用重新列表确认已删除。
7. **合并后的 owner 批准流程(#973 / #934,生产 apply 是 owner 保留权限)**:The only trigger of `apply-observability.yml` is `workflow_dispatch`. A merge to main does not run it (#1416). The dispatch with `mode=apply` runs `apply-alerts` and `apply-dashboard` (no prune, no duplicate delete). Then, in this order:
   ```bash
   uv run python -m invoke fr-observability.shared.verify-alert-routing                # 此时仅剩 stale 一类(线上遗留的 FinanceReportReconciliationAnomaly,#906 已把它移出目录,它仍绑着渠道 id)
   uv run python -m invoke fr-observability.shared.apply-alerts --prune                # 一次性:删除上面这条受管遗留规则
   uv run python -m invoke fr-observability.shared.verify-alert-routing                # 必须退出码 0
   uv run python -m invoke fr-observability.shared.apply-dashboard --delete-duplicates # 删除 23 份旧看板里多余的 22 份
   uv run python -m invoke fr-observability.shared.verify-dashboard                    # 必须退出码 0
   uv run python -m invoke fr-observability.shared.test-alert-channel                  # 到飞书确认测试卡片
   ```
   The owner-gated CI route for the `apply-alerts --prune` step is `apply-observability.yml` with `mode=prune-alerts`. It applies alert rules with `--prune` and never applies dashboards (#1435).
   `--prune` 只删带受管标签(`source=infra2/finance_report-alerts`)或 `Canary*` 的、目录之外的规则,不碰手工建的规则。**预期的一次性噪声**:这是 SigNoz 告警第一次真正能投递,首次 apply 之后可能一次性收到几条积压状态的告警,2026-10-01 18:43 触发后一直重试的 `FinanceReportBackendTelemetryAbsent` 也可能冲出来一次。这是预期现象,不是重复告警。

### SOP-005: Cloudflare 带外 watchdog(轻量带外,边缘 30min;#904)
活在 [`cloudflare/infra-watchdog`](../../cloudflare/infra-watchdog/),**直发 Feishu**(不经它要验证的 bridge,email 兜底)。只判 VPS 自己报告不了的(§1.1),归属记于 [`watchdog-signals.yaml`](watchdog-signals.yaml);细节见其 README。
- **报警,只报 production**:prod 探针心跳过期 → P0 host-reachability「VPS 或它的出网中断」;`ops-checks-scheduler` 心跳过期(> 93600 s / 26 h,由 `watchdog.yml` `watchdog` 定时运行上报)→ P0 `ops-scheduler`「`ops-checks` 定时调度未按期心跳」(不写入 VPS `/outages`);v2 探针心跳新鲜但 `ok=false` **连续 2 次运行** → P1 alert-pipeline,带 runner 的 `detail`,**连续 2 次** `ok` 才 RESOLVED(翻转的循环不报);**v1 心跳的 `ok` 视为未知**(v1 runner 任一探针失败即 `ok=false`,不代表循环坏了),不报也不恢复。3 个产品外部入口(`dokploy`、`finance-report-web`、`truealpha-web`)每次运行各 GET 一次、**无 run 内 sleep 重试**,连续 2 次失败 → P0 host-reachability。
- **入口抑制(VPS 已报则不重复报)只在全部成立时生效**:心跳新鲜、`schema: 2`、`ok` 不为 false、`failing_public_routes` 列出该路由(#903:只列已投递且仍活跃的告警)、且 `last_delivery_ok_at` 不早于上一次看到该入口健康的运行(`since` − 一个 cron 间隔,故障只可能始于其后)。维护期(列表为空)、runner 从未报过该路由、循环不健康、投递过旧或 v1/过期心跳——都**不**抑制。抑制每次运行重新评估,条件一失效当次即报;原因记在 `/status`。staging 心跳只记录、在 `/status` 展示,从不报警。其余公网路由全部由 VPS in-band 探针报(SOP-006)。
- **部署顺序**:先部署 #903 的 runner(心跳 v2),再部署 Worker。反过来时 v1 心跳的 `ok` 被当作未知:循环/投递失效的 P1 在 runner 升级前缺席(覆盖空洞而非噪音),入口抑制也不生效(可能与 VPS 重复报)。
- **实测检出时延**(`test_cloudflare_watchdog_kv_budget.py`,VPS 在 30 min cron 窗口内每分钟各死一次):入口告警 31–60 min,心跳过期「VPS down」82–111 min;入口告警总是先到。
- **告警状态按故障身份**(`<env>:<name>:heartbeat-stale|heartbeat-unhealthy|entrypoint`),仍活跃的告警至多每 6 h 重发一次(块标 `仍在告警`),detail 变化不算新告警,RESOLVED 写明恢复了什么、坏了多久;一次运行的所有事件合成一条消息,格式见 §3.1。未送达的告警不标记已发,本次运行失败(死人开关收 `/fail`),下次重试。config-preflight 失败(JSON 错、有效配置为空、缺 KV)单独报,且不"恢复"任何它没法评估的告警。
- **心跳契约 v2**(#903 runner 侧):`schema: 2`、`last_delivery_ok_at`、`failing_public_routes`;`ok` 表示探测循环健康。无 `schema` 的 v1 载荷照收,新字段记为未知。
- **`/status`** 报 Worker **自身**健康(最近一次运行新鲜、配置有效、投递成功),不是目标是否健康——GitHub 日级审计据此判 watchdog-liveness。存储的每段自由文本(心跳 `detail`、投递错误)截到 300 字符,`/status` 每字段再截到 120 字符,最坏事故下整体 < 4 KB(GitHub 只读 16384 字节;有测试)。`/outages` 见 §6。
- secrets:webhook 模式 `FEISHU_WEBHOOK_URL`;app 模式 `FEISHU_APP_SECRET`;两者 `HEARTBEAT_TOKEN`、`WATCHDOG_STATUS_TOKEN`(源 1Password `Infra2/bootstrap/cloudflare-worker`;`INFRA2_WATCHDOG_HEARTBEAT_TOKEN` 同 `HEARTBEAT_TOKEN`)。
- 部署:首次 `cd cloudflare/infra-watchdog && wrangler kv namespace create WATCHDOG_STATE && wrangler secret put ... && wrangler deploy`;之后由 `deploy-cloudflare-watchdog.yml` **手动 dispatch** 部署,输入必须是 owner 批准的 main 精确 head SHA(`approved_sha`);合流本身不部署。再配 probe runner heartbeat:`env.set INFRA_PROBE_HEARTBEAT_URL=.../heartbeat` + `INFRA_PROBE_HEARTBEAT_TOKEN`(prod+staging)→ 经 `reconcile-iac-inputs.yml` 部署。
- **预算(#904 验收)**:每次运行子请求 = 3 个入口 GET + 2 个 prod 心跳读 + 状态读 + **恰好一次** KV 写 + 死人开关 = 8;报警运行 +token+send = 10;Feishu send 失败转 email = 11。KV 写:转换时写状态文档(告警、入口连续失败、失联边沿、运行记录),否则只写 `watchdog:last-run`。runner 心跳 verdict 每 `WATCHDOG_HEARTBEAT_MIN_WRITE_INTERVAL_SECONDS`(1800)刷新,verdict(`ok` 或失败路由集合)变化提前写,每 key 每 UTC 日至多 24 次;liveness ping **不得改写** verdict;`ops-checks-scheduler` 间隔 43200 s、状态变化至多 2 次/天(上限 4/天);只存 `WATCHDOG_HEARTBEATS_JSON` 里的 key。最坏 `2×(48+24)+4+48=196/天`,健康日实测 145。事故先例:2026-09-15/16 liveness 与失败 verdict 交替、每次交替都写 → 1198 / 1157 put/天。证明:`common/tests/test_cloudflare_watchdog_kv_budget.py`(node 回放整日两个 runner + 48 次 cron)与 `common/tests/test_cloudflare_watchdog.py`(行为契约);CPU 本地测不了,部署后以 Cloudflare 分析验收 cron CPU p99 < 5 ms;每日 `tools/secrets_reconcile.py` 报告 `cloudflare.kv.write` 近 7 日 + 今日趋势。

### SOP-005B: GitHub 兜底带外 watchdog(日级)
活在 GitHub Actions(在 infra2 宿主之外),**日级**;入口 `tools/out_of_band_watchdog.py`,逻辑在 `common/observability/out_of_band_watchdog.py`。按 §1.1 **只 page 本层拥有的故障类**,其余只报告(#908):
- **Page(直发 Feishu 告警群;同一结论只在身份变化时呼,见下「跨运行去重」)**:`cloudflare-worker-status`(watchdog-liveness,**存活 = 在跑且能投递**:Worker 最近一次运行 ≤ 其 `WATCHDOG_STATUS_MAX_AGE_SECONDS`(值从 `cloudflare/infra-watchdog/wrangler.toml` 读,不另抄一份)且该次运行无 `deliveryError`;超龄、未来时钟偏差 >300s、从未运行、投递失败、`/status` 读不到 = 红)· `infra2-backup-production` 与 `infra2-restore-rehearsal`(data-protection)· `estate-scheduler-liveness`(peer-scheduler)· `infra2-scheduled-job-start`(scheduled-job-start)· **watchdog 自身失效**:任何 `configuration` 失败(缺 SSH 配置、缺或被拒(401/403)的 `DOKPLOY_API_KEY`、缺 status token、registry 读不到)与报告通道缺失/投递失败。
- **哪些检查只报告由 [`watchdog-signals.yaml`](watchdog-signals.yaml) 决定**:`primary_owner: github` 且 `type: report` 的信号只报告(`dokploy-status:*` 各单元归入已注册的 `infra2-dokploy-status`);**其余一律 page**,包括只经 `vars.INFRA2_WATCHDOG_{HTTP,SSH}_TARGETS` 加入、registry 与审计都看不到的 target(未知 ≠ 只报告)。registry 读不到 → 全部 page(fail loud)。
- **只报告(日报,infra2 reports 群,`common/alerting/delivery.py::deliver_infra2_report`,`INFRA2_REPORTS_FEISHU_{APP_ID,APP_SECRET,CHAT_ID}`)**:`infra2-public-entrypoint`、`infra2-ssh`、`infra2-docker`、`infra2-docker-health`(命令仍强制:任何 `unhealthy`/`starting`/`Restarting`/非零退出容器即红,不可移除)、`infra2-alert-bridge`、`infra2-backup-staging`(staging 永不 page)、Dokploy 状态族。它们照常运行、照常出结论,失败汇成**一条**日报;另附信息行:Worker 那次运行已自行投递的发现(`ok`/failures——Worker 已 page 过)与过期的 Dokploy 记录。**全绿的一天本 job 不发日报**:其它日报的送达已自证报告通道(§2)。
- **Dokploy 过期记录(#908)**:只凭**单元级**运行时证据判过期——经 SSH 按 compose project(`appName`)列出该单元自己的容器:全部 running 且 healthy(或无 healthcheck;one-shot 以 0 退出亦可),且带 `CONFIGURATION_SHA256` 的容器全部等于 Dokploy compose env 当前的 `CONFIGURATION_SHA256` → **过期记录**,列入日报供对账(ops.standards.md Rule 4),不算失败。全机 `infra2-docker-health` 绿**不算**证据(看不见拉镜像失败后旧版本仍健康运行);记录年龄也不算:超过 72h 且无单元证据 → 仍是(只报告的)失败,标注"old record"与年龄。无 SSH、列不出容器、输出读不懂 = 无证据。
- secrets:`INFRA2_WATCHDOG_SSH_{HOST,USER,PRIVATE_KEY}`、`INFRA2_WATCHDOG_WORKER_STATUS_TOKEN`、`DOKPLOY_API_KEY`、Feishu 告警投递 secrets + `INFRA2_REPORTS_FEISHU_*`(只注入 "Run watchdog" 与 "Build and send daily positive stability report" 两步的 env,不进 watchdog job env)。退出码:有 page 为 1,仅报告为 0。结构化日志 `watchdog.check` 带 `route: page|report`(周 digest 只把 `page` 算作需召回的告警),过期记录为 `status: stale`。告警投递异常时发 `watchdog.delivery.failure` + 开 GitHub fallback issue(label `watchdog-alert-fallback`)+ 非零退出。
- **跨运行去重:同一结论只呼一次,持续的改报日报(#962,与 #903 同构)**:#962 实测 10 天 28 页只对应 3 个持续条件(`infra2-backup-production` 10、Vault self-refresh audit 9、Daily facet reconcile 9),因为这些 job 的发页步骤"有已确认的失败就呼"且没有跨运行记忆。现在发页经 `common/observability/page_dedup.py`:**结论身份 = job + 每条发现的稳定 key**(`service::check` / 漂移对象与 verdict / 配额名;**绝不含读数、年龄、大小、计数、时间戳、运行 URL**——读数进 key 等于每天都是新页)。**聚合多个单元的检查按单元记 key**:`infra2-backup-production` 的 key = `<检查名> [<failure domain>/<级别>] <失败单元>`,单元取自校验器的结构化结果(`CheckResult.units` = `service_id:severity:summary`,summary 是校验器的固定短语,读数在 `evidence`、不在 summary;清单为空、manifest 缺失/非 JSON/环境不符、校验器抛异常各有自己的 mode token),**不从详情文本里正则**。于是 1 个制品失败 → 5 个、换了一个制品、同一制品改成另一种失败方式、`backup`/P1 变 `configuration`/P0,都是新身份、会呼;只有年龄、大小这类读数变化不会。`guard:canary-verify-staging` 按 `<槽位>:<检查项>` 各记一个 key(依赖失败记到依赖名,远程脚本中断只记一个 `remote:<段>`)(#2181:三天三个不同原因曾共用一个 key,后两个没有呼人)。**身份故意不含读数**:同一单元内的恶化(更老、更大、更多)**不呼人**,体现在每天的 `[报告] 仍未恢复` 里——该报告带当日详情行(读数、年龄、配额占比),看日报的人看得到。已知残余:单单元检查(如恢复演练)在同一 domain/级别内换了失败原因(从没跑过 → 过期),身份不变,同样只在日报详情里体现。**身份集合变化才呼**:首次出现、新增一条、消失一条而其余仍在(带完整新集合重呼)、全部恢复(一条 `✅ [已恢复] …`,写明恢复了什么与持续多久,§3.1)。**身份不变的后续日子**改投 infra2 reports 群:`[报告] 仍未恢复 · 第 N 天 · <job>`(N = 当前身份首次呼出起的自然日,owner 时区);报告群未配置或投递失败 → 回落**呼人**(宁可多呼,不静默)。适用:本 watchdog 的发页、`audit` / `facet-reconcile` / `vault-self-refresh-audit` / `secrets-reconcile` 的告警步骤(这四个 job 各加一个 `success()` 步骤做恢复判定;失败但无已确认发现的运行**既不呼也不判恢复**,状态原样保留,因为瞬时查询失败不是恢复)。**没评估到的检查不算恢复**:判恢复时,属于本次没真正跑到的检查的已记录发现原样保留(`unevaluated` key 前缀)——audit 跳过的守卫或未生成 `staging.provider_regression` `StageRecord` 的钩子段(`DEPLOY_GUARD_AUDIT_REPORT` + `stage-records`)、facet 跳过的 section(缺 Cloudflare 凭据、401/403)或有 blocker 的 section(job 绿也可能是因为跳过,由 `main()` 把没跑到的 section 写进 `FACET_RECONCILE_OBSERVATION`,没写则一律不判恢复)、vault 里对"可 fail 的检查"只回了 `info`("could not compare",`deployed-template`;报告由 `main()` 存进 `VAULT_SELF_REFRESH_AUDIT_REPORT`)、secrets 没读到的 quota 段 / 在 1Password 不可用时对账的 store(`note`)/ 整份报告缺失。其余已评估的检查照常恢复。
  - **状态 = 每个 job 一条 GitHub issue**,标题**精确等于** `ops-checks paged: <job>`(label `incident`),正文末尾 `<!-- infra2-page-dedup {json} -->` 记身份指纹、(去敏的)key 列表与起始时间。复用 issue 留痕的客户端、列表、去敏与运行模式(`issue_trail_mode`),**但不复用它的 issue**:留痕 issue 由 job 的**最后一步**开出、与页是否送达无关,把它当"已呼"会让一次没送达的页第二天被当成已呼而吞掉;这里**状态只在页送达之后才写**,页送不出去则抛错、不记录,下次再呼。正文进公开仓库:key 去除密钥型环境变量的值与 IP;只认 Actions bot 或仓库 owner 开的 issue(陌生人伪造同名 issue 不能让 pager 静音)。
  - **读不到状态就呼人**:列表失败、marker 读不懂、缺 token、决策代码自身抛异常,一律按改动前的行为呼(列表失败不新建,以免重复);页送达后状态写失败 → 步骤红(下次重复呼,不静默)。模式沿用留痕:schedule 或 main 上的普通 dispatch = 可开/改/关;带 drill 上限或非 main 分支的 dispatch = **可呼可报,但不记录状态**(drill 记下的身份会被下一次定时运行当成"已呼过",把真正的首呼吞成"仍未恢复"),**永不关闭、不改写、不发 RESOLVED**;`dry_run` = 不读不写、不投递(只打印);`ssh_targets_override` = 去重关闭,照旧呼、不写。drill 若遇身份未变则只进报告群,不再重呼。RESOLVED 已送达但 issue 关不掉时,先写入"已清除"marker(查找时视为无状态),故同一身份复发仍按首次呼,而不是"仍未恢复 · 第 N 天";marker 也写不了则状态原样保留、下次再判恢复。结构化日志:被去重的日子仍发 `watchdog.delivery.success`(`route: github-actions->infra2-reports`、`deduplicated: true`),周 digest 的召回统计不会把它算成漏报;RESOLVED 发 `watchdog.resolved.delivery.success`。权限:`issues: write` 只授予 `audit`、`watchdog`、`facet-reconcile`、`vault-self-refresh-audit`、`secrets-reconcile` 五个 job(job 级,`GITHUB_TOKEN` 只注入用到它的步骤)。证明:`common/tests/test_page_dedup.py`(身份、决策表、按天序列、读失败/送达失败/写失败、dry-run、drill)与 `test_out_of_band_watchdog.py` 的 main() 整日回放;去掉身份比较或让读失败静音,这些测试变红。
- **Issue 留痕(truealpha#876 W4)**:Feishu 之外(不替代),job 末步 `tools/watchdog_issue_trail.py` 为**每个红的 page 检查**维护一个 issue,标题**精确等于** `ops-checks watchdog is red: <check>`(label `incident`):红 → 已开则评论最早那条、否则新建;允许关闭的绿运行 → 评论并关闭同名 issue。**只报告的检查不记录结论、不开 issue(#908)**;在它们身上暴露的 watchdog 自身失效(及报告通道/registry 失效)记为 `out-of-band-watchdog` 这一步自己的红结论,下一次干净记录即关闭。**退役清扫**:各来源都已记录、且都声明记录完整(registry 读不到时 watchdog 声明不完整)时,允许关闭的运行把「无人再记录」的 trail issue(检查已改为只报告或已删除)评论并关闭;任一来源缺失或不完整则不清扫。各步把结论追加到 `INFRA2_WATCHDOG_VERDICTS_PATH`(`out-of-band-watchdog`、`iac-runner-health` 两个来源);**某来源没记录 = 该来源自身为红**(崩溃不等于安静)。列表失败**绝不**转为新建(警告,下次重试);列表成功后写失败 → 退出 1。issue 正文进公开仓库:去除 job 密钥型环境变量的值与 IP。模式(`common.observability.issue_trail.issue_trail_mode`):schedule 或 main 上的普通 dispatch = 开/评/关;带 drill 上限或非 main 分支的 dispatch = 只开/评、永不关闭;`dry_run` 或 `ssh_targets_override` = 不写。权限:`issues: write` 只授予 watchdog job(digest job 为 `issues: read`),不在 workflow 级(每个 job 只拿它用到的权限)。心跳步(#1877,`common/observability/scheduler_heartbeat.py`)是第三个来源 `ops-checks-scheduler-heartbeat`,检查名 `ops-checks-scheduler-heartbeat-send`:定时运行记录发送成功或失败(失败为 P1 `ops-scheduler`),手动运行不发送、记录为跳过(既不算绿也不算退役,已开的 issue 保持打开);该步未记录即为红。发送只依赖标准库,依赖安装失败时心跳仍发出。
- **Estate 定时 workflow 存活(#1432,取代 truealpha#876 W5)**:truealpha 的 `scheduler-liveness` workflow 已随 truealpha#1589 删除,其对等检查一并移除;`estate-scheduler-liveness` 在 infra2 内取而代之(`common/observability/estate_scheduler_liveness.py`)。对 `ESTATE_REPOSITORIES`(truealpha、infra2、finance_report、infra2-sdk,与旧 workflow 同一清单)经 GitHub API **发现**每个定时 workflow(workflow 列表 → 默认分支上的文件 → 解析 YAML 的 `on.schedule[*].cron`,支持 flow 写法、带引号的键与被 PyYAML 读成布尔 `True` 的 `on`;不写死任何 workflow 名或周期;非 `.github/workflows/` 路径跳过)。红:状态为 `disabled_*`(DISABLED);已列出的 workflow 其文件已不在默认分支、且曾按 schedule 运行过(DISABLED;从未按 schedule 运行的是仅存在于分支的 workflow,跳过);最新**已起 job** 的 schedule run(`created_at`,`startup_failure`/排队不算)早于该 workflow 自己的上限(2×最大间隔 + 1h,如 `41 */6 * * *` → 13h,`17 2 * * *` → 49h);有 schedule run 但没有一个起过 job,且其中有 `startup_failure` 或排队已超过 1h(`QUEUED_RUN_ALLOWANCE`)的 run(STALE;新 workflow 首个 run 排队不足 1h 为 OK;两个列表中的同一 run 按 run id 只计一次);从未按 schedule 运行且文件在默认分支最后变更早于上限;YAML 无效、`on` 写了 `schedule` 却无 cron(`on: schedule`、`on: [push, schedule]`、`schedule: []`、`schedule` 项无 cron;GitHub 不会运行,INVALID)、cron 无法测量(INVALID);任何读取失败、列表被截断(不可验证即红,重试一次);整个 estate 找不到任何定时 workflow(空 ≠ 绿)。最新 tick 取两个见证(`?event=schedule` 与未过滤列表)中较新者。页的身份按红的 workflow 逐个记 key(`repo:path:status`,不含年龄或时间),所以第二个 workflow 停摆会再呼,读数变化不会。令牌:四个仓库均为公开仓库,Actions 读取不需要跨仓库权限,`GITHUB_TOKEN` 只用于提高速率限额;读取被拒(401/403)即 `UNVERIFIABLE` 红。**已知缺口(未检测)**:从默认分支删除的定时 workflow **不会**被发现——实测 GitHub 的 workflow 列表不返回 `deleted` 状态的条目(truealpha `scheduler-liveness.yml`,id 359536403,按名字查询为 `state=deleted`,但不在列表中),也没有注册表说明它应存在。**`watchdog.yml` 自己的调度器由 Cloudflare Worker 带外看护(#1448)**:承载本检查的定时运行评估的是 estate workflows,而 `watchdog.yml` `watchdog` 定时运行每次都会向 Worker `POST /heartbeat` 上报 `ops-checks-scheduler`,超 26 h(`93600 s`)未上报即由 Worker 带外直发 P0 `ops-scheduler` 告警。GitHub 平面为日级,故发现延迟 ≤ 上限 + 24h。演练:`workflow_dispatch` `task=out-of-band-watchdog` + `peer_liveness_bound_cap_hours=0`(上限只能收紧)→ Feishu page(同一身份已呼过则只进报告群,#962)+ issue 开/评,且该运行不会关闭 issue;下一次定时运行(或 main 上的普通 dispatch)以实测上限变绿并关闭。
- **定时 job 未启动(#1101)**:`infra2-scheduled-job-start` 列出 `ops-checks.yml` 与 `watchdog.yml` 最近 26h 的 schedule run;结论为 `failure`、没有 runner 且没有任何 step 的 job 即为发现(GitHub 在它启动前就判了失败,它自己的 `Alert on failure` 没跑,page-dedup 也没开 issue;estate-scheduler-liveness 把这次 run 记为一次 tick)。启动后才失败的 job 不算(它自己会报);排队中被同一槽位的新运行取代而 `cancelled` 的 job 也不算(检查已由新运行完成)。去重身份 = 未启动的 job 名集合(不含 run id、时间),新的 job 未启动会再呼。读失败重试一次,仍读不到 = 红。#1086:canary job 与所在 run 用同名 `concurrency.group`,2026-10-06 06:59 UTC 的定时 canary 就这样失败且无人报。
> **已知外部极限**:若 watchdog 与 Feishu/Lark 用的所有外部通道**同时**不可用,本仓库**没有第三条独立人工通知通道**(#425 月级/兜底范畴)。

### SOP-006: In-band 服务探针(分钟级)
`INFRA_PROBE_SPECS` 由各服务 `deploy.py` Deployer 的 `ProbeFacet` 声明渲染(#541 单一声明点:聚合器 `common/observability/probe_specs.py::render_probe_spec_text()` 经 `AlertingDeployer.compose_env_base()` 注入 Dokploy env;由 `common/tests/test_probe_specs_equivalence.py` 测试渲染规则)。循环 `INFRA_PROBE_INTERVAL_SECONDS=60`(快检);通知分离:`FAILURE_THRESHOLD=3`、`RECOVERY_THRESHOLD=2`、`INFRA_PROBE_RENOTIFY_SECONDS=0`(#903:不按定时器重发,见下)。优先 Docker 网络目标;公网路由由下述 `PUBLIC_ROUTE_PROBE_SPECS` 在带内探测并报警(#904 起 Cloudflare 只留每产品 1 个外部入口;`error code: 1010` 归类 `probe-client-blocked`)。每轮结果同时计入可用率账本(§6)。spec 格式 `name|kind|target|expected|severity|timeout|depends_on|service_id`;kind=http/tcp/command。第八字段强制绑定 registry。`depends_on` 链命中失败 root → 级联抑制(环路 fail-closed,见 `tools/infra_probe_runner.py`)。dry-run:`ENV=staging INFRA_PROBE_DRY_RUN=1 uv run python tools/infra_probe_runner.py --once --json`(探针环境无默认值,#1208:变量与顺序见 `common/observability/probe_environment.py`;缺失或未知时 runner 以 `EX_CONFIG` 退出,不会按生产处理)。

**公网路由探针(#543,反转 #209)**:`PUBLIC_ROUTE_PROBE_SPECS` 由各服务的 `PublicRouteFacet` 声明渲染(`common/observability/probe_specs.py::render_public_route_spec_text`,域名渲染期解析、无 `$` 传输);prod_only 服务只渲染生产、非生产一律降为 warning。每个渲染出的 `*-public-route` 名字必须是已注册 signal(`common/tests/test_infra_probes.py` 锁定)。

**内部 signal 注册派生(#543)**:`watchdog-signals.yaml` 的 `primary_owner: internal` 条目不再手写,由 `common/observability/signal_entries.py` 从 ProbeFacet+SignalFacet 派生(声明探针即注册 signal);`watchdog_consistency_audit.py` 加载时合并派生条目、拒绝手写 internal 条目,并对派生条目强制 #425 T5 tier/type/debounce 校验;跨平面条目(cloudflare/github/self/excluded)仍手写。`common/tests/test_watchdog_signal_entries.py` 测试派生规则。

**降噪、日报摘要与心跳 v2(#903)**:#901 实测 30 天 2,445 条飞书消息只对应 57 个 (告警, 对象);单条公网路由故障每 26 分钟重发、16 天 870 次。
- **去重身份与逐探针去抖**:失败的身份只是探针名、kind、failure domain(`probe-client-blocked` / `service-or-route`)。读数(`observed`/`summary`)只进卡片展示:资源探针每轮读数不同,哈希读数会让去抖永远达不到阈值、并让已发出的故障随读数变化反复重发。去抖**按探针**计:每个失败身份各自数连续失败,流的"呼叫集"= 越过 `FAILURE_THRESHOLD` 的探针 + 已呼出且仍在失败的探针;推送只列呼叫集。于是一个隔轮失败的兄弟探针既不会拖住一个硬挂的探针(整集合去抖时它永远到不了阈值),也不会在已呼出的故障上反复重发;呼叫集为空时才计恢复。
- **不按定时器重发**:`INFRA_PROBE_RENOTIFY_SECONDS=0`。已发出的故障只在失败集合身份变化时再发(新探针加入/离开、failure domain 变化、round-trip 从 misconfigured 通道升级进正常流——升级即身份变化);恢复照常发 resolved。正数仍可显式配置,恢复旧的定时重发。
- **每日摘要(报告)**:持续失败超过 24h 的流,在越过 24h 的那一轮发一次 `InfraProbeChronic`,之后每个 UTC 日至多一次;带 `delivery=report`,是报告不是告警(§2 铁律:定时器发出的都是报告)。与 breakdown watcher 的 `ContainerBreakdownChronic` 同构。
- **投递失败不丢**:bridge 非 2xx 时该流状态回滚,下一轮重发(resolved 也一样)。失败按流记录,心跳随之变红;该流重发成功、或该流已没有待发内容(例如页还没送达探针就恢复了)时清除。一直失败的投递(如报告群 id 配错)每轮重试、心跳一直红。
- **心跳契约 v2**(Worker 侧见 Phase 3):`POST /heartbeat` 保留 `env`/`name`/`ok`/`detail`/`timestamp`/可选 `liveness`,新增 `schema: 2`、`last_delivery_ok_at`(最近一次 bridge 2xx 的 epoch 秒,从未成功为 0,持久化在 runner state,state 文件位于命名卷 `probe-state`,容器重建(重新部署)后也不丢,#960)、`failing_public_routes`(排序;**本轮仍在失败、且 runner 已成功投递其告警且该告警尚未 resolved** 的公网路由探针——Worker 只对这些路由让出自己的入口告警,所以未达去抖阈值、告警未送达、维护窗口内都为空,见 #911)。**`ok` 只表示探测循环自身健康**:仅在某组运行抛异常、state 写盘失败、或某个仍待发送的推送投递失败时为 false,`detail` 写明哪一项(如 `bridge delivery failed: HTTP 502 (infra-service)`、`group infra-service raised TimeoutError: …`);探针失败不再是心跳失败。liveness ping 携带上一轮的这两个字段。一组抛异常不再中断整轮:其他组照常告警、state 照常保存。
- **staging 与预览不呼人**:只有**白名单**里的非生产环境只报告——staging 与预览槽位(`common.alerting.is_report_only_environment`,先经 `common.core.environ.normalize_env_name` 归一:`stg` 即 staging,`pr-5`/`branch-main`/`commit-…`/`tag-…` 即预览);`prod`、拼写错误、未设置一律按生产呼人,宁可呼人也不静默。同一判定用于:staging runner 的推送带 `delivery=report`;host 资源探针、breakdown watcher、deploy-queue guard 的 prod-only 闸门(Dokploy 与 Docker 引擎共享,staging 副本空转)。breakdown watcher 只在 production runner 运行却能看到整台宿主的容器:容器的环境取规范标签 `party.zitian.infra.environment`,缺标签时才由 compose project 与名字推断(`-staging`、预览槽位的 `-{pr,branch,commit,tag}-…`);staging/预览容器只进每日摘要、从不呼人(也不发 resolved)。`ContainerBreakdownChronic` 按受众拆开:staging/预览行是报告(`delivery=report`),生产行(stay-resolved floor 内的重坏、呼出后仍坏着的故障)仍发告警群——它们只在摘要里出现。
- **路由**:bridge 按 `commonLabels.delivery == "report"` 把报告投到 `FEISHU_REPORT_CHAT_ID`,未配置则回落告警群(SOP-003);报告卡片标题恒以 `[报告]` 开头(§3.1)。

**常驻拓扑(#543 单 sidecar)**:probe-runner(`platform-alerting-probes`)是仓库唯一常驻进程;container-breakdown watch 与 deploy-queue guard 以 `ResidentWatcher` 插件(`common/observability/watchers/` 与 `common/observability/watchers/resident.py`)在其循环内自节奏运行,故障隔离、由 runner 的 healthcheck/heartbeat 兜底(挂起 watcher → state file 过期 → compose healthcheck 重启)。新增常驻能力 = 新增 watcher 插件,不新建 sidecar。
> ✅ **`alert-delivery-canary` 已退役(#425 T3)**:它把"投递自证"做成了 6h 周期性告警(报告当告警),是 #425 禁止的反模式。bridge→Feishu 路径现由 `lark-delivery-http` + GitHub 日审计的 bridge `/health` 报告行 + 日报投递 + 真实告警覆盖,告警频道不再被合成事件刷屏。

### SOP-007: Dokploy route canary(已退役,#543)
> ✅ **已退役**:每小时部署合成 compose 的 route canary(`tools/dokploy_route_canary.py` + `common/dokploy_route_canary.py`,约 1000 行)整体删除,不设观察期。其原有覆盖由更便宜的常驻机制承接:公网路由可达性 → `PublicRouteFacet` 声明渲染进 probe runner(SOP-006)+ Cloudflare watchdog;Dokploy 控制面/部署状态 → 带外 watchdog 的 `run_dokploy_status_check`(缺 `DOKPLOY_API_KEY` fail-closed 归类 `configuration`,签名由 canary 移交);部署卡死 → deploy-queue guard(常驻 sidecar 插件)。真实 preview 路由回归由 app PR preview 流程自身承担。

### SOP-007B: deploy_v2 预览位探针(已退役,#1477)
> ✅ **已退役**:把 App 部署到保留预览位的 deploy_v2 探针(`ops-checks.yml` 的定时/PR job、`deploy.yml` 的部署前预检 job 及其 CLI)整体删除。Canary 只指 Canary Todo(`platform/30.todo`,见 [`platform.canary_todo.md`](platform.canary_todo.md)):它每 60 s 在 staging 与 production 写 Redis、在 Postgres 执行应用角色登录与临时表写读删、对 S3 写读删。生产保护不变:prod deploy 须通过 `reconcile-iac-inputs.yml promote_prod=true` 的 `upstream_post` 门禁与 `production` environment 的 owner 批准。

### SOP-008: 可用率账本 + 日报/周报/月报
- 账本:部署 platform/alerting 后,宿主机 `/var/lib/infra2-availability-ledger${ENV_SUFFIX}/availability-ledger.json` 应每分钟更新(`updated_at`);Worker `GET /outages`(status token)列出 production 失联边沿。
- 日报与周报/月报:`watchdog.yml` 的 `watchdog` job 每日运行 `tools/stability_report.py --daily`,经 SSH 读两环境账本 + 取 `/outages` → Lark;7d 周报与 30d 月报(每月 1 日 `--monthly`)在 `watchdog.yml` 的 `digest` job 由 `tools/watchdog_weekly_digest.py` 汇总(#1385, #1392);本地
  `INFRA2_STABILITY_REPORT_DRY_RUN=1 python tools/stability_report.py --ledger production=prod.json --ledger staging=staging.json --outages outages.json`。

---

## 8. 部署与容量

部署顺序:存储(clickhouse)→ 应用(signoz)→ 告警(alerting),各 `deploy_v2 --service ... --type prod --iac-ref vX.Y.Z --code-reviewed`(alerting 另加 `--staging-validated`;clickhouse、signoz 是 `prod_only`,不加),`invoke {clickhouse,signoz,alerting}.status` 验证。容量:ClickHouse 磁盘 100GB+ / 内存 8GB+ / Collector 1GB(`memory_limiter`)。alert bridge 启动等 `/secrets/.env` 最多 300s,但**不得**要求 vault-agent sidecar 在渲染后保持 Docker-healthy(stale-secret 是另一条服务级信号,不阻塞告警投递)。

---

## 9. 验证与测试 (The Proof)

| 行为 | 测试锚点 | 状态 |
|------|----------|------|
| 采集:ClickHouse/SigNoz/bridge 健康 + OTLP 可用 | `invoke {clickhouse,signoz,alerting}.status`、`signoz.shared.test-trace` | ✅ |
| Feishu payload + 日志错误规则 payload | `common/tests/test_alerting.py` | ✅ |
| finance_report 告警/看板 config-as-code(#373) | `common/tests/test_observability_dashboards.py` | ✅ |
| finance_report 规则逐条阈值/窗口/等级/无数据判定、点号名选择器对得上 app 导出的 metric 与 outcome 值、加载器拒绝裸名/`in_total`+区间/`alert_on_absent`(#906) | `common/tests/test_observability_dashboards.py`, `common/tests/test_alerting.py` | ✅ |
| Cloudflare / out-of-band / GitHub 兜底 watchdog 契约 | `test_cloudflare_watchdog.py`, `test_out_of_band_watchdog.py` | ✅ |
| GitHub watchdog issue 留痕(精确标题去重、列表失败不新建、drill 不关闭、缺失来源即红、公开正文脱敏)(truealpha#876) | `common/tests/test_watchdog_issue_trail.py` | ✅ |
| GitHub watchdog 只 page 本层故障类:page/报告分流(未知名默认 page)、只报告检查不进 issue 且退役 issue 被清扫、Worker 在跑且能投递、Dokploy 过期只凭单元级证据、401/403 即配置失效、报告通道缺失即 page(#908) | `common/tests/test_out_of_band_watchdog.py`, `common/tests/test_watchdog_issue_trail.py` | ✅ |
| estate scheduler-liveness(每个定时 workflow 的上限从其 cron 测量且强制、非 active/已删除红、读取失败红、从未运行的宽限)(#1432) | `common/tests/test_estate_scheduler_liveness.py`, `test_out_of_band_watchdog.py` | ✅ |
| In-band 服务探针 + 级联抑制 + round-trip 失败分道/升级(#726) | `common/tests/test_infra_probes.py` | ✅ |
| 探针环境单一解析(无默认值;缺失或未知即报错;四个调用点各自在无环境时报错、`ENV=staging` 时报 staging;已部署探针容器在 production/staging 都能解析;守卫禁止模块自己读环境变量)(#1208) | `common/tests/test_probe_environment.py`, `test_probe_environment_callers.py` | ✅ |
| 身份 fingerprint、无定时重发、每日摘要、staging 报告化、心跳 v2、投递失败回滚(#903) | `common/tests/test_infra_probes.py` | ✅ |
| `delivery=report` 路由(报告群 / 告警群回落,标题恒为 `[报告]`)(#903/#905) | `common/tests/test_alerting.py` | ✅ |
| 推送格式(§3.1):各来源真实 payload 渲染出全部字段、RESOLVED 写明恢复对象与时长、级别映射、截断与卡片体积、runbook 锚点存在;Worker 与 GitHub 同一布局(#905) | `common/tests/test_pager_format.py`, `test_cloudflare_watchdog.py`, `test_out_of_band_watchdog.py`, `test_infra_probes.py`, `test_container_breakdown.py` | ✅ |
| staging/预览容器只进摘要、deploy-queue guard prod-only(#903) | `common/tests/test_container_breakdown.py`, `common/tests/test_resident_watchers.py` | ✅ |
| Deploy-queue guard(卡死检测纯逻辑 + sidecar 编排:env 加载、扫描失败隔离、renotify 抑制、remediate/升级序列) | `common/tests/test_deploy_queue.py`, `common/tests/test_deploy_queue_guard.py` | ✅ |
| 备份新鲜度告警 payload | `common/tests/test_backup_verification.py` | ✅ |
| 账本聚合(正例+反例:降级绝不报 100%/perfect、畸形输入不抬高、0 检查不除零、空槽与失联区间并集计为失败) | `common/tests/test_availability_ledger.py` | ✅ |
| VPS 账本记账(每轮计数与 5 min 在场槽、空槽区间、按 UTC 日、35 天裁剪、类型损坏移走、fsync 后原子写、失败不打断循环、runner 调用点) | `common/tests/test_local_ledger.py` | ✅ |
| Worker 行为契约(入口去抖、VPS 已报则抑制、按身份告警、失联边沿与 `/outages`、预算) | `common/tests/test_cloudflare_watchdog.py`, `test_cloudflare_watchdog_kv_budget.py` | ✅ |
| 心跳契约 v2 端到端:真实 runner 的 POST 进真实 Worker(VPS 已投递的路由不重复报;未过去抖、未投递、维护期照报)(#903/#904) | `common/tests/test_heartbeat_contract.py` | ✅ |
| 周 watchdog recall digest / 周正向稳定性报告 | `test_watchdog_weekly_digest.py`, `test_stability_report.py` | ✅ |
| Env×Stage failure-domain / disagreement 契约（canary 废弃生命周期） | `common/tests/test_retired_deploy_canary.py` | ✅ |
| synthetic round-trip(配置缺失 → `EX_CONFIG`,后端失败 → 1) | `test_observability_roundtrip_probe.py` | ✅ |
| IaC/runtime/telemetry/alert 身份契约 | `tools/service_identity_audit.py`, `common/tests/test_service_identity*.py` | ✅ |
| truealpha 端点与身份签发(llm 容器拿到 collector 端点 + 各入口签发的身份;端点不无身份出现、不进 host 网络、不进 web;sync 与 promote/preview 同名)(#906) | `common/tests/test_truealpha_app.py`, `test_deploy_primitive.py`, `test_preview_lifecycle.py` | ✅ |
| Canary Todo depth: real Redis/Postgres/S3 write paths fail on NOAUTH, `E`, denied write; the probe consumer, the SSO-only routing, the telemetry bootstrap and the issued identity (#991, #1242) | `common/tests/test_todo_canary_depth.py`, `common/tests/test_todo_service.py`, infra2-sdk canary/todo/tests/test_issued_identity.py | ✅ |
| Every `init_service` caller under `platform/` ships OpenTelemetry end to end: the Deployer issues the identity, the compose passes it with the endpoint, the image installs the packages, the app has one bootstrap (#1209) | `common/tests/test_platform_otel_adoption.py` | ✅ |
| A bad `OTEL_*` value never stops the alerting bridge: from SDK 4.15.3 a bad endpoint gives a warning and no export (#1209) | `common/tests/test_alerting.py` | ✅ |
| `clear_telemetry_env` removes every SDK contract variable, every alias and every `OTEL_*` name from the environment of a test (#1238) | `common/tests/test_ambient_env.py` | ✅ |
| 告警通道手动连通 | `uv run invoke alerting.test-feishu` | Manual gate |

---

## 10. 故障排查

- **ClickHouse 启动失败**:`docker logs platform-clickhouse${ENV_SUFFIX}`;常见权限(uid=101)/磁盘 → `invoke clickhouse.sync --force`。
- **OTLP 未显示**:`docker logs platform-signoz-otel-collector`;查 `otel-collector-config.yaml` exporter。
- **Frontend 502**:`docker logs platform-signoz${ENV_SUFFIX}`;等 query-service 健康。

---

## Used by

- [docs/ssot/README.md](./README.md)
- [docs/ssot/ops.pipeline.md](./ops.pipeline.md)(交付;告警/看板 apply 折进 tag reconcile 的目标态)
- [docs/ssot/watchdog-signals.yaml](./watchdog-signals.yaml)(信号数据 registry)
- [platform/03.clickhouse/README.md](../../platform/03.clickhouse/README.md) · [platform/11.signoz/README.md](../../platform/11.signoz/README.md) · [platform/12.alerting/README.md](../../platform/12.alerting/README.md)
