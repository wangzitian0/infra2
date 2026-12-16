# Canary Todo SSOT

> **SSOT Key**: `platform.canary_todo`
> **Definition**: Canary Todo (`todo_v4_15/app` for `v4.15`, `todo_v4_16/app` for `v4.16`) runs the infra2-sdk App `canary/todo`. It proves the real runtime paths of the platform: Redis writes, Postgres logins, S3 writes and telemetry export. Its role in infra2: `AGENTS.md` section `Harness scope and precedence`, item 6.

## 1. Source of Truth

| Fact | Upstream |
|---|---|
| Canary App rows (`todo_v4_15` line `v4.15`, `todo_v4_16` line `v4.16`), pins, and compose | `harness/apps.yaml`, `harness/repos.yaml`, `todo_v4_15/todo_v4_15/10.app/`, `todo_v4_16/todo_v4_16/10.app/` (`deploy.py`, `compose.yaml`, `env.manifest.json`, `env.binding.json`) |
| App code, checks and status document | infra2-sdk `canary/todo/` (`app.py`, `README.md`) |
| Startup environment check | `validate_startup_environment()` in infra2-sdk `canary/todo/app.py`; it calls `infra2_sdk.config.assert_env` |
| Deployer: probes, signals, secrets, telemetry identity, Postgres roles | `todo_v4_15/todo_v4_15/10.app/deploy.py`, `todo_v4_16/todo_v4_16/10.app/deploy.py` (`AppDeployer`) |
| Containers, routes and capabilities | `todo_v4_15/todo_v4_15/10.app/compose.yaml`, `todo_v4_16/todo_v4_16/10.app/compose.yaml` (`x-capabilities` incl. `s3: {public: true}`) |
| Pre-deploy schema gate | `common/deploy/schema_gate.py` reads `schema_check` from infra2-sdk `canary/todo/runtime-hooks.manifest.json` at the deployed source SHA. A release without it uses the `_SCHEMA_CHECK_SPECS` fallback (`todo_v4_15/app`, `todo_v4_16/app`: `canary_schema:METADATA` and `alembic.ini`) |
| Runtime verification hooks | infra2-sdk `canary/todo/runtime-hooks.manifest.json` (`app_hooks_manifest_path` in `common/deploy/app_contract.py`) |
| Reality check and promotion guard | `tools/canary_verify.py` (`--help`), `common/observability/canary_verify.py`, `common/deploy/promotion_guard.py` |
| Alert and dashboard | `todo_v4_15/todo_v4_15/observability/alert_rules.json`, `todo_v4_15/todo_v4_15/observability/dashboard.json`, `todo_v4_16/todo_v4_16/observability/alert_rules.json`, `todo_v4_16/todo_v4_16/observability/dashboard.json` |
| Tests | `common/tests/test_todo_canary_depth.py`, `common/tests/test_canary_verify.py`, `common/tests/test_canary_lines.py` |

Division of work: the Canary publishes its facts in its SDK manifest (`infra2-sdk` `canary/todo/`), and `infra2` projects derived files into `todo_v4_15/todo_v4_15/10.app/` and `todo_v4_16/todo_v4_16/10.app/` (Standing decisions D1, Workspace tier).

## 1A. One Canary App per SDK minor line (#2239)

Each supported SDK `X.Y` minor line is one App row with a `release_line` in `harness/apps.yaml` (`todo_v4_15` for `v4.15`, `todo_v4_16` for `v4.16`), deployed on the App path like every App. No slot shape or alias host exists; a newly added Canary line with `not_yet_in_production = True` runs in Staging and skips Production probes/checks until promoted.

Retention policy: **each `X.Y` minor line keeps only its latest `X.Y.Z` release, and at most 3 `X.Y` lines exist simultaneously** — onboarding a 4th minor line requires offboarding the oldest line first (`invoke --help service.offboard`). A business App cannot promote an SDK minor line to Production while that line's Canary still declares `not_yet_in_production = True` (`assert_promoted_apps_canary_in_production` in `common/deploy/promotion_guard.py`).

Service key, host, check names and the proof rule of an App SDK pin: `canary_lines()` and `sdk_pin_verdicts` in `common/deploy/canary_lines.py`; check `app_pins` in `common/deploy/reconcile_iac_inputs.py`; proof window: #2265.

## 2. What Each Check Proves

- Checks, states (`pass`, `fail`, `unconfigured`) and HTTP answers of `GET /api/canary/status`: infra2-sdk `canary/todo/app.py` and `canary/todo/README.md`.
- Probe, severity and signal: `AppDeployer.probes` and `AppDeployer.signals` (`todo_v4_15/todo_v4_15/10.app/deploy.py`, `todo_v4_16/todo_v4_16/10.app/deploy.py`).
- Telemetry alert: `todo_v4_15/todo_v4_15/observability/alert_rules.json`, `todo_v4_16/todo_v4_16/observability/alert_rules.json`.
- OpenPanel: the probe sends no OpenPanel event ([`platform.openpanel.md`](./platform.openpanel.md) §3). The `openpanel` check of `tools/canary_verify.py` checks the OpenPanel path of the Canary ([`platform.openpanel.md`](./platform.openpanel.md) §5).

## 4. Credentials

Secrets for `todo_v4_15/app` and `todo_v4_16/app` follow the App Vault contract (`todo_v4_15/todo_v4_15/10.app/env.manifest.json`, `todo_v4_16/todo_v4_16/10.app/env.manifest.json`, and the `env.binding.json` next to each). The `Deployer` shared-store steps (`common/deploy/deployer.py`) provision the shared Postgres role and database (`todo_v4_15_app`/`todo_v4_15`, `todo_v4_16_app`/`todo_v4_16`) and the S3 bucket (`todo-v4-15` / `todo-v4-15-staging`, `todo-v4-16` / `todo-v4-16-staging`); names: `common/deploy/instance_names.py`. Store `LLM_API_KEY` via `uv run invoke env.set LLM_API_KEY=<key> --project=<line> --env=<env> --service=app --type=root_vars`.

## 5. Telemetry

Service name and resource attributes: `AppDeployer` (`todo_v4_15/todo_v4_15/10.app/deploy.py`, `todo_v4_16/todo_v4_16/10.app/deploy.py`) with `x-capabilities.otel` in the `compose.yaml` of each line. Export rules, and when an endpoint is active: `infra2_sdk.service.init_service` of the SDK release of the Canary.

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
