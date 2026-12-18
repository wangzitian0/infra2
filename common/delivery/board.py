"""Print six delivery numbers for each stage, unit and check, read from the delivery ledger.

The board reports and gates nothing. It reads the branch ``delivery-ledger``
(``common.delivery.ledger``) with one git fetch: no API call and no artifact download. In a
clone made with a blob filter, git also fetches each entry that the clone lacks; ``--offline``
forbids that.

Words. A run attempt is one ledger entry; its stage is the ``env`` of its records. A run
is the attempts of one workflow run. A row is a stage (``* *``), a unit of a stage
(``<unit> *``) or a check of a unit. The unit ``-`` holds the checks that name no unit. An
attempt is green for a stage when each record passes and the run reached its last step
(``run_passes``); for a unit when each check of the unit passes; for a check when it passes.

Numbers of a row:

- ``runs``: the runs that have a verdict for the row.
- ``pass``: the share of the runs whose newest attempt is green.
- ``first``: the share whose first attempt is green, of the runs whose first attempt has a
  verdict in the ledger.
- ``false-red``: of the red verdicts, the share that a later attempt turned green with
  nothing changed: the same stage and subject, the same workflow commit (``head_sha``) and
  no different image digest. A red before the deploy has no digest. It is a lower bound: a
  red that turned green after a commit to ``main`` is not counted, because that commit can
  be its fix.
- ``escape`` (stage and unit rows): of the App releases that were green here and reached the
  next stage, the share whose first attempt there was red for that App. Staging and
  production name the release of a unit in the detail of a check (``[v1.2.3] ...``); the
  pins of a subject do not change, so one attempt that names it serves each attempt of the
  subject, at each stage. A Preview run names a commit, so it needs the commit of each
  release tag (``release_commits``).
- ``s-p50``, ``s-p90``: the seconds of the work that the attempt did itself: for a stage the
  time that its records cover (the wait between two jobs is in ``queue``), for a check its
  ``seconds``, for a unit the sum of its checks. A deploy of several units in one step
  gives them no seconds, and a check with no measured seconds gives no sample.
- ``queue-p50``, ``queue-p90`` (stage rows): the seconds that the attempt waited: the run
  before its first job (its turn), each later job before its start (a runner or an
  approval), and the wait for a free host (the seconds of the check ``host_admission``).

Not counted: a cancelled attempt; a green run that stopped before its last step (a run of
one phase); an attempt whose only reds say that the environment was not ready
(``ENVIRONMENT_CHECKS``: the header counts them); an attempt with no stage record (the header counts the failed ones for each
workflow: the ledger cannot tell their stage); a check that did not run (``skipped``, the
``not run`` verdict of a Preview gate, or the ``hash_skip`` check of an unchanged unit); in
an escape rate, a unit whose release no attempt of its subject names. An attempt whose
records a rerun replaced (``records_complete`` is false) is judged by its conclusion and
gives no unit or check verdict.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from infra2_sdk.delivery import STAGE_METADATA

from common.core.harness.manifest import load_manifest
from common.core.harness.prod_queue import HOST_ADMISSION_CHECK
from common.delivery.ledger import LEDGER_ENVS, TRACKING, WINDOW_DAYS, read_window
from common.deploy.instance_names import load_app_rows
from common.deploy.train_queue import parse_iso_timestamp
from common.observability.delivery_section import percentile, run_passes

ROOT = Path(__file__).resolve().parents[2]
#: A stage with fewer runs in the window prints its count and no rate.
MIN_RUNS = 20
#: The ledger is stale when its newest entry is older. A run of a stage ends, and a harvest adds its entry, several times a day.
STALE_HOURS = 8.0
#: Conclusions of an attempt that ran to its end.
FINISHED = frozenset({"success", "failure", "timed_out"})
ALL = "*"
NO_UNIT = "-"
#: ``emit_post_record`` (``common.deploy.reconcile_iac_inputs``) writes this check for a unit
#: that it did not deploy or gate again.
_CARRIED_CHECK = "hash_skip"
#: ``common.deploy.preview_train`` writes this detail for a gate that it did not start.
_NOT_RUN = "not run"
#: A record of a release train names its release as ``tag:<tag>``.
_TAG_SUBJECT = "tag:"
_UNIT_CHECK = re.compile(r"^(?P<unit>[a-z0-9_]+/[a-z0-9_]+):(?P<check>[^#]+)(#.*)?$")
#: ``reconcile_iac_inputs`` starts the detail of an App check with the release of the App.
_RELEASE = re.compile(r"^\[([^\]\s]+)\]")
_PREVIEW_APP = re.compile(r"^app:(?P<app>[^@]+)@(?P<sha>[0-9a-f]{7,40})$")
_DIGEST = "digest:"
#: Checks whose red says that the environment was not ready, not that the release is wrong:
#: the host stayed busy past the wait (``host_admission``, written by the operation phase
#: from ``prod_queue``), or the edge could not reach the host (``origin_reachable``, of
#: ``run_pre``), or an App of the deploy had no compose or AppRole credentials yet
#: (``app_provisioned``, of the operation phase before its first unit). A rerun of the same
#: run is their remedy, not a new release.
ENVIRONMENT_CHECKS = frozenset(
    {HOST_ADMISSION_CHECK, "origin_reachable", "app_provisioned"}
)
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0"}


def _next_stages() -> dict[str, str]:
    """Each stage of the ledger to the stage after it, in the order of the SDK ``stages.yaml``."""
    order = STAGE_METADATA["stages"]
    staged = sorted(
        (env for env in LEDGER_ENVS if env in order),
        key=lambda env: order[env]["order"],
    )
    return dict(zip(staged, staged[1:]))


@dataclass(frozen=True)
class Seen:
    """One verdict of one row in one attempt."""

    run_id: int
    attempt: int
    at: str
    subject: str
    #: The commit of the workflow file that ran.
    head: str
    digests: tuple[tuple[str, str], ...]
    ok: bool
    fresh: bool = True
    seconds: float | None = None
    queue: float | None = None


@dataclass(frozen=True)
class Row:
    stage: str
    unit: str
    check: str
    runs: int
    passed: int
    first_runs: int
    first_passed: int
    reds: int
    false_reds: int
    escapes: int
    reached: int
    samples: int
    seconds_p50: float | None
    seconds_p90: float | None
    queue_p50: float | None
    queue_p90: float | None


@dataclass(frozen=True)
class Board:
    at: datetime
    tip: str
    window_days: int
    min_runs: int
    #: The entries of the window.
    attempts: int
    #: ``finished_at`` of the newest entry, or ``""``.
    newest: str
    #: ``run_created_at`` of the oldest entry, or ``""``: where the ledger starts.
    oldest: str
    rows: tuple[Row, ...]
    #: Stage to its runs, for each stage with fewer runs than ``min_runs``.
    short: dict[str, int]
    #: Attempts that did not run to their end.
    cancelled: int
    partial: int
    #: Stage attempts that stopped because the environment was not ready (``ENVIRONMENT_CHECKS``).
    environment: int
    #: Finished attempts with no stage record, and the failed ones of them for each workflow.
    no_record: int
    no_record_failed: dict[str, int]

    @property
    def age_hours(self) -> float | None:
        if not self.newest:
            return None
        return (self.at - parse_iso_timestamp(self.newest)).total_seconds() / 3600

    @property
    def stale(self) -> bool:
        age = self.age_hours
        return age is not None and age > STALE_HOURS


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stage_of(env: str) -> str | None:
    return next((s for s in LEDGER_ENVS if env == s or env.startswith(f"{s}.")), None)


def _worked(records: Sequence[Mapping[str, Any]]) -> float | None:
    """The seconds that the records cover. The time between two records is a wait."""
    spans = sorted(
        (
            parse_iso_timestamp(str(record["started_at"])),
            parse_iso_timestamp(str(record["finished_at"])),
        )
        for record in records
    )
    if not spans:
        return None
    total, (start, end) = 0.0, spans[0]
    for begin, finish in spans[1:]:
        if begin > end:
            total += (end - start).total_seconds()
            start, end = begin, finish
        else:
            end = max(end, finish)
    return total + (end - start).total_seconds()


def _waited(entry: Mapping[str, Any]) -> float | None:
    """The wait of the run, and the wait of each job after its first.

    The first job waits inside the wait of the run (its start ends both), so it is left out.
    """
    waits = [
        job["queue_seconds"]
        for job in entry.get("jobs") or ()
        if job.get("queue_seconds") is not None
    ]
    if entry.get("queue_seconds") is None:
        return None
    return float(entry["queue_seconds"]) + sum(waits[1:])


def _host_wait(records: Sequence[Mapping[str, Any]]) -> float:
    """The seconds that the attempt waited for a free host (``host_admission``)."""
    return sum(
        float(check.get("seconds") or 0)
        for record in records
        for check in record.get("checks") or ()
        if check.get("name") == HOST_ADMISSION_CHECK
    )


def _environment_only(records: Sequence[Mapping[str, Any]]) -> bool:
    """True when the records fail and each red check is one of ``ENVIRONMENT_CHECKS``."""
    if all(record["verdict"] == "pass" for record in records):
        return False
    reds = [
        str(check.get("name"))
        for record in records
        for check in record.get("checks") or ()
        if not check.get("ok") and not check.get("skipped")
    ]
    return bool(reds) and all(name in ENVIRONMENT_CHECKS for name in reds)


def _verdict(
    entry: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
) -> bool | None:
    """True or False for the stage in this attempt; None for a run of one phase."""
    conclusion = entry.get("conclusion")
    if not entry.get("records_complete", True):
        return conclusion == "success"
    if any(record["verdict"] != "pass" for record in records):
        return False
    if run_passes(records):
        return True
    return None if conclusion == "success" else False


#: (ok, fresh, seconds, release) of one check in one attempt.
_Cell = tuple[bool, bool, float | None, str]


def _cells(
    stage: str, records: Sequence[tuple[bool, Mapping[str, Any]]]
) -> dict[tuple[str, str], _Cell]:
    """``(unit, check)`` to its cell in one attempt.

    A later record of the attempt repeats the gate verdicts of an earlier one; the later wins.
    """
    deploy = f"{stage.split('.', 1)[0]}:"
    cells: dict[tuple[str, str], _Cell] = {}
    for fresh, record in records:
        app = next(
            (
                match["app"]
                for unit in record.get("units") or ()
                if (match := _PREVIEW_APP.match(str(unit)))
            ),
            NO_UNIT,
        )
        for check in record["checks"]:
            name, detail = str(check["name"]), str(check.get("detail") or "")
            ok = check.get("ok") is True
            if check.get("skipped") or detail == _NOT_RUN or name.startswith(_DIGEST):
                continue
            measured = check.get("seconds")
            seconds = float(measured) if fresh and measured else None
            release = _RELEASE.match(detail)
            tag = release.group(1) if release else ""
            if name.startswith(deploy):
                units = name[len(deploy) :].split(",")
                for unit in units:
                    cells[unit, "deploy"] = (
                        ok,
                        fresh,
                        seconds if len(units) == 1 else None,
                        tag,
                    )
            elif match := _UNIT_CHECK.match(name):
                if match["check"] != _CARRIED_CHECK:
                    cells[match["unit"], match["check"]] = (ok, fresh, seconds, tag)
            else:
                cells[app, name] = (ok, fresh, seconds, tag)
    return cells


def _digests(records: Iterable[Mapping[str, Any]]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (str(check["name"]), str(check.get("detail") or ""))
            for record in records
            for check in record["checks"]
            if str(check["name"]).startswith(_DIGEST)
        )
    )


def _same_images(a: Seen, b: Seen) -> bool:
    theirs = dict(b.digests)
    return all(theirs.get(name, digest) == digest for name, digest in a.digests)


def _numbers(seen: Sequence[Seen]) -> dict[str, Any]:
    runs: dict[int, list[Seen]] = defaultdict(list)
    for item in seen:
        runs[item.run_id].append(item)
    for attempts in runs.values():
        attempts.sort(key=lambda item: item.attempt)
    firsts = [a[0] for a in runs.values() if a[0].attempt == 1]
    reds = [item for item in seen if item.fresh and not item.ok]
    false_reds = sum(
        any(
            later.ok
            and later.subject == red.subject
            and later.head == red.head
            and later.at > red.at
            and _same_images(red, later)
            for later in seen
        )
        for red in reds
    )
    seconds = [item.seconds for item in seen if item.seconds is not None]
    queues = [item.queue for item in seen if item.queue is not None]
    return {
        "runs": len(runs),
        "passed": sum(a[-1].ok for a in runs.values()),
        "first_runs": len(firsts),
        "first_passed": sum(item.ok for item in firsts),
        "reds": len(reds),
        "false_reds": false_reds,
        "samples": len(seconds),
        "seconds_p50": percentile(seconds, 0.5) if seconds else None,
        "seconds_p90": percentile(seconds, 0.9) if seconds else None,
        "queue_p50": percentile(queues, 0.5) if queues else None,
        "queue_p90": percentile(queues, 0.9) if queues else None,
    }


def _same_app(here: str, there: str) -> bool:
    """A Preview unit is an App id; a Staging or production unit is ``<App id>/<service>``."""
    return here == there or ("/" not in here and there.split("/", 1)[0] == here)


def _escapes(
    releases: Mapping[str, Sequence[tuple[str, str, frozenset[str], bool]]],
) -> dict[tuple[str, str], tuple[int, int]]:
    """``(stage, unit)`` to ``(escapes, reached)``.

    ``releases`` holds, for each stage, one ``(time, unit, releases, ok)`` for each unit of
    each attempt.
    """
    found: dict[tuple[str, str], tuple[int, int]] = {}
    for stage, after in _next_stages().items():
        first: dict[tuple[str, str], bool] = {}
        for _, unit, tags, ok in sorted(releases.get(after, ()), key=lambda r: r[0]):
            for tag in tags:
                first.setdefault((unit, tag), ok)
        green = {
            (unit, tag)
            for _, unit, tags, ok in releases.get(stage, ())
            if ok
            for tag in tags
        }
        for unit, tag in green:
            hits = [
                ok
                for (there, release), ok in first.items()
                if release == tag and _same_app(unit, there)
            ]
            if hits:
                escaped, reached = found.get((stage, unit), (0, 0))
                found[stage, unit] = (escaped + (not all(hits)), reached + 1)
    return found


def build(
    entries: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    tip: str = "",
    window_days: int = WINDOW_DAYS,
    min_runs: int = MIN_RUNS,
    release_commits: Mapping[str, Mapping[str, Collection[str]]] | None = None,
) -> Board:
    """The board of the entries that the last ``window_days`` days created.

    ``release_commits`` maps an App id to the release tags of each commit; without it a
    Preview row has no escape rate.
    """
    now = now or _now()
    since = now - timedelta(days=window_days)
    commits = release_commits or {}
    seen: dict[tuple[str, str, str], list[Seen]] = defaultdict(list)
    #: Stage to one ``(time, subject, unit, ok)`` for each unit of each attempt.
    verdicts: dict[str, list[tuple[str, str, str, bool]]] = defaultdict(list)
    #: ``(subject, unit)`` to the releases that an attempt of the subject names, at any
    #: stage: a subject has the same pins at each stage.
    named: dict[tuple[str, str], set[str]] = defaultdict(set)
    attempts = cancelled = partial = no_record = environment = 0
    no_record_failed: dict[str, int] = defaultdict(int)
    newest = oldest = ""
    for entry in entries:
        created = str(entry["run_created_at"])
        if parse_iso_timestamp(created) < since:
            continue
        attempts += 1
        at = str(entry["finished_at"])
        newest = max(newest, at)
        oldest = min(oldest or created, created)
        staged: dict[str, list[tuple[bool, Mapping[str, Any]]]] = defaultdict(list)
        for item in entry.get("records") or ():
            if stage := _stage_of(str(item["record"]["env"])):
                staged[stage].append((bool(item.get("fresh", True)), item["record"]))
        if entry.get("conclusion") not in FINISHED:
            cancelled += 1
            continue
        if not staged:
            no_record += 1
            if entry.get("conclusion") != "success":
                no_record_failed[str(entry.get("workflow") or "?")] += 1
            continue
        for stage, items in staged.items():
            records = [record for _, record in items]
            if _environment_only(records):
                environment += 1
                continue
            ok = _verdict(entry, records)
            if ok is None:
                partial += 1
                continue

            subject = str(records[0]["subject"])
            base = {
                "run_id": int(entry["run_id"]),
                "attempt": int(entry["run_attempt"]),
                "at": at,
                "subject": subject,
                "head": str(entry.get("head_sha") or ""),
                "digests": _digests(records),
            }
            seen[stage, ALL, ALL].append(
                Seen(
                    **base,
                    ok=ok,
                    seconds=_worked([record for fresh, record in items if fresh]),
                    queue=None
                    if (waited := _waited(entry)) is None
                    else waited
                    + _host_wait([record for fresh, record in items if fresh]),
                )
            )
            if not entry.get("records_complete", True):
                continue
            units: dict[str, list[_Cell]] = defaultdict(list)
            for (unit, check), cell in _cells(stage, items).items():
                units[unit].append(cell)
                seen[stage, unit, check].append(
                    Seen(**base, ok=cell[0], fresh=cell[1], seconds=cell[2])
                )
            shas = {
                match["app"]: match["sha"]
                for record in records
                for name in record.get("units") or ()
                if (match := _PREVIEW_APP.match(str(name)))
            }
            for unit, cells in units.items():
                ran = [cell[2] for cell in cells if cell[2] is not None]
                green = all(cell[0] for cell in cells)
                seen[stage, unit, ALL].append(
                    Seen(
                        **base,
                        ok=green,
                        fresh=any(cell[1] for cell in cells),
                        seconds=sum(ran) if ran else None,
                    )
                )
                # A prover that gives no result names the release of the train, not of the App.
                own = subject.removeprefix(_TAG_SUBJECT)
                named[subject, unit] |= {
                    cell[3] for cell in cells if cell[3] and cell[3] != own
                }
                named[subject, unit] |= set(
                    commits.get(unit, {}).get(shas.get(unit, ""), ())
                )
                verdicts[stage].append((at, subject, unit, green))

    releases = {
        stage: [
            (at, unit, frozenset(named[subject, unit]), green)
            for at, subject, unit, green in found
            if named[subject, unit]
        ]
        for stage, found in verdicts.items()
    }
    escaped = _escapes(releases)
    totals: dict[str, tuple[int, int]] = defaultdict(lambda: (0, 0))
    for (stage, _), (count, reached) in escaped.items():
        totals[stage] = (totals[stage][0] + count, totals[stage][1] + reached)
    stage_runs = {
        stage: len({item.run_id for item in items})
        for (stage, unit, check), items in seen.items()
        if (unit, check) == (ALL, ALL)
    }
    short = {stage: runs for stage, runs in stage_runs.items() if runs < min_runs}
    rows = []
    for (stage, unit, check), items in seen.items():
        if stage in short:
            continue
        count, reached = (
            totals[stage]
            if unit == ALL
            else escaped.get((stage, unit), (0, 0))
            if check == ALL
            else (0, 0)
        )
        rows.append(
            Row(stage, unit, check, escapes=count, reached=reached, **_numbers(items))
        )
    rows.sort(
        key=lambda row: (
            LEDGER_ENVS.index(row.stage),
            (row.unit != ALL, row.unit != NO_UNIT, row.unit),
            (row.check != ALL, row.check),
        )
    )
    return Board(
        at=now,
        tip=tip,
        window_days=window_days,
        min_runs=min_runs,
        attempts=attempts,
        newest=newest,
        oldest=oldest,
        rows=tuple(rows),
        short=dict(sorted(short.items(), key=lambda item: LEDGER_ENVS.index(item[0]))),
        cancelled=cancelled,
        partial=partial,
        environment=environment,
        no_record=no_record,
        no_record_failed=dict(sorted(no_record_failed.items())),
    )


def _rate(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.0f}% {part}/{whole}" if whole else "-"


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def render(board: Board) -> list[str]:
    """The board as text lines: the state of the ledger, then one line for each row."""
    age = board.age_hours
    state = (
        "no entry"
        if age is None
        else f"runs created from {board.oldest}, newest entry {board.newest} "
        f"({age:.1f} h old)"
        + (f" STALE: older than {STALE_HOURS:g} h" if board.stale else "")
    )
    failed = ", ".join(
        f"{workflow} {count}" for workflow, count in board.no_record_failed.items()
    )
    lines = [
        f"delivery board: ledger {board.tip[:7] or '-'}, {board.attempts} run attempts "
        f"in a window of {board.window_days} days, {state}",
        f"not counted: {board.cancelled} cancelled, {board.partial} runs of one phase, "
        f"{board.environment} stopped by the environment "
        f"({', '.join(sorted(ENVIRONMENT_CHECKS))}), "
        f"{board.no_record} with no stage record"
        + (f" (failed with none: {failed})" if failed else ""),
    ]
    table = [
        (
            "stage",
            "unit",
            "check",
            "runs",
            "pass",
            "first",
            "false-red",
            "escape",
            "s-p50",
            "s-p90",
            "queue-p50",
            "queue-p90",
        )  # fmt: skip
    ]
    for row in board.rows:
        table.append(
            (
                row.stage,
                row.unit,
                row.check,
                str(row.runs),
                _rate(row.passed, row.runs),
                _rate(row.first_passed, row.first_runs),
                _rate(row.false_reds, row.reds),
                _rate(row.escapes, row.reached),
                _number(row.seconds_p50),
                _number(row.seconds_p90),
                _number(row.queue_p50),
                _number(row.queue_p90),
            )
        )
    if board.rows:
        widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
        lines.append("")
        lines += [
            "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()
            for line in table
        ]
    lines += [
        f"{stage}: {runs} runs, fewer than {board.min_runs}: no rates"
        for stage, runs in board.short.items()
    ]
    return lines


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done.stdout.strip()


def tag_commits(source: str, cwd: Path = ROOT) -> dict[str, tuple[str, ...]]:
    """Commit to its tags in the repository ``source``: one ``git ls-remote``, no API call."""
    commits: dict[str, str] = {}
    for line in _git(cwd, "ls-remote", "--tags", source).splitlines():
        sha, _, ref = line.partition("\t")
        tag = ref.removeprefix("refs/tags/")
        # ``<tag>^{}`` is the commit of an annotated tag; it follows the tag object.
        if tag.endswith("^{}"):
            commits[tag.removesuffix("^{}")] = sha
        else:
            commits.setdefault(tag, sha)
    found: dict[str, list[str]] = defaultdict(list)
    for tag, sha in sorted(commits.items()):
        found[sha].append(tag)
    return {sha: tuple(tags) for sha, tags in found.items()}


def release_commits(
    root: Path, entries: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, dict[str, tuple[str, ...]]], int, list[str]]:
    """The tags of each App that a Preview run names: (App id to commits, reads, failed Apps).

    The repository of an App is its row of ``harness/apps.yaml``; the address is the
    ``source`` of that repository in ``harness/repos.yaml``.
    """
    apps = sorted(
        {
            match["app"]
            for entry in entries
            for item in entry.get("records") or ()
            for unit in item["record"].get("units") or ()
            if (match := _PREVIEW_APP.match(str(unit)))
        }
    )
    if not apps:
        return {}, 0, []
    repository = {
        row.id: row.repository for row in load_app_rows(root / "harness" / "apps.yaml")
    }
    sources = {
        str(repo.get("id")): str(repo.get("source") or "")
        for repo in load_manifest(root / "harness" / "repos.yaml").get("repositories")
        or ()
    }
    found: dict[str, dict[str, tuple[str, ...]]] = {}
    reads, failed = 0, []
    for app in apps:
        source = sources.get(repository.get(app, ""), "")
        if not source:
            failed.append(app)
            continue
        reads += 1
        try:
            found[app] = tag_commits(source, root)
        except (OSError, subprocess.SubprocessError):
            failed.append(app)
    return found, reads, failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.harness board",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="read the local copy of the ledger branch and no tag list",
    )
    parser.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    parser.add_argument("--min-runs", type=int, default=MIN_RUNS)
    parser.add_argument("--stage", help="print the rows of this stage only")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    root, now = args.root.resolve(), _now()
    window = read_window(
        root,
        now - timedelta(days=args.window_days),
        fetch=not args.offline,
        lazy=not args.offline,
    )
    entries, notes, reads = window.entries, list(window.notes), window.git_reads
    if not entries:
        print(
            f"no delivery ledger entry of the last {args.window_days} days at {TRACKING}",
            *(f"note: {note}" for note in notes),
            sep="\n",
            file=sys.stderr,
        )
        return 1
    commits: dict[str, dict[str, tuple[str, ...]]] = {}
    if not args.offline:
        try:
            commits, tag_reads, failed = release_commits(root, entries)
        except (OSError, ValueError) as exc:
            notes.append(f"no App table ({type(exc).__name__}): no Preview escape rate")
        else:
            reads += tag_reads
            if failed:
                notes.append(
                    f"no tag list of {', '.join(failed)}: no Preview escape rate"
                )
    board = build(
        entries,
        now=now,
        tip=window.tip,
        window_days=args.window_days,
        min_runs=args.min_runs,
        release_commits=commits,
    )
    if args.stage:
        board = replace(
            board, rows=tuple(row for row in board.rows if row.stage == args.stage)
        )
    counts = {"api_calls": 0, "artifact_downloads": 0, "git_reads": reads}
    if args.json_output:
        payload = {
            **asdict(board),
            "at": board.at.isoformat(),
            "age_hours": board.age_hours,
            "stale": board.stale,
            **counts,
            "notes": notes,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    lines = render(board)
    lines.insert(1, f"API calls: 0; artifact downloads: 0; git reads: {reads}")
    print("\n".join([*lines, *(f"note: {note}" for note in notes)]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
