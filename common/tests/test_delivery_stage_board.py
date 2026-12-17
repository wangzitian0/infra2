"""The delivery board over the ledger: six numbers for each stage, unit and check (#2518 slice 1.2).

The entries have the shape of the ledger entries of 2026-12-17, cut to the fields that the
board reads. The production replay is the promotion of one release tag that was red two
times and then green (runs 50001380734, 50003136374 and 50006248273).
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
) -> dict:
    green = all(r["record"]["verdict"] == "pass" for r in records)
    return {
        "schema": dl.SCHEMA,
        "workflow": workflow,
        "run_id": run_id,
        "run_attempt": attempt,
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


def _preview(run_id: int, sha: str = SHA, *, ok: bool = True, **entry) -> dict:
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
        units=(f"app:finance_report@{sha}", "sdk:4.16.9"),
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


def test_a_red_is_false_only_with_a_later_green_of_the_same_subject_and_digests() -> (
    None
):
    same = [_train(1, "v1", red="post"), _train(1, "v1", attempt=2, at="08:30:00")]
    assert _rows(same)[STAGING, "*", "*"].false_reds == 1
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


def test_a_later_run_of_the_same_tag_turns_the_reds_of_a_promotion_false() -> None:
    entries = [
        _train(50001380734, "v4.10.39", env=PROD, red="pre", at="07:30:00"),
        _train(50003136374, "v4.10.39", env=PROD, red="operation", at="07:45:00"),
        _train(50006248273, "v4.10.39", env=PROD, at="08:10:00"),
    ]
    stage = _rows(entries)[PROD, "*", "*"]
    assert (stage.runs, stage.passed, stage.first_passed) == (3, 1, 1)
    assert (stage.reds, stage.false_reds) == (2, 2)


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


def test_an_attempt_with_no_stage_record_has_no_stage() -> None:
    board = db.build(
        [_entry(5, [], conclusion="success", workflow="ops-checks.yml")], now=NOW
    )
    assert (board.rows, board.no_record) == ((), 1)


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


def test_a_preview_check_belongs_to_the_app_of_its_record() -> None:
    rows = _rows([_preview(1), _preview(2, ok=False, at="09:00:00")])
    gate = rows[PREVIEW, "finance_report", "preview_gate"]
    assert (gate.runs, gate.passed, gate.seconds_p50) == (2, 1, 200.0)
    assert rows[PREVIEW, "finance_report", "*"].passed == 1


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
    # 08:00:00 to 08:06:00 in the first attempt; only ``post`` ran in the second.
    assert (stage.seconds_p50, stage.seconds_p90) == (240.0, 360.0)
    # The rerun carried the deploy verdict and did not run it again.
    assert (rows[STAGING, FR, "deploy"].runs, rows[STAGING, FR, "deploy"].samples) == (
        1,
        1,
    )
    assert rows[STAGING, FR, "staging_gate"].samples == 2
    assert rows[STAGING, FR, "staging_gate"].queue_p50 is None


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
        "360", "360", "2", "362",
    ]  # fmt: skip
    gate = next(line for line in lines if "staging_gate" in line)
    assert gate.split()[-4:] == ["200", "200", "-", "-"]


def test_the_newest_entry_gives_the_age_of_the_ledger() -> None:
    fresh = db.build([_train(1, "v1", at="08:10:00")], now=NOW, tip="9cb12d4478f8")
    assert db.render(fresh)[0] == (
        "delivery board: ledger 9cb12d4, 1 run attempts of 14 days, "
        "newest entry 2026-12-17T08:10:00Z (0.8 h old)"
    )
    late = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
    stale = db.render(db.build([_train(1, "v1", at="08:10:00")], now=late))
    assert stale[0].endswith("(11.8 h old) STALE: older than 8 h")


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
    harness = tmp_path / "root" / "harness"
    harness.mkdir(parents=True)
    (harness / "apps.yaml").write_text(
        "apps:\n"
        "  - {id: finance_report, repository: finance-report, path: ., stores: {}, images: [a]}\n"
        "  - {id: truealpha, repository: truealpha, path: ., stores: {}, images: [b]}\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        f"repositories:\n  - {{id: finance-report, source: {checkout}}}\n"
        "  - {id: truealpha, source: /no/such/repository}\n",
        encoding="utf-8",
    )
    found, reads, failed = db.release_commits(
        tmp_path / "root", [_preview(1), _train(2, "v1")]
    )
    assert (found, reads, failed) == ({"finance_report": {head: ("v0.3.63",)}}, 1, [])
