"""The Preview train picks each App main commit once and always tears the slot down (#2321)."""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from common.deploy import preview_train as train

# finance_report is this module's example App (common/tests/conftest.py).
pytestmark = pytest.mark.usefixtures("finance_report_attached")

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _commits(*pairs: tuple[str, str]) -> list[dict]:
    """Rows of the commits API, newest first: (sha char, HH:MM)."""
    return [
        {"sha": c * 40, "commit": {"committer": {"date": f"2026-12-09T{hm}:00Z"}}}
        for c, hm in pairs
    ]


def test_candidates_take_the_newest_unchecked_commit_of_the_app_that_waits_longest():
    commits = {
        "finance_report/app": (
            "o/fr",
            _commits(("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
        "truealpha/app": ("o/ta", _commits(("e", "10:30"), ("d", "08:00"))),
    }
    done = {"a" * 40}

    picked = train.candidates(commits, done.__contains__)

    # finance_report: the tip c, which also carries b; it waits since b (10:00). truealpha:
    # nothing checked in the window, so the tip e; it waits since d (08:00) and goes first.
    assert [(c.service, c.sha[0], c.waiting_since.hour) for c in picked] == [
        ("truealpha/app", "e", 8),
        ("finance_report/app", "c", 10),
    ]
    assert train.candidates(commits, (done | {"c" * 40, "e" * 40}).__contains__) == []


def test_plan_skips_a_commit_whose_check_started_inside_the_hold(monkeypatch):
    commits = {
        "finance_report/app": ("o/fr", _commits(("c", "11:00"))),
        "truealpha/app": ("o/ta", _commits(("e", "10:30"))),
    }
    monkeypatch.setattr(
        train, "preview_apps", lambda: {s: r for s, (r, _) in commits.items()}
    )
    artifact_calls: list[str] = []

    def get_json(path, *a):
        if "/actions/workflows/" in path:
            return {"workflow_runs": []}
        if "/actions/artifacts" in path:
            artifact_calls.append(path)
            return {
                "total_count": 2,
                "artifacts": [
                    {
                        "name": f"{train.START_PREFIX}{'e' * 40}",
                        "created_at": (NOW - timedelta(minutes=5)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    },
                    {
                        "name": f"{train.START_PREFIX}{'c' * 40}",
                        "created_at": (NOW - train.STARTED_HOLD).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    },
                ],
            }
        if "/check-runs" in path:
            return {"check_runs": [{"status": "completed"}]}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": []}
        return next(rows for _, (r, rows) in commits.items() if f"/repos/{r}/" in path)

    monkeypatch.setattr(train, "get_json", get_json)

    # truealpha e waits longer, but its check started 5 minutes ago: it runs, so the
    # dispatch of finance_report c waits behind it. A marker as old as the hold is a dead run.
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert (picked.service, picked.sha[0]) == ("finance_report/app", "c")
    assert artifact_calls == ["/repos/o/infra2/actions/artifacts?per_page=100&page=1"]


def test_fetch_workflow_artifacts_paginates_until_last_page(monkeypatch):
    pages = {
        1: {
            "total_count": 101,
            "artifacts": [{"name": f"a-{i}"} for i in range(100)],
        },
        2: {
            "total_count": 101,
            "artifacts": [{"name": "target-record"}],
        },
    }
    seen_paths: list[str] = []

    def fake_get_json(path, *a):
        seen_paths.append(path)
        page = int(path.split("&page=")[1])
        return pages[page]

    monkeypatch.setattr(train, "get_json", fake_get_json)
    rows = train.fetch_workflow_artifacts("o/infra2", "t")
    assert len(rows) == 101
    assert rows[-1]["name"] == "target-record"
    assert seen_paths == [
        "/repos/o/infra2/actions/artifacts?per_page=100&page=1",
        "/repos/o/infra2/actions/artifacts?per_page=100&page=2",
    ]


def test_preview_train_and_deploy_check_workflow_wiring():
    from pathlib import Path
    import yaml

    root = Path(__file__).resolve().parents[2]
    preview_wf = yaml.safe_load(
        (root / ".github/workflows/preview-train.yml").read_text(encoding="utf-8")
    )
    on_block = preview_wf.get(True, preview_wf.get("on"))
    assert on_block["schedule"] == [{"cron": "*/5 * * * *"}]
    setup_step = next(
        s
        for s in preview_wf["jobs"]["plan"]["steps"]
        if s.get("uses") == "./.github/actions/train-setup"
    )
    assert setup_step["with"]["fetch_main"] == "false"

    deploy_wf = yaml.safe_load(
        (root / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    )
    deploy_steps = deploy_wf["jobs"]["deploy"]["steps"]
    cache_step = next(
        s for s in deploy_steps if s.get("uses") == "./.github/actions/app-caches"
    )
    assert cache_step["if"] == "${{ inputs.check }}"
    app_caches = yaml.safe_load(
        (root / ".github/actions/app-caches/action.yml").read_text(encoding="utf-8")
    )
    restore_steps = [
        s
        for s in app_caches["runs"]["steps"]
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
    ]
    assert len(restore_steps) == 2
    assert all("restore-keys" in s["with"] for s in restore_steps)


def test_ci_ready_waits_for_open_app_ci_and_for_a_ci_that_has_not_started():
    committed = NOW - timedelta(minutes=10)

    def ready(checks, committed_at=committed, runs=()) -> bool:
        return train.ci_ready(
            {"check_runs": [{"status": status} for status in checks]},
            {
                "workflow_runs": [
                    {"path": path, "status": status} for path, status in runs
                ]
            },
            ".github/workflows/ci.yml",
            committed_at,
            NOW,
        )

    ci, docs = ".github/workflows/ci.yml@refs/heads/main", ".github/workflows/docs.yml"
    assert not ready(["in_progress"])
    assert ready(["completed"])
    assert ready(["completed"], runs=[(ci, "completed")])
    assert not ready(["completed"], runs=[(ci, "queued")])
    # An open docs deploy of the same commit does not hold a commit whose CI is over.
    assert ready(["completed"], runs=[(docs, "in_progress"), (ci, "completed")])
    # A renamed CI: each push run is judged, as for a red commit.
    assert not ready(["completed"], runs=[(docs, "in_progress")])
    assert not ready([])
    assert ready([], committed_at=NOW - train.NO_CI_GRACE)


def test_candidates_pass_over_a_red_commit_and_take_the_next() -> None:
    commits = {
        "finance_report/app": (
            "o/fr",
            _commits(("d", "12:00"), ("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
    }
    asked: list[str] = []

    def pick(red_shas: set[str], *, tagged: str = "", done: str = "a"):
        def red(service: str, repository: str, sha: str) -> bool:
            assert (service, repository) == ("finance_report/app", "o/fr")
            asked.append(sha[0])
            # A commit is passed over once: more questions than commits is a loop.
            assert len(asked) < 20
            return sha[0] in red_shas

        return [
            (c.sha[0], c.waiting_since.hour)
            for c in train.candidates(
                commits,
                {done * 40}.__contains__,
                release_shas={"finance_report/app": {tagged * 40}} if tagged else {},
                red=red,
            )
        ]

    # Only the commit that would be picked is asked about.
    assert pick(set()) == [("d", 10)] and asked == ["d"]
    assert pick({"d"}) == [("c", 10)]
    # A red release tag does not hold the App: before the fix it would be picked forever.
    assert pick({"c"}, tagged="c") == [("d", 10)]
    # Behind a checked commit, a red release is left alone and the tip is taken.
    assert pick({"b"}, tagged="b", done="c") == [("d", 12)]
    # Every unchecked commit is red: nothing to check.
    assert pick({"b", "c", "d"}) == []


@pytest.mark.parametrize(
    ("status", "conclusion", "red"),
    [
        ("completed", "success", False),
        ("completed", "skipped", False),
        ("completed", "neutral", False),
        ("completed", "failure", True),
        ("completed", "cancelled", True),
        ("completed", "timed_out", True),
        ("completed", "startup_failure", True),
        ("completed", None, True),
        ("in_progress", None, False),
    ],
)
def test_ci_red_is_any_push_run_that_ended_without_success(
    status, conclusion, red
) -> None:
    runs = {
        "workflow_runs": [
            {"name": "docs", "status": "completed", "conclusion": "success"},
            {"name": "CI", "status": status, "conclusion": conclusion},
        ]
    }
    assert train.ci_red(runs) == (f"CI: {conclusion}" if red else "")


def test_only_the_ci_workflow_of_the_app_makes_a_commit_red() -> None:
    ci = ".github/workflows/ci.yml"

    def run(path: str, conclusion: str) -> dict:
        return {
            "name": path.rsplit("/", 1)[1],
            "path": path,
            "status": "completed",
            "conclusion": conclusion,
        }

    docs = ".github/workflows/docs.yml"
    # A failed docs deploy beside a green CI is not a red commit (finance_report fa8666a).
    both = {"workflow_runs": [run(docs, "failure"), run(ci, "success")]}
    assert train.ci_red(both, ci) == ""
    assert (
        train.ci_red({"workflow_runs": [run(docs, "success"), run(ci, "failure")]}, ci)
        == "ci.yml: failure"
    )
    assert train.ci_red(
        {"workflow_runs": [run(f"{ci}@refs/heads/main", "failure")]}, ci
    )
    # The declared workflow is not among the runs (renamed): each push run counts, never
    # "green".
    assert train.ci_red({"workflow_runs": [run(docs, "failure")]}, ci) == (
        "docs.yml: failure"
    )


def test_each_preview_app_declares_its_ci_workflow() -> None:
    assert set(train.APP_CI_WORKFLOWS) == set(train.preview_apps())


def test_plan_passes_over_a_red_tip_without_a_record_and_says_so(monkeypatch) -> None:
    commits = {
        "finance_report/app": ("o/fr", _commits(("d", "11:30"), ("c", "11:00"))),
    }
    monkeypatch.setattr(
        train, "preview_apps", lambda: {s: r for s, (r, _) in commits.items()}
    )
    asked: list[str] = []
    red: set[str] = {"d"}

    def get_json(path, *a):
        if "/actions/workflows/" in path:
            return {"workflow_runs": []}
        if "/actions/artifacts" in path:
            return {"total_count": 0, "artifacts": []}
        if "/actions/runs?head_sha=" in path:
            asked.append(path)
            sha = path.split("head_sha=")[1][0]
            conclusion = "failure" if sha in red else "success"
            run = {
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "status": "completed",
                "conclusion": conclusion,
            }
            # A failed docs deploy of the same commit is not its CI.
            docs = {
                **run,
                "name": "docs",
                "path": ".github/workflows/docs.yml",
                "conclusion": "failure",
            }
            return {"workflow_runs": [docs, run]}
        if "/check-runs" in path:
            return {"check_runs": [{"status": "completed"}]}
        if "/tags" in path:
            return []
        return commits["finance_report/app"][1]

    monkeypatch.setattr(train, "get_json", get_json)

    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked.sha[0] == "c"
    assert "finance_report/app ddddddd is not checked: App CI CI: failure" in reason
    # The push runs only: a scheduled run on the same commit is not its CI.
    assert (
        asked[0]
        == f"/repos/o/fr/actions/runs?head_sha={'d' * 40}&event=push&per_page=100"
    )

    red.add("c")
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None
    assert "ddddddd" in reason and "ccccccc" in reason


def test_plan_waits_while_the_ci_workflow_runs_though_each_check_run_is_done(
    monkeypatch,
) -> None:
    """A job that waits for another one has no check run yet, so a finished list of check
    runs is not a finished CI. The App publishes its image in such a job."""
    commits = {
        "finance_report/app": ("o/fr", _commits(("d", "11:30"), ("c", "11:00"))),
    }
    monkeypatch.setattr(
        train, "preview_apps", lambda: {s: r for s, (r, _) in commits.items()}
    )

    def get_json(path, *a):
        if "/actions/workflows/" in path:
            return {"workflow_runs": []}
        if "/actions/artifacts" in path:
            return {"total_count": 0, "artifacts": []}
        if "/actions/runs?head_sha=" in path:
            open_run = path.split("head_sha=")[1][0] == "d"
            run = {
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "status": "in_progress" if open_run else "completed",
                "conclusion": None if open_run else "success",
            }
            return {"workflow_runs": [run]}
        if "/check-runs" in path:
            return {"check_runs": [{"status": "completed"}]}
        if "/tags" in path:
            return []
        return commits["finance_report/app"][1]

    monkeypatch.setattr(train, "get_json", get_json)

    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None
    assert reason == f"finance_report/app {'d' * 7}: App CI runs"


def _plan_two_commits(monkeypatch, listing) -> None:
    """finance_report commits d (tip) and c; ``listing(sha_letter)`` gives the push runs."""
    commits = {
        "finance_report/app": ("o/fr", _commits(("d", "11:30"), ("c", "11:00"))),
    }
    monkeypatch.setattr(
        train, "preview_apps", lambda: {s: r for s, (r, _) in commits.items()}
    )

    def get_json(path, *a):
        if "/actions/workflows/" in path:
            return {"workflow_runs": []}
        if "/actions/artifacts" in path:
            return {"total_count": 0, "artifacts": []}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": [listing(path.split("head_sha=")[1][0])]}
        if "/check-runs" in path:
            return {"check_runs": [{"status": "completed"}]}
        if "/tags" in path:
            return []
        return commits["finance_report/app"][1]

    monkeypatch.setattr(train, "get_json", get_json)


def _ci_run(status: str, conclusion: str | None, started: datetime = NOW) -> dict:
    return {
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "status": status,
        "conclusion": conclusion,
        "run_started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def test_plan_passes_over_a_ci_run_that_is_stuck(monkeypatch) -> None:
    """GitHub leaves some runs queued for ever. Such a commit must not hold its App."""
    old = NOW - train.CI_RUN_HOLD - timedelta(minutes=1)
    _plan_two_commits(
        monkeypatch,
        lambda sha: (
            _ci_run("queued", None, old)
            if sha == "d"
            else _ci_run("completed", "success")
        ),
    )
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is not None and picked.sha[0] == "c"
    assert "ddddddd is not checked: App CI CI: not completed after 2 h" in reason


def test_plan_does_not_take_a_commit_that_turns_red_between_two_reads(
    monkeypatch,
) -> None:
    seen: list[str] = []

    def listing(sha: str) -> dict:
        seen.append(sha)
        if seen.count(sha) == 1:
            return _ci_run("in_progress", None)
        return _ci_run("completed", "failure")

    _plan_two_commits(monkeypatch, listing)
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None
    assert reason == f"finance_report/app {'d' * 7}: App CI runs"


@pytest.mark.parametrize("deploy_code", [0, 1])
def test_check_tears_down_and_records_whatever_the_deploy_gives(
    monkeypatch, tmp_path, deploy_code
):
    calls: list[list[str]] = []
    passwords: list[str] = []
    deploy_out = json.dumps({"detail": {"image_ref": "abcdef1"}})

    def fake_run(argv, seconds, **_):
        calls.append(list(argv))
        passwords.append(os.environ["TA_PASSWORD"])
        if "--run-hook-slot" in argv:
            return 0, json.dumps({"status": "pass"}), 1.0
        if "--down" in argv:
            return 0, "", 1.0
        return deploy_code, deploy_out, 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    for name in ("TA_EMAIL", "TA_MEMBER_EMAIL", "TA_PASSWORD"):
        monkeypatch.setenv(name, "a value of the Staging accounts")
    sha = "1" * 40

    code = train.check(
        "finance_report/app", sha, domain="example.org", repo="o/r", token="t"
    )

    record = json.loads(next(tmp_path.glob("*.json")).read_text())
    gate_calls = [c for c in calls if "--run-hook-slot" in c]
    assert calls[-1][-1] == "--down"
    # Every step of one check sees the walk accounts of that check, not the Staging ones.
    assert "--walk-env" in calls[0] and len(set(passwords)) == 1
    assert passwords[0] != "a value of the Staging accounts" and len(passwords[0]) >= 24
    assert record["env"] == "preview.runtime" and record["subject"] == f"sha:{sha}"
    if deploy_code == 0:
        assert code == 0
        assert (
            gate_calls
            and gate_calls[0][gate_calls[0].index("--version-ref") + 1] == "abcdef1"
            and gate_calls[0][gate_calls[0].index("--env") + 1] == "preview"
        )
        assert [c["name"] for c in record["checks"]] == [
            "deploy",
            "preview_gate",
            "teardown",
        ]
        assert record["checks"][2]["ok"] is True
    else:
        assert code == 1 and not gate_calls
        assert [(c["name"], c["ok"]) for c in record["checks"]] == [
            ("deploy", False),
            ("preview_gate", False),
            ("teardown", True),
        ]


def test_check_retries_teardown_once_on_timeout_and_records_teardown_failure(
    monkeypatch, tmp_path
):
    down_codes = iter((124, 124))
    calls: list[list[str]] = []

    def fake_run(argv, seconds, **kwargs):
        calls.append(list(argv))
        if "--down" in argv:
            assert kwargs == {"with_stderr": True}
            return next(down_codes), "", 1.0
        if "--run-hook-slot" in argv:
            return 0, json.dumps({"status": "pass"}), 1.0
        return 0, json.dumps({"detail": {"image_ref": "abcdef1"}}), 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "8")
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    for name in ("TA_EMAIL", "TA_MEMBER_EMAIL", "TA_PASSWORD"):
        monkeypatch.setenv(name, "staging-secret")

    code = train.check(
        "finance_report/app", "2" * 40, domain="example.org", repo="o/r", token="t"
    )

    assert code == 1
    assert sum(1 for c in calls if "--down" in c) == 2
    record = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert [(c["name"], c["ok"]) for c in record["checks"]] == [
        ("deploy", True),
        ("preview_gate", True),
        ("teardown", False),
    ]


def test_check_refuses_a_canary_or_a_short_sha_before_any_step(monkeypatch):
    monkeypatch.setattr(train, "_run", lambda *a, **k: pytest.fail("no step may run"))
    monkeypatch.setattr(train, "has_record", lambda *a: pytest.fail("no read may run"))
    assert (
        train.check(
            "todo_v4_16/app", "1" * 40, domain="example.org", repo="o/r", token="t"
        )
        == 2
    )
    assert (
        train.check(
            "truealpha/app", "1234567", domain="example.org", repo="o/r", token="t"
        )
        == 2
    )


def test_check_of_a_passing_recorded_commit_runs_no_step_unless_forced(monkeypatch):
    monkeypatch.setattr(train, "_run", lambda *a, **k: pytest.fail("no step may run"))
    monkeypatch.setattr(train, "has_passing_record", lambda *a: True)
    assert (
        train.check(
            "truealpha/app", "1" * 40, domain="example.org", repo="o/r", token="t"
        )
        == 0
    )


def test_check_reruns_failed_record_and_honors_force(monkeypatch, tmp_path):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "rec.json",
            json.dumps({"checks": [{"name": "preview_gate", "ok": False}]}),
        )
    monkeypatch.setattr(
        train,
        "get_json",
        lambda *_a, **_k: {
            "artifacts": [
                {
                    "name": train.record_name("1" * 40),
                    "expired": False,
                    "archive_download_url": "https://example.invalid/art.zip",
                }
            ]
        },
    )
    monkeypatch.setattr(
        "common.deploy.stage_record_reader._download",
        lambda *_a, **_k: buf.getvalue(),
    )
    assert not train.has_passing_record("o/r", "1" * 40, "t", lambda *_a: None)

    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    seen: list[list[str]] = []

    def fake_run(argv, _seconds, **_):
        seen.append(list(argv))
        return 0, '{"detail":{"image_ref":"img"}}', 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "_gate", lambda *_a: (0, "ok", 1.0))
    monkeypatch.setattr(train, "walk_accounts", lambda: {"TA_PASSWORD": "x"})
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "11")
    assert (
        train.check(
            "truealpha/app", "1" * 40, domain="example.org", repo="o/r", token="t"
        )
        == 0
    )
    assert seen

    monkeypatch.setattr(train, "has_passing_record", lambda *a: True)
    seen.clear()
    assert (
        train.check(
            "truealpha/app",
            "1" * 40,
            domain="example.org",
            repo="o/r",
            token="t",
            force=True,
        )
        == 0
    )
    assert seen


def test_deploy_v2_emits_binding_gap_exit_code_and_preview_train_skips_sticky_record(
    monkeypatch, tmp_path, capsys
):
    from common.deploy import v2 as dv2
    from common.security.manifest_model import BindingGap

    def raise_gap(**_kwargs):
        raise BindingGap("NEW_FLAG: is required or has no default, and has no entry")

    monkeypatch.setattr(dv2, "deploy_v2", raise_gap)
    monkeypatch.setattr(
        dv2, "service_spec", lambda _s: type("S", (), {"iac_pinned": False})()
    )
    monkeypatch.setattr(
        dv2, "deploy_type_spec", lambda _t: type("T", (), {"env": "preview"})()
    )
    monkeypatch.setattr("common.deploy.dokploy_client.get_dokploy", lambda **_k: None)

    rc = dv2.main(
        [
            "--service",
            "finance_report/app",
            "--type",
            "preview",
            "--version-ref",
            "3" * 40,
        ]
    )
    assert rc == dv2.BINDING_GAP_EXIT_CODE
    deploy_stdout = capsys.readouterr().out
    marker = json.loads(deploy_stdout.strip().splitlines()[-1])
    assert marker["error"] == "BindingGap"
    assert marker["service"] == "finance_report/app"
    assert "NEW_FLAG" in marker["message"]

    calls: list[list[str]] = []

    def fake_run(argv, _seconds, **_):
        calls.append(list(argv))
        if "--down" in argv:
            return 0, "", 1.0
        return dv2.BINDING_GAP_EXIT_CODE, deploy_stdout, 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    train_rc = train.check(
        "finance_report/app", "3" * 40, domain="example.org", repo="o/r", token="t"
    )
    assert train_rc == dv2.BINDING_GAP_EXIT_CODE
    assert calls[-1][-1] == "--down"
    assert list(tmp_path.glob("*.json")) == []


def test_plan_yields_to_active_host_train_and_ignores_skipped_hook_slot(monkeypatch):
    monkeypatch.setattr(
        train,
        "preview_apps",
        lambda: pytest.fail("should yield before reading commits"),
    )

    def busy_get_json(path, *a):
        if "/actions/workflows/" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 700,
                        "display_title": "Reconcile IaC Inputs (PROD v4.10.10)",
                    }
                ]
            }
        if "/actions/runs/700/jobs" in path:
            return {
                "jobs": [
                    {
                        "name": "operation (deploy, smoke, marker)",
                        "status": "in_progress",
                    }
                ]
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(train, "get_json", busy_get_json)
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None
    assert "yielding to the run(s) that hold the host" in reason
    assert "700" in reason

    # A non-deploy run_hook_slot (`conclusion="skipped"` on peer-wait) does NOT block Preview.
    def hook_only_get_json(path, *a):
        if "/actions/workflows/" in path:
            return {
                "workflow_runs": [
                    {
                        "id": 701,
                        "display_title": "Reconcile IaC Inputs (staging main)",
                    }
                ]
            }
        if "/actions/runs/701/jobs" in path:
            return {
                "jobs": [
                    {
                        "name": "operation (deploy, smoke, marker)",
                        "status": "in_progress",
                        "steps": [
                            {
                                "name": "Wait for peer train operation on shared host",
                                "status": "completed",
                                "conclusion": "skipped",
                            },
                            {"name": "Operation phase", "status": "in_progress"},
                        ],
                    }
                ]
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(train, "get_json", hook_only_get_json)
    assert train.active_host_runs("o/infra2", "t", lambda *_: None) == []


def test_candidates_prioritize_unrecorded_release_tag_over_tip() -> None:
    commits = {
        "truealpha/app": (
            "o/ta",
            _commits(("d", "11:30"), ("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
    }
    done = {"a" * 40}
    picked = train.candidates(
        commits,
        done.__contains__,
        release_shas={"truealpha/app": {"c" * 40}},
    )
    assert len(picked) == 1
    assert picked[0].sha == "c" * 40
    assert picked[0].waiting_since.hour == 10


def test_candidates_take_the_newest_release_commit_behind_a_checked_commit() -> None:
    """A release commit with no record of its own is checked even when a newer commit has one.

    Before, the release b rode the check of c and never got a record: its pin was then
    judged by the record of c."""
    commits = {
        "finance_report/app": (
            "o/fr",
            _commits(("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
    }
    releases = {"finance_report/app": {"b" * 40, "a" * 40}}

    picked = train.candidates(commits, {"c" * 40}.__contains__, release_shas=releases)

    # b is the newest release; the older release a is superseded and stays unchecked.
    assert [(c.sha[0], c.waiting_since.hour) for c in picked] == [("b", 10)]
    # With its own record (pass or fail) the release is not taken again.
    assert (
        train.candidates(
            commits, {"c" * 40, "b" * 40}.__contains__, release_shas=releases
        )
        == []
    )
    # The newest release is the checked commit itself: nothing older is taken.
    assert (
        train.candidates(
            commits,
            {"c" * 40}.__contains__,
            release_shas={"finance_report/app": {"c" * 40, "a" * 40}},
        )
        == []
    )
    # The release goes before a newer unchecked tip d, as a release among the unchecked
    # commits does; it waits since its own commit. The tip is taken once b has a record.
    newer = {
        "finance_report/app": (
            "o/fr",
            _commits(("d", "12:00"), ("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
    }
    picked = train.candidates(newer, {"c" * 40}.__contains__, release_shas=releases)
    assert [(c.sha[0], c.waiting_since.hour) for c in picked] == [("b", 10)]
    picked = train.candidates(
        newer, {"c" * 40, "b" * 40}.__contains__, release_shas=releases
    )
    assert [(c.sha[0], c.waiting_since.hour) for c in picked] == [("d", 12)]


def test_candidates_leave_a_release_that_was_attempted_once() -> None:
    """``attempted`` answers exactly for the release behind a checked commit: a record or a
    start marker anywhere in the listing. A check that wrote no record is not dispatched again
    before a newer commit, so it cannot hold the tip of its App."""
    commits = {
        "finance_report/app": (
            "o/fr",
            _commits(("d", "12:00"), ("c", "11:00"), ("b", "10:00"), ("a", "09:00")),
        ),
    }
    releases = {"finance_report/app": {"b" * 40}}
    done = {"c" * 40}

    def pick(attempted):
        return [
            c.sha[0]
            for c in train.candidates(
                commits, done.__contains__, release_shas=releases, attempted=attempted
            )
        ]

    assert pick(lambda sha: False) == ["b"]
    assert pick(lambda sha: sha == "b" * 40) == ["d"]


def _plan_world(
    monkeypatch, *, release_record: bool, release_marker: bool, new_tip: bool = False
):
    """The state of the review: the tip ``c`` of truealpha has a record on page 1 of the artifact
    listing, which stops there because it covers the tip; the release ``b`` behind it has none on
    that page. ``release_record`` and ``release_marker`` say what the lookup by name finds for
    ``b`` (it lies on a later page). ``new_tip`` adds an unchecked commit ``d`` after ``c``."""
    rows = [("c", "11:00"), ("b", "10:00")]
    commits = {
        "truealpha/app": (
            "o/ta",
            _commits(*([("d", "12:00")] if new_tip else []), *rows),
        )
    }
    monkeypatch.setattr(
        train, "preview_apps", lambda: {s: r for s, (r, _) in commits.items()}
    )
    calls: list[str] = []
    stamp = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    by_name = {
        train.record_name("b" * 40): release_record,
        f"{train.START_PREFIX}{'b' * 40}": release_marker,
    }

    def get_json(path, *a):
        calls.append(path)
        if "/actions/workflows/" in path:
            return {"workflow_runs": []}
        if path.endswith("/tags?per_page=30"):
            return [{"name": "v1.2.3", "commit": {"sha": "b" * 40}}]
        if "/actions/artifacts?name=" in path:
            name = urllib.parse.unquote(path.split("name=")[1].split("&")[0])
            found = by_name.get(name, False)
            return {
                "total_count": int(found),
                "artifacts": [{"name": name, "created_at": stamp}] if found else [],
            }
        if "/actions/artifacts" in path:
            return {
                "total_count": 250,
                "artifacts": [
                    {"name": train.record_name("c" * 40), "created_at": stamp}
                ],
            }
        if "/check-runs" in path:
            return {"check_runs": [{"status": "completed"}]}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": []}
        return commits["truealpha/app"][1]

    monkeypatch.setattr(train, "get_json", get_json)
    return calls


def test_plan_does_not_take_a_release_again_that_has_a_record_on_a_later_page(
    monkeypatch,
) -> None:
    """Review of the first push: the listing stops at the page that holds the tip record, so the
    release record on a later page read as "no record" and the release was dispatched at each
    tick, with no record written and the tip never checked. The exact reads by name fix it."""
    _plan_world(monkeypatch, release_record=True, release_marker=False)
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None and reason == "no new App main commit"
    # A new commit after the tip is still checked: the release does not take its place.
    _plan_world(monkeypatch, release_record=True, release_marker=False, new_tip=True)
    picked, _ = train.plan("o/infra2", "t", now=NOW)
    assert picked is not None and picked.sha[0] == "d"


def test_plan_takes_a_release_behind_a_checked_commit_that_no_check_attempted(
    monkeypatch,
) -> None:
    calls = _plan_world(monkeypatch, release_record=False, release_marker=False)
    picked, _ = train.plan("o/infra2", "t", now=NOW)
    assert picked is not None and picked.sha[0] == "b"
    # It asked for a record by name, then for a start marker by name.
    names = [
        urllib.parse.quote(train.record_name("b" * 40)),
        f"{train.START_PREFIX}{'b' * 40}",
    ]
    assert [any(n in c for c in calls) for n in names] == [True, True]


def test_plan_leaves_a_release_whose_check_started_and_wrote_no_record(
    monkeypatch,
) -> None:
    _plan_world(monkeypatch, release_record=False, release_marker=True)
    picked, reason = train.plan("o/infra2", "t", now=NOW)
    assert picked is None and reason == "no new App main commit"
    _plan_world(monkeypatch, release_record=False, release_marker=True, new_tip=True)
    picked, _ = train.plan("o/infra2", "t", now=NOW)
    assert picked is not None and picked.sha[0] == "d"


def test_audit_tips_reports_failing_latest_recorded_tip_and_passes_when_green(
    monkeypatch, tmp_path
) -> None:
    import io
    import zipfile

    findings_file = tmp_path / "findings.json"
    monkeypatch.setenv("RECORDED_CHECK_FINDINGS", str(findings_file))
    monkeypatch.setattr(train, "preview_apps", lambda: {"truealpha/app": "o/ta"})
    monkeypatch.setattr(
        train,
        "get_json",
        lambda path, *a: (
            {"workflow_runs": []}
            if "/actions/runs?head_sha=" in path
            else _commits(("b", "11:00"), ("a", "10:00"))
            if "/repos/o/ta/" in path
            else {
                "total_count": 1,
                "artifacts": [
                    {
                        "name": train.record_name("a" * 40),
                        "expired": False,
                        "created_at": "2026-12-16T10:05:00Z",
                        "archive_download_url": "https://example.invalid/a.zip",
                    }
                ],
            }
        ),
    )

    def _zip_bytes(checks: list[dict[str, object]]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("record.json", json.dumps({"checks": checks}))
        return buf.getvalue()

    monkeypatch.setattr(
        "common.deploy.stage_record_reader._download",
        lambda *_a: _zip_bytes(
            [{"name": "preview_gate", "ok": False, "detail": "failed"}]
        ),
    )
    rc, findings = train.audit_tips("o/infra2", "t")
    assert rc == 1
    assert "preview-tip:truealpha/app" in findings
    assert json.loads(findings_file.read_text(encoding="utf-8")) == findings

    monkeypatch.setattr(
        "common.deploy.stage_record_reader._download",
        lambda *_a: _zip_bytes([{"name": "preview_gate", "ok": True, "detail": "ok"}]),
    )
    rc_ok, findings_ok = train.audit_tips("o/infra2", "t")
    assert rc_ok == 0
    assert findings_ok == {}
    assert json.loads(findings_file.read_text(encoding="utf-8")) == {}


def test_audit_tips_reads_with_no_redirect_opener_and_reports_an_unreadable_newest_record(
    monkeypatch, tmp_path
) -> None:
    """A newest record that cannot be read is a finding; an older green record does not answer.

    On 2026-12-18 the guard printed "all latest recorded App Preview tips are green" while the
    newest record of the finance_report tip was red: the download followed GitHub's 302 with
    the token, the storage host answered 401, and the reader fell back to an older record."""
    import io
    import zipfile

    from common.deploy import stage_record_reader

    monkeypatch.setenv("RECORDED_CHECK_FINDINGS", str(tmp_path / "findings.json"))
    monkeypatch.setattr(train, "preview_apps", lambda: {"truealpha/app": "o/ta"})
    artifacts = [
        {
            "name": train.record_name(sha * 40),
            "expired": False,
            "created_at": created,
            "archive_download_url": f"https://example.invalid/{sha}.zip",
        }
        for sha, created in (
            ("b", "2026-12-16T11:05:00Z"),
            ("a", "2026-12-16T10:05:00Z"),
        )
    ]
    monkeypatch.setattr(
        train,
        "get_json",
        lambda path, *a: (
            {"workflow_runs": []}
            if "/actions/runs?head_sha=" in path
            else _commits(("b", "11:00"), ("a", "10:00"))
            if "/repos/o/ta/" in path
            else {"total_count": 2, "artifacts": artifacts}
        ),
    )
    green = io.BytesIO()
    with zipfile.ZipFile(green, "w") as zf:
        zf.writestr("record.json", json.dumps({"checks": [{"name": "g", "ok": True}]}))
    openers = []

    def fake_download(url, token, opener):
        openers.append(opener)
        if url.endswith("/b.zip"):
            raise OSError("HTTP Error 401: Server failed to authenticate the request")
        return green.getvalue()

    monkeypatch.setattr(stage_record_reader, "_download", fake_download)
    rc, findings = train.audit_tips("o/infra2", "t")
    assert rc == 1
    assert "could not be read" in findings["preview-tip:truealpha/app"]
    assert openers == [stage_record_reader.open_url]


def test_audit_tips_reports_a_red_tip_that_has_no_record(monkeypatch, tmp_path) -> None:
    """A red tip gets no Preview record. An older green record must not answer for it."""
    monkeypatch.setenv("RECORDED_CHECK_FINDINGS", str(tmp_path / "findings.json"))
    monkeypatch.setattr(train, "preview_apps", lambda: {"truealpha/app": "o/ta"})
    run = {
        "name": "ci-required",
        "path": ".github/workflows/ci-required.yml",
        "status": "completed",
        "conclusion": "failure",
    }
    monkeypatch.setattr(
        train,
        "get_json",
        lambda path, *a: (
            {"workflow_runs": [run]}
            if f"head_sha={'b' * 40}" in path
            else _commits(("b", "11:00"), ("a", "10:00"))
            if "/repos/o/ta/" in path
            else {"total_count": 0, "artifacts": []}
        ),
    )

    rc, findings = train.audit_tips("o/infra2", "t")

    assert rc == 1
    assert findings == {
        "preview-tip-ci:truealpha/app": (
            "truealpha/app bbbbbbb gets no Preview: App CI ci-required: failure"
        )
    }


def test_audit_tips_says_not_evaluated_for_an_app_with_no_record_in_the_window(
    monkeypatch, tmp_path, capsys
) -> None:
    """No record among the newest commits is not "green": the line names the App as not evaluated."""
    monkeypatch.setenv("RECORDED_CHECK_FINDINGS", str(tmp_path / "findings.json"))
    monkeypatch.setattr(train, "preview_apps", lambda: {"truealpha/app": "o/ta"})
    monkeypatch.setattr(
        train,
        "get_json",
        lambda path, *a: (
            {"workflow_runs": []}
            if "/actions/runs?head_sha=" in path
            else _commits(("b", "11:00"), ("a", "10:00"))
            if "/repos/o/ta/" in path
            else {"total_count": 0, "artifacts": []}
        ),
    )

    rc, findings = train.audit_tips("o/infra2", "t")

    out = capsys.readouterr().out
    assert (rc, findings) == (0, {})
    assert "all latest recorded" not in out
    assert "not evaluated" in out and "truealpha/app" in out


# Messages of the failed Preview deploys of 2026-12-11 to 2026-12-16 (Actions runs of
# wangzitian0/infra2), cut to their first and last parts. Each of those 19 records held an
# empty `detail` because the message goes to standard error (#2517).
def _rollout_error(service: str, tail: str) -> str:
    return (
        f"deploy_v2 failed: preview deploy of {service} ended 'failed': {{'status': "
        "'failed', 'deployment_id': 'c53a0b3fce371daa', 'env': 'preview', 'result': "
        f"{{'success': False, 'failure_summary': [{{'service': '{service}', 'task': "
        "'sync_pipeline:preview:up', 'error_kind': 'dokploy_deployment_error', "
        "'summary': 'ERROR: SyncPipeline failed (RuntimeError): deploy rollout entered "
        "error (compose SLuHNZDpAyIJ-UfwNVtDK) (deploymentId=j-8SEEWHce0cDS0IveAh0, "
        f"logPath=/etc/dokploy/logs/x.log, log_tail={tail})', 'fix_hint': 'Inspect the "
        "Dokploy compose build or pull log at /etc/dokploy/logs/x.log on the Dokploy "
        "host and retry the deployment if the failure is transient.'}]}}"
    )


_GENERIC = " | Error: ❌ Docker command failed | Error occurred ❌, check the logs for details."
_CONFLICT = (
    'Error response from daemon: Conflict. The container name "/finance_report-app-vault-agent-'
    'branch-main" is already in use by container "d6aee7ec0a79". You have to remove (or '
    "rename) that container to be able to reuse that name."
)
_FAILED_DEPLOYS = [
    pytest.param(
        "deploy_v2 failed: Server error '521 <none>' for url "
        "'https://iac-staging.zitian.party/deploy'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/521\n",
        "Server error '521 <none>' for url 'https://iac-staging.zitian.party/deploy'",
        id="edge-521-run-49677681287",
    ),
    pytest.param(
        "deploy_v2 failed: release manifests at e5ec46ca4a84 need what infra2 release main "
        "does not supply:\n"
        "  truealpha/truealpha/10.app/env.manifest.json (apps/app-web/required-env.manifest.json): "
        "CONFIGURATION_SHA256: differs (group: release 'runtime_identity', infra2 'release')\n"
        "  truealpha/truealpha/10.app/env.manifest.json (apps/app-web/required-env.manifest.json): "
        "ENVIRONMENT: differs (group: release 'runtime_identity', infra2 'runtime')\n"
        "add the variable to the stack compose file in infra2\n",
        "release manifests at e5ec46ca4a84 need what infra2 release main does not supply: "
        "truealpha/truealpha/10.app/env.manifest.json (apps/app-web/required-env.manifest.json): "
        "CONFIGURATION_SHA256: differs (group: release 'runtime_identity', infra2 'release')",
        id="manifest-gap-run-48746645287",
    ),
    pytest.param(
        "deploy_v2 failed: truealpha/truealpha/10.app: PORT.empty_ok declared differently in "
        "apps/llm-service/required-env.generated.json at https://raw.githubusercontent.com/"
        "wangzitian0/truealpha/e6b6f6d3/apps/llm-service/required-env.generated.json\n",
        "truealpha/truealpha/10.app: PORT.empty_ok declared differently in "
        "apps/llm-service/required-env.generated.json at https://raw.githubusercontent.com/"
        "wangzitian0/truealpha/e6b6f6d3/apps/llm-service/required-env.generated.json",
        id="manifest-differs-run-49479205409",
    ),
    pytest.param(
        _rollout_error(
            "finance_report/app",
            "Container finance_report-app-vault-agent-branch-main Started | Container "
            "finance_report-app-vault-agent-branch-main Error dependency vault-agent failed "
            "to start | dependency failed to start: container "
            "finance_report-app-vault-agent-branch-main is unhealthy" + _GENERIC,
        ),
        "dokploy_deployment_error: dependency failed to start: container "
        "finance_report-app-vault-agent-branch-main is unhealthy",
        id="vault-agent-unhealthy-run-49789599745",
    ),
    pytest.param(
        _rollout_error(
            "finance_report/app",
            "Container finance_report-preview-db-branch-main Creating | "
            + _CONFLICT
            + _GENERIC,
        ),
        f"dokploy_deployment_error: {_CONFLICT}",
        id="name-conflict-run-48762076919",
    ),
    pytest.param(
        "deploy_v2 failed: preview deploy of truealpha/app ended 'failed': {'status': 'failed', "
        "'result': {'success': False, 'failure_summary': [{'service': 'truealpha/app', 'task': "
        "'sync_pipeline:preview:up', 'error_kind': 'unknown_invoke_failure', 'summary': "
        "'ERROR: SyncPipeline failed (TimeoutError): deploy rollout did not finish within 540s "
        "(compose 9SW8PRnpeIYAOsH7QPV54)', 'next_action': 'Inspect this service stderr tail.'}]}}",
        "unknown_invoke_failure: ERROR: SyncPipeline failed (TimeoutError): deploy rollout did "
        "not finish within 540s (compose 9SW8PRnpeIYAOsH7QPV54)",
        id="rollout-timeout-run-48774704667",
    ),
    pytest.param(
        "deploy_v2 failed: iac_runner deploy 801a7e6cdf31 to preview did not settle within 59 "
        "polls (last status='in_progress')\n",
        "iac_runner deploy 801a7e6cdf31 to preview did not settle within 59 polls "
        "(last status='in_progress')",
        id="no-settle-run-48794017928",
    ),
]


@pytest.mark.parametrize(("stderr", "cause"), _FAILED_DEPLOYS)
def test_failure_cause_names_why_each_failed_preview_deploy_failed(stderr, cause):
    assert train.failure_cause(stderr) == cause


def test_failure_cause_is_empty_without_a_deploy_message_and_cut_to_the_limit(
    monkeypatch,
):
    assert train.failure_cause("") == ""
    assert train.failure_cause("{}\nsome other line\n") == ""
    long = train.failure_cause("deploy_v2 failed: " + "x" * 1000)
    assert len(long) == train.CAUSE_CHARS and long.endswith("…")
    # A record is public and not masked: the value of a secret-named variable never enters it.
    monkeypatch.setenv("VAULT_ADDR_TOKEN", "s3cr3t-token-value")
    monkeypatch.setenv("SHORT_KEY", "abc")
    text = "deploy_v2 failed: 401 for s3cr3t-token-value, abc"
    assert train.failure_cause(text) == "401 for ***, abc"


def test_run_returns_standard_error_only_when_asked_to(capsys):
    script = (
        "import sys, json\n"
        "print(json.dumps({'message': 'from stderr'}), file=sys.stderr)\n"
        "print('deploy_v2 failed: ' + 'bo' * 2, file=sys.stderr)\n"
        "print(json.dumps({'detail': {'image_ref': 'abc'}}))\n"
    )
    argv = [sys.executable, "-c", script]
    code, out, _ = train._run(argv, 30)
    assert code == 0 and train._last_json(out) == {"detail": {"image_ref": "abc"}}
    assert "bobo" not in out
    capsys.readouterr()
    code, out, _ = train._run(argv, 30, with_stderr=True)
    assert code == 0 and "deploy_v2 failed: bobo" in out
    # Standard error comes first: the marker on standard output stays the last JSON line.
    assert train._last_json(out) == {"detail": {"image_ref": "abc"}}
    # It reached the log as well, and the output is printed once.
    seen = capsys.readouterr()
    assert "deploy_v2 failed: bobo" in seen.err
    assert "bobo" not in seen.out


def test_run_with_stderr_keeps_what_a_step_wrote_when_it_runs_out_of_time(capsys):
    script = (
        "import sys, time\n"
        "print('partial output', flush=True)\n"
        "print('deploy_v2 failed: slow', file=sys.stderr, flush=True)\n"
        "time.sleep(60)\n"
    )
    code, out, _ = train._run([sys.executable, "-c", script], 2, with_stderr=True)
    assert code == 124
    assert "partial output" in out and "deploy_v2 failed: slow" in out
    assert out.rstrip().endswith("timed out after 2 s")
    assert "deploy_v2 failed: slow" in capsys.readouterr().err


def test_run_with_stderr_keeps_a_last_line_without_a_newline_apart_from_the_marker():
    script = (
        "import sys, json\n"
        "sys.stderr.write('deploy_v2 failed: no newline')\n"
        "print(json.dumps({'detail': {'image_ref': 'abc'}}))\n"
    )
    _, out, _ = train._run([sys.executable, "-c", script], 30, with_stderr=True)
    assert train._last_json(out) == {"detail": {"image_ref": "abc"}}
    assert train.failure_cause(out) == "no newline"


def test_a_broken_log_does_not_stop_the_step_from_being_read(monkeypatch):
    class Broken:
        def write(self, _):
            raise OSError("closed")

        def flush(self):
            pass

    monkeypatch.setattr(train.sys, "stderr", Broken())
    # Many lines: a reader that stopped at the first failed write leaves the pipe (64 KB) full.
    script = "import sys\nsys.stderr.write(('e' * 99 + '\\n') * 6000)\nprint('done')\n"
    code, out, _ = train._run([sys.executable, "-c", script], 30, with_stderr=True)
    assert code == 0 and out.endswith("done\n") and len(out) > 600_000


def test_run_with_stderr_kills_a_step_that_runs_out_of_time(tmp_path):
    pidfile = tmp_path / "step.pid"
    script = (
        f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    code, _, _ = train._run([sys.executable, "-c", script], 2, with_stderr=True)
    assert code == 124
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_the_gate_step_does_not_read_standard_error(monkeypatch):
    seen = []

    def fake_run(argv, seconds, **kwargs):
        seen.append(kwargs)
        return 0, "{}", 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    train._gate("finance_report/app", "a" * 40, "img", "example.test")
    assert seen == [{}]


def test_a_marker_message_is_scrubbed_and_kept_to_one_line(monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "SECRETVALUE1234567890")
    marker = json.dumps({"message": "SECRETVALUE1234567890\n" + "m" * 1000})
    detail = train._deploy_detail(3, marker, "img")
    assert "SECRETVALUE" not in detail and "\n" not in detail
    assert len(detail) <= train.CAUSE_CHARS


def test_a_secret_is_scrubbed_before_the_cut_and_in_every_source(monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "SECRETVALUE1234567890")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h/db")
    monkeypatch.setenv("PEM_KEY", "line1\nit's-line2")
    cut = train.CAUSE_CHARS
    # The window of the last `cut` characters starts inside the value: a value cut by the
    # window must not survive as a suffix (the scrub reads the whole text, then the cut).
    out = "x" + "SECRETVALUE1234567890" + "e" * (cut - 5)
    assert "7890" not in train._deploy_detail(1, out, "img")
    assert "7890" not in train._teardown_detail(1, out)
    assert "***" in train._deploy_detail(1, "see postgres://u:p@h/db", "img")
    # A repr writes the newline and the quote of a value escaped.
    text = "deploy_v2 failed: " + repr({"key": "line1\nit's-line2"})
    assert "line2" not in train.failure_cause(text)


def test_deploy_detail_prefers_the_printed_message_then_the_marker_then_the_tail():
    marker = json.dumps({"error": "BindingGap", "message": "NEW_FLAG is not bound"})
    # A BindingGap prints no `deploy_v2 failed:` line the cause could read: the marker speaks.
    gap = "deploy_v2 failed (BindingGap): see the marker\n" + marker
    assert train._deploy_detail(3, gap, "img") == "NEW_FLAG is not bound"
    # A JSON dict on standard error does not replace the printed message.
    noisy = (
        json.dumps({"message": "echo of an HTTP body"}) + "\ndeploy_v2 failed: boom\n"
    )
    assert train._deploy_detail(1, noisy, "img") == "boom"
    assert train._deploy_detail(1, "a plain tail", "img") == "a plain tail"
    assert train._deploy_detail(0, "", "abc") == "image abc"


def test_failure_cause_reads_a_summary_that_a_repr_quotes_with_double_quotes():
    tail = (
        "Container a Started | Error: pull access denied, may require 'docker login' | "
        "Error: ❌ Docker command failed"
    )
    text = (
        "deploy_v2 failed: preview deploy of x ended 'failed': {'failure_summary': "
        "[{'error_kind': 'dokploy_deployment_error', 'summary': \"ERROR: SyncPipeline failed "
        f"(RuntimeError): log_tail={tail})\", 'fix_hint': 'retry'}}]}}"
    )
    assert train.failure_cause(text) == (
        "dokploy_deployment_error: Error: pull access denied, may require 'docker login'"
    )


def test_failure_cause_reads_a_double_quoted_summary_without_a_log_tail():
    text = (
        "deploy_v2 failed: app deploy of x ended 'failed': {'failure_summary': "
        "[{'error_kind': 'unknown_invoke_failure', 'summary': \"ERROR: can't reach "
        "Dokploy\", 'next_action': 'retry'}]}"
    )
    assert train.failure_cause(text) == (
        "unknown_invoke_failure: ERROR: can't reach Dokploy"
    )


def test_failure_cause_is_fast_on_a_message_that_repeats_its_markers():
    import time

    text = "deploy_v2 failed: " + "log_tail=" * 12_000
    start = time.monotonic()
    train.failure_cause(text)
    assert time.monotonic() - start < 2


def test_check_records_why_the_deploy_and_the_teardown_failed(monkeypatch, tmp_path):
    def fake_run(argv, _seconds, **kwargs):
        if "--down" in argv:
            assert kwargs == {"with_stderr": True}
            return 1, json.dumps({"action": "down", "containers_cleared": False}), 1.0
        assert kwargs == {"with_stderr": True}
        return (
            1,
            "deploy_v2 failed: Server error '521 <none>' for url 'https://x/deploy'",
            1.0,
        )

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    code = train.check(
        "truealpha/app", "4" * 40, domain="example.org", repo="o/r", token="t"
    )

    record = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert code == 1
    assert [(c["name"], c["ok"], c["detail"]) for c in record["checks"]] == [
        ("deploy", False, "Server error '521 <none>' for url 'https://x/deploy'"),
        ("preview_gate", False, "not run"),
        ("teardown", False, "exit 1: containers of the slot remain after the delete"),
    ]


def test_teardown_detail_names_a_timeout_and_a_printed_cause():
    assert train._teardown_detail(0, "") == "ok"
    assert (
        train._teardown_detail(124, "timed out after 240 s")
        == "exit 124: timed out after 240 s"
    )
    assert train._teardown_detail(1, "deploy_v2 failed: boom") == "exit 1: boom"
    assert train._teardown_detail(1, "") == "exit 1"


def _hook_row(check_id: str, script: str, **extra: object) -> dict[str, object]:
    return {
        "id": check_id,
        "argv": [sys.executable, "-c", script],
        "needs": ["running_service"],
        "writes": False,
        "accepts_scale": False,
        "timeout_seconds": 30,
        "cells": ["preview.post"],
        **extra,
    }


def _preview_gate_command(tmp_path, monkeypatch, *rows: dict[str, object]) -> int:
    """The command that ``_gate`` runs, on a manifest with ``rows``, in this process."""
    from common.deploy import reconcile_iac_inputs as reconcile

    manifest = tmp_path / "runtime-hooks.manifest.json"
    manifest.write_text(
        json.dumps(
            {"schema_version": 3, "service": "todo_v4_16/app", "checks": list(rows)}
        )
    )
    monkeypatch.delenv("HOST_ADMISSION", raising=False)
    return reconcile.main(
        [
            "--run-hook-slot", "preview_gate",
            "--env", "preview",
            "--domain", "example.invalid",
            "--hooks-manifest", str(manifest),
            "--repo-root", str(tmp_path),
            "--hook-service", "finance_report/app",
            "--target-url", "https://report-preview.example.invalid",
            "--version-ref", "abcdef1",
        ]
    )  # fmt: skip


def test_preview_record_names_each_report_only_check_that_failed(
    monkeypatch, tmp_path, capsys
):
    report = {"reason": "new real-model check"}
    code = _preview_gate_command(
        tmp_path,
        monkeypatch,
        _hook_row("wiring", "print('ok')"),
        _hook_row("model", "raise SystemExit(1)", report_only=report),
        _hook_row("healthy", "print('ok')", report_only=report),
        _hook_row("photo", "raise SystemExit(1)", report_only=report),
    )
    gate_out = capsys.readouterr().out
    assert code == 0

    def fake_run(argv, _seconds, **_):
        if "--run-hook-slot" in argv:
            return code, gate_out, 1.0
        return 0, json.dumps({"detail": {"image_ref": "abcdef1"}}), 1.0

    monkeypatch.setattr(train, "_run", fake_run)
    monkeypatch.setattr(train, "has_passing_record", lambda *a: False)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.delenv("GITHUB_ENV", raising=False)

    assert (
        train.check(
            "finance_report/app",
            "1" * 40,
            domain="example.org",
            repo="o/r",
            token="t",
        )
        == 0
    )

    record = json.loads(next((tmp_path / "records").glob("*.json")).read_text())
    gate = next(c for c in record["checks"] if c["name"] == "preview_gate")
    assert gate["ok"] is True
    assert gate["detail"].startswith("pass at https://")
    assert gate["detail"].endswith("; report only, failed: model, photo")


def test_preview_gate_fails_closed_when_a_report_only_check_lacks_a_variable(
    monkeypatch, tmp_path, capsys
):
    """``execute_app_hook_slot`` asks for every variable of the slot before any check runs."""
    ran = tmp_path / "ran"
    monkeypatch.delenv("TODO_REPORT_ONLY_INPUT", raising=False)

    with pytest.raises(ValueError, match="missing required hook env: TODO_REPORT_ONLY"):
        _preview_gate_command(
            tmp_path,
            monkeypatch,
            _hook_row("wiring", f"open({str(ran)!r}, 'w').close()"),
            _hook_row(
                "model",
                "print('ok')",
                report_only={"reason": "new real-model check"},
                required_env=["TODO_REPORT_ONLY_INPUT"],
            ),
        )

    assert not ran.exists()
    assert capsys.readouterr().out == ""
