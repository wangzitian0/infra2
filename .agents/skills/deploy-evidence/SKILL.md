---
name: deploy-evidence
description: Infra2 Platform Deploy Evidence & Reality Guard. Automates Touch Reality verification (Docker container digest, Ledger JSON, Cloudflare Watchdog) before any service-touching issue can be closed.
---

# Infra2 Platform Deploy Evidence & Reality Guard

> **Core Axiom**: a claim that a release runs on Staging or Production needs Touch Reality physical proof. When a task is done: Standing decisions D4 (Workspace tier).

## 1. When to Activate This Skill
- Before claiming a release tag is deployed/healthy on Staging or Production, or promoting `vX.Y.Z` to Production.
- After a Staging or Production deploy workflow that touches `platform/` or `bootstrap/`, or after a release-train promotion.
- Closing a sub-issue after its merge follows the `smoke` and `close` skills; `release-train` tracks Staging verification and reopens on regression.

## 2. Four-Phase Verification Protocol

### Phase 1: Staging Soak Observability
Confirm release tag triggered staging reconcile and passed soak:
```bash
# Verify reconcile run for tag
gh run list --workflow reconcile-iac-inputs.yml --branch vX.Y.Z --limit 1
# Check soak status and health: at least 10 min with no crash loop.
# The promotion also needs the green staging post record of the tag (require_upstream_post, common/deploy/promotion_guard.py).
```

### Phase 2: Prod Gatekeeper Checkpoint
When to ask: Standing decisions D3 (Workspace tier). Ask once with the `[PROD GATEKEEPER]` template of the Workspace tier. Under it, paste the rows of `uv run python -m tools.harness status --fetch --online` (staging, production, marker lag).

### Phase 3: Prod Promote Dispatch
A "deploy" covers only the tag it names. Immediately before dispatch, get a live reply from the owner in this session; an earlier or asynchronous answer is not enough. The Root section `Production reservation` defines this step. Then trigger the official promote:
```bash
uv run --locked python -m tools.harness prod-queue  # must exit 0 immediately before the dispatch
gh workflow run reconcile-iac-inputs.yml -f promote_prod=true -f after=vX.Y.Z
gh run view <run-id> --json status,conclusion  # one read per wake-up; `waiting` means the run awaits production approval
```
Exit 1: a production run is active. Do not dispatch, because a dispatch cancels a pending run. Wait until each run completes. Cancel a run that waits for approval only when your own command output started it, or with an owner reply. Exit 4: GitHub is unreadable. Do not dispatch.

### Phase 4: Touch Reality Physical Probes (Read-Only via Existing Tools)
Never declare success based only on GitHub green! Verify the physical system using existing tools:

#### 0. Served Releases (Staging and Production)
Read the release that each App serves and the infra2 release markers. The command is read-only:
```bash
uv run python -m tools.harness status --fetch --online
```
The `staging` and `production` columns are the evidence for the released version. Do not type an App release or an image digest by hand. `unreachable` and `unknown` are not evidence. Find the cause before you continue.

#### 1. Availability Ledger & Watchdog Outages Verification
Verify VPS availability ledger and Cloudflare Watchdog blackbox outages (dry-run mode without Lark side-effects):
```bash
INFRA2_STABILITY_REPORT_DRY_RUN=1 python -m tools.stability_report
```

#### 2. Physical Image, Container & Route Health Probes
Verify container health, network reachability, and alerting bridge status using the probe runner (dry-run one-shot probe):
```bash
INFRA_PROBE_DRY_RUN=1 python -m tools.infra_probe_runner --once
```

#### 3. Canary Todo 4-Pillar Physical Verification
Verify Canary Todo runtime across all four observability pillars (HTTP route, SigNoz logs, ClickHouse traces, and availability ledger):
```bash
# Verify staging environment
python -m tools.canary_verify --env staging

# Verify production environment
python -m tools.canary_verify --env production
```

## 3. Red Lines (Instant Rejection)
- [REJECT] Claiming Staging or Production deployment from a `main` merge without matching release tag/promote proof: **REJECT DEPLOYMENT EVIDENCE**.
- [REJECT] GitHub Action green but VPS container digest unchanged: **REJECT EVIDENCE (GREEN-WHILE-STALE)**.
- [REJECT] Ledger JSON missing or not cycling: **REJECT EVIDENCE**.
- [REJECT] Watchdog reporting outages: **REJECT EVIDENCE**.
