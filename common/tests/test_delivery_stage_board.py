"""The delivery board over the ledger: six numbers for each stage, unit and check (#2518 slice 1.2).

The entries have the shape of the ledger entries of 2026-12-17, cut to the fields that the
board reads. The production replay is the promotion of one release tag that was red two
times and green after two merged fixes (runs 50001380734, 50003136374 and 50006248273).
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from common.core import harness_cli
from common.delivery import board as db
from common.delivery import ledger as dl

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
PREVIEW, STAGING, PROD = (
    "preview.runtime",
    "staging.release_validation",
    "prod.release_integrity",
)
FR = "finance_report/app"
BACKEND = "digest:finance_report/app:ghcr.io/o/finance_report-backend"
SHA = "2fc1a821f873f7297758e177c640ba90151d8ce0"


def _check(name: str, ok: bool = True, seconds: float = 1.0, detail: str = "") -> dict:
    return {
        "name": name,
        "ok": ok,
        "skipped": False,
        "seconds": seconds,
        "detail": detail,
    }


def _record(
    env: str,
    phase: str,
    subject: str,
    checks: list[dict],
    *,
    start: str = "08:00:00",
    end: str = "08:01:00",
    units: tuple[str, ...] = (),
    fresh: bool = True,
) -> dict:
    return {
        "fresh": fresh,
        "record": {
            "env": env,
            "phase": phase,
            "subject": subject,
            "verdict": "pass" if all(c["ok"] for c in checks) else "fail",
            "checks": checks,
            "units": list(units),
            "started_at": f"2026-12-17T{start}Z",
            "finished_at": f"2026-12-17T{end}Z",
        },
    }


def _entry(
    run_id: int,
    records: list[dict],
    *,
    attempt: int = 1,
    conclusion: str = "",
    at: str = "08:10:00",
    queue: float | None = 2.0,
    job_queues: tuple[float, ...] = (2.0,),
    complete: bool = True,
    workflow: str = "reconcile-iac-inputs.yml",
    head: str = "a73288c7",
) -> dict:
    green = all(r["record"]["verdict"] == "pass" for r in records)
    return {
        "schema": dl.SCHEMA,
        "workflow": workflow,
        "run_id": run_id,
        "run_attempt": attempt,
        "head_branch": "main",
        "head_sha": head,
        "conclusion": conclusion or ("success" if green else "failure"),
        "run_created_at": f"2026-12-17T{at}Z",
        "started_at": f"2026-12-17T{at}Z",
        "finished_at": f"2026-12-17T{at}Z",
        "queue_seconds": queue,
        "jobs": [
            {
                "name": f"job {i}",
                "conclusion": "success",
                "fresh": True,
                "queue_seconds": q,
                "seconds": 60.0,
            }
            for i, q in enumerate(job_queues)
        ],
        "records": records,
        "records_complete": complete,
    }


def _train(
    run_id: int,
    tag: str,
    *,
    env: str = STAGING,
    red: str = "",
    release: str = "v0.3.63",
    digest: str = "sha256:aa",
    **entry,
) -> dict:
    """One train attempt of ``tag``. ``red`` names the phase that fails."""
    slot = "staging_gate" if env == STAGING else "prod_gate"
    subject = f"tag:{tag}"
    records = [_record(env, "pre", subject, [_check("contract", red != "pre")])]
    if red != "pre":
        deploy = _check(f"{env.split('.')[0]}:{FR}", red != "operation", 90.0)
        marker = [_check("production_marker")] if env == PROD and not red else []
        records.append(
            _record(
                env,
                "operation",
                subject,
                [deploy, _check(BACKEND, detail=digest), *marker],
            )
        )
    if red not in ("pre", "operation"):
        gate = _check(
            f"{FR}:{slot}",
            red != "post",
            200.0,
            f"[{release}] "
            + (
                "failed=[core_e2e]; E AssertionError"
                if red == "post"
                else f"{slot} passed"
            ),
        )
        records.append(
            _record(env, "post", subject, [gate], start="08:02:00", end="08:06:00")
        )
    return _entry(run_id, records, **entry)


def _preview(
    run_id: int,
    sha: str = SHA,
    *,
    ok: bool = True,
    app: str = "finance_report",
    **entry,
) -> dict:
    checks = [
        _check("deploy", seconds=60.0),
        _check("preview_gate", ok, 200.0),
        _check("teardown"),
    ]
    record = _record(
        PREVIEW,
        "post",
        f"sha:{sha}",
        checks,
        units=(f"app:{app}@{sha}", "sdk:4.16.9"),
    )
    return _entry(run_id, [record], workflow="deploy.yml", **entry)


def _rows(entries: list[dict], **options) -> dict[tuple[str, str, str], db.Row]:
    options.setdefault("min_runs", 1)
    options.setdefault("now", NOW)
    return {(r.stage, r.unit, r.check): r for r in db.build(entries, **options).rows}


def test_a_stage_row_counts_each_run_by_its_newest_attempt_and_by_its_first() -> None:
    entries = [
        _train(1, "v1", red="operation", at="08:10:00"),
        _train(1, "v1", attempt=2, at="08:30:00"),
        _train(2, "v2", at="09:00:00"),
        _train(3, "v3", red="post", at="10:00:00"),
    ]
    stage = _rows(entries)[STAGING, "*", "*"]
    assert (stage.runs, stage.passed) == (3, 2)
    assert (stage.first_runs, stage.first_passed) == (3, 1)
    assert (stage.reds, stage.false_reds) == (2, 1)


def test_a_first_attempt_that_the_ledger_lacks_is_in_no_first_attempt_rate() -> None:
    stage = _rows([_train(1, "v1", attempt=2), _train(2, "v2")])[STAGING, "*", "*"]
    assert (stage.runs, stage.passed) == (2, 2)
    assert (stage.first_runs, stage.first_passed) == (1, 1)


def test_a_red_is_false_only_with_a_later_green_and_nothing_changed() -> None:
    same = [_train(1, "v1", red="post"), _train(1, "v1", attempt=2, at="08:30:00")]
    assert _rows(same)[STAGING, "*", "*"].false_reds == 1
    # A dispatch runs the workflow of ``main``: a commit between the two runs can be the fix.
    fixed = [same[0], _train(2, "v1", at="08:30:00", head="5a6bb9bf")]
    assert _rows(fixed)[STAGING, "*", "*"].false_reds == 0
    # The image of the tag moved between the attempts: the green proves nothing of the red.
    moved = [same[0], _train(1, "v1", attempt=2, at="08:30:00", digest="sha256:bb")]
    assert _rows(moved)[STAGING, "*", "*"].false_reds == 0
    other = [same[0], _train(2, "v2", at="08:30:00")]
    assert _rows(other)[STAGING, "*", "*"].false_reds == 0
    earlier = [
        _train(1, "v1", at="08:00:00"),
        _train(2, "v1", red="post", at="08:30:00"),
    ]
    assert _rows(earlier)[STAGING, "*", "*"].false_reds == 0


def test_the_reds_of_a_promotion_that_two_merged_fixes_turned_green_are_true() -> None:
    """Each red run had the workflow commit of ``main`` before the fix of its failure."""
    entries = [
        _train(50001380734, "v4.10.39", env=PROD, red="pre", at="07:30:00"),
        _train(
            50003136374, "v4.10.39", env=PROD, red="operation", at="07:45:00",
            head="5a6bb9bf",
        ),
        _train(50006248273, "v4.10.39", env=PROD, at="08:10:00", head="e536efb7"),
    ]  # fmt: skip
    stage = _rows(entries)[PROD, "*", "*"]
    assert (stage.runs, stage.passed, stage.first_passed) == (3, 1, 1)
    assert (stage.reds, stage.false_reds) == (2, 0)


def test_a_green_that_lacks_a_digest_of_the_red_still_turns_it_false() -> None:
    """A rerun that carries the deploy names no image again; a red before the deploy names none."""
    red = _train(1, "v1", red="post")
    green = _train(1, "v1", attempt=2, at="08:30:00")
    green["records"][1]["record"]["checks"] = [_check(f"staging:{FR}", seconds=90.0)]
    assert _rows([red, green])[STAGING, "*", "*"].false_reds == 1
    early = [_train(2, "v2", red="pre"), _train(2, "v2", attempt=2, at="08:30:00")]
    assert _rows(early)[STAGING, "*", "*"].false_reds == 1


def test_a_cancelled_attempt_and_a_run_of_one_phase_are_in_no_rate() -> None:
    pre_only = _entry(8, [_record(PROD, "pre", "tag:v1", [_check("contract")])])
    stopped = _entry(
        9, [_record(PROD, "pre", "tag:v1", [_check("contract")])], conclusion="failure"
    )
    board = db.build(
        [_train(7, "v1", conclusion="cancelled"), pre_only, stopped],
        min_runs=1,
        now=NOW,
    )
    rows = {(r.stage, r.unit, r.check): r for r in board.rows}
    assert rows.keys() >= {(PROD, "*", "*")} and (STAGING, "*", "*") not in rows
    # The run that passed ``pre`` and then failed is red; the run of ``pre`` alone is not a run.
    assert (rows[PROD, "*", "*"].runs, rows[PROD, "*", "*"].passed) == (1, 0)
    assert (board.cancelled, board.partial) == (1, 1)


def test_a_run_that_timed_out_before_its_last_step_is_a_red_run() -> None:
    pre = _record(STAGING, "pre", "tag:v1", [_check("contract")])
    stage = _rows([_entry(1, [pre], conclusion="timed_out")])[STAGING, "*", "*"]
    assert (stage.runs, stage.passed) == (1, 0)


def test_a_red_record_of_a_run_that_ended_green_is_a_red_stage() -> None:
    """A step that may fail keeps the run green; the record still holds the red verdict."""
    stage = _rows([_train(1, "v1", red="post", conclusion="success")])[
        STAGING, "*", "*"
    ]
    assert (stage.runs, stage.passed) == (1, 0)


def test_an_attempt_with_no_stage_record_has_no_stage() -> None:
    board = db.build(
        [_entry(5, [], conclusion="success", workflow="ops-checks.yml")], now=NOW
    )
    assert (board.rows, board.no_record) == ((), 1)
    assert board.no_record_failed == {}


def test_the_failed_runs_with_no_record_are_counted_for_each_workflow() -> None:
    """The ledger cannot tell the stage of such a run, so no rate holds it; the header does."""
    entries = [
        _entry(1, [], conclusion="failure", workflow="deploy.yml"),
        _entry(2, [], conclusion="failure", workflow="deploy.yml"),
        _entry(3, [], conclusion="timed_out"),
        _entry(4, [], conclusion="success"),
        _entry(5, [], conclusion="cancelled"),
    ]
    board = db.build(entries, now=NOW)
    assert (board.cancelled, board.no_record) == (1, 4)
    assert board.no_record_failed == {"deploy.yml": 2, "reconcile-iac-inputs.yml": 1}
    assert db.render(board)[1] == (
        "not counted: 1 cancelled, 0 runs of one phase, 0 stopped by the environment "
        "(app_provisioned, host_admission, origin_reachable), 4 with no stage record "
        "(failed with none: deploy.yml 2, reconcile-iac-inputs.yml 1)"
    )


def test_an_attempt_whose_records_a_rerun_replaced_is_judged_by_its_conclusion() -> (
    None
):
    first = _train(1, "v1", conclusion="failure", complete=False)
    rows = _rows([first, _train(1, "v1", attempt=2, at="08:30:00")])
    stage = rows[STAGING, "*", "*"]
    assert (stage.runs, stage.first_runs, stage.first_passed) == (1, 1, 0)
    # The kept records are not those of the first attempt: they give no unit or check verdict.
    assert (
        rows[STAGING, FR, "staging_gate"].first_runs,
        rows[STAGING, FR, "*"].first_runs,
    ) == (0, 0)


def test_a_check_name_gives_its_unit_and_its_check() -> None:
    subject = "tag:v1"
    operation = _record(
        STAGING,
        "operation",
        subject,
        [
            _check("hook_env"),
            _check("staging:platform/redis,platform/s3", seconds=300.0),
            _check(f"staging:{FR}", seconds=90.0),
            _check(BACKEND, detail="sha256:aa"),
            _check("todo_v4_16/app:smoke#4.16.9", detail="[v4.16.9] smoke passed"),
            {**_check("todo_v4_16/app:public_ingress", False), "skipped": True},
        ],
    )
    post = _record(
        STAGING,
        "post",
        subject,
        [_check("todo_v4_16/app:smoke#4.16.9", detail="[v4.16.9]")],
    )
    rows = _rows([_entry(1, [operation, post])])
    assert {key[1:] for key in rows} == {
        ("*", "*"),
        ("-", "*"),
        ("-", "hook_env"),
        ("platform/redis", "*"),
        ("platform/redis", "deploy"),
        ("platform/s3", "*"),
        ("platform/s3", "deploy"),
        (FR, "*"),
        (FR, "deploy"),
        ("todo_v4_16/app", "*"),
        ("todo_v4_16/app", "smoke"),
    }
    # A check that two records of one attempt repeat is one verdict.
    assert rows[STAGING, "todo_v4_16/app", "smoke"].runs == 1
    # The seconds of a deploy row for several units belong to none of them.
    assert rows[STAGING, "platform/redis", "deploy"].seconds_p50 is None
    assert rows[STAGING, FR, "deploy"].seconds_p50 == 90.0


def test_a_unit_that_was_not_deployed_again_has_no_verdict() -> None:
    carried = _check(f"{FR}:hash_skip", detail="[v0.3.61] unchanged config/image hash")
    staging = _entry(1, [_record(STAGING, "post", "tag:v1", [carried])])
    red = _train(11, "v1", env=PROD, release="v0.3.61", red="post", at="09:00:00")
    rows = _rows([staging, red])
    assert [key for key in rows if key[0] == STAGING] == [(STAGING, "*", "*")]
    # The release was not judged at Staging in this run, so it is no escape of Staging.
    assert rows[STAGING, "*", "*"].reached == 0


def test_the_later_record_of_an_attempt_gives_the_verdict_of_a_repeated_check() -> None:
    smoke = "todo_v4_16/app:smoke#4.16.9"
    operation = _record(STAGING, "operation", "tag:v1", [_check(smoke, False)])
    post = _record(STAGING, "post", "tag:v1", [_check(smoke)])
    rows = _rows([_entry(1, [operation, post], conclusion="success")])
    assert rows[STAGING, "todo_v4_16/app", "smoke"].passed == 1


def test_a_red_that_a_rerun_carries_is_one_red() -> None:
    first = _train(1, "v1", red="post")
    first["records"][1]["record"]["checks"].append(
        _check("staging:truealpha/app", False)
    )
    second = _train(1, "v1", red="post", attempt=2, at="08:30:00")
    second["records"][1] = {**first["records"][1], "fresh": False}
    rows = _rows([first, second])
    assert rows[STAGING, "truealpha/app", "deploy"].reds == 1
    assert rows[STAGING, "truealpha/app", "*"].reds == 1
    assert rows[STAGING, FR, "staging_gate"].reds == 2
    # The unit ran one check again in the rerun, so the rerun is a second red of the unit.
    assert rows[STAGING, FR, "*"].reds == 2


def test_a_preview_check_belongs_to_the_app_of_its_record() -> None:
    rows = _rows([_preview(1), _preview(2, ok=False, at="09:00:00")])
    gate = rows[PREVIEW, "finance_report", "preview_gate"]
    assert (gate.runs, gate.passed, gate.seconds_p50) == (2, 1, 200.0)
    assert rows[PREVIEW, "finance_report", "*"].passed == 1


def test_a_preview_gate_that_did_not_run_has_no_verdict() -> None:
    """The Preview writer names a gate that it did not start as a failed ``not run`` check."""
    stopped = _preview(2, at="09:00:00")
    checks = stopped["records"][0]["record"]["checks"]
    checks[0] = _check("deploy", False, 30.0, "exit 1")
    checks[1] = _check("preview_gate", False, 0.0, "not run")
    stopped["records"][0]["record"]["verdict"] = "fail"
    stopped["conclusion"] = "failure"
    rows = _rows([_preview(1), stopped])
    gate = rows[PREVIEW, "finance_report", "preview_gate"]
    assert (gate.runs, gate.passed, gate.reds, gate.samples) == (1, 1, 0, 1)
    # The deploy failed, so the unit and the stage are red.
    assert (
        rows[PREVIEW, "finance_report", "*"].passed,
        rows[PREVIEW, "*", "*"].passed,
    ) == (
        1,
        1,
    )
    assert rows[PREVIEW, "finance_report", "deploy"].reds == 1


def test_a_check_with_no_measured_seconds_gives_no_sample() -> None:
    entry = _preview(1)
    entry["records"][0]["record"]["checks"][2]["seconds"] = 0.0
    teardown = _rows([entry])[PREVIEW, "finance_report", "teardown"]
    assert (teardown.runs, teardown.samples, teardown.seconds_p50) == (1, 0, None)


def test_a_unit_is_red_only_by_its_own_checks() -> None:
    red_gate = _train(1, "v1", red="post")
    red_gate["records"][1]["record"]["checks"].append(_check("staging:truealpha/app"))
    rows = _rows([red_gate])
    assert rows[STAGING, FR, "*"].passed == 0
    assert rows[STAGING, "truealpha/app", "*"].passed == 1
    assert rows[STAGING, FR, "staging_gate"].reds == 1


def test_seconds_are_of_the_work_of_the_attempt_and_queue_seconds_of_its_waits() -> (
    None
):
    first = _train(1, "v1", red="post", queue=362.0, job_queues=(2.0, 3.0, 265.0))
    second = _train(1, "v1", attempt=2, at="08:30:00", queue=4.0, job_queues=(4.0,))
    for carried in second["records"][:2]:
        carried["fresh"] = False
    rows = _rows([first, second])
    stage = rows[STAGING, "*", "*"]
    # The first job waits inside the wait of the run: 362 + 3 + 265, and 4.
    assert (stage.queue_p50, stage.queue_p90) == (4.0, 630.0)
    # The first attempt worked 08:00:00 to 08:01:00 and 08:02:00 to 08:06:00; only ``post``
    # ran in the second.
    assert (stage.seconds_p50, stage.seconds_p90) == (240.0, 300.0)
    # The seconds of a unit are the sum of its checks: the deploy and the gate.
    assert rows[STAGING, FR, "*"].seconds_p90 == 290.0
    # The rerun carried the deploy verdict and did not run it again.
    assert (rows[STAGING, FR, "deploy"].runs, rows[STAGING, FR, "deploy"].samples) == (
        1,
        1,
    )
    assert rows[STAGING, FR, "staging_gate"].samples == 2
    assert rows[STAGING, FR, "staging_gate"].queue_p50 is None


def test_the_wait_between_two_jobs_is_queue_and_not_work() -> None:
    """The promotion of run 49517422207: 12 s of ``pre``, a wait of 2138 s for the approval,
    and two records of 694 s and 692 s that overlap."""
    subject = "tag:v4.10.23"
    records = [
        _record(PROD, "pre", subject, [_check("contract")], start="10:20:37", end="10:20:49"),
        _record(
            PROD, "operation", subject, [_check("production_marker")],
            start="10:57:48", end="11:09:22",
        ),
        _record(PROD, "post", subject, [_check("contract")], start="10:57:50", end="11:09:22"),
    ]  # fmt: skip
    entry = _entry(49517422207, records, queue=3.0, job_queues=(1.0, 2138.0, 1.0))
    stage = _rows([entry], now=datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc))[
        PROD, "*", "*"
    ]
    assert (stage.seconds_p50, stage.queue_p50) == (706.0, 2142.0)


def test_a_record_that_ends_inside_another_adds_no_seconds() -> None:
    records = [
        _record(PROD, "operation", "tag:v1", [_check("production_marker")], end="08:10:00"),
        _record(PROD, "post", "tag:v1", [_check("contract")], start="08:02:00", end="08:05:00"),
    ]  # fmt: skip
    assert _rows([_entry(1, records)])[PROD, "*", "*"].seconds_p50 == 600.0


def test_a_run_with_no_measured_wait_has_no_queue_seconds() -> None:
    assert _rows([_train(1, "v1", queue=None)])[STAGING, "*", "*"].queue_p50 is None


def test_an_escape_is_a_release_green_at_one_stage_and_red_first_at_the_next() -> None:
    entries = [
        _train(1, "v1", release="v0.3.61", at="06:00:00"),
        _train(2, "v2", release="v0.3.62", at="06:30:00"),
        _train(3, "v3", release="v0.3.63", at="07:00:00"),
        _train(11, "v1", env=PROD, release="v0.3.61", red="post", at="07:10:00"),
        _train(12, "v1", env=PROD, release="v0.3.61", at="07:40:00"),
        _train(13, "v2", env=PROD, release="v0.3.62", at="08:00:00"),
    ]
    rows = _rows(entries)
    # v0.3.63 did not reach production, so it is in no escape rate.
    assert (rows[STAGING, FR, "*"].escapes, rows[STAGING, FR, "*"].reached) == (1, 2)
    assert (rows[STAGING, "*", "*"].escapes, rows[STAGING, "*", "*"].reached) == (1, 2)
    assert rows[PROD, FR, "*"].reached == 0


def test_a_release_that_was_not_green_at_the_stage_is_no_escape() -> None:
    entries = [
        _train(1, "v1", release="v0.3.61", red="post"),
        _train(11, "v1", env=PROD, release="v0.3.61", red="post", at="09:00:00"),
    ]
    assert _rows(entries)[STAGING, FR, "*"].reached == 0


def test_a_first_red_that_names_no_release_is_still_the_first_attempt_there() -> None:
    """The deploy of the first promotion failed, so no check named the App release. The pins
    of a release tag do not change: the second attempt of the tag names it for both."""
    staging = _train(1, "v1", release="v0.3.61", at="06:00:00")
    red = _train(11, "v1", env=PROD, red="operation", at="07:00:00")
    green = _train(11, "v1", env=PROD, release="v0.3.61", attempt=2, at="07:30:00")
    unit = _rows([staging, red, green])[STAGING, FR, "*"]
    assert (unit.escapes, unit.reached) == (1, 1)
    # The Staging attempt of the tag names the release too, so a promotion that was not
    # tried again is still an escape.
    alone = _rows([staging, red])[STAGING, FR, "*"]
    assert (alone.escapes, alone.reached) == (1, 1)
    # With no attempt of the tag that names a release, the unit is in no escape rate.
    silent = _train(1, "v1", release="", at="06:00:00")
    assert _rows([silent, red])[STAGING, FR, "*"].reached == 0


def test_a_release_is_named_by_the_attempts_of_its_own_subject_only() -> None:
    """The red promotion of one tag is not the first attempt of the release of another tag."""
    entries = [
        _train(1, "v1", release="v0.3.61", at="06:00:00"),
        _train(2, "v2", release="v0.3.62", at="06:10:00"),
        _train(11, "v1", env=PROD, red="operation", at="07:00:00"),
        _train(12, "v2", env=PROD, release="v0.3.62", at="07:30:00"),
    ]
    unit = _rows(entries)[STAGING, FR, "*"]
    assert (unit.escapes, unit.reached) == (1, 2)


def test_the_first_attempt_at_the_next_stage_is_the_earliest_one() -> None:
    """The ledger gives its entries in path order, which is not the order of time."""
    entries = [
        _train(1, "v1", release="v0.3.61", at="06:00:00"),
        _train(12, "v1", env=PROD, release="v0.3.61", at="07:40:00"),
        _train(11, "v1", env=PROD, release="v0.3.61", red="post", at="07:10:00"),
    ]
    unit = _rows(entries)[STAGING, FR, "*"]
    assert (unit.escapes, unit.reached) == (1, 1)


def test_the_release_of_the_train_in_a_detail_is_not_the_release_of_the_app() -> None:
    """A smoke prover that gives no result gets the release of the train as its version. It
    is not a second release of the App: the App reached production one time."""
    train = "v4.10.39"
    entries = [
        _train(1, train, release=train, red="post", at="06:00:00"),
        _train(1, train, release="v0.3.61", attempt=2, at="06:30:00"),
        _train(11, train, env=PROD, release=train, red="post", at="07:00:00"),
        _train(11, train, env=PROD, release="v0.3.61", attempt=2, at="07:30:00"),
    ]
    unit = _rows(entries)[STAGING, FR, "*"]
    assert (unit.escapes, unit.reached) == (1, 1)


def test_a_preview_release_is_judged_by_the_units_of_its_own_app() -> None:
    staging = _train(2, "v1", at="07:00:00")
    staging["records"][2]["record"]["checks"].append(
        _check("truealpha/app:staging_gate", False, detail="[v0.3.63] failed")
    )
    rows = _rows(
        [_preview(1, at="06:00:00"), staging],
        release_commits={"finance_report": {SHA: ("v0.3.63",)}},
    )
    unit = rows[PREVIEW, "finance_report", "*"]
    assert (unit.escapes, unit.reached) == (0, 1)


def test_a_preview_commit_is_linked_to_staging_by_the_commit_of_the_release_tag() -> (
    None
):
    entries = [_preview(1, at="06:00:00"), _train(2, "v1", red="post", at="07:00:00")]
    assert _rows(entries)[PREVIEW, "finance_report", "*"].reached == 0
    linked = _rows(entries, release_commits={"finance_report": {SHA: ("v0.3.63",)}})
    unit = linked[PREVIEW, "finance_report", "*"]
    assert (unit.escapes, unit.reached) == (1, 1)
    assert (linked[PREVIEW, "*", "*"].escapes, linked[PREVIEW, "*", "*"].reached) == (
        1,
        1,
    )


def test_a_preview_release_escapes_when_one_unit_of_its_app_is_red_at_staging() -> None:
    staging = _train(2, "v1", at="07:00:00")
    staging["records"][2]["record"]["checks"].append(
        _check("finance_report/worker:staging_gate", False, detail="[v0.3.63] failed")
    )
    rows = _rows(
        [_preview(1, at="06:00:00"), staging],
        release_commits={"finance_report": {SHA: ("v0.3.63",)}},
    )
    unit = rows[PREVIEW, "finance_report", "*"]
    assert (unit.escapes, unit.reached) == (1, 1)


def test_a_stage_with_too_few_runs_prints_its_count_and_no_rate() -> None:
    entries = [_train(n, f"v{n}", at=f"08:{n:02d}:00") for n in range(1, 4)]
    board = db.build([*entries, _preview(9)], min_runs=3, now=NOW)
    assert {r.stage for r in board.rows} == {STAGING}
    assert board.short == {PREVIEW: 1}
    text = "\n".join(db.render(board))
    assert f"{PREVIEW}: 1 runs, fewer than 3: no rates" in text
    assert "100% 3/3" in text


def test_the_text_names_each_number_of_a_row() -> None:
    entries = [
        _train(1, "v1", red="post", queue=362.0),
        _train(1, "v1", attempt=2, at="08:30:00"),
        _train(11, "v1", env=PROD, red="post", at="08:50:00"),
    ]
    lines = db.render(db.build(entries, min_runs=1, now=NOW))
    header = next(line for line in lines if line.startswith("stage"))
    assert header.split() == [
        "stage", "unit", "check", "runs", "pass", "first", "false-red", "escape",
        "s-p50", "s-p90", "queue-p50", "queue-p90",
    ]  # fmt: skip
    stage = next(line for line in lines if line.startswith(f"{STAGING} "))
    assert stage.split()[1:] == [
        "*", "*", "1", "100%", "1/1", "0%", "0/1", "100%", "1/1", "100%", "1/1",
        "300", "300", "2", "362",
    ]  # fmt: skip
    gate = next(line for line in lines if "staging_gate" in line)
    assert gate.split()[-4:] == ["200", "200", "-", "-"]


def test_the_newest_entry_gives_the_age_of_the_ledger() -> None:
    fresh = db.build([_train(1, "v1", at="08:10:00")], now=NOW, tip="9cb12d4478f8")
    assert db.render(fresh)[0] == (
        "delivery board: ledger 9cb12d4, 1 run attempts in a window of 14 days, "
        "runs created from 2026-12-17T08:10:00Z, newest entry 2026-12-17T08:10:00Z "
        "(0.8 h old)"
    )
    assert not fresh.stale
    late = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
    stale = db.build([_train(1, "v1", at="08:10:00")], now=late)
    assert db.render(stale)[0].endswith("(11.8 h old) STALE: older than 8 h")
    assert stale.stale


def test_the_header_names_the_oldest_run_that_the_ledger_holds() -> None:
    """A ledger that a harvest still fills covers less than the window."""
    entries = [_train(1, "v1", at="06:00:00"), _train(2, "v2", at="08:10:00")]
    board = db.build(entries, now=NOW)
    assert board.oldest == "2026-12-17T06:00:00Z"
    assert "runs created from 2026-12-17T06:00:00Z," in db.render(board)[0]
    # The entries come in path order: the newest one is not the last one read.
    assert db.build(entries[::-1], now=NOW).newest == "2026-12-17T08:10:00Z"


def test_an_entry_before_the_window_is_not_counted() -> None:
    old = _train(1, "v1")
    old["run_created_at"] = "2026-12-01T08:00:00Z"
    board = db.build([old, _train(2, "v2")], min_runs=1, now=NOW)
    assert board.attempts == 1


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A clone of a remote whose ledger branch holds two attempts of one train."""
    remote, clone = tmp_path / "remote.git", tmp_path / "clone"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(remote))
    _git(tmp_path, "clone", "--quiet", str(remote), str(clone))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        _git(clone, "config", key, value)
    (clone / "README.md").write_text("main\n", encoding="utf-8")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "--quiet", "-m", "main")
    _git(clone, "push", "--quiet", "origin", "HEAD:main")
    entries = [_train(1, "v1", red="post"), _train(1, "v1", attempt=2, at="08:30:00")]
    dl.publish(
        clone,
        {
            dl.entry_path(
                e["workflow"], e["run_created_at"], e["run_id"], e["run_attempt"]
            ): e
            for e in entries
        },
        tip=None,
    )
    return clone


def test_read_entries_keeps_the_months_of_the_window(checkout: Path) -> None:
    tip = dl.ledger_tip(checkout)
    assert len(list(dl.read_entries(checkout, tip))) == 2
    january = datetime(2027, 1, 20, tzinfo=timezone.utc)
    assert list(dl.read_entries(checkout, tip, since=january)) == []


def test_the_command_reads_the_ledger_with_no_api_call(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("the board made an HTTP call")

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    monkeypatch.setattr(db, "_now", lambda: NOW)
    code = harness_cli.main(["board", "--root", str(checkout), "--min-runs", "1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "API calls: 0; artifact downloads: 0; git reads: 1" in out
    assert f"{STAGING} " in out and "staging_gate" in out
    code = harness_cli.main(["board", "--root", str(checkout), "--offline", "--json"])
    board = json.loads(capsys.readouterr().out)
    assert (code, board["attempts"], board["api_calls"]) == (0, 2, 0)
    assert board["short"] == {STAGING: 1}
    # The newest entry ended at 08:30:00, half an hour before ``NOW``.
    assert (board["age_hours"], board["stale"]) == (0.5, False)


def test_the_command_prints_the_rows_of_one_stage(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(db, "_now", lambda: NOW)
    base = ["board", "--root", str(checkout), "--offline", "--min-runs", "1"]
    assert harness_cli.main([*base, "--stage", STAGING]) == 0
    assert f"\n{STAGING} " in capsys.readouterr().out
    assert harness_cli.main([*base, "--stage", PROD]) == 0
    assert f"\n{STAGING} " not in capsys.readouterr().out


def test_each_git_call_of_the_command_can_ask_no_question(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A git call that waits for a password would hold the command: the terminal prompt is off."""
    real, calls = subprocess.run, []

    def spy(argv, **options):
        calls.append((argv[1], (options.get("env") or {}).get("GIT_TERMINAL_PROMPT")))
        return real(argv, **options)

    monkeypatch.setattr(subprocess, "run", spy)
    monkeypatch.setattr(db, "_now", lambda: NOW)
    assert harness_cli.main(["board", "--root", str(checkout)]) == 0
    # ``ls-tree`` reads the trees, which each clone holds.
    asked = {name: prompt for name, prompt in calls if name != "ls-tree"}
    assert asked == {"fetch": "0", "rev-parse": "0", "cat-file": "0"}


def test_the_command_says_that_the_ledger_was_not_fetched(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(db, "_now", lambda: NOW)
    _git(checkout, "remote", "set-url", "origin", str(checkout.parent / "gone.git"))
    assert harness_cli.main(["board", "--root", str(checkout), "--min-runs", "1"]) == 0
    note = "note: the ledger was not fetched (CalledProcessError): local copy"
    assert note in capsys.readouterr().out
    # With no local copy the command fails, and the note says why the ledger is missing.
    _git(checkout, "update-ref", "-d", f"refs/remotes/origin/{dl.BRANCH}")
    assert harness_cli.main(["board", "--root", str(checkout)]) == 1
    printed = capsys.readouterr()
    assert (printed.out, note in printed.err) == ("", True)


def test_the_command_fails_with_no_traceback_for_a_root_that_does_not_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    assert harness_cli.main(["board", "--root", str(tmp_path / "none")]) == 1
    err = capsys.readouterr().err
    assert "no delivery ledger entry" in err and "FileNotFoundError" in err


def test_the_command_fails_when_no_entry_is_in_the_window(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The month of the path is a coarse filter: the entries of the fixture are of this month."""
    monkeypatch.setattr(db, "_now", lambda: NOW)
    base = ["board", "--root", str(checkout), "--offline"]
    assert harness_cli.main([*base, "--window-days", "0"]) == 1
    assert "no delivery ledger entry of the last 0 days" in capsys.readouterr().err


def test_an_offline_board_fetches_no_entry_that_the_clone_lacks(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A clone made with a blob filter holds the trees of the ledger and no entry."""
    monkeypatch.setattr(db, "_now", lambda: NOW)
    remote, partial = checkout.parent / "remote.git", checkout.parent / "partial"
    _git(remote, "config", "uploadpack.allowFilter", "true")
    _git(
        checkout.parent, "clone", "--quiet", "--no-checkout", "--filter=blob:none",
        remote.as_uri(), str(partial),
    )  # fmt: skip
    assert harness_cli.main(["board", "--root", str(partial), "--offline"]) == 1
    assert "not a file of this clone" in capsys.readouterr().err
    assert harness_cli.main(["board", "--root", str(partial)]) == 0
    assert "2 run attempts" in capsys.readouterr().out


def test_an_offline_board_reads_no_tag_list(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(db, "_now", lambda: NOW)
    preview = _preview(3)
    path = dl.entry_path(
        preview["workflow"], preview["run_created_at"], preview["run_id"], 1
    )
    tip = dl.publish(checkout, {path: preview}, tip=dl.ledger_tip(checkout))
    _harness(checkout, str(checkout))
    real, calls = subprocess.run, []

    def spy(argv, **options):
        calls.append(argv[1])
        return real(argv, **options)

    monkeypatch.setattr(subprocess, "run", spy)
    assert harness_cli.main(["board", "--root", str(checkout), "--offline"]) == 0
    out = capsys.readouterr().out
    # The header names the ledger commit that was read.
    assert out.startswith(f"delivery board: ledger {tip[:7]}, ")
    assert "git reads: 0" in out
    assert not {"fetch", "ls-remote"} & set(calls)


def test_the_command_fails_when_the_entries_cannot_be_read(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def lacking(*_args, **_options):
        raise ValueError("runs/x.json of 9cb12d4: not a file of this clone")

    monkeypatch.setattr(dl, "read_entries", lacking)
    assert harness_cli.main(["board", "--root", str(checkout), "--offline"]) == 1
    err = capsys.readouterr().err
    assert "note: the ledger entries were not read (ValueError: runs/x.json" in err


def _harness(root: Path, source: str) -> None:
    (root / "harness").mkdir(parents=True)
    (root / "harness" / "apps.yaml").write_text(
        "apps:\n"
        "  - {id: finance_report, repository: finance-report, path: ., stores: {}, images: [a]}\n"
        "  - {id: truealpha, repository: truealpha, path: ., stores: {}, images: [b]}\n"
        "  - {id: orphan, repository: no-such-row, path: ., stores: {}, images: [c]}\n",
        encoding="utf-8",
    )
    (root / "harness" / "repos.yaml").write_text(
        f"repositories:\n  - {{id: finance-report, source: {source}}}\n"
        "  - {id: truealpha, source: /no/such/repository}\n",
        encoding="utf-8",
    )


def test_the_command_names_the_apps_whose_tags_it_could_not_read(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(db, "_now", lambda: NOW)
    preview = _preview(3, app="truealpha")
    path = dl.entry_path(
        preview["workflow"], preview["run_created_at"], preview["run_id"], 1
    )
    dl.publish(checkout, {path: preview}, tip=dl.ledger_tip(checkout))
    # A root with no App table: a note, and the board still prints.
    assert harness_cli.main(["board", "--root", str(checkout)]) == 0
    assert "note: no App table (FileNotFoundError)" in capsys.readouterr().out
    _harness(checkout, str(checkout))
    assert harness_cli.main(["board", "--root", str(checkout)]) == 0
    out = capsys.readouterr().out
    assert "note: no tag list of truealpha: no Preview escape rate" in out
    assert "git reads: 2" in out


def test_the_command_fails_when_the_ledger_is_missing_or_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    assert harness_cli.main(["board", "--root", str(tmp_path), "--offline"]) == 1
    assert "no delivery ledger" in capsys.readouterr().err


def test_an_offline_board_reads_only_the_local_copy(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(db, "_now", lambda: NOW)
    _git(checkout, "update-ref", "-d", f"refs/remotes/origin/{dl.BRANCH}")
    assert harness_cli.main(["board", "--root", str(checkout), "--offline"]) == 1
    assert harness_cli.main(["board", "--root", str(checkout)]) == 0
    capsys.readouterr()
    assert harness_cli.main(["board", "--root", str(checkout), "--offline"]) == 0
    assert "git reads: 0" in capsys.readouterr().out


def test_tag_commits_reads_the_commit_of_each_tag(checkout: Path) -> None:
    head = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "tag", "v0.3.62")
    _git(checkout, "tag", "-a", "v0.3.63", "-m", "release")
    assert db.tag_commits(str(checkout)) == {head: ("v0.3.62", "v0.3.63")}


def test_release_commits_reads_the_source_of_each_app_of_a_preview_run(
    checkout: Path, tmp_path: Path
) -> None:
    head = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "tag", "v0.3.63")
    _harness(tmp_path / "root", str(checkout))
    found, reads, failed = db.release_commits(
        tmp_path / "root", [_preview(1), _train(2, "v1")]
    )
    # Only the App of a Preview run is read: no entry names truealpha.
    assert (found, reads, failed) == ({"finance_report": {head: ("v0.3.63",)}}, 1, [])


def test_release_commits_names_an_app_with_no_source_and_one_it_cannot_read(
    checkout: Path, tmp_path: Path
) -> None:
    _harness(tmp_path / "root", str(checkout))
    entries = [_preview(1, app="truealpha"), _preview(2, app="orphan")]
    found, reads, failed = db.release_commits(tmp_path / "root", entries)
    # ``orphan`` has no repository row, so nothing is read for it.
    assert (found, reads, failed) == ({}, 1, ["orphan", "truealpha"])


def _busy_train(run_id: int, tag: str, *, also_red: str = "", **entry) -> dict:
    """A train whose operation stopped at ``host_admission`` (#2545), maybe with another red."""
    subject = f"tag:{tag}"
    checks = [_check("host_admission", False, 2700.0, "timed_out: waited 2700 s")]
    if also_red:
        checks.append(_check(also_red, False))
    records = [
        _record(STAGING, "pre", subject, [_check("contract")]),
        _record(STAGING, "operation", subject, checks),
    ]
    return _entry(run_id, records, **entry)


def test_an_attempt_stopped_by_the_environment_is_no_red_of_the_release() -> None:
    """#2545: a host that stayed busy, or an edge that cannot reach the host (#2541), judged
    no release; a rerun is its remedy. The header counts it."""
    unreachable = _entry(
        3,
        [
            _record(
                STAGING,
                "pre",
                "tag:v3",
                [_check("contract"), _check("origin_reachable", False)],
            )
        ],
    )
    board = db.build(
        [_train(1, "v1"), _busy_train(2, "v2"), unreachable], now=NOW, min_runs=1
    )
    stage = {(r.stage, r.unit, r.check): r for r in board.rows}[STAGING, "*", "*"]
    assert (stage.runs, stage.passed) == (1, 1)
    assert board.environment == 2
    assert (
        "2 stopped by the environment (app_provisioned, host_admission, origin_reachable)"
        in db.render(board)[1]
    )


def test_an_attempt_with_another_red_beside_the_environment_is_red() -> None:
    board = db.build([_busy_train(2, "v2", also_red="hook_env")], now=NOW, min_runs=1)
    stage = {(r.stage, r.unit, r.check): r for r in board.rows}[STAGING, "*", "*"]
    assert (stage.runs, stage.passed, board.environment) == (1, 0, 0)


def test_the_wait_of_a_carried_record_is_not_counted_again() -> None:
    """A rerun of `post` carries the operation record of the first attempt."""
    first = _train(1, "v1", red="post", queue=4.0, job_queues=(4.0,))
    first["records"][1]["record"]["checks"].insert(
        0, _check("host_admission", True, 412.0, "clear: waited 412 s")
    )
    second = _train(1, "v1", attempt=2, at="08:30:00", queue=4.0, job_queues=(4.0,))
    second["records"][1] = {**first["records"][1], "fresh": False}
    second["records"][0]["fresh"] = False
    stage = _rows([first, second])[STAGING, "*", "*"]
    assert (stage.queue_p50, stage.queue_p90) == (4.0, 416.0)


def test_the_wait_for_a_free_host_is_queue_seconds() -> None:
    train = _train(1, "v1", queue=4.0, job_queues=(4.0,))
    operation = train["records"][1]["record"]
    operation["checks"].insert(
        0, _check("host_admission", True, 412.0, "clear: waited 412 s")
    )
    stage = _rows([train])[STAGING, "*", "*"]
    assert stage.queue_p50 == 416.0
