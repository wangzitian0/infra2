#!/usr/bin/env python3
"""Replay the Staging trains whose red ``operation`` gave ``post`` no unit (#2520 slice 3.1).

Read-only and offline after one fetch of the delivery ledger (``common.delivery.ledger``).
For each tag-push Staging train of the window whose ``operation`` job failed and whose
``post`` job did not run, it reads the ``operation`` record and prints, with
``operation_unit_verdicts`` (the reader that ``post`` uses):

- ``gated``: units whose own deploy and checks passed, and whose prover passed (a unit with
  no hooks is proven by the ``smoke`` of its App, else of the newest Canary line:
  ``hook_prover``); ``post`` gates them since #2520;
- ``red``: units whose own deploy or check was red, or a train check stopped everything,
  or whose prover is red;
- ``no outcome``: units of the plan with no deploy outcome. Before #2520 an App blocked by
  the wave barrier, or a later deploy command after a red one, had none; a unit that
  Staging never deploys (``env_shared``) has none either.

It gates nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.delivery.ledger import newest_attempts, read_window  # noqa: E402
from common.deploy.reconcile_iac_inputs import (  # noqa: E402
    check_units,
    operation_unit_verdicts,
)
from common.deploy.release_markers import version_key  # noqa: E402

STAGING_ENV = "staging.release_validation"
WORKFLOW = "reconcile-iac-inputs.yml"
_TODO_LINE = re.compile(r"todo_v(\d+)_(\d+)/app")


def _job(entry: dict, prefix: str) -> str | None:
    for job in entry.get("jobs") or ():
        if str(job.get("name") or "").startswith(prefix):
            return job.get("conclusion")
    return None


def _prover(svc: str, lines: dict[str, str]) -> str:
    """``hook_prover`` as the record of that train shows it: an App or a line proves itself,
    a unit of an App is proven by ``<app>/app``, a platform unit by the newest Canary line."""
    owner = svc.split("/", 1)[0]
    if svc in lines or svc.endswith("/app"):
        return svc
    if owner != "platform":
        return f"{owner}/app"
    return max(lines, key=lambda s: version_key(f"v{lines[s]}"), default=svc)


def replay(entries: list[dict]) -> list[dict]:
    """One row for each Staging tag train with a red ``operation`` and no ``post`` run."""
    rows = []
    for entry in sorted(newest_attempts(entries), key=lambda e: e["run_created_at"]):
        if entry["workflow"] != WORKFLOW or entry.get("event") != "push":
            continue
        if _job(entry, "operation") != "failure" or _job(entry, "post") == "success":
            continue
        records = [item["record"] for item in entry.get("records") or ()]
        if any(
            r.get("env") == STAGING_ENV and r.get("phase") == "post" for r in records
        ):
            continue
        operation = next(
            (
                r
                for r in records
                if r.get("env") == STAGING_ENV and r.get("phase") == "operation"
            ),
            None,
        )
        row = {
            "tag": entry["head_branch"],
            "run": entry["run_url"],
            "gated": [],
            "red": {},
            "no_outcome": [],
        }
        if operation is None:
            row["red"] = {"*": "no operation record: nothing to replay"}
            rows.append(row)
            continue
        units = [
            u.split(":", 1)[1]
            for u in operation.get("units") or ()
            if u.split(":", 1)[0] in ("app", "infra")
        ]
        outcomes = operation.get("deploy_outcomes") or {}
        deployed = [u for u in units if u in outcomes]
        # The Canary lines of that train: a check with a line suffix, or a todo_vX_Y unit.
        lines = {
            check_units(name)[0]: name.rsplit("#", 1)[1]
            for check in operation.get("checks") or ()
            if "#" in (name := str(check.get("name"))) and check_units(name)
        } | {u: f"{m[1]}.{m[2]}" for u in units if (m := _TODO_LINE.fullmatch(u))}
        live = sorted(
            {
                svc
                for check in operation.get("checks") or ()
                if ":canary_verify#" in str(check.get("name"))
                for svc in check_units(str(check["name"]))
            }
            - set(units)
        )
        verdicts = operation_unit_verdicts(operation, deployed, live)
        for svc, why in verdicts.items():
            prover = _prover(svc, lines)
            if not why and prover != svc and verdicts.get(prover):
                why = f"its prover {prover} is red"
            if why:
                row["red"][svc] = why
            else:
                row["gated"].append(svc)
        row["no_outcome"] = [u for u in units if u not in outcomes]
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.unit_verdict_replay",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--window-days", type=int, default=14)
    parser.add_argument(
        "--offline", action="store_true", help="read the local copy of the ledger"
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    since = datetime.now(timezone.utc) - timedelta(days=args.window_days)
    window = read_window(args.root.resolve(), since, fetch=not args.offline)
    rows = replay(list(window.entries))
    if args.json_output:
        print(json.dumps({"ledger": window.tip, "trains": rows}, indent=2))
        return 0
    for row in rows:
        print(f"{row['tag']} {row['run']}")
        print(f"  gated ({len(row['gated'])}): {', '.join(row['gated']) or '-'}")
        for svc, why in sorted(row["red"].items()):
            print(f"  red {svc}: {why[:160]}")
        print(
            f"  no outcome ({len(row['no_outcome'])}): "
            f"{', '.join(row['no_outcome']) or '-'}"
        )
    with_gate = [row for row in rows if row["gated"]]
    print(
        f"ledger {window.tip[:7] or '-'}, window {args.window_days} days: "
        f"{len(rows)} trains with a red operation and no post; {len(with_gate)} of them "
        f"have units that post gates since #2520, "
        f"{sum(len(row['gated']) for row in rows)} units in all"
    )
    for note in window.notes:
        print(f"note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
