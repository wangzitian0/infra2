#!/usr/bin/env python3
"""CLI entrypoint for watchdog_weekly_digest."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.delivery.ledger import read_window, run_records  # noqa: E402
from common.observability.digest import main as digest_main  # noqa: E402


def ledger_records(since: datetime) -> list[dict[str, Any]]:
    """The stage records of the runs created since ``since``, from the delivery ledger.

    One git fetch, no API call and no artifact download. A ledger with no entry of the
    window raises: the digest then says that the records are unavailable, and prints no
    rate of nothing.
    """
    window = read_window(ROOT, since)
    if not window.entries:
        why = "; ".join(window.notes) or "the branch holds no run of the window"
        raise RuntimeError(f"no delivery ledger entry: {why}")
    return run_records(window.entries)


def main(argv: list[str]) -> int:
    """Run the digest with the delivery ledger as the source of its Delivery section."""
    return digest_main(argv=argv, delivery_fetcher=ledger_records)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
