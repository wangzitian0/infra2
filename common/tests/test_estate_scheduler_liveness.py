"""#1432: the estate scheduler-liveness check that replaced truealpha's workflow.

Every red verdict is proven against a fake GitHub: discovery comes from the
workflow listing, the bound comes from each workflow's own crons (the real cron
parser runs), and an unreadable answer is red, never green.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import quote

import pytest

from common.observability import estate_scheduler_liveness as est

NOW = datetime(2026, 11, 5, 3, 0, tzinfo=UTC)
SIX_HOURLY = (
    "on:\n  schedule:\n    - cron: '41 */6 * * *'\n  workflow_dispatch:\n"  # bound 13 h
)
DAILY = "on:\n  schedule:\n    - cron: '17 2 * * *'\n"  # bound 49 h
NOT_SCHEDULED = "on:\n  push:\n  workflow_dispatch:\n"


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(
    age: timedelta,
    *,
    event="schedule",
    status="completed",
    conclusion="success",
    run_id=1,
):
    return {
        "id": run_id,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": _iso(NOW - age),
    }


def path_of(name: str) -> str:
    return est.WORKFLOW_DIR + name + ".yml"


def wf(
    name,
    text=SIX_HOURLY,
    *,
    state="active",
    age=timedelta(hours=1),
    unfiltered=None,
    changed_age=timedelta(days=3),
    wid=None,
):
    scheduled = [] if age is None else [_run(age)]
    return {
        "id": wid or sum(ord(c) * 31**i for i, c in enumerate(name)) % 10**9,
        "path": path_of(name),
        "state": state,
        "text": text,
        "scheduled": scheduled,
        "unfiltered": scheduled if unfiltered is None else unfiltered,
        "changed_age": changed_age,
    }


class FakeGitHub:
    """Answers the reads the check makes; an Exception value is raised."""

    def __init__(self, estate, overrides=None, listing_extra=()) -> None:
        self.calls: list[str] = []
        self.routes: dict[str, object] = {}
        for repo, workflows in estate.items():
            listing = [
                {"id": w["id"], "path": w["path"], "state": w["state"]}
                for w in workflows
            ]
            listing.extend(listing_extra)
            self.routes[
                f"/repos/{repo}/actions/workflows?per_page={est.LISTING_PAGE}"
            ] = {
                "total_count": len(listing),
                "workflows": listing,
            }
            self.routes[f"/repos/{repo}"] = {"default_branch": "main"}
            for w in workflows:
                base = f"/repos/{repo}/actions/workflows/{w['id']}"
                content = base64.b64encode(w["text"].encode()).decode()
                self.routes[f"/repos/{repo}/contents/{quote(w['path'])}?ref=main"] = {
                    "encoding": "base64",
                    "content": content,
                }
                self.routes[
                    f"{base}/runs?event=schedule&per_page={est.SCHEDULED_PAGE}"
                ] = {
                    "total_count": len(w["scheduled"]),
                    "workflow_runs": list(w["scheduled"]),
                }
                self.routes[f"{base}/runs?per_page={est.UNFILTERED_PAGE}"] = {
                    "workflow_runs": list(w["unfiltered"]),
                }
                self.routes[
                    f"/repos/{repo}/commits?path={quote(w['path'], safe='')}&sha=main&per_page=1"
                ] = [{"commit": {"committer": {"date": _iso(NOW - w["changed_age"])}}}]
        self.routes.update(overrides or {})

    def __call__(self, path: str) -> object:
        self.calls.append(path)
        if path not in self.routes:
            raise AssertionError(f"unexpected read {path}")
        answer = self.routes[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


REPO_A, REPO_B = "o/a", "o/b"


def _verdicts(github, *, repositories=(REPO_A, REPO_B), **kwargs):
    return est.evaluate_workflows(github, now=NOW, repositories=repositories, **kwargs)


def _by_path(verdicts):
    return {(v.repository, v.path.rsplit("/", 1)[-1]): v for v in verdicts}


# --- discovery and the healthy case ---------------------------------------------------


def test_the_estate_names_every_repository_the_deleted_workflow_covered() -> None:
    assert set(est.ESTATE_REPOSITORIES) == {
        "wangzitian0/truealpha",
        "wangzitian0/infra2",
        "wangzitian0/finance_report",
        "wangzitian0/infra2-sdk",
    }


def test_a_healthy_estate_is_green_and_only_scheduled_workflows_are_checked() -> None:
    estate = {
        REPO_A: [wf("tick"), wf("ci", NOT_SCHEDULED, age=None)],
        REPO_B: [wf("nightly", DAILY, age=timedelta(hours=30))],
    }
    github = FakeGitHub(
        estate,
        listing_extra=[{"id": 7, "path": "dynamic/agents/copilot", "state": "active"}],
    )
    verdicts = _verdicts(github)
    assert [v.status for v in verdicts] == [est.OK, est.OK], verdicts
    assert set(_by_path(verdicts)) == {(REPO_A, "tick.yml"), (REPO_B, "nightly.yml")}
    aggregate = est.evaluate_estate_liveness(
        github, now=NOW, repositories=(REPO_A, REPO_B)
    )
    assert (
        aggregate.ok and "2 scheduled workflows in 2 repositories" in aggregate.detail
    )


def test_a_new_scheduled_workflow_is_covered_with_no_code_change() -> None:
    estate = {
        REPO_A: [wf("tick"), wf("brand-new", age=timedelta(days=5))],
        REPO_B: [wf("n")],
    }
    verdicts = _by_path(_verdicts(FakeGitHub(estate)))
    assert verdicts[(REPO_A, "brand-new.yml")].status == est.STALE
    assert verdicts[(REPO_A, "tick.yml")].status == est.OK


# --- the bound is measured from each workflow's own cron -------------------------------


@pytest.mark.parametrize(
    ("text", "age", "status"),
    [
        (SIX_HOURLY, timedelta(hours=12, minutes=59), est.OK),
        (SIX_HOURLY, timedelta(hours=13, minutes=1), est.STALE),
        (DAILY, timedelta(hours=48, minutes=59), est.OK),
        (DAILY, timedelta(hours=49, minutes=1), est.STALE),
    ],
)
def test_the_bound_follows_the_workflow_cron(text, age, status) -> None:
    github = FakeGitHub({REPO_A: [wf("w", text, age=age)]})
    (verdict,) = _verdicts(github, repositories=(REPO_A,))
    assert verdict.status == status, verdict


@pytest.mark.parametrize(
    ("cron_expr", "ok_delta", "stale_delta"),
    [
        ("0 1,7 * * *", timedelta(hours=36), timedelta(hours=38)),
        ("0 1 * * 1", timedelta(days=14), timedelta(days=15)),
    ],
)
def test_cron_gap_sets_freshness_bound(cron_expr, ok_delta, stale_delta) -> None:
    text = f"on:\n  schedule:\n    - cron: '{cron_expr}'\n"
    ok = FakeGitHub({REPO_A: [wf("w", text, age=ok_delta)]})
    assert _verdicts(ok, repositories=(REPO_A,))[0].status == est.OK
    stale = FakeGitHub({REPO_A: [wf("w", text, age=stale_delta)]})
    assert _verdicts(stale, repositories=(REPO_A,))[0].status == est.STALE


def test_a_stale_run_is_red_and_names_the_workflow() -> None:
    github = FakeGitHub(
        {REPO_A: [wf("tick", age=timedelta(days=2))], REPO_B: [wf("ok")]}
    )
    verdicts = _by_path(_verdicts(github))
    stale = verdicts[(REPO_A, "tick.yml")]
    assert stale.status == est.STALE
    assert "beyond the 13.0h bound" in stale.detail
    assert verdicts[(REPO_B, "ok.yml")].status == est.OK


def test_a_stale_filtered_listing_is_rescued_by_a_fresh_unfiltered_witness() -> None:
    # 2026-09-16: ?event=schedule answered twelve days old while the unfiltered
    # listing showed an hour-old scheduled run.
    w = wf(
        "tick", age=timedelta(days=12), unfiltered=[_run(timedelta(hours=1), run_id=2)]
    )
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.OK and "1.0h old" in verdict.detail


def test_a_dispatch_is_not_a_tick() -> None:
    w = wf(
        "tick",
        age=timedelta(days=2),
        unfiltered=[_run(timedelta(minutes=5), event="workflow_dispatch", run_id=9)],
    )
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.STALE


@pytest.mark.parametrize(
    "run",
    [
        _run(timedelta(hours=1), conclusion="startup_failure"),
        _run(timedelta(hours=3), status="queued", conclusion=None),
    ],
)
def test_a_run_that_started_no_job_is_not_a_tick(run) -> None:
    w = wf("tick", age=None)
    w["scheduled"] = w["unfiltered"] = [run]
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.STALE, verdict  # runs fired, none started a job


def test_never_ran_is_green_only_while_the_file_is_younger_than_the_bound() -> None:
    young = wf("w", age=None, changed_age=timedelta(hours=4))
    old = wf("v", age=None, changed_age=timedelta(hours=14))
    verdicts = _verdicts(FakeGitHub({REPO_A: [young, old]}), repositories=(REPO_A,))
    assert (
        verdicts[0].status == est.OK
        and "waiting for its first tick" in verdicts[0].detail
    )
    assert verdicts[1].status == est.NEVER


# --- disabled and deleted -------------------------------------------------------------


@pytest.mark.parametrize(
    "state", ["disabled_inactivity", "disabled_manually", "deleted", None]
)
def test_a_scheduled_workflow_that_is_not_active_is_red(state) -> None:
    w = wf("tick", state=state, age=timedelta(minutes=10))
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.DISABLED
    assert repr(state) in verdict.detail


def test_a_disabled_workflow_without_a_schedule_is_not_red() -> None:
    w = wf("manual", NOT_SCHEDULED, state="disabled_manually", age=None)
    github = FakeGitHub({REPO_A: [w, wf("tick")]})
    assert [v.path for v in _verdicts(github, repositories=(REPO_A,))] == [
        path_of("tick")
    ]


def _gone(w, repo=REPO_A, error="GET answered HTTP 404"):
    route = f"/repos/{repo}/contents/{quote(w['path'])}?ref=main"
    return {route: est.PeerReadError(error)}


def test_a_listed_workflow_whose_file_left_the_default_branch_after_ticking_is_red() -> (
    None
):
    w = wf("gone")
    github = FakeGitHub({REPO_A: [w, wf("tick")]}, overrides=_gone(w))
    verdicts = _by_path(_verdicts(github, repositories=(REPO_A,)))
    assert verdicts[(REPO_A, "gone.yml")].status == est.DISABLED
    assert "deleted from main" in verdicts[(REPO_A, "gone.yml")].detail
    assert verdicts[(REPO_A, "tick.yml")].status == est.OK


def test_a_deleted_listing_entry_is_red_even_when_its_file_is_gone() -> None:
    w = wf("tick", state="deleted", age=None)
    github = FakeGitHub({REPO_A: [w]}, overrides=_gone(w))
    (verdict,) = _verdicts(github, repositories=(REPO_A,))
    assert verdict.status == est.DISABLED and "'deleted'" in verdict.detail


def test_a_branch_only_workflow_that_never_ran_on_schedule_is_skipped() -> None:
    w = wf("probe", age=None)
    github = FakeGitHub({REPO_A: [w, wf("tick")]}, overrides=_gone(w))
    assert [v.path for v in _verdicts(github, repositories=(REPO_A,))] == [
        path_of("tick")
    ]


def test_a_contents_read_failure_other_than_not_found_is_red() -> None:
    w = wf("tick")
    github = FakeGitHub(
        {REPO_A: [w]}, overrides=_gone(w, error="GET answered HTTP 403")
    )
    (verdict,) = _verdicts(github, repositories=(REPO_A,))
    assert verdict.status == est.UNVERIFIABLE


def test_the_real_reader_reports_a_missing_file_in_the_form_the_check_reads() -> None:
    def opener(_request, timeout):
        raise HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)

    with pytest.raises(est.PeerReadError, match="HTTP 404"):
        est.github_getter("t", opener=opener)("/x")


# --- unreadable is red ------------------------------------------------------------------


def test_a_failed_listing_is_red_for_that_repository_only() -> None:
    estate = {REPO_A: [wf("tick")], REPO_B: [wf("ok")]}
    route = f"/repos/{REPO_A}/actions/workflows?per_page={est.LISTING_PAGE}"
    github = FakeGitHub(
        estate, overrides={route: est.PeerReadError("GET answered HTTP 403")}
    )
    verdicts = _verdicts(github)
    assert [v.status for v in verdicts] == [est.UNVERIFIABLE, est.OK]
    assert verdicts[0].repository == REPO_A and "HTTP 403" in verdicts[0].detail


@pytest.mark.parametrize(
    "kind", ["repo", "contents", "scheduled", "unfiltered", "commits"]
)
def test_a_failed_read_is_red(kind) -> None:
    w = wf(
        "tick",
        age=timedelta(days=2)
        if kind == "unfiltered"
        else None
        if kind == "commits"
        else timedelta(hours=1),
    )
    github = FakeGitHub({REPO_A: [w]})
    base = f"/repos/{REPO_A}/actions/workflows/{w['id']}"
    route = {
        "repo": f"/repos/{REPO_A}",
        "contents": f"/repos/{REPO_A}/contents/{quote(w['path'])}?ref=main",
        "scheduled": f"{base}/runs?event=schedule&per_page={est.SCHEDULED_PAGE}",
        "unfiltered": f"{base}/runs?per_page={est.UNFILTERED_PAGE}",
        "commits": next(k for k in github.routes if "/commits?" in k),
    }[kind]
    github.routes[route] = est.PeerReadError("GET answered HTTP 403")
    (verdict,) = _verdicts(github, repositories=(REPO_A,))
    assert verdict.status == est.UNVERIFIABLE, verdict
    assert "HTTP 403" in verdict.detail


def test_a_truncated_listing_is_red() -> None:
    github = FakeGitHub({REPO_A: [wf("tick")]})
    route = f"/repos/{REPO_A}/actions/workflows?per_page={est.LISTING_PAGE}"
    github.routes[route]["total_count"] = 250
    verdicts = _verdicts(github, repositories=(REPO_A,))
    assert est.UNVERIFIABLE in {v.status for v in verdicts}


@pytest.mark.parametrize(
    "answer",
    [["not", "an", "object"], {"workflows": None}, {"total_count": 1}],
)
def test_an_unusable_listing_is_red(answer) -> None:
    route = f"/repos/{REPO_A}/actions/workflows?per_page={est.LISTING_PAGE}"
    github = FakeGitHub({REPO_A: [wf("tick")]}, overrides={route: answer})
    (verdict,) = _verdicts(github, repositories=(REPO_A,))
    assert verdict.status == est.UNVERIFIABLE


def test_an_estate_with_no_scheduled_workflow_is_red_not_green() -> None:
    github = FakeGitHub({REPO_A: [wf("ci", NOT_SCHEDULED, age=None)]})
    aggregate = est.evaluate_estate_liveness(github, now=NOW, repositories=(REPO_A,))
    assert (
        aggregate.status == est.UNVERIFIABLE
        and "no scheduled workflow" in aggregate.detail
    )


@pytest.mark.parametrize(
    ("crons", "gap"),
    [
        (["41 */6 * * *"], timedelta(hours=6)),
        (["17 2 * * *"], timedelta(days=1)),
        (["47 * * * *"], timedelta(hours=1)),
        (["0 1,7 * * *"], timedelta(hours=18)),
        (["0 0-12/6 * * *", "30 20 * * *"], timedelta(hours=8, minutes=30)),
        (["0 1 * * 1"], timedelta(days=7)),
        (["23 4 * * 0"], timedelta(days=7)),
        (["0 3 * * MON"], timedelta(days=7)),
        (["0 9 * * 1-5"], timedelta(days=3)),
        (["0 0 1 * *"], timedelta(days=31)),
    ],
)
def test_the_gap_is_measured_from_the_crons(crons, gap) -> None:
    assert est.largest_gap(crons) == gap


@pytest.mark.parametrize(
    "crons",
    [
        [],
        ["41 */6 * *"],
        ["61 * * * *"],
        ["x * * * *"],
        ["0 */0 * * *"],
        ["0 5-3 * * *"],
        ["0 0 29 2 *"],
    ],
)
def test_a_schedule_it_cannot_measure_is_rejected(crons) -> None:
    with pytest.raises(est.ScheduleError):
        est.largest_gap(crons)


def test_a_schedule_it_cannot_measure_is_red() -> None:
    w = wf("tick", "on:\n  schedule:\n    - cron: '0 0 29 2 *'\n")
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.INVALID


# --- the aggregate and the drill cap ---------------------------------------------------------


def test_the_aggregate_lists_every_red_workflow_and_picks_a_non_retryable_status() -> (
    None
):
    estate = {
        REPO_A: [
            wf("tick", age=timedelta(days=2)),
            wf("off", state="disabled_inactivity"),
        ],
        REPO_B: [wf("ok")],
    }
    aggregate = est.evaluate_estate_liveness(
        FakeGitHub(estate), now=NOW, repositories=(REPO_A, REPO_B)
    )
    assert aggregate.status == est.DISABLED
    assert f"{REPO_A} {path_of('tick')} STALE" in aggregate.detail
    assert f"{REPO_A} {path_of('off')} DISABLED" in aggregate.detail
    assert "ok.yml" not in aggregate.detail


def test_the_aggregate_is_unverifiable_only_when_nothing_else_is_red() -> None:
    route = f"/repos/{REPO_B}/actions/workflows?per_page={est.LISTING_PAGE}"
    github = FakeGitHub(
        {REPO_A: [wf("tick")], REPO_B: [wf("ok")]},
        overrides={route: est.PeerReadError("HTTP 403")},
    )
    aggregate = est.evaluate_estate_liveness(
        github, now=NOW, repositories=(REPO_A, REPO_B)
    )
    assert aggregate.status == est.UNVERIFIABLE


def test_a_zero_cap_forces_red_and_a_cap_only_tightens() -> None:
    fresh = FakeGitHub({REPO_A: [wf("w", age=timedelta(minutes=20))]})
    assert (
        _verdicts(fresh, repositories=(REPO_A,), bound_cap=timedelta(0))[0].status
        == est.STALE
    )
    old = FakeGitHub({REPO_A: [wf("w", age=timedelta(hours=20))]})
    assert (
        _verdicts(old, repositories=(REPO_A,), bound_cap=timedelta(hours=100))[0].status
        == est.STALE
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", None),
        (None, None),
        ("  ", None),
        ("0", timedelta(0)),
        ("2.5", timedelta(hours=2.5)),
    ],
)
def test_the_cap_parses(raw, expected) -> None:
    assert est.parse_bound_cap_hours(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "abc", "inf", "nan", "1h"])
def test_a_bad_cap_is_rejected(raw) -> None:
    with pytest.raises(ValueError):
        est.parse_bound_cap_hours(raw)


# --- the real reader ----------------------------------------------------------------


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_the_reader_sends_the_token_only_when_there_is_one() -> None:
    seen = []

    def opener(request, timeout):
        seen.append((request.full_url, request.get_header("Authorization"), timeout))
        return _Response(json.dumps({"state": "active"}).encode())

    assert est.github_getter("t0ken", timeout=3, opener=opener)("/x") == {
        "state": "active"
    }
    assert est.github_getter("", opener=opener)("/y") == {"state": "active"}
    assert seen == [
        ("https://api.github.com/x", "Bearer t0ken", 3),
        ("https://api.github.com/y", None, est.API_TIMEOUT_SECONDS),
    ]


@pytest.mark.parametrize(
    "failure",
    [
        HTTPError("https://api.github.com/x", 401, "Unauthorized", {}, None),
        URLError("dns"),
        TimeoutError("slow"),
    ],
)
def test_the_reader_turns_every_transport_failure_into_a_read_error(failure) -> None:
    def opener(_request, timeout):
        raise failure

    with pytest.raises(est.PeerReadError):
        est.github_getter("t", opener=opener)("/x")


def test_the_reader_rejects_a_body_that_is_not_json() -> None:
    with pytest.raises(est.PeerReadError):
        est.github_getter("t", opener=lambda _r, timeout: _Response(b"<html>"))("/x")


# --- review of d862872 -----------------------------------------------------------------

FLOW = "on:\n  schedule: [{cron: '41 */6 * * *'}]\n"
FLOW_ITEM = "on:\n  schedule:\n    - {cron: '41 */6 * * *'}\n"
QUOTED_KEY = "on:\n  schedule:\n    - \"cron\": '41 */6 * * *'\n"
QUOTED_ON = "\"on\":\n  schedule:\n    - cron: '41 */6 * * *'\n"
SCHEDULE_IN_RUN_BLOCK = (
    "on:\n  push:\njobs:\n  j:\n    steps:\n      - run: |\n"
    "          cron: '0 1 * * *'\n"
)


@pytest.mark.parametrize("text", [FLOW, FLOW_ITEM, QUOTED_KEY, QUOTED_ON, SIX_HOURLY])
def test_every_yaml_shape_of_a_schedule_is_measured(text) -> None:
    (verdict,) = _verdicts(
        FakeGitHub({REPO_A: [wf("w", text, age=timedelta(hours=14))]}),
        repositories=(REPO_A,),
    )
    assert verdict.status == est.STALE, verdict
    assert "13.0h bound" in verdict.detail


def test_a_cron_line_inside_a_run_block_is_not_a_schedule() -> None:
    github = FakeGitHub({REPO_A: [wf("w", SCHEDULE_IN_RUN_BLOCK, age=None), wf("t")]})
    assert [v.path for v in _verdicts(github, repositories=(REPO_A,))] == [path_of("t")]


@pytest.mark.parametrize(
    "text",
    [
        "on: [unclosed\n  schedule: {",
        "on:\n  schedule:\n    - {}\n",
        "on:\n  schedule:\n    - cron: ''\n",
        "on:\n  schedule: nightly\n",
        "on:\n  schedule:\n    - cron: 5\n",
    ],
)
def test_invalid_yaml_or_a_schedule_without_a_cron_is_invalid(text) -> None:
    (verdict,) = _verdicts(
        FakeGitHub({REPO_A: [wf("w", text, age=timedelta(hours=1))]}),
        repositories=(REPO_A,),
    )
    assert verdict.status == est.INVALID, verdict


def test_a_sunday_written_as_seven_is_measured() -> None:
    assert est.largest_gap(["0 1 * * 7"]) == timedelta(days=7)
    assert est.largest_gap(["0 1 * * 5-7"]) == est.largest_gap(["0 1 * * 5,6,0"])


@pytest.mark.parametrize(
    ("cron", "gap"),
    [
        ("0 0 29-31 * *", timedelta(days=57)),  # Jan 31 -> Mar 29 in a common year
        ("0 0 30 * *", timedelta(days=60)),  # Jan 30 -> Mar 30, leap year
        ("0 0 1 3,6,9,12 *", timedelta(days=92)),  # Mar 1 -> Jun 1
    ],
)
def test_calendar_edge_crons_are_measured_by_their_real_largest_gap(cron, gap) -> None:
    assert est.largest_gap([cron]) == gap


def test_a_cron_that_fires_once_in_the_window_is_invalid_not_a_guess() -> None:
    with pytest.raises(est.ScheduleError, match="fewer than twice"):
        est.largest_gap(["0 0 29 2 *"])


def test_a_missing_or_malformed_total_count_on_the_404_path_is_red() -> None:
    for bad in ({}, {"total_count": "3"}, {"total_count": None}):
        w = wf("gone")
        base = f"/repos/{REPO_A}/actions/workflows/{w['id']}"
        overrides = _gone(w)
        overrides[f"{base}/runs?event=schedule&per_page={est.SCHEDULED_PAGE}"] = bad
        (verdict,) = _verdicts(
            FakeGitHub({REPO_A: [w]}, overrides=overrides), repositories=(REPO_A,)
        )
        assert verdict.status == est.UNVERIFIABLE, (bad, verdict)


@pytest.mark.parametrize(
    "run",
    [
        _run(timedelta(hours=1), conclusion="startup_failure"),
        _run(timedelta(hours=3), status="queued", conclusion=None),
    ],
)
def test_scheduled_runs_that_all_failed_to_start_are_red_even_for_a_young_file(
    run,
) -> None:
    w = wf("w", age=None, changed_age=timedelta(hours=2))
    w["scheduled"] = w["unfiltered"] = [run]
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    assert verdict.status == est.STALE, verdict
    assert "none started a job" in verdict.detail


def test_a_real_listing_shape_without_the_deleted_workflow_discovers_the_rest() -> None:
    # Live 2026-11-05: truealpha scheduler-liveness.yml answers state=deleted by
    # name but is absent from the listing. The check cannot see what the listing
    # hides, and it must not invent it.
    entry = {
        "id": 1,
        "node_id": "W_x",
        "name": "tick",
        "path": path_of("tick"),
        "state": "active",
        "created_at": "2026-09-22T14:40:45.000+08:00",
        "updated_at": "2026-09-22T14:40:45.000+08:00",
        "url": "https://api.github.com/repos/o/a/actions/workflows/1",
        "html_url": "https://github.com/o/a/blob/main/x",
        "badge_url": "https://github.com/o/a/workflows/tick/badge.svg",
    }
    w = wf("tick", wid=1)
    github = FakeGitHub({REPO_A: [w]})
    github.routes[f"/repos/{REPO_A}/actions/workflows?per_page={est.LISTING_PAGE}"] = {
        "total_count": 1,
        "workflows": [entry],
    }
    verdicts = _verdicts(github, repositories=(REPO_A,))
    assert [(v.path, v.status) for v in verdicts] == [(path_of("tick"), est.OK)]


def test_the_aggregate_names_each_red_workflow_as_a_unit_without_readings() -> None:
    estate = {
        REPO_A: [
            wf("tick", age=timedelta(days=2)),
            wf("off", state="disabled_inactivity"),
        ],
        REPO_B: [wf("ok")],
    }
    aggregate = est.evaluate_estate_liveness(
        FakeGitHub(estate), now=NOW, repositories=(REPO_A, REPO_B)
    )
    assert aggregate.units == (
        f"{REPO_A}:{path_of('off')}:DISABLED",
        f"{REPO_A}:{path_of('tick')}:STALE",
    )
    other_age = FakeGitHub(
        {
            REPO_A: [
                wf("tick", age=timedelta(days=9)),
                wf("off", state="disabled_inactivity"),
            ],
            REPO_B: [wf("ok")],
        }
    )
    again = est.evaluate_estate_liveness(
        other_age, now=NOW, repositories=(REPO_A, REPO_B)
    )
    assert again.units == aggregate.units


# --- #1451: edges of the unstarted-run rule and of the schedule reader --------------------


def _estate_for_runs(*, scheduled, unfiltered=None):
    w = wf("w", age=None, changed_age=timedelta(hours=2))
    w["scheduled"] = list(scheduled)
    w["unfiltered"] = list(scheduled if unfiltered is None else unfiltered)
    (verdict,) = _verdicts(FakeGitHub({REPO_A: [w]}), repositories=(REPO_A,))
    return verdict


def _queued(age, run_id=1):
    return _run(age, status="queued", conclusion=None, run_id=run_id)


@pytest.mark.parametrize(
    ("age", "status"),
    [
        (timedelta(minutes=1), est.OK),  # the first tick of a new workflow still waits
        (timedelta(minutes=59), est.OK),
        (timedelta(minutes=61), est.STALE),
        (timedelta(hours=3), est.STALE),
    ],
)
def test_a_queued_run_is_red_only_after_the_start_allowance(age, status) -> None:
    assert est.QUEUED_RUN_ALLOWANCE == timedelta(hours=1)
    verdict = _estate_for_runs(scheduled=[_queued(age)])
    assert verdict.status == status, verdict


def test_a_startup_failure_is_red_at_once_and_beside_a_young_queued_run() -> None:
    failed = _run(timedelta(minutes=1), conclusion="startup_failure", run_id=1)
    assert _estate_for_runs(scheduled=[failed]).status == est.STALE
    both = _estate_for_runs(scheduled=[_queued(timedelta(minutes=1), 2), failed])
    assert both.status == est.STALE, both


@pytest.mark.parametrize(
    ("second_id", "count"), [(7, "1 scheduled run and"), (8, "2 scheduled runs and")]
)
def test_a_run_in_both_listings_counts_once(second_id, count) -> None:
    verdict = _estate_for_runs(
        scheduled=[_queued(timedelta(hours=3), 7)],
        unfiltered=[_queued(timedelta(hours=3), second_id)],
    )
    assert verdict.status == est.STALE and count in verdict.detail, verdict


@pytest.mark.parametrize(
    "text",
    ["on: schedule\n", "on: [push, schedule]\n", "on:\n  schedule: []\n"],
)
def test_a_schedule_event_without_a_usable_cron_is_invalid_and_names_the_file(
    text,
) -> None:
    (verdict,) = _verdicts(
        FakeGitHub({REPO_A: [wf("w", text)]}), repositories=(REPO_A,)
    )
    assert verdict.status == est.INVALID, verdict
    assert path_of("w") in verdict.detail and "cron" in verdict.detail


@pytest.mark.parametrize(
    ("text", "crons"),
    [
        (DAILY, ["17 2 * * *"]),
        (NOT_SCHEDULED, []),
        ("on: push\n", []),
        ("on: [push, workflow_dispatch]\n", []),
    ],
)
def test_only_a_schedule_event_makes_a_workflow_scheduled(text, crons) -> None:
    assert est.schedule_crons(text) == crons


@pytest.mark.parametrize(
    ("ahead", "status"),
    [
        (timedelta(seconds=60), est.OK),  # within the 300 s clock-skew limit
        (timedelta(seconds=301), est.UNVERIFIABLE),
        (timedelta(hours=2), est.UNVERIFIABLE),
        (timedelta(days=3650), est.UNVERIFIABLE),
    ],
)
def test_a_queued_run_dated_in_the_future_is_unverifiable_beyond_the_skew(
    ahead, status
) -> None:
    verdict = _estate_for_runs(scheduled=[_queued(-ahead)])
    assert verdict.status == status, verdict


def test_the_future_run_message_names_the_workflow_and_the_timestamp() -> None:
    ahead = timedelta(hours=2)
    verdict = _estate_for_runs(scheduled=[_queued(-ahead)])
    assert path_of("w") in verdict.detail and _iso(NOW + ahead) in verdict.detail


# --- #1484: cancelled/skipped runs are not ticks and newest_tick checks clock skew ---------


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped"])
@pytest.mark.parametrize("age", [timedelta(minutes=5), timedelta(hours=3)])
def test_a_cancelled_or_skipped_scheduled_run_is_not_a_tick(conclusion, age) -> None:
    run = {
        **_run(age, conclusion=conclusion),
        "run_started_at": _iso(NOW - age),
    }
    verdict = _estate_for_runs(scheduled=[run])
    assert verdict.status == est.STALE, verdict


def test_a_cancelled_run_alongside_a_fresh_started_run_is_green() -> None:
    cancelled = {
        **_run(timedelta(minutes=5), conclusion="cancelled", run_id=1),
        "run_started_at": _iso(NOW - timedelta(minutes=5)),
    }
    succeeded = _run(timedelta(hours=2), conclusion="success", run_id=2)
    verdict = _estate_for_runs(scheduled=[cancelled, succeeded])
    assert verdict.status == est.OK, verdict
    assert "2.0h old" in verdict.detail


@pytest.mark.parametrize(
    ("ahead", "status"),
    [
        (timedelta(seconds=60), est.OK),
        (timedelta(seconds=300), est.OK),
        (timedelta(seconds=301), est.UNVERIFIABLE),
        (timedelta(hours=2), est.UNVERIFIABLE),
    ],
)
def test_a_started_tick_dated_in_the_future_is_unverifiable_beyond_the_skew(
    ahead, status
) -> None:
    verdict = _estate_for_runs(scheduled=[_run(-ahead, conclusion="success")])
    assert verdict.status == status, verdict
    if status == est.UNVERIFIABLE:
        assert "clock skew" in verdict.detail


def test_load_estate_repositories_picks_up_new_repo_from_repos_yaml(tmp_path) -> None:
    repos_file = tmp_path / "repos.yaml"
    repos_file.write_text(
        "repositories:\n"
        "  - id: infra2\n"
        "    source: https://github.com/wangzitian0/infra2\n"
        "  - id: new_app\n"
        "    source: https://github.com/wangzitian0/new_app.git\n",
        encoding="utf-8",
    )
    assert est._load_estate_repositories(repos_file) == (
        "wangzitian0/infra2",
        "wangzitian0/new_app",
    )
