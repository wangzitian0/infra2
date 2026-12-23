# Delivery SSOT (CI/CD · 环境触发 · 部署 · 发布)

> **SSOT Key**: `ops.pipeline`
> **Scope**: what starts a deploy, what production must run, how infra2 releases, and the delivery procedures that no skill or tool help holds. Environments: [core.environments.md](./core.environments.md).

## 1. 真理来源 (The Source)

| Fact | Upstream |
|---|---|
| Release train: triggers, jobs and guards | `.github/workflows/reconcile-iac-inputs.yml`, `common/deploy/reconcile_iac_inputs.py`, `common/deploy/promotion_guard.py` |
| Release train and production promotion steps | skills `release-train` and `deploy-evidence` (`.agents/skills/`) |
| Live train, slot and version state | `python -m tools.harness status --fetch --online` |
| App contract, hook env, hook schema and SDK range | `common/deploy/app_contract.py` (`HOOK_RUNNER_SECRET_NAMES`, `ACCEPTED_HOOK_SCHEMA_VERSIONS`), `APP_SDK_RANGE` in `common/deploy/canary_lines.py`, `tools/app_pin_check.py` |
| Stage records and card | `common/deploy/stage_record.py`, `python -m common.deploy.stage_record_reader --help`, `common/alerting/stage_card.py` |
| Config identity (`CONFIGURATION_SHA256`, `IAC_SOURCE_CONFIG_HASH`, `IAC_DEPLOY_REF`) | `common/deploy/sync_pipeline.py` writes the keys; `compute_local_config_hash` in `common/deploy/deployer.py` and `common/deploy/config_hash.py` compute the hashes |
| Alert and dashboard apply | [ops.observability.md](./ops.observability.md), `.github/workflows/apply-observability.yml` |
| Jobs that wait for the owner, and the `production` environment lock | `GATED_JOBS` in `common/gate/production_contract.py` (contract test `common/tests/test_production_environment_gate.py`), `common/gate/production_lock.py` |

## 2. 部署目标与触发 (Deploy targets & triggers) — 单一真理

- Stages, cells and phases: section 2.0. The three release steps of one change (merge, Staging tag, production promotion) that the rule tiers number "Stage 1" to "Stage 3": Vocabulary of section 2.0. Their cadence: Standing decisions D3 (Workspace tier). The production question: Workspace tier, section `Environment & Release train`.
- Staging and production deploy only release tags on the `main` of their repository, never a branch or a SHA: `validate_iac_ref_form` (`common/deploy/contract.py`), `assert_after_on_main` (`common/deploy/git_refs.py`), `assert_iac_ref_on_main` and `assert_app_version_ref_on_main` (`common/deploy/preflight.py`).
- A production promotion needs the green Staging post record of the same tag (`require_upstream_post` in `common/deploy/promotion_guard.py`). It promotes that tag and does not rebuild it.
- The owner sets the `production` environment. `common/gate/production_lock.py` reads its required reviewer, admin bypass and deployment branches. `prevent_self_review` stays off, so the owner can dispatch and approve the same run. The lock does not read this setting.
- Do not change a production service configuration by hand: the release train deploys it. Do not push `gh-pages` by hand: `.github/workflows/docs.yml` publishes it.

### 2.0 Delivery model

This section is the one definition of the delivery model: one input, seven rules and three lists (stage, goal, check). The rules and the lists state the model. Where a review found that the code differs from the model, the row carries a gap id, and the table "Gaps today" says what the code does. The lists name where each fact lives and do not copy it: the checks of a cell are in the SDK stage file and in the function that the row names. The gap table is not proven complete. [#2517](https://github.com/wangzitian0/infra2/issues/2517) holds the measured baseline, the order of work and the acceptance checks. The numbers are on the delivery board, not here.

#### Input and flows

- **Input.** Each delivery action takes `(app, stage, version)`. `app` is a unit: one App, one Canary line, or the platform. `version` is a commit up to Preview and a release tag after it. The environment, the hosts, the names and the data follow from the three (`common/deploy/env_config.py`, `common/deploy/instance_names.py`). The code coordinate is `(service, type, version_ref, iac_ref)` (section 4 and [core.environments.md](./core.environments.md) section 4.7): `iac_ref` is the infra2 commit that holds the deploy layers, a second input of each App deploy, and the workflows also pass a base domain.
- **Dev flow** (the flow Code to PR of the list at the end of this section): `local` and `ci`. It checks, and it deploys nothing.
- **Deploy flow** (the flow Tiered deploy): `preview`, `staging` and `prod`. Each stage has three phases: `pre` decides whether the action may start, `operation` acts and proves that the action worked, `post` writes the report. A report stops nothing by itself; the `pre` of the next stage reads it. Preview has one cell today (G4).
- **Scheduled audit** (`staging.provider_regression`): in neither of the two, on the clock. It reports what decays with time and not with a change.

#### Vocabulary

- Stage ids, cells, check lists, triggers, budgets, `enforcement`, `stop_on_fail`, `scale` and `capabilities`: `infra2_sdk.delivery.STAGE_METADATA` and `infra2_sdk.delivery.CELL_POLICIES`. Both read `src/infra2_sdk/data/stages.yaml` of infra2-sdk.
- The 5 stage ids are `local.advisory`, `github_ci.merge_authority`, `preview.runtime`, `staging.release_validation` and `prod.release_integrity`. `staging.provider_regression` is an operational flow, not a stage; its one cell is `scheduled_audit`.
- Name a stage by its id, or by the short name that starts its cell names (`local`, `ci`, `preview`, `staging`, `prod`), and a cell by its name, for example `ci.pre` or `staging.post`. A record is one `StageRecord` of one phase; the report of a stage is its `post` record. Do not number the stages, and do not copy a budget. The Root and Workspace tiers, the flow skills and the App rule files number the three release steps of one change (merge, Staging, production) as "Stage 1" to "Stage 3". Those numbers are not stage ids, and Preview has no number among them.
- A record names its units by kind (`_UNIT_KINDS` in `common/core/_sdk_wire.py`). A train record (Staging or production) lists `app:<service>`, `infra:<service>` and `harness:<directory>` (`plan_units` in `common/deploy/reconcile_iac_inputs.py`). A Preview record holds `app:<app>@<sha>` and `sdk:<version>`; the CI record and the audit record hold `sdk:<version>` alone (`sdk_unit` in `common/deploy/stage_record.py`).

#### Rules

| # | Rule | Gaps |
|---|---|---|
| R1 | **Key.** A deploy, a check, a report and a marker each belong to one `(app, stage, version)`. A check judges the state that its key made: not history, and not another commit. One red unit blocks itself and no other unit. The release of a red App moves back to its last Staging-green release; the red verdict stays on record and the red release is not promoted, so no red unit is hidden or dropped to make a tag green (Root section `Delivery and merge`) | G1, G2, G3 |
| R2 | **Phases and reports.** `pre` reads only: the report of the stage before, files at a ref, and whether the environment is ready. `operation` changes the environment and proves only the action: the unit is alive and serves the version, image digest and configuration hash that the run asked for. `post` checks behaviour and always writes its report, also after a red `operation`: the report then names the red unit, and the behaviour checks of that unit do not run. A report names its subject, the checks that ran and what it did not cover. A skipped, empty, unreadable or reused result is "not evaluated", never a pass, and a check that does not apply to the change is reported as not applicable, not as a pass. An environment that is not ready is a red of the environment, not of the version: it spends no release tag, and the failed jobs of the same run are run again by hand once the environment is back. A re-run of a production job is a production dispatch (Root section `Production reservation`) | G3, G4, G5, G6 |
| R3 | **Each stage adds one condition** (list 2) and judges only what that condition can change. A check belongs to the earliest stage that offers each condition it needs (`needs` of the check, `capabilities` of the cell). A wrong configuration fails at once through one self-check, which the SDK gives and an App extends: in `ci`, in `pre` and at container start. The pass rate must not fall from one stage to the next; a falling rate means that a later stage does the work of an earlier one | G7, G8, G16 |
| R4 | **A green report mints the object that the next stage accepts** (list 1), and the next stage accepts nothing else. Nothing is rebuilt: one image digest runs from the merge to production. The verdict of each run attempt of a stage after the merge, and of the audit, is one entry of the ledger (`LEDGER_ENVS` in `common/delivery/ledger.py`, branch `delivery-ledger`) | G9, G10 |
| R5 | **Light gates, heavy board.** Few checks block, and the board shows the pass rate, the false-red rate and the cost (seconds, model calls) of each. A new or changed blocking check of a cell first runs report-only, and a new merge gate first has `blocks_merge: false`; each blocks after its first runs show no false red. A blocking check with too many false reds becomes report-only. Neither the report-only start nor the move back to report-only applies to a production-path check or an identity check. A test added inside an existing check is not a new gate (Standing decisions D7). The thresholds: #2517 | G11, G15 |
| R6 | **Admission.** Heavy runs on one host wait for one another. A wait is queue time of the run, not a red. A cell declares its weight as `scale` | G12 |
| R7 | **Declared once.** An App is one row of `harness/apps.yaml` and its own manifest. A stage is one row of the SDK stage file. An environment is one row of `common/deploy/env_config.py`. infra2 code names no App, and it rejects nothing that the SDK `doctor` accepts. Only a production change returns to the owner (Root section `Production reservation`) | G13, G14 |

#### List 1, stage layer: what a stage accepts, does and mints

| Stage id (cells) | Accepts | pre | operation | post | A green mints | Trigger |
|---|---|---|---|---|---|---|
| `local.advisory` (`local.pre`) | One commit on a developer machine | App check list `local_pre` | — | — | Nothing durable. It does not decide a merge | git hook |
| `github_ci.merge_authority` (`ci.pre`) | The head commit of one pull request | App check list `ci_pre`; in infra2 the gates with `blocks_merge: true` in [ci-gate-inventory.yaml](./ci-gate-inventory.yaml) | — | — | The merge, and the image of the merged commit | Each push to the pull request |
| `preview.runtime` (`preview.post`) | One App `main` commit, picked by `candidates` in `common/deploy/preview_train.py`: the newest commit that carries an App release tag and has had no check goes before the tip. A commit is picked only when the workflow run of its own `push` CI has ended (`ci_ready`); a run still open two hours after its start is stuck, and its commit is passed over (`CI_RUN_HOLD`). A commit whose own `push` CI ended without success is passed over, with no record, and the next one by the same order is taken (`ci_red`); the plan output names it. The picked commit contains the commits between it and the newest checked commit, so a green check covers them for Standing decisions D4; they get no record of their own, and an App release among them is judged by its own record only | None (G4) | Deploy into a throwaway slot with empty stores; run the migrations | App check list `preview_gate`; then the slot is torn down | The Preview verdict of that commit: a `post` record with the subject `sha:<commit>`. A red check is bisected inside its batch, and the record names one commit (G2). An App release tag is cut only on a commit whose own record is green (G9) | A merge to App `main` makes a commit due (`merge_main`) once its CI is not red; `preview-train.yml` runs one check at a time |
| `staging.release_validation` (`staging.pre`, `staging.operation`, `staging.post`) | One infra2 release tag `vX.Y.Z`: a list of units, each an App release tag of `harness/repos.yaml` or the platform code at that commit | The check list of `staging.pre`; the code is `run_pre` in `common/deploy/reconcile_iac_inputs.py` (G4, G13) | Deploy and migrate each changed unit; the App check `smoke`; the Canary verification. The code is `run_operation` (G13) | App check list `staging_gate` | The marker `staging/vX.Y.Z` (G10) | Tag push; cadence: Standing decisions D3 |
| `prod.release_integrity` (`prod.pre`, `prod.operation`, `prod.post`) | One Staging-verified release tag | The check list of `prod.pre`; `run_pre` runs `upstream_post` on a promotion only (`require_upstream_post` in `common/deploy/promotion_guard.py`) (G4, G13) | Deploy; the App check `smoke`. The code is `run_operation` (G13) | App check list `prod_gate`, read-only | The marker `production/vX.Y.Z` (`common/deploy/release_markers.py`) | The dispatch `promote_prod=true`, approved by the owner (Root section `Production reservation`); question cadence: Standing decisions D3 |
| `staging.provider_regression` (`scheduled_audit`): a flow, not a stage | The state of the long-lived environments now | — | — | App check list `scheduled_audit`, run by `ops-checks.yml` | A report and a page issue. The audit stops no run by itself; what `prod.pre` reads in place of this report: G10 | Clock |

- Each phase writes one record (`common.deploy.stage_record.StageRecord`). A missing, expired or unreadable record is not a pass. Whether the checks after a red one still run is `stop_on_fail` of the cell.
- One owner approval covers one job. On a production promotion, `reconcile-iac-inputs.yml` skips its separate `post` job: the owner-approved `operation` job runs `smoke`, `prod_gate`, the upload of the `post (prod)` record and the push of the marker. `--phase post --promote-prod` replays the read-only `prod_gate` checks; it changes nothing in production and pushes no marker.
- A production promotion takes a verified tag as it is: it does not rebuild it and does not promote a part of a red tag.

#### List 2, goal layer: what each stage adds and judges

| Stage | Goal | Condition that it adds | It judges | Data |
|---|---|---|---|---|
| `local.advisory` | Local development: cheap errors stay on the machine | The code, with recorded model answers | What the files alone can show | Fixtures |
| `github_ci.merge_authority` | Code verification: the change holds by itself, with no deployed environment | A clean machine and the built image (G7) | Each check whose inputs are files at a ref (G8) | Fixtures. It needs no infra2 environment |
| `preview.runtime` | The code, the environment and the image work together | A real deployment on the infra2 hosts | Boot, migration from empty stores, the main journey | Empty stores of a throwaway slot. A fixed seed only if a measured failure class needs one |
| `staging.release_validation` | The whole flow and the data | A long-lived environment: an upgrade from the release that runs, data made through real paths, real providers | The upgrade, the closed loop on real-path data, the provider calls (G7, G16) | The minimal closed loop of one live-testing account (G7) |
| `prod.release_integrity` | The image digests that Staging verified run in production, unchanged. It should find no new defect | Real data | The identity of what runs, and read-only smoke | Real data, read-only |
| `staging.provider_regression` (a flow, not a stage) | Find what decays with time: data pipelines, external providers, drift | The clock | The state now, with no change to judge | The long-lived environments as they are |

The minimal closed loop: "real" means made through real paths (registration, upload, parsing, providers); the content is synthetic. Only the live-testing account moves between environments, through the public interface of the App and with no write to production. The sync proves registration (it creates the account by the real path) and isolation (a decoy account reads none of the imported objects). For each App the content is at most five rows: one identity, one input for each main journey, one real call to each external provider, one known answer, and one object that another account must not read. Staging is not a copy of production.

#### List 3, check layer: where a check is declared and who runs it

| Kind | Declared in | Run by |
|---|---|---|
| App check | One `infra2_sdk.delivery.CheckRow` of the App's `infra2_sdk.delivery.RuntimeHooksManifest`: its cells, command, `needs`, `writes` and time limit. `infra2_sdk.delivery` refuses a cell that does not offer the `needs`. Only in a Preview cell run for Preview (never Staging, whose record feeds the production promotion guard, and never production), a `report_only` row runs last and does not fail the cell: its verdict is `ok` with severity `report_only`, its `detail` says what it found, and the `preview_gate` check of the Preview record names it. Its `required_env` is required all the same: `execute_app_hook_slot`, the path of every deploy, asks for the variables of every check of the slot before any check runs, so a missing one fails the whole gate and no check runs. An expired `report_only` blocks again, and a cell with only such rows is red. `smoke` is an App check too: the SDK gives a default one, and infra2 runs it in the `operation` cells (`_run_operation_slots` in `common/deploy/reconcile_iac_inputs.py`) | Dev flow: the App, `python -m infra2_sdk.delivery run <cell>`. Deploy flow: infra2 after a deploy, `common.deploy.stage_hooks.run_cell` with `common.deploy.stage_hooks.STAGE_HOOK_PLANS` |
| Platform check (`contract`, `provenance`, `env`, `upstream_post`) | The check list of the `pre` cells in the SDK stage file. No manifest declares one | infra2: `run_pre` in `common/deploy/reconcile_iac_inputs.py` (G4, G13) |
| infra2 merge gate | [ci-gate-inventory.yaml](./ci-gate-inventory.yaml) | `infra-ci.yml` |

The count of every place that writes a check or stops a phase is a command, not a list: `python -m common.deploy.gate_inventory` (`--json` for a machine read) prints each site with its file and line for each stage and phase, from the code. It is a lower bound (three site forms, reach by name); the stages file declares fewer names than the code writes.

Owners (Standing decisions D1): infra2-sdk owns the definition (stages, cells, check lists, budgets, the runner of a cell, the validation of a manifest). infra2 owns the orchestration (order, waves, parallelism, retries, skip, admission) and the environment (hosts, domains, secret scope, data policy: [core.environments.md](./core.environments.md)). An App implements its checks and publishes its manifest.

#### Release objects

| Object | Minted by | Meaning |
|---|---|---|
| Commit SHA and image digest | The merge; App CI | What runs |
| App release tag | A green Preview verdict of its commit (G9) | An App commit that may enter a Staging candidate |
| infra2 release tag `vX.Y.Z` | `tools/release_tag.py` at a D3 trigger | A Staging candidate: one attempt, a list of units. A train that stops at `origin_reachable` ran no deploy: the run is re-run, and the tag is kept |
| Marker `staging/vX.Y.Z` | A green Staging `post` of every unit (G10) | The release passed Staging |
| Marker `production/vX.Y.Z` | The owner-approved promotion | The release that production must run |

#### Gaps today

Each row says what the code does at this commit where it differs from the model, and names the issue that closes it. The change that closes a gap deletes its row.

| # | Rule | The model | The code today | Closed by |
|---|---|---|---|---|
| G1 | R1 | A report is keyed by unit | `artifact_name` (`common/deploy/stage_record.py`) builds the key from the environment, the phase and the subject. A train record holds every unit of its plan (`plan_units` in `common/deploy/reconcile_iac_inputs.py`), and the platform is one `infra:<service>` unit for each platform service | #2520 |
| G2 | R1 | A check judges its own key | The Canary verification of `staging.operation` can fail on a monitoring run that failed before the deploy (`_evaluate_ledger_signal` in `common/observability/canary_verify.py`). A red Preview check is not bisected: its record names the picked commit | #2520 |
| G3 | R1 | One red unit blocks itself | `tools/release_tag.py --revert-to` moves App releases back only to a production-verified tag, by hand. The `sync-inputs` job opens one pull request for each App unit whose release is a defect of the release, not of the environment, and moves only that pin to the newest older Staging-green release, not below the production marker (`tools/revert_red_app.py`). When no Staging record in reach holds a green gate of the unit (a train that does not redeploy a unit writes no check of it), the anchor is the pin of the newest `production/` marker tag, which production runs: never the red release itself and never a release newer than it, and the pull request names the anchor. A unit counts when its own gate, its own deploy or its own `operation` check was red for the same release in the `post` records of two release tags, and that was the only red unit of each record while another unit of it was green (no text of a failure is read; a release that breaks two Apps at once is not reverted automatically). No revert follows when the cause is a dependency, a prover or the train, when the production marker is unread, when a revert pull request for that red release was closed, or when the owner pinned a reverted release again after the red records. A Canary line (a row of `harness/apps.yaml` with `release_line`) follows its infra2-sdk release: a red line is reported and never reverted. A Staging plan selects an App when its pin differs from the release that Staging runs: the pin of the newest release tag whose `operation` record applied the App, read back to the newest `production/` marker (`staging_served_pins` in `common/deploy/reconcile_iac_inputs.py`); an unreadable record, a failed deploy or a missing token makes the release unknown and selects the App again. A production plan is cumulative from its marker and also selects an App whose pin differs from the release that production runs: the pin of the newest tag after the marker whose production `operation` record applied the App, else the marker's pin (`production_served_pins`), because a production run that deploys and then fails leaves no marker. A tag with no production record never ran; a passed `pre` record with no `operation` record, an unreadable record, a failed deploy or a missing token makes the release unknown and selects the App again (production only, never Staging). The hold on a reverted release lasts until a newer App tag exists (`_reverted_app_tags` reads every revert commit); a flake-only recovery needs the owner or a newer tag. It opens no issue in the App repository, because nothing here shows that its token can write there. One deploy command holds every platform unit of a train and has one exit code, so a red platform unit makes each App whose store that command deploys wait (`unit_dependencies` and `run_deploy_commands` in `common/deploy/reconcile_iac_inputs.py`). A unit with no hooks is proven by the `smoke` of its App or of the newest Canary line (`hook_prover`): when that prover is red in `operation`, `post` does not evaluate the unit | #2520 |
| G4 | R2 | `pre` reads whether the environment is ready | Preview has one cell, `preview.post`: it has no `pre`, and its deploy writes no `operation` record. `run_pre` runs no `env` check, in Staging or in production, so a missing value is first found in `operation`. | #2521 |
| G5 | R2 | Not evaluated is never a pass | A health route answered `healthy` while one of its verdicts was failing (#2513); on 2026-12-18 the Staging route of truealpha answered `healthy` with its critical verdict `job_run_health` red (`python -m tools.harness reality`). A hash-skipped App carries the newest green gate of its release from the `post` records of the release tags before it, else runs its gate (`run_post` in `common/deploy/reconcile_iac_inputs.py`). That walk steps over a tag with no `push` post record, so a carried gate may have tested an older configuration of the same release | #2519 |
| G6 | R2 | A red of the environment spends no release tag | `origin_reachable` of `run_pre` stops a train before the deploy when the edge cannot reach the host, and the tag is kept (`check_origin_reachable` in `common/deploy/reconcile_iac_inputs.py`). A host that fails after `pre` is still a red train of its tag: a record has no verdict for a red of the environment. A Staging wait that runs out (G12) stops the train before any deploy with the red check `host_admission`, which the board counts apart from a red of the release; the run of the tag is still red | #2540, #2545 |
| G7 | R3 | A stage judges only what its condition adds; Staging holds the closed loop of a live-testing account | `_resolve_check_cells` of `infra2_sdk.delivery` places a check with no listed cells in several cells that offer its `needs`, not only in the earliest. `local.pre` and `ci.pre` offer the same `capabilities`, so `needs` cannot place a check in `ci` and not in `local`. The SDK has no slot for the account sync. In release `v4.17.0` of the SDK (2026-12-18; infra2-sdk#427 and #429) only `staging.post` and `scheduled_audit` offer `real_llm`, so a check that needs it and lists no cell runs in both; the 4.16 line, which infra2 (`uv.lock`) and the Apps pin today, still offers it in `preview.post` and `prod.post` | #2522 |
| G8 | R3 | A check with file inputs runs in `ci`; one configuration self-check | Static validations of an App release still first run at Staging (#2519 holds the list). The self-check is written again in infra2, in the Canary and in each App | #2519, #2521 |
| G9 | R4 | A green Preview verdict mints the App release tag, and nothing else does | The workflow `app-release-tag.yml` of `infra2-sdk` cuts the tag from the verdict in the ledger and gives the images the tag in the same run; `truealpha` and `finance_report` call it every 15 minutes (`release-tag.yml` of each App), and neither has a retag job on a tag push any more. The Actions token was refused (HTTP 403) when it created a tag at a commit older than the tip of `truealpha` on 2026-12-18 (not at the tip; `finance_report` tagged an older commit), and the resume step of the workflow then keeps that commit: a run stays red until a person creates the tag. Nothing stops a person from pushing a tag by hand: it gets no images. A tag on a commit with no green record of its own waits at the pin check (`check_app_preview_verified` in `common/deploy/pin_sync_bot.py`). The `app_pins` check of `run_pre` passes such a pin in two cases (`_is_production_pin` and `_cochange_contract_exempt` in `common/deploy/reconcile_iac_inputs.py`) | #2520 |
| G10 | R4 | A green Staging mints `staging/vX.Y.Z`; `prod.pre` reads reports | No such marker exists: "Staging-verified" is read from run lists and from artifacts that expire, and `python -m tools.harness status` cannot name the production candidate. The production guard reads no record of the scheduled audit. It reads the `nightly_verdicts` list that the App serves on its Staging health route (`check_staging_nightly_verdicts` in `common/deploy/promotion_guard.py`), and `STAGING_NIGHTLY_VERDICT_CHECKS` names the verdicts of one App | #2520, #2519 |
| G11 | R5 | A new blocking check reports first | No cell check has a report-only mode | #2520 |
| G12 | R6 | Heavy runs on one host wait for one another | The waits exist pair by pair, not as one admission: `wait_for_peer_train_operation` and `wait_for_audit_turn` in `common/core/harness/prod_queue.py`, and `plan` in `common/deploy/preview_train.py`. Since #2556 a Staging `operation`, and a single-gate dispatch without `promote_prod` that is not `preview_gate` and names no `target_url`, wait for a production `operation`, for the scheduled App audit past its setup and for a Preview check that runs or waits for its turn. A production `operation`, and a single-gate dispatch with `promote_prod`, wait for a Staging `operation` that holds the host and for nothing else (production paths: Root section `Production reservation`): a production `operation` and the audit do not wait for each other, and a Preview check that already runs or waits in its concurrency group goes on beside it (a Preview check waits for nothing). The audit waits for a Staging train and a Preview check. The Preview plan dispatches no check while a Staging train runs or waits, a production `operation` runs or the audit runs past its setup. A Staging wait that runs out or cannot read the runs is the red check `host_admission`, and the board counts it apart from a red of the release; a single-gate dispatch then runs no hook and writes no record. The audit runs as serial segments of at most 600 declared seconds each, one matrix job per segment, and holds the host one segment at a time (a check whose own timeout is longer is a segment by itself); nothing schedules by `scale`: infra2 passes it to a hook as `HOOK_SCALE` (`common/deploy/stage_hooks.py`) | #2545 |
| G13 | R7 | One source for each fact | The slot-to-cell map exists in the SDK and twice in infra2 (`common/deploy/stage_hooks.py`, `common/deploy/app_contract.py`). infra2 keeps a copy of the cell runner (`common/core/_sdk_wire.py`) and a second tuple of unit kinds (`KINDS` in `common/observability/delivery_section.py`). The SDK takes a manifest that the schema gate of infra2 rejects. On `main`, the `record` job of `infra-ci.yml` writes a `post` record under the stage id `github_ci.merge_authority` (`CI_ENV` in `common/deploy/stage_record.py`) and `require_upstream_post` reads it; the SDK stage file has no `post` cell for that stage. The checks that `run_pre` and `run_operation` record are not the check lists of their cells in the SDK stage file | #2518 |
| G14 | R7 | infra2 code names no App; one environment table | Orchestration code and workflows name Apps, for example `common/deploy/reconcile_iac_inputs.py`, `common/deploy/promotion_guard.py` and `reconcile-iac-inputs.yml`; #2517 holds the count. Environment names have two spellings (`ENVIRONMENTS` in `common/deploy/instance_names.py` and in `common/deploy/env_config.py`), and code outside `instance_names.py` builds instance names. A new App needs a stack directory and the registrations that [07.new-service-sop.md](../onboarding/07.new-service-sop.md) lists, and the L4 deployers hold App compose templates and App deploy facts ([init.md](../../init.md)) A new App row also needs one manual step before its first train per environment: `invoke vault.setup-approle --project=<app> --service=app` creates its Dokploy compose and AppRole (the train's App rollout only finds an existing compose, and the runner's Vault policy cannot create an AppRole); `todo_v4_16` (2026-12-11) and `todo_v4_17` (2026-12-18, run 50259610243) both stopped there (`docs/onboarding/07.new-service-sop.md` step 5). Since #2517 the `operation` phase reads this before its first unit (`app_provisioned`, `check_apps_provisioned` in `common/deploy/reconcile_iac_inputs.py`): a missing compose or AppRole stops the train with the command, no unit deploys, and the board counts it as the environment. Making the AppRole in the train needs the right to write a Vault policy for the runner token, which is a production change (Root section `Production reservation`) and is not done. Decision (2026-12-18, delivery coordinator): the train does not make the AppRole. The stop happened 2 times in 8 days (`todo_v4_16`, `todo_v4_17`), it now comes before the first unit and names the command, and a re-run keeps the tag; a runner token that can write policies is the larger risk. | infra2-sdk#413, #2522 |
| G15 | R5 | The board shows what a run costs | No record counts the model calls of a run or of a check: `CheckVerdict` and `StageRecord` (`common/core/_sdk_wire.py`) and the ledger entries have no such field. No reader counts them for a run or a check: the Canary verification reads the model spans of the Canary App (`common/observability/canary_verify.py`, with `gen_ai_spans_query` of `common/observability/signoz_queries.py`), and the dashboards of the two Canary Apps show model cost over time | #2518 |
| G16 | R3 | Staging judges the provider calls of an App that depends on a model | No check of finance_report or truealpha on the release path calls a real model or provider. Each finance_report check that needs `real_llm` or `real_provider` lists only `scheduled_audit` (its `runtime-hooks.manifest.json`), and no truealpha check needs either. The audit stops no run (list 1); the production guard reads the `nightly_verdicts` of the Staging health route instead (G10). On the release path only the Canary verification of `staging.operation` calls a real model: two summary requests, one streamed, for each Canary line, and one more attempt after a red one (`run_canary_reality_gate` in `common/deploy/reconcile_iac_inputs.py`, `verify_canary` in `common/observability/canary_verify.py`); production makes none | #2521, #2522 |

#### Flows, board, health route

- Flows: Code to PR and Tiered deploy move a change. Alert and watch (on a red state) and Periodic report (on the clock) watch the environments: [ops.observability.md](./ops.observability.md). Find the cause turns an alert or an issue into a fix: `python -m tools.diagnose --help` and Standing decisions D2. These three flows read records and telemetry. They never deploy.
- Delivery ledger: the branch `delivery-ledger` holds one file for each run attempt of the stages after a merge (`common.delivery.ledger`; the workflow `delivery-ledger.yml` is the only writer; the last job `ledger` of the Preview, train and ops-check workflows dispatches it with the run id, and it adds the new attempts after that run ends). Its readers make no API call for a run: `python -m tools.harness board --help` (six numbers for each stage, unit and check), the daily card and the Delivery section of the digest. The ledger reports. No gate reads it.
- Delivery board: `common.observability.delivery_board` defines each metric, its goal and its rolling window (`LAST_TRAINS`, `WINDOW_DAYS`), and `tools/delivery_board.py` computes the infra2 board and sends the daily card (`watchdog.yml`). The card also shows, for each production run since the owner decision of 2026-12-21 (wangzitian0/dev_env#658), who started it and who approved it, and names each pair that differs from the expected one (`common.delivery.production_approvals`). The board reports. It gates nothing.
- Health route. The App health route is `/api/health` (`APP_HEALTH_PATH` in `common/core/constants.py`; `infra2_sdk.service.init_service` mounts it with `include_api_health=True`). current: a Preview polls the `readiness_probes` of its `PreviewServiceConfig` (`common/deploy/env_config.py`), and an App rollout polls the route of `verify_public_health` (`common/deploy/steps/app_rollout.py`). target: each deploy polls the health route of `infra2_sdk.service` (Standing decisions D1).

### 2.1 GitHub Actions runtime 基线

- Minimum major of each official action: `MINIMUM_OFFICIAL_ACTION_MAJORS` in `common/tests/test_workflow_reference_contract.py`. Read the release notes of a new major before you raise a value there.
- Run each `uv sync` and `uv pip install` line of a workflow, and each `pip install` line of a step that reads `tools/sdk_requirement.py`, through `scripts/ci_retry.sh`. Exception: the job `host-hygiene-schedule` of `ops-checks.yml` is a production path (`AGENTS.md` merge gate rule 6), so its install line makes one attempt.
- Test policy: Standing decisions D7 (Workspace tier).

## 3. 发布机制 (Release model) — infra2 是独立产物

- A release tag `vX.Y.Z` is a Staging candidate. The newest `production/<tag>` marker names the release that production must run (`common/deploy/release_markers.py`). The `operation` job writes the marker after the deploy, `smoke` and `prod_gate` pass. `main` ahead of the newest release tag is unreleased work, not drift.
- Cadence: Standing decisions D3 (Workspace tier). The `sync-inputs` job of `reconcile-iac-inputs.yml` runs `tools/release_tag.py --push` on its schedule; the tool cuts the next patch tag on `origin/main` only at a D3 Staging trigger (`decide` in `common/deploy/release_tag.py`). Preview (`preview.runtime`): `preview-train.yml` checks one picked App `main` commit at a time (#2321; section 2.0, list 1). A pinned App release is judged by the Preview record of its own commit only (`read_preview_ancestor_record` in `common/deploy/stage_record_reader.py`); the record of a descendant says nothing about it. A release that `candidates` does not take gets its check by a dispatch of `deploy.yml` with `check`. The newest record of a commit counts, so a manual rerun (or `--force`) replaces a failed record without deleting artifacts by hand. `common/deploy/preview_train.py` defines the selection and record check. `prod_gatekeeper` of `python -m tools.harness status` checks the D3 production triggers in `_compute_train_gate` (`common/core/harness/status.py`).
- When a PR is done: Standing decisions D4 (Workspace tier); the current merge state is in [ops.merge-gate.md](./ops.merge-gate.md). Who approves a production change: Root section `Production reservation` (Standing decisions D5).
- Unit retry in a train run: `run_deploy_commands` and `UNIT_RETRY_BACKOFF_SECONDS` in `common/deploy/reconcile_iac_inputs.py`. Retry classes: `common.deploy.transient_failure.classify_failure`.

### 3.3 Production marker: record by hand

GitHub rejects the marker push of a GitHub App token when the workflow files of the tagged commit differ from `main`. The promotion run then stays green, prints `production marker production/<tag> is pending` and writes `marker_pending` to its result JSON. Record the marker by hand:

1. Read the newest `(PROD <tag>)` run of the tag. Continue only if it is `success`, no later production run exists, and its job annotations (`gh api --paginate repos/<repo>/check-runs/<job id>/annotations`) hold the pending-marker warning of that exact tag.
2. Make sure that the tag is on `main`, no marker exists for it, it is newer than the newest marker, and no reconcile run is waiting, pending, in progress or queued.
3. Run `git fetch --tags origin`. Get `<sha>` from `git rev-parse <tag>^{commit}`. Run `git tag production/<tag> <sha>`, then `git push origin refs/tags/production/<tag>`. `git ls-remote --tags origin refs/tags/production/<tag>` must then show `<sha>`. Never move a marker.

## 4. `deploy_v2` 坐标(部署前门 SSOT)

`deploy_v2` is the one deploy entry for each unit. Coordinates `(service, type, version_ref, iac_ref)`, deploy types and production flags: `python -m tools.deploy_v2 --help`.

## 5. IaC Runner 集成

Runner contract: [bootstrap.iac_runner.md](./bootstrap.iac_runner.md). Client: `common/deploy/iac_runner_client.py`. Self-update: `scripts/deploy_iac_runner_bootstrap.sh`. Fan-out from changed files to services: [deploy-dependencies.yaml](./deploy-dependencies.yaml) and `common/deploy/dependencies.py`.

### 5.4 Platform images built by CI

Image list and tag kinds: `PLATFORM_IMAGES` in `common/deploy/platform_images.py`. Build, pin output and manual run: `.github/workflows/platform-images.yml`. A `commit` image has no tag for a release that is older than its first commit-tag build. Before you deploy such a release, run `platform-images.yml` by hand with `ref` set to that release. Else `deploy_v2` waits `DEPLOY_V2_IMAGE_WAIT_SECONDS` (`common/deploy/preflight.py`) and fails.

## 7. Hotfix 流程

```bash
# The train refuses a tag that is not on origin/main, so a hotfix goes through reviewed main.
git checkout <production tag> && git checkout -b hotfix/<name>
git commit -am "fix: <cause>"
gh pr create --base main --fill   # fast review, then merge to main
uv run python tools/release_tag.py --push -m "hotfix: <cause>"   # prints the new tag
# On `wait` or `hold` (`decide` in common/deploy/release_tag.py) while production is down, push the tag by hand:
# git fetch origin main && git tag -a vX.Y.Z -m "hotfix: <cause>" FETCH_HEAD && git push origin vX.Y.Z
# After Staging passes, promote the tag with the skill deploy-evidence.
```

### 7.1 Exact-release rollback

The train moves production forward only: `assert_production_marker_advances` (`common/deploy/reconcile_iac_inputs.py`) refuses a tag that is older than the newest production marker. `deploy_v2` rolls an App back by itself when its post-deploy gate fails (`--pause-rollback`, `--max-rollback-attempts`).

1. Read the `ROLLBACK_CLASS` of the schema gate (`common/deploy/schema_gate.py`; runbook [infra022-p0.md](../runbooks/infra022-p0.md)).
2. Revert the bad change on `main`. To restore the prior release of an App, revert its `release_tag` pin in `harness/repos.yaml`. Cut a release tag (section 7 for an outage) and let Staging pass.
3. The owner approves that exact tag (Root section `Production reservation`). Promote it with the skill `deploy-evidence`.

<a id="preview"></a>

## 10. Preview 生命周期回收 & 泄露处置 SOP

Lifecycle, leak classes and modes: `common/deploy/preview_leak_check.py`. Slot deploy and teardown: `common/deploy/steps/preview_slot.py` and `--down` in `python -m tools.deploy_v2 --help`. Detection: job `preview-leak-check` of `ops-checks.yml`. On the alert `🚨 Dokploy preview LEAK detected`:

1. Open the run of the alert. The step `Detect leaked previews` lists each leaked compose name and its reason.
2. Confirm each leak: its remote branch is deleted, its `branch-main` stack is older than its run window, its pull request is closed (a retired `pr-<N>` stack), or its alias has no valid prefix. Do not delete the preview of a live branch while it runs.
3. Find why the teardown did not run, and fix that cause first.
4. On a machine with Dokploy access, run `python -m tools.preview_leak_check --remediate`. Only this command deletes. The scheduled job never deletes.

<a id="host-hygiene"></a>

## 11. VPS 通用宿主机 GC(host hygiene)— infra2 拥有

Provisioner, schedule, schedule type, retention and the preview exclusion: `common/deploy/host_hygiene_schedule.py` (`python -m tools.host_hygiene_schedule --help`). Daily re-assert: job `host-hygiene-schedule` of `ops-checks.yml`. Production paths: `AGENTS.md` merge gate rule 6.

### 11.1 Infra-022 宿主机快速防护与带外心跳

Declaration: `bootstrap/01.dokploy_install/host_guard/` (`daemon.json`, `install_host_guard.sh` and the systemd timers). Disk thresholds: `WARNING_PERCENT`, `CRITICAL_PERCENT` and `LOG_LIMIT_BYTES` in `tools/disk_guardian.sh`. Heartbeat: `tools/host_heartbeat.sh`. Production apply and acceptance: [host_guard/README.md](../../bootstrap/01.dokploy_install/host_guard/README.md).

## 12. Config-drift T3 reconcile(prod ↔ production marker)

Detector (read only, report only): `common/deploy/config_drift.py` (`python -m tools.dokploy_config_drift --help`). Daily report: job `facet-reconcile` of `ops-checks.yml`. A repair goes through the release train.

## 13. GHCR image retention

Policy and its keys (`PACKAGE_REPOS`, `KEEP_DAYS`, `BATCH`, `RESERVED_CALLS`): `common/deploy/ghcr_retention.py`. Runner: `tools/ghcr_retention.py`. Without `--apply` it prints the plan and deletes nothing. Schedule, manual replay and token: `.github/workflows/ghcr-retention.yml`. A deletion is permanent: run a fresh dry run before you merge a policy change.
