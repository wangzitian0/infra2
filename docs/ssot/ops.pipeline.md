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

### 2.0 Delivery model: five flows, five stages, three phases

This section is the one definition of the delivery model. **current** marks what the code does at this commit. **target** marks a decided design that is not built: [#2517](https://github.com/wangzitian0/infra2/issues/2517) tracks it and holds the measured baseline, the order of work and the acceptance checks. A sentence with no mark is current. Three places state a rule: the column "A pass proves" of the stage table, the phase rules, and the column "Principle". A **current** note or the column "Gap today" names a known place where the code does not hold a rule yet; these notes are not a complete list.

#### Vocabulary

- Stage ids, cells, check lists, triggers, budgets, `enforcement`, `stop_on_fail` and `capabilities`: `infra2_sdk.delivery.STAGE_METADATA` and `infra2_sdk.delivery.CELL_POLICIES`. Both read `src/infra2_sdk/data/stages.yaml` of infra2-sdk.
- The 5 stage ids are `local.advisory`, `github_ci.merge_authority`, `preview.runtime`, `staging.release_validation` and `prod.release_integrity`. `staging.provider_regression` is an operational flow, not a stage; its one cell is `scheduled_audit`.
- Name a stage by its id and a cell by its name, for example `ci.pre` or `staging.post`. Do not number the stages, and do not copy a budget. The Root and Workspace tiers, the flow skills and the App rule files number the three release steps of one change (merge, Staging, production) as "Stage 1" to "Stage 3". Those numbers are not stage ids, and Preview has no number among them.
- A unit is one App, one Canary line, or the platform. **current:** a train record (Staging or production) lists its units by service, as `app:<service>`, `infra:<service>` and `harness:<directory>` (`plan_units` in `common/deploy/reconcile_iac_inputs.py`). A Preview record holds `app:<app>@<sha>` and `sdk:<version>`; the CI record and the audit record hold `sdk:<version>` alone (`sdk_unit` in `common/deploy/stage_record.py`). The prefix of a unit is its kind (`KINDS` in `common/observability/delivery_section.py`).

#### Stages: one subject, one claim, one durable result

| Stage id (cells) | Subject | A pass proves | Trigger | pre | operation | post | A pass leaves |
|---|---|---|---|---|---|---|---|
| `local.advisory` (`local.pre`) | One commit on a developer machine | Cheap errors stay on that machine. It does not decide a merge | git hook | App check list `local_pre` | — | — | Nothing durable |
| `github_ci.merge_authority` (`ci.pre`) | The head commit of one pull request | The change holds by itself, with no deployed environment | Each push to the pull request | App check list `ci_pre`; in infra2 the gates with `blocks_merge: true` in [ci-gate-inventory.yaml](./ci-gate-inventory.yaml). **target:** each check whose inputs are files at a ref runs here; an infra2 pull request that moves an App release in `harness/repos.yaml` replays the static deploy-time validation of that release | — | — | The merge; App CI builds the image of the merged commit. **current:** on a push to `main`, the `record` job of `infra-ci.yml` also writes a `post` record of that commit under this stage id (`CI_ENV` in `common/deploy/stage_record.py`), and `require_upstream_post` reads it. The SDK stage file has no `post` cell for this stage |
| `preview.runtime` (`preview.post`) | The App `main` commits after the newest checked commit, checked at one picked commit: the tip, or first the newest commit that carries an App release tag and has had no check, also behind a checked commit (`candidates` in `common/deploy/preview_train.py`) | The verdict that PR CI cannot give, at the same grain as PR CI: each merged pull request boots, migrates and passes its main journey on the platform. The App under test runs on the infra2 hosts. The job that deploys it and runs the checks is a GitHub Actions job (`deploy.yml`), and the checks run as a serial train | `merge_main` in the SDK stage file: a merge makes a commit due. infra2 schedules the check: `preview-train.yml` on its schedule, one check at a time; the commits between the newest checked commit and the picked commit ride its check | — | Deploy the picked commit into a throwaway slot with empty stores, and run its migrations | App check list `preview_gate`. Then the slot is torn down, and the record holds the `teardown` check | One `post` record with the subject `sha:<commit>`. **target:** a red check is bisected inside its batch and the record names one commit; an App cuts a release tag only on a commit whose own record passes |
| `staging.release_validation` (`staging.pre`, `staging.operation`, `staging.post`) | One release tag `vX.Y.Z`: the App releases of `harness/repos.yaml` and the platform code at that commit | This set upgrades from the release that Staging runs, and works in a long-lived environment that holds data made through real paths | Tag push; cadence: Standing decisions D3 | The check list of `staging.pre`. **current:** `run_pre` (`common/deploy/reconcile_iac_inputs.py`) records `contract`, `provenance`, `public_edge`, `app_pins` (it reads the Preview record of each pinned App release and the Canary record of its SDK version) and `observability_dry_run`. It runs no `env` check, and it runs `upstream_post` only on a production promotion. **target:** `env` runs the configuration self-check over the supplied values | Deploy and migrate each changed unit; `smoke`; Canary verification | App check list `staging_gate`. **target:** it signs in as the live-testing account | The three stage records and the conclusion of the tag-push run. **target:** the marker `staging/vX.Y.Z` |
| `prod.release_integrity` (`prod.pre`, `prod.operation`, `prod.post`) | One Staging-verified release tag | The image digests that Staging verified now run in production, unchanged. This stage should find no new defect | The dispatch `promote_prod=true`, approved by the owner (Root section `Production reservation`); question cadence: Standing decisions D3 | The check list of `prod.pre`. **current:** on a promotion `run_pre` adds `upstream_post`: `require_upstream_post` (`common/deploy/promotion_guard.py`) reads three records: the green Staging `post` record of the same tag, the green `main` CI record of its commit, and a green `staging_gate` of each App release after the last production marker. It also runs `check_prod_canary_health`, `assert_uv_lock_sdk_verified` and `assert_promoted_apps_canary_in_production`. `check_staging_prod_digest_continuity` compares the Staging and production image digests, and gives no finding when it has no digest to compare (#2519). `STAGING_NIGHTLY_VERDICT_CHECKS` names the truealpha verdicts that the guard reads. **target:** it reads each verdict that the App marks critical, and holds no verdict name | Deploy; `smoke` | App check list `prod_gate`, read-only | The marker `production/vX.Y.Z` |
| `staging.provider_regression` (`scheduled_audit`): a flow, not a stage | The state of the long-lived environments now | It finds what decays with time and not with a change: data pipelines, external providers, drift | Clock | — | — | App check list `scheduled_audit`, run by `ops-checks.yml` | A report and a page issue. It stops no run. **current:** the production guard reads no record of this flow. It reads the `nightly_verdicts` list that the App serves on its Staging health route (`check_staging_nightly_verdicts` in `common/deploy/promotion_guard.py`), and a red verdict that it reads holds a production promotion |

The pass rate must not fall from one stage to the next. A falling rate means that a later stage does the work of an earlier one. The numbers are on the delivery board and in #2517, not here.

#### Phases

- **pre reads only.** Its inputs are files at a ref, upstream records, the state of the secret supply, and probes that read the environment and change nothing (**current:** the `public_edge` probe of the Canary hosts, and the health routes that the production guard reads). It answers whether the change may start. A red `pre` keeps the run from changing the environment. Whether the checks after a red one still run is `stop_on_fail` of the cell.
- **operation changes the environment and proves only that the action itself worked**: the unit is alive and serves the version, image digest and configuration hash that the run asked for. A red unit stops and does not enter post.
- **post checks behaviour.** The environment has changed; each check runs to its end. A red unit cannot be promoted.
- **What does not depend on this change stays out of the three phases**: monitoring history, data-pipeline health and provider state belong to the scheduled audit; `prod.pre` reads their newest verdicts once. **current:** it reads them from the health route of the App and from no record of the audit flow (rows `prod.release_integrity` and `staging.provider_regression` above). **current:** the Canary verification of `staging.operation` fails on a monitoring run that failed before the deploy (`_evaluate_ledger_signal` in `common/observability/canary_verify.py`).
- Each phase writes one record (`common.deploy.stage_record.StageRecord`). A missing, expired or unreadable record is not a pass.
- On a production promotion (`promote_prod=true`), `reconcile-iac-inputs.yml` skips the separate `post` job and runs `smoke`, `prod_gate`, the `post (prod)` stage-record upload and the `production/<tag>` marker inside the owner-approved `operation` job; explicit CLI `--phase post --promote-prod` replays the read-only `prod_gate` checks without mutating production or pushing markers.

#### Principles

Each principle names the case that shows its gap today. The cases are runs and issues; this section does not copy their numbers.

| # | Principle | Gap today |
|---|---|---|
| P1 | **Earliest stage.** A check runs at the earliest stage and phase that holds all of its inputs | The schema-check field of an App manifest is held in a file at the App release tag; its first read was in `staging.operation` (fixed by wangzitian0/truealpha#2134). A secret with no value was found in `staging.operation`, not in `staging.pre` |
| P2 | **A green states its evidence.** A pass names its subject (ref and image digests), how many checks ran and what it did not cover. A skipped, empty, unreadable or reused result is "not evaluated", never a pass. A check that does not apply to the change is reported as not applicable, and is not counted as a pass | `GREEN_RESULTS` in `common/deploy/stage_record.py` counts `skipped` as green. A unit that the train skips by its configuration hash is recorded as a passed check, `hash_skip`, and names no earlier record. A health route answered `healthy` while one of its verdicts was failing (#2513) |
| P3 | **Verdicts by unit.** One red unit blocks itself and no other unit. The release of a red App moves back to its last Staging-green release, so the next tag is whole-green. The red verdict stays on record and the red release is not promoted, so this excludes no failing unit (Root section `Delivery and merge`) | A red `operation` job skips `post` for every unit. A red Canary line stops every App of the train (the wave barrier in `run_operation`). `tools/release_tag.py --revert-to` moves App releases back only to a production-verified tag, and a manual pull request moved the App release back (#2512) |
| P4 | **The right subject.** A check judges the state that this change made, not history and not another commit | Canary verification failed on earlier monitoring runs; a Preview failure of a descendant commit vetoed a pinned App release; one image digest was compared with the health route of another image (#2514) |
| P5 | **A new gate reports first.** A new or changed blocking check of a cell first runs report-only, and a new merge gate first has `blocks_merge: false`. Each blocks after its first runs show no false red. A blocking check with too many false reds becomes report-only. Neither rule applies to a production-path check or an identity check. A test added inside an existing check is not a new gate (Standing decisions D7) | New checks went red on their first real run after the merge (#2514) |
| P6 | **Each stage leaves a durable object** whose name says which stage it passed | "Staging-verified" is read from run lists and from artifacts that expire; `python -m tools.harness status` cannot name the production candidate |
| P7 | **One source for each fact.** infra2 rejects nothing that the SDK `doctor` accepts | The SDK takes a manifest that the schema gate of infra2 rejects; the slot-to-cell map exists in the SDK and twice in infra2 |
| P8 | **A wrong configuration fails at once, through one mechanism.** The SDK gives the self-check, an App extends it by inheritance, and the same declaration runs in PR CI, in the pre cell and at container start | `stages.yaml` declares `env` for `staging.pre` and no code runs it; the self-check is written again in infra2, in the Canary and in each App |

Thresholds of P5 and the work for each gap: #2517 and its children.

#### Ownership: definition, orchestration, environment

| Concern | Owner | One source |
|---|---|---|
| Definition: stages, cells, check lists, budgets, the runner of a cell, the validation of a manifest | infra2-sdk | `stages.yaml` and `infra2_sdk.delivery`. **current:** infra2 keeps a second slot-to-cell map (`common/deploy/stage_hooks.py`, `common/deploy/app_contract.py`) and a copy of the cell runner (`common/core/_sdk_wire.py`) |
| Orchestration: order, waves, parallelism, retries, skip, isolation | infra2 | **target:** one policy module. **current:** `common/deploy/reconcile_iac_inputs.py` and `reconcile-iac-inputs.yml`, with App names in both |
| Environment: hosts, domains, secret scope, data policy | infra2 | [core.environments.md](./core.environments.md) and `common/deploy/env_config.py`. **target:** one table and one normalizer of environment names |

Roles: Standing decisions D1 (Workspace tier). An App declares its checks as `infra2_sdk.delivery.CheckRow` rows of its `infra2_sdk.delivery.RuntimeHooksManifest`, and runs its own cells with `python -m infra2_sdk.delivery run <cell>`. infra2 runs the cells after a deploy: `common.deploy.stage_hooks.run_cell` with `common.deploy.stage_hooks.STAGE_HOOK_PLANS`.

#### Data of each stage

| Stage | Data | Rule |
|---|---|---|
| `github_ci.merge_authority` | Fixtures | It needs no infra2 environment |
| `preview.runtime` | Empty stores of a throwaway slot | **target:** a fixed seed only if a measured failure class needs it |
| `staging.release_validation` | **target:** the minimal closed loop of one live-testing account | "Real" means made through real paths (registration, upload, parsing, providers); the content is synthetic. Only this account moves between environments, through the public interface of the App and with no write to production. The sync proves registration (it creates the account by the real path) and isolation (a decoy account reads none of the imported objects). Staging is not a copy of production |
| `prod.release_integrity` | Real data | Read-only checks |

#### Release objects

| Object | Meaning |
|---|---|
| Commit SHA and image digest | What runs |
| App release tag | An App commit that passed `preview.runtime`. **current:** the tag does not require the commit's own passing record |
| infra2 release tag `vX.Y.Z` | A Staging candidate: one attempt. A train that stops at `origin_reachable` ran no deploy: the run is re-run, the tag is kept |
| Marker `staging/vX.Y.Z` (**target**) | The release passed Staging: every unit of its `post` is green |
| Marker `production/vX.Y.Z` | The release that production must run (`common/deploy/release_markers.py`) |

A production promotion takes a verified tag as it is: it does not rebuild it and does not promote a part of a red tag.

#### Flows, board, health route

- Flows: Code to PR and Tiered deploy move a change. Alert and watch (on a red state) and Periodic report (on the clock) watch the environments: [ops.observability.md](./ops.observability.md). Find the cause turns an alert or an issue into a fix: `python -m tools.diagnose --help` and Standing decisions D2. These three flows read records and telemetry. They never deploy.
- Delivery ledger: the branch `delivery-ledger` holds one file for each run attempt of the stages after a merge (`common.delivery.ledger`; the job `sync-inputs` of `reconcile-iac-inputs.yml` adds the new attempts). Its readers make no API call for a run: `python -m tools.harness board --help` (six numbers for each stage, unit and check), the daily card and the Delivery section of the digest. The ledger reports. No gate reads it.
- Delivery board: `common.observability.delivery_board` defines each metric, its goal and its rolling window (`LAST_TRAINS`, `WINDOW_DAYS`), and `tools/delivery_board.py` computes the infra2 board and sends the daily card (`watchdog.yml`). The board reports. It gates nothing.
- Health route. The App health route is `/api/health` (`APP_HEALTH_PATH` in `common/core/constants.py`; `infra2_sdk.service.init_service` mounts it with `include_api_health=True`). current: a Preview polls the `readiness_probes` of its `PreviewServiceConfig` (`common/deploy/env_config.py`), and an App rollout polls the route of `verify_public_health` (`common/deploy/steps/app_rollout.py`). target: each deploy polls the health route of `infra2_sdk.service` (Standing decisions D1).

### 2.1 GitHub Actions runtime 基线

- Minimum major of each official action: `MINIMUM_OFFICIAL_ACTION_MAJORS` in `common/tests/test_workflow_reference_contract.py`. Read the release notes of a new major before you raise a value there.
- Run each `uv sync` and `uv pip install` line of a workflow, and each `pip install` line of a step that reads `tools/sdk_requirement.py`, through `scripts/ci_retry.sh`. Exception: the job `host-hygiene-schedule` of `ops-checks.yml` is a production path (`AGENTS.md` merge gate rule 6), so its install line makes one attempt.
- Test policy: Standing decisions D7 (Workspace tier).

## 3. 发布机制 (Release model) — infra2 是独立产物

- A release tag `vX.Y.Z` is a Staging candidate. The newest `production/<tag>` marker names the release that production must run (`common/deploy/release_markers.py`). The `operation` job writes the marker after the deploy, `smoke` and `prod_gate` pass. `main` ahead of the newest release tag is unreleased work, not drift.
- Cadence: Standing decisions D3 (Workspace tier). The `sync-inputs` job of `reconcile-iac-inputs.yml` runs `tools/release_tag.py --push` on its schedule; the tool cuts the next patch tag on `origin/main` only at a D3 Staging trigger (`decide` in `common/deploy/release_tag.py`). Preview (`preview.runtime`): `preview-train.yml` checks one picked App `main` commit at a time (#2321; section 2.0, row `preview.runtime`). **current:** `read_preview_ancestor_record` (`common/deploy/stage_record_reader.py`) judges an App release pin by the record of its own commit only: a green record passes it, a red record refuses it, and no record is "no record that counts"; the record of a descendant says nothing about it. The reader lists only the newest artifacts, so an own record outside that list is read by name. `candidates` takes the newest release commit that no check attempted (a record or a start marker, read by name), also when a newer commit has a record; an older release, or one outside the window of 30 commits and 30 tags, gets its check by a dispatch of `deploy.yml` with `check`. The newest record of a commit counts, so a manual rerun (or `--force`) replaces a failed record without deleting artifacts by hand. **target:** section 2.0, row `preview.runtime`. `common/deploy/preview_train.py` defines the selection and record check. `prod_gatekeeper` of `python -m tools.harness status` checks the D3 production triggers in `_compute_train_gate` (`common/core/harness/status.py`).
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
