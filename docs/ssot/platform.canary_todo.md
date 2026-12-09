# Canary Todo SSOT

> **SSOT Key**: `platform.canary_todo`
> **Definition**: Canary Todo (`platform/30.todo`) runs the infra2-sdk App `canary/todo`. It proves the real runtime paths of the platform: Redis writes, Postgres logins, S3 writes and telemetry export. Its role in infra2: `AGENTS.md` section `Harness scope and precedence`, item 6.

## 1. Source of Truth

| Fact | Upstream |
|---|---|
| Canary App row (`todo_v4_15`, line `v4.15`), pin, and compose | `harness/apps.yaml`, `harness/repos.yaml`, `todo_v4_15/todo_v4_15/10.app/` (`deploy.py`, `compose.yaml`, `env.manifest.json`, `env.binding.json`) |
| Legacy slot `v4-14` (`platform/todo`) and pins | `platform/30.todo/slots.yaml` (reader and writer: `common/deploy/canary_pin.py`); live state of each slot: `python -m tools.canary_verify --env <env> --all-slots` (`--help`) |
| App code, checks and status document | infra2-sdk `canary/todo/` (`app.py`, `README.md`) |
| Startup environment check | `validate_startup_environment()` in infra2-sdk `canary/todo/app.py`; it calls `infra2_sdk.config.assert_env` |
| Deployer: probes, signals, secrets, telemetry identity, Postgres roles | `todo_v4_15/todo_v4_15/10.app/deploy.py` (`AppDeployer`); legacy `v4-14`: `platform/30.todo/deploy.py` (`TodoDeployer`) |
| Containers, routes and capabilities | `todo_v4_15/todo_v4_15/10.app/compose.yaml` (`x-capabilities` incl. `s3: {public: true}`); legacy `v4-14`: `platform/30.todo/compose.yaml` |
| Pre-deploy schema gate | `common/deploy/schema_gate.py` (`todo_v4_15/app` reads `canary_schema:METADATA` and `alembic.ini`) |
| Runtime verification hooks | infra2-sdk `canary/todo/runtime-hooks.manifest.json` (`app_hooks_manifest_path` in `common/deploy/app_contract.py`); legacy `v4-14`: `platform/30.todo/runtime-hooks.manifest.json` |
| Reality check and promotion guard | `tools/canary_verify.py` (`--help`), `common/observability/canary_verify.py`, `common/deploy/promotion_guard.py` |
| Alert and dashboard | `todo_v4_15/todo_v4_15/observability/alert_rules.json`, `todo_v4_15/todo_v4_15/observability/dashboard.json`; legacy `v4-14`: `platform/30.todo/alert_rules.json`, `platform/30.todo/dashboard.json` |
| Tests | `common/tests/test_todo_service.py`, `common/tests/test_todo_canary_depth.py`, `common/tests/test_canary_verify.py`, `common/tests/test_canary_lines.py` |

Division of work: current: infra2 keeps the deploy declaration, the hooks and environment manifests and the image pin of the Canary by hand in `platform/30.todo/`; target: the Canary publishes its facts in its SDK manifest, and infra2 reads them and writes none by hand (Standing decisions D1, Workspace tier).

## 1A. Target: one Canary App for each SDK line (#2239)

Plan, slices and state: issue #2239.

Canary of each SDK line (service key, hosts, check names) and proof rule for an App SDK pin: `canary_lines()` and `sdk_pin_verdicts` in `common/deploy/canary_lines.py`; check `app_pins` in `common/deploy/reconcile_iac_inputs.py`; proof window: #2265.

## 2. What Each Check Proves

- Checks, states (`pass`, `fail`, `unconfigured`) and HTTP answers of `GET /api/canary/status`: infra2-sdk `canary/todo/app.py` and `canary/todo/README.md`.
- Probe, severity and signal of each slot: `AppDeployer.probes` and `AppDeployer.signals` (`todo_v4_15/todo_v4_15/10.app/deploy.py`), and `TodoDeployer` (`platform/30.todo/deploy.py`).
- Telemetry alert: `todo_v4_15/todo_v4_15/observability/alert_rules.json` and `platform/30.todo/alert_rules.json`.
- OpenPanel: the probe sends no OpenPanel event ([`platform.openpanel.md`](./platform.openpanel.md) §3). The `openpanel` check of `tools/canary_verify.py` checks the OpenPanel path of each slot ([`platform.openpanel.md`](./platform.openpanel.md) §5).

## 4. Credentials

One-time steps for each environment, staging first:
1. AppRole of `platform/todo`: [`db.vault-integration.md`](./db.vault-integration.md#sop-002).
2. On the VPS host, create the canary bucket and its scoped key: `DEPLOY_ENV=<env> uv run invoke s3.shared.create-app-bucket --bucket-name=platform-canary --access-key=<AK> --secret-key=<SK> --lifecycle-days=1`.
3. Store the same key: `uv run invoke env.set S3_ACCESS_KEY=<AK> --project=platform --env=<env> --service=todo --type=root_vars`, and the same for `S3_SECRET_KEY`. Store `LLM_API_KEY` the same way.

## 5. Telemetry

Service name and resource attributes of each slot: `AppDeployer` (`todo_v4_15/todo_v4_15/10.app/deploy.py`) with `x-capabilities.otel` in `todo_v4_15/todo_v4_15/10.app/compose.yaml`, and legacy `TodoDeployer` (`platform/30.todo/deploy.py`) in `platform/30.todo/compose.yaml`. Export rules, and when an endpoint is active: `infra2_sdk.service.init_service` of the SDK release in each slot.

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
