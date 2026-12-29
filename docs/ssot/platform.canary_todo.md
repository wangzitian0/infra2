# Canary Todo SSOT

> **SSOT Key**: `platform.canary_todo`
> **Definition**: Canary Todo (one App row `<id>/app` per supported SDK line: the rows of `harness/apps.yaml` that have a `release_line`) runs the infra2-sdk App `canary/todo`. It proves the real runtime paths of the platform: Redis writes, Postgres logins, S3 writes and telemetry export. Its role in infra2: `AGENTS.md` section `Harness scope and precedence`, item 6.

## 1. Source of Truth

| Fact | Upstream |
|---|---|
| Canary App rows (the rows with a `release_line`), pins, and compose | `harness/apps.yaml`, `harness/repos.yaml`, `<id>/<id>/10.app/` of each Canary row (`deploy.py`, `compose.yaml`, `env.manifest.json`, `env.binding.json`) |
| App code, checks and status document | infra2-sdk `canary/todo/` (`app.py`, `README.md`) |
| Startup environment check | `validate_startup_environment()` in infra2-sdk `canary/todo/app.py`; it calls `infra2_sdk.config.assert_env` |
| Deployer: probes, signals, secrets, telemetry identity, Postgres roles | `<id>/<id>/10.app/deploy.py` of each Canary row (`AppDeployer`) |
| Containers, routes and capabilities | `<id>/<id>/10.app/compose.yaml` of each Canary row (`x-capabilities` incl. `s3: {public: true}`) |
| Pre-deploy schema gate | `common/deploy/schema_gate.py` reads `schema_check` from infra2-sdk `canary/todo/runtime-hooks.manifest.json` at the deployed source SHA. A release without it is not gated |
| Runtime verification hooks | infra2-sdk `canary/todo/runtime-hooks.manifest.json` (`app_hooks_manifest_path` in `common/deploy/app_contract.py`) |
| Reality check and promotion guard | `tools/canary_verify.py` (`--help`), `common/observability/canary_verify.py`, `common/deploy/promotion_guard.py` |
| Alert and dashboard | `<id>/<id>/observability/alert_rules.json` and `<id>/<id>/observability/dashboard.json` of each Canary row |
| Tests | `common/tests/test_todo_canary_depth.py`, `common/tests/test_canary_verify.py`, `common/tests/test_canary_lines.py` |

Division of work: the Canary publishes its facts in its SDK manifest (`infra2-sdk` `canary/todo/`), and `infra2` projects derived files into `<id>/<id>/10.app/` of each Canary row (Standing decisions D1, Workspace tier).

## 1A. One Canary App per SDK minor line (#2239)

Each supported SDK `X.Y` minor line is one App row with a `release_line` in `harness/apps.yaml` (the table is the list of lines), deployed on the App path like every App. No slot shape or alias host exists; a newly added Canary line with `not_yet_in_production = True` runs in Staging and skips Production probes/checks until promoted.

Retention policy: **each `X.Y` minor line keeps only its latest `X.Y.Z` release, and at most 3 `X.Y` lines exist simultaneously** — onboarding a 4th minor line requires offboarding the oldest line first (`invoke --help service.offboard`). A business App cannot promote an SDK minor line to Production while that line's Canary still declares `not_yet_in_production = True` (`assert_promoted_apps_canary_in_production` in `common/deploy/promotion_guard.py`).

**Graduation rides the release of the first App on the line.** The edits that take a line out of Staging only are mechanical (`common/deploy/canary_graduation.py`: the Deployer flag, the `environments` of its registry row and of its telemetry alert, and its production watchdog signal). The sync of an App pin (`common/deploy/pin_sync_bot.py`) makes them in the same pull request when the new tag locks the SDK line of a Staging-only Canary, after the Canary proof of that SDK version; `python -m common.deploy.canary_graduation <id>/app` makes them by hand. The production AppRole of the line (`DEPLOY_ENV=production invoke vault.setup-approle --project=<id> --service=app`) stays a production change: the owner is present, and it runs before the promotion, or the production operation stops at `app_provisioned`.

Service key, host, check names and the proof rule of an App SDK pin: `canary_lines()` and `sdk_pin_verdicts` in `common/deploy/canary_lines.py`; check `app_pins` in `common/deploy/reconcile_iac_inputs.py`; proof window: #2265.

## 2. What Each Check Proves

- Checks, states (`pass`, `fail`, `unconfigured`) and HTTP answers of `GET /api/canary/status`: infra2-sdk `canary/todo/app.py` and `canary/todo/README.md`.
- Probe, severity and signal: `AppDeployer.probes` and `AppDeployer.signals` (`<id>/<id>/10.app/deploy.py` of each Canary row).
- Telemetry alert: `<id>/<id>/observability/alert_rules.json` of each Canary row.
- OpenPanel: the probe sends no OpenPanel event ([`platform.openpanel.md`](./platform.openpanel.md) §3). The `openpanel` check of `tools/canary_verify.py` checks the OpenPanel path of the Canary ([`platform.openpanel.md`](./platform.openpanel.md) §5).

## 4. Credentials

Secrets for each Canary row (`<id>/app`) follow the App Vault contract (`<id>/<id>/10.app/env.manifest.json` of each Canary row, and the `env.binding.json` next to each). The `Deployer` shared-store steps (`common/deploy/deployer.py`) provision the shared Postgres role and database (role `<id>_app`, database `<id>` for each Canary row) and the S3 bucket (`<id with dashes>` and `<id with dashes>-staging` for each Canary row); names: `common/deploy/instance_names.py`. 

All lines share the values that a person enters: one 1Password item `todo/<env>/app` for each environment (`op_project` in `common/security/backends.py`). The Vault path, database, bucket and policy stay per line, so a new line needs no new item. Store `LLM_API_KEY` via `uv run invoke env.set LLM_API_KEY=<key> --project=todo --env=<env> --service=app --type=root_vars`; each line gets it at its next deploy.

When the item or the key is missing, or the value is empty, the deploy does not fail and changes nothing: Vault keeps the key that it holds. A line whose Vault path holds no key deploys without one, and its Staging verification fails with `LLM summary unconfigured`.

## 5. Telemetry

Service name and resource attributes: `AppDeployer` (`<id>/<id>/10.app/deploy.py` of each Canary row) with `x-capabilities.otel` in the `compose.yaml` of each line. Export rules, and when an endpoint is active: `infra2_sdk.service.init_service` of the SDK release of the Canary.

## 6. Constraints

### Do
- Add internal infrastructure checks to `GET /api/canary/status`. Prove a real write or login, not liveness.
- Put a metered external call (an LLM call) on its own SSO-protected endpoint. `tools/canary_verify.py` calls it at low frequency, never in the probe loop.
- Keep the probe target, the compose container name, and the app route equal. `test_probe_target_matches_the_compose_container_port_and_app_route` guards this.

### Do not
- Do not route `/api/canary/status` without SSO: it shows internal host names and raw errors, and it runs real probes. `test_only_the_health_path_is_served_without_sso` evaluates the real Traefik rules.
- Do not count an authentication challenge, a server error reply, or a liveness response as proof of a write path.
- Do not report a missing credential as `fail`, and do not hide it as `pass`. Use `unconfigured`.
- Do not let a non-canary dependency gate `ok`. Add it as an informational check.
- Do not give the canary a root credential.
