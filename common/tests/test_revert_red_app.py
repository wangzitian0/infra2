"""Revert of a red App release at Staging (#2520 slice 3.4): offline plan and PR tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

import tools.revert_red_app as rra

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/reconcile-iac-inputs.yml"
FR, TA, CANARY = "finance_report/app", "truealpha/app", "todo_v4_16/app"
STAGING = rra.STAGING_ENV
PINS = {
    "v1.0.5": {FR: "v0.3.5", TA: "v0.2.5", CANARY: "v4.16.5"},
    "v1.0.4": {FR: "v0.3.4", TA: "v0.2.4", CANARY: "v4.16.4"},
    "v1.0.3": {FR: "v0.3.3", TA: "v0.2.3", CANARY: "v4.16.3"},
    "v1.0.2": {FR: "v0.3.2", TA: "v0.2.2", CANARY: "v4.16.2"},
    "v1.0.1": {FR: "v0.3.1", TA: "v0.2.1", CANARY: "v4.16.1"},
}


def gate(service: str, release: str, ok: bool = True) -> dict:
    name = f"{service}:staging_gate" + ("#4.16" if service == CANARY else "")
    return {"name": name, "ok": ok, "detail": f"[{release}] " + ("pass" if ok else "x")}


def not_evaluated(service: str, why: str) -> dict:
    return {
        "name": f"{service}:post",
        "ok": False,
        "skipped": True,
        "detail": f"not evaluated: {why}",
    }


def post(tag: str, *checks: dict, env: str = STAGING) -> dict:
    return {
        "env": env,
        "phase": "post",
        "subject": f"tag:{tag}",
        "run_url": f"https://github.com/o/r/actions/runs/{tag[-1]}",
        "checks": list(checks),
    }


def green_post(tag: str) -> dict:
    return post(tag, *(gate(s, r) for s, r in PINS[tag].items()))


def plan(
    posts: dict[str, dict],
    *,
    current: dict[str, str] | None = None,
    operations: dict[str, dict] | None = None,
    marker: str | None = None,
    **kw,
):
    return rra.plan_reverts(
        list(PINS),
        current_pins=current or PINS["v1.0.5"],
        pins_at=lambda tag: PINS[tag],
        read_post=posts.get,
        read_operation=(operations or {}).get,
        marker=marker,
        **kw,
    )


def base_posts() -> dict[str, dict]:
    return {t: green_post(t) for t in ("v1.0.4", "v1.0.3", "v1.0.2", "v1.0.1")}


def test_one_red_app_gate_moves_only_that_pin_to_its_last_green_release() -> None:
    posts = base_posts() | {
        "v1.0.5": post(
            "v1.0.5",
            gate(FR, "v0.3.5", ok=False),
            gate(TA, "v0.2.5"),
            gate(CANARY, "v4.16.5"),
        )
    }
    plans, held = plan(posts)
    assert [(p.service, p.red_release, p.green_release) for p in plans] == [
        (FR, "v0.3.5", "v0.3.4")
    ]
    assert plans[0].red_tag == "v1.0.5" and plans[0].green_tag == "v1.0.4"
    assert plans[0].branch == "chore/revert-red-app-finance-report-app"
    assert held == []


def test_two_red_apps_give_two_plans() -> None:
    posts = base_posts() | {
        "v1.0.5": post(
            "v1.0.5",
            gate(FR, "v0.3.5", ok=False),
            gate(TA, "v0.2.5", ok=False),
            gate(CANARY, "v4.16.5"),
        )
    }
    plans, _ = plan(posts)
    assert {(p.service, p.green_release) for p in plans} == {
        (FR, "v0.3.4"),
        (TA, "v0.2.4"),
    }
    assert len({p.branch for p in plans}) == 2


def test_a_red_canary_line_reverts_only_its_own_pin() -> None:
    posts = base_posts() | {
        "v1.0.5": post(
            "v1.0.5",
            gate(FR, "v0.3.5"),
            gate(TA, "v0.2.5"),
            not_evaluated(CANARY, f"red in operation: {CANARY}:canary_verify#4.16"),
        )
    }
    plans, _ = plan(posts)
    assert [(p.service, p.green_release) for p in plans] == [(CANARY, "v4.16.4")]


@pytest.mark.parametrize(
    "why",
    [
        "not deployed: it waits for red platform/postgres",
        "the train stopped before any deploy: host_admission",
        "its prover todo_v4_16/app is red in operation",
        "red in operation: platform/postgres:smoke",
        "red in operation: todo_v4_16/app:canary_verify#4.16, platform/x:smoke",
        "the operation job failed and its record was not read",
    ],
)
def test_a_cause_that_is_not_the_apps_own_reverts_nothing(why: str) -> None:
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", not_evaluated(FR, why), gate(TA, "v0.2.5"))
    }
    plans, held = plan(posts)
    assert plans == []
    assert any(h.service == FR and "not its own" in h.reason for h in held)


def test_an_own_deploy_failure_needs_the_operation_record() -> None:
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", not_evaluated(FR, "its deploy failed"))
    }
    own = {"checks": [{"name": f"staging:{FR}", "ok": False, "detail": "rc 1"}]}
    plans, _ = plan(posts, operations={"v1.0.5": own})
    assert [(p.service, p.green_release) for p in plans] == [(FR, "v0.3.4")]
    shared = {"checks": [{"name": f"staging:{FR},platform/x", "ok": False}]}
    plans, held = plan(posts, operations={"v1.0.5": shared})
    assert plans == [] and "also holds platform/x" in held[0].reason
    plans, held = plan(posts)
    assert plans == [] and "operation record is unread" in held[0].reason


def test_a_platform_unit_red_reverts_no_app() -> None:
    posts = base_posts() | {
        "v1.0.5": post(
            "v1.0.5",
            gate(FR, "v0.3.5"),
            gate(TA, "v0.2.5"),
            not_evaluated("platform/postgres", "its deploy failed"),
        )
    }
    assert plan(posts) == ([], [])


def test_no_earlier_green_release_within_the_bound_names_the_reason() -> None:
    posts = {
        "v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False)),
        "v1.0.4": post("v1.0.4", gate(FR, "v0.3.4", ok=False)),
    }
    plans, held = plan(posts)
    assert plans == []
    assert held[0].service == FR
    assert (
        "no Staging-green release of finance_report/app older than v1.0.5"
        in held[0].reason
    )
    # The scan bound: green at v1.0.2 is out of reach with a 2-tag bound.
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False)),
        "v1.0.4": post("v1.0.4", gate(FR, "v0.3.4", ok=False)),
        "v1.0.3": post("v1.0.3", gate(FR, "v0.3.3", ok=False)),
    }
    assert plan(posts, green_scan_tags=2)[0] == []
    assert plan(posts, green_scan_tags=3)[0][0].green_release == "v0.3.2"


def test_the_production_marker_bounds_the_scan() -> None:
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False)),
        "v1.0.4": post("v1.0.4", gate(FR, "v0.3.4", ok=False)),
        "v1.0.3": post("v1.0.3", gate(FR, "v0.3.3", ok=False)),
    }
    plans, held = plan(posts, marker="v1.0.3")
    assert plans == [] and "not below the production marker v1.0.3" in held[0].reason
    assert plan(posts, marker="v1.0.2")[0][0].green_tag == "v1.0.2"


def test_an_app_already_at_its_green_release_gets_nothing() -> None:
    posts = base_posts() | {"v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False))}
    current = PINS["v1.0.5"] | {FR: "v0.3.4"}
    # Main pins v0.3.4, which is green at v1.0.4: nothing to revert, no PR.
    assert plan(posts, current=current)[0] == []
    # With no green verdict of the current pin in reach, the move is named.
    only = {"v1.0.5": posts["v1.0.5"]}
    plans, held = plan(only, current=current)
    assert plans == []
    assert "v0.3.5 was red at v1.0.5, and main pins v0.3.4" in held[0].reason


def test_a_release_that_was_green_before_is_not_reverted() -> None:
    pins = dict(PINS)
    pins["v1.0.4"] = PINS["v1.0.4"] | {FR: "v0.3.5"}
    posts = base_posts() | {"v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False))}
    posts["v1.0.4"] = post("v1.0.4", gate(FR, "v0.3.5"))
    plans, held = rra.plan_reverts(
        list(pins),
        current_pins=PINS["v1.0.5"],
        pins_at=lambda tag: pins[tag],
        read_post=posts.get,
        read_operation=lambda _t: None,
    )
    assert plans == [] and "was green at v1.0.4" in held[0].reason


def test_a_production_record_reverts_nothing() -> None:
    posts = base_posts() | {
        "v1.0.5": post(
            "v1.0.5", gate(FR, "v0.3.5", ok=False), env="prod.release_integrity"
        )
    }
    plans, held = plan(posts)
    assert plans == []
    assert "not a Staging record" in held[0].reason


def test_a_newer_green_verdict_supersedes_an_older_red_one() -> None:
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", gate(FR, "v0.3.5")),
        "v1.0.4": post("v1.0.4", gate(FR, "v0.3.4", ok=False)),
    }
    assert plan(posts)[0] == []


def test_a_red_gate_in_an_older_tag_still_counts_when_the_newest_does_not_cover_it() -> (
    None
):
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", gate(TA, "v0.2.5")),
        "v1.0.4": post("v1.0.4", gate(FR, "v0.3.4", ok=False)),
    }
    current = PINS["v1.0.5"] | {FR: "v0.3.4"}
    plans, _ = plan(posts, current=current)
    assert [(p.service, p.red_release, p.green_release) for p in plans] == [
        (FR, "v0.3.4", "v0.3.3")
    ]


def test_a_hash_skip_that_carries_a_green_gate_counts_as_green() -> None:
    posts = base_posts() | {
        "v1.0.5": post("v1.0.5", gate(FR, "v0.3.5", ok=False)),
        "v1.0.4": post(
            "v1.0.4",
            {"name": f"{FR}:hash_skip", "ok": True, "detail": "[v0.3.4] carried"},
        ),
    }
    assert plan(posts)[0][0].green_tag == "v1.0.4"


def test_an_unread_record_plans_nothing() -> None:
    def unread(_tag: str):
        raise rra.RecordUnread("rate limited")

    with pytest.raises(rra.RecordUnread):
        rra.plan_reverts(
            list(PINS),
            current_pins=PINS["v1.0.5"],
            pins_at=lambda tag: PINS[tag],
            read_post=unread,
            read_operation=unread,
        )


REPOS_YAML = """\
repositories:
  - id: finance-report
    checkout: remote
    role: external-application
    release_tag: v0.3.5
  - id: truealpha
    checkout: remote
    role: external-application
    release_tag: v0.2.5
"""


def _plan() -> rra.RevertPlan:
    return rra.RevertPlan(
        FR, "v0.3.5", "v0.3.4", "v1.0.5", "v1.0.4", "x gate is red", "https://r/1"
    )


def test_the_pr_moves_only_the_red_apps_pin_and_says_it_marks_nothing_green(
    tmp_path: Path,
) -> None:
    (tmp_path / "harness").mkdir()
    repos = tmp_path / "harness" / "repos.yaml"
    repos.write_text(REPOS_YAML, encoding="utf-8")
    opened: list[dict] = []

    def fake_open(root, **kw):
        opened.append(kw)
        return {"pr_created": True, "pr_url": "https://pr/1", "pr_number": 1}

    copies: list[dict] = []

    def fake_copies(refs, *, root, fetcher=None):
        copies.append(dict(refs))
        return ["finance_report/x/env.manifest.json"]

    original = rra.write_manifest_copies
    rra.write_manifest_copies = fake_copies
    try:
        result = rra.apply_plan(_plan(), tmp_path, create_pr=True, open_pr=fake_open)
    finally:
        rra.write_manifest_copies = original
    assert repos.read_text(encoding="utf-8") == REPOS_YAML.replace("v0.3.5", "v0.3.4")
    assert copies == [{FR: "v0.3.4"}]
    assert result["pr_created"] is True
    kw = opened[0]
    assert kw["pr_branch"] == "chore/revert-red-app-finance-report-app"
    assert kw["paths_to_add"] == [
        "harness/repos.yaml",
        "finance_report/x/env.manifest.json",
    ]
    assert kw["commit_msg"].startswith(
        "fix(train): revert finance_report/app to v0.3.4"
    )
    assert "does not mark `v0.3.5` green" in kw["pr_body"]
    assert "x gate is red" in kw["pr_body"] and "https://r/1" in kw["pr_body"]


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "repos.yaml").write_text(REPOS_YAML, encoding="utf-8")
    result = rra.apply_plan(_plan(), tmp_path, create_pr=False)
    assert result["dry_run"] is True
    assert (tmp_path / "harness" / "repos.yaml").read_text(
        encoding="utf-8"
    ) == REPOS_YAML


def test_an_open_revert_pr_is_updated_not_duplicated(tmp_path: Path) -> None:
    """``_open_or_update_pr`` finds the PR by its head branch: a second run creates none."""
    git = lambda *a: subprocess.run(  # noqa: E731
        ["git", *a], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    git("init", "-q")
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "repos.yaml").write_text(REPOS_YAML, encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    (tmp_path / "harness" / "repos.yaml").write_text(
        REPOS_YAML.replace("v0.3.5", "v0.3.4"), encoding="utf-8"
    )
    calls: list[list[str]] = []

    def runner(argv, **kw):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, '[{"number": 7, "url": "https://pr/7"}]', ""
            )
        if argv[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[:2] == ["git", "push"] or argv[:3] == ["gh", "pr", "edit"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.run(argv, **kw)

    out = rra._open_or_update_pr(
        tmp_path,
        pr_branch=_plan().branch,
        commit_msg="t",
        pr_body="b",
        paths_to_add=["harness/repos.yaml"],
        runner=runner,
    )
    assert out["pr_created"] is False and out["pr_number"] == 7
    assert not any(c[:3] == ["gh", "pr", "create"] for c in calls)


def test_the_sync_job_runs_the_revert_after_the_tag_step_with_the_bot_token() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["sync-inputs"]
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "write",
    }
    names = [s.get("name") for s in job["steps"]]
    step = job["steps"][
        names.index("Revert a red App release to its last Staging-green release")
    ]
    assert names.index(step["name"]) > names.index(
        "Cut the Staging release tag at a D3 trigger"
    )
    assert step["if"] == "${{ !inputs.promote_prod }}"
    assert step["env"]["SYNC_PR_TOKEN"] == "${{ secrets.INFRA2_RELEASE_BOT_TOKEN }}"
    assert 'GITHUB_TOKEN="$SYNC_PR_TOKEN" GH_TOKEN="$SYNC_PR_TOKEN"' in step["run"]
    assert "python -m tools.revert_red_app" in step["run"]


def test_main_plans_from_the_tags_of_a_git_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dry run end to end: tags and ``harness/repos.yaml`` from git, records from the readers."""

    def git(*argv: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )

    (tmp_path / "harness").mkdir()
    repos = tmp_path / "harness" / "repos.yaml"
    git("init", "-q")
    for tag, release in (
        ("v1.0.1", "v0.3.1"),
        ("v1.0.2", "v0.3.2"),
        ("v1.0.3", "v0.3.3"),
    ):
        repos.write_text(REPOS_YAML.replace("v0.3.5", release), encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", tag)
        git("tag", tag)
    posts = {
        "v1.0.3": post("v1.0.3", gate(FR, "v0.3.3", ok=False)),
        "v1.0.2": post("v1.0.2", gate(FR, "v0.3.2")),
    }
    code = rra.main(
        ["--repo-root", str(tmp_path)],
        read_post=posts.get,
        read_operation=lambda _t: None,
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "finance_report/app: v0.3.3 -> v0.3.2" in out
    assert '"dry_run": true' in out
    assert repos.read_text(encoding="utf-8").count("v0.3.3") == 1
