# infra2 Project Charter (init.md)

## 0. Dual Identity: SDK Canary Consumer and IaC Control Plane

`infra2-sdk` and `infra2` are two distinct repositories with orthogonal responsibilities:

- **`infra2-sdk`** is a standalone repository that owns pure data contracts, offline validators, and thin open-protocol adapters (`boto3`, `psycopg`, `httpx`, `opentelemetry`).
- **`infra2`** serves two architectural roles:
  1. **Host of temporary `infra2-sdk` version bridges during rollout and deployer of the Canary Todo Apps (one App per active `X.Y` line in `harness/apps.yaml`, source in `infra2-sdk` `canary/todo`).**
  2. **L1/L2 infrastructure implementation, L4 application deployer control plane, and release-train harness inventory.**

**Consumption boundary:** `infra2` pins an immutable released wheel of `infra2-sdk` in `pyproject.toml` and `uv.lock`; `tools/sdk_requirement.py` reads the pin for image and workflow installs. `infra2` never imports an `infra2-sdk` source checkout via `sys.path` or relative paths.

## 1. Core Architectural Principles

1. **Canary Proving Ground for `infra2-sdk`:** `infra2` exercises `infra2-sdk` contracts (`infra2_sdk.config`, `infra2_sdk.telemetry`, `infra2_sdk.service`, `infra2_sdk.storage`, `infra2_sdk.llm`, `infra2_sdk.delivery`) in control-plane tools (`tools/deploy_v2.py`, `tools/reconcile_iac_inputs.py`) and deploys the `canary/todo` app per active SDK `X.Y` line (source in `infra2-sdk` `canary/todo/app.py`; each `X.Y` line keeps only its latest patch version, max 3 lines total).
2. **Layers:** L1 bootstrap, L2 platform (shared services and databases) and L4 App deployers: `docs/ssot/core.md` section 2.3.
   - current: the L4 deployers (one stack directory for each App row of `harness/apps.yaml`) hold App compose templates and App deploy facts; target: each App publishes its facts in its SDK manifest, and infra2 only orchestrates (Standing decisions D1, Workspace tier).
3. **Secrets:** [`SECRETS.md`](SECRETS.md) and `docs/ssot/bootstrap.vars_and_secrets.md`.
4. **Deployment coordinate:** `python -m tools.deploy_v2 --help`. Stages and phases: [`docs/ssot/ops.pipeline.md` section 2.0](docs/ssot/ops.pipeline.md#20-delivery-model).
5. **Workspace harness without ownership merger:** `docs/ssot/core.harness.md` and `harness/repos.yaml`. Each repository owns its own `init.md`, `AGENTS.md`, CI gates and release identity.

## 2. Document Map (Where Truth Lives)

| Fact | Upstream |
|---|---|
| Charter, SDK Canary role, layer boundaries | `init.md` |
| Always-loaded decision invariants and merge gate rules | `AGENTS.md` |
| Standing decisions D1-D7 | D2 and D7: shared rules; the others: Workspace tier, section `Authority & Standing decisions (D1–D7)` |
| What code does | The code; module maps in the layer `README.md` files |
| Facts that no other place holds | `docs/ssot/MANIFEST.yaml` and `docs/ssot/*.md` |
| Workspace inventory | `harness/repos.yaml` |
| Live release and train state | `python -m tools.harness status --fetch --online` |
| Quick start and operator commands | `README.md` |
