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

- Lifecycle of a change (merge, Staging tag, production promotion): Workspace tier, section on the infra2 release train.
- Staging and production deploy only release tags on the `main` of their repository, never a branch or a SHA: `validate_iac_ref_form` (`common/deploy/contract.py`), `assert_after_on_main` (`common/deploy/git_refs.py`), `assert_iac_ref_on_main` and `assert_app_version_ref_on_main` (`common/deploy/preflight.py`).
- A production promotion needs the green Staging post record of the same tag (`require_upstream_post` in `common/deploy/promotion_guard.py`). It promotes that tag and does not rebuild it.
- The owner sets the `production` environment. `common/gate/production_lock.py` reads its required reviewer, admin bypass and deployment branches. `prevent_self_review` stays off, so the owner can dispatch and approve the same run. The lock does not read this setting.
- Do not change a production service configuration by hand: the release train deploys it. Do not push `gh-pages` by hand: `.github/workflows/docs.yml` publishes it.

### 2.0 Delivery model: five flows, five stages, three phases

- Stages, phases and cells: `infra2_sdk.delivery.CELL_POLICIES` (owner, check list, trigger, budget, scale, `enforcement` and `stop_on_fail` of each cell) and `infra2_sdk.delivery.STAGE_METADATA` (the 5 delivery stage ids — `local`, `ci`, `preview`, `staging`, `prod` — plus the `scheduled_audit` periodic-report flow in `stages.yaml`). Both read `src/infra2_sdk/data/stages.yaml` of infra2-sdk. Name a cell, for example `ci.pre` or `staging.post`. Do not copy its budget.
- Roles: Standing decisions D1 (Workspace tier). An App declares its checks as `infra2_sdk.delivery.CheckRow` rows of its `infra2_sdk.delivery.RuntimeHooksManifest`, and runs its own cells with `python -m infra2_sdk.delivery run <cell>`. infra2 runs the cells after a deploy: `common.deploy.stage_hooks.run_cell` with `common.deploy.stage_hooks.STAGE_HOOK_PLANS`.
- Phases: pre checks before the change touches the environment and changes no state. Operation makes the change. Post checks the result. Each phase writes one record (`common.deploy.stage_record.StageRecord`; unit kinds: `KINDS` in `common/observability/delivery_section.py`). A missing, expired or unreadable record is not a pass. On a Production promotion (`promote_prod=true`), `reconcile-iac-inputs.yml` skips the separate `post` job and runs `smoke`, `prod_gate`, `post (prod)` stage-record upload, and the `production/<tag>` marker inside the owner-approved `operation` job (`phase=post` is valid for Staging replays only).
- Flows: Code to PR and Tiered deploy move a change. Alert and watch (on a red state) and Periodic report (on the clock) watch the environments: [ops.observability.md](./ops.observability.md). Find the cause turns an alert or an issue into a fix: `python -m tools.diagnose --help` and Standing decisions D2. These three flows read records and telemetry. They never deploy.
- Delivery board: `infra2_sdk.delivery.BOARD_METRICS` (`board.yaml` of infra2-sdk) defines each number, its goal and its window. `tools/delivery_board.py` computes the infra2 board (`common/observability/delivery_board.py`) and sends the daily card (`watchdog.yml`). The board reports. It gates nothing.
- Health route. The App health route is `/api/health` (`APP_HEALTH_PATH` in `common/core/constants.py`; `infra2_sdk.service.init_service` mounts it with `include_api_health=True`). current: a Preview polls the `readiness_probes` of its `PreviewServiceConfig` (`common/deploy/env_config.py`), and an App rollout polls the route of `verify_public_health` (`common/deploy/steps/app_rollout.py`). target: each deploy polls the health route of `infra2_sdk.service` (Standing decisions D1).

### 2.1 GitHub Actions runtime 基线

- Minimum major of each official action: `MINIMUM_OFFICIAL_ACTION_MAJORS` in `common/tests/test_workflow_reference_contract.py`. Read the release notes of a new major before you raise a value there.
- Run each `uv sync` and `uv pip install` line of a workflow, and each `pip install` line of a step that reads `tools/sdk_requirement.py`, through `scripts/ci_retry.sh`. Exception: the jobs `host-hygiene-schedule` and `facet-reconcile` of `ops-checks.yml` are production paths (`AGENTS.md` merge gate rule 6), so their install lines make one attempt.
- Coverage: Coveralls upload runs on a push to `main` only and blocks no PR. Test policy: Standing decisions D7 (Workspace tier).

## 3. 发布机制 (Release model) — infra2 是独立产物

- A release tag `vX.Y.Z` is a Staging candidate. The newest `production/<tag>` marker names the release that production must run (`common/deploy/release_markers.py`). The `operation` job writes the marker after the deploy, `smoke` and `prod_gate` pass. `main` ahead of the newest release tag is unreleased work, not drift.
- Cadence: Standing decisions D3 (Workspace tier). The `sync-inputs` job of `reconcile-iac-inputs.yml` runs `tools/release_tag.py --push` on its schedule; the tool cuts the next patch tag on `origin/main` only at a D3 Staging trigger (`decide` in `common/deploy/release_tag.py`). Stage 3 Preview: `preview-train.yml` checks the newest App `main` commit after merge, one check at a time (#2321), and heals forward — an App `main` commit satisfies Stage 3 once its own Preview or a descendant `main` commit's Preview passes, and a manual rerun (or `--force`) overwrites a prior failed record without deleting artifacts by hand; `common/deploy/preview_train.py` defines the selection and record check. `prod_gatekeeper` of `python -m tools.harness status` checks the D3 production triggers in `_compute_train_gate` (`common/core/harness/status.py`).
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
