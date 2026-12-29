"""#2520 slice 3.1: verdicts by unit on Staging.

One red unit blocks only itself and the units that wait for it (its stores, its companions);
`post` gates each unit whose `operation` passed and names each other unit as not evaluated.
A production promotion keeps its fail-fast order and its single `post` condition.
"""

from __future__ import annotations

import pytest
import argparse
from pathlib import Path

import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy.canary_lines import canary_lines
from common.deploy.stage_record import StageRecord

ROOT = Path(__file__).resolve().parents[2]
STAGING = "staging.release_validation"
STORES = "platform/postgres,platform/redis,finance_report/postgres,truealpha/postgres"
UNITS = (
    "infra:platform/postgres",
    "infra:platform/redis",
    "infra:finance_report/postgres",
    "infra:truealpha/postgres",
    "app:todo_v4_16/app",
    "app:todo_v4_17/app",
    "app:finance_report/app",
    "app:truealpha/app",
    "infra:truealpha/data_engine",
)


def _cmd(service: str, deploy_type: str = "staging") -> reconcile.DeployCommand:
    return reconcile.DeployCommand(service, deploy_type, ["deploy", service])


def _fake_deploys(monkeypatch, red: set[str]) -> list[str]:
    """The real ``run_deploy_commands`` with a fake runner of one command: red fails."""
    ran: list[str] = []

    def one(command, **_kw):
        ran.append(command.service)
        failed = command.service in red
        return {
            "service": command.service,
            "type": command.deploy_type,
            "returncode": 1 if failed else 0,
            "stdout": "" if failed else "{}",
            "stderr": "deploy_v2 failed: boom" if failed else "",
            "attempts": [{"n": 1, "cause": None, "at": "t"}],
            "seconds": 1.0,
        }

    monkeypatch.setattr(reconcile, "_run_one_command", one)
    return ran


def _fake_hooks(monkeypatch, red: set[str] = frozenset()) -> list[tuple[str, str]]:
    """Each hook call as (slot, service); a service of ``red`` fails its hook."""
    calls: list[tuple[str, str]] = []

    def hooks(_plan, cmds, *, slot, services=None, **_kw):
        wanted = reconcile.applied_services(cmds) if services is None else services
        names = sorted(set(wanted) & set(reconcile.APP_SOURCES))
        calls.extend((slot, name) for name in names)
        return [
            {
                "service": name,
                "slot": slot,
                "status": "fail" if name in red else "pass",
                "summary": "red" if name in red else "ok",
                "version_ref": "v9.9.9",
            }
            for name in names
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", hooks)
    return calls


def _staging(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setattr(reconcile, "audit_app_hooks", lambda *_a, **_kw: {"errors": []})
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_kw: "4.17.2"
    )
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_kw: canary_lines()
    )
    monkeypatch.setattr(reconcile, "check_public_ingress", lambda *_a, **_kw: "ok")


def _train(*cmds: reconcile.DeployCommand) -> reconcile.TrainPlan:
    return reconcile.TrainPlan(
        plan=reconcile.build_plan([]),
        commands=list(cmds),
        applied=list(cmds),
        slots="smoke,staging_gate",
        before="v9.9.8",
    )


def _args(**extra) -> argparse.Namespace:
    return argparse.Namespace(
        after="v9.9.9",
        domain="zitian.party",
        dry_run=False,
        output_json="",
        phase="all",
        **extra,
    )


def _stage() -> reconcile.StageRun:
    return reconcile.StageRun(
        env=STAGING, subject="tag:v9.9.9", dry_run=False, units=UNITS
    )


def _record(stage: reconcile.StageRun, phase: str) -> StageRecord:
    return next(r for r in stage.records if r.phase == phase)


# -- the deploy order: an App waits for its stores and a companion for its App -------------


def test_the_edges_are_the_stores_and_companions_of_the_app_table() -> None:
    edges = reconcile.unit_dependencies()
    assert edges["finance_report/app"] == {
        "finance_report/postgres",
        "finance_report/redis",
    }
    assert edges["truealpha/app"] == {"truealpha/postgres"}
    assert edges["truealpha/data_engine"] == {"truealpha/postgres", "truealpha/app"}
    assert edges["todo_v4_17/app"] == {"platform/postgres", "platform/redis"}
    # A store and a platform unit wait for nothing.
    assert "platform/alerting" not in edges and "truealpha/postgres" not in edges


def test_a_staging_app_waits_for_its_store_not_for_an_unrelated_app(
    monkeypatch,
) -> None:
    fr_stores = _cmd("finance_report/postgres,finance_report/redis")
    fr, ta, de = (
        _cmd("finance_report/app"),
        _cmd("truealpha/app"),
        _cmd("truealpha/data_engine"),
    )

    ran = _fake_deploys(monkeypatch, {fr_stores.service})
    results = reconcile.run_deploy_commands([fr_stores, fr, ta, de])
    # finance_report/app waits for its red store; truealpha and its companion deploy.
    assert ran == [fr_stores.service, "truealpha/app", "truealpha/data_engine"]
    assert [r["service"] for r in results] == ran

    ran = _fake_deploys(monkeypatch, {"finance_report/app"})
    reconcile.run_deploy_commands([fr, ta, de])
    # A red App stops no other App: the companion of truealpha still deploys, after it.
    assert sorted(ran[:2]) == ["finance_report/app", "truealpha/app"]
    assert ran[2:] == ["truealpha/data_engine"]

    ran = _fake_deploys(monkeypatch, {"truealpha/app"})
    reconcile.run_deploy_commands([fr, ta, de])
    # A companion waits for its App.
    assert sorted(ran) == ["finance_report/app", "truealpha/app"]


def test_a_production_deploy_still_stops_at_the_first_red_command(monkeypatch) -> None:
    stores = _cmd("finance_report/postgres,finance_report/redis", "prod")
    ran = _fake_deploys(monkeypatch, {stores.service})
    results = reconcile.run_deploy_commands(
        [stores, _cmd("truealpha/app", "prod"), _cmd("finance_report/app", "prod")]
    )
    assert ran == [stores.service]
    assert len(results) == 1


# -- operation: each unit gets its own verdict ----------------------------------------------


@pytest.mark.usefixtures("finance_report_attached")
def test_a_red_app_deploy_blocks_only_itself_and_its_companion(
    monkeypatch, tmp_path
) -> None:
    _staging(monkeypatch, tmp_path)
    ran = _fake_deploys(monkeypatch, {"truealpha/app"})
    hooks = _fake_hooks(monkeypatch)
    verified: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda *, line, **_kw: verified.append(line.service) or (True, "ok"),
    )
    train = _train(
        _cmd(STORES),
        _cmd("todo_v4_16/app"),
        _cmd("todo_v4_17/app"),
        _cmd("todo_v4_18/app"),
        _cmd("finance_report/app"),
        _cmd("truealpha/app"),
        _cmd("truealpha/data_engine"),
    )
    stage = _stage()

    outcome = reconcile.run_operation(
        _args(), ROOT, stage, train, promote_prod=False, target_env="staging"
    )

    assert outcome.ok is False, "the train is red while one unit is red"
    assert "truealpha/data_engine" not in ran
    assert "finance_report/app" in ran
    assert ("smoke", "finance_report/app") in hooks
    assert ("smoke", "truealpha/app") not in hooks
    assert sorted(verified) == ["todo_v4_16/app", "todo_v4_17/app", "todo_v4_18/app"]
    record = _record(stage, "operation")
    assert record.deploy_outcomes["truealpha/app"] == "failed"
    assert record.deploy_outcomes["finance_report/app"] == "deployed"
    blocked = next(
        c for c in record.checks if c.name == "staging:truealpha/data_engine"
    )
    assert blocked.skipped and "waits for red truealpha/app" in blocked.detail
    # The alert names the red unit and the unit that did not deploy.
    assert "truealpha/app" in record.alert_text
    assert "staging:truealpha/data_engine" in record.alert_text


@pytest.mark.usefixtures("finance_report_attached")
def test_a_red_canary_line_no_longer_stops_the_other_apps(
    monkeypatch, tmp_path
) -> None:
    newest = canary_lines()[0]
    _staging(monkeypatch, tmp_path)
    ran = _fake_deploys(monkeypatch, set())
    hooks = _fake_hooks(monkeypatch)
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda *, line, **_kw: (line.service != newest.service, "red ledger"),
    )
    train = _train(_cmd(STORES), _cmd(newest.service), _cmd("finance_report/app"))
    stage = _stage()

    outcome = reconcile.run_operation(
        _args(), ROOT, stage, train, promote_prod=False, target_env="staging"
    )

    assert outcome.ok is False
    assert ran == [STORES, newest.service, "finance_report/app"]
    assert ("smoke", "finance_report/app") in hooks
    record = _record(stage, "operation")
    red = {c.name for c in record.checks if not c.ok and not c.skipped}
    assert red == {f"{newest.service}:canary_verify#" + newest.version}
    # public_ingress names the newest line, which is red: it does not run.
    assert not [c for c in record.checks if c.name.endswith(":public_ingress")]


# -- post: gates the units whose operation passed --------------------------------------------


@pytest.mark.usefixtures("finance_report_attached")
def test_post_after_a_red_operation_gates_every_other_unit(
    monkeypatch, tmp_path
) -> None:
    _staging(monkeypatch, tmp_path)
    _fake_deploys(monkeypatch, {"truealpha/app"})
    hooks = _fake_hooks(monkeypatch)
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda **_kw: (True, "ok")
    )
    train = _train(
        _cmd(STORES),
        _cmd("todo_v4_16/app"),
        _cmd("todo_v4_17/app"),
        _cmd("finance_report/app"),
        _cmd("truealpha/app"),
        _cmd("truealpha/data_engine"),
    )
    stage = _stage()
    reconcile.run_operation(
        _args(), ROOT, stage, train, promote_prod=False, target_env="staging"
    )
    hooks.clear()

    outcome = reconcile.run_post(
        _args(),
        ROOT,
        stage,
        train,
        promote_prod=False,
        target_env="staging",
        operation_failed=True,
    )

    gated = {svc for slot, svc in hooks if slot == "staging_gate"}
    assert gated == {
        "finance_report/app",
        "todo_v4_16/app",
        "todo_v4_17/app",
        "todo_v4_18/app",
    }
    assert not {svc for _, svc in hooks} & {"truealpha/app", "truealpha/data_engine"}
    record = _record(stage, "post")
    not_evaluated = {c.name: c for c in record.checks if c.skipped}
    # The red unit, its companion and the store that only it proves are named, never green.
    assert set(not_evaluated) == {
        "truealpha/app:post",
        "truealpha/data_engine:post",
        "truealpha/postgres:post",
    }
    assert "its deploy failed" in not_evaluated["truealpha/app:post"].detail
    assert {"app:truealpha/app", "infra:truealpha/data_engine"} <= set(record.uncovered)
    assert "app:finance_report/app" not in record.uncovered
    assert all(c.ok for c in record.checks if not c.skipped)
    assert outcome.ok is False, "a tag with a not-evaluated unit is not green"
    assert "truealpha/app:post" in record.alert_text


def test_post_after_a_red_operation_that_names_no_unit_is_not_green(
    monkeypatch, tmp_path
) -> None:
    """Review of #2586: the operation job is red but its record names no red unit: the post
    record must not read as a whole-green post."""
    _staging(monkeypatch, tmp_path)
    _fake_deploys(monkeypatch, set())
    _fake_hooks(monkeypatch)
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda **_kw: (True, "ok")
    )
    train = _train(_cmd("finance_report/app"))
    stage = _stage()
    reconcile.run_operation(
        _args(), ROOT, stage, train, promote_prod=False, target_env="staging"
    )

    outcome = reconcile.run_post(
        _args(),
        ROOT,
        stage,
        train,
        promote_prod=False,
        target_env="staging",
        operation_failed=True,
    )

    assert outcome.ok is False
    record = _record(stage, "post")
    marker = next(c for c in record.checks if c.name == "operation:post")
    assert marker.skipped and "no unit of it is red" in marker.detail


def test_post_after_a_red_operation_with_no_record_gates_nothing(
    monkeypatch, tmp_path
) -> None:
    _staging(monkeypatch, tmp_path)
    hooks = _fake_hooks(monkeypatch)
    train = _train(_cmd("finance_report/app"))
    stage = _stage()

    outcome = reconcile.run_post(
        _args(),
        ROOT,
        stage,
        train,
        promote_prod=False,
        target_env="staging",
        operation_failed=True,
    )

    assert hooks == []
    assert outcome.ok is False
    record = _record(stage, "post")
    assert record.verdict == "fail"
    assert {c.name for c in record.checks} >= {"finance_report/app:post"}
    assert all(c.skipped for c in record.checks)


def test_a_staging_train_runs_post_after_a_red_operation_and_production_does_not(
    monkeypatch, tmp_path
) -> None:
    posts: list[dict] = []
    monkeypatch.setattr(
        reconcile,
        "run_operation",
        lambda *_a, **_kw: reconcile.PhaseOutcome(False, [], []),
    )
    monkeypatch.setattr(
        reconcile,
        "run_post",
        lambda *_a, **kw: posts.append(kw) or reconcile.PhaseOutcome(True, [], []),
    )
    monkeypatch.setattr(reconcile, "assert_release_ref", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "plan_base", lambda *_a, **_kw: "v9.9.8")
    monkeypatch.setattr(reconcile, "plan_train", lambda *_a, **_kw: _train())
    monkeypatch.setattr(reconcile, "_write_payload", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "PHASES", ("operation", "post"))
    args = _args(before="", changed_file=[])

    rc = reconcile.run_train(args, ROOT, promote_prod=False, target_env="staging")
    assert rc == 1, "the run stays red after a green post"
    assert [kw.get("operation_failed") for kw in posts] == [True]

    posts.clear()
    assert reconcile.run_train(args, ROOT, promote_prod=True, target_env="prod") == 1
    assert posts == [], "a production promotion runs no post job after a red operation"

    # The `post` job of the workflow: `--phase post --operation-failed`.
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(
        reconcile, "run_train", lambda parsed, *_a, **_kw: seen.append(parsed) or 0
    )
    reconcile.main(["--phase", "post", "--after", "v9.9.9", "--operation-failed"])
    assert seen[0].operation_failed is True
    monkeypatch.undo()
    monkeypatch.setattr(reconcile, "run_operation", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile,
        "run_post",
        lambda *_a, **kw: posts.append(kw) or reconcile.PhaseOutcome(True, [], []),
    )
    monkeypatch.setattr(reconcile, "assert_release_ref", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "plan_base", lambda *_a, **_kw: "v9.9.8")
    monkeypatch.setattr(reconcile, "plan_train", lambda *_a, **_kw: _train())
    monkeypatch.setattr(reconcile, "_write_payload", lambda *_a, **_kw: None)
    posts.clear()
    post_only = _args(before="", changed_file=[], operation_failed=True)
    post_only.phase = "post"
    assert (
        reconcile.run_train(post_only, ROOT, promote_prod=False, target_env="staging")
        == 0
    )
    assert [kw.get("operation_failed") for kw in posts] == [True]


# -- the reader of an operation record -------------------------------------------------------


def _verdicts(checks, outcomes, deployed, live=()):
    record = {"checks": checks, "deploy_outcomes": outcomes}
    return reconcile.operation_unit_verdicts(record, deployed, live)


def test_operation_unit_verdicts_judge_each_unit_by_its_own_checks() -> None:
    checks = [
        {"name": "hook_env", "ok": True},
        {"name": "staging:a/postgres,a/redis", "ok": True},
        {"name": "staging:a/app", "ok": True},
        {"name": "staging:b/app", "ok": False},
        {"name": "staging:b/worker", "ok": False, "skipped": True, "detail": "waits"},
        {"name": "digest:a/app:ghcr.io/x", "ok": False, "skipped": True},
        {"name": "c/app:smoke", "ok": False},
        {"name": "staging:c/app", "ok": True},
        {"name": "todo_v4_17/app:canary_verify#4.17.2", "ok": False},
    ]
    outcomes = {
        "a/postgres": "deployed",
        "a/redis": "skipped",
        "a/app": "deployed",
        "b/app": "failed",
        "c/app": "deployed",
    }
    got = _verdicts(
        checks,
        outcomes,
        ["a/postgres", "a/redis", "a/app", "b/app", "b/worker", "c/app", "d/app"],
        live=["todo_v4_16/app", "todo_v4_17/app"],
    )
    assert got["a/postgres"] == got["a/redis"] == got["a/app"] == ""
    assert got["todo_v4_16/app"] == "", "a live line with no red check is gated"
    assert got["b/app"] == "its deploy failed"
    assert got["b/worker"] == "waits"
    assert got["c/app"] == "red in operation: c/app:smoke"
    assert "canary_verify" in got["todo_v4_17/app"]
    assert got["d/app"] == "not deployed: no deploy outcome"


def test_a_red_train_check_leaves_every_unit_unjudged() -> None:
    got = _verdicts(
        [{"name": "runner_sdk", "ok": False}],
        {},
        ["a/app"],
        live=["todo_v4_17/app"],
    )
    assert all("runner_sdk" in why for why in got.values())


def test_the_alert_of_a_red_operation_also_names_the_red_units_of_post() -> None:
    from common.observability import page_dedup

    def record(phase: str, ok: bool, alert: str) -> StageRecord:
        return StageRecord(
            env=STAGING,
            phase=phase,
            subject="tag:v9.9.9",
            ref="refs/tags/v9.9.9",
            event="tag",
            run_url="https://github.com/o/r/actions/runs/1",
            started_at="2026-12-18T00:00:00Z",
            finished_at="2026-12-18T00:01:00Z",
            checks=(reconcile.CheckVerdict(f"x/app:{phase}", ok),),
            alert_text=alert,
        )

    text, _ = page_dedup.resolve_stage_failure_alert(
        [
            record("operation", False, "- staging truealpha/app: boom"),
            record("post", False, "- finance_report/app [staging_gate]: red"),
        ],
        after="v9.9.9",
        promote_prod=False,
        run_url="https://github.com/o/r/actions/runs/1",
        failed_job="operation",
    )
    assert "truealpha/app" in text and "finance_report/app" in text
