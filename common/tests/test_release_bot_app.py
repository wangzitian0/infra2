"""The release bot is a GitHub App: how the workflows get and use its installation tokens."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
TRAIN = "reconcile-iac-inputs.yml"
SELFCHECK = "release-bot-selfcheck.yml"
MINT = "actions/create-github-app-token@"
CHECK = "Require the release bot App configuration"
CLIENT_ID = "${{ vars.INFRA2_RELEASE_BOT_CLIENT_ID || 'Iv23lipvDVD1TF5ZypmE' }}"
# The App holds far more than the workflows use (administration among it), so a mint that
# names no permission would get all of it. These two sets are all that any mint asks for.
SYNC = {
    "permission-contents": "write",
    "permission-pull-requests": "write",
    "permission-actions": "read",
    "permission-checks": "read",
    "permission-statuses": "read",
    "permission-issues": "read",
}
PUSH = {"permission-contents": "write"}
MARKER = {**PUSH, "permission-workflows": "write"}


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _mints() -> dict[tuple[str, str, str], tuple[list[dict], int]]:
    found = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job_name, job in _load(path.name)["jobs"].items():
            steps = job.get("steps") or []
            for index, step in enumerate(steps):
                if str(step.get("uses") or "").startswith(MINT):
                    found[(path.name, job_name, step["id"])] = (steps, index)
    return found


def test_each_mint_asks_only_for_what_its_step_needs() -> None:
    asked = {}
    for key, (steps, index) in _mints().items():
        step = steps[index]
        assert step["uses"] == MINT + "v3", key
        inputs = dict(step["with"])
        # The client id of an App is public: the owner sets one secret and no variable.
        assert inputs.pop("client-id") == CLIENT_ID
        assert (
            inputs.pop("private-key") == "${{ secrets.INFRA2_RELEASE_BOT_PRIVATE_KEY }}"
        )
        # Exactly the permissions: no `owner` or `repositories`, so this repository only.
        asked[key] = inputs
    assert asked == {
        ("delivery-ledger.yml", "harvest", "bot"): PUSH,
        (TRAIN, "sync-inputs", "bot"): SYNC,
        (TRAIN, "operation", "bot-push-check"): PUSH,
        (TRAIN, "operation", "bot-marker"): MARKER,
        (SELFCHECK, "selfcheck", "bot"): SYNC,
        (SELFCHECK, "selfcheck", "marker"): MARKER,
    }


def test_a_token_is_used_by_the_step_right_after_its_mint() -> None:
    """A token lives 60 minutes and `operation` may run 120, so it is minted where it is used."""
    for key, (steps, index) in _mints().items():
        mint, user = steps[index], steps[index + 1]
        assert f"steps.{mint['id']}.outputs.token" in yaml.safe_dump(user), key
        if key[1] == "operation":
            # The same condition: `!cancelled()` must keep the mint when the user runs.
            assert mint["if"] == user["if"], key
        assert CHECK in [s.get("name") for s in steps[:index]], key


def test_no_workflow_or_code_reads_the_retired_token() -> None:
    files = [
        *(ROOT / ".github").rglob("*.yml"),
        *(p for p in (ROOT / "common").rglob("*.py") if "tests" not in p.parts),
    ]
    retired = re.compile(r"INFRA2_RELEASE_BOT_TOKEN\b")
    assert [str(p) for p in files if retired.search(p.read_text("utf-8"))] == []


@pytest.mark.parametrize(("key", "code"), [("false", 1), ("true", 0)])
def test_a_missing_private_key_fails_and_is_named(key, code) -> None:
    checks = [
        step
        for steps, _ in _mints().values()
        for step in steps
        if step.get("name") == CHECK
    ]
    assert {(step["run"], step["env"]["PRIVATE_KEY_SET"]) for step in checks} == {
        (
            checks[0]["run"],
            "${{ secrets.INFRA2_RELEASE_BOT_PRIVATE_KEY != '' }}",
        )
    }
    done = subprocess.run(
        ["bash", "-e", "-c", checks[0]["run"]],
        env={"PATH": os.environ["PATH"], "PRIVATE_KEY_SET": key},
        capture_output=True,
        text=True,
    )
    assert done.returncode == code
    assert ("secret INFRA2_RELEASE_BOT_PRIVATE_KEY" in done.stdout) == bool(code)


def _fake_tools(bin_dir: Path, fail: str) -> None:
    """`gh` and `git` stand-ins. A `gh` call fails when `<token> <words>` contains `fail`."""
    environment = {
        "can_admins_bypass": False,
        "protection_rules": [
            {"type": "required_reviewers", "reviewers": [{"type": "User"}]}
        ],
        "deployment_branch_policy": {"custom_branch_policies": True},
    }
    policies = {
        "total_count": 2,
        "branch_policies": [
            {"name": "main", "type": "branch"},
            {"name": "v*", "type": "tag"},
        ],
    }
    gh = f"""#!{sys.executable}
import os, sys
line = os.environ.get("GH_TOKEN", "") + " " + " ".join(sys.argv[1:])
open({str(bin_dir / "calls")!r}, "a").write(line + "\\n")
if {fail!r} and {fail!r} in line:
    sys.exit(1)
if "deployment-branch-policies" in line:
    print({json.dumps(policies)!r})
elif line.endswith("environments/production"):
    print({json.dumps(environment)!r})
else:
    print(1)
"""
    git = """#!/bin/sh
case "$1" in
  log | rev-parse) echo 0123456789012345678901234567890123456789 ;;
  diff) exit 1 ;;
esac
"""
    for tool, text in (("gh", gh), ("git", git)):
        path = bin_dir / tool
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)


def _selfcheck(tmp_path: Path, *, fail: str = "", token: str = "sync"):
    steps = _load(SELFCHECK)["jobs"]["selfcheck"]["steps"]
    _fake_tools(tmp_path, fail)
    # A wrapper, not a symlink: a symlink to a venv interpreter loses the venv.
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    summary = tmp_path / "summary"
    done = subprocess.run(
        ["bash", "-e", "-c", steps[-1]["run"]],
        cwd=ROOT,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GH_TOKEN": token,
            "MARKER_TOKEN": "marker",
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_REPOSITORY": "wangzitian0/infra2",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "7",
            "GITHUB_RUN_ATTEMPT": "1",
        },
        capture_output=True,
        text=True,
    )
    rows = dict(
        line.strip("| ").split(" | ")
        for line in summary.read_text("utf-8").splitlines()[2:]
    )
    calls = tmp_path / "calls"
    return done, rows, calls.read_text("utf-8") if calls.exists() else ""


NARROW = "the same without the workflows permission"


def test_the_selfcheck_passes_every_capability_and_deletes_its_tags(tmp_path) -> None:
    done, rows, calls = _selfcheck(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert rows.pop(NARROW) == "accepted: not needed"
    assert len(rows) == 11 and set(rows.values()) == {"PASS"}, rows
    refs = "repos/wangzitian0/infra2/git/refs"
    for creator, suffix in (("marker", "marker"), ("sync", "no-workflows")):
        tag = f"tags/bot-selfcheck/7-1-{suffix}"
        assert f"{creator} api --method POST {refs} -f ref=refs/{tag}" in calls
        assert f"marker api --method DELETE {refs}/{tag}" in calls


def test_the_selfcheck_reports_that_the_marker_needs_workflows(tmp_path) -> None:
    done, rows, _ = _selfcheck(tmp_path, fail="sync api --method POST")
    assert done.returncode == 0, done.stdout + done.stderr
    assert rows.pop(NARROW) == "refused: see the log"
    assert set(rows.values()) == {"PASS"}, rows


@pytest.mark.parametrize(
    ("fail", "row"),
    [
        ("marker api --method POST", "create and delete a tag"),
        ("-marker", "create and delete a tag"),
        ("-no-workflows -f", None),
        ("environments/production", "read the production environment"),
        ("pr list", "list pull requests"),
        ("actions/runs", "read workflow runs"),
    ],
)
def test_the_selfcheck_reports_a_refused_capability(tmp_path, fail, row) -> None:
    done, rows, _ = _selfcheck(tmp_path, fail=fail)
    failed = [name for name, result in rows.items() if result == "FAIL"]
    assert done.returncode == (1 if row else 0)
    assert failed == [name for name in rows if row and name.startswith(row)]
    assert len(rows) == 12


def test_the_selfcheck_reports_a_tag_that_it_could_not_delete(tmp_path) -> None:
    done, rows, _ = _selfcheck(tmp_path, fail="git/refs/tags/bot-selfcheck/7-1-no-")
    assert done.returncode == 1 and rows[NARROW] == "FAIL"
    assert "delete it by hand" in done.stdout


def test_the_selfcheck_without_a_token_fails_and_calls_nothing(tmp_path) -> None:
    done, rows, calls = _selfcheck(tmp_path, token="")
    assert done.returncode == 1
    assert rows == {"mint the sync token": "FAIL", "mint the marker token": "PASS"}
    assert calls == ""


def test_the_selfcheck_is_manual_runs_main_and_starts_no_release() -> None:
    workflow = _load(SELFCHECK)
    assert list(workflow["on"]) == ["workflow_dispatch"]
    job = workflow["jobs"]["selfcheck"]
    assert job["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert "environment" not in job
    release_tags = _load(TRAIN)["on"]["push"]["tags"]
    assert release_tags == ["v*.*.*"]
    assert not fnmatch.fnmatch("bot-selfcheck/7-1-marker", release_tags[0])
