# Delivery SSOT (CI/CD · 环境触发 · 部署 · 发布)

> **SSOT Key**: `ops.pipeline`
> **核心定义**: infra2 作为**独立产物**的交付契约——CI/CD、**环境触发模型**、`deploy_v2`
> 前门、tag 驱动的 reconcile、以及**发布机制**。这是「**什么触发什么、什么是 live、怎么发布**」的
> **唯一权威**;五个阶段（Local、CI、Preview、Staging、Prod）的唯一定义在本文 §2.0;
> 环境本身的定义（域名/隔离/遥测标识）见 [core.environments.md](./core.environments.md)。
>
> **心智模型（与 app 不同）**:
> - **app 是消费者**——部署 = 选一个自己的镜像版本跑在平台上;手动或 IaC 触发**都符合预期**。
> - **infra2 是发布型产物**——**一个 git tag = 一个平台发布候选**:推送即**自动晋升 staging**,
>   **prod 需显式 promote**后才由不可变 `production/vX.Y.Z` marker 记为权威 live 版本
>   (打 tag ≠ 动 prod,§3.3)。
>   `main` 领先于最近 tag = **未发布**(正常,不是 drift)。
> - **infra2-sdk 是协议产物**——App 与 infra2 各自固定 SDK SemVer；workspace submodule
>   只提供统一 checkout，不决定运行或部署版本。

---

## 1. 真理来源 (The Source)

| 维度 | 物理位置 (SSOT) | 说明 |
|------|----------------|------|
| **IaC Input Reconcile & Multi-App Release Train** | [`reconcile-iac-inputs.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/reconcile-iac-inputs.yml) · [`tools/reconcile_iac_inputs.py`](https://github.com/wangzitian0/infra2/blob/main/tools/reconcile_iac_inputs.py) | **Release-tag** 触发(`push: tags: v*.*.*`,staging 班车的唯一入口)、定时同步(`schedule: 0 */2 * * *`,与 `sync_app_releases` dispatch 一样只开/更新同步 PR 后退出,从不部署)与显式晋升(`workflow_dispatch`,`after` 必须是 release tag,#1628):diff 上一 tag→本 tag,把 changed `iac_pinned` 服务以**该 tag** 为 `iac_ref` fan-out 给 `deploy_v2 → iac_runner`;对 `harness/repos.yaml` 中变更的 App `release_tag` 或 `10.app/**` 目录按序输出独立 `deploy_v2` 命令（先主服务、再 `companions` 如 `truealpha/data_engine`，并从平台 batch 中剔除避免双部署）。 |
| **Deploy 前门 (`deploy_v2`)** | [`tools/deploy_v2.py`](https://github.com/wangzitian0/infra2/blob/main/tools/deploy_v2.py) · [`deploy.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/deploy.yml) | 统一部署坐标 `(service, type, version_ref, iac_ref)`;app + 平台、staging/prod、pinned ref。底层调用 [`common/deploy/`](https://github.com/wangzitian0/infra2/blob/main/common/deploy/) 领域包驱动执行。 |
| **App Release Contract & Hooks** | [`common/deploy/app_contract.py`](https://github.com/wangzitian0/infra2/blob/main/common/deploy/app_contract.py) · [`common/deploy/release_markers.py`](https://github.com/wangzitian0/infra2/blob/main/common/deploy/release_markers.py) | App 契约预检（`verify_app_manifests`）、Vault 模板渲染（`render_release_template`）与 SDK 钩子调度（`execute_app_hook_slot`）。**marker 早于 `MINIMUM_PRODUCTION_MARKER`（`v1.1.59`，release pin #632 首次发布的 tag）时 fail-closed**：更旧的 deployer 会用运维手写进 Vault 的 digest 重建 data engine，而不是被晋升的那个 release（#650）。 |
| **IaC Runner Bootstrap (L1)** | [`reconcile-iac-inputs.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/reconcile-iac-inputs.yml) · [`deploy.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/deploy.yml) · [`scripts/deploy_iac_runner_bootstrap.sh`](https://github.com/wangzitian0/infra2/blob/main/scripts/deploy_iac_runner_bootstrap.sh) | **随班车 Wave 0 自更新 + 手动兜底**:按 `runner_input_sha256`（AST + Dockerfile closure）在 staging 班车自更新 `iac-runner-staging`、在 `promote_prod=true`（owner 批准后）自更新 `iac-runner`；`deploy.yml` (`bootstrap` job) 保留手动 `workflow_dispatch` 入口。 |
| **Observability config apply** | [`reconcile-iac-inputs.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/reconcile-iac-inputs.yml) · [`apply-observability.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/apply-observability.yml) | 告警规则 / 看板,声明式 reconcile:**已折进 tag release train** (`reconcile-iac-inputs.yml` `promote_prod=true`),`apply-observability.yml` 保留手动 `workflow_dispatch` (apply / canary / prune-alerts) 入口。 The `prune-alerts` mode runs `apply-alerts --prune` and never applies dashboards (#1435). |
| **Docs site** | [`docs.yml`](https://github.com/wangzitian0/infra2/blob/main/.github/workflows/docs.yml) · [`docs/mkdocs.yml`](../mkdocs.yml) | MkDocs → GitHub Pages。 |

---

## 2. 部署目标与触发 (Deploy targets & triggers) — 单一真理

> 这是「什么触发什么」的**唯一权威**。环境**定义**(每个环境是什么、域名、隔离)在
> [core.environments.md](./core.environments.md);此处只讲**触发与交付**。

### 2.0 Delivery model: five flows, five stages, three phases

One model covers all delivery work. [core.environments.md](./core.environments.md) defines the environments. This section defines the stages that use them. Release tags and the Staging and Prod rules stay in sections 3 and 6.

**Five flows**

| Flow | What it does | Driven by |
|---|---|---|
| Find the cause | Turn an alert or an issue into a cause and a fix. | an event |
| Code to PR | Write the change and prove it before the merge. | a push |
| Tiered deploy | Take a release through Staging, then Prod, with health checks. | a tag; the owner's approval for Prod |
| Periodic report | Show pass rate, time and the top failures. | the clock |
| Alert and watch | Detect a red state, then page or report. | a red state |

Code to PR and Tiered deploy move a change. Periodic report and Alert and watch watch the environments. Find the cause closes the loop: it ends in a new Code to PR change or in a closed issue.

**Five stages: one question each**

The question of a stage is the same for every change kind.

| Stage | Question | Record subject | Trigger | State |
|---|---|---|---|---|
| Local | Does the change pass the cheap checks? | none | each save | exists |
| CI | Is this head correct alone? | PR head SHA | each PR push | exists |
| Preview | Does this head work from zero, alone? | PR head SHA | each PR push; holds the merge | target |
| Staging | Does the release work with all other changes and with real data? | release tag | each release-tag push | exists |
| Prod | Does the release serve users? | the same tag | each promotion; the owner approves the tag; the train gate asks for a promotion at 15 or more unpromoted PRs or 48 h (`prod_gatekeeper`) | exists |

Budgets come from the SDK `stages.yaml` (`src/infra2_sdk/data/stages.yaml`, `budget_seconds` of each cell). This file states no cell budget. "exists" means main runs it today. "target" means it is the goal and no check runs it yet. The main-branch regression is the post of the merge. exists: the Prod pre reads it (#1646). target: the Staging pre reads it.

**Three phases and the record**

| Term | Meaning |
|---|---|
| Pre | Checks before the change touches the environment. A failure stops the stage. Pre changes no state. |
| Operation | The change itself and its quick proof (`smoke`). A pass lets the chain go on. |
| Post | Deeper health, soak and regression checks. Post is its own loop and does not hold the operation. |
| Record | One JSON file per phase. A missing, expired or unreadable record means "not pass". |

**Four change kinds**

| | App | SDK | Infra | Harness |
|---|---|---|---|---|
| Source | finance_report, truealpha | infra2-sdk | `platform/`, `bootstrap/`, `common/deploy/` | dev_env rules and skills; infra2 gates, workflows and release code; `harness/repos.yaml` |
| Artifact | app image and app tag | wheel version | infra2 release tag | rendered rule commit; gate or release-code commit |
| Blast radius | one app | every service that pins the version | every app on the host | every pipeline and every agent |
| Own environment | exists: yes | exists: no, the Canary, then the apps | exists: yes | target: no, a replay, then the next real run |
| Door into the train | exists: a bot PR moves the app pin in `harness/repos.yaml` | exists: the Canary image pin in `platform/30.todo/compose.yaml` (infra2-sdk publishes `infra2-canary-todo:<tag>`, infra2-sdk#247). exists: `sync_sdk_pins` (schedule branch of `reconcile-iac-inputs.yml`) opens the pin PR `chore/canary-sdk-pin`; app pin PRs open after the Canary passes | exists: merge, then a release tag | target: release code rides its own release tag. target: rules and skills use one render PR per repository |
| Proved by | exists: its own hook checks | exists: the Canary Todo `staging_gate` | exists: the `staging_gate` of each deployed unit that has hooks. After a deploy of a unit with no hooks, the `smoke` hook of its prover runs (the App of a companion, else the Canary Todo). It checks the shared paths, not the unit: the record lists the unit as `uncovered`. A prover with no result is red (#2181). target: every app's `staging_gate`; the changed units from zero first. | target: a replay on recorded inputs, then the record of the next run |

**Rules**

1. A stage asks one question for every kind. A kind changes only the artifact, the door and the prover.
2. Each phase writes one record with at least one check. An empty check list is invalid.
3. Pre of stage N+1 reads the post record of stage N for the same subject. A missing record, an old record, a record of another subject, or a record from a pull-request run refuses the stage.
4. A stage that passes pre and operation lets the chain go on. Its post runs on its own and can run again with no deploy. Preview is the one exception: it is torn down at once, so its post runs before the teardown and holds the merge.
5. Proof isolation grows with the blast radius: App < Infra < SDK < Harness. A harness or release-code change rides its own release tag: the session holds other merges until `tools/release_tag.py` cuts that tag, because the tool tags each merge since the last tag. An SDK version goes to the Canary first. An infra change deploys from zero in a Preview slot. App and infra changes may share a release tag.
6. A kind with no environment of its own uses its consumers in a fixed order. SDK: Canary, then the apps. Harness: replay, then its own tag, then every later run. No step skips the order.
6a. infra2 accepts ranges, not one SDK version (#1823). An app SDK version must lie in `APP_SDK_RANGE` of `common/deploy/canary_pin.py` and pass the proof rule of its Canary line (`common/deploy/canary_lines.py`, `platform.canary_todo` §1B). The hook manifest schema range is `ACCEPTED_HOOK_SCHEMA_VERSIONS` of `common/deploy/app_contract.py`: schema 3 only, since SDK 4.0.0 refuses schema 2. The infra2 own SDK pin (`uv.lock`) is a library pin of its tools; it does not choose the Canary SDK. Each Canary check of a Staging train record names the SDK version of its line (`platform/todo:staging_gate#X.Y.Z`).
7. One train reaches Staging and Prod: the infra2 release tag. Each kind enters it through one door. A bot opens each pin PR and each render PR. The bot closes a PR that a newer PR replaces. A green PR merges through the merge gate.
8. Alert is event-driven. Report is time-driven ([ops.observability.md](./ops.observability.md) section 2, `docs/ssot/watchdog-signals.yaml`).
9. Find the cause, Periodic report and Alert and watch read records and telemetry. They never deploy.

**Delivery board: five numbers, reported each day**

Owner direction of 2026-11-27: thin gates; make each dependency explicit early and smoke it; write fewer tests; the board shows the measured state. The board is a report (rule 8). It gates nothing.

| Number | Source | Definition |
|---|---|---|
| Staging pass rate | the run list of `reconcile-iac-inputs.yml` | Passed runs over the newest 20 finished tag-push runs. A cancelled run is not counted. |
| Merge to production | the same run list, the `production/<tag>` markers, the merged PRs | Hours from the merge of a PR to the end of the first green `PROD` run of a marked tag that contains it: p50 and p90 over the promotions of the last 7 days. Also the PRs that wait now and the age of the oldest one. |
| New App from zero to a green Staging | a timed run | Not measured until the first timed run. |
| Version-only PRs | the merged PRs of the last 7 days | Share of the PRs whose every changed path is `harness/repos.yaml`, `pyproject.toml`, `uv.lock` or a path under `repos/`. |
| Test lines divided by code lines | the tracked `*.py` files outside `repos/` | Lines of the test files divided by lines of the other files. |

The SDK board (`infra2_sdk.delivery.BOARD_METRICS`, from `board.yaml` of infra2-sdk) holds the goal, the direction and the window of each number; `BoardMetric.meets` gives the mark. The card prints each goal next to its number. The merge-to-production number above does not follow the SDK formula yet: it counts a PR by the end of its promotion, and a PR that waits is only in the queue (#2234 slice 2). Section 4.2 describes the daily card and the SigNoz record.

Rules 10 to 13 are the frame of that direction. Rules 10, 11 and 13 are targets; slices Q2 to Q4 of #1644 make them true. Rule 12 states the present behaviour.

10. Each stage asks one question, one time. PR: is the change consistent, and is each dependency ready? Train: does each changed unit start and serve (`smoke`)? Post: is the App good? Prod: the owner approves, and `smoke` runs.
11. One train runs at a time. The tag carries each merge and each pin move since the last tag. Since #1644 Q3 a session cuts the tag with `tools/release_tag.py`: at most one tag in 30 minutes. A bot that cuts the tag is the target.
12. A red post check stops the promotion of its release tag. This text replaces the first target of 2026-11-27 ("a red post check stops only the promotion of its own App"). One release tag holds the pin of each App, and each App gate is also the bench of the infra change of that tag. A split of the promotion by App does not fit this release model (measured 2026-11-27, #1644).
13. A test stays only when it protects a cross-repository contract or the production reservation. The board proves a deletion.

**Hook grid: 16 cells, two owners, one policy table**

A cell is one stage and one phase. A stage moves the artifact one step. Pre answers "can it move?". Post answers "is the result good?".

| Stage | Pre | Operation | Post |
|---|---|---|---|
| Local | App: the focused tests of the changed files, in one process | the push | App: a manual run by a person; it holds nothing |
| CI | App: the PR checks with recorded LLM answers | Platform: the build of the artifact | App: the main-branch regression |
| Preview | Platform: `contract` | Platform: the deploy from zero. App: `smoke`. | App: `preview_gate` |
| Staging | Platform: `contract`, `provenance`, `public_edge`, `env`, `upstream_post` | Platform: the deploy of the release tag. App: `smoke`. | App: `staging_gate` |
| Prod | Platform: the same five checks, then the owner's approval | Platform: the promotion of the same artifact. App: `smoke`. | App: `prod_gate` |
| Schedule | — | — | App: `scheduled_audit` |

State: `stages.yaml` in the SDK has the 16 cells (15 grid cells plus `scheduled_audit`). `STAGE_HOOK_PLANS` derives the Preview, Staging, Prod and `scheduled_audit` rows from it. The Local row and the CI row have no scheduler entry.

- The Platform owns 8 cells: the 5 operations and the pre of Preview, Staging and Prod. An App cannot change them.
- An App owns 8 cells: the pre of Local and CI, the 5 post cells, and `scheduled_audit` (plus `smoke`).
- Before the artifact exists, a check can read only the code, so the App owns pre. After that, the App checks the running service in post.

**Roles**

1. The SDK is the scheduler. For one cell it reads the policy table and the manifest. It runs each check within its time limit, gives each check the scale, writes the record and returns the verdict.
2. Each App and the Canary Todo own one manifest, `runtime-hooks.manifest.json`. The manifest has one row for each check. It cannot change a budget or a scale. An App hook runs its bootstrap and checks in `<checkout>/.hook-venv`, a venv that holds the infra2-sdk of the App's own lock (`APP_SDK_LOCKS`) and sees the packages of the runner Python (`common.deploy.app_contract.app_hook_sdk_requirement`, #2194). The App gates of a run start at the same time, so they must not share and change one Python.
3. A caller starts the scheduler. The callers are a git hook (Local), the CI workflow (CI), the infra2 release code (Preview, Staging, Prod) and the clock.
4. The Canary Todo runs each new scheduler version and each new policy version first (rule 6).

State: `common.deploy.stage_hooks.run_cell` runs `smoke`, the three gate lists and `scheduled_audit`. Local and CI have no scheduler entry.

**Flow control**

1. No engine runs the chain. A trigger starts each stage. The scheduler runs one cell for each call.
2. The record is the only link between two stages (rule 3). A stage with no valid upstream record does not start.
3. In a cell, the scheduler runs checks serially via `_execute_cell`.
4. Local pre stops at the first failed check. Every other App-owned cell runs each check and records each verdict.
5. Each check has a time limit. Each cell has a time budget.
6. The policy table says if a cell blocks or reports. A cell that reports does not stop the chain.

State: `run_cell` executes every check serially in `_execute_cell` and honors `policy.stop_on_fail` (`true` on blocking pre/operation cells, `false` on reporting cells such as `scheduled_audit` and `staging.post`). Each cell has a bounded time budget. Items 3 and 5–6 remain aligned against `stages.yaml`.

**Check rows (target)**

- The code of a check is one file in the repository of the App. The manifest has one row for each check: an id, a command and the needs of the check.
- A need is one of: the code, recorded LLM answers, a running service, a real LLM, Staging data, a real provider. A row also says if the check writes data and if it accepts a scale.
- The default cells of a check come from its needs. A check that needs only the code runs in Local pre and CI pre.
- A check that needs a running service runs in each deploy stage that gives its needs: `smoke` in the operation, every other check in post.
- A check that writes data does not run in Prod.
- A row can add or remove a cell. The scheduler refuses a cell that does not give the needs of the check.
- A row can set a check to off. A removed cell and an off check each give a reason and an issue. No environment variable and no command flag skips a check.
- The record lists an off check as "skipped". A skipped check is not a pass. A cell where no check ran fails (rule 2).
- An App cannot remove or set to off a Platform check.
- The scheduler prints the table of checks by cells for each manifest.

State: a manifest lists the checks of each slot, so a check that runs in two slots has two entries. finance_report keeps a private table of needs for its end-to-end tests (`common/testing/matrix.py`).

**One policy table**

- One data file in infra2-sdk has one row for each cell. A row names the owner, the check list, the trigger, the time budget, the scale, and "blocks" or "reports".
- `STAGE_HOOK_PLANS` and the slot time limits come from that file. Target: the tables of this section come from it too; today they are written by hand.
- A change to the file is a change of kind SDK: the Canary first, then the Apps.
- Target: each record names the policy version. The Delivery report shows the pass rate, the time and the policy version of each cell.

State: the file exists: `src/infra2_sdk/data/stages.yaml` in infra2-sdk (`policy_version`, 16 cells including `scheduled_audit`). `infra2_sdk.delivery` (`CELL_POLICIES`) loads it and `common.deploy.stage_hooks` derives `STAGE_HOOK_PLANS` from it.

**Scale ladder (target)**

Each stage makes one more thing real. A data-dependent check, for example a benchmark, grows with the stage.

| Stage | Code | Runtime | Data | LLM | Scale of a data-dependent check |
|---|---|---|---|---|---|
| Local | the changed files | none | fixtures | recorded answers; a prompt hash compare | none |
| CI | all files | none | fixtures | recorded answers | none |
| Preview | the artifact | from zero | seed data | real: a small fixed number of calls | small |
| Staging | the release tag | with all other changes | Staging data | real | medium on each tag; full on the clock |
| Prod | the same artifact | serves users | real data, read only | real | read-only samples of real results on the clock |

- An App declares a data-dependent check one time. It lists the check in the post of Preview and Staging and in the clock list. The scheduler gives the scale.
- A sample of n cases finds a defect that fails at rate p with probability 1 - (1 - p)^n. At 95%: n = 3 finds p >= 63%, n = 20 finds p >= 14%, n = 100 finds p >= 3%.
- Prod gets no test write. A Prod check reads real results.

State on 2026-11-17 UTC: finance_report runs `pdf_corpus_oracle` and `financial_scenario_benchmark` only in the nightly `scheduled_audit` on Staging. Its `staging_gate` runs the `canary` corpus. truealpha runs `nightly_verdicts` only in the nightly run. No Preview check list names a benchmark.

**Matrix 1: deliver a change (stage by kind)**

Each cell starts with its state: "exists" or "target". A rule whose check does not exist yet is a target. A target part holds nothing until its check exists. An existing part holds as it does today; for example a red `staging_gate` stops the production promotion.

| Stage | App | SDK | Infra | Harness |
|---|---|---|---|---|
| Local | exists: lint, focused unit tests | exists: unit, import purity, size | exists: lint, unit, compose render | exists: rule-text checklist, `ws-agents-lint`, gate unit tests |
| CI | exists: unit checks run on each PR push. target: within the CI pre budget of `stages.yaml` (today p50 5.3 min finance_report, 7.3 min truealpha). | exists: PR CI | exists: `infra-ci.yml`; the Trivy scan blocks a PR with a fixable CRITICAL or HIGH finding | exists: `infra-ci.yml` plus the self-governance checks |
| Preview | target: own stack from zero; `preview_gate` reports each check | target: the Canary pin PR runs the infra Preview with the new version | target: the changed units from zero in a slot per PR | target: the changed gate replays merged PRs |
| Staging | exists: the bot pin PR in `harness/repos.yaml`, `smoke` and `staging_gate` on each tag push that deploys the unit, the nightly `scheduled_audit`. target: the sync cuts the app tag from the Preview record; `staging_gate` per check. | exists: the Canary `staging_gate` on each tag push that deploys the unit (it reads the health route). target: it reads the Canary verdict. | exists: a tag push deploys staging and runs `staging_gate`. target: pre reads the main post record; post covers every app and the Canary. | target: release code rides its own release tag. target: rules and skills use one render PR per repository, merged in one cycle. |
| Prod | exists: the same tag and `prod_gate`. target: `prod_gate` per check. | exists: only inside consumer tags. target: app pin PRs open after the version is verified. | exists: `pre` runs before the approval and reads the staging post record and the main CI post record (#1646). The marker follows the operation (`smoke`, then `prod_gate`, both in `operation`); a red `prod_gate` leaves it unwritten. | exists: a production-path edit waits for the owner's approval of its head SHA; other edits run at the next promotion. |

**Matrix 2: watch and fix (flow by kind)**

The same states apply.

| Flow | App | SDK | Infra | Harness |
|---|---|---|---|---|
| Alert and watch | target: standard rules from the service identity: Prod pages, Staging reports; standard logs, metrics and traces from one SDK call | exists: no runtime of its own; a fault shows in a consumer. exists: the consumer's lock file names the SDK version. | exists: the Canary probe every 60 s. target: the same standard rules for platform services. | target: a train or gate failure is a card with the first cause |
| Find the cause | exists: `python -m tools.diagnose <service> --env <env> --since <t>` prints error logs, slow traces, the 5xx rate and the deploys in the window. target: the request id. | target: the command lists each deploy with its SDK version, so an SDK cause shows as the pin move | exists: the same command for a platform unit's service name. | target: the failed record names the stage, phase, check id and run |
| Periodic report | target: digest section "Delivery": pass rate and p90 per stage, rows of kind `app` | target: rows of kind `sdk` | target: rows of kind `infra` | target: rows of kind `harness` |

Each record names its `units` with a kind prefix (`app:`, `sdk:`, `infra:`, `harness:`), so each report splits by kind.

**Frequency tiers.** The environments in [core.environments.md](./core.environments.md) run at these rates (window 2026-11-05 to 2026-11-12 UTC).

| Tier | Rate | Stage |
|---|---|---|
| per edit | each save | exists: Local |
| per PR push | 209 runs of `infra-ci.yml` | exists: CI. target: Preview. |
| per merge | 97 PRs | exists: CI |
| per release tag | 36 tags; 35 staging runs | exists: Staging |
| per promotion | 6 `production/v*` markers | exists: Prod |
| per pin move | sync every 2 h | exists: door |
| minute, hour, day, month | probe 60 s; Worker 30 min; leak check 1 h; 7 daily jobs; weekly and monthly digest | Staging, Prod, Preview, host |

**Core rules**
- A merge is not a deploy. A merge to main changes no running service. Staging runs only from a release tag. Production runs only from the tag that the owner approves.
- `deploy_v2` is the single deploy entry point for every unit.
- **preview 瞬态闭环验证（统一经 `deploy_v2`）**：
  - **`preview/branch`（App 临时预览槽位）**——按需通过 `deploy_v2 --type preview/branch` 在临时槽位部署分支预览并执行 `preview_gate`（含 `smoke`、`preview_minimum_e2e` 与 `touched_files`），通过后在 `finally` 中 `--down` 销毁（连同临时 DB 卷），不留常驻 preview 容器；App CI 在合流后直接验证并切出 `vX.Y.Z` tag（#1416, #1554, infra2#1721）。
  - **`preview/pr`（平台探针 / App 统一入口）**——通过 `deploy_v2 --type preview/pr` 拉起独立临时槽位（平台单元如 `platform/todo` 使用 `throwaway_secrets` 与私有网络），执行同一套 SDK 钩子（`smoke` → `preview_gate`），并在 `finally` 中 `--down` 清理，不维护独立 `/preview` webhook 或双密钥分支。
- **staging / prod 只部署 release tag**(不可变镜像,不接受 branch/sha);staging 与 prod **钉同一个 tag**
  (**promote-not-rebuild**,不是部署 main sha),App 的固定环境版本由 `harness/repos.yaml` (`release_tag`) 驱动。
- 统一入口 `tools/deploy_v2.py`;**prod 对真实数据 deny-by-default**,缺 `--staging-validated --code-reviewed` 直接 fail-closed。

| 目标 | 触发 | 部署什么 | 入口(示意)| 验证钩子 (`STAGE_HOOK_PLANS`) | 数据 | 生命周期 |
|------|------|---------|------|------|------|---------|
| **preview/branch**（分支预览槽位）| 手动按需 | 分支名（`main`）| `deploy_v2 --type preview/branch` | `preview_gate` | 临时 DB | `finally` 立即 `--down` |
| **preview/pr**（PR 槽位）| 手动按需 | PR# | `deploy_v2 --type preview/pr` | `preview_gate` | 临时 DB / `throwaway_secrets` | `finally` 立即 `--down` |
| **app staging** | **release tag 推送**(`reconcile-iac-inputs.yml` 读 `harness/repos.yaml`)或手动 `--bootstrap` | release tag(钉和 prod 同一个)| `deploy_v2 --type staging --version-ref vX.Y.Z` | `smoke` -> `staging_gate` (跨服务并发) | staging 数据 | 长期(同构 prod)|
| **app prod** | **显式 promote**(`reconcile-iac-inputs.yml` `promote_prod=true`)或手动 `--bootstrap` | **同一个 release tag** | `deploy_v2 --type prod --version-ref vX.Y.Z --staging-validated --code-reviewed` | `smoke` -> `prod_gate` (跨服务并发) | 真实 prod 数据 | 长期 |
| **平台服务**(iac_pinned)**staging** | **release tag 推送**(`v*.*.*`)→ **自动 staging**(soak)| **该 tag** 作 `iac_ref` | `reconcile-iac-inputs.yml` → `deploy_v2 → iac_runner` | `smoke` -> `staging_gate` (含 `platform/todo`) | — | 长期 |
| **平台服务**(iac_pinned)**prod** | **显式 promote**(`workflow_dispatch` `promote_prod=true` / `--promote-prod`)——tag 推送**不**自动动 prod | **同一 tag** | 同上 | `smoke` -> `prod_gate` (含 `platform/todo`) | — | 长期 |
| **L1 Bootstrap**(iac-runner)| `runner_input_sha256`（AST + Dockerfile closure）变更 | release tag SHA | 随 `reconcile-iac-inputs.yml` Wave 0（staging 更新 `iac-runner-staging`，`promote_prod=true` 更新 `iac-runner`；或 `deploy.yml` `bootstrap` 手动 `workflow_dispatch`） | — | — | 随 release train |

Preview success is a two-stage proof, not public reachability alone. The lifecycle
snapshots Dokploy deployment IDs before its trigger, waits for a new record attributable
to that trigger to reach a terminal-good state, and only then polls the service's declared
public readiness surfaces. Finance Report declares both `/api/health` and
`/frontend-version.json`; each must return HTTP 200 with `git_sha` or `version`. The
backend must match the requested runtime image ref (tag or short SHA), while the frontend
must match the resolved source SHA baked into its image. Therefore an old stack that
remains routable during replacement, or a backend that starts while the frontend remains
`Created`, cannot produce a false green. `--no-wait` explicitly omits both proofs and must
not be used by a blocking deployment workflow.

If the non-idempotent `compose.create` call times out after Dokploy commits it, the lifecycle
re-reads and adopts the one deterministic project/environment/name instead of creating a
duplicate. Teardown is green only after two consecutive reads observe **both** the
Dokploy compose record absent and zero containers for that service's preview slot in
Dokploy's host container API. A deleted record with lingering `Created`,
`Restarting` or running containers is a failed cleanup, even if Dokploy reports the
delete request as successful. On 2026-09-23 a reserved-slot teardown reported `torn_down: true`
while the host still had four legacy containers; record-only checks are insufficient.

A Finance Report backend runs migrations before Uvicorn in both preview and fixed
staging/production stacks. Both backend healthchecks therefore grant a bounded 450-second
startup period. The 2026-08-17 exact-head reserved-slot preview needed 293.6 seconds for the complete
create/deploy/readiness/cleanup operation, and a 2026-08-18 fixed-staging cold start needed
177 seconds before its first healthy response. This leaves cold-host margin while the outer
readiness poll still fails closed at its configured 600-second deadline. The emitted stage record
uses that configured deadline, not the SDK's generic stage default; a `hard-breach` is a red
time-budget failure even if health is green.

> **平台服务**(iac_pinned)无 preview,只有 staging/prod,且**只接受 release tag 作 `iac_ref`**。release tag
> 推送后 `reconcile-iac-inputs.yml` 自动:diff 上一 release tag → 本 tag,changed files 经
> [`deploy-dependencies.yaml`](./deploy-dependencies.yaml) fan-out 到受影响 `iac_pinned` 服务,以**该 tag** 触发
> `deploy_v2 → iac_runner`:**自动只晋升 staging**(soak);**prod 由显式 promote**(`workflow_dispatch
> promote_prod=true` / `--promote-prod`)用同一 tag 放行——**tag 推送不自动动 prod**。是否重启由 Deployer
> config-hash gate 定(hash 未变即 no-op)。所有 prod 命令及其 `smoke` 成功后（`operation` 作业内，`post` 之前）才创建并推送不可变
> `production/<release-tag>` marker；重试只允许同 commit 幂等推送，禁止移动旧 marker。
> CI(lint + 单测 + E2E)**不**触发 staging/prod 部署;reconcile 是独立的 tag-triggered apply。
> **来源守卫**:apply 前先由 `validate_iac_ref_form` 拒绝 branch/sha(含平台 batch 路径,#1628),再由 `assert_after_on_main` fail-closed 校验该 tag reachable from `origin/main`;
> off-main / 未合并 tag 直接拒绝(见 §6)。这把「打 tag」与「能动 prod」绑定到 reviewed main——
> 在 feature 分支打 tag 不再等于动 prod(解耦的第一步)。

### 2.1 GitHub Actions runtime 基线

官方 JavaScript Actions 必须登记并使用受支持的 Node.js 24 runtime major；当前发布链关键基线为
`actions/checkout@v7`、`actions/setup-python@v6`、`actions/upload-artifact@v7`。所有 `actions/*` 基线只在
`common/tests/test_workflow_reference_contract.py::MINIMUM_OFFICIAL_ACTION_MAJORS` 维护，测试扫描全部
`.github/workflows/*.yml|yaml`；未登记 Action、新 workflow 使用旧 major 或版本回退都必须在 CI
fail-closed。升级基线前需审阅对应官方 major release notes，再修改这一处映射并让全仓统一收敛。

**Install retry (#2166).** The release-asset CDN sometimes answers a download of the `infra2-sdk` wheel with status
618 and an error page. pip and uv stop only on a status from 400 to 599, so they read the page as the wheel and do not
retry: uv stops with `Encountered an unexpected header`; pip stops with a hash mismatch (uv report: astral-sh/uv#23500).
Each `uv sync` and `uv pip install` line, and each `pip install` line of a step that reads `tools/sdk_requirement.py`,
runs through `scripts/ci_retry.sh`, which makes at most 3 attempts. The IaC runner build moves only
`bootstrap/06.iac_runner`, `uv.lock` and `tools/sdk_requirement.py` to the deploy commit
(`scripts/deploy_iac_runner_bootstrap.sh`), so a copy of the script would come from an older commit. Thus
`platform/12.alerting/Dockerfile` and `bootstrap/06.iac_runner/Dockerfile` run the SDK install in the same loop of 3
attempts, with no new image input, and `common/tests/test_sdk_requirement.py` pins that loop. No guard test reads the workflows for this; a new install
line without the script costs a rerun. Use the script only for an install: a second attempt of a deploy or an apply
repeats the change. Exception: the jobs `host-hygiene-schedule` and `facet-reconcile` of `ops-checks.yml` are production
paths (`AGENTS.md`, merge gate rule 6); their install lines make one attempt.

---

## 3. 发布机制 (Release model) — infra2 是独立产物

### 3.1 发布单位 = 一个 git tag

**一个 `v*.*.*` tag = 一次平台发布候选；最新 `production/v*.*.*` marker =
production 权威的「应该 live 的平台版本」。** 语义化版本:

- **MAJOR**: 破坏性/需手工迁移的基础设施变更(罕见)。
- **MINOR**: 新能力。
- **PATCH**: 修复。

semver 当**风险信号**:一眼知道这次发版多险、prod 前要不要多 soak。`main` 领先于最近 tag =
**未发布**(对独立产物完全正常),**不报 drift**。

### 3.2 分层 cadence(为什么不是「一个 tag 部署一切」)

infra2 有天然分层(层级编号沿用 [core.md#层级定义](./core.md#层级定义):**L1 Bootstrap / L2 Platform**),
**不同层/同层不同面有意走不同 cadence**——这不是 drift,是**自举决定的结构**:

| 层 | 内容 | 部署触发 | 跟什么版本 |
|----|------|---------|-----------|
| **L1 Bootstrap** | iac-runner / Vault / Dokploy(部署引擎自己)| **release tag → reconcile Wave 0（staging `iac-runner-staging`，`promote_prod=true` `iac-runner`）** + 手动 `workflow_dispatch` (`deploy.yml` `bootstrap`) | release tag |
| **L2 Platform · 服务** | postgres / redis / signoz / alerting / openpanel … | **release tag → reconcile** | release tag |
| **L2 Platform · 配置** | 告警规则 / 看板 / 探针 spec | **release tag → reconcile (`promote_prod=true`)** + 手动 `workflow_dispatch` (`apply-observability.yml`) | release tag |

→ **最新 release tag 是 staging candidate，最新 `production/v*` marker 才是 L1 Bootstrap、L2 Platform·服务与 L2·配置
production 的权威 live 版本**;各层版本状态**必须可见**(§3.5),
不静默、也不叫 drift。

### 3.3 晋升与 soak(promotion)

release tag 推送**自动晋升 staging**(promote-not-rebuild);**prod 是显式的、单独触发的晋升**
(`workflow_dispatch promote_prod=true` / `reconcile --env prod` / `reconcile --promote-prod`, #940),**绝不随 tag 自动**。安全垫由此成为
强制时序而非约定:**staging 先收敛 → soak → 人为放行 prod**(同一 tag)。高 MAJOR/风险发布 soak 更久。
这把「打 tag」和「能动 prod」解耦——在未合并 feature 分支打 tag 既被来源守卫拒(§6),即便在 main 上也只自动到
staging。(RC tag `v*.*.*-rc.N` + soak 窗口仍为目标态,见 §3.4。)
只有 prod deploy 全部成功且 `smoke` 通过才记录 `production/<release-tag>` marker（`operation` 作业，`common/deploy/release_markers.py`，#939）；该 marker 是 prod desired
state 的唯一可版本化指针，不是新的部署触发器。prod promotion 从上一个 marker 对应 release
做累计 diff，而不是从前一个 staging candidate 开始，确保中间仅进 staging 的 release 不被跳过。
首次迁移尚无 marker 时必须显式给出已知 production `before`；config drift 与 App production
request 在 marker 建立前都 fail-closed，不用 latest release 猜生产事实。
marker 不动就是 prod 用旧 deployer:2026-07-30 的 `production/v1.1.52` 让 truealpha v0.0.48 在
2026-09-08 带着一个七月的 deployer 上了 prod(#650)。因此 marker 滞后每天由 ops-checks 的
deploy-guard-audit 报一行(`python -m common.deploy.release_markers --repo-root .`),内容是 marker、落后几个
release、以及是否已旧到会破坏下一次 prod 发布；工作流与工具直接以 `production/<release-tag>` marker 与 stage records 作为部署事实唯一来源（#588）。

**Production marker, manual record (#1511).** GitHub can reject the marker push of the workflow token when the workflow files of the tagged commit differ from `main`.
The run then stays green and prints `production marker production/<tag> is pending`; the result JSON carries `marker_pending`.
The warning exists only when the marker call was reached: a real promotion (no dry run, no hook-only run) whose deploys all returned 0 and whose hooks all passed.
Read this evidence before you record: read the NEWEST `(PROD <tag>)` run for that tag, record only if no later production run exists, and check that the run is `success`.
Its job annotations (`gh api --paginate repos/<repo>/check-runs/<job id>/annotations`) must hold the pending-marker warning for that exact tag.
Preconditions: the tag is on `main`; no marker exists for it; it is newer than the latest marker; no reconcile run is waiting, pending, in progress or queued.
Immediately before each production promotion dispatch of `reconcile-iac-inputs.yml`, `uv run --locked python -m tools.harness prod-queue` must exit 0 (#1528).
It exits 1 while any production promotion run is active, and 4 when GitHub cannot be read.
A `gh run cancel <id>` on a run that waits for approval ends that run, and the next pending run moves to `waiting`.
Cancel only a run that your own command output started, or with an owner reply.
Commands: `git fetch --tags origin`; `<sha>` is `git rev-parse <tag>^{commit}`; `git tag production/<tag> <sha>`; `git push origin refs/tags/production/<tag>`.
Then `git ls-remote --tags origin refs/tags/production/<tag>` must show `<sha>`.
The marker is immutable: never move it.

#### 3.3.0 The release train: three jobs and the promotion guard (#1646)

`reconcile-iac-inputs.yml` has the jobs `pre`, `operation`, `post` and `alert`. Each phase writes its record (§4.3).

| Job | Holds | Does |
|---|---|---|
| `pre` | no secret, no `environment`, `contents: read` | The guards of `tools/reconcile_iac_inputs.py --phase pre`: tag form, tag on `origin/main`, the Cloudflare edge of the target environment (`public_edge`), App pins and, for a production promotion, `upstream_post`. |
| `operation` | `environment: production` for a promotion, all deploy secrets, `contents: write` | `hook_env`, the deploy, `smoke`, `prod_gate` (production only), the runner update, the production marker. It is the only job that waits for the owner: a promotion needs one approval, after `pre` passed. |
| `post` | the staging test-account secrets (a production run passes none), `contents: read` | The staging gate hook (`staging_gate`) and the `post` record. It makes no deploy call. A production run skips it: `operation` runs `prod_gate` and writes the `post` record, green or red. `--phase post` for production is refused ("production post runs inside operation"). |
| `alert` | the Feishu delivery secrets | The alert and the resolve step, and one stage card from the three records. |

- **Guard.** `upstream_post` reads records, not a run listing (a run listing was eventually consistent, #970). It needs the post record of the staging soak of the same tag (a tag-push run, the tag commit on `main`), the post record of the main CI run of the tag commit, and for each App release since the last production marker a green `staging_gate` at that version (#1563; the `detail` of a hook check starts with `[<version_ref>]`). A missing, failed, expired, other-tag, dispatch-triggered, off-main or wrong-`head_sha` record refuses the promotion with the failed check id, before the owner is asked: `gh api repos/<repo>/actions/runs/<id>/pending_deployments` prints `[]`. A staging run does not read records yet.
- **Base release.** `production_before(tag)` is the newest production marker older than the tag; staging starts from the previous release tag (`plan_base`). Every phase and every shell step get the base from these functions.
- **Replay.** `phase=post` with `after=<tag>` runs only `post` for that tag: no `deploy_v2` call, a branch or a sha is refused. `phase=pre` runs only the guards. A dispatch run never counts as the staging soak of a promotion; the remedy of a red soak is a new tag.
- **Marker.** The operation writes the marker after the deploy, `smoke` and `prod_gate`, all inside its production environment. A failed `prod_gate` leaves the marker unwritten, so the next promotion still scans the staging gates of that release (#1563). `post` never writes it: it would hold `contents: write` and need a second owner approval.
- **Contract.** `common/gate/production_contract.py` gates `operation` with `inputs.promote_prod`. `pre` reads no secret and needs no entry. `post` and `alert` are ungated; each may read only the secrets that `UNGATED_SECRET_LIMITS` names.
- **Alerts.** The failed job writes its own `alert_text` (`failure_alert_text`, state by job: `pre` "refused", `operation` "deploy failed", `post` "hook failed"). The `alert` job reads the `StageRecord` artifacts of the three jobs, pages once for each environment (`page_dedup`) and resolves after a run that reached the deploy phase.

#### 3.3.1 Unit retry in the release train (#1439)

Owner decision (2026-11-05): the approval of a production tag covers at most 2 automatic retries of a failed unit, in
the same run and on the same tag. `run_deploy_commands` runs the same command again after 30 s, then after 90 s.

- **Which units.** Platform units only (every service `iac_pinned`, for example `truealpha/data_engine`). An app unit
  goes through `promote`, whose failure rolls production back and counts toward the circuit breaker, so it is never retried.
- **Which failures.** `common.deploy.transient_failure.classify_failure` reads the last `deploy_v2 failed:` line. It
  retries only DNS or network (`server misbehaving`, `i/o timeout`, `TLS handshake timeout`), a registry 5xx on a line that
  names a registry or a pull, and a runner that lost (`not_found`) or interrupted the deploy. Auth, a health check after a
  good pull, a changed hash and anything unrecognised are not retried.
- **Record.** `attempts: [{n, cause, at}]` in the result JSON, a `reconcile retry:` line on stderr, and a `Retried` line in
  the run summary. The production marker still advances only after every unit succeeded.
- **Idempotency.** The retry is the same signed `/deploy` request, so the runner answers with the same `deployment_id`; it
  serves a remembered success and re-runs a failed or `interrupted` record. The config-hash gate (§5.3) then skips a service
  that already matches and whose newest Dokploy deployment record is `done`. A retry costs up to 120 s of pauses plus a run: the 15-minute release budget is exceeded.

### 3.4 未收口项(open / 目标态)

1. ✅ **把 `iac_runner` bootstrap 与 `apply-observability` 折进 tag reconcile 已落地 (#1416)** —— `deploy.yml` 与 `apply-observability.yml` 移除 `on.push`，合流 `main` 不再产生班车外的 `production` 审批挂起单；L1 runner 自更新与 L2 SigNoz 告警/看板全部收敛进 `reconcile-iac-inputs.yml` (`promote_prod=true`) 单一发布班车。
2. **Release-train 自动化**(release-please 式):常驻 `Release vX.Y.Z` PR 累积「未发布增量」+ 自动 changelog +
   自动 semver。它的 diff 就是「哪些没发布」的答案(替代靠人 ssh 手查)。
3. ✅ **显式晋升闸门已落地**:tag 自动 staging,prod 经 `--promote-prod` 显式放行(reconcile 拆分 + 来源守卫)。
   **仍为目标态**:RC tag `v*.*.*-rc.N` + 自动化 soak 窗口/时长闸门(Infra-011 目前只有时间预算,无自动 soak 判定)。

### 3.5 各层 running vs tag/main 可见性(目标态)

一条 check 显示 `L1-Boot=sha_x | L2-服务=v1.1.10 | L2-配置=sha_y` vs `main` —— 任何版本错位**永远可见**,
主动判断「要不要发布」,而不是被动追平或靠手查。

`harness status --online` implements the release part of this view (#1259). Run it from the infra2 root:

```bash
uv run python -m tools.harness status --fetch --online
```

For each App, the command shows the release that the health endpoint serves in staging and in production.
For infra2, it shows the newest release tag (staging) and the production marker, with the number of releases between them.
`--online` only reads. `--fetch` refreshes the `origin` refs and tags, and never changes a checkout.
The command does not show the L1-Boot sha or the L2 config hash yet. Those two stay open.
Details and value meanings: [`core.harness.md` §6](./core.harness.md#6-workspace-operation).

---

## 4. `deploy_v2` 坐标(部署前门 SSOT)

> **设计参考**: [Infra-015 deploy_v2 front door](../project/archive/README.md#infra-015)(EPIC 追踪,已归档;**契约以本文为准**)。

统一坐标 **`(service, type, version_ref, iac_ref)`**——四个正交轴:

- `service`: `service_registry` key(如 `platform/postgres`、`finance_report/app`)。
- `type`: `preview/{branch,pr}` / `staging` / `prod`。
- `version_ref`: 多态——PR# / branch / **tag**(app 业务镜像身份;staging/prod 默认对齐 `harness/repos.yaml`)。
- `iac_ref`: **钉 infra2 栈修订**(staging/prod 只接受 tag,preview 只接受 branch 或 tag)。

prod red lines 由 `deploy_v2` 强制(deny-by-default):`--staging-validated` + `--code-reviewed`,否则 fail-closed。

### 4.1 Unified Multi-App Release Train & Hook Scheduling (#1416)

App 不再 checkout/执行 infra2，也不再向 infra2 发送 push-based 跨仓请求。所有 App 的 Preview / Staging / Production 生命周期、伴随服务（`companions`）推进与运行时钩子（`runtime-hooks.manifest.json`）均收敛在 `infra2` 的 `reconcile-iac-inputs.yml` 与 `common/deploy/app_contract.py`：

1. **App Release Tag 单一真相源 (`harness/repos.yaml`)**：每个 `external-application` 在 `harness/repos.yaml` 中声明当前固定环境目标 `release_tag`（如 `finance-report: v0.2.61`、`truealpha: v0.2.89`），且 `reconcile_iac_inputs.py` 在触发首个部署单元前即 fail-closed 执行 `assert_app_version_ref_matches_train` 与 `assert_app_version_ref_on_main`（#1544），杜绝部分单元先行部署后在尾端 App 失败。生产晋升守卫（`pre` 作业的 `upstream_post`，§3.3.0，#1563、#1646）读取 `(production/v*.*.*, after]` 累计窗口内各 tag 的 staging `post` 记录，逐个校验所有累计变更的 `SERVICE=VERSION_REF` 均拥有全绿 `staging_gate`。
2. **契约预检与模板注入 (`common/deploy/app_contract.py`)**：`deploy_v2` 在固定环境（staging/prod）与 preview 部署前调用 `verify_app_manifests`，直接从源 App 仓库对应 ref 读取所需的环境契约清单（与栈内 `env.manifest.json` 比对）并渲染注入 `secrets.ctmpl`（`VAULT_SECRETS_TEMPLATE`）。
3. **伴随服务原子跟随 (`ServiceSpec.companions`)**：`truealpha/app` 声明 `companions=("truealpha/data_engine",)`。当 `reconcile_iac_inputs.py` 检测到 `harness/repos.yaml` 中 App `release_tag` 或 `10.app/**` 变更时，按顺序生成主服务与伴随服务的独立 `deploy_v2 --version-ref <app_release_tag> --iac-ref <iac_ref>` 命令，并将伴随服务从平台 `iac_pinned` 批次中剔除，杜绝双部署。
4. **SDK Hook Slot 调度 (`common.deploy.stage_hooks.STAGE_HOOK_PLANS` & `run_cell`)**：`common/deploy/app_contract.py::execute_app_hook_slot` 与 `reconcile_iac_inputs.py` 读取 App 的 schema v3 `runtime-hooks.manifest.json`（`infra2_sdk.delivery.RuntimeHooksManifest`，检查行按 cell 归入五个槽位）（`smoke`, `preview_gate`, `staging_gate`, `prod_gate`, `scheduled_audit`），运行时向子进程注入 `HOOK_SLOT`、`HOOK_CELL`、`HOOK_POLICY_VERSION`、`HOOK_SCALE`（仅当存在 `accepts_scale: true` 检查时）和 `HOOK_ARTIFACTS_DIR`，并在 `run_post_deploy_app_hooks` 中使用 `ThreadPoolExecutor` 跨服务并发执行每个服务的 `smoke -> staging_gate` / `smoke -> prod_gate` 链（单服务 `smoke` 失败只中断该服务后续槽位，不掩盖兄弟服务结论；#1608, #1602）。Hook env 契约（#1529, #1534）：运行器只满足两组 `required_env` 名字。`HOOK_RUNNER_SECRET_NAMES`（`app_contract.py`）列出 `TA_EMAIL`、`TA_MEMBER_EMAIL`、`TA_PASSWORD`，各取同名 GitHub secret，`reconcile-iac-inputs.yml` 与 `ops-checks.yml` 中每个运行钩子槽位的 step 都据此注入；`HOOK_RUNNER_CONTEXT_ENV` 的名字由部署请求填充。`HOOK_RUNNER_SECRET_NAMES | HOOK_RUNNER_CONTEXT_ENV` 之外的名字不得出现在 `required_env`。火车在第一个部署单元之前以 `audit_app_hooks` 值模式（`operation` 作业首个检查 `hook_env`，因 `pre` 不持有 secret，#1646）按固定 tag 的 manifest 与真实环境值检查阶段槽位，缺失或为空即失败并指明服务、槽位与名字（#1633）；`run_scheduled_app_audits` 同样先检查。`--audit-app-hooks` 校验 `schema_version == 3`、每个槽位的 cell 非空，并对任何槽位中不在 `HOOK_RUNNER_SECRET_NAMES | HOOK_RUNNER_CONTEXT_ENV` 的 `required_env` 直接 fail-closed 报错（不再用占位符掩盖）。告警路由与命名空间隔离（#1590）：`reconcile-iac-inputs.yml` 的同步（`schedule` 与 `sync_app_releases` dispatch）只执行 `--create-pr` 并退出，不触发 Staging 部署或健康巡检；事件驱动发布仅用 `failure_alert_text` 按三态分类（容器部署失败发 `🚨 IaC reconcile FAILED`、部署成功而钩子失败发 `⚠️ Post-deploy hook FAILED`、全通过返回 `None`）。 A failed hook line names each failed task and one error line: `failed=[<task>, ...]; <error line>` (`common/core/_sdk_wire.py::failed_hook_detail`, #2180). The post `StageRecord` row `<service>:<slot>` holds the same text after its `[<version>]` tag. A step before each task (`env`, `bootstrap`) has no task name: the hook summary names the step. The runner picks the error line with `stage_hooks._first_diagnostic_line`; it skips warnings, source locations, separators and stack frames. `ops-checks.yml::audit` 统一接入 `common/observability/page_dedup.py`（身份 key 为 `guard:*` 与 `app-hook:<service>:<slot>:<env>`，状态存储在 `ops-checks paged: audit`）。App 钩子失败的记录是所在 job 的 `page_dedup` 状态 issue，每个钩子一个 key `app-hook:<service>:<slot>:<env>`（key 取自 `common/deploy/deploy_guard_audit.py::app_hook_pair`，发布链路 `alert` 作业经 `python -m common.observability.page_dedup` 直接读取三个作业上传的 `StageRecord` 制品）；`alert` 作业的 `Alert on failure` 为每个红钩子登记 key，`Resolve the reconcile failure alert` 在该钩子自己跑绿时才移除对应 key（`sticky_prefix=APP_HOOK_KEY_PREFIX`、`green=`本次绿钩子）：其他钩子仍红时只重写状态为红 key（不发页、不发卡，`incident_since` 不变），全部绿后才发一张 RESOLVED；没跑的钩子保持打开，状态标记不可读时也不销。`scheduled_audit` 另由夜间审计的 `ops-checks paged: scheduled-app-audit` 从 `staging.provider_regression` `StageRecord` 读取并记录；发布链路自身不再开 issue，也不存在 `smoke`/`staging_gate`/`prod_gate` 的每 key `ops-checks watchdog is red: ` issue（#1634, #2193）。临时 App 检出默认以 depth-1 拉取单个 commit；仅当槽位 cell 内某个有效检查声明 `checkout_lineage: true`（如 `truealpha` 的 `scheduled_audit`，#1567, #1590）时才追加拉取 `vX.Y.Z` tag 的完整无 blob 提交历史。tag 拉取失败打印 `::warning::` 并继续执行钩子。
5. **Staging 晋升记录与环境锁守卫**：生产晋升前由 `upstream_post` 与 GitHub `production` environment protection + `production_contract.py` 执行门禁检查。

Direct prod dispatch via `deploy.yml` (`type=prod`) is retired; prod promotions run through `reconcile-iac-inputs.yml` (`promote_prod=true`), which waits for the owner in the `production` environment and records `production/vX.Y.Z` markers. `deploy.yml` accepts `staging` and `preview` (and `bootstrap/iac-runner` manual fallback).

### 4.2 Stage records and the stage card (#1645)

Each staging soak and each production promotion writes three records: `pre`, `operation`, `post`. The `operation` job of a
production promotion does not upload its `post` record (#2123). A record is a
`common.deploy.stage_record.StageRecord`. `common/deploy/stage_record.py::write_stage_record` is the only writer.

- **Writers.** `tools/reconcile_iac_inputs.py --phase pre|operation|post` writes one record in each job of a release tag (`--phase all` writes the three in one process). The job `record` of
  `infra-ci.yml` writes the `post` record of a commit on main (`github_ci.merge_authority`). The job runs on a push to main
  only, and it needs every `blocks_merge: true` job of `ci-gate-inventory.yaml`. A cancelled job means no record.
- **Checks.** `pre`: `contract`, `provenance`, `public_edge`, `app_pins` and for a production promotion `upstream_post`. `public_edge` (#2194) checks code outside infra2 before a deploy: `GET /cdn-cgi/trace` on the host of each Canary line of the target environment must get any HTTP answer. The Cloudflare edge answers that path itself and the request never reaches the origin, so a broken or hung Canary cannot stop the deploy that repairs it. After the deploy and its hooks, `operation` adds `public_ingress`: through Cloudflare, on the SSO host of the Canary, `/api/health` must be 200 and a `POST /api/todos/summary` with no login must get 301, 302, 303, 307, 308, 401 or 403; red keeps the production marker. A red `public_ingress` is also a hook result (`platform/todo`, slot `public_ingress`), so the alert names it. Both make at most 4 tries 3 s apart (`common.observability.canary_verify.probe_public_edge`, `probe_public_ingress`): on 2026-12-02, 29 of 180 requests from hosted runners got no answer in 8 s. `operation`: `hook_env`, `runner_sdk`, `canary_lines` when the run deploys the Canary (the slot manifest of the release is readable before the first deploy unit, #2239), one check for each deploy command with its seconds (recording per-unit `deploy_outcomes` in the `operation` `StageRecord`), one for each `smoke` hook, one `canary_verify` check for each Canary line (`platform.canary_todo` §1B) and for a production promotion the check `production_marker` (the record is written after the marker; a rejected or failed marker is a failed `operation` record). `post`: one check for each gate hook, its `detail` starting with `[<version_ref>]`, or `<service>:hash_skip` (`[<version_ref>] unchanged config/image hash; deploy and gate skipped`) when a Staging unit's `operation` deploy was hash-skipped (#2193). A failed `operation` runs no `post` and writes no `post` record. A dry run writes no record.
- **Units.** `app:<service>` and `infra:<service>` come from the deploy plan. `harness:<dir>` comes from changed files outside
  every service. A planned deploy writes no `sdk:` unit: each Canary check names its line (#2239). `infra-ci:record` and un-planned runs write `sdk:<version>` of `tools/sdk_requirement.py` from `uv.lock`. `uncovered` lists the services that no hook slot checked.
- **Upload.** Each record is the artifact `stage-<env>-<phase>-<subject>` (the colon of the subject becomes a hyphen). The
  writer sets `STAGE_RECORD_<PHASE>` in `GITHUB_ENV`, and an upload step with `if: always()` in the job of that phase reads it. `StageRecord` is the sole cross-stage bus across `pre`, `operation`, `post`, and `alert` (#2193); `reconcile-iac-inputs.yml:post` runs `tools.reconcile_iac_inputs --check-post-caches` against the `operation` `StageRecord` to skip `setup-bun` and `app-caches` when all App units are hash-skipped (incremental train `v3.2.106` measured `325s` total: `pre` `41s`, `operation` `177s`, `post` `70s`, `alert` `26s`).
- **Reader.** `python -m common.deploy.stage_record_reader list` (standard library only) prints the records that pass the provenance checks of
  `tools/ci_tree_reuse.py`: not expired, same repository, the workflow that owns the env, an allowed event, and a record that
  names its own artifact and run. The run must also have built the subject: a `sha:` record needs a run on `main` with that `head_sha`; a `tag:` record needs a tag push on that tag at the commit of the tag, or a dispatch from `main`. A run of any other branch never counts. The output is JSON. `--last N` keeps the newest N subjects.
  `python -m common.deploy.stage_record_reader read --env <stage id> --subject <subject> [--phase post] [--event push]` judges the newest record of one stage: the run event is the required one, the commit is on `main` (`compare/main...<sha>` says `behind` or `identical`), and every check in the record is `ok` (the `verdict` field is not read). Exit 0 is a pass, 1 a refusal and 4 an API or read failure. The guard `upstream_post` calls it with `--event push`. `pin_sync_bot.sync_app_releases` also holds any candidate App tag that was previously pinned and reverted in `harness/repos.yaml` history until a higher release tag is published (#2193).
- **Card.** `common/alerting/stage_card.py` renders the records of one (env, subject) as one card: failed check ids first,
  then passed checks, at most 12 lines, with seconds, env, tag and run URL. The `alert` job of the reconcile run downloads the records of the three jobs and shows one card (`show_run_card`). In Feishu webhook mode the card step prints `::warning::`; the records
  are still written and the run does not fail.
- **Summary.** `write_summary` renders the job summary from the records. It builds no line from the plan.
- **Reminder.** At 21:00 UTC+8 the job `digest` of `watchdog.yml` runs `tools/promotion_reminder.py`. It sends one card when
  a release tag has a passing staging `post` record and no production `post` record or marker. The card names the tag, the
  record and the promote command. It dispatches nothing. The job `digest` runs it because that job already holds the Feishu
  secrets and is classified in `common/gate/production_contract.py`.
- **Release tag tool (#1644 Q3).** `tools/release_tag.py --push` is the way to cut a release tag. It tags the head of `origin/main` with the next patch version. It cuts no tag in two cases: the newest release tag is the head of `origin/main`; the newest release tag was made less than 30 minutes ago. Without `--push` it prints the decision (`cut`, `wait` or `none`) and changes nothing. It reads git only (`git ls-remote` and the tagger time of the tag object) and lists no workflow run: a run listing is eventually consistent (`test_guard_lists_no_runs`, #970). The longest tag train of 2026-11-27 took 26 minutes (v3.2.62); a train that takes more than 30 minutes makes the next tag wait behind it in the concurrency group. The tool does not see a dispatch replay; the concurrency group of the train workflow puts a tag behind that run. Measured cause: 23 release tags in 9.5 hours on 2026-11-27, one tag after each fix; v3.2.60 was made 4 minutes after v3.2.59 and got the verdict of that train. The tool does not stop a `git push` of a tag; the `release-train` skill names the tool as the one way. A hotfix for a production outage is the one case for a tag by hand (section 7).
- **App pin check of a pull request (#1644 Q2).** The `app_pins` check of `pre` has an early copy. The job `harness-check` of `infra-ci.yml` runs `tools/app_pin_check.py --base HEAD^1` on each pull request; `HEAD` is the merge commit of the default checkout. For each App pin that the pull request moves in `harness/repos.yaml`, it calls the two functions that `pre` calls: the release tag is on the App `main`, and its locked infra2-sdk version has a Canary pass in Staging. A refused pin fails the job. A source that is not readable prints `SKIPPED` and passes; `pre` stays the gate. A pull request that moves no pin ends in 1 second. Measured cause: `pre` refused 4 of the 23 tag trains of 2026-11-27 with `app_pins`. In 3 the locked infra2-sdk version had no Canary pass (v3.2.48, v3.2.49, v3.2.64). In 1 the Canary check of the train before was red and revoked the version (v3.2.60, queued behind the red v3.2.59; the scan stops at the revoked version and prints `verified=[]`).
- **Unread records in a scan (#1644 Q2).** `stage_record_reader` stops `list` and the SDK scan with `RuntimeError` when GitHub does not answer a read: HTTP 403, 429 or 5xx, or a network error, after the bounded repeats. Before, the scan skipped each such record: a skipped newer red Canary record let an older pass count, and a skipped pass refused a good pin. No measured train shows this case. The train refuses on an unread scan and the refusal names the cause. The `sync-inputs` job fails on an unread scan and the next schedule run reads again. The promotion reminder prints a warning and passes.
- **Delivery board (#1644 Q1).** In the same job (`digest` of `watchdog.yml`) and at the same time, `tools/delivery_board.py` runs before the reminder.
  It computes the five numbers of section 2.0 from the run list of `reconcile-iac-inputs.yml`, the `production/` markers,
  the merged PRs and the tracked Python files. It reads no stage record: it needs about 40 API calls. It sends one card to
  the reports chat. It posts one OTLP log record to the public ingest `https://otel.${INTERNAL_DOMAIN}/v1/logs`. In SigNoz
  the record has `service.name = infra2-delivery-board`, `deployment.environment.name = ci` and one `delivery.*` attribute
  for each measured number. The card states whether SigNoz took the record. A board that cannot be computed sends a card
  that names the reason, and the step shows the failure. The step has `continue-on-error` and a 3-minute limit, so the
  reminder and the probe still run. A failed send prints `::warning::`. It dispatches nothing.

---

## 5. IaC Runner 集成

> **详细参考**: [bootstrap.iac_runner SSOT](./bootstrap.iac_runner.md)

IaC Runner 是 **L1 Bootstrap 层**组件,自动化部署 **L2 Platform 层**服务(层级编号见 [core.md#层级定义](./core.md#层级定义))。

post-merge 部署被 GitHub Actions `concurrency` 串行化,调 IaC Runner 前先 `/health` preflight(bootstrap drift
在任何签名 `/deploy` 前先 fail)。Actions 用短签名 `/deploy` 启动,取得绑定完整操作坐标的 opaque
`deployment_id`,再用该 ID 轮询签名 `/deploy/status`（间隔从 2 s 起每次 ×1.25、封顶 10 s：短操作约 1 s 内被看到，长操作仍是每 10 s 一次，truealpha#860）——**绿 workflow = IaC Runner 报告了同一个服务集合的
完成 sync 结果,不只是请求被接受**。操作坐标是 `(env, exact_ref, normalized_service_set)`:服务集合是身份的一部分,
不是日志附属字段;同一 release 并发部署不同服务不得互相命中 cache / in-flight / status。
不走公网 Cloudflare 的 `wait=true`(会在 sync 完成前 524)。
A `not_found` answer that lasts longer than 90 seconds is a lost request; the client fails and names the cause and the deployment id. Only a real status resets the 90-second timer: a gateway error does not. A staging deploy re-submits a lost request once; a production deploy fails at once.
An `interrupted` answer (the runner restarted while it ran the deploy, #1439) is raised the same way, as `RunnerInterruptedError`.

### 5.1 Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | 健康检查(含 vault / op / dokploy_api_key 功能性 fail-closed)|
| `/deploy` | POST | 版本部署 |
| `/deploy/status/{deployment_id}` · `/deploy/status` | GET · POST | 用 `/deploy` 返回的 `deployment_id` 签名轮询同一操作的真实 sync 结果（`/webhook` 已彻底移除） |

### 5.2 服务映射规则(fan-out)

| 变更路径 | 触发 | 说明 |
|---------|------|------|
| `platform/<nn>.<svc>/*` | `<svc>.sync` | 自动同步该平台服务 |
| `common/*` / `tools/*` | **仅声明依赖的服务** | 由 `deploy-dependencies.yaml` fan-out;纯工具变化不部署 |
| `bootstrap/06.iac_runner/*` | **Wave 0 / bootstrap** | `reconcile-iac-inputs.yml` Wave 0 按 `runner_input_sha256` 在 `/deploy` 前独立重建对应环境 runner，或经 `deploy.yml` `bootstrap` job 手动触发 |
| `bootstrap/*` | **Skipped** | 其余 bootstrap 是首装/灾备依赖,保持手动 |
| `finance_report/*` · `finance/*` | **Skipped** | 走应用独立 CI |

**为什么 runner bootstrap 走带外**:IaC Runner 不能在自己正被 Actions 轮询的 `/deploy` 请求里重启自己;Actions
从容器外拥有自更新步骤(更新 Dokploy compose checkout → 重建 runner 镜像 → 等 health → 再 `/deploy`)。

**Idle wait before the recreate (#666):** A recreate drops the runner's in-memory deploy state.
The script builds the image first. Then it reads `in_flight_deploys` from `/health` every 10 seconds.
It recreates the runner immediately after the count is 0. The wait has a limit of 900 seconds
(`IAC_RUNNER_IDLE_WAIT_SECONDS`). At the limit, the script prints a warning and recreates the runner.
If the count is unknown, the script does not wait. An older runner image does not report the field.
A deploy that starts between the last poll and the recreate is not protected.

### 5.3 两平面配置身份 + 幂等性保证

配置身份拆成两个正交平面,禁止再用一个 hash 同时回答两个问题:

- `CONFIGURATION_SHA256`:**runtime fingerprint**,覆盖 compose、实际运行 env、local artifacts 与声明依赖;
  只服务于同一环境的幂等/no-op 与 secret/runtime-config 变化触发。(旧变量 `IAC_CONFIG_HASH` 已退役,见 `common/core/retired_env_names.py`。)
- `IAC_SOURCE_CONFIG_HASH`:带 schema 版本的 **source fingerprint**,只覆盖 release 可重算的源码、
  非秘密部署坐标、local artifacts 与声明依赖;`IAC_DEPLOY_REF`(exact 40-char SHA)证明该 fingerprint
  来自哪一个不可变 revision。

运行时 secret / 1Password 值不得进入 source fingerprint。否则 GitHub drift job 无法取得相同输入,
会把“检测器缺 secret”误报成“生产未部署”。每个服务 `sync` 同时写入两种 fingerprint 和 exact ref;
runtime hash 不匹配才重部署,source hash/ref 由 T3 drift 检测。local artifacts 含 compose 引用的
bind-mount 文件、Dockerfile 及其 `COPY`/`ADD` 源,防止代码/Vault 模板变了但 compose 文本没变时被跳过。
runtime hash 相同但 source identity 缺失/非法时执行一次 migration reconcile;source identity 已有效且
fingerprint 未变时保留其原 deploy ref,不因无关的新 release 重启服务。
Host-rendered files (#1438): a compose bind mount `${DATA_PATH}/<name>` mounts a file that the service
`deploy.py` renders from `<name>` or `<name>.tmpl` in the service directory. The compose mount is the only
declaration. Both config hashes read that template, so a template edit changes the hash and `sync` deploys.
Docker Compose recreates a container only when its resolved compose config changes, so the deployer also
passes the sha256 of the rendered bytes as the variable `IAC_MOUNT_SHA256_<NAME>`. The service reads the
variable in the label `iac.mount-sha256.<name>`. A content change recreates only the services that mount
that file. `Deployer.composing()` refuses to deploy when the compose needs a variable that is not set,
and `tools/deploy_guard_audit.py` fails when a mounting service has no such label.
The variables are not part of `CONFIGURATION_SHA256`, `IAC_SOURCE_CONFIG_HASH` or `IAC_DEPLOY_REF`.
Compiled compose (infra2#1822 Slice 1): `common/deploy/compose_compile.py` is the one reader of a stack
compose file for the deploy. A file with a top-level `x-infra2` key compiles with
`common.deploy.compose_rules.compile_compose`. A file without it compiles to the same bytes. `CONFIGURATION_SHA256`
hashes the compiled text. A plain file keeps `sourceType="github"`. An `x-infra2` stack deploys as
`sourceType="raw"` (`upsert_raw_compose`) only when its compiled text has no `build:` and no bind mount from
the checkout; else `Deployer.composing()` stops. The stacks that override `composing()` use the same
path: the platform overrides call `Deployer.composing()`, and `bootstrap/05.vault` and `bootstrap/04.1password`
call `upsert_raw_compose`. A preview slot compiles with `mode="preview"` and uploads as `raw`
(`dokploy_adapter.raw_source_fields`). Config drift compiles an `x-infra2` file at a release ref with the
Vault template rendered from the manifests at that ref (`config_drift.compiled_at_ref`). The vault
self-refresh audit reads `/vault/secrets.ctmpl` in a compiled sidecar and takes the release hash from the
sidecar label `infra2.vault.template.sha256`. The `validate-compose` job runs
`python -m tools.compose_compile check` against the PR base. `python -m tools.compose_compile print <file>`
prints the compiled text.
Slice 2: `platform/30.todo/compose.yaml` is the first `x-infra2` stack (`raw`). Its `preview.compose.yaml`
stays hand-written on `github`, because it builds S3 from the checkout. - `common.tests.test_vault_agent_healthcheck_gate` checks compiled `x-infra2` sidecars alongside `tools.ci_runner vault --require-hcl2`, which `infra-ci.yml:validate-vault-agent` runs on every non-doc PR to validate `vault-agent.hcl`, handwritten and compiled compose healthchecks, and `vault-policy.hcl` HCL2 syntax.
infra2#1884: the `validate-compose` step runs `python3 -m tools.compose_compile validate` on each
`compose.yaml`. A plain file runs `docker compose -f <file> config` on its source. An `x-infra2` file runs it
on its compiled text (`common/deploy/compose_validate.py`, which also holds the dummy env `CI_COMPOSE_ENV`
for CI and `tools/ci_runner.py compose`). The env inventory G1 scan (`env_inventory.scan_stack_compose`)
reads the compiled text of an `x-infra2` file, so the injected keys (sidecar env, `S3_ENDPOINT`, `OTEL_*`)
are in the inventory. Each record names the source file and a source line; an injected key that the
source does not name points at the `x-infra2:` line.

服务一旦声明 `runtime_only_config_keys`，必须显式实现不访问 secret backend 的
`source_config_env_base`；合同测试枚举所有这类 Deployer，并校验 runtime-only key 不进入 source
identity。

**Dokploy 接受 deploy 请求 ≠ runtime 真变了**:每次 generic compose deploy 后,Deployer 记录现有 deployment IDs,
要求出现新的 `running`/`done` 记录,`compose.deploy` 为 no-op 时用 `compose.redeploy` 重试一次,两次都没新记录则 sync 失败。

**Record wait window.** A deploy waits `deployment_record_timeout_seconds` (default 420 s) for a new record. In the
first wait of a deploy, a record gets that window from the time of its first read, with a hard end of 1.5 times the
value (630 s), so the time that Dokploy holds a request is not part of it. The one retry keeps one window. An `error`
record that is read after the first window fails the deploy with no retry. A record that is not terminal at the end
fails the deploy with `error_kind=dokploy_record_timeout`.

**记录 `done` ≠ 服务在线**(#629 / #691 / #698):record 到达终态、env 带上 hash 之后,Deployer 还要在宿主机上
证明两件事,任一不成立则 sync 失败:(1) 身份——Dokploy 该 compose 的 checkout
(`/etc/dokploy/compose/<appName>/code`)HEAD 等于本次 deploy 钉住的 ref,clone 在 record 建立后失败会留下
旧代码 + 绿色回执;(2) 在线——compose 里每个声明了 `healthcheck` 的服务都有一个 `running` 且非 `unhealthy`
的容器;`Created`(依赖没健康)、exited、restarting、缺失都是结论而非等待,只有 `health: starting`
会等到 `IN_SERVICE_DEADLINE_SECONDS`。哪些服务必须在线由 compose 文件自己回答:长驻服务都有 healthcheck,
一次性任务(authentik `token-init`、clickhouse init、signoz `schema-migrator`)没有。

**raw stack 的身份**(#1822 / #1892 / #1893):`x-infra2` 编译出的 raw stack 在宿主机上没有 git checkout,(1) 改为两步:`code/docker-compose.yml` 存在且含编译出的 `infra2.vault.config.sha256` 与 `infra2.vault.template.sha256` 标签;(2) 通过后,项目里每个运行中、设置了 `CONFIGURATION_SHA256` 的容器(todo 为 `todo` 与 `vault-agent`)都必须等于 compose env 记录的值(sync 已证明它等于本地 hash)。标签只随 Vault 配置或模板变化,这一步把证明绑定到本次 release;没有容器设置它则 fail-closed。跳过路径上的 #1247 检查对 raw stack 做同一个绑定,不再因 `git rev-parse` 失败而静默放行。github stack 的证明不变。

**跳过 ≠ 不看容器**(#691 / #698;#718 回归):runtime 与 source identity 都匹配而跳过部署时,Deployer
(`verify_still_in_service`)仍在宿主机上做 (2) 在线证明,容器 exited/缺失/unhealthy 则强制重部署;但**不做**
(1) 身份证明——本次 release 没有部署该服务,Dokploy checkout 停在它上一次部署的 ref 是正确状态
(fingerprint 已覆盖 compose、build context 与声明依赖),拿本次 release 的 ref 去比会让每个 release
重启所有未变服务(redis 重启即让 OpenPanel / Authentik worker 报 NOSCRIPT,#726)。检查本身抛异常(Dokploy
API 出错、宿主机列不出容器、raw stack `docker inspect` 失败)视为"无证据":该服务的 sync 失败(#1897),
既不当作在线而跳过,也不重部署——重部署与其后的在线证明需要的正是这台没有应答的宿主机或 API。单次 `docker ps` / raw `docker inspect` 失败(如一次 ssh 超时)视为"尚未稳定",按 `IN_SERVICE_INTERVAL_SECONDS` 重读,直到 `IN_SERVICE_DEADLINE_SECONDS` 仍无一次成功读取才算无证据;确定性错误(compose 无 appName、free 要求 root SSH)立即失败,不等待。
**重建依赖 ⇒ 重启依赖方**(#726 / #713):有些客户端扛不住依赖被重建——redis 重建后 Lua 脚本缓存清空,OpenPanel
api/worker 只发 `EVALSHA`、从不在 `NOSCRIPT` 后重载脚本,Authentik worker 也不自愈。依赖方在自己的 `deploy.py`
上声明 `restart_after = (RestartAfterFacet(dependency="platform/redis", services=(<compose service>, ...)),)`;
依赖方的 sync **真正部署并通过上面的在线证明之后**(跳过时绝不),Deployer(`restart_dependents`)从 registry
(`restart_after_containers`)取同一环境的容器名——由依赖方 compose 的 `container_name` 解析 `${ENV_SUFFIX}` 得出,
`prod_only` 依赖方只在 production 出现——经同一 ssh 通道 `docker restart`,只重启正在运行的容器(没在跑的没有陈旧连接,
首次部署新环境时也不存在),并打印 `✅ <service>: restarted dependents after redeploy (<env>): ...`(runner 的 verdict 行),
sync 结果带 `restarted_dependents`。列不出或重启失败则 sync 失败并给出手工 `docker restart` 命令——重试会因 hash
未变而跳过,不会再重启。registry 加载时 fail-closed:未注册的 `dependency`、自依赖、compose 里没有
`container_name` 的服务名都直接报错。现有声明:`platform/openpanel`(`op-api`、`op-worker`)、`platform/authentik`(`worker`)。
app rollout（`common.deploy.steps.app_rollout` + `SyncPipeline.run_fixed`，app + staging|prod）用 Dokploy 的
`docker.getContainers` 做同一个证明(按 `container_name` 匹配;Dokploy 只列运行中的容器,`Created`/exited
即为缺失),并在其后通过公网 `/api/health` 校验 HTTP 200、`status == "ok"` 与版本身份(`version`/`git_sha`
匹配目标 `image_tag`,#569);`wait=True` 时默认开启,失败走同一条 failure snapshot 路径。

### 5.4 Platform images built by CI (#1822)

A raw Dokploy compose (`sourceType="raw"`) has no checkout, so a platform stack cannot `build:` its image at deploy time.

- `common/deploy/platform_images.py` `PLATFORM_IMAGES` is the one list of these images: key, GHCR repository, Dockerfile, build context, compose file, services and tag kind.
- `.github/workflows/platform-images.yml` builds and pushes each tag that GHCR does not have, and it never pushes a tag again. `scripts/ghcr_tag_state.sh` reads the tag: HTTP 200 is present (no build), 404 is absent (build and push), and any other answer fails the job. Each `publish` job has one concurrency group per image tag; a commit tag holds the full resolved SHA, so a newer run never replaces the pending job of another commit. The `publish` job fails when the tag does not pull without credentials. Set a new GHCR package to public once.
- `python -m common.deploy.platform_images check` and `common/tests/test_platform_images.py` fail on a compose image that does not match its tag kind, or on a service with `build:`.
- The config hash reads the Dockerfile and each file that it copies (`config_hash._platform_image_inputs`), so an edit of a copied file recreates the stack.

Tag kind `inputs` (`platform/03.s3`): for an image whose inputs seldom change.

- The tag is the first 32 hex characters of the input hash: sha256 over `<repo-relative path>:<sha256>` of the Dockerfile and each file that it copies.
- The compose pins `<repository>:<tag>@sha256:<digest>`. The check fails when the pinned tag is not the tag of the input files.
- Each pull request and each push to `main` publishes the tag. The `publish` job prints the pin and fails when the compose digest is not the GHCR digest of the tag.
- Flow for a Dockerfile edit: change the file and the tag, push the branch, then copy the printed `pin:` line into the compose.

Tag kind `commit` (`platform/12.alerting`): for an image that copies `common/` or `tools/`. An input tag changes on most PRs (36 of 60 `main` commits, #2055), so each merge would need a new pin.

- The tag is the full infra2 commit SHA. The compose names `<repository>:${INFRA_IAC_REF:?}`. The deploy issues `INFRA_IAC_REF`: the commit that the iac-runner checks out (`sync_pipeline.py`). `:?` stops `docker compose` without it. No PR edits the image line.
- Each push to `main` publishes the tag of its commit. A pull request publishes no commit tag; when it changes an input file of the image, CI builds the image (tag `check-<sha>`) and pushes nothing, so a broken Dockerfile fails before the merge.
- A manual run with input `ref` publishes the commit tag of that ref: `gh workflow run platform-images.yml --ref main -f ref=<tag, branch or SHA>`. The matrix comes from the workflow ref (`matrix --commit <sha> --commit-only`); the old tree is only the build source, resolved to its full SHA. Use it when a push run failed, and before a deploy of a release that has no commit tag.
- `deploy_v2` waits for `<repository>:<iac commit>` before it sends the runner request (`ServiceSpec.image_repositories`, `preflight._wait_for_image_dependencies`, `DEPLOY_V2_IMAGE_WAIT_SECONDS`, default 300 s). A tag that does not come stops the deploy; there is no `latest` and no fallback build.
- Measured on 2026-11-26 (UTC): the push run is done 25 s to 52 s after the merge; the train reached the deploy 38 s after the tag push (v3.2.31). The wait covers this race.
- Rollback limit: a commit before this change has no commit tag. `deploy_v2` waits for the tag at every deploy of `platform/alerting`, also at an older release, so such a deploy waits `DEPLOY_V2_IMAGE_WAIT_SECONDS` and fails, and a batch with alerting fails for all its services. Before such a deploy, run the manual run for that release. Seeded on 2026-11-26: `production/v3.2.12` (866ae594) and `v3.2.34` (41232870). At these pre-#2061 releases the alerting compose still has `build:` and builds its image on the VPS, so the seeded tag only clears the deploy wait; the stack does not run it. A commit after this change gets its tag from its push run. `common/deploy/ghcr_retention.py` lists App packages only, so it deletes no platform tag (`test_the_ghcr_retention_never_deletes_a_platform_image`).
- `test_supply_chain_pins.py` accepts the commit tag for the registered services only. The tag is immutable because CI never pushes a tag again; it is not a digest.

## 6. 设计约束 (Dos & Don'ts)

### ✅ 推荐
- staging/prod **只部署 release tag**;prod 从 staging 已验证的**同一 tag** promote(promote-not-rebuild)。
- 用语义化版本;semver 当风险信号。
- 平台层「什么是 production live」= 最新 `production/v*` marker；新 release tag 仅是 staging
  candidate。L1 Bootstrap 与 L2·配置的错位走可见性视图(§3.5),不当 drift。

### ⛔ 禁止
- 禁止部署 untagged commit / branch / sha 到 staging/prod。
- **禁止部署 off-main tag**:能驱动 staging/prod 部署的 tag,其 commit **必须 reachable from `origin/main`**。
  reconcile 入口由 `assert_after_on_main` **fail-closed** 强制(Infra-011 不变式:*iac_pinned prod
  reconcile 只能来自 reviewed main*)。在未合并 feature 分支上打 release tag 不会再打穿 prod
  (v1.1.16 事故根因)。`--dry-run` 仅做 plan,豁免此校验。
  app 侧 `deploy_v2` 的 `assert_iac_ref_on_main` 以 GitHub compare API 为准;API 无法作答(HTTP 错误、传输失败、限流耗尽)时,回落本地 `git merge-base --is-ancestor <tag> origin/main`(与 `assert_after_on_main` 同一实现,#616)。本地 commit 或 `origin/main` 缺失(如 depth-1 克隆)、或非祖先,一律拒绝,报错同时写明 API 与本地 git 两个失败原因;API 已作答时本地 git 不推翻其结论。
- **禁止 tag 推送自动部署 prod**:prod 必须经**显式 promote**(`promote_prod=true` / `--promote-prod`);
  tag 只自动晋升 staging。「打 tag」与「动 prod」必须解耦。
- **A production job waits for the owner (#1125, #1035).** Each job that can change production declares
  `environment: production`. The job stops at `waiting` until a required reviewer approves the run.
  - Conditional jobs use `environment: ${{ <production condition> && 'production' || 'staging' }}`.
    The active production deploy job is `reconcile-iac-inputs.yml` `operation` (`inputs.promote_prod`; direct `deploy.yml` `type=prod` dispatch is retired).
  - These jobs always use `production`: `deploy.yml` `bootstrap`, `apply-observability.yml` `apply`,
    and `deploy-cloudflare-watchdog.yml` `deploy`.
  - A run that waits holds its concurrency group. A production run therefore has its own group, so a
    staging run never waits for a production approval.
  - `common/tests/test_production_environment_gate.py` is the contract. A job that reads a production
    secret must be gated or must be named as ungated with a reason.
  - The owner sets the GitHub environment: required reviewer, no admin bypass, deployment branches `main`
    and `v*` tags. `prevent_self_review` stays off, so the owner can dispatch and approve a run.
    The agent token has no admin right on the repository and cannot approve a deployment.
- 禁止跳过 staging 直接 prod。
- 禁止手改 production 服务配置(必须经 GitOps)。
- 禁止手推 `gh-pages`(统一 Actions 发布)。
- 禁止把「`main` 领先于最近 tag」当 drift——那是未发布(正常)。

---

## 7. Hotfix 流程

从 production tag 拉分支修复,patch +1。**hotfix 仍必须经 reviewed main**——来源守卫(§6)拒绝 off-main tag,
所以「不合并回 main 直接打 tag」的老做法会被 fail-closed 挡掉(那正是 v1.1.16 类隐患的后门)。fast-track:

```bash
git checkout v1.3.0 && git checkout -b hotfix/critical-fix
git commit -am "fix: critical issue"
gh pr create --base main --fill          # fast-track review → 合并回 main(on-main 不变式)
# 合并后,从 main 打 patch tag → 自动晋升 staging:
uv run python tools/release_tag.py --push -m "hotfix: critical issue"   # prints the tag, e.g. v1.3.1
# `wait` (the newest tag is less than 30 minutes old) while production is down:
# git fetch origin main && git tag -a v1.3.1 -m "hotfix: critical issue" FETCH_HEAD && git push origin v1.3.1
# staging soak 后,显式 promote 平台服务到 prod
# (紧接着前,`uv run --locked python -m tools.harness prod-queue` 必须退出 0):
gh workflow run reconcile-iac-inputs.yml -f after=v1.3.1 -f promote_prod=true
# staging 环境按需单服务重放:
gh workflow run deploy.yml -f service="finance_report/app" -f type="staging" \
  -f version_ref="v1.3.1" -f iac_ref="v1.3.1"
```

### 7.1 单命令回滚 SOP (#569)

当固定环境部署后需要立即回滚到上一个已知正常版本(`v<prev>`)时,执行 `reconcile-iac-inputs.yml` 重新晋升该历史 release tag(无需重建镜像):

```bash
# 统一发布火车单命令回滚(将 v<prev> 替换为上一正常 release tag):
gh workflow run reconcile-iac-inputs.yml -f after="v<prev>" -f promote_prod=true
```

---

## 8. 验证与测试 (The Proof)

| 行为 | 验证方式 | 状态 |
|------|----------|------|
| **平台服务随 tag 晋升** | push `v*.*.*` → `reconcile-iac-inputs.yml` 运行 → IaC Runner logs | ✅ 本季实测(v1.1.9/v1.1.10)|
| **Config hash 幂等性** | 相同配置重复部署应 no-op | ✅ |
| **Canary retirement verification** | `common/tests/test_retired_deploy_canary.py` | ✅ |
| **deploy_v2 prod fail-closed** | 缺 `--staging-validated/--code-reviewed` → 拒绝 | ✅ |
| **off-main tag 来源守卫** | `assert_after_on_main` 拒绝非 `origin/main` 祖先的 tag → `common/tests/test_reconcile_iac_inputs.py` | ✅ |
| **tag 不自动 prod(staging/prod 拆分)** | tag 推送只 apply staging;prod 需 `--promote-prod` → `commands_to_apply` 测试 | ✅ |
| **common/tools 单测覆盖率不退化** | `infra-ci.yml`「Gate coverage regression」→ 详见 [`ops.test_coverage.md`](./ops.test_coverage.md)（Coveralls 独立于此,只做 main 徽章展示,不卡 PR） | ✅ |
| **测试提前(PR dry-run plan)** | PR CI `Gate reconcile plan builds`:dry-run 出 fan-out plan,不部署 → `.github/workflows/infra-ci.yml` | ✅ |
| **main 复用 PR 已测的同一棵树** | A push to main whose `HEAD^{tree}` equals the tree of a green pull-request run skips the unit-test shards and reads that run's shard coverage. `tools/ci_tree_reuse.py` finds the run; any error or doubt runs the shards (#1602) → `common/tests/test_ci_tree_reuse.py` | ✅ |
| **Stage records, card and reminder** | `common/tests/test_stage_records.py` + `test_stage_card.py` + `test_digest_delivery_section.py` | ✅ |
| **SDK pin/mirror 一致** | `common/tests/test_sdk_contract_adoption.py` | ✅ |
| **App contract & hook scheduling** | `common/tests/test_app_contract.py` + `common/tests/test_reconcile_iac_inputs.py` | ✅ |
| **Finance Report fixed/preview cold-start budget** | `common/tests/test_deploy_primitive.py` + `test_preview_lifecycle.py` assert both backend healthchecks allow at least 450 seconds | ✅ |

---

## 9. Troubleshooting

```bash
# 平台服务没随 tag 上 → 查 reconcile 是否在 tag 上 fire（不是 main push）
gh run list --workflow="Reconcile IaC Inputs" --event push
gh run view <run-id> --log

# IaC Runner
ssh root@103.214.23.41 "docker logs iac-runner --tail 100"
curl -i https://iac.zitian.party/health   # 404 = routing/app drift，不是坏 payload

# 版本 tags
git fetch --tags && git tag -l "v*.*.*" | sort -V | tail -5
```

---

<a id="preview"></a>

## 10. Preview 生命周期回收 & 泄露处置 SOP

**生命周期是严格 1:1**:infra2 起一个 preview,就负责在它的 PR 关闭或分支删除后将其拆掉。preview 是被**强势管理**的资源,**不靠定期 GC 兜底**——残留的 preview 是**异常**(teardown 被跳过或失败),不是常态。

**拆除归 infra2**(app 不碰 Dokploy):通过统一前门 `deploy_v2 --type preview/{pr,branch} --version-ref <val> --down`(幂等)做权威拆除。

**泄露 = 告警,不是静默清理。** 每 6 小时的 `ops-checks` job `preview-leak-check`(`47 */6 * * *`)只**检测**:列出 `finance_report/preview` 与 `truealpha/preview` 下的 compose,把三类无歧义的孤儿判为泄露——

1. **无有效当前前缀的孤儿别名**(无 `branch-` 或 `pr-` 前缀,如遗留的裸 `main` 或已退役的槽位);
2. **已关闭 PR 的 `pr-<n>`**(1:1 teardown 漏了);
3. **远端分支已删除的 `branch-<name>`**。

拉不到 open-PR 或远端分支列表时,只判无有效前缀的孤儿(fail-safe)。**检测到泄露 → job 失败 → 飞书告警**。它**从不**在 CI 里删东西。

### 泄露告警处置 SOP

收到 `🚨 Dokploy preview LEAK detected` 飞书告警时:

1. **看清单**:打开告警里的 run,`Detect leaked previews` step 列出了泄露的 compose 名 + 原因。
2. **确认确实是泄露**:对应 PR 已关或远端分支已删?是无有效前缀的孤儿?(别误删正在用的有效分支或开放 PR 的预览。)
3. **根因 1:1 为什么没收**:查对应预览为何未执行 `--down` teardown——**修因比扫尾重要**(否则会反复泄露)。
4. **处置(手动、确定性)**:确认后在能访问 Dokploy 的机器上跑:
   ```bash
   python -m tools.preview_leak_check --remediate   # 删掉已确认的泄露 compose(含 volume)
   ```
   `--remediate` 是**唯一**会删除的入口,只人工按本 SOP 跑;cron 永远不删。

---

<a id="host-hygiene"></a>

## 11. VPS 通用宿主机 GC(host hygiene)— infra2 拥有

**部署环境的 GC 归 infra2。** 共享 VPS 宿主机的通用垃圾回收(老的已停容器、builder/image/network 缓存、journald、超大 Docker json-log、到期的隔离区批次、磁盘告警)由 infra2 拥有,不在 app 仓库。

- **机制**:`tools/host_hygiene_schedule.py` 在 Dokploy 里 provision 一个 `dokploy-server` 类型的 Schedule Job(`finance-report-vps-host-hygiene`,cron `17 3,9,15,21 * * *`)。**这个 Dokploy schedule 本身是执行器**(在宿主机上按 cron 跑那段 hygiene 脚本);该工具是**权威 provisioner**。
- **强势管理(不漂移)**:`ops-checks` 每天(`27 4 * * *`)跑 `host_hygiene_schedule --ensure`(幂等)重新声明这个 schedule,确保它不会被静默删改;失败 → 飞书告警。
- **保留期**:已停容器 72 小时;builder 缓存与未被使用的镜像 24 小时(默认值 `DEFAULT_BUILDER_PRUNE_UNTIL` / `DEFAULT_IMAGE_PRUNE_UNTIL`)。每天发多个版本时,72 小时的限制清不掉任何东西,磁盘贴着 `host-disk` 探针的 80% 线(#1621、#1624)。到期的隔离区批次由同一脚本清理,规则见 `ops.storage.md` SOP-003 步骤 4 和 5。
- **绝不碰 preview**:preview 由 infra2 的事件驱动 teardown(§10)回收;host hygiene 只用 `PR_PREVIEW_CONTAINER_PATTERN` **排除** preview 容器,从不删它们。
- **类型铁律**:schedule 必须是 `dokploy-server`;遗留的 `server` 类型(serverId 为 null)会被 `schedule.create` 接受但**永不执行**——这个静默 no-op 正是以前宿主机垃圾堆积的根因。

手动一次性 ensure(或排障):`python -m tools.host_hygiene_schedule --ensure --server-id null`(需 `DOKPLOY_API_KEY`)。

### 11.1 Infra-022 宿主机快速防护与带外心跳

既有 host hygiene 是每 6 小时的通用 GC，不能代替分钟级磁盘水位响应。
`bootstrap/01.dokploy_install/host_guard/` 是宿主机防护的声明源：

- Docker daemon 默认 `json-file` 轮转为 `max-size=50m`、`max-file=3`，并开启
  `live-restore`。安装前用宿主机 `dockerd --validate --config-file` 校验，保留
  `/etc/docker/daemon.json` 其他既有键；先 reload，验证 daemon 与业务仍在线。
  Docker 默认日志选项只对**新建容器**生效，旧容器须在后续安全重建时逐项验证；
  不得因追求日志上限直接重建单副本 Dokploy 控制面。旧容器在过渡期由现有
  host hygiene 的超大日志截断与下面的磁盘守护兜底。
- `disk_guardian` 由宿主机 systemd timer 每 5 分钟运行。低于 80% 不清理；
  达到 80% 向独立外部检查发 P1 信号，只清 dangling 镜像与过期 builder cache
  并记录前后水位；达到
  85% 才截断超过 100 MiB 的 Docker json 日志并向独立外部检查发送失败信号。
  不删卷、运行容器、已用镜像、备份或 preview 资源。一次清理不能把水位降回
  85% 以下时继续保持失败状态，下一轮不得假报恢复。
- `host_heartbeat` 由独立 systemd timer 每分钟运行；宿主机和 Docker 可达才向
  Healthchecks.io 发成功 ping，检查失败发 `/fail`，主机死锁/失联则停止 ping。
  Ping URL 只放在 root-only `/etc/infra2/host-guard.env`，不入库、不出日志。
  三个独立检查分别负责整机失联、磁盘 P1 和磁盘 P0；外部接收端的 period/grace/通知
  必须经停 ping 与触发 85% 的现场演练证明 10 分钟内送达。

生产应用按 `AGENTS.md` 的当前 head SHA owner 批准执行；先 dry-run 与
`dockerd --validate`，再装 timer/reload，核对 Docker/业务健康、systemd 最近
执行结果及外部送达。SSOT 的“已交付”以这些现场物证为准，不以文件入库为准。

---

## 12. Config-drift T3 reconcile(prod ↔ production marker)

> 治理弧线(T1 生成 / T2 强制 / T3 检测 / T4 隔离)中针对 **Dokploy 配置漂移**的 T3 检测器。
> 回答一个问题:**线上 production 跑的配置,还是最后一次显式 prod promotion
> 声明的那份吗?**

- **机制**:`tools/dokploy_config_drift.py` 对每个 iac_pinned 服务先证明线上
  `IAC_SOURCE_CONFIG_HASH` 能由其 `IAC_DEPLOY_REF` 重算,再与最新 `production/v*` marker 的
  expected source hash
  比较。两个期望 hash 都由**该 revision 自己的代码**计算(#1071):在该 commit 的临时 detached
  worktree 里运行它的 `tools/dokploy_config_drift.py`(不带任何凭据、只跑 main 上的 commit、单次 120s),
  用完即删;main 的代码在 release 之后改过输入枚举或 env plane 时会算出不同的 hash。release 代码
  跑不起来时退回本 checkout 的公式,并在该行 note 里写明原因。服务在新 release 中输入
  未变化时允许保留旧 deploy ref,避免无意义重启;ref 不是“必须等于最新 tag”的重部署开关。runtime secret 只进入
  `CONFIGURATION_SHA256`,不参与 release fidelity。旧部署缺 source identity 时分类为 `legacy_identity`,
  不伪装成 DRIFT;下次正常 release/reconcile 会迁移。
- **载体**:ops-checks.yml 的 `facet-reconcile` job（#542 起与 compose_id/dns 漂移合并为单一日对账）
  ——**日报,strict detection,绝不自动 remediate**:真实 drift / detector error / structural mismatch
  使 workflow 失败并保留报告(修复仍正常走 release/reconcile,见 §2/§3;这符合
  §"告警 vs 报告"的天级=报告铁律,归 [ops.obs](./ops.observability.md) 的 cadence 分层)。
- **反静默铁律**:工具查不了的服务必须以 `error` 行大声出现在报告里——"0 drift 但其实跳过了
  N 个服务"正是这个工具要消灭的谎言;每次运行前先 `--self-check`(fixture 自证)。
- **旧系统过渡**:无 `production/v*` marker = desired state 未知，检测段显式失败但不伪造
  confirmed drift；首次新契约 prod promotion 必须给出已知 production baseline，成功后 marker
  成为唯一目标，staging-only tag 永不会再改变 prod drift target。

---

## 13. GHCR image retention

`common/deploy/ghcr_retention.py` owns the policy; `tools/ghcr_retention.py` runs it.

| Rule | Value |
|---|---|
| Packages | `PACKAGE_REPOS` in the module: the five App images that publish one version set per commit, and their repository. |
| Root (kept) | A tag `vX.Y.Z` or `latest`; created in the last `KEEP_DAYS` (30) days; or a tag `<7 hex>` or `sha-<7 hex>` of a `main` commit with a committer date in the last 2 × `KEEP_DAYS` days (git history, not `created_at`: a cached build adds its tag to an old version). |
| Closure (kept) | Every manifest that a kept index names: platform images and attestations. |
| Deleted | Every other version, oldest first, in batches of `BATCH` (500). Each batch is planned from a fresh list, so a tag added during the run protects its version from the next batch on. Residual: a tag added to a version inside its own batch is not seen. |
| Fail closed | Each list is read twice and must name the same ids. A kept index that GHCR cannot read stops the plan. A manifest that a second list also lacks was replaced during the run and is skipped. No main commit in the window stops the plan. |
| Call budget | No delete starts when fewer than `RESERVED_CALLS` (2000) REST calls remain for the shared login. The count is read again after each plan. The next run resumes. |

Without `--apply` the tool prints the plan and deletes nothing. A deletion is permanent. The owner confirmed the dry-run counts before the first `--apply` (2026-11-25, #2000). A policy change needs a fresh dry run before merge.

| Trigger | Value |
|---|---|
| Schedule | `.github/workflows/ghcr-retention.yml` runs `--apply` daily at 03:41 UTC on `main`. Exit 3 (call reserve) is a warning; the next run resumes. The production contract judges a workflow with the table of `main`, so its `UNGATED_JOBS` entry landed in #2114 before the secret read. |
| Manual replay | `workflow_dispatch` of the same workflow; input `dry_run` prints the plan only. |
| Token | Secret `GHCR_RETENTION_TOKEN`: a classic PAT of the package owner with `read:packages` and `delete:packages`. Without it the run fails. |
| Retries | A read, a delete and the `git clone` of `recent_commits` get 3 attempts. A 404 on a delete retry is a success: the lost first reply had deleted the version. |

## Used by

- [docs/ssot/README.md](./README.md)
- [docs/ssot/core.environments.md](./core.environments.md)(环境定义;部署触发指向本文)
- [docs/ssot/bootstrap.iac_runner.md](./bootstrap.iac_runner.md)
- [Infra-015 in docs/project/archive/README.md](../project/archive/README.md#infra-015)(EPIC,已归档;契约以本文为准)
