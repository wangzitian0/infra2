# Delivery Reporting (`common/delivery/`)

> **Purpose**: The run data of each delivery stage, one ledger entry for each run attempt. It reports; no gate reads it. The stage ids and phases are in `docs/ssot/ops.pipeline.md` section 2.0.

## Module Map

| Module | Role | Key Exports |
|--------|------|-------------|
| `ledger.py` | Builds the entry of each finished run attempt and adds it to the branch `delivery-ledger` (CLI: `python -m tools.delivery_ledger --help`) | `harvest()`, `publish()`, `ledger_tip()`, `ledger_paths()`, `read_entries()`, `compose()`, `attempt_artifact()`, `Harvest`, `SCHEMA`, `BRANCH` |

A change in this package redeploys no service: `match_changed_services` of `common/deploy/dependencies.py` selects none for its paths (`common/tests/test_delivery_ledger.py`).

## Verification

```bash
.venv/bin/python -m pytest common/tests/test_delivery_ledger.py -x
```
