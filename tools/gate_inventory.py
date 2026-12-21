#!/usr/bin/env python3
"""CLI entrypoint for gate_inventory: every gate of the release chain, from the code."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.deploy.gate_inventory import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
