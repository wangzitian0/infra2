#!/usr/bin/env python3
"""Delivery ledger harvest: add the finished run attempts to the branch ``delivery-ledger`` (#2518).

The logic is in ``common.observability.delivery_ledger``. Run ``--help`` for the options.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.observability.delivery_ledger import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
