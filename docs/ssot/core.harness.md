# Workspace Harness Control Plane SSOT

> **SSOT Key**: `core.harness`
> **核心定义**: 定义统一 checkout 中的仓库角色、治理边界与 workspace 协作模型。

## 1. The Source

| 事实 | 唯一来源 |
|---|---|
| Workspace 成员、角色、治理模式与契约分级 | `harness/repos.yaml` |
| App health endpoint addresses (staging and production) | `harness/repos.yaml`, key `health:` |
| Workspace 通用偏好 | `harness/workspace/` |
| Infra2 架构与运维规则 | [`docs/ssot/core.md`](./core.md) 与相关 SSOT |
| SDK 公共契约 | 已发布的 `infra2-sdk` SemVer artifact |
| App 开发与领域规则 | 各 App 自己的 `AGENTS.md`、架构文档、代码和 CI |
| Agent 规则与通用 skill 真源 | Root / Workspace 层规则与通用 skill 归 `dev_env/workspace-iac` + `dev_env/plugins/dev-env-flow`（经 `ws-apply` 渲染到宿主配置）；各仓库自身的 `AGENTS.md` 与 `.agents/skills/`（镜像至 `.claude/skills/`）由各自仓库直接持有 |

## 2. Goal And Non-Goals

Harness 提供一个统一入口，用于协同开发 `infra2`、`infra2-sdk`，并在需要时查看自主
App 的集成状态。它统一 workspace 视角，不统一产品仓库的迭代模型。

明确不做：

- 不从 harness 向 App 分发或同步 policy：App 的规则由它自己的 `AGENTS.md` 决定，仓内 `.agents/skills/`（及镜像 `.claude/skills/`）亦由各仓自行维护（见 §5.1）。
- 不把 App submodule 变成 package、runtime、deployment 或 config-hash 依赖。
- 不替 App 决定领域架构、CI gate 实例、版本节奏或发布审批。
- 不把人类工作流偏好放进 `infra2-sdk` 的运行时 wire contract。

## 3. Ownership Model

| Repository | Harness role | Governance | Contract tier | Release identity |
|---|---|---|---|---|
| `infra2` | Infrastructure implementation and deployment control plane | Local | Pinned | Infra2 release tag |
| `infra2-sdk` | Versioned contracts and explicitly invoked protocol adapters | Coordinated, independently released | Pinned | SDK SemVer |
| `finance_report` | Integration-visible application checkout | Autonomous | Snapshot | App image ref/digest |
| `truealpha` | Integration-visible application checkout | Autonomous | Snapshot | App image ref/digest |

契约分级治理语义：
- `pinned`：pin 视为强合同。当 submodule checkout HEAD 与 parent commit pin 不一致（pin-drift）时，`harness check` 判定为 ERROR 严格阻断，`harness status` 标记为 DRIFT。
- `snapshot`：pin 仅视为开发快照记录。当 submodule 发生 HEAD 推进或漂移时，`harness check` 判定为 WARNING 记录而不阻断开发（退出码 0），`harness status` 保持 CURRENT 正常状态，确保自主 App 的自治边界与迭代节奏。

`coordinated` 不表示两个 Git 仓库合成一个发布单元。Infra2 与 SDK 仍通过各自 PR、
commit、tag 和兼容性证明独立发布。
Harness 只拥有这些仓库之间的协作视图与边界定义。

## 4. Rule Precedence

1. 在根目录修改 infra2/harness 时，根 `AGENTS.md`、Project 与 infra SSOT 生效。
2. 进入嵌套仓库后，先读取该仓库本地 authority；本地规则覆盖 workspace 偏好。
3. Workspace guide 只提供默认决策倾向，不得绕过目标仓库的命令、gate 或审批。
4. App 规则与 workspace 偏好冲突时，App 自治规则胜出；不通过修改 App 来消除差异。
5. 共用工程基础指可定位的 authority、可执行的本地 proof 与独立发布契约。
   Finance Report 的正式概念归属在 `common/<pkg>/contract.py` 和 readme，
   `docs/ssot/` 已退休；TrueAlpha 以 `init.md` 和 issue acceptance 为入口。
   入口对照见 [`harness/README.md`](../../harness/README.md#repository-entry-points)。

## 5. Contract Versus Instance

- `infra2-sdk` 拥有稳定的数据模型、枚举、校验、序列化和显式调用的协议适配器。
  环境清单、密钥协议、发布身份解析以已发布 SDK 为准；import 不执行 I/O。
- Infra2 和 App 各自拥有 CI gate 实例、部署编排、适配器调用时机与人类治理规则。
- 跨仓库视图优先在读取时 join 已发布证据，不复制第二份可漂移的事实。
- 新抽象只有在语义稳定且至少有清晰的多消费者契约时才进入 SDK。
- Coding-agent 的 Root/Workspace 规则与通用流程 skill 属于 `dev_env`（§5.1）；各仓自有的 `AGENTS.md`、仓级 skill（`.agents/skills/` 与 `.claude/skills/`）、CI gate 实例、部署编排与业务规则由各自仓库持有。

### 5.1 Harness 边界

一条判据：**跨仓复用且与具体仓库无关的宿主规则与流程 skill 归 `dev_env`；各仓库自有的 `AGENTS.md`、仓级 skill 与契约只留在对应仓库内。**

| 方 | 持有 | 绝不做 |
|---|---|---|
| `dev_env` | Root / Workspace 规则真源、通用 workflow skill、MCP spec、纯函数边界工具（`ws-apply`、`ws-agents-lint`、`ws-doctor`、`ws-worktree-gc`、`ws-host-probe`） | 常驻进程、机器状态、UI；向各业务仓强推跨仓规则投影或 `.ws-publish/manifest.json` |
| checkout（消费者） | 自己的 `AGENTS.md` 与仓级 `.agents/skills/`（在 Claude Code 生效的仓库镜像至 `.claude/skills/`） | 跟踪文件里手工拷贝或维护 Root 通用规则副本 |

仅宿主全局策略经 `ws-apply` 渲染到本机 `~/.claude/`、`~/.gemini/`、`~/zitian/AGENTS.md` 等运行期位置（不入仓）；各仓库的 `AGENTS.md` 与仓级 skill 在自身仓库通过常规 PR 演进与校验（含 `ws-agents-lint` 与仓内镜像一致性测试），不再通过 `ws-publish --check-files` 或跨仓投影维持一致。宿主发现规则（Codex / Gemini CLI 不越过 `.git`，Claude / Pi 无界向上）以 `dev_env` `docs/harness-loading-matrix.md` 与 `ws-host-probe` 回归护栏为准。

这一边界延续 [`core.md` §3.1](./core.md#31-repository-dependency-boundary) 与已归档
[`Infra-018`](../project/archive/README.md#infra-018) 的源码解耦结论。

### 5.2 交付生命周期与发布边界

Harness 与 infra2 的交付阶段、阶段记录与变更种类由 [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases) 唯一定义;合并不等于部署,生产部署需 Owner 批准。

- **交付状态不变量（Delivery State Invariant）**：触碰 `platform/`、`bootstrap/`、Compose 配置或线上运行时的任务，在完成 Staging 浸润与 Prod 生产验收（或获得明确 `hold` 处置）前，必须保持开启并标记 `prod-pending`，严禁在代码合并后直接宣称完成或静默关闭 Issue。

### 5.3 Code layers

This section is the one definition of the code layers of `infra2` and `infra2-sdk` (infra2#1823 Step 4). Other documents link here.

| Layer | Definition | Rule | Check |
|---|---|---|---|
| `infra2-sdk` | Code that 2 or more repositories use. Its internal layers are defined in its own `init.md` and `README.md`. | Each public name has a consumer (SDK P3). | SDK `tests/test_architecture_guards.py` |
| `common/` | The importable logic of one repository, unit-tested in `common/tests`. A module can expose `main()` for `python -m`. | Code moves to the SDK when a second repository needs it. `common/` imports no `tools`, `platform` or `bootstrap` code. | `common/tests/test_import_boundaries.py` (import edges only) |
| `tools/` | Thin entry points: argv parsing, environment wiring, exit code. | Logic moves to `common/`. | `common/tests/test_tools_thin.py`: no top-level class, at most 200 lines of top-level statements; no tool is exempt |
| App `common/` | The app defines it (§4, App autonomy). | The app decides (§4). An app PR, under the app's own rules, may replace its glue with a released SDK contract. | The app's own checks |

There is no `lib` layer. "Libs" is the retired name of `common/` (#1301). In infra2, a wrapper that only renames or re-exports an SDK name is not a layer: infra2#1823 Step 4.3 replaces each one with a direct SDK import. An app decides about its own wrappers (§4).

### 5.4 App units

An entry of `harness/repos.yaml` is a repository. An App is a deploy unit: one stack, one release line, one served release. A repository can hold more than one App (#2239).

**Target shape.** A repository entry has a list `apps:`. Each item is one App:

| Key | Meaning | Default |
|---|---|---|
| `name` | The App project name: the stack directory `<name>/<name>/` and the service ids `<name>/<service>` | none (required) |
| `subdir` | The folder of the App in the repository. infra2 reads the hooks manifest and the environment manifests there, and runs the hooks there | the repository root |
| `line` | `MAJOR.MINOR`. The release sync takes only the tags of this line | each `vX.Y.Z` tag of the repository |
| `release_tag` | The `vX.Y.Z` release that infra2 deploys | none (required) |
| `sdk_lock` | The `uv.lock` that pins the SDK of the App, from the repository root | none (required) |
| `health` | The public health URLs, keys `staging` and `production` | none (required) |

- One function reads the App units. Each other reader of an App name, release, lock or health URL calls it.
- Two Apps of one repository have different names. Two Apps with the same `subdir` have different `line` values.
- The Canary Todo is two Apps of the `infra2-sdk` entry: one for each SDK minor line that it proves (`platform.canary_todo.md` §1).

**Status (2026-12-03).** Not built. Each `external-application` entry is one App: its name is the last part of `path`, and `release_tag`, `sdk_lock` and `health` are keys of the entry. #2239 slice 2 moves finance_report and truealpha to `apps:` with the same values, and moves each reader to the one function.

## 6. Workspace Operation

```bash
git submodule update --init --recursive
uv run python -m tools.harness check
uv run python -m tools.harness status --fetch
```

`harness check` 是只读校验：验证清单 schema、focus、角色/治理组合、契约分级（pinned vs snapshot）、
workspace 偏好和 authority 路径。未初始化的必需 checkout 失败；显式 optional 或 CI 不拉 submodule 时
报告 warning。结构错误、App 非自治、authority 漂移或 pinned 仓库发生 pin drift 会失败（exit 1）；
snapshot 仓库发生 HEAD 推进仅作为 warning 记录，保持 check 通过（exit 0）。命令不得执行 fetch、checkout、写文件、发布或部署。

`harness status` 只观测 checkout：显示 root/submodule parent pin、checkout HEAD、跟踪的
remote HEAD、ahead/behind、dirty path 数和 checkout release identity。默认完全本地；显式
`--fetch` 只刷新每个仓库的 `origin` refs/tags，不 checkout、pull、更改 parent pin 或触碰 App
source。`--require-current` 在任一 checkout 落后/领先/脏、或 pinned checkout 脱离 parent pin 时返回非零（snapshot 仓库的 pin drift 不会破坏 current 判定）。
观察与 fetch 前必须确认路径是独立 Git root；空 submodule 不能回退成父仓库。

`harness status --online` adds the release that each repository serves in staging and production.
The option is explicit, like `--fetch`. Without `--online`, `status` sends no HTTP request, and `check` never uses the network.
`--fetch` runs `git fetch`, which does use the network.

```bash
uv run python -m tools.harness status --fetch --online
uv run python -m tools.harness status --online --json
```

The `--online` option is read-only. It reads two kinds of facts:

- App rows. The command sends one HTTPS GET to each URL under `health:` in `harness/repos.yaml`, one after the other.
  The timeout is 8 seconds for each connect and each read, not for the whole request.
  The served release is the `version` field of the JSON body. If `version` is absent, the command uses `git_sha`.
  The Apps put their release tag in `git_sha`.
- The `infra2` row. The command reads local git tags with `common/deploy/release_markers.py`.
  Staging shows the newest `vX.Y.Z` tag that HEAD contains. Production shows the `production/vX.Y.Z` marker.
  The note gives the number of releases between them. Add `--fetch` to refresh the tags first.

After the checkout lines, the command prints a table. Its columns are `repo`, `pin`, `checkout`, `contract(lock)`, `staging` and `production`.

| Value in a cell | Meaning |
|---|---|
| A release, for example `v0.2.0` | The endpoint answered and named this release. |
| `unreachable` | The request failed: connection error, timeout, or HTTP error status. The note gives the reason. |
| `unknown` | The endpoint answered, but the answer is unusable (see below). For `infra2`, git tags are missing. The note gives the reason. |
| `-` | The repository has no `health:` URL (or, for `contract(lock)`, no lock entry). |

The command reports `unknown` for an App in these cases:

- The body is not JSON, or it is larger than 1 MiB.
- The body has no `version` or `git_sha` text, or the text has a character that is not printable.
- A redirect ends on a URL that is not https.

`contract(lock)` shows the `release_tag` declared for that repository in `harness/repos.yaml` (`external-application` entries).
The column shows `unknown` when `release_tag` is not a printable `vX.Y.Z` tag or `harness/repos.yaml` cannot be parsed.
`harness check` rejects a `health:` URL that is not https, has no host, has a bad port, or has user information.

The command never prints a cached or guessed value. The header of the table carries the UTC time of the reads.
Online values never change the exit code.

With `--json`, the output adds `observed_at` and, for each repository, the keys `served` and `contract_lock`.
`served` has the keys `staging`, `production` and `note`.
`note` names the error type behind `unreachable` and `unknown`. For the `infra2` row, it gives the marker lag.
A `null` value means that the row has no observation.
`contract_lock` equals the `contract(lock)` column, with `null` for `-`.
Without `--online`, none of these keys appears.

`harness sweep <watch.json>` 是 workspace orchestrator（启动 subagent、盯 PR/发布/CI、
合流的主会话）的时钟，规则见
[`coordination.md` Orchestrator Liveness](../../harness/workspace/coordination.md#orchestrator-liveness)。
它把 watch list 中每个 agent、PR、release log、workflow run、worktree 归为唯一状态
`WAITING / DONE / ACTION / STALL / UNKNOWN`：只有 `WAITING` 允许继续等待，且只由 GitHub
事实白名单判定；合流 gate 只按退出码判定（0 ready、2 owner），其文本一律丢弃；携带
`--merge`、`--request-review`、`--admin`、`--auto`（含 argparse 可展开的缩写）的 gate
命令被拒绝。agent transcript 只 `stat`，从不读取。`--watch` 只打印状态迁移与心跳，
任一项离开 `WAITING` 即退出。退出码：0 无需处理、1 需行动、2 有项完成而其余仍在等待
（仅 watch）、3 停滞、4 无法判定（含用法与 watch list 错误）、5 watch 预算耗尽。
它只打印、不投递告警，因此不注册 signal（`common/core/no_new_wheels_lint.py` 只约束告警投递调用）。

`common/core/orchestrator_guard_hook.py` 是可选的 Claude Code hook：主会话中超过 4 分钟的
前台调用与前台等待循环被拒绝，watch list 非空却未 arm watch 时拦截一次结束回合；
subagent（hook 输入含 `agent_id`）豁免。`.claude/settings.json` 需 owner 审阅，仓库不自动接线。

`harness prod-queue` lists the active production promotion runs of `reconcile-iac-inputs.yml` and exits 0 (empty), 1 (a run is active) or 4 (unreadable). Run it before every production promotion dispatch. `status --online` prints the same `prod_queue:` lines (#1528).

## 7. The Proof

```bash
uv run pytest -q common/tests/test_harness_manifest.py
uv run pytest -q common/tests/test_harness_status.py
uv run pytest -q common/tests/test_harness_prod_queue.py
uv run pytest -q common/tests/test_harness_sweep.py common/tests/test_orchestrator_guard_hook.py
uv run python -m tools.harness sweep /abs/path/to/watch.json
uv run python -m tools.harness check --json
uv run python -m tools.harness status --fetch --json
uv run python -m tools.harness status --fetch --online --json
uv run pytest -q common/tests/test_sdk_contract_adoption.py
```

证明标准：

- 清单只把 `infra2` 和 `infra2-sdk` 列为 focus。
- 所有 `external-application` 必须是 `autonomous`，且不能进入 focus。
- authority 与 preference 路径可读且不能逃逸 workspace root。
- 现有 SDK 采用测试继续证明消费者使用发布 artifact，而不是 submodule 源码。
- `status --online` reads the release from the `version` field, else `git_sha`. It reports `unreachable` and `unknown` instead of a guess. Without `--online`, `status` and `check` open no socket (`common/tests/test_harness_status.py`).
- Each `health:` URL is an https URL. It equals the public health route of the same App in the service registry (`common/tests/test_harness_manifest.py`).
- `sweep` 对未 resolved review thread、红色 check、未知值与失败的 probe 从不报告
  `WAITING`；gate 文本不参与判定；带变更 flag 的 gate 命令在执行前被拒绝。

独立可用性证明必须经过分发边界：SDK 使用仓库外环境安装的发布 artifact。源码目录内的
测试不能替代这项证明。
