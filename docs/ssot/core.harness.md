# Workspace Harness Control Plane SSOT

> **SSOT Key**: `core.harness`
> **Scope**: the roles of the repositories in one checkout, their boundaries, and the code layers.

## 1. The Source

| Fact | Upstream |
|---|---|
| Members, roles, governance, contract tiers, release identity | `harness/repos.yaml` |
| App health URLs | current: `harness/repos.yaml`, key `health:`; target: the App's SDK manifest (Standing decisions D1, Workspace tier) |
| The App table: the inputs of each App instance name | `harness/apps.yaml` (core.environments §4.8) |
| Workspace preferences | `harness/workspace/` |
| SDK public contracts | the released `infra2-sdk` SemVer artifact |
| App development and domain rules | each App's own `AGENTS.md`, architecture docs, code and CI |
| Root and Workspace rules, flow skills | `dev_env` (`workspace-iac`, `plugins/dev-env-flow`) |
| Repository rules and skills | the repository's own `AGENTS.md` and `.agents/skills/` (mirrored to `.claude/skills/`) |
| Harness commands (`check`, `status`, `sweep`, `prod-queue`) | `python -m tools.harness --help`; code: `common/core/harness/` |

## 2. Goal And Non-Goals

Harness 提供一个统一入口，用于协同开发 `infra2`、`infra2-sdk`，并在需要时查看自主
App 的集成状态。它统一 workspace 视角，不统一产品仓库的迭代模型。

明确不做：

- 不从 harness 向 App 分发或同步 policy：App 的规则由它自己的 `AGENTS.md` 决定，仓内 `.agents/skills/`（及镜像 `.claude/skills/`）亦由各仓自行维护（见 §5.1）。
- 不把 App submodule 变成 package、runtime、deployment 或 config-hash 依赖。
- 不替 App 决定领域架构、CI gate 实例、版本节奏或发布审批。
- 不把人类工作流偏好放进 `infra2-sdk` 的运行时 wire contract。

`coordinated` 不表示两个 Git 仓库合成一个发布单元。Infra2 与 SDK 仍通过各自 PR、
commit、tag 和兼容性证明独立发布。

## 4. Rule Precedence

1. At the root, the root `AGENTS.md` and the infra SSOT apply to infra2 and harness changes.
2. 进入嵌套仓库后，先读取该仓库本地 authority；本地规则覆盖 workspace 偏好。
3. Workspace guide 只提供默认决策倾向，不得绕过目标仓库的命令、gate 或审批。
4. App 规则与 workspace 偏好冲突时，App 自治规则胜出；不通过修改 App 来消除差异。
5. Entry points of each repository: [`harness/README.md`](../../harness/README.md#repository-entry-points).

## 5. Contract Versus Instance

- `infra2-sdk` 拥有稳定的数据模型、枚举、校验、序列化和显式调用的协议适配器。
  环境清单、密钥协议、发布身份解析以已发布 SDK 为准；import 不执行 I/O。
- Infra2 和 App 各自拥有 CI gate 实例、部署编排、适配器调用时机与人类治理规则。
- 跨仓库视图优先在读取时 join 已发布证据，不复制第二份可漂移的事实。
- 新抽象只有在语义稳定且至少有清晰的多消费者契约时才进入 SDK。

### 5.1 Harness 边界

一条判据：**跨仓复用且与具体仓库无关的宿主规则与流程 skill 归 `dev_env`；各仓库自有的 `AGENTS.md`、仓级 skill 与契约只留在对应仓库内。**
A checkout keeps no hand copy of a Root or Workspace rule. How `dev_env` renders rules to each host: `dev_env` `docs/harness-loading-matrix.md`.

### 5.2 Delivery lifecycle

- Stages, phases and budgets: the SDK stage grid; infra2 mapping: [`ops.pipeline.md` §2.0](./ops.pipeline.md#20-delivery-model-five-flows-five-stages-three-phases).
- When a task is done: Standing decisions D4 (Workspace tier). Staging and production are states of the release train, not the done condition of a task.

### 5.3 Code layers

This section is the one definition of the code layers of `infra2` and `infra2-sdk`. Other documents link here.

| Layer | Definition | Rule | Check |
|---|---|---|---|
| `infra2-sdk` | Code that 2 or more repositories use. Its internal layers are defined in its own `init.md` and `README.md`. | Each public name has a consumer (SDK P3). | SDK `tests/test_architecture_guards.py` |
| `common/` | The importable logic of one repository, unit-tested in `common/tests`. A module can expose `main()` for `python -m`. | Code moves to the SDK when a second repository needs it. `common/` imports no `tools`, `platform` or `bootstrap` code. | `common/tests/test_import_boundaries.py` (import edges only) |
| `tools/` | Thin entry points: argv parsing, environment wiring, exit code. | Logic moves to `common/`. | `common/tests/test_tools_thin.py`: no top-level class, at most 200 lines of top-level statements; no tool is exempt |
| App `common/` | The app defines it (§4, App autonomy). | The app decides (§4). An app PR, under the app's own rules, may replace its glue with a released SDK contract. | The app's own checks |

There is no `lib` layer. In infra2, a wrapper that only renames or re-exports an SDK name is not a layer; import the SDK name directly. An app decides about its own wrappers (§4).

## 7. The Proof

Tests: `common/tests/test_harness_manifest.py`, `common/tests/test_harness_status.py`, `common/tests/test_harness_prod_queue.py`, `common/tests/test_harness_sweep.py`, `common/tests/test_sdk_contract_adoption.py`.

独立可用性证明必须经过分发边界：SDK 使用仓库外环境安装的发布 artifact。源码目录内的
测试不能替代这项证明。
