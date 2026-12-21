"""#1648 AC5: every failure alert of a scheduled job resolves with exactly one card.

Each case runs the real inline script of the workflow step, on a fake issue store and a
fake delivery: one red run pages once, the next green run sends exactly one resolved
card, and a second green run sends nothing. A job whose alert has no resolve step, or
whose resolve step sends no card, fails here.
"""

from __future__ import annotations

import io
import json
import os
import re
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

from common.observability import page_dedup
from common.tests.test_page_dedup import FakeIssues

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"

REPORTS = {
    "INFRA2_REPORTS_FEISHU_APP_ID": "a",
    "INFRA2_REPORTS_FEISHU_APP_SECRET": "b",
    "INFRA2_REPORTS_FEISHU_CHAT_ID": "oc_reports",
}
SCHEDULED = {
    "GITHUB_EVENT_NAME": "schedule",
    "GITHUB_REPOSITORY": "wangzitian0/infra2",
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_RUN_ID": "7",
    "GITHUB_TOKEN": "token-for-tests",
    "INPUT_AFTER": "v9.9.9",
    "INPUT_PROMOTE_PROD": "false",
    "IAC_RUNNER_URL": "https://iac.invalid",
    "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/tok",
}

#: (workflow, job, alert step, resolve step).
SPLIT_STEPS = [
    (
        "watchdog.yml",
        "digest",
        "Alert on failure",
        "Resolve the digest failure alert",
    ),
    (
        "ops-checks.yml",
        "preview-leak-check",
        "Alert on leaked previews",
        "Resolve the leaked-preview alert",
    ),
    (
        "ops-checks.yml",
        "host-hygiene-schedule",
        "Alert on failure",
        "Resolve the host-hygiene alert",
    ),
    (
        "reconcile-iac-inputs.yml",
        "alert",
        "Alert on failure",
        "Resolve the reconcile failure alert",
    ),
]
RUNNER_STEP = "Runner health — 1Password service account and deploy prerequisites"


def _script(workflow: str, job: str, step_name: str) -> str:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    (step,) = [s for s in data["jobs"][job]["steps"] if s.get("name") == step_name]
    run_cmd = step["run"].strip()
    if run_cmd.startswith("python -m common.observability.page_dedup "):
        import shlex

        argv = shlex.split(run_cmd)[3:]
        return (
            "from common.observability import page_dedup\n"
            f"raise SystemExit(page_dedup.main({argv!r}))\n"
        )
    match = re.search(r"python - <<'PY'\n(.*?)\nPY\s*$", step["run"], re.S)
    assert match, step_name
    return match.group(1)


def _step(workflow: str, job: str, step_name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    (step,) = [s for s in data["jobs"][job]["steps"] if s.get("name") == step_name]
    return step


def _runs(
    step: dict,
    *,
    ok: bool,
    env: dict,
    event: str = "schedule",
    dry: bool = False,
    schedule: str = "",
    task: str = "",
    steps: dict | None = None,
):
    """Would GitHub run this step? Evaluates the `if:` of the workflow (the forms that
    these steps use) for a job whose earlier steps all succeeded (ok) or one failed.
    In the `alert` job of the release train, "failed" is `env.FAILED_JOB`: a job it needs
    failed (#1646)."""
    env = {"FAILED_JOB": "" if ok else "operation", **env}
    expr = str(step.get("if", "success()")).strip()
    if expr.startswith("${{"):
        expr = expr.removeprefix("${{").removesuffix("}}").strip()
    expr = expr.replace("!=", " __NE__ ")
    expr = re.sub(r"!(?!=)", " not ", expr)
    expr = expr.replace("__NE__", "!=").replace("&&", " and ").replace("||", " or ")
    expr = re.sub(r"env\.(\w+)", r'_env.get("\1", "")', expr)
    expr = expr.replace("github.event.schedule", "_schedule").replace(
        "inputs.task", "_task"
    )
    expr = expr.replace("github.event_name", "_event").replace("inputs.dry_run", "_dry")
    expr = re.sub(r"steps\.(\w+)\.outcome", r'_steps.get("\1", "success")', expr)
    expr = expr.replace("success()", "_ok").replace("failure()", "(not _ok)")
    expr = expr.replace("always()", "True").replace("!cancelled()", "True")
    return bool(
        eval(  # noqa: S307 - the expression is a checked-in workflow condition
            expr,
            {"__builtins__": {}},
            {
                "_ok": ok,
                "_env": env,
                "_event": event,
                "_dry": dry,
                "_schedule": schedule,
                "_task": task,
                "_steps": steps or {},
            },
        )
    )


class World:
    def __init__(self, monkeypatch, tmp_path) -> None:
        self.cards: list[dict] = []
        self.reports: list[dict] = []
        self.api = FakeIssues()
        self.monkeypatch = monkeypatch
        for key, value in SCHEDULED.items():
            monkeypatch.setenv(key, value)
        for key in REPORTS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv("INFRA2_WATCHDOG_VERDICTS_PATH", raising=False)
        monkeypatch.chdir(tmp_path)  # no stage-records/: the crash alert
        monkeypatch.setattr(page_dedup, "_api_from_env", lambda env: self.api)
        import common.alerting as alerting
        import common.alerting.delivery as alert_delivery
        import common.observability.out_of_band_watchdog as watchdog

        monkeypatch.setattr(
            watchdog,
            "deliver_out_of_band_card",
            lambda env, card, **kw: self.cards.append(card),
        )
        monkeypatch.setattr(
            alert_delivery,
            "deliver_out_of_band_card",
            lambda env, card, **kw: self.cards.append(card),
        )
        monkeypatch.setattr(
            alerting,
            "deliver_feishu_app_card",
            lambda **kw: self.reports.append(kw["card"]),
        )

    def set(self, **env: str) -> None:
        for key, value in env.items():
            self.monkeypatch.setenv(key, value)

    def run(self, script: str) -> int:
        code = 0
        try:
            with redirect_stdout(io.StringIO()):
                exec(
                    compile(script, "<workflow step>", "exec"), {"__name__": "__main__"}
                )
        except SystemExit as exit_:
            code = exit_.code or 0
        return code

    def step(
        self,
        workflow,
        job,
        name,
        *,
        ok,
        event="schedule",
        schedule: str = "",
        task: str = "",
        **env,
    ) -> bool:
        """Run a step the way the workflow gates it; True when GitHub would run it."""
        data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
        job_body = data["jobs"][job]
        (step,) = [s for s in job_body["steps"] if s.get("name") == name]
        declared = {
            **(data.get("env") or {}),
            **(job_body.get("env") or {}),
            **(step.get("env") or {}),
        }
        for key, value in REPORTS.items():
            if declared.get(key) == f"${{{{ secrets.{key} }}}}":
                self.monkeypatch.setenv(key, value)
            else:
                self.monkeypatch.delenv(key, raising=False)
        if declared.get("GITHUB_TOKEN") in (
            "${{ github.token }}",
            "${{ secrets.GITHUB_TOKEN }}",
        ):
            self.monkeypatch.setenv("GITHUB_TOKEN", SCHEDULED["GITHUB_TOKEN"])
        else:
            self.monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        self.set(GITHUB_EVENT_NAME=event, **env)
        merged = {**os.environ}
        if not _runs(
            step, ok=ok, env=merged, event=event, schedule=schedule, task=task
        ):
            return False
        self.run(_script(workflow, job, name))
        return True

    def titles(self) -> list[str]:
        return [card["header"]["title"]["content"] for card in self.cards]


@pytest.mark.parametrize(("workflow", "job", "alert", "resolve"), SPLIT_STEPS)
def test_one_red_run_and_one_green_run_send_one_resolved_card(
    monkeypatch, tmp_path, workflow, job, alert, resolve
) -> None:
    world = World(monkeypatch, tmp_path)
    deploy = {"RECONCILE_PHASE": "reconcile-deploy"}

    assert world.step(workflow, job, alert, ok=False, **deploy)
    assert len(world.cards) == 1
    assert world.cards[0]["header"]["template"] == "red"
    assert world.api.open_titles()  # the open state that the resolve step closes

    assert world.step(workflow, job, resolve, ok=True, **deploy)
    assert len(world.cards) == 2
    assert world.cards[1]["header"]["template"] == "green"
    assert world.titles()[1].startswith("✅ [已恢复]")
    assert world.api.open_titles() == []

    world.step(workflow, job, resolve, ok=True, **deploy)
    assert len(world.cards) == 2  # nothing is left to resolve


@pytest.mark.parametrize(("workflow", "job", "alert", "resolve"), SPLIT_STEPS)
def test_each_resolve_step_runs_on_success_after_its_alert_with_its_token(
    workflow, job, alert, resolve
) -> None:
    """The scripts above run in isolation; this reads the workflow: the resolve step runs
    on a green run (not on a red one), carries the token the state needs, and comes
    after the step it resolves."""
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    names = [s.get("name") for s in data["jobs"][job]["steps"]]
    step = _step(workflow, job, resolve)
    env = {"RECONCILE_PHASE": "reconcile-deploy"}

    assert names.index(resolve) > names.index(alert)
    assert _runs(step, ok=True, env=env)
    assert not _runs(step, ok=False, env=env)
    assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"


def test_host_hygiene_schedule_routes_day2_to_reports_and_skips_dry_run(
    monkeypatch, tmp_path
) -> None:
    """#1648 review: host-hygiene-schedule wires INFRA2_REPORTS_FEISHU_* so Day 2+
    unchanged failures route to the reports chat instead of paging again, and dry_run skips."""
    w = World(monkeypatch, tmp_path)
    wf, job, alert, resolve = (
        "ops-checks.yml",
        "host-hygiene-schedule",
        "Alert on failure",
        "Resolve the host-hygiene alert",
    )
    assert not _runs(
        _step(wf, job, alert), ok=False, env={}, event="workflow_dispatch", dry=True
    )
    assert not _runs(
        _step(wf, job, resolve), ok=True, env={}, event="workflow_dispatch", dry=True
    )

    assert w.step(wf, job, alert, ok=False)
    assert len(w.cards) == 1 and len(w.reports) == 0

    assert w.step(wf, job, alert, ok=False)
    assert len(w.cards) == 1  # unchanged failure does not re-page
    assert len(w.reports) == 1  # routed to reports chat via declared secrets

    assert w.step(wf, job, resolve, ok=True)
    assert len(w.cards) == 2 and w.titles()[1].startswith("✅ [已恢复]")
    assert w.api.open_titles() == []


def test_a_resolve_step_that_runs_on_failure_is_caught() -> None:
    """The check above is falsifiable: `if: failure()` would run on a red run."""
    broken = {"if": "failure() && !(github.event_name == 'workflow_dispatch')"}
    assert _runs(broken, ok=False, env={})
    assert not _runs(broken, ok=True, env={})


def test_a_failed_promotion_is_not_resolved_by_a_sync_only_run(
    monkeypatch, tmp_path
) -> None:
    """#1648 review (high): a scheduled run only syncs App releases. It neither pages nor
    resolves; the next green deploy run sends the one resolved card."""
    w = World(monkeypatch, tmp_path)
    name = "reconcile-iac-inputs.yml"
    alert, resolve = "Alert on failure", "Resolve the reconcile failure alert"

    w.step(
        name,
        "alert",
        alert,
        ok=False,
        event="workflow_dispatch",
        RECONCILE_PHASE="reconcile-deploy",
        INPUT_PROMOTE_PROD="true",
        GITHUB_REF="refs/heads/main",
    )
    assert len(w.cards) == 1 and w.api.open_titles()

    # the next scheduled run: sync-only, green
    ran = w.step(name, "alert", resolve, ok=True, RECONCILE_PHASE="sync-app-releases")
    assert not ran and len(w.cards) == 1 and w.api.open_titles()
    # a dry run of a deploy phase does not resolve either
    monkeypatch.setenv("INPUT_DRY_RUN", "true")
    assert not _runs(
        _step(name, "alert", resolve),
        ok=True,
        env={"RECONCILE_PHASE": "reconcile-deploy"},
        event="workflow_dispatch",
        dry=True,
    )

    # the next green deploy run
    w.step(name, "alert", resolve, ok=True, RECONCILE_PHASE="reconcile-deploy")
    assert len(w.cards) == 2 and w.titles()[1].startswith("✅ [已恢复]")
    assert w.api.open_titles() == []


def test_the_tag_push_train_pages_once_and_resolves(monkeypatch, tmp_path) -> None:
    """#1648 review: a tag push is the staging train. The state key is the workflow, not
    the event: a red tag run pages once, a second red run reports, a green run resolves."""
    w = World(monkeypatch, tmp_path)
    name = "reconcile-iac-inputs.yml"
    push = {
        "event": "push",
        "RECONCILE_PHASE": "reconcile-deploy",
        "GITHUB_REF": "refs/tags/v9.9.9",
    }

    w.step(name, "alert", "Alert on failure", ok=False, **push)
    assert len(w.cards) == 1
    w.step(name, "alert", "Alert on failure", ok=False, **push)
    assert len(w.cards) == 1  # the same failure again: not a second page
    assert len(w.reports) == 1  # ... it is a report in the reports chat

    w.step(name, "alert", "Resolve the reconcile failure alert", ok=True, **push)
    assert len(w.cards) == 2 and w.titles()[1].startswith("✅ [已恢复]")
    assert w.api.open_titles() == []


def test_the_runner_health_step_goes_red_and_never_pages(monkeypatch, tmp_path) -> None:
    """#1648: the 60 s probe iac-runner-http pages the iac-runner condition; the daily
    step keeps its check and goes red; it sends no Feishu message."""
    import urllib.request

    world = World(monkeypatch, tmp_path)
    health: dict = {"checks": {"op_service_account_token": False}}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(health).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Response())
    script = _script("watchdog.yml", "watchdog", RUNNER_STEP)

    assert world.run(script) == 1
    assert world.cards == [] and world.api.open_titles() == []  # no page, no state
    assert world.reports == []

    health["checks"] = {
        name: True
        for name in (
            "op_service_account_token",
            "dokploy_api_key",
            "git_repo_url",
            "binary:op",
        )
    }
    assert world.run(script) == 0
    assert world.cards == [] and world.reports == []


def test_a_green_staging_run_does_not_resolve_a_production_failure(
    monkeypatch, tmp_path
) -> None:
    """#1648 review: staging and production keep one dedup state each."""
    w = World(monkeypatch, tmp_path)
    name = "reconcile-iac-inputs.yml"
    deploy = {"RECONCILE_PHASE": "reconcile-deploy"}

    w.step(
        name,
        "alert",
        "Alert on failure",
        ok=False,
        event="workflow_dispatch",
        INPUT_PROMOTE_PROD="true",
        GITHUB_REF="refs/heads/main",
        **deploy,
    )
    assert len(w.cards) == 1
    # a green staging tag push
    w.step(
        name,
        "alert",
        "Resolve the reconcile failure alert",
        ok=True,
        event="push",
        INPUT_PROMOTE_PROD="false",
        GITHUB_REF="refs/tags/v9.9.9",
        **deploy,
    )
    assert len(w.cards) == 1
    assert w.api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-production"]


def test_a_staging_failure_does_not_hide_a_production_failure(
    monkeypatch, tmp_path
) -> None:
    w = World(monkeypatch, tmp_path)
    name = "reconcile-iac-inputs.yml"
    deploy = {"RECONCILE_PHASE": "reconcile-deploy"}

    w.step(
        name,
        "alert",
        "Alert on failure",
        ok=False,
        event="push",
        INPUT_PROMOTE_PROD="false",
        GITHUB_REF="refs/tags/v9.9.9",
        **deploy,
    )
    w.step(
        name,
        "alert",
        "Alert on failure",
        ok=False,
        event="workflow_dispatch",
        INPUT_PROMOTE_PROD="true",
        GITHUB_REF="refs/heads/main",
        **deploy,
    )
    assert len(w.cards) == 2  # production paged, not reported as the staging failure
    assert sorted(w.api.open_titles()) == [
        "ops-checks paged: reconcile-iac-inputs-production",
        "ops-checks paged: reconcile-iac-inputs-staging",
    ]


DIGEST_STEPS = (
    "Configure SSH key",
    "Build and send digest",
    "Send the delivery board",
    "Probe the next production promotion",
    "Alert on failure",
    "Resolve the delivery board failure alert",
    "Resolve the digest failure alert",
)


@pytest.mark.parametrize(
    ("event", "schedule", "task", "expected"),
    [
        ("schedule", "0 13 * * *", "", {"Send the delivery board", "Probe the next production promotion", "Resolve the delivery board failure alert"}),
        ("workflow_dispatch", "", "promotion-reminder", {"Send the delivery board", "Probe the next production promotion", "Resolve the delivery board failure alert"}),
        ("workflow_dispatch", "", "all", {"Configure SSH key", "Build and send digest", "Send the delivery board", "Probe the next production promotion", "Resolve the delivery board failure alert", "Resolve the digest failure alert"}),
        ("schedule", "0 1 * * 1", "", {"Configure SSH key", "Build and send digest", "Resolve the digest failure alert"}),
        ("workflow_dispatch", "", "watchdog-weekly-digest", {"Configure SSH key", "Build and send digest", "Resolve the digest failure alert"}),
    ],
    ids=["cron-reminder", "task-reminder", "task-all", "cron-digest", "task-digest"],
)  # fmt: skip
def test_a_reminder_run_runs_only_the_board_the_reminder_and_the_probe(
    event, schedule, task, expected
) -> None:
    """The daily run (cron or task=promotion-reminder) runs the board and probe and resolves only daily-delivery-board;
    a digest run resolves only weekly-digest."""
    ran = {
        name
        for name in DIGEST_STEPS
        if _runs(
            _step("watchdog.yml", "digest", name),
            ok=True,
            env={},
            event=event,
            schedule=schedule,
            task=task,
        )
    }
    assert ran == expected
    paged = _runs(
        _step("watchdog.yml", "digest", "Alert on failure"),
        ok=False,
        env={},
        event=event,
        schedule=schedule,
        task=task,
    )
    assert paged is True


def test_a_failed_board_pages_and_is_not_resolved_by_a_green_job() -> None:
    """#2519 G5: `continue-on-error` keeps the job green when the board step fails. The alert
    reads the step outcome, and the resolve step does not close the alert of a board that did
    not send."""
    daily = {"schedule": "0 13 * * *", "event": "schedule"}
    board_red = {"delivery_board": "failure"}
    alert = _step("watchdog.yml", "digest", "Alert on failure")
    resolve = _step(
        "watchdog.yml", "digest", "Resolve the delivery board failure alert"
    )
    assert _runs(alert, ok=True, env={}, steps=board_red, **daily) is True
    assert _runs(resolve, ok=True, env={}, steps=board_red, **daily) is False
    assert _runs(resolve, ok=True, env={}, steps={}, **daily) is True
    assert _runs(alert, ok=True, env={}, steps={}, **daily) is False


def test_daily_delivery_board_and_weekly_digest_do_not_cross_resolve(
    monkeypatch, tmp_path
) -> None:
    w = World(monkeypatch, tmp_path)
    assert w.step(
        "watchdog.yml",
        "digest",
        "Alert on failure",
        ok=False,
        WATCHDOG_SCHEDULE="0 13 * * *",
        WATCHDOG_TASK="",
    )
    assert w.api.open_titles() == ["ops-checks paged: daily-delivery-board"]
    assert w.step(
        "watchdog.yml",
        "digest",
        "Resolve the digest failure alert",
        ok=True,
        event="schedule",
    )
    assert w.api.open_titles() == ["ops-checks paged: daily-delivery-board"]
    assert w.step(
        "watchdog.yml",
        "digest",
        "Resolve the delivery board failure alert",
        ok=True,
        schedule="0 13 * * *",
    )
    assert w.api.open_titles() == []


def test_the_promotion_reminder_task_is_a_dispatch_choice_that_selects_the_digest_job() -> (
    None
):
    workflow = yaml.safe_load((WORKFLOWS / "watchdog.yml").read_text())
    assert (
        "promotion-reminder"
        in workflow["on"]["workflow_dispatch"]["inputs"]["task"]["options"]
    )
    assert "inputs.task == 'promotion-reminder'" in workflow["jobs"]["digest"]["if"]


def test_a_red_app_hook_resolves_only_when_a_run_evaluates_that_hook_green(
    monkeypatch, tmp_path
) -> None:
    """#1634 review (high): no workflow re-checks `staging_gate`. A later tag that does not
    run the hook must not resolve it; only a run that evaluates it green does."""
    w = World(monkeypatch, tmp_path)
    name, job = "reconcile-iac-inputs.yml", "alert"
    alert, resolve = "Alert on failure", "Resolve the reconcile failure alert"
    key = "app-hook:truealpha/app:staging_gate:staging"
    deploy = {"RECONCILE_PHASE": "reconcile-deploy"}

    def result(*hooks: tuple[str, str]) -> None:
        from common.core._sdk_wire import CheckVerdict, StageRecord

        records_dir = tmp_path / "stage-records"
        records_dir.mkdir(exist_ok=True)
        for existing in records_dir.glob("*.json"):
            existing.unlink()
        checks = (
            tuple(
                CheckVerdict(
                    f"truealpha/app:{slot}",
                    status == "pass",
                    "[v0.2.90] journey failed" if status != "pass" else "[v0.2.90] ok",
                )
                for slot, status in hooks
            )
            if hooks
            else (CheckVerdict("post_plan", True, "no post-deploy hooks required"),)
        )
        alert_text = (
            "⚠️ Post-deploy hook FAILED for v1.0.0"
            if any(status != "pass" for _, status in hooks)
            else ""
        )
        rec = StageRecord(
            env="staging.release_validation",
            phase="post",
            subject="tag:v1.0.0",
            ref="refs/tags/v1.0.0",
            event="tag",
            run_url="https://github.com/wangzitian0/infra2/actions/runs/7",
            started_at="2026-11-01T00:00:00Z",
            finished_at="2026-11-01T00:01:00Z",
            checks=checks,
            alert_text=alert_text,
        )
        (
            records_dir / "stage-staging.release_validation-post-tag-v1.0.0.json"
        ).write_text(
            json.dumps(rec.to_dict()),
            encoding="utf-8",
        )

    # tag vN: the hook is red -> one page, the key is in the state issue
    result(("staging_gate", "fail"))
    assert w.step(name, job, alert, ok=False, event="push", **deploy)
    assert len(w.cards) == 1 and w.cards[0]["header"]["template"] == "red"
    (state,) = w.api.issues.values()
    assert key in state["body"]

    # tag vN+1: no App change, no hook ran -> nothing is resolved, no RESOLVED card
    result()
    assert w.step(name, job, resolve, ok=True, event="push", **deploy)
    assert len(w.cards) == 1
    assert w.api.open_titles() and key in state["body"]

    # tag vN+1 with another hook green: the red key was still not evaluated
    result(("smoke", "pass"))
    w.step(name, job, resolve, ok=True, event="push", **deploy)
    assert len(w.cards) == 1 and w.api.open_titles()

    # tag vN+2: the hook runs green -> the key resolves with one RESOLVED card
    result(("staging_gate", "pass"))
    w.step(name, job, resolve, ok=True, event="push", **deploy)
    assert len(w.cards) == 2 and w.titles()[1].startswith("✅ [已恢复]")
    assert w.api.open_titles() == []


NAME, JOB = "reconcile-iac-inputs.yml", "alert"
ALERT, RESOLVE = "Alert on failure", "Resolve the reconcile failure alert"
DEPLOY = {"RECONCILE_PHASE": "reconcile-deploy"}
TRUEALPHA_KEY = "app-hook:truealpha/app:staging_gate:staging"


def _write_result(tmp_path, alert_text, *hooks: tuple[str, str, str]) -> None:
    from common.core._sdk_wire import CheckVerdict, StageRecord

    records_dir = tmp_path / "stage-records"
    records_dir.mkdir(exist_ok=True)
    for existing in records_dir.glob("*.json"):
        existing.unlink()
    phase = "post" if hooks else "operation"
    checks = (
        tuple(
            CheckVerdict(f"{svc}:{slot}", status == "pass", "[v1] s")
            for svc, slot, status in hooks
        )
        if hooks
        else (
            CheckVerdict("staging:platform/x", alert_text is None, alert_text or "ok"),
        )
    )
    rec = StageRecord(
        env="staging.release_validation",
        phase=phase,
        subject="tag:v1",
        ref="refs/tags/v1",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/7",
        started_at="2026-11-01T00:00:00Z",
        finished_at="2026-11-01T00:01:00Z",
        checks=checks,
        alert_text=alert_text or "",
    )
    (records_dir / f"stage-staging.release_validation-{phase}-tag-v1.json").write_text(
        json.dumps(rec.to_dict()),
        encoding="utf-8",
    )


def test_a_second_red_hook_keeps_an_unevaluated_red_hook(monkeypatch, tmp_path) -> None:
    """#1634 re-review P2: another App's red run must not replace the stored hook key."""
    w = World(monkeypatch, tmp_path)
    _write_result(tmp_path, "hook FAILED", ("truealpha/app", "staging_gate", "fail"))
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    _write_result(
        tmp_path, "hook FAILED", ("finance_report/app", "staging_gate", "fail")
    )
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    (state,) = w.api.issues.values()
    assert TRUEALPHA_KEY in state["body"]
    _write_result(tmp_path, None, ("finance_report/app", "staging_gate", "pass"))
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", **DEPLOY)
    assert all(not t.startswith("✅") for t in w.titles())  # no false RESOLVED
    assert w.api.open_titles() and TRUEALPHA_KEY in state["body"]


def test_a_deploy_failure_keeps_a_red_hook(monkeypatch, tmp_path) -> None:
    """#1634 re-review P3: a container deploy failure must not replace the stored hook key."""
    w = World(monkeypatch, tmp_path)
    _write_result(tmp_path, "hook FAILED", ("truealpha/app", "staging_gate", "fail"))
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    _write_result(tmp_path, "🚨 IaC reconcile FAILED for v2")
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    (state,) = w.api.issues.values()
    assert TRUEALPHA_KEY in state["body"]
    _write_result(tmp_path, None)
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", **DEPLOY)
    assert all(not t.startswith("✅") for t in w.titles())
    assert w.api.open_titles() and TRUEALPHA_KEY in state["body"]


def test_the_app_hook_key_prefix_has_one_literal() -> None:
    """#1634: ``APP_HOOK_KEY_PREFIX`` is the one spelling; no second literal in code or workflows."""
    files = [
        *(p for p in (ROOT / "common").rglob("*.py") if "tests" not in p.parts),
        *(ROOT / "tools").rglob("*.py"),
        *WORKFLOWS.glob("*.y*ml"),
    ]
    hits = [
        p.relative_to(ROOT).as_posix()
        for p in sorted(files)
        for _ in range(p.read_text(encoding="utf-8").count("app-hook:"))
    ]
    assert hits == ["common/core/_sdk_wire.py"]


FINANCE_KEY = "app-hook:finance_report/app:staging_gate:staging"


def _red_hooks_then_green_finance(w, tmp_path):
    """truealpha red, finance red, then finance runs green: the state keeps truealpha only."""
    _write_result(tmp_path, "hook FAILED", ("truealpha/app", "staging_gate", "fail"))
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    _write_result(
        tmp_path, "hook FAILED", ("finance_report/app", "staging_gate", "fail")
    )
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    (state,) = w.api.issues.values()
    assert TRUEALPHA_KEY in state["body"] and FINANCE_KEY in state["body"]
    cards = len(w.cards)
    _write_result(tmp_path, None, ("finance_report/app", "staging_gate", "pass"))
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", **DEPLOY)
    assert len(w.cards) == cards  # no card: truealpha is still red
    return state, cards


def test_a_green_hook_leaves_the_state_while_another_stays_red(
    monkeypatch, tmp_path
) -> None:
    """#1634 round 3 (S1): the key that ran green is removed; the last green resolves once."""
    w = World(monkeypatch, tmp_path)
    state, cards = _red_hooks_then_green_finance(w, tmp_path)
    assert TRUEALPHA_KEY in state["body"] and FINANCE_KEY not in state["body"]
    assert w.api.open_titles()
    _write_result(tmp_path, None, ("truealpha/app", "staging_gate", "pass"))
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", **DEPLOY)
    assert len(w.cards) == cards + 1
    assert w.titles()[-1].startswith("✅ [已恢复]") and w.api.open_titles() == []
    assert sum(t.startswith("✅") for t in w.titles()) == 1


def test_a_hook_that_ran_green_pages_as_new_when_it_fails_again(
    monkeypatch, tmp_path
) -> None:
    """#1634 round 3 (S1b): a stale green key must not hide a new failure of that hook."""
    w = World(monkeypatch, tmp_path)
    state, cards = _red_hooks_then_green_finance(w, tmp_path)
    _write_result(
        tmp_path, "hook FAILED", ("finance_report/app", "staging_gate", "fail")
    )
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    assert len(w.cards) == cards + 1 and w.cards[-1]["header"]["template"] == "red"
    assert FINANCE_KEY in state["body"] and TRUEALPHA_KEY in state["body"]


def test_an_unreadable_state_marker_is_not_resolved_by_a_green_run(
    monkeypatch, tmp_path
) -> None:
    """#1634 round 3 (S4): with a sticky prefix, a state that cannot be read fails closed."""
    w = World(monkeypatch, tmp_path)
    _write_result(tmp_path, "hook FAILED", ("truealpha/app", "staging_gate", "fail"))
    w.step(NAME, JOB, ALERT, ok=False, event="push", **DEPLOY)
    (state,) = w.api.issues.values()
    state["body"] = re.sub(r"\{.*?\}", "{broken", state["body"], flags=re.S)
    _write_result(tmp_path, None)
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", **DEPLOY)
    assert all(not t.startswith("✅") for t in w.titles())
    assert w.api.open_titles()


def _write_operation(
    tmp_path, *deploys: tuple[str, bool], tag: str = "v4.10.46"
) -> None:
    """A Staging ``operation`` record of ``tag``: one deploy check for each ``(unit, ok)``."""
    from common.core._sdk_wire import CheckVerdict, StageRecord

    records_dir = tmp_path / "stage-records"
    records_dir.mkdir(exist_ok=True)
    for existing in records_dir.glob("*.json"):
        existing.unlink()
    red = [unit for unit, ok in deploys if not ok]
    rec = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject=f"tag:{tag}",
        ref=f"refs/tags/{tag}",
        event="push",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/7",
        started_at="2026-12-20T00:00:00Z",
        finished_at="2026-12-20T00:01:00Z",
        checks=tuple(
            CheckVerdict(
                f"staging:{unit}", ok, "ok" if ok else f"deploy_v2 failed: {unit} red"
            )
            for unit, ok in deploys
        ),
        alert_text=("🚨 IaC reconcile FAILED: " + ", ".join(red)) if red else "",
    )
    (
        records_dir / f"stage-staging.release_validation-operation-tag-{tag}.json"
    ).write_text(json.dumps(rec.to_dict()), encoding="utf-8")


def test_each_red_unit_of_a_train_has_its_own_page_key_and_resolves_alone(
    monkeypatch, tmp_path
) -> None:
    """#2519 R2, replayed on the shape of the v4.10.46 train, where a unit's deploy was red
    (here two units are red). The deploy page was keyed by the phase: a second red unit
    shared the first one's page, and any later run without a failed job resolved it, also a
    run that never redeployed the unit. Now each unit has its own key, and only a run whose
    operation record shows that unit's deploy green resolves it."""
    w = World(monkeypatch, tmp_path)
    todo = "app-hook:todo_v4_17/app:deploy:staging"
    truealpha = "app-hook:truealpha/app:deploy:staging"

    _write_operation(tmp_path, ("todo_v4_17/app", False), ("finance_report/app", True))
    assert w.step(
        NAME, JOB, ALERT, ok=False, event="push", FAILED_JOB="operation", **DEPLOY
    )
    (state,) = w.api.issues.values()
    assert todo in state["body"] and truealpha not in state["body"]

    # The next train: a second unit is red. It joins the page by its own key.
    _write_operation(
        tmp_path,
        ("todo_v4_17/app", False),
        ("truealpha/app", False),
        tag="v4.10.47",
    )
    assert w.step(
        NAME, JOB, ALERT, ok=False, event="push", FAILED_JOB="operation", **DEPLOY
    )
    assert todo in state["body"] and truealpha in state["body"]

    # A later train that deploys neither unit (only finance_report) resolves nothing.
    _write_operation(tmp_path, ("finance_report/app", True), tag="v4.10.48")
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", FAILED_JOB="", **DEPLOY)
    assert w.api.open_titles()
    assert todo in state["body"] and truealpha in state["body"]
    assert all(not t.startswith("✅") for t in w.titles())

    # todo_v4_17/app deploys green: only its key goes; truealpha/app keeps the page open.
    _write_operation(tmp_path, ("todo_v4_17/app", True), tag="v4.10.49")
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", FAILED_JOB="", **DEPLOY)
    (state,) = w.api.issues.values()
    assert todo not in state["body"] and truealpha in state["body"]
    assert w.api.open_titles()

    # truealpha/app deploys green: the page resolves.
    _write_operation(tmp_path, ("truealpha/app", True), tag="v4.10.50")
    w.step(NAME, JOB, RESOLVE, ok=True, event="push", FAILED_JOB="", **DEPLOY)
    assert w.api.open_titles() == []
    assert w.titles()[-1].startswith("✅ [已恢复]")


SYNC_ALERT, SYNC_RESOLVE = "Alert on failure", "Resolve the sync failure alert"
SYNC = {"RECONCILE_PHASE": "sync-app-releases"}


def test_a_stuck_sync_pages_once_and_the_first_green_tick_resolves_it(
    monkeypatch, tmp_path
) -> None:
    """#2613 replay of 2026-12-21 07:26Z-08:20Z: the release bot token was rejected, every
    15-minute tick failed in `sync-inputs`, and nobody was paged. One page, the repeats are
    reports, the first green tick resolves it, a second green tick sends nothing; an open
    Staging failure is neither paged nor closed by the sync state."""
    w = World(monkeypatch, tmp_path)
    red = {"FAILED_JOB": "sync-inputs", **SYNC}

    # a Staging failure is open before the outage
    w.step(
        NAME,
        JOB,
        ALERT,
        ok=False,
        event="push",
        RECONCILE_PHASE="reconcile-deploy",
        GITHUB_REF="refs/tags/v9.9.9",
    )
    staging_cards = len(w.cards)
    assert staging_cards == 1 and len(w.api.open_titles()) == 1

    for tick in range(4):  # 07:31Z, 07:40Z, 07:52Z, 08:07Z: the same failure
        assert w.step(
            NAME, JOB, SYNC_ALERT, ok=False, GITHUB_RUN_ID=str(100 + tick), **red
        )
    assert len(w.cards) == staging_cards + 1  # one page for four red ticks
    assert w.cards[-1]["header"]["template"] == "red"
    assert len(w.api.open_titles()) == 2  # the Staging state and the sync state

    green = {"FAILED_JOB": "", "SYNC_INPUTS_RESULT": "success", **SYNC}
    assert w.step(NAME, JOB, SYNC_RESOLVE, ok=True, **green)  # 08:22Z
    assert w.titles()[-1].startswith("✅ [已恢复]")
    assert len(w.cards) == staging_cards + 2
    assert len(w.api.open_titles()) == 1  # the Staging state stays open

    assert w.step(NAME, JOB, SYNC_RESOLVE, ok=True, **green)  # the next green tick
    assert len(w.cards) == staging_cards + 2  # nothing more


def test_the_sync_resolve_step_runs_only_for_a_green_sync_tick(
    monkeypatch, tmp_path
) -> None:
    """#2613: a red sync tick, a tick whose operation failed, a deploy run and a dry run
    never run the sync resolve step."""
    step = _step(NAME, JOB, SYNC_RESOLVE)
    base = {"FAILED_JOB": "", "SYNC_INPUTS_RESULT": "success", **SYNC}
    assert _runs(step, ok=True, env=base)
    assert not _runs(step, ok=True, env={**base, "FAILED_JOB": "sync-inputs"})
    assert not _runs(step, ok=True, env={**base, "FAILED_JOB": "operation"})
    assert not _runs(step, ok=True, env={**base, "SYNC_INPUTS_RESULT": "skipped"})
    assert not _runs(step, ok=True, env={**base, "RECONCILE_PHASE": "reconcile-deploy"})
    assert not _runs(step, ok=True, env=base, event="workflow_dispatch", dry=True)
