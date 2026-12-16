# Infra2 Observability Domain Package (`common/observability`)

> **SSOT Domain**: In-band health probes, container breakdown log analysis, watchdog issue trail reconciliation, and resident watchers.

## Overview

`common/observability` provides health monitoring, crash diagnosis, and incident tracking for the `infra2` runtime:
1. **In-Band Health Probes**: Executes HTTP, TCP, and command probes declared by service `ProbeFacet` definitions to verify container liveness and dependencies.
2. **Container Breakdown Analysis**: Parses Docker daemon events and container stdout/stderr logs upon crash to classify failure modes (OOM, missing secrets, port conflicts, configuration error).
3. **Watchdog Issue Trail**: Reconciles red watchdog checks with GitHub Issues (truealpha#876 W4), ensuring exact-title deduplication, automatic resolution on green, and drill immutability.
4. **Resident Watchers**: Pluggable asynchronous monitoring tasks (`BreakdownWatch`) executing within the alerting sidecar runner loop.

## Module Map

| Module | Role | Key Exports |
|--------|------|-------------|
| `probes.py` | In-band health probe specification & execution | `ProbeSpec`, `run_probe()`, `run_probes()`, `execute_probe()`, `parse_probe_specs()` |
| `probe_environment.py` | The one resolver of a probe process's environment; no default, raises when unset or unknown (#1208) | `resolve_probe_environment()`, `PROBE_ENVIRONMENT_VARIABLES` |
| `breakdown.py` | Container log triage & failure classification | `BreakdownVerdict`, `analyze_container_logs()`, `classify_reason()`, `build_breakdown_alert_payload()` |
| `watchdog_issue_trail_cli.py` | Watchdog issue trail CLI and verdict-source constants | `main()`, `VERDICTS_ENV`, `EXPECTED_SOURCES` |
| `scheduler_heartbeat.py` | Send the ops-checks scheduler heartbeat to the Cloudflare Worker and record its verdict for the issue trail (entry: `tools/scheduler_heartbeat.py`) | `send()`, `record()`, `main()`, `HEARTBEAT_SOURCE`, `HEARTBEAT_CHECK` |
| `openpanel.py` | OpenPanel analytics client configuration SSOT | `OPENPANEL_CLIENTS`, `openpanel_env()` |
| `local_ledger.py` | VPS availability ledger: per-signal daily ok/fail counts and last ok/fail times written by the probe runner (#904, #1223) | `record_probe_round()`, `host_ledger_path()`, `to_report_days()` |
| `probe_specs.py` | Probe specs rendered from the registry for the probe runner | `render_probe_spec_text()`, `normalize_specs_text()` |
| `out_of_band_watchdog.py` | Daily GitHub out-of-band audit: checks, page/report routing, direct Feishu page (entry: `tools/out_of_band_watchdog.py`) | `main()`, `deliver_out_of_band_alert()`, `CheckResult`, `run_backup_checks()` |
| `estate_scheduler_liveness.py` | Liveness of every scheduled workflow in the estate repositories | `evaluate_estate_liveness()`, `evaluate_workflows()`, `BOUND_CAP_ENV` |
| `infra_probe_runner.py` | The resident probe loop of the alerting sidecar: probe rounds, alert bridge, heartbeat, resident watchers (entry: `tools/infra_probe_runner.py`) | `main()`, `run_once()` |
| `observability_roundtrip_probe.py` | Synthetic write-then-query probes for SigNoz and OpenPanel (entry: `tools/observability_roundtrip_probe.py`) | `main()` |
| `apply_tasks.py` | One factory for the SigNoz alert and dashboard invoke tasks of an app; the app passes the flat loader `common.observability_dashboards` as `catalog` (#1825) | `make_observability_tasks()` |
| `definitions.py` | Rank-0 loader and offline validator for checked-in SigNoz alerts/dashboards and OpenPanel analytics (#373, #2464) | `ObservabilityDefinitionError`, `load_alert_definitions()`, `render_alert_payloads()`, `load_dashboard()`, `load_openpanel_analytics()`, `assert_observability_dry_run()` |
| `canary_verify.py` | Canary Todo touch-reality verification across endpoints, SDK version, telemetry traces, logs, metrics, ledger, LLM and OpenPanel (entry: `tools/canary_verify.py`) | `main()`, `verify_canary()` |
| `watchers/` | Alerting sidecar resident watcher plugins: `resident.py` (base and registry), `deploy_queue_guard.py`, `breakdown_watch.py` | `ResidentWatcher`, `build_watchers()`, `DeployQueueGuard`, `BreakdownWatch` |

## Usage Examples

### Executing In-Band Probes
```python
from common.observability.probes import ProbeSpec, run_probe

spec = ProbeSpec(
    name="postgres-tcp",
    kind="tcp",
    target="platform-postgres:5432",
    timeout_seconds=5.0,
    severity="critical",
)

result = run_probe(spec)
if not result.ok:
    print(f"Probe failed: {result.summary} (elapsed: {result.elapsed_ms}ms)")
```

### Triaging Container Crashes
```python
from common.observability.breakdown import analyze_container_logs

verdict = analyze_container_logs("platform-alerting", "ERROR: connection refused")
print(f"Container breakdown cause: {verdict.cause} ({verdict.detail})")
```

### Reconciling Watchdog Issues
```python
from pathlib import Path
from common.observability.issue_trail import (
    CheckVerdict,
    GitHubIssues,
    load_trail,
    reconcile_issue_trail,
    record_verdicts,
)

trail = load_trail(Path("/tmp/watchdog-trail.json"))
record_verdicts(
    trail,
    [
        CheckVerdict(name="s3_health", ok=True, detail="S3 200 OK"),
        CheckVerdict(name="vault_seal", ok=False, detail="Vault is sealed"),
    ],
    now_iso="2026-10-30T00:00:00Z",
)
# Opens/comments/closes corresponding GitHub issues with exact title matching
reconcile_issue_trail(
    GitHubIssues(repo="wangzitian0/infra2", token="ghs_example"),
    trail,
    mode="live",
)
```

## Observability Invariants

- **Cascade Suppression**: Downstream probe failures (e.g. app failing because postgres is dead) are suppressed if the root dependency is failing.
- **Deduplication**: One GitHub issue per unique watchdog failure signature; never flood the issue tracker on transient flaps.
- **Guards & Tests**: Covered by `common/tests/test_infra_probes.py`, `common/tests/test_container_breakdown.py`, and `common/tests/test_watchdog_issue_trail.py`.
