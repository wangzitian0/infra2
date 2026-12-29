"""Revert of a red App release at Staging (#2520 slice 3.4): offline plan and PR tests.

The principle: a revert is only for a release defect, and every doubt means no revert.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

import tools.revert_red_app as rra

# finance_report is this module's example App (common/tests/conftest.py).
pytestmark = pytest.mark.usefixtures("finance_report_attached")

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/reconcile-iac-inputs.yml"
FR, TA, CANARY = "finance_report/app", "truealpha/app", "todo_v4_16/app"
STAGING = rra.STAGING_ENV
# v1.0.5 and v1.0.4 carry the same releases (the unit was gated again); older tags differ.
PINS = {
    "v1.0.5": {FR: "v0.3.5", TA: "v0.2.5", CANARY: "v4.16.5"},
    "v1.0.4": {FR: "v0.3.5", TA: "v0.2.5", CANARY: "v4.16.5"},
    "v1.0.3": {FR: "v0.3.3", TA: "v0.2.3", CANARY: "v4.16.3"},
    "v1.0.2": {FR: "v0.3.2", TA: "v0.2.2", CANARY: "v4.16.2"},
    "v1.0.1": {FR: "v0.3.1", TA: "v0.2.1", CANARY: "v4.16.1"},
}


def gate(service: str, release: str, ok: bool = True, detail: str = "x") -> dict:
    name = f"{service}:staging_gate" + ("#4.16" if service == CANARY else "")
    return {
        "name": name,
        "ok": ok,
        "detail": f"[{release}] " + ("pass" if ok else detail),
    }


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


def red_twice(*, fr: dict | None = None, ta: dict | None = None) -> dict[str, dict]:
    """Old green records and the same red check of the newest two tags (the same release)."""
    posts = {t: green_post(t) for t in ("v1.0.3", "v1.0.2", "v1.0.1")}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            fr or gate(FR, "v0.3.5"),
            ta or gate(TA, "v0.2.5"),
            gate(CANARY, "v4.16.5"),
        )
    return posts


def plan(
    posts: dict[str, dict],
    *,
    current: dict[str, str] | None = None,
    operations: dict[str, dict] | None = None,
    marker: str = "v1.0.1",
    pins: dict[str, dict[str, str]] | None = None,
    excluded: frozenset[str] = frozenset({CANARY}),
    **kw,
):
    table = pins or PINS
    return rra.plan_reverts(
        list(table),
        current_pins=current or table["v1.0.5"],
        pins_at=lambda tag: table[tag],
        read_post=posts.get,
        read_operation=(operations or {}).get,
        marker=marker,
        excluded=excluded,
        **kw,
    )


def test_a_gate_red_in_two_records_moves_only_that_pin_to_its_last_green_release() -> (
    None
):
    plans, held = plan(red_twice(fr=gate(FR, "v0.3.5", ok=False)))
    assert [(p.service, p.red_release, p.green_release) for p in plans] == [
        (FR, "v0.3.5", "v0.3.3")
    ]
    assert plans[0].red_tag == "v1.0.5" and plans[0].green_tag == "v1.0.3"
    assert plans[0].confirmed_tags == ("v1.0.5", "v1.0.4")
    assert plans[0].branch == "chore/revert-red-app-finance-report-app"
    assert held == []


def test_one_red_gate_is_not_enough() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    del posts["v1.0.4"]
    plans, held = plan(posts)
    assert plans == []
    assert "red once, at v1.0.5" in held[0].reason
    assert "the next record decides" in held[0].reason
    # A green record of the same release in between does not confirm it either.
    posts["v1.0.4"] = green_post("v1.0.4")
    assert plan(posts)[0] == []


def test_two_apps_red_with_a_429_that_names_each_app_revert_nothing() -> None:
    posts = red_twice(
        fr=gate(
            FR, "v0.3.5", ok=False, detail="429 Too Many Requests for finance_report"
        ),
        ta=gate(TA, "v0.2.5", ok=False, detail="429 Too Many Requests for truealpha"),
    )
    plans, held = plan(posts)
    assert plans == []
    assert {h.service for h in held} == {FR, TA}
    assert all("two units red in one record" in h.reason for h in held)
    assert all("not attributable to one release" in h.reason for h in held)


def test_two_apps_red_for_different_causes_are_not_attributable_either() -> None:
    posts = red_twice(
        fr=gate(FR, "v0.3.5", ok=False, detail="assertion failed in the upload test"),
        ta=gate(TA, "v0.2.5", ok=False, detail="KeyError in the parse journey"),
    )
    assert plan(posts)[0] == []


def test_a_platform_unit_red_next_to_a_red_app_is_not_attributable() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag]["checks"].append(
            not_evaluated("platform/postgres", "its deploy failed")
        )
    plans, held = plan(posts)
    assert plans == []
    assert "two units red in one record" in held[0].reason


def test_a_record_with_one_unit_that_is_red_has_no_green_unit_to_compare() -> None:
    posts = {t: green_post(t) for t in ("v1.0.3", "v1.0.2", "v1.0.1")}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(tag, gate(FR, "v0.3.5", ok=False))
    plans, held = plan(posts)
    assert plans == []
    assert "not attributable to one release" in held[0].reason


def test_every_unit_red_is_an_environment_red_and_reverts_nothing() -> None:
    posts = {t: green_post(t) for t in ("v1.0.3", "v1.0.2", "v1.0.1")}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            gate(FR, "v0.3.5", ok=False, detail="a"),
            gate(TA, "v0.2.5", ok=False, detail="b"),
            not_evaluated(CANARY, f"red in operation: {CANARY}:canary_verify#4.16"),
        )
    plans, held = plan(posts)
    assert plans == []
    assert any("two units red in one record" in h.reason for h in held)


def test_a_red_canary_line_reverts_nothing_and_leaves_the_app_gates_green() -> None:
    posts = {t: green_post(t) for t in ("v1.0.3", "v1.0.2", "v1.0.1")}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            gate(FR, "v0.3.5"),
            gate(TA, "v0.2.5"),
            not_evaluated(CANARY, f"red in operation: {CANARY}:canary_verify#4.16"),
        )
    plans, held = plan(posts)
    assert plans == []
    assert [h.service for h in held] == [CANARY]
    assert "Canary line" in held[0].reason and "no revert" in held[0].reason
    # Without the exclusion the same two records would plan a revert: the rule is by row.
    assert [p.service for p in plan(posts, excluded=frozenset())[0]] == [CANARY]


@pytest.mark.parametrize(
    "why",
    [
        "not deployed: it waits for red platform/postgres",
        "the train stopped before any deploy: host_admission",
        "its prover todo_v4_16/app is red in operation",
        "red in operation: platform/postgres:smoke",
        "red in operation: finance_report/app:smoke, platform/x:smoke",
        "the operation job failed and its record was not read",
    ],
)
def test_a_cause_that_is_not_the_apps_own_reverts_nothing(why: str) -> None:
    posts = red_twice(fr=not_evaluated(FR, why))
    plans, held = plan(posts)
    assert plans == []
    assert any(h.service == FR and "not its own" in h.reason for h in held)


def _op(detail: str, name: str = f"staging:{FR}") -> dict:
    return {"checks": [{"name": name, "ok": False, "detail": detail}]}


@pytest.mark.parametrize(
    "detail",
    [
        "",
        "Command timed out after 600s",
        "502 Bad Gateway",
        "429 Too Many Requests",
        "deploy_v2 failed: container is not healthy",
    ],
)
def test_an_own_deploy_failure_needs_two_records_whatever_its_text(detail: str) -> None:
    posts = red_twice(fr=not_evaluated(FR, "its deploy failed"))
    both = {"v1.0.5": _op(detail), "v1.0.4": _op(detail)}
    once = {k: v for k, v in posts.items() if k != "v1.0.4"}
    plans, held = plan(once, operations=both)
    assert plans == []
    assert "red once, at v1.0.5" in held[0].reason
    plans, _ = plan(posts, operations=both)
    assert [(p.service, p.green_release) for p in plans] == [(FR, "v0.3.3")]
    assert plans[0].confirmed_tags == ("v1.0.5", "v1.0.4")


def test_two_deploy_failures_that_name_each_app_are_not_attributable() -> None:
    posts = red_twice(
        fr=not_evaluated(FR, "its deploy failed"),
        ta=not_evaluated(TA, "its deploy failed"),
    )
    op = {
        "checks": [
            {"name": f"staging:{FR}", "ok": False, "detail": "429 for finance_report"},
            {"name": f"staging:{TA}", "ok": False, "detail": "429 for truealpha"},
        ]
    }
    plans, held = plan(posts, operations={"v1.0.5": op, "v1.0.4": op})
    assert plans == []
    assert all("not attributable to one release" in h.reason for h in held)


def test_an_own_operation_check_red_needs_two_records() -> None:
    red = not_evaluated(FR, f"red in operation: {FR}:smoke")
    posts = red_twice(fr=red)
    once = {k: v for k, v in posts.items() if k != "v1.0.4"}
    assert plan(once)[0] == []
    assert [p.service for p in plan(posts)[0]] == [FR]


def test_an_own_deploy_failure_needs_a_command_that_holds_the_unit_alone() -> None:
    posts = red_twice(fr=not_evaluated(FR, "its deploy failed"))
    shared = _op("boom", name=f"staging:{FR},platform/x")
    plans, held = plan(posts, operations={"v1.0.5": shared, "v1.0.4": shared})
    assert plans == [] and "also holds platform/x" in held[0].reason
    plans, held = plan(posts)
    assert plans == [] and "operation record is unread" in held[0].reason


def test_a_platform_unit_red_reverts_no_app() -> None:
    posts = red_twice()
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag]["checks"].append(
            not_evaluated("platform/postgres", "its deploy failed")
        )
    assert plan(posts) == ([], [])


def _no_marker_pin() -> dict[str, dict[str, str]]:
    pins = {t: dict(v) for t, v in PINS.items()}
    del pins["v1.0.1"][FR]  # the marker tag pins no release of the unit
    return pins


def test_no_green_release_and_no_marker_pin_names_the_reason() -> None:
    posts = {t: post(t, gate(FR, PINS[t][FR], ok=False)) for t in PINS}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(tag, gate(FR, "v0.3.5", ok=False), gate(TA, "v0.2.5"))
    plans, held = plan(posts, pins=_no_marker_pin())
    assert plans == []
    assert held[0].service == FR
    assert (
        "no Staging-green release of finance_report/app older than v1.0.5"
        in held[0].reason
    )
    assert "the production marker v1.0.1 pins no release of finance_report/app" in (
        held[0].reason
    )


def test_the_scan_bound_counts_tags_and_the_marker_pin_is_the_fallback() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    posts["v1.0.3"] = post("v1.0.3", gate(FR, "v0.3.3", ok=False), gate(TA, "v0.2.3"))
    # The tags below the red tag: v1.0.4 (red), v1.0.3 (red), v1.0.2 (green).
    two = plan(posts, green_scan_tags=2)[0][0]
    assert (two.green_release, two.green_tag, two.anchor) == (
        "v0.3.1",
        "v1.0.1",
        rra.MARKER_ANCHOR,
    )
    three = plan(posts, green_scan_tags=3)[0][0]
    assert (three.green_release, three.anchor) == ("v0.3.2", "")


def test_the_production_marker_bounds_the_scan() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    posts["v1.0.3"] = post("v1.0.3", gate(FR, "v0.3.3", ok=False), gate(TA, "v0.2.3"))
    # No green gate in reach above the marker v1.0.3: the marker pin is the anchor.
    plans, _ = plan(posts, marker="v1.0.3")
    assert [(p.green_release, p.green_tag, p.anchor) for p in plans] == [
        ("v0.3.3", "v1.0.3", rra.MARKER_ANCHOR)
    ]
    assert plan(posts, marker="v1.0.2")[0][0].green_tag == "v1.0.2"


def _real_case_posts() -> dict[str, dict]:
    """Two tags whose trains did not redeploy the unit, then the red release in two tags."""
    posts = {
        "v1.0.2": post("v1.0.2", gate(TA, "v0.2.2"), gate(CANARY, "v4.16.2")),
        "v1.0.3": post("v1.0.3", gate(TA, "v0.2.3"), gate(CANARY, "v4.16.3")),
    }
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            gate(FR, "v0.3.5", ok=False),
            gate(TA, "v0.2.5"),
            gate(CANARY, "v4.16.5"),
        )
    return posts


def test_a_unit_not_redeployed_since_the_marker_reverts_to_the_marker_pin() -> None:
    plans, held = plan(_real_case_posts(), marker="v1.0.2")
    assert held == []
    (found,) = plans
    assert (found.service, found.red_release, found.green_release) == (
        FR,
        "v0.3.5",
        "v0.3.2",
    )
    assert (found.green_tag, found.anchor) == ("v1.0.2", rra.MARKER_ANCHOR)
    assert found.confirmed_tags == ("v1.0.5", "v1.0.4")
    body = rra.render_pr_body(found)
    assert "production marker v1.0.2 pins v0.3.2" in body
    assert "No Staging gate of this unit is green" in body


def test_a_marker_pin_equal_to_the_red_release_reverts_nothing() -> None:
    pins = {t: dict(v) for t, v in PINS.items()}
    pins["v1.0.2"][FR] = "v0.3.5"
    plans, held = plan(_real_case_posts(), marker="v1.0.2", pins=pins)
    assert plans == []
    assert "production marker v1.0.2 pins v0.3.5, the red release itself" in (
        held[0].reason
    )


def test_a_marker_pin_newer_than_the_red_release_is_no_downgrade_target() -> None:
    pins = {t: dict(v) for t, v in PINS.items()}
    pins["v1.0.2"][FR] = "v0.3.9"
    plans, held = plan(_real_case_posts(), marker="v1.0.2", pins=pins)
    assert plans == []
    assert "newer than the red release" in held[0].reason


def test_a_green_gate_newer_than_the_marker_beats_the_marker_pin() -> None:
    posts = _real_case_posts()
    posts["v1.0.3"] = post("v1.0.3", gate(FR, "v0.3.3"), gate(TA, "v0.2.3"))
    (found,) = plan(posts, marker="v1.0.2")[0]
    assert (found.green_release, found.green_tag, found.anchor) == (
        "v0.3.3",
        "v1.0.3",
        "",
    )
    assert "gate is green in `v1.0.3`" in rra.render_pr_body(found)


def test_no_marker_pin_readable_plans_nothing() -> None:
    plans, held = plan(_real_case_posts(), marker="v1.0.1", pins=_no_marker_pin())
    assert plans == []
    assert "pins no release of finance_report/app" in held[0].reason


def test_an_unread_production_marker_fails_closed() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    plans, held = plan(posts, marker="")
    assert plans == []
    assert "production marker" in held[0].reason and "unread" in held[0].reason


def test_an_app_already_at_its_green_release_gets_nothing() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    current = PINS["v1.0.5"] | {FR: "v0.3.3"}
    assert plan(posts, current=current)[0] == []
    # With no green verdict of the current pin in reach, the move is named.
    only = {t: posts[t] for t in ("v1.0.5", "v1.0.4")}
    plans, held = plan(only, current=current)
    assert plans == []
    assert "v0.3.5 was red at v1.0.5, and main pins v0.3.3" in held[0].reason


def test_a_release_that_was_green_before_is_not_reverted() -> None:
    pins = {t: dict(v) for t, v in PINS.items()}
    pins["v1.0.3"][FR] = "v0.3.5"
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    posts["v1.0.3"] = post("v1.0.3", gate(FR, "v0.3.5"), gate(TA, "v0.2.3"))
    plans, held = plan(posts, pins=pins)
    assert plans == [] and "was green at v1.0.3" in held[0].reason


def test_a_production_record_reverts_nothing() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag]["env"] = "prod.release_integrity"
    plans, held = plan(posts)
    assert plans == []
    assert any("not a Staging record" in h.reason for h in held)


def test_a_newer_green_verdict_supersedes_older_red_ones() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    posts["v1.0.5"] = post("v1.0.5", gate(FR, "v0.3.5"), gate(TA, "v0.2.5"))
    assert plan(posts)[0] == []


def test_a_hash_skip_that_carries_a_green_gate_counts_as_green() -> None:
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    posts["v1.0.3"] = post(
        "v1.0.3",
        {"name": f"{FR}:hash_skip", "ok": True, "detail": "[v0.3.3] carried"},
        gate(TA, "v0.2.3"),
    )
    assert plan(posts)[0][0].green_tag == "v1.0.3"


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
            marker="v1.0.1",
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


def _plan(
    service: str = FR, red: str = "v0.3.5", green: str = "v0.3.3"
) -> rra.RevertPlan:
    return rra.RevertPlan(
        service,
        red,
        green,
        "v1.0.5",
        "v1.0.3",
        "x gate is red",
        "https://r/1",
        confirmed_tags=("v1.0.5", "v1.0.4"),
    )


def _git(root: Path, *argv: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *argv],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def _checkout(root: Path) -> Path:
    """A git checkout with `harness/repos.yaml` committed and `origin/main` at HEAD."""
    (root / "harness").mkdir()
    (root / "harness" / "repos.yaml").write_text(REPOS_YAML, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def _runner_without_github(argv, **kw):
    """Real git; `gh pr list` answers with no PR; push, fetch and `gh pr edit` do nothing."""
    if argv[:3] == ["gh", "pr", "list"]:
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    if argv[:2] in (["git", "push"], ["git", "fetch"]) or argv[:3] == [
        "gh",
        "pr",
        "edit",
    ]:
        return subprocess.CompletedProcess(argv, 0, "", "")
    return subprocess.run(argv, **kw)


def test_the_pr_moves_only_the_red_apps_pin_and_says_what_it_does_not_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _checkout(tmp_path)
    repos = root / "harness" / "repos.yaml"
    opened: list[dict] = []
    copies: list[dict] = []
    written: list[str] = []

    def fake_open(root, **kw):
        written.append(repos.read_text(encoding="utf-8"))
        opened.append(kw)
        return {"pr_created": True, "pr_url": "https://pr/1", "pr_number": 1}

    def fake_copies(refs, *, root, fetcher=None):
        copies.append(dict(refs))
        return ["finance_report/x/env.manifest.json"]

    monkeypatch.setattr(rra, "write_manifest_copies", fake_copies)
    result = rra.apply_plan(
        _plan(), root, create_pr=True, open_pr=fake_open, runner=_runner_without_github
    )
    assert written == [REPOS_YAML.replace("v0.3.5", "v0.3.3", 1)]
    assert (
        repos.read_text(encoding="utf-8") == REPOS_YAML
    )  # the tree is back at the base
    assert copies == [{FR: "v0.3.3"}]
    assert result["pr_created"] is True
    kw = opened[0]
    assert kw["pr_branch"] == "chore/revert-red-app-finance-report-app"
    assert kw["paths_to_add"] == [
        "harness/repos.yaml",
        "finance_report/x/env.manifest.json",
    ]
    assert kw["commit_msg"].startswith(
        "fix(train): revert finance_report/app to v0.3.3"
    )
    body = kw["pr_body"]
    assert "does not mark `v0.3.5` green" in body
    assert "x gate is red" in body and "https://r/1" in body
    assert "one red record is not enough" in body and "`v1.0.5`, `v1.0.4`" in body
    assert "only when a newer App release tag exists" in body
    assert "needs the owner or a newer App release tag" in body
    assert "breaks two Apps at once is not reverted automatically" in body


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    result = rra.apply_plan(_plan(), root, create_pr=False)
    assert result["dry_run"] is True
    assert (root / "harness" / "repos.yaml").read_text(encoding="utf-8") == REPOS_YAML


def test_an_open_revert_pr_is_updated_not_duplicated(tmp_path: Path) -> None:
    """``_open_or_update_pr`` finds the PR by its head branch: a second run creates none."""
    root = _checkout(tmp_path)
    (root / "harness" / "repos.yaml").write_text(
        REPOS_YAML.replace("v0.3.5", "v0.3.3"), encoding="utf-8"
    )
    calls: list[list[str]] = []

    def runner(argv, **kw):
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, '[{"number": 7, "url": "https://pr/7"}]', ""
            )
        return _runner_without_github(argv, **kw)

    out = rra._open_or_update_pr(
        root,
        pr_branch=_plan().branch,
        commit_msg="t",
        pr_body="b",
        paths_to_add=["harness/repos.yaml"],
        runner=runner,
    )
    assert out["pr_created"] is False and out["pr_number"] == 7
    assert not any(c[:3] == ["gh", "pr", "create"] for c in calls)


def test_a_closed_revert_pr_for_the_same_red_release_is_not_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _checkout(tmp_path)
    closed = '[{"number": 9, "url": "https://pr/9", "title": "fix(train): revert finance_report/app to v0.3.3 (v0.3.5 is red at Staging in v1.0.5)"}]'
    seen: list[list[str]] = []

    def runner(argv, **kw):
        seen.append(list(argv))
        if argv[:3] == ["gh", "pr", "list"] and "closed" in argv:
            return subprocess.CompletedProcess(argv, 0, closed, "")
        return _runner_without_github(argv, **kw)

    def no_open(*_a, **_k):
        raise AssertionError("no PR may be opened")

    result = rra.apply_plan(
        _plan(), root, create_pr=True, runner=runner, open_pr=no_open
    )
    assert "was closed" in str(result["held"])
    assert (root / "harness" / "repos.yaml").read_text(encoding="utf-8") == REPOS_YAML
    # A closed PR of an older red release does not hold a new one.
    other = closed.replace("v0.3.5 is red", "v0.3.4 is red")

    def runner2(argv, **kw):
        if argv[:3] == ["gh", "pr", "list"] and "closed" in argv:
            return subprocess.CompletedProcess(argv, 0, other, "")
        return _runner_without_github(argv, **kw)

    monkeypatch.setattr(rra, "write_manifest_copies", lambda *_a, **_k: [])
    result = rra.apply_plan(
        _plan(),
        root,
        create_pr=True,
        runner=runner2,
        open_pr=lambda *_a, **_k: {"pr_created": True},
    )
    assert result["pr_created"] is True


def test_a_failed_plan_does_not_contaminate_the_next_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _checkout(tmp_path)
    repos = root / "harness" / "repos.yaml"
    diffs: list[str] = []

    def fake_copies(refs, *, root, fetcher=None):
        if FR in refs:
            (root / "stray.json").write_text("{}", encoding="utf-8")
            raise ValueError("manifest fetch failed")
        return []

    def fake_open(root, **kw):
        diffs.append(_git(root, "diff", "HEAD", "--", "harness/repos.yaml"))
        return {"pr_created": True}

    monkeypatch.setattr(rra, "write_manifest_copies", fake_copies)
    applied, failed = rra.apply_all(
        [_plan(FR, "v0.3.5", "v0.3.3"), _plan(TA, "v0.2.5", "v0.2.3")],
        root,
        create_pr=True,
        runner=_runner_without_github,
        open_pr=fake_open,
    )
    assert failed is True
    assert len(diffs) == 1
    assert "+    release_tag: v0.2.3" in diffs[0] and "v0.3.3" not in diffs[0]
    assert "stray.json" not in _git(root, "status", "--porcelain")
    assert repos.read_text(encoding="utf-8") == REPOS_YAML
    assert [a["service"] for a in applied] == [TA]


def test_the_hold_on_a_reverted_release_outlives_the_commit_window(
    tmp_path: Path,
) -> None:
    from common.deploy import pin_sync_bot

    def history(subject: str) -> Path:
        root = tmp_path / subject[:3]
        root.mkdir()
        (root / "harness").mkdir()
        repos = root / "harness" / "repos.yaml"
        _git(root, "init", "-q")
        repos.write_text(REPOS_YAML, encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "chore(train): advance app release tags (v0.3.5)")
        repos.write_text(REPOS_YAML.replace("v0.3.5", "v0.3.3"), encoding="utf-8")
        _git(root, "commit", "-qam", subject)
        for n in range(25):
            repos.write_text(
                REPOS_YAML.replace("v0.3.5", "v0.3.3") + f"# {n}\n", encoding="utf-8"
            )
            _git(root, "commit", "-qam", f"chore: touch {n}")
        return root

    current = {FR: "v0.3.3", TA: "v0.2.5"}
    marked = history("fix(train): revert finance_report/app to v0.3.3 (v0.3.5 is red)")
    assert pin_sync_bot._reverted_app_tags(marked, current) == {FR: {"v0.3.5"}}
    plain = history("chore: pin moved back by hand")
    assert pin_sync_bot._reverted_app_tags(plain, current) == {}


def test_a_stale_red_record_after_the_owner_pinned_a_reverted_release_again(
    tmp_path: Path,
) -> None:
    root = tmp_path
    (root / "harness").mkdir()
    repos = root / "harness" / "repos.yaml"
    _git(root, "init", "-q")

    def commit(pin_fr: str, subject: str, extra: str = "") -> None:
        repos.write_text(REPOS_YAML.replace("v0.3.5", pin_fr) + extra, encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", subject)

    commit("v0.3.5", "chore(train): advance app release tags")
    _git(root, "tag", "v1.0.4")  # the red record is of this tag
    commit("v0.3.3", "fix(train): revert finance_report/app to v0.3.3 (v0.3.5 is red)")
    commit("v0.3.5", "chore: the owner pins v0.3.5 again")
    commit("v0.3.5", "chore: touch", "# x\n")
    _git(root, "tag", "v1.0.6")  # a tag cut after the re-pin
    guard = rra.repin_guard(root)
    assert "again" in guard(FR, "v0.3.5", "v1.0.4")
    assert guard(FR, "v0.3.5", "v1.0.6") == ""  # a record after the re-pin counts
    assert guard(FR, "v0.3.3", "v1.0.4") == ""  # that release was never reverted
    assert guard(TA, "v0.2.5", "v1.0.4") == ""
    # In the plan: the stale red records give no plan.
    posts = red_twice(fr=gate(FR, "v0.3.5", ok=False))
    plans, held = plan(
        posts, repinned=lambda s, r, t: "v0.3.5 was reverted and pinned again"
    )
    assert plans == [] and "pinned again" in held[0].reason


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
    assert step["env"]["SYNC_PR_TOKEN"] == "${{ steps.bot.outputs.token }}"
    assert 'GITHUB_TOKEN="$SYNC_PR_TOKEN" GH_TOKEN="$SYNC_PR_TOKEN"' in step["run"]
    assert "python -m tools.revert_red_app" in step["run"]


def _tagged_checkout(root: Path, *, marker: bool) -> Path:
    (root / "harness").mkdir()
    repos = root / "harness" / "repos.yaml"
    _git(root, "init", "-q")
    for tag, release in (
        ("v1.0.1", "v0.3.1"),
        ("v1.0.2", "v0.3.2"),
        ("v1.0.3", "v0.3.3"),
        ("v1.0.4", "v0.3.3"),
    ):
        repos.write_text(REPOS_YAML.replace("v0.3.5", release), encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", tag, "--allow-empty")
        _git(root, "tag", tag)
    if marker:
        _git(root, "tag", "production/v1.0.1", "v1.0.1")
    return root


def test_main_plans_from_the_tags_of_a_git_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dry run end to end: tags and ``harness/repos.yaml`` from git, records from the readers."""
    root = _tagged_checkout(tmp_path, marker=True)
    red = gate(FR, "v0.3.3", ok=False)
    posts = {
        "v1.0.4": post("v1.0.4", red, gate(TA, "v0.2.5")),
        "v1.0.3": post("v1.0.3", red, gate(TA, "v0.2.5")),
        "v1.0.2": post("v1.0.2", gate(FR, "v0.3.2"), gate(TA, "v0.2.5")),
    }
    code = rra.main(
        ["--repo-root", str(root)],
        read_post=posts.get,
        read_operation=lambda _t: None,
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "finance_report/app: v0.3.3 -> v0.3.2" in out
    assert '"dry_run": true' in out
    repos = (root / "harness" / "repos.yaml").read_text(encoding="utf-8")
    assert repos.count("v0.3.3") == 1


def test_main_fails_closed_when_the_production_marker_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tagged_checkout(tmp_path, marker=False)
    red = gate(FR, "v0.3.3", ok=False)
    posts = {
        "v1.0.4": post("v1.0.4", red, gate(TA, "v0.2.5")),
        "v1.0.3": post("v1.0.3", red, gate(TA, "v0.2.5")),
        "v1.0.2": post("v1.0.2", gate(FR, "v0.3.2"), gate(TA, "v0.2.5")),
    }
    code = rra.main(
        ["--repo-root", str(root), "--create-pr"],
        read_post=posts.get,
        read_operation=lambda _t: None,
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "production marker" in out and "no revert planned" in out
    assert '"plans": []' in out or "->" not in out


def _pins_with(**by_tag: str) -> dict[str, dict[str, str]]:
    return {
        t: {**p, **({FR: by_tag[t]} if t in by_tag else {})} for t, p in PINS.items()
    }


def test_a_pin_that_is_not_a_release_tag_is_held_not_a_crash() -> None:
    pins = _pins_with(**{"v1.0.5": "v0.3.5-rc1", "v1.0.4": "v0.3.5-rc1"})
    posts = {t: post(t, *(gate(s, r) for s, r in pins[t].items())) for t in pins}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            gate(FR, "v0.3.5-rc1", ok=False),
            gate(TA, "v0.2.5"),
            gate(CANARY, "v4.16.5"),
        )
    plans, held = plan(posts, pins=pins)
    assert plans == []
    assert [(h.service, "not a release tag" in h.reason) for h in held] == [(FR, True)]


def test_an_older_green_pin_that_is_not_a_release_tag_is_skipped() -> None:
    pins = _pins_with(**{"v1.0.3": "v0.3.3-rc1"})
    posts = {t: post(t, *(gate(s, r) for s, r in pins[t].items())) for t in pins}
    for tag in ("v1.0.5", "v1.0.4"):
        posts[tag] = post(
            tag,
            gate(FR, "v0.3.5", ok=False),
            gate(TA, "v0.2.5"),
            gate(CANARY, "v4.16.5"),
        )
    plans, held = plan(posts, pins=pins)
    assert [(p.service, p.green_release) for p in plans] == [(FR, "v0.3.2")]
