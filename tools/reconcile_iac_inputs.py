#!/usr/bin/env python3
"""CLI entry point of the release train: ``python -m tools.reconcile_iac_inputs``.

The logic is in ``common/deploy/reconcile_iac_inputs.py``
(docs/ssot/core.harness.md §5.3). This file and its imports are release code
(AGENTS.md merge gate rule 4).
"""

from __future__ import annotations

from common.deploy.reconcile_iac_inputs import main

if __name__ == "__main__":
    raise SystemExit(main())
