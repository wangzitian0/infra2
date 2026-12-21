"""Who started and who approved each production run: the pairs and the board row (#2517).

The API answers are recorded shapes of the real ones (runs of 2026-12-18 and 2026-12-21,
trimmed to the fields that the module reads). Each pair that the owner decision of
2026-12-21 (wangzitian0/dev_env#658) calls unexpected has one case.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

from common.delivery import production_approvals as pa

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
AI, OWNER = "wangzitian-ai", "wangzitian0"
PROD_TITLE = "Reconcile IaC Inputs (PROD v4.10.54)"


def _run(
    run_id: int,
    actor: str,
    *,
    trigger: str = "",
    status: str = "completed",
    title: str = PROD_TITLE,
) -> dict:
    return {
        "id": run_id,
        "display_title": title,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
        "created_at": "2026-12-21T04:08:45Z",
        "status": status,
        "actor": {"login": actor},
        "triggering_actor": {"login": trigger or actor},
    }


def _job(name: str, *, steps: int = 16, conclusion: str | None = "success") -> dict:
    return {"name": name, "conclusion": conclusion, "steps": [{}] * steps}


OPERATION = "operation (deploy, smoke, marker)"
#: The real jobs of a promotion: ``pre`` always runs, the sync job is skipped.
_PRE = [
    _job("pre (guards and upstream record)", steps=8),
    _job("sync-inputs (app release PR and SDK pin PR)", steps=0, conclusion="skipped"),
]


def _approval(login: str, state: str = "approved") -> dict:
    """The recorded shape of ``GET /actions/runs/{id}/approvals`` (user and environment trimmed)."""
    return {
        "user": {"login": login, "id": 1},
        "state": state,
        "comment": "",
        "environments": [{"name": "production"}],
    }


def _read(
    runs: dict[str, list[dict]],
    jobs: dict[int, list[dict]],
    approvals: dict[int, list[dict]],
    **kw,
):
    """The report over the scripted answers, and each URL that it asked for."""
    seen: list[str] = []

    def opener(request, timeout=0):
        url = request.full_url
        seen.append(url)
        if "/actions/workflows/" in url:
            # A workflow with no scripted run has no run in the window.
            items = next(
                (v for k, v in runs.items() if f"/workflows/{k}/runs" in url), []
            )
            return io.BytesIO(json.dumps({"workflow_runs": items}).encode())
        for run_id, items in jobs.items():
            if url.endswith(f"/runs/{run_id}/jobs?filter=all&per_page=100"):
                return io.BytesIO(json.dumps({"jobs": items}).encode())
        for run_id, items in approvals.items():
            if url.endswith(f"/runs/{run_id}/approvals"):
                return io.BytesIO(json.dumps(items).encode())
        raise AssertionError(f"unscripted request {url}")

    report = pa.read("o/r", "token", now=NOW, opener=opener, **kw)
    return report, seen


def _one(
    actor: str,
    approvals: list[dict],
    *,
    trigger: str = "",
    status: str = "completed",
    job_steps: int = 16,
):
    """The report of one promotion run that has the production job ``operation``."""
    run = _run(7, actor, trigger=trigger, status=status)
    jobs = [
        *_PRE,
        _job(
            OPERATION, steps=job_steps, conclusion=None if job_steps == 0 else "success"
        ),
    ]
    report, _ = _read({"reconcile-iac-inputs.yml": [run]}, {7: jobs}, {7: approvals})
    assert report.error == "" and report.unreadable == ()
    assert len(report.runs) == 1
    return report.runs[0]


def _codes(run: pa.ProductionRun) -> list[str]:
    return [code for code, _ in run.findings()]


def test_the_expected_pair_has_no_finding() -> None:
    run = _one(AI, [_approval(OWNER)])
    assert (run.state, run.actor, run.triggering_actor) == ("started", AI, AI)
    assert [(r.login, r.state) for r in run.reviews] == [(OWNER, "approved")]
    assert _codes(run) == []


def test_a_run_started_by_the_owner_and_approved_by_the_owner() -> None:
    """The pair of every promotion before 2026-12-21 (run 50237683822 of v4.10.44)."""
    run = _one(OWNER, [_approval(OWNER)])
    assert _codes(run) == ["starter", "self_approval"]
    assert dict(run.findings())["starter"] == f"starter {OWNER}"


def test_an_approver_who_is_the_starter() -> None:
    run = _one(AI, [_approval(AI)])
    assert _codes(run) == ["self_approval"]
    assert dict(run.findings())["self_approval"] == f"approver {AI} is the starter"


def test_a_job_that_started_with_no_approval_record() -> None:
    assert _codes(_one(AI, [])) == ["no_approval"]


def test_a_rejected_approval_followed_by_a_job_that_started() -> None:
    assert _codes(_one(AI, [_approval(OWNER, "rejected"), _approval(OWNER)])) == [
        "rejected"
    ]
    assert _codes(_one(AI, [_approval(OWNER, "rejected")])) == [
        "no_approval",
        "rejected",
    ]


def test_an_approver_other_than_the_owner() -> None:
    run = _one(AI, [_approval("someone")])
    assert _codes(run) == ["approver"]
    assert dict(run.findings())["approver"] == "approver someone"


def test_a_rerun_by_the_owner_names_the_login_that_triggered_it() -> None:
    """``actor`` is the first starter; ``triggering_actor`` is who pressed the rerun."""
    run = _one(AI, [_approval(OWNER)], trigger=OWNER)
    # The owner who pressed the rerun and then approved it is a starter who approved.
    assert _codes(run) == ["starter", "self_approval"]
    assert dict(run.findings())["starter"] == f"starter {OWNER}"


def test_a_run_that_waits_for_approval_is_shown_and_only_its_starter_is_judged() -> (
    None
):
    """Run 50725941054 of v4.10.54 at 2026-12-21T04:09Z: the job waits, with no step."""
    waiting = _one(AI, [], status="waiting", job_steps=0)
    assert (waiting.state, _codes(waiting)) == ("waiting", [])
    assert _codes(_one(OWNER, [], status="waiting", job_steps=0)) == ["starter"]


def test_a_run_whose_job_never_started_is_idle_and_not_a_deploy() -> None:
    idle = _one(AI, [], job_steps=0)
    assert (idle.state, _codes(idle)) == ("idle", [])


def test_a_run_with_no_production_job_is_not_a_production_run() -> None:
    """A promotion that stopped in ``pre`` skips ``operation``; a plain deploy skips the bootstrap job."""
    skipped = [*_PRE, _job(OPERATION, steps=0, conclusion="skipped")]
    deploy = [
        _job("deploy_v2 staging", steps=17),
        _job("update iac_runner bootstrap", steps=0, conclusion="skipped"),
    ]
    report, seen = _read(
        {
            "reconcile-iac-inputs.yml": [_run(1, AI)],
            "deploy.yml": [_run(2, OWNER, title="Deploy (deploy_v2)")],
        },
        {1: skipped, 2: deploy},
        {1: [], 2: []},
    )
    assert report.runs == ()
    # Neither run reaches the approvals read.
    assert not [url for url in seen if url.endswith("/approvals")]


def test_runs_that_cannot_reach_a_production_job_are_not_read() -> None:
    """A staging train, and a Preview check of ``deploy.yml``, cost no job read."""
    report, seen = _read(
        {
            "reconcile-iac-inputs.yml": [
                _run(1, AI, title="Reconcile IaC Inputs (staging v4.10.53)")
            ],
            "deploy.yml": [_run(2, AI, title="Preview check truealpha abc123")],
        },
        {},
        {},
    )
    assert report.runs == ()
    assert not [url for url in seen if "/runs/" in url and "/workflows/" not in url]


def test_the_other_workflows_and_the_bootstrap_job_are_production_runs() -> None:
    report, _ = _read(
        {
            "deploy.yml": [_run(2, AI, title="Deploy (deploy_v2)")],
            "apply-observability.yml": [
                _run(3, AI, title="Apply Observability (apply main)")
            ],
            "deploy-cloudflare-watchdog.yml": [
                _run(4, OWNER, title="Deploy Cloudflare Watchdog")
            ],
        },
        {
            2: [
                _job("deploy_v2 staging", steps=17),
                _job("update iac_runner bootstrap", steps=9),
            ],
            3: [_job("reconcile SigNoz alerts + dashboard", steps=12)],
            4: [_job("Deploy Cloudflare Watchdog", steps=7)],
        },
        {2: [_approval(OWNER)], 3: [_approval(OWNER)], 4: [_approval(OWNER)]},
    )
    assert {(run.run_id, run.workflow): _codes(run) for run in report.runs} == {
        (2, "deploy.yml"): [],
        (3, "apply-observability.yml"): [],
        # The workflow checks that the actor is the repository owner: it cannot start as the agent.
        (4, "deploy-cloudflare-watchdog.yml"): ["starter", "self_approval"],
    }


def test_a_run_that_cannot_be_read_is_named_and_the_others_stay() -> None:
    def opener(request, timeout=0):
        url = request.full_url
        if "/workflows/reconcile-iac-inputs.yml/runs" in url:
            return io.BytesIO(
                json.dumps({"workflow_runs": [_run(1, AI), _run(2, AI)]}).encode()
            )
        if "/workflows/" in url:
            return io.BytesIO(json.dumps({"workflow_runs": []}).encode())
        if "/runs/1/jobs" in url:
            raise ValueError("bad body")
        if "/runs/2/jobs" in url:
            return io.BytesIO(json.dumps({"jobs": [*_PRE, _job(OPERATION)]}).encode())
        return io.BytesIO(json.dumps([_approval(OWNER)]).encode())

    report = pa.read("o/r", "token", now=NOW, opener=opener)
    assert [run.run_id for run in report.runs] == [2]
    assert report.unreadable == ("run 1 (ValueError)",)
    assert "1 次读不到" in report.row()[1]
    assert report.lines() == ["❔ 读不到：run 1 (ValueError)"]


def test_a_failed_listing_is_an_error_on_the_report_not_an_exception() -> None:
    def opener(request, timeout=0):
        raise PermissionError("Resource not accessible by integration")

    report = pa.read("o/r", "token", now=NOW, opener=opener)
    assert report.error.startswith("PermissionError")
    label, value = report.row()
    assert value.startswith("❔ 未读取（PermissionError")
    assert "12-21" in label


def test_the_window_starts_at_the_owner_decision_and_is_never_longer_than_the_lookback() -> (
    None
):
    _, seen = _read({"reconcile-iac-inputs.yml": []}, {}, {})
    assert "created=%3E%3D2026-12-20T16:00:00Z" in seen[0]
    later = datetime(2027, 1, 20, tzinfo=timezone.utc)
    seen2: list[str] = []

    def opener(request, timeout=0):
        seen2.append(request.full_url)
        return io.BytesIO(json.dumps({"workflow_runs": []}).encode())

    pa.read("o/r", "token", now=later, opener=opener)
    assert "created=%3E%3D2027-01-06T00:00:00Z" in seen2[0]


def test_more_runs_than_the_pages_hold_is_an_error() -> None:
    page = {
        "workflow_runs": [
            _run(n, AI, title="Reconcile IaC Inputs (staging v1.0.0)")
            for n in range(pa._PAGE_SIZE)
        ]
    }

    def opener(request, timeout=0):
        return io.BytesIO(json.dumps(page).encode())

    report = pa.read("o/r", "token", now=NOW, opener=opener)
    assert "more than 500 runs of reconcile-iac-inputs.yml" in report.error


def _run_of(
    run_id, actor, state, reviews=(), created="2026-12-21T04:00:00Z", title=PROD_TITLE
):
    return pa.ProductionRun(
        run_id, "w", title, f"u{run_id}", created, actor, actor, state, tuple(reviews)
    )


def test_the_row_and_the_lines() -> None:
    good = _run_of(1, AI, "started", [pa.Review(OWNER, "approved")])
    bad = _run_of(
        2, OWNER, "started", [pa.Review(OWNER, "approved")], "2026-12-22T04:00:00Z"
    )
    wait = _run_of(3, AI, "waiting", created="2026-12-22T05:00:00Z")

    clean = pa.Report(pa.OBSERVED_FROM, (good, wait))
    assert clean.row() == (
        "生产审批（自 12-21 起）",
        f"✅ 1 次已启动 · 1 次等待批准 · 起动 {AI}，批准 {OWNER}",
    )
    assert clean.lines() == []

    flagged = pa.Report(pa.OBSERVED_FROM, (good, bad, wait))
    assert flagged.row()[1] == "❌ 2 次已启动 · 1 次等待批准 · 1 个异常"
    assert flagged.lines() == [
        f"❌ {PROD_TITLE} · [run 2](u2) · starter {OWNER}；approver {OWNER} is the starter"
    ]


def test_the_card_lists_the_newest_findings_and_counts_the_rest() -> None:
    runs = tuple(
        _run_of(n, OWNER, "waiting", created=f"2026-12-22T0{n}:00:00Z", title=f"t{n}")
        for n in range(1, 9)
    )
    lines = pa.Report(pa.OBSERVED_FROM, runs).lines()
    assert len(lines) == pa.MAX_LISTED + 1
    assert "t8" in lines[0] and "另有 2 个异常" in lines[-1]


def test_the_card_is_green_red_or_orange() -> None:
    at = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
    good = _run_of(1, AI, "started", [pa.Review(OWNER, "approved")])
    bad = _run_of(2, OWNER, "started", [pa.Review(OWNER, "approved")])

    def templated(report: pa.Report) -> tuple[str, str]:
        made = pa.card(report, at=at)
        return made["header"]["template"], json.dumps(made, ensure_ascii=False)

    template, text = templated(pa.Report(pa.OBSERVED_FROM, (good,)))
    assert template == "green" and "生产审批 2026-12-22 13:00 UTC+8" in text
    template, text = templated(pa.Report(pa.OBSERVED_FROM, (good, bad)))
    assert template == "red" and "run 2" in text and f"starter {OWNER}" in text
    template, text = templated(pa.Report(pa.OBSERVED_FROM, error="HTTPError: 403"))
    assert template == "orange" and "❔ 未读取（HTTPError: 403）" in text


def _tool(monkeypatch, report, collect):
    """``tools/delivery_board.py`` main with the board and the read scripted; the cards sent."""
    from tools import delivery_board as tool

    sent = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.delenv("DELIVERY_BOARD_DRY_RUN", raising=False)
    monkeypatch.setattr(
        tool, "deliver_report_card", lambda env, card, **kw: sent.append(card)
    )
    monkeypatch.setattr(tool, "collect_board", collect)
    monkeypatch.setattr(tool, "write_signoz", lambda board, env: "")
    monkeypatch.setattr(
        tool.production_approvals, "read", lambda repo, token, **kw: report
    )
    return tool, sent


def test_the_tool_sends_the_production_card_after_the_board(monkeypatch) -> None:
    from common.tests.test_delivery_board import _board

    bad = _run_of(2, OWNER, "started", [pa.Review(OWNER, "approved")])
    tool, sent = _tool(
        monkeypatch, pa.Report(pa.OBSERVED_FROM, (bad,)), lambda *a, **kw: _board()
    )
    assert tool.main() == 0
    assert [card["header"]["title"]["content"].split()[0] for card in sent] == [
        "交付日报",
        "生产审批",
    ]
    assert "run 2" in json.dumps(sent[1], ensure_ascii=False)


def test_a_day_with_no_board_still_sends_the_production_card(monkeypatch) -> None:
    def refused(*args, **kwargs):
        raise RuntimeError("no delivery ledger entry")

    report = pa.Report(pa.OBSERVED_FROM, error="HTTPError: 403")
    tool, sent = _tool(monkeypatch, report, refused)
    assert tool.main() == 1
    assert [card["header"]["title"]["content"].split()[0] for card in sent] == [
        "交付日报",
        "生产审批",
    ]
    assert "❔ 未读取（HTTPError: 403）" in json.dumps(sent[1], ensure_ascii=False)


def test_a_dry_run_sends_no_card(monkeypatch, capsys) -> None:
    from common.tests.test_delivery_board import _board

    tool, sent = _tool(
        monkeypatch, pa.Report(pa.OBSERVED_FROM), lambda *a, **kw: _board()
    )
    monkeypatch.setenv("DELIVERY_BOARD_DRY_RUN", "1")
    assert tool.main() == 0
    assert sent == []
    assert "生产审批（自 12-21 起）: ✅ 0 次已启动" in capsys.readouterr().out


def test_every_job_with_the_production_environment_has_a_source() -> None:
    """A workflow that gets a production job needs a source here, or its runs are not read."""
    found = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        for job_id, job in jobs.items():
            environment = job.get("environment")
            name = (
                environment.get("name")
                if isinstance(environment, dict)
                else environment
            )
            if "production" not in str(name or ""):
                continue
            literal = str(job.get("name") or job_id).split("${{")[0].strip()
            found.append((path.name, literal))
    assert len(found) >= 5, "the scan reads nothing"
    by_workflow = {source.workflow: source.jobs for source in pa.SOURCES}
    missing = [
        (workflow, literal)
        for workflow, literal in found
        if not any(
            prefix.startswith(literal) or literal.startswith(prefix)
            for prefix in by_workflow.get(workflow, ())
        )
    ]
    assert missing == []


def test_a_rejection_by_the_starter_is_no_self_approval() -> None:
    """Only an approving login counts as an approver who is a starter."""
    run = _one(AI, [_approval(AI, "rejected"), _approval(OWNER)])
    assert _codes(run) == ["rejected"]


def test_a_read_that_runs_out_of_time_names_the_runs_it_did_not_read(
    monkeypatch,
) -> None:
    calls = []
    monkeypatch.setattr(
        pa.time,
        "monotonic",
        lambda: 1000.0 if calls.append(1) or len(calls) > 1 else 0.0,
    )
    report, _ = _read({"reconcile-iac-inputs.yml": [_run(1, AI)]}, {}, {})
    assert report.runs == () and report.error == ""
    assert report.unreadable == ("run 1 (time budget)",)
