# Delivery Reporting (`common/delivery/`)

> **Purpose**: The run data of each delivery stage, one ledger entry for each run attempt, and the board that reads them. It reports; no gate reads it. The stage ids and phases are in `docs/ssot/ops.pipeline.md` section 2.0.

## Module Map

| Module | Role | Key Exports |
|--------|------|-------------|
| `ledger.py` | Builds the entry of each finished run attempt and adds it to the branch `delivery-ledger` (CLI: `python -m tools.delivery_ledger --help`) | `harvest()`, `publish()`, `ledger_tip()`, `ledger_paths()`, `read_entries()`, `compose()`, `attempt_artifact()`, `Harvest`, `SCHEMA`, `BRANCH` |
| `board.py` | Prints six numbers for each stage, unit and check from the ledger, with no API call (CLI: `python -m tools.harness board --help`, which defines each number) | `build()`, `render()`, `release_commits()`, `tag_commits()`, `Board`, `Row`, `MIN_RUNS`, `STALE_HOURS` |
| `production_approvals.py` | Reads who started and who approved each production run (`actions: read`) and names each pair that differs from the owner's expected one; the second daily card of `tools/delivery_board.py` shows it (CLI: `python -m common.delivery.production_approvals --help`) | `read()`, `card()`, `Report`, `ProductionRun`, `SOURCES`, `STARTER`, `APPROVER`, `OBSERVED_FROM` |

A change in this package redeploys no service: `match_changed_services` of `common/deploy/dependencies.py` selects none for its paths (`common/tests/test_delivery_ledger.py`).

## Verification

```bash
.venv/bin/python -m pytest common/tests/test_delivery_ledger.py common/tests/test_delivery_stage_board.py -x
```
