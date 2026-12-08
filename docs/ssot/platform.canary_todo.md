# Canary Todo SSOT

> **SSOT Key**: `platform.canary_todo`
> **Definition**: Canary Todo (`platform/30.todo`) is a standard application deployed at `todo.zitian.party` whose source code lives in `infra2-sdk` (`canary/todo/`). It proves that the platform's real runtime paths work: authenticated writes to Redis, a Postgres login of the app role with a session temporary-table write/read/delete roundtrip, an S3 write, and telemetry export. The probe runner reads its status document, so a broken path pages or reports.
> **Scope**: Canary Todo is the one Canary of infra2 (#1477): no other CI job, schedule or deploy step deploys an App to prove infra2. Today it is one platform service, `platform/todo`, with one slot for each SDK line. Target (#2239): one Canary App for each supported SDK line, on the App path (§1A).

---

## 1. Source of Truth

> **Split (infra2-sdk#247, infra2#1823 Step 0).** The app code lives in infra2-sdk `canary/todo/`. infra2 keeps the deploy declaration (`platform/30.todo/*`), the probes and the staging gate. A new SDK version reaches the Canary by a change of the image pin in `platform/30.todo/compose.yaml`. Each Canary check of the train names the SDK version of its line (§1B), and `tools/canary_verify.py` checks that the running container reports the same SDK.

| Feature | Location | Role |
|---|---|---|
| Slot manifest | `platform/30.todo/slots.yaml` | Active SDK minor-series Canary slots (`v4-15` primary, `v4-14` secondary; the file holds the version and the image digest of each), primary flag, isolated DB/role/prefix metadata |
| Service code, probes and UI | infra2-sdk `canary/todo/app.py`, `canary/todo/ui.py`, `worker.py`, `canary_schema.py` | Probes, status document, startup `validate_startup_environment`, background worker (`worker_run`), schema enum (`canary_todo_capability`), custom OTel metrics, telemetry bootstrap, HTML UI. Their tests are in infra2-sdk `canary/todo/tests/` (infra2-sdk#247). |
| Container topology | `platform/30.todo/compose.yaml` | `x-infra2` source (#1822 Slice 2): one `128m` `vault-agent` sidecar shared across `256m` slot containers (`todo-v4-14`, `todo-v4-15`) with `x-vault`, `x-routes` (`todo-<slot>.zitian.party` plus primary `todo.zitian.party`), and all four `x-capabilities` (`s3`, `otel`, `openpanel`, `browser_otel`). `preview.compose.yaml` validates single-slot throwaway previews and passes `${OPENPANEL_*}` directly from `preview_slot`'s `openpanel_env()` because preview compose does not use `x-infra2` compilation. |
| Image | `ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z@sha256:...` | infra2-sdk `release.yml` builds it from `canary/todo` at tag `vX.Y.Z`. `common/deploy/canary_pin.py` (`load_canary_slots`, `can_retire_canary_slot`, `retire_canary_slot`, `retire_unused_canary_slots`) is the single reader/writer of `slots.yaml` and `compose.yaml` pins. |
| Deployer and facets | `platform/30.todo/deploy.py` | `TodoDeployer`: probe, signal, secrets, telemetry identity, and per-slot Postgres roles/databases |
| Secret & env contract | `platform/30.todo/env.manifest.json` | Hand-written in infra2. `common/security/secrets_render.py` renders the Vault Agent template from it at deploy time and generates the committed `vault-policy.hcl`. The app does not read this file: at start it checks its environment with `assert_env` on the manifest of `CanarySettings` (infra2-sdk `canary/todo/canary_settings.py`) |
| Runtime verification hooks | `platform/30.todo/runtime-hooks.manifest.json` | schema v3 runtime verification hooks (5 checks: `smoke`, `preview_gate`, `staging_gate`, `prod_gate`, `scheduled_audit`), executed by `tools/reconcile_iac_inputs.py` |
| Observability alerts | `platform/30.todo/alert_rules.json` | SigNoz v5 PromQL alert rule (`CanaryTodoTelemetryAbsent`), discovered by `common/observability_dashboards.py` |
| Observability dashboard | `platform/30.todo/dashboard.json` | SigNoz v5 dashboard definition discovered by `common/observability_dashboards.py` |
| Reality verification & promotion gate | `tools/canary_verify.py`, `common/deploy/promotion_guard.py`, `.github/workflows/ops-checks.yml` | `reconcile-iac-inputs.yml` `operation` runs `canary_verify` with platform dependencies on each Canary line when it deploys `platform/todo` (§1B). On Staging this check makes the real LLM calls of the line of the SSO host; the other lines get the checks without the LLM, because the LLM check needs the login route. On Production it makes none (#2181). `ops-checks.yml` `scheduled-app-audit` runs daily `canary_verify --env staging --require-platform-deps --deep --all-slots`, and each red part of each slot is one finding: `guard:canary-verify-staging:<slot>:<pillar>`, `:<slot>:monitoring:<dependency>` for a red dependency, or `:<slot>:remote:<section>` when the remote script stopped in a section; production promotion fails closed unless the `staging_gate` of each Canary line is green for the Canary release, and an App pin fails closed unless the proof rule of §1B passes |
| Tests | `common/tests/test_todo_service.py`, `common/tests/test_todo_canary_depth.py`, `common/tests/test_app_ssot_centralization.py`, `common/tests/test_platform_otel_adoption.py` | Behaviour, deep probe contracts, SSOT centralization, routing, deployer contracts, and the telemetry links of every `init_service` caller |

## 1A. Target: one Canary App for each SDK line (#2239)

**Status (2026-12-03): target, not built.** Sections 1 and 2 to 5B describe `platform/todo`, which runs today. #2239 lists the slices. The earlier decision "the Canary stays `platform/todo`" is withdrawn.

**Model.**

- Each supported SDK minor line `X.Y` has one Canary App, `todo_vX_Y`: today `todo_v4_14` and `todo_v4_15`. A Canary App is a normal App. It has one row in the App table (`core.environments` §4.8) and uses the deploy path, the gates and the stage records of `finance_report` and `truealpha`.
- Its App row: repository `infra2-sdk`, path `canary/todo`, stores `postgres: shared` and `redis: shared`, image `infra2-canary-todo`, release line `vX.Y`. The App deploys the newest SDK release tag of its line.
- `instance_names()` gives each name. Example for `todo_v4_15`: host `todo-v4-15.zitian.party` (staging `todo-v4-15-staging.zitian.party`), database and role `todo_v4_15` and `todo_v4_15_app`, Vault path `todo_v4_15/<env>/app`, check name `todo_v4_15/app:staging_gate`.
- infra2 reads the hooks and environment manifests from infra2-sdk `canary/todo/` at the release tag, the same as for each App. infra2 keeps no hand copy. The manifest `service` is `todo/app`. The Canary and its gate rows read the service key from `INFRA_SERVICE_ID`, which infra2 puts in the container and the hook environment (`core.environments` §4.8.2).
- infra2 keeps one compose file for the Canary Apps, and `instance_names()` fills each name in it. #1822 compiles it from the App manifest later.

**What a green deploy proves.** The SDK gates `staging_gate` and `prod_gate` (`canary/todo/gate.py`, rows of `canary/todo/runtime-hooks.manifest.json`) check that the served `version` equals the release tag and that `sdk_version` equals the SDK version of that tag. They also check the status document (§2). A Canary App deploy with each gate green proves that SDK release `vX.Y.Z` works on the infra of that environment.

**Proof rule for an App SDK pin.** It replaces the 30-day history scan. An App may pin SDK `X.Y.Z` when both conditions are true:

1. The Canary App `todo_vX_Y` serves a release `>= vX.Y.Z` on Staging.
2. The newest Staging stage record of that Canary App that decides the pin has each gate green (§1B gives the records that decide a pin).

The rule reads the Staging records newest first. A patch release of a line holds the fixes of the older patches of that line, so a proof of one patch proves each older patch of the line. The newest proof of the line decides. A red check that is newer than that proof, at the proved patch or an older one, refuses each pin of the line. The Canary App does not wait for a proof: its own gates are the proof.

**Platform safety net.** The Canary Apps are the safety net of the platform. Their 60-second status probe writes to Postgres, Redis and S3 and exports telemetry on each supported line. A release tag that changes the platform (today the `depends_on` of `platform/todo` in `deploy-dependencies.yaml`: `platform/**`, `common/deploy/**`, `common/security/**`, `common/observability/**`, `uv.lock`) deploys each Canary App on Staging again. A red Canary App gate stops the Staging train. So a platform change gets the same proof on each supported SDK line.

**SDK maintenance lines.** The SDK keeps one branch `release/X.Y` for each supported older line (infra2-sdk#350). A security fix merges to `main` first. A cherry-pick to `release/X.Y` gets tag `vX.Y.Z+1`. The Canary App of that line deploys the new patch, and its gates prove it.

**Supported lines.** A line is supported while it is the newest line or an App pins it. When neither is true, the line is retired: its Canary App row and its instances are deleted.

**No parallel run.** The App `todo_v4_15` gets the names that the slot `v4-15` of `platform/todo` holds today: host `todo-v4-15` (`platform/30.todo/compose.yaml`), database `todo_v4_15` and role `todo_v4_15_app` (`platform/30.todo/slots.yaml`). Two owners of one host or of one role are not permitted: two routers would match one host, and two Vault paths would set the password of one role. So a line moves in one change: the change deletes the slot and adds the App row. Rule 3 of `core.environments` §4.8.1 refuses the row while the slot owns the database. In that Staging train, `platform/todo` deploys before the Canary App: `build_deploy_commands` puts the platform batch before the Apps, and `run_deploy_commands` stops at the first failed group (`common/deploy/reconcile_iac_inputs.py`).

**Order** (slices of #2239):

1. This SSOT text, and `core.environments` §4.8.
2. infra2-sdk#350: maintenance branches. The next SDK 4.15.x patch carries the Canary App files on `main`; the Canary and its gate rows read the service key from `INFRA_SERVICE_ID` (not `CANARY_SERVICE_ID`, not `--service platform/todo`), and its manifest `service` is `todo/app`.
3. #2245: one App row and `instance_names()` give each name of an instance. infra2 puts `INFRA_SERVICE_ID` in the hook environment and in each container whose code reads it.
4. **Built (§1B).** One reader, `canary_lines()`, gives for each supported line the service key, the hosts and the check names of its Canary. The proof rule, `canary_verify`, `public_edge`, `public_ingress`, the production promotion check and the smoke prover read it. Today it returns the slots of `platform/todo`. This slice deleted `verified_sdk_versions`, the `sdk:` unit (`canary_sdk_unit`), the check names fixed to `platform/todo`, the revocation across lines and each reader of the primary slot except `TodoDeployer` (slice 5 deletes it).
5. The App path makes the `shared` stores of a row (database, role and its password in Vault, Redis key prefix, bucket and its credentials); the role and database code of `TodoDeployer` moves there. Then line 4.15 moves: one change deletes the slot `v4-15` and the alias `todo.zitian.party`, and adds the row `todo_v4_15`. The App keeps the database `todo_v4_15` and the role `todo_v4_15_app`. Its deploy sets a new password of the role in `todo_v4_15/<env>/app`. `canary_lines()` returns the App for line 4.15.
6. Line 4.14 does not move. It stays the slot `v4-14` at SDK 4.14.4, with no release 4.14.5, while an App pins 4.14.x. The slot proves the line with the per-line checks of §1B.
7. When no App release pins 4.14.x: delete `platform/30.todo`, `slots.yaml`, `common/deploy/canary_pin.py`, `probe_health.py`, the slot code of `sync_sdk_pins`, the database `todo_4_14`, the role `todo_4_14_app` and the Vault path `platform/<env>/todo`. No date is set.

**Production scope.** Slices 5 and 7 change production when a release tag that holds them is promoted. The owner approves each such release tag, as the Root section `Production reservation` states. Before that promotion, production keeps the slots of `platform/todo`, on its own Postgres and Vault paths.

## 1B. Today: each slot is one Canary line (#2239 slice 4)

`common/deploy/canary_lines.py` is the one reader of the Canary lines. `canary_lines()` returns one `CanaryLine` for each slot of `slots.yaml`, newest line first. Two slots of one line `X.Y` are an error.

| Name | Rule | Example (line 4.14) |
|---|---|---|
| Line host | `todo-<slot>.zitian.party`, Staging `todo-<slot>-staging.zitian.party` | `todo-v4-14-staging.zitian.party` |
| SSO host | Only the primary slot has one: the alias `todo.zitian.party`, Staging `todo-staging.zitian.party`. A line host answers 404 to the SSO route (measured 2026-12-07). | none |
| Check name | `<service>:<hook>#<sdk version>` for `smoke`, `staging_gate`, `prod_gate`, `canary_verify` | `platform/todo:staging_gate#4.14.4` |
| Probe signal | `todo-canary-status` for the primary slot, else `todo-<slot>-canary-status` | `todo-v4-14-canary-status` |

**Train.** The train reads the lines of the release that it deploys (`deployed_canary_lines`), not the lines of its checkout: a production run checks out `main` and deploys an older tag. `operation` reads them before the first deploy unit of each run that applies a deploy (check `canary_lines`), so a release with no readable slot manifest deploys nothing. A process reads the lines of its release one time. A train that deploys `platform/todo` runs the hooks of each line on the line host. Each hook row gets `CANARY_LINE_VERSION`, and `staging_gate` and `prod_gate` require `sdk_version` equal to it (`probe_health.py` reads it). `operation` runs `canary_verify` on each line, also after a red line; on Staging only the line of the SSO host makes the LLM call. `public_edge` probes each line host. `public_ingress` probes the SSO host. Each hook row and each Canary container gets `INFRA_SERVICE_ID` (`core.environments` §4.8.2).

**Proof rule of an App SDK pin `X.Y.Z`.** The Staging records of the release tags are read newest first, by artifact name: the `post` record, else the `operation` record. The newest proof of the line decides the pin, and the scan of the line ends there:

1. A red check of the line at version `V` refuses each pin `>= V` at once. A pin older than `V` reads the next record.
2. All checks of the line green with a `staging_gate` at version `P` are the proof of `P`. A newer record with a red check of the line at a version `<= P` makes the proof false: each pin of the line is refused. With no such record, the pin passes when `P >= X.Y.Z`, else it is refused. Thus a red Canary release of a newer patch does not stop an App that pins a patch that the newest proof covers.
3. All checks green with no `staging_gate` (an `operation` record, or a `hash_skip` of the Canary) do not decide: the scan reads the next tag.

A pin of a line that no Canary serves is refused with no read. A red check of one line does not change the proof of another line. An unread record stops the scan with an error. A record written before this slice names no line: its `sdk:` unit names the line of its unlined Canary checks. Slice 5 deletes that reading.

**Proof window.** The scan reads at most `MAX_PROOF_TAGS` release tags (`common/deploy/stage_record_reader.py`). A line with no proof in that window is refused. A record holds a `staging_gate` of a line only when its tag deploys `platform/todo` and the deploy is not hash-skipped. Thus a line has no proof when no tag of the window deployed its Canary (#2265). The smoke prover writes `smoke` of each line on a tag that deploys a service with no hooks: a red one is a red check of the line (points 1 and 2), and a green one is no proof.

**Production promotion.** `required_staging_gates` reads the lines at the Canary release tag and requires `<service>:staging_gate#<version>` of each line. A `hash_skip` of `platform/todo` at that release passes each line. A Staging record written before this change has no line check: its unlined `platform/todo:staging_gate` passes each line, as the old rule did. `check_prod_canary_health` probes the lines of the release that production serves.

## 2. What Each Check Proves

This service separates high-frequency internal infrastructure probes from low-frequency metered external capabilities:

1. **60-second internal probes (`GET /api/canary/status`)**: runs six internal checks in parallel (`postgres`, `redis`, `s3` gating; `signoz`, `openpanel`, `authentik` informational). Never place live metered LLM calls inside this 60-second loop (`1,440` ticks/day).
2. **Metered external capability (`POST /api/todos/summary`)**: summarizes recent `todos` items through **one** unified `pydantic-ai` `Agent` (`run` and `run_stream`) built by `create_llm_agent(..., call_site="todo.summary")` from `infra2_sdk.llm`. Missing `LLM_API_KEY` returns HTTP 200 with `status: "unconfigured"` when `stream=false`, and HTTP 503 with `error: "LLM stream unavailable"` when `stream=true`. `tools/canary_verify.py` makes the real calls over the internal Docker network: in each Staging deploy of `platform/todo` and in the daily audit, for the line of the SSO host only.

`GET /api/canary/status` runs six checks in parallel. Each check has an 8 s deadline. A check that does not finish in time reports `fail`.

Each check reports one of three states:

| State | Meaning |
|-------|---------|
| `pass` | The path works. |
| `fail` | The path is broken. |
| `unconfigured` | A credential the check needs is missing. The check is red, but nothing is known to be broken. |

**Gating checks** (the canary's own write paths) decide `ok` and the HTTP status:

| Check | Passes when | `fail` when | `unconfigured` when |
|-------|-------------|-------------|---------------------|
| `redis` | `AUTH`, `PING`, `SETEX`, `GET` (same random value), `DEL` all succeed | `-NOAUTH`, `-WRONGPASS`, any other error reply, a different value on `GET` | `REDIS_URL` missing or lacks password |
| `postgres` | Login with `DATABASE_URL` (slot role, e.g. `todo_4_14_app`), `SET LOCAL transaction_read_only = off` first, `SELECT 1`, a session temporary table `canary_todo_probe` roundtrip, and `todos` table + `canary_todo_capability` enum verification (`check_schema` / `inspect_pg_enums`) all succeed | Any server `E` (ErrorResponse), failed login, missing schema/enum, or roundtrip mismatch | `DATABASE_URL` is not set |
| `s3` | `PUT`, `GET` (same body), `presign_get` + `redact_presigned_url` verification, and `DELETE` of `<S3_KEY_PREFIX><random>` (default `canary/`) in bucket `platform-canary` succeed | A denied or failed request, missing presigned URL signature, raw credential leak, or different body | No bucket, access key or secret key |

**Informational checks** (`signoz`, `openpanel`, `authentik`) test HTTP liveness (2xx or 3xx). They appear in `checks`, but they never change `ok` or the HTTP status. Each has its own probe and severity, so an outage must not page a second time as `todo-canary-status`. Custom OpenTelemetry metrics (`canary.probe.duration_ms` histogram and `canary.probe.outcomes` counter) record every probe execution. The 60-second probe never sends OpenPanel events (`openpanel-roundtrip` in `platform/12.alerting` owns continuous OpenPanel write+query monitoring); instead, `tools/canary_verify.py` Pillar 8 (`openpanel`) verifies HTML injection (`window.op('setGlobalProperties', ...)`, `op1.js`, and client ID) on all `4.15.7+` slots, runs an on-demand `POST /api/todos` + cleanup on Staging verifying `canary_todo_created` lands in `platform-openpanel-ch` with `service` and `deployment_environment`, and performs a read-only `infra_observability_roundtrip_canary` ClickHouse freshness check on Production.

The document returns HTTP 200 only when every gating check passes. It returns HTTP 503 when a gating check is `fail` or `unconfigured`. The body starts with the verdict, because the probe runner keeps only the first 128 bytes as its observed text:

```json
{"ok": false, "unconfigured": ["s3"], "failed": [], "service": "platform/todo", ...
```

`failed` lists gating checks in state `fail`. `unconfigured` lists gating checks in state `unconfigured`. A missing credential never appears in `failed`.

**One run at a time.** Each run does real writes and opens a Postgres connection, and the role allows 20. The service runs one set of checks at a time. Other requests wait and get that result for up to 30 s. The 30 s limit is shorter than the 60 s probe interval, so every probe round sees a fresh run. `age_seconds` states how old the result is.

## 3. Surfaces and Consumers

| Surface | Who can reach it | Used by |
|---------|------------------|---------|
| `GET /api/health` | Public (Traefik router priority 100, exact path); container healthcheck probes `/readyz` (`v4-14`) or `/health` (`v4-15+`) | `staging_gate`, `prod_gate`, the `public_ingress` check after each deploy (the `public_edge` check of `pre` reads `/cdn-cgi/trace` of the same domain, which Cloudflare answers itself) (with the SSO answer of `POST /api/todos/summary`), and public health checks |
| `GET /api/canary/status` | The Docker network, and SSO users through the protected router | Probe runner (`todo-canary-status` for primary slot, `todo-<slot>-canary-status` for secondary slots), the dashboard |
| `POST /api/todos/summary` | SSO users and internal Docker callers (`docker exec` via `tools/canary_verify.py`) | Manual UI trigger and low-frequency LLM verification |
| `GET /` and the rest | SSO users only (Authentik ForwardAuth, priority 10) | People |

`/api/canary/status` is not public. It shows internal host names and raw errors, and it runs real probes.

**Probe consumer.** `TodoDeployer.probes` declares `todo-canary-status` for the primary slot (`v4-15`) and `todo-<slot>-canary-status` for any secondary slot (e.g. `v4-14`) (HTTP 200, severity `error` = P1, timeout 15 s). The probe runner polls them every 60 s. Three red rounds raise an alert. A staging runner sends a report instead of a page. A signal entry for each environment derives from `TodoDeployer.signals`.

**Severity.** The probe shipped at `warning` (P2) because it was new and stayed red while an operator step was open (an `unconfigured` check). It is now `error` (P1). The raise needed two conditions: every gating check passes in both environments, and the production canary has answered HTTP 200 for a full day. Evidence, recorded on #991:

- Staging fault drill on 2026-10-06. The staging canary S3 user was disabled, and the probe fired on the third red round. The alert reached the Feishu report chat as `[报告] InfraServiceProbeFailed · staging`, and the pager chat stayed silent. The alert resolved after the user was enabled again.
- Production: the availability ledger shows `production:todo-canary-status` green for at least 1,440 consecutive rounds with no failure.

A change to the severity changes `ProbeFacet.severity` and the two frozen fixtures in the same PR.

**Monitoring pillar (#1223, #1720).** `tools.canary_verify` reads the last UTC day of the availability ledger for `<env>:todo-canary-status` and the active container's `State.StartedAt`. A deploy restarts the service, and the ledger counts that failed run until the day ends. The pillar judges failures by age and container startup boundary, with the window of the trace and log checks (`--max-age-seconds`, default `DEFAULT_WINDOW_SECONDS`):

- No failed run: the pillar passes when the signal has an ok run.
- Failed runs: the pillar passes when `lastFailAt` is older than the window and `lastOkAt` is inside it, or when `lastFailAt` is at or before `State.StartedAt + 15s` and a newer `lastOkAt` (`lastOkAt > lastFailAt`) is inside the window.
- `lastFailAt` or `lastOkAt` missing or malformed (a ledger written before #1223): the pillar fails. The ledger does not say how old the failures are.
- The public health check and the internal canary status keep their veto. Old or restart failures never hide a service that fails after startup.

A deploy restart therefore clears as soon as subsequent healthy probe ticks land, while post-startup failures keep the pillar red for one window. The ledger fields are in `common/observability/local_ledger.py`. The first UTC day after the writer change keeps a failure that the old writer counted: that day has no `lastFailAt`.

## 3A. Runtime Hooks & Mount Fingerprints

- **Startup environment validation**: `validate_startup_environment()` in infra2-sdk `canary/todo/app.py` calls `assert_env(EnvironmentManifest.from_model(CanarySettings, source="canary/todo"), environ=environ)` during `main()` startup so missing required variables fail closed before Uvicorn binds.
- **Template fingerprint** (#1822 Slice 2): `platform/30.todo/compose.yaml` is an `x-infra2` source. The compiled `vault-agent` sidecar holds the config and the template inline (`VAULT_AGENT_HCL`, `VAULT_SECRETS_TEMPLATE`) and labels them `infra2.vault.config.sha256` and `infra2.vault.template.sha256`. `CONFIGURATION_SHA256` hashes the compiled text, so a template change recreates the sidecar. Git holds no `secrets.ctmpl` or `vault-agent.hcl` for this stack: the deploy renders the template from `env.manifest.json` and compiles both into the sidecar. `vault-policy.hcl` stays committed. A rollback redeploys an older release tag with its own files.
- **Runtime verification hooks**: `platform/30.todo/runtime-hooks.manifest.json` declares the schema v3 verification contract: 5 checks, each in the cells of its train slot (`smoke` in the three `*.operation` cells; `preview_gate` in `preview.post`; `staging_gate` in `staging.post`; `prod_gate` in `prod.post`; `scheduled_audit` in `scheduled_audit`). `staging_gate` and `prod_gate` pass only when the `/api/health` body has `canary.ok` true, `git_sha` equal to the commit of `APP_VERSION_REF`, and `sdk_version` equal to `CANARY_LINE_VERSION`, a version that `APP_VERSION_REF` pins (§1B). A verdict older than 180 s fails the gate. `smoke` needs HTTP 200 and `ok: true`; it checks no version and no verdict age. The manifest is registered in `tools/reconcile_iac_inputs.py` (`LOCAL_SERVICE_HOOK_MANIFESTS`).
- **Dashboard & custom OTel metrics**: `platform/30.todo/dashboard.json` defines the SigNoz v5 dashboard discovered by `common/observability_dashboards.py`, charting `canary.probe.duration_ms` and `canary.probe.outcomes`, plus four LLM panels: `todo-llm-token-usage` (`gen_ai.client.token.usage.sum`), `todo-llm-operation-duration` (`gen_ai.client.operation.duration.bucket`), `todo-llm-cost-by-call-site` (`chat` span `operation.cost`) and `todo-llm-tokens-by-call-site` (`chat` span `gen_ai.usage.*_tokens`). `common/tests/test_observability_dashboards.py` pins the panel list.

## 4. Credentials

The vault-agent sidecar renders `/secrets/.env` from Vault. The app container sources it at start. Compose environment never carries these values.

| Variable | Source class | Origin | Operator action |
|----------|--------------|--------|-----------------|
| `REDIS_URL` | `runtime`, `composed_from` | Composed in Vault Agent template from `platform/<env>/redis` `password` and `platform-redis<suffix>` | None |
| `DATABASE_URL` | `runtime`, `store_key`, `composed_from` | Vault key `TODO_POSTGRES_PASSWORD` (its `store_key`) holds a password generated once; `TodoDeployer` sets it on the base `todo_app` role and each slot role (`todo_4_14_app`, `todo_v4_15_app`) at supply, and each slot container rewrites `DATABASE_URL` to its own slot role/database (`slots.yaml`). Only the URL enters the process | None |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | `human` | 1Password item `platform/<env>/todo`, copied to Vault on deploy | Create once per environment (below) |
| `LLM_API_KEY` | `human`, `empty_ok` | 1Password item `platform/<env>/todo`, copied to Vault on deploy | `uv run invoke env.set LLM_API_KEY=<KEY> --project=platform --env=<env> --service=todo --type=root_vars` |
| `LLM_PROVIDER`, `LLM_SMALL_MODEL` | `code`, `empty_ok` | `platform/30.todo/compose.yaml` and `preview.compose.yaml`: the 4.15 line of the SDK has no default, so each 4.15 service sets both. The 4.14 slot uses the SDK defaults | A deploy variable overrides the compose value |
| `LLM_BASE_URL` | `code`, `empty_ok` | The SDK default URL of the provider | Optional compose override |

The policy lets the canary read only `platform/<env>/todo` and `platform/<env>/redis`. It cannot read the Postgres or S3 root credentials.

**Postgres role and schema.** `TodoDeployer` provisions Postgres roles and schemas during `composing()`, `pre_compose()`, and `apply_secret_supply()` when `TODO_POSTGRES_PASSWORD` is generated or rotated (`_after_secret_supply`), so steady-state skipped syncs run zero SSH `psql` calls. It runs idempotent SQL as `postgres` over SSH. The SQL goes through stdin, so the password never appears in an argument list. The session first sets `log_min_error_statement = 'panic'`, `log_statement = 'none'` and `log_min_duration_statement = -1`. Without them, the server logs a failed `ALTER ROLE` with its password. The deployer also removes the password from any psql error it prints. Each active slot gets its isolated role and database declared in `slots.yaml` (e.g. `todo_4_14_app` -> `todo_4_14`, `todo_v4_15_app` -> `todo_v4_15`, plus base `todo_app`), each with `LOGIN`, no superuser, no create rights and `CONNECTION LIMIT 20`. The same SQL makes each slot role the owner of each table and enum type in the `public` schema of its database, so the migrations of the image can change them. The SQL writes no table and no type: the Canary image owns its schema. Before the app starts, the command of each slot runs `alembic -c /app/alembic.ini upgrade head` when the image has `/app/alembic.ini` (the 4.15 line). An image without that file (the 4.14 line) makes its `todos` table on its first database call. `canary_schema:METADATA` is the one definition of the table (`python -m infra2_sdk.delivery check-schema` on `v4.15+`, `infra2_sdk.storage check-schema` on `v4.10–v4.14`). The preview Postgres makes `todo_app` with `CREATE` on `public`, and the preview Canary runs the same step. The Postgres check logs in with this role: its temporary-table write needs the `TEMP` privilege on the database, which `PUBLIC` holds. A rotated Vault password takes effect on the same sync (`_after_secret_supply`) and on the next deploy.

**First deploy.** The secret supply restarts the vault-agent and the app container after a value changes. On the first deploy neither exists. `Deployer.apply_secret_supply` restarts only the consumers that exist, so the sync reaches the role creation. If the host cannot list its containers, the supply fails.

**One-time operator steps per environment** (staging first):

1. `DEPLOY_ENV=<env> uv run invoke vault.setup-approle --project=platform --service=todo` (needs `VAULT_ROOT_TOKEN`). It creates the AppRole and policy, and injects `VAULT_ROLE_ID` and `VAULT_SECRET_ID` into the Dokploy compose env.
2. On the VPS host, create the canary bucket and its scoped key: `DEPLOY_ENV=<env> uv run invoke s3.shared.create-app-bucket --bucket-name=platform-canary --access-key=<AK> --secret-key=<SK> --lifecycle-days=1`.
3. Store the same key: `uv run invoke env.set S3_ACCESS_KEY=<AK> --project=platform --env=<env> --service=todo --type=root_vars`, and the same for `S3_SECRET_KEY`.

Without step 3 the `s3` check reports `unconfigured`, with the names of the missing variables. The probe stays red (P1) and the deploy still succeeds.

**Rollout order.** On a release tag, `platform/alerting` (directory 12) deploys before `platform/todo` (directory 30). For a short time the new probe reads the previous canary, so a staging report in that window is expected. Follow this order:

1. Staging operator steps 1 to 3.
2. Push the tag. Staging deploys.
3. Open `/api/canary/status` through SSO in staging. Confirm every gating check is `pass` and the `todo-canary-status` signal is green.
4. Production operator steps 1 to 3.
5. Confirm the production canary answers HTTP 200 through SSO.
6. Promote production (owner).

## 5. Telemetry

`TodoDeployer` issues per-slot `OTEL_SERVICE_NAME_<SLOT>=platform-todo-<slot>` and `OTEL_RESOURCE_ATTRIBUTES` (`x-capabilities.otel` in `compose.yaml`). The compose adds `OTEL_EXPORTER_OTLP_ENDPOINT=http://platform-signoz-otel-collector:4318`.

`init_service` is the only OpenTelemetry bootstrap. It runs when `app.py` loads. The two slots run two SDK lines.

**`v4-15` (SDK 4.15.3 and later).** `init_service(fastapi_app, name=..., checks=..., manifest=...)` has no OpenTelemetry option. The standard `OTEL_*` variables configure the export. A missing or bad endpoint turns the export off and never stops the start; a bad endpoint logs a warning. The SDK mounts `/health` only; the app adds `/api/health` and `/api/canary/status`.

**`v4-14` (SDK 4.14.4).** `init_service(..., strict_otel=True, require_issued_identity=True)`. An endpoint is active when it is set and the SDK is not disabled. With an active endpoint, `init_service` starts traces, metrics and logs and sets the root logger to INFO. Otherwise the root level stays WARNING. The SDK stops the providers with the application lifespan. With `require_issued_identity=True`, the SDK takes the tier from the issued `deployment.environment.name`. It does not read `ENV`, `ENVIRONMENT` or `APP_ENV` for telemetry. With an active endpoint, the service refuses to start unless the deploy issued `OTEL_SERVICE_NAME`, `deployment.environment.name`, `infra.service.id`, `service.version` and `infra.iac.ref`. The error names every missing key and no value. An unknown `deployment.environment.name` stops the start, with or without an active endpoint. A malformed `OTEL_RESOURCE_ATTRIBUTES` also stops it. Each slot container exports its slot's pinned `SERVICE_VERSION` (with compose defaulting `INFRA_SERVICE_VERSION`). It does not read the retired `IMAGE_TAG` (#1823 N1). The SDK README lists the strict checks of the default mode. Identity mode skips the checks of the tier variables. Without an active endpoint, the SDK requires no identity key, so a run with no variable at all starts with export off. If the endpoint is missing, the SDK logs a WARNING for the issued tier `preview`, `staging` or `production`. For another tier it logs a DEBUG line. A disabled SDK logs one DEBUG line and no WARNING. `GIT_COMMIT_SHA` comes from `INFRA_IAC_REF`, the full infra2 SHA that the deploy issues. The page shows its first 7 characters.

`/health` (and `/readyz` on `v4-14`) call the canary status through `init_service`. A cold call waits for one run. A run ends at the 8 s check deadline, so `READINESS_TIMEOUT_SECONDS` is 10 s (8.006 s measured with every check hung, #1209).

Each run emits one `canary.run` span with one `canary.check.<name>` child span per check, and logs the outcome. SigNoz separates the environments by `deployment.environment.name`.

**Log lines (#1436).** A run where every check passes logs one INFO line, `canary run ok: 3 write paths passed`. A run with a failed or unconfigured gating check logs `canary run red: ...` at ERROR. A check that does not pass logs a WARNING, `canary check <name> is <status>: <reason>`. `app.py` sets the `httpx` and `httpcore` loggers to WARNING after `init_service`. Before this, `httpx` logged one INFO line for each successful probe request, so the root level INFO exported three such lines for each run. They were 75% of the exported log lines (24 h, SigNoz ClickHouse, 2026-11-05). A successful probe request now logs nothing. A WARNING or ERROR record of these libraries is still exported. `httpx` logs no WARNING for a refused connection or an HTTP 5xx response, so the service line `canary check <name> is fail: <reason>` is the log of a failed probe. `infra2-sdk` `canary/todo/tests/test_canary.py` loads the real app and proves these probe rules.

## 5A. Preview slot (#1647)

`platform/30.todo/preview.compose.yaml` runs the Canary in slot `preview/pr-<N>` with its own Redis, Postgres and S3 on a private network. The slot reads no Vault. `common.deploy.steps.preview_slot.render_throwaway_secrets` generates `REDIS_PASSWORD`, `POSTGRES_ADMIN_PASSWORD`, `TODO_POSTGRES_PASSWORD`, `S3_ACCESS_KEY` and `S3_SECRET_KEY` on each render. The values go to the slot's Dokploy env only, and `down` deletes them with the slot. Entry point: `python -m tools.deploy_v2 --service platform/todo --type preview/pr --version-ref <N>`. Only `/api/health` is routed in the slot, because the slot has no Authentik.

## 5B. SSO setup operator steps (#1807)

`todo.sso-setup` and `portal.sso-setup` run `authentik.shared.create-root-token`, `setup-admin-group` and `create-proxy-app` in order. A failed step exits non-zero and stops the run. `create-proxy-app` fails when a group policy binding or the embedded outpost update fails.

- `create-root-token` fails closed when the exported `ENV_SUFFIX` differs from the suffix of the environment name (`""` for production, `-<env>` otherwise). It then reads Vault. It returns success with no SSH call when Vault holds `root_token` or `api_token` at `platform/<env>/authentik`. `--force` skips that read and runs the script again: the token-init script then writes the existing `root-automation` token to Vault. It never prints a token: on failure it prints only the `FAIL:` lines of the remote script, or a fixed SSH reason for exit `124` and `255`, and the exit code.
- Otherwise it runs one script over `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes` as `VPS_SSH_USER` with a 600 s limit. The host key must be in `known_hosts`. The script finds the container `platform-authentik-server${ENV_SUFFIX}` of the current environment and takes its compose working directory and compose project. Exit codes: `11` container missing, `12` not exactly one `/etc/dokploy/compose/platform-authentik-*` checkout resolves to that directory, `13` container has no compose project label, `124` SSH time limit, `255` SSH failure. It runs `docker compose -p <project> run --rm --no-deps token-init` with `ENV`, `ENV_SUFFIX` and `VAULT_ADDR` in the shell env. The project is the one that owns the `secrets` volume that token-init mounts. `--no-deps` leaves the running server and worker unchanged. Compose interpolates `ENV_SUFFIX` into the readiness host of the token-init script, so the wait polls the server of this environment. When the Vault write fails, the script prints a fixed message and the HTTP status only, never the token.
- Tests: `common/tests/test_authentik_sso_setup_env.py`. The tests use a fake `docker`. Run `invoke authentik.shared.create-root-token --force` on staging to prove the compose step on a real host.

## 6. Constraints

### Do
- Add internal infrastructure checks to `app.py` (`GET /api/canary/status`). Prove a real write or login, not liveness.
- Put metered external capabilities on dedicated SSO-protected endpoints exercised at low frequency by `tools/canary_verify.py` (never inside the 60 s probe loop).
- Bound LLM summary runs with `UsageLimits`, `create_llm_agent` default retry wiring (vendor `max_retries=0`), and `redact_llm_error`.
- Keep the probe target, the compose container name, and the app route equal. `test_probe_target_matches_the_compose_container_port_and_app_route` guards this.
- Keep the `infra2-sdk` `canary/todo` Dockerfile installing the one wheel in `dist/` of its build context (the release workflow downloads the released wheel there), with the dependencies of the `canary` group and of the extras `fastapi`, `postgres`, `redis`, `s3` and `llm` from `uv.lock`.

### Do not
- Do not route `/api/canary/status` without SSO. `test_only_the_health_path_is_served_without_sso` evaluates the real Traefik rules.
- Do not count an authentication challenge, a server error reply, or a liveness response as proof of a write path.
- Do not report a missing credential as `fail`, and do not hide it as `pass`. Use `unconfigured`.
- Do not let a non-canary dependency gate `ok`. Add it as an informational check.
- Do not give the canary a root credential.
