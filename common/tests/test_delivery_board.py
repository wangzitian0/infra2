"""The delivery board: the maths, the card, the SigNoz record and the reads (#1644 Q1)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from common.delivery.ledger import Window
from common.observability import delivery_board as db

NOW = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
TRAIN = "reconcile-iac-inputs.yml"


def _run(branch: str, conclusion: str, created: str, event: str = "push") -> dict:
    return {
        "event": event,
        "head_branch": branch,
        "conclusion": conclusion,
        "created_at": created,
        "updated_at": created,
        "display_title": f"Reconcile IaC Inputs (staging {branch})",
    }


def _entry(run_id: int, run: dict, attempt: int = 1, workflow: str = TRAIN) -> dict:
    """The ledger entry of one attempt of the run ``run`` of the run list."""
    return {
        "workflow": workflow,
        "run_id": run_id,
        "run_attempt": attempt,
        "event": run["event"],
        "title": run["display_title"],
        "head_branch": run["head_branch"],
        "conclusion": run["conclusion"],
        "run_created_at": run["created_at"],
        "finished_at": run["updated_at"],
        "records": [],
    }


def _board(**changes) -> db.Board:
    values = dict(
        at=NOW,
        staging_passed=5,
        staging_runs=20,
        lead_p50_hours=6.2,
        lead_p90_hours=28.4,
        lead_prs=161,
        queue_prs=79,
        queue_oldest_hours=47.0,
        merged_prs=216,
        version_only_prs=52,
        test_lines=128,
        code_lines=100,
    )
    return db.Board(**{**values, **changes})


def test_a_pr_is_version_only_when_each_path_is_a_pin_file() -> None:
    assert db.is_version_only(("harness/repos.yaml", "repos/truealpha"))
    assert db.is_version_only(("pyproject.toml", "uv.lock"))
    assert not db.is_version_only(("harness/repos.yaml", "common/deploy/v2.py"))
    assert not db.is_version_only(())
    assert not db.is_version_only(None)


def test_staging_trains_are_the_newest_finished_tag_push_runs() -> None:
    runs = [
        _run("v3.2.5", "success", "2026-11-27T05:00:00Z"),
        _run("v3.2.4", "failure", "2026-11-27T04:00:00Z"),
        _run("v3.2.3", "cancelled", "2026-11-27T03:00:00Z"),
        _run("main", "success", "2026-11-27T02:00:00Z", event="workflow_dispatch"),
        _run("v3.2.2", "timed_out", "2026-11-27T01:00:00Z"),
        _run("v3.2.1", "success", "2026-11-27T00:00:00Z"),
    ]
    assert db.staging_trains(runs) == (2, 4)
    assert db.staging_trains(runs, last=2) == (1, 2)


def test_the_train_runs_of_the_ledger_are_those_of_the_run_list() -> None:
    """The run list gives one row for each run, with the conclusion of its newest attempt."""
    listed = [
        _run("v3.2.5", "success", "2026-11-27T05:00:00Z"),
        _run("v3.2.4", "failure", "2026-11-27T04:00:00Z"),
        _run("v3.2.3", "cancelled", "2026-11-27T03:00:00Z"),
        {
            **_run("main", "success", "2026-11-27T02:00:00Z", "workflow_dispatch"),
            "display_title": "Reconcile IaC Inputs (PROD v3.2.1)",
            # A promotion ends when its run ends, not when it was created.
            "updated_at": "2026-11-27T02:40:00Z",
        },
    ]
    entries = [_entry(number, run) for number, run in enumerate(listed, 1)]
    # The first attempt of v3.2.5 was red: the ledger keeps it, the run list does not.
    red = {**listed[0], "conclusion": "failure", "updated_at": "2026-11-27T04:30:00Z"}
    entries[0]["run_attempt"] = 2
    entries.append(_entry(1, red, attempt=1))
    # A run of another workflow is no train run.
    entries.append(_entry(9, listed[1], workflow="deploy.yml"))

    runs = db.train_runs(entries)
    assert sorted(runs, key=lambda run: run["created_at"], reverse=True) == listed
    assert db.staging_trains(runs) == db.staging_trains(listed) == (1, 2)
    markers = ["production/v3.2.1"]
    assert db.promotions(runs, markers) == db.promotions(listed, markers)
    assert db.promotions(runs, markers) == {
        "v3.2.1": datetime(2026, 11, 27, 2, 40, tzinfo=timezone.utc)
    }


def test_a_promotion_is_a_green_prod_run_of_a_tag_that_has_a_marker() -> None:
    def prod(tag: str, conclusion: str, updated: str) -> dict:
        run = _run("main", conclusion, updated, event="workflow_dispatch")
        return {**run, "display_title": f"Reconcile IaC Inputs (PROD {tag})"}

    runs = [
        prod("v3.2.1", "failure", "2026-11-25T05:00:00Z"),
        prod("v3.2.1", "success", "2026-11-25T07:27:00Z"),
        prod("v3.2.1", "success", "2026-11-25T09:00:00Z"),
        prod("v3.2.9", "success", "2026-11-26T09:00:00Z"),
    ]
    assert db.promotions(runs, ["production/v3.2.1"]) == {
        "v3.2.1": datetime(2026, 11, 25, 7, 27, tzinfo=timezone.utc)
    }


def test_lead_times_cover_the_promotions_of_the_window_and_the_queue() -> None:
    def hours_ago(hours: float) -> datetime:
        return NOW - timedelta(hours=hours)

    released = [
        (hours_ago(400), hours_ago(399)),  # older than the window
        (hours_ago(50), hours_ago(40)),
        (hours_ago(20), hours_ago(10)),
    ]
    merged = [
        hours_ago(500),  # not newer than the oldest tag: left out
        hours_ago(390),  # in the tag of 50 h ago: 350 h
        hours_ago(60),  # 20 h
        hours_ago(30),  # in the tag of 20 h ago: 20 h
        hours_ago(22),  # 12 h
        hours_ago(5),  # waits
        hours_ago(2),  # waits
    ]
    assert db.lead_times(merged, released, now=NOW) == {
        "lead_p50_hours": 20.0,
        "lead_p90_hours": 350.0,
        "lead_prs": 4,
        "queue_prs": 2,
        "queue_oldest_hours": 5.0,
    }
    # One promotion in the lookback: its PRs count. The merge commit of the head PR has
    # the commit time of the tag.
    single = db.lead_times([hours_ago(30), hours_ago(20)], released[-1:], now=NOW)
    assert (single["lead_prs"], single["lead_p90_hours"]) == (2, 20.0)
    # No promotion in the lookback: each PR waits. The queue is never empty by default.
    none = db.lead_times(merged, [], now=NOW)
    assert (none["lead_p90_hours"], none["queue_prs"]) == (None, 7)
    assert none["queue_oldest_hours"] == 500.0


def test_the_board_gives_each_goal_and_window_of_the_card() -> None:
    """Board defines metric goals and rolling windows locally after SDK BOARD_METRICS removal."""
    assert not hasattr(db, "GOALS")
    assert not hasattr(db, "BOARD_METRICS")
    assert db.LAST_TRAINS == 20
    assert db.WINDOW_DAYS == 7
    assert db._row("production_queue_prs", 3, "3 个 PR") == "❔ 3 个 PR · 只看趋势"
    assert db._row("staging_pass_rate", 0.8, "80%（16/20）") == (
        "✅ 80%（16/20） · 目标 ≥70%"
    )
    assert db._row("unknown_future_metric", 1.0, "1") == "❔ 1 · 只看趋势"


def test_the_card_names_each_number_its_goal_and_the_signoz_state() -> None:
    rows = dict(db.board_rows(_board()))
    assert rows["Staging 通过率（近 20 趟）"] == "❌ 25%（5/20） · 目标 ≥70%"
    assert rows["合并到上线 P90（近 7 天）"] == (
        "❌ 28.4 小时（中位 6.2，161 个 PR） · 目标 ≤24 小时"
    )
    assert rows["只改版本号的 PR（近 7 天）"] == "❌ 24%（52/216） · 目标 ≤10%"
    assert rows["测试行数 ÷ 代码行数"] == "❌ 1.28（128/100） · 目标 ≤0.6"
    assert rows["等待上线"] == "79 个 PR · 最久 47.0 小时"
    # The train numbers are as new as the ledger: the card says how new that is.
    assert rows["交付台账最新一条"] == "未读取"
    dated = dict(db.board_rows(_board(ledger_newest="2026-11-27T08:10:00Z")))
    assert dated["交付台账最新一条"] == "11-27 16:10 UTC+8"
    assert len(rows) == 6
    assert "新应用从零到 Staging 绿" not in rows
    green = dict(db.board_rows(_board(staging_passed=14)))
    assert green["Staging 通过率（近 20 趟）"].startswith("✅ 70%")
    # #2184: of the newest 20 trains, at least 14 are green. 13 of 20 is 65 %.
    red = dict(db.board_rows(_board(staging_passed=13)))
    assert red["Staging 通过率（近 20 趟）"].startswith("❌ 65%")
    empty = dict(db.board_rows(_board(staging_runs=0, staging_passed=0)))
    assert empty["Staging 通过率（近 20 趟）"].startswith("❔ 没有发车记录")

    card = json.dumps(
        db.board_card(_board(), repo="o/r", signoz_error="URLError"), ensure_ascii=False
    )
    assert "交付日报 2026-11-27 17:00 UTC+8" in card
    assert "SigNoz 记录：未写入（URLError）" in card


def test_the_signoz_record_carries_each_measured_number() -> None:
    log = db.otlp_log(_board(), sha="a" * 40)["resourceLogs"][0]
    resource = {
        a["key"]: a["value"]["stringValue"] for a in log["resource"]["attributes"]
    }
    assert resource["service.name"] == "infra2-delivery-board"
    assert resource["infra.service.id"] == "harness/delivery_board"
    assert resource["infra.iac.ref"] == "a" * 40
    record = log["scopeLogs"][0]["logRecords"][0]
    numbers = {a["key"]: a["value"] for a in record["attributes"]}
    assert numbers["delivery.staging_pass_rate"] == {"doubleValue": 0.25}
    assert numbers["delivery.queue_prs"] == {"intValue": "79"}
    assert numbers["delivery.test_code_ratio"] == {"doubleValue": 1.28}
    assert "delivery.new_app_hours" not in numbers


def _prod(tag: str, done: str) -> dict:
    run = _run("main", "success", done, event="workflow_dispatch")
    return {**run, "display_title": f"Reconcile IaC Inputs (PROD {tag})"}


def _pr(merged: str, *paths: str, commit: str = "") -> dict:
    files = {"totalCount": len(paths), "nodes": [{"path": p} for p in paths]}
    node = {"mergedAt": merged, "updatedAt": merged, "files": files}
    return {**node, "mergeCommit": {"committedDate": commit}} if commit else node


def _collect(monkeypatch, runs: list[dict], prs: list[dict], commits: dict[str, str]):
    """The board of the ledger runs ``runs``, and each URL that it asked GitHub for."""
    entries = tuple(_entry(number, run) for number, run in enumerate(runs, 1))
    replies = {
        "matching-refs/tags/production/": [
            {"ref": f"refs/tags/production/{tag}"} for tag in commits
        ],
        **{
            f"commits/{tag}": {"commit": {"committer": {"date": at}}}
            for tag, at in commits.items()
        },
        "graphql": {
            "data": {
                "repository": {
                    "pullRequests": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "c"},
                        "nodes": prs,
                    }
                }
            }
        },
    }
    seen: list[str] = []

    def opener(request, timeout=0):
        url = request.full_url
        seen.append(url)
        reply = next(body for part, body in replies.items() if part in url)
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(db, "python_lines", lambda root: (128, 100))
    window = Window("tip", entries, (), 1)
    board = db.collect_board("o/r", "token", now=NOW, opener=opener, window=window)
    return board, seen


def test_collect_board_reads_the_ledger_the_markers_the_prs_and_the_tree(
    monkeypatch,
) -> None:
    runs = [
        _run("v3.2.2", "success", "2026-11-27T01:00:00Z"),
        _prod("v3.2.1", "2026-11-26T10:00:00Z"),
        _prod("v3.2.0", "2026-11-18T01:00:00Z"),
    ]
    prs = [
        _pr("2026-11-27T08:00:00Z", "harness/repos.yaml", "repos/truealpha"),
        # The head PR of v3.2.1: GitHub sets mergedAt 2 s after the merge commit.
        _pr(
            "2026-11-26T09:00:02Z", "common/deploy/v2.py", commit="2026-11-26T09:00:00Z"
        ),
        _pr(
            "2026-11-01T00:00:00Z", "uv.lock"
        ),  # older than the lookback: ends the scan
    ]
    commits = {"v3.2.1": "2026-11-26T09:00:00Z", "v3.2.0": "2026-11-18T00:00:00Z"}
    board, seen = _collect(monkeypatch, runs, prs, commits)

    assert (board.staging_passed, board.staging_runs) == (1, 1)
    assert (board.lead_prs, board.lead_p90_hours) == (1, 1.0)
    assert (board.queue_prs, board.queue_oldest_hours) == (1, 1.0)
    assert (board.merged_prs, board.version_only_prs) == (2, 1)
    assert (board.test_lines, board.code_lines) == (128, 100)
    assert board.ledger_newest == "2026-11-27T01:00:00Z"
    assert sum("graphql" in url for url in seen) == 1
    # The board lists no run and downloads no artifact.
    assert not [url for url in seen if "/actions/" in url]
    assert len(seen) == 4


def test_the_lead_times_cover_the_prs_since_the_oldest_run_of_the_ledger(
    monkeypatch,
) -> None:
    """A PR from before the ledger went out with a promotion that the ledger does not hold."""
    runs = [
        _prod("v3.2.1", "2026-11-26T10:00:00Z"),
        _run("v3.2.0", "failure", "2026-11-20T00:00:00Z"),
    ]
    prs = [
        _pr("2026-11-26T08:00:00Z", "common/deploy/v2.py"),
        _pr("2026-11-19T00:00:00Z", "common/deploy/v2.py"),
        _pr("2026-11-01T00:00:00Z", "uv.lock"),
    ]
    board, _ = _collect(monkeypatch, runs, prs, {"v3.2.1": "2026-11-26T09:00:00Z"})
    assert (board.lead_prs, board.lead_p90_hours) == (1, 2.0)
    # The count of the merged PRs is no lead time: it keeps each PR of the window.
    assert board.merged_prs == 1


def test_collect_board_reads_the_ledger_of_the_lookback(monkeypatch, tmp_path) -> None:
    asked = {}

    def read(root, since):
        asked.update(root=root, since=since)
        return Window("", (), ("the ledger was not fetched (TimeoutExpired): local copy",), 1)  # fmt: skip

    monkeypatch.setattr(db, "read_window", read)
    with pytest.raises(RuntimeError) as failed:
        db.collect_board("o/r", "token", now=NOW, root=tmp_path, opener=None)
    # A board of no run would print rates of nothing: the card names the reason.
    assert str(failed.value) == (
        "no delivery ledger entry: the ledger was not fetched (TimeoutExpired): local copy"
    )
    assert asked == {"root": tmp_path, "since": NOW - timedelta(days=db.LOOKBACK_DAYS)}

    monkeypatch.setattr(db, "read_window", lambda root, since: Window("tip", (), (), 1))
    with pytest.raises(RuntimeError, match="the branch holds no run of the lookback"):
        db.collect_board("o/r", "token", now=NOW, root=tmp_path, opener=None)


def test_python_lines_split_the_tracked_files_into_test_and_code(tmp_path) -> None:
    import subprocess

    for path, lines in {
        "common/deploy/v2.py": 3,
        "common/tests/test_v2.py": 5,
        "conftest.py": 1,
        "repos/app/main.py": 9,
        "notes.md": 7,
    }.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n" * lines)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)

    assert db.python_lines(tmp_path) == (6, 3)


def test_a_scan_that_does_not_reach_the_lookback_raises() -> None:
    node = {"mergedAt": "2026-11-27T08:00:00Z", "updatedAt": "2026-11-27T08:00:00Z"}
    page = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c"},
        "nodes": [{**node, "files": None}],
    }
    reply = json.dumps({"data": {"repository": {"pullRequests": page}}}).encode()
    calls = []

    def opener(request, timeout=0):
        calls.append(request.full_url)
        return io.BytesIO(reply)

    with pytest.raises(RuntimeError, match="more than 3000 PRs"):
        db.fetch_merged_prs(
            "o/r", "token", since=NOW - timedelta(days=14), opener=opener
        )
    assert len(calls) == db.MAX_PR_PAGES


def test_a_board_that_cannot_be_computed_sends_a_card_and_returns_1(
    monkeypatch,
) -> None:
    from tools import delivery_board as tool

    sent = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.delenv("DELIVERY_BOARD_DRY_RUN", raising=False)
    monkeypatch.setattr(
        tool, "deliver_report_card", lambda env, card, **kw: sent.append(card)
    )
    # The production card has its own tests (test_production_approvals.py): no network here.
    monkeypatch.setattr(
        tool.production_approvals,
        "read",
        lambda repo, token, **kw: tool.production_approvals.Report(
            tool.production_approvals.OBSERVED_FROM
        ),
    )

    def refused(*args, **kwargs):
        raise RuntimeError("GitHub GraphQL: rate limited")

    monkeypatch.setattr(tool, "collect_board", refused)
    assert tool.main() == 1
    assert "未能计算" in sent[0]["header"]["title"]["content"]
    assert "RuntimeError: GitHub GraphQL: rate limited" in json.dumps(
        sent[0], ensure_ascii=False
    )

    monkeypatch.setattr(tool, "collect_board", lambda *a, **kw: _board())
    monkeypatch.setattr(tool, "write_signoz", lambda board, env: "")
    assert tool.main() == 0
    boards = [c for c in sent if "交付日报" in c["header"]["title"]["content"]]
    assert "SigNoz 记录：已写入" in json.dumps(boards[1], ensure_ascii=False)
