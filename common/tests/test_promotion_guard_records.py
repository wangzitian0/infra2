"""#1646: the production promotion guard reads stage records, in the `pre` job.

A production promotion needs the post record of the staging soak of the same tag (a tag-push
run, the tag on main), the post record of the main CI run of the tag commit, and a green
`staging_gate` of every App release since the last production marker. A missing, failed,
expired, other-tag, dispatch-triggered, off-main or wrong-head record makes `pre` refuse
with the failing check id, before the owner is asked. Each case drives the real `main` with
the fake GitHub of test_stage_records.py.
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
from pathlib import Path

import pytest

from common.deploy import promotion_guard as guard
from common.deploy.canary_lines import canary_lines
from common.deploy.contract import service_spec
import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy import stage_record as writer
from common.deploy import stage_record_reader as stage_records
from common.tests.test_canary_lines import canary_release_tags, two_line_repo
from common.tests.test_stage_records import FakeGitHub, _record

ROOT = Path(__file__).resolve().parents[2]
CI = ".github/workflows/infra-ci.yml"
TAG = "v3.1.23"
#: The Canary tags that the tests below name. The `repo` fixture copies the App table,
#: so each other Canary row gets a tag from `canary_release_tags`.
CANARY_PINS = {"todo_v4_16/app": "v4.16.13", "todo_v4_17/app": "v4.17.1"}
#: The image digest that a Staging operation recorded and production resolves (#2519).
DIGEST = "sha256:" + "d" * 64


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    """A repository whose tag v3.1.23 is the commit that the fake GitHub calls the tag commit."""
    root = tmp_path / "repo"
    (root / "docs" / "ssot").mkdir(parents=True)
    (root / "harness").mkdir()
    (root / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        (ROOT / "docs/ssot/deploy-dependencies.yaml").read_text(encoding="utf-8")
    )
    (root / "harness" / "apps.yaml").write_text(
        (ROOT / "harness" / "apps.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (root / "harness" / "repos.yaml").write_text(
        "schema_version: 1\nrepositories:\n"
        "  - id: finance-report\n    role: external-application\n    release_tag: v0.2.61\n"
        "  - id: sdk-repo\n    role: cross-repository-contract\n    release_identity: sdk-semver\n"
        "    app_releases:\n"
        + "".join(
            f"      {service}:\n        release_tag: {tag}\n"
            for service, tag in canary_release_tags(CANARY_PINS).items()
        ),
        encoding="utf-8",
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "release")
    _git(root, "tag", TAG)
    return root


@pytest.fixture
def world(repo, monkeypatch, tmp_path):
    """The fake GitHub, wired into the guard, and no deploy call allowed."""
    gh = FakeGitHub()
    gh.commit = _git(repo, "rev-parse", f"{TAG}^{{commit}}")
    monkeypatch.setattr(
        guard,
        "read_record",
        lambda *a, **k: stage_records.read_record(*a, opener=gh, **k),
    )
    monkeypatch.setattr(guard, "check_prod_canary_health", lambda **_k: None)
    monkeypatch.setattr(guard, "check_staging_nightly_verdicts", lambda *_a, **_k: [])
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    # the App pins have their own tests; this file tests the upstream record check
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_matches_train", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_k: "v3.1.22"
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda *_a, **_k: pytest.fail("pre must not deploy"),
    )
    gh.repo = repo
    gh.records = tmp_path / "records"
    return gh


def _green(
    world: FakeGitHub, *, staging: dict | None = None, ci: dict | None = None
) -> None:
    """The two upstream records of a green promotion of v3.1.23."""
    st = _record(subject=f"tag:{TAG}", run=1)
    st["checks"] = [
        *st["checks"],
        *(
            {
                "name": line.check("staging_gate"),
                "ok": True,
                "detail": f"[v{line.version}] todo gate ok",
                "seconds": 1.0,
            }
            for line in canary_lines(world.repo)
        ),
    ]
    world.add(st, run=1, **(staging or {}))
    ci_record = _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2)
    world.add(ci_record, run=2, path=CI, event="push", **(ci or {}))


def _staging_digests(
    gh: FakeGitHub, repo: Path, monkeypatch, tag: str = TAG, *, run: int = 1
) -> None:
    """A green Staging operation record of ``tag`` with the image digest of each App of the
    `repo` fixture; the production candidate of each resolves to the same digest (#2519)."""
    op = _record(subject=f"tag:{tag}", phase="operation", run=run)
    op["checks"] = [
        {"name": f"digest:{svc}:{image}", "ok": True, "detail": DIGEST, "seconds": 0.0}
        for svc in (
            "finance_report/app",
            *(line.service for line in canary_lines(repo)),
        )
        for image in service_spec(svc).image_repositories
    ]
    gh.add(op, run=run)
    monkeypatch.setattr(
        "common.deploy.preflight.resolve_image_component_digest",
        lambda *_a, **_k: DIGEST,
    )


def _pre(world: FakeGitHub, *extra: str) -> int:
    return reconcile.main(
        [
            "--repo-root", str(world.repo), "--phase", "pre",
            "--before", "v3.1.22", "--after", TAG, "--promote-prod",
            "--changed-file", "platform/12.alerting/compose.yaml", *extra,
        ]
    )  # fmt: skip


def _pre_record(world: FakeGitHub) -> dict:
    return json.loads(next(world.records.glob("*-pre-*")).read_text())


def test_a_green_staging_post_and_a_green_main_ci_pass_pre(world, monkeypatch) -> None:
    _green(world)
    _staging_digests(world, world.repo, monkeypatch)
    assert _pre(world) == 0
    checks = {c["name"]: c["ok"] for c in _pre_record(world)["checks"]}
    assert checks["upstream_post"] is True


@pytest.mark.parametrize(
    ("staging", "needle"),
    [
        (None, "no artifact of that name"),  # missing: set below
        ({"expired": True}, "the artifact is expired"),
        ({"event": "workflow_dispatch", "head_branch": "main"}, "not 'push'"),
        ({"head_sha": "e" * 40}, "did not build the commit"),
    ],
    ids=["missing", "expired", "dispatch-triggered", "wrong-head-sha"],
)
def test_pre_refuses_a_staging_post_record_that_does_not_count(
    world, capsys, staging, needle
) -> None:
    if staging is None:  # no staging record at all; the CI record is green
        ci_record = _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2)
        world.add(ci_record, run=2, path=CI, event="push")
    else:
        _green(world, staging=staging)
    with pytest.raises(SystemExit) as refused:
        _pre(world)
    assert "upstream_post refused: staging soak" in str(refused.value)
    assert needle in capsys.readouterr().out
    pre = _pre_record(world)
    assert pre["verdict"] == "fail"
    assert [c["name"] for c in pre["checks"] if not c["ok"]] == ["upstream_post"]


def test_pre_refuses_a_failed_staging_post_and_names_the_failing_check_id(
    world, capsys
) -> None:
    red = _record(subject=f"tag:{TAG}", run=1)
    red["checks"] = [
        {
            "name": "todo_v4_16/app:staging_gate",
            "ok": True,
            "detail": "",
            "seconds": 1.0,
        },
        {
            "name": "truealpha/app:staging_gate",
            "ok": False,
            "detail": "x",
            "seconds": 1.0,
        },
    ]
    red["verdict"] = "fail"
    world.add(red, run=1)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    with pytest.raises(SystemExit) as refused:
        _pre(world)
    assert "failed check truealpha/app:staging_gate" in str(refused.value)
    assert "todo_v4_16/app" not in str(refused.value)


def test_pre_refuses_the_staging_post_record_of_another_tag(world) -> None:
    world.add(_record(subject="tag:v9.9.9", run=1), run=1)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    with pytest.raises(SystemExit) as refused:
        _pre(world)
    assert "upstream_post refused: staging soak" in str(refused.value)


def test_pre_refuses_a_tag_outside_main(world, capsys) -> None:
    """A `v*` tag on a commit outside main runs that commit's own workflow, so its green
    record means nothing: the compare call must say `behind` or `identical`."""
    _green(world)
    world.compare_status = "diverged"
    with pytest.raises(SystemExit):
        _pre(world)
    assert "is not on main (compare status 'diverged')" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_pre_accepts_a_tag_that_is_behind_or_identical_to_main(
    world, monkeypatch, status
) -> None:
    _green(world)
    _staging_digests(world, world.repo, monkeypatch)
    world.compare_status = status
    assert _pre(world) == 0
    assert world.compare_urls and all(
        "/compare/main..." in url for url in world.compare_urls
    )


def test_pre_refuses_a_failed_or_missing_main_ci_record(world, capsys) -> None:
    world.add(_record(subject=f"tag:{TAG}", run=1), run=1)
    with pytest.raises(SystemExit) as missing:
        _pre(world)
    assert "main CI" in str(missing.value)
    red = _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2)
    red["checks"] = [{"name": "unit", "ok": False, "detail": "", "seconds": 1.0}]
    world.add(red, run=2, path=CI, event="push")
    with pytest.raises(SystemExit):
        _pre(world)
    assert "failed check unit" in capsys.readouterr().out


def test_pre_does_not_pass_when_github_cannot_be_read(world, capsys) -> None:
    _green(world)
    world.fail_on = "/actions/artifacts"
    with pytest.raises(SystemExit) as refused:
        _pre(world)
    assert "cannot read" in str(refused.value)
    assert _pre_record(world)["verdict"] == "fail"


def test_pre_without_a_github_token_refuses(world, monkeypatch) -> None:
    _green(world)
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(SystemExit, match="GITHUB_REPOSITORY and GITHUB_TOKEN"):
        _pre(world)


def test_the_guard_runs_for_a_promotion_that_deploys_nothing(world) -> None:
    """A promotion whose change set has no deploy command still needs the green records."""
    with pytest.raises(SystemExit):
        reconcile.main(
            [
                "--repo-root",
                str(world.repo),
                "--phase",
                "pre",
                "--before",
                "v3.1.22",
                "--after",
                TAG,
                "--promote-prod",
                "--changed-file",
                "docs/README.md",
            ]  # fmt: skip
        )


def test_a_staging_pre_and_a_dry_run_read_no_record(world, monkeypatch) -> None:
    monkeypatch.setattr(
        guard,
        "read_record",
        lambda *_a, **_k: pytest.fail("only a production promotion reads records"),
    )
    assert (
        reconcile.main(
            [
                "--repo-root",
                str(world.repo),
                "--phase",
                "pre",
                "--env",
                "staging",
                "--after",
                TAG,
                "--changed-file",
                "platform/12.alerting/compose.yaml",
            ]  # fmt: skip
        )
        == 0
    )
    assert _pre(world, "--dry-run") == 0


# -- the App releases since the last production marker (#1563) ---------------------------


def _app_post(tag: str, version: str, *, ok: bool = True, run: int = 1) -> dict:
    record = _record(subject=f"tag:{tag}", run=run)
    record["checks"] = [
        {
            "name": "finance_report/app:staging_gate",
            "ok": ok,
            "detail": f"[{version}] journey",
            "seconds": 1.0,
        },
        # A green gate of each Canary line of the `repo` fixture.
        *(
            {
                "name": f"{service}:staging_gate#{canary.removeprefix('v')}",
                "ok": True,
                "detail": f"[{canary}] canary ok",
                "seconds": 1.0,
            }
            for service, canary in canary_release_tags(CANARY_PINS).items()
        ),
    ]
    return record


@pytest.mark.usefixtures("finance_report_attached")
def test_pre_requires_a_green_staging_gate_of_each_app_release_since_the_marker(
    world, monkeypatch
) -> None:
    """The release v3.1.22 -> v3.1.23 carries finance_report v0.2.61. Its `staging_gate` must
    be green, at that version, in a post record of a tag since the marker."""
    _green(world)
    _git(world.repo, "tag", "v3.1.22", "HEAD")
    argv = [
        "--repo-root", str(world.repo), "--phase", "pre", "--before", "v3.1.22",
        "--after", TAG, "--promote-prod", "--changed-file", "harness/repos.yaml",
    ]  # fmt: skip
    # the staging record of v3.1.23 has no staging_gate of finance_report
    with pytest.raises(SystemExit) as missing:
        reconcile.main(argv)
    assert "missing staging_gate for finance_report/app@v0.2.61" in str(missing.value)


def test_pre_passes_when_the_app_release_has_a_green_staging_gate(
    world, monkeypatch
) -> None:
    world.add(_app_post(TAG, "v0.2.61"), run=1)
    _staging_digests(world, world.repo, monkeypatch)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    _git(world.repo, "tag", "v3.1.22", "HEAD")
    assert (
        reconcile.main(
            [
                "--repo-root",
                str(world.repo),
                "--phase",
                "pre",
                "--before",
                "v3.1.22",
                "--after",
                TAG,
                "--promote-prod",
                "--changed-file",
                "harness/repos.yaml",
            ]  # fmt: skip
        )
        == 0
    )


def _pre_with_staging_post(world, monkeypatch, record: dict):
    """`require_upstream_post` for the release that carries finance_report v0.2.61, with
    ``record`` as the Staging ``post`` record of the tag."""
    world.add(record, run=1)
    _staging_digests(world, world.repo, monkeypatch)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    _git(world.repo, "tag", "v3.1.22", "HEAD")
    return reconcile.main(
        [
            "--repo-root",
            str(world.repo),
            "--phase",
            "pre",
            "--before",
            "v3.1.22",
            "--after",
            TAG,
            "--promote-prod",
            "--changed-file",
            "harness/repos.yaml",
        ]  # fmt: skip
    )


@pytest.mark.usefixtures("finance_report_attached")
def test_a_post_record_with_no_unit_is_not_the_proof_of_an_app_release(
    world, monkeypatch
) -> None:
    """#2519 G2: a train that applies nothing writes a green ``post`` record with one
    ``post_plan`` check and no unit. The required-unit check of the production `pre` does not
    take it for the ``staging_gate`` of a unit that the promotion carries."""
    empty = writer.write_stage_record(
        env=writer.STAGING_ENV,
        phase="post",
        subject=f"tag:{TAG}",
        ref=f"refs/tags/{TAG}",
        event="push",
        run_url="https://github.com/o/r/actions/runs/1",
        started_at="2026-11-01T00:00:00Z",
        checks=reconcile.post_checks(()),
        units=(),
        persist=False,
    ).to_dict()
    assert not empty.get("units")
    assert [c["name"] for c in empty["checks"]] == ["post_plan"]
    assert all(c["ok"] for c in empty["checks"])
    with pytest.raises(SystemExit, match="missing staging_gate for finance_report/app"):
        _pre_with_staging_post(world, monkeypatch, empty)


def test_an_app_unit_left_uncovered_by_a_red_prover_is_not_accepted(
    world, monkeypatch
) -> None:
    """#2519 R1: a unit whose prover is red gets the not-evaluated check ``<unit>:post`` and
    stays in ``uncovered``. The production `pre` reads the record as a whole: that check is
    not ok, so the promotion is refused; it also holds no ``staging_gate`` of the unit."""
    record = _app_post(TAG, "v0.2.61")
    record["checks"] = [
        c for c in record["checks"] if c["name"] != "finance_report/app:staging_gate"
    ]
    record["checks"].append(
        {
            "name": "finance_report/app:post",
            "ok": False,
            "skipped": True,
            "detail": "not evaluated: its prover is red",
            "seconds": 0.0,
        }
    )
    record["uncovered"] = ["finance_report/app"]
    with pytest.raises(SystemExit, match="staging soak"):
        _pre_with_staging_post(world, monkeypatch, record)


def test_a_not_evaluated_check_refuses_even_beside_a_green_gate_of_the_unit(
    world, monkeypatch
) -> None:
    """#2519 R1, the stronger case: the record holds a green ``staging_gate`` of the unit AND
    a skipped red ``<unit>:post`` check. The record as a whole is not green, so the soak
    reading refuses; a green gate does not buy the skipped check off."""
    record = _app_post(TAG, "v0.2.61")
    record["checks"].append(
        {
            "name": "finance_report/app:post",
            "ok": False,
            "skipped": True,
            "detail": "not evaluated: its prover is red",
            "seconds": 0.0,
        }
    )
    record["uncovered"] = ["finance_report/app"]
    with pytest.raises(SystemExit, match="staging soak"):
        _pre_with_staging_post(world, monkeypatch, record)


def test_pre_refuses_a_red_staging_gate_of_an_app_release_at_that_version(
    world,
) -> None:
    red = _app_post(TAG, "v0.2.61", ok=False)
    world.add(red, run=1)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    _git(world.repo, "tag", "v3.1.22", "HEAD")
    with pytest.raises(SystemExit) as refused:
        reconcile.main(
            [
                "--repo-root",
                str(world.repo),
                "--phase",
                "pre",
                "--before",
                "v3.1.22",
                "--after",
                TAG,
                "--promote-prod",
                "--changed-file",
                "harness/repos.yaml",
            ]  # fmt: skip
        )
    assert "failed check finance_report/app:staging_gate" in str(refused.value)


def _window_run(world: FakeGitHub, *, red: bool) -> list[str]:
    """v3.1.22 is the marker; v3.1.23 carries the App release; v3.1.24 is promoted."""
    for tag in ("v3.1.22", "v3.1.24"):
        _git(world.repo, "tag", tag, "HEAD")
    world.add(_record(subject="tag:v3.1.24", run=1), run=1)  # green, no App gate in it
    world.add(_app_post("v3.1.23", "v0.2.61", ok=not red, run=3), run=3)
    world.add(
        _record(env=writer.CI_ENV, subject=f"sha:{world.commit}", run=2),
        run=2,
        path=CI,
        event="push",
    )
    return [
        "--repo-root", str(world.repo), "--phase", "pre", "--before", "v3.1.22",
        "--after", "v3.1.24", "--promote-prod", "--changed-file", "harness/repos.yaml",
    ]  # fmt: skip


def test_the_window_since_the_marker_supplies_the_staging_gate_of_an_earlier_tag(
    world, monkeypatch
) -> None:
    """The App release of v3.1.23 was gated by the soak of v3.1.23; v3.1.24 is promoted."""
    argv = _window_run(world, red=False)
    _staging_digests(world, world.repo, monkeypatch, "v3.1.23", run=3)
    assert reconcile.main(argv) == 0


@pytest.mark.usefixtures("finance_report_attached")
def test_a_red_staging_gate_of_an_earlier_tag_leaves_the_release_without_evidence(
    world,
) -> None:
    """A red soak is not evidence (#1563): the App release since the marker is missing."""
    with pytest.raises(SystemExit) as refused:
        reconcile.main(_window_run(world, red=True))
    assert "missing staging_gate for finance_report/app@v0.2.61" in str(refused.value)


# -- the run listing is gone --------------------------------------------------------------


def test_guard_lists_no_runs() -> None:
    """AC4 (#1646): no code of the release train lists workflow runs. The guard reads stage
    records. `git grep -nE "actions/workflows/.*/runs|look_up_soak" -- tools common/deploy`
    prints nothing."""
    pattern = re.compile(r"actions/workflows/.*/runs|look_up_soak")
    files = [
        *sorted((ROOT / "tools").rglob("*.py")),
        *sorted((ROOT / "common" / "deploy").rglob("*.py")),
    ]
    assert len(files) > 20, "the scan reads nothing"
    hits = [
        f"{path.relative_to(ROOT)}:{n}"
        for path in files
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert hits == []


def test_the_guard_reads_only_the_artifact_and_run_endpoints() -> None:
    """The reader asks for artifacts, one run by id, one commit and one compare: no listing
    of the runs of a workflow (eventually consistent, #970)."""
    source = (ROOT / "common/deploy/stage_record_reader.py").read_text(encoding="utf-8")
    endpoints = set(re.findall(r'f"(/repos/\{repo\}/[a-z]+(?:/[a-z\{\}_]+)*)', source))
    assert endpoints == {
        "/repos/{repo}/actions/runs/{run_id}",
        "/repos/{repo}/commits/{ident}",
        "/repos/{repo}/actions/artifacts",
        "/repos/{repo}/compare/main",
    }, endpoints


def test_required_staging_gates_includes_canary_todo_on_platform_and_shared_changes(
    tmp_path,
) -> None:
    lines_repo = two_line_repo(tmp_path)
    for changed in (
        "platform/12.alerting/compose.yaml",
        "common/deploy/reconcile_iac_inputs.py",
        "common/security/secrets_render.py",
        "common/observability/canary_verify.py",
        "uv.lock",
    ):
        assert "todo_v4_16/app" in reconcile.build_plan([changed]).selected, changed
        plan = reconcile.build_plan([changed], after="v3.2.14", app_release_tags={})
        assert plan.canary_version_ref == "v3.2.14", changed
        # One gate of each Canary line of the staged release, not of the checkout (#2239).
        staged = dataclasses.replace(plan, canary_version_ref="v1.0.0")
        assert guard.required_staging_gates(staged, lines_repo) == {
            "todo_v4_16/app:staging_gate#4.16.4": "v4.16.4"
        }, changed
        head = dataclasses.replace(plan, canary_version_ref="HEAD")
        assert guard.required_staging_gates(head, lines_repo) == {
            "todo_v4_17/app:staging_gate#4.17.6": "v4.17.6",
            "todo_v4_16/app:staging_gate#4.16.4": "v4.16.4",
        }, changed
    with pytest.raises(ValueError, match="cannot read v9.9.9"):
        guard.required_staging_gates(
            dataclasses.replace(plan, canary_version_ref="v9.9.9"), lines_repo
        )


def test_check_prod_canary_health_and_uv_lock_sdk_verification(
    tmp_path, monkeypatch
) -> None:
    """Phase 3: live Prod /api/health failure and unverified/revoked uv.lock SDK refuse."""
    served = two_line_repo(tmp_path)
    # A repo with no Deployer reads `not_yet_in_production` from the registry, where the
    # real todo_v4_17 is staging-only. The line 4.17 of this fixture runs in production.
    deploy_py = served / "todo_v4_17" / "todo_v4_17" / "10.app" / "deploy.py"
    deploy_py.parent.mkdir(parents=True)
    deploy_py.write_text(
        "class AppDeployer(Deployer):\n    not_yet_in_production = False\n",
        encoding="utf-8",
    )
    _git(served, "add", ".")
    _git(served, "commit", "-q", "-m", "line 4.17 runs in production")
    probed: list[str] = []
    healthy = {"status": "healthy", "ok": True, "canary": {"ok": True}}
    ok_reply = (200, json.dumps(healthy))
    for ref, hosts in (
        ("v1.0.0", ["todo-v4-16.zitian.party"]),
        ("HEAD", ["todo-v4-17.zitian.party", "todo-v4-16.zitian.party"]),
    ):
        probed.clear()
        guard.check_prod_canary_health(
            served_ref=ref,
            repo_root=served,
            http_get=lambda url, _t: probed.append(url) or ok_reply,
        )
        # The production host of each line of the served release (#2239).
        assert probed == [f"https://{host}/api/health" for host in hosts], ref
    # The SDK health body of a todo after infra2-sdk#413 S5 has no `ok` or `canary`.
    sdk_healthy = {
        "status": "healthy",
        "checks": {"redis": {"ok": True, "detail": "", "duration_ms": 1.0}},
    }
    guard.check_prod_canary_health(
        served_ref="v1.0.0",
        repo_root=served,
        http_get=lambda _u, _t: (200, json.dumps(sdk_healthy)),
    )
    for bad in (
        (503, json.dumps({"ok": False, "canary": {"ok": False}})),
        (200, json.dumps({**healthy, "canary": {"ok": False}})),
        (200, json.dumps({**healthy, "ok": False})),
        (200, json.dumps({**healthy, "ok": None})),
        (200, json.dumps({**healthy, "canary": "ok"})),
        (200, json.dumps({**healthy, "canary": {}})),
        (200, json.dumps({"status": "healthy"})),
        (200, json.dumps({"status": "healthy", "checks": {}})),
        (200, json.dumps({**sdk_healthy, "checks": {"redis": {"ok": False}}})),
        (200, json.dumps({**sdk_healthy, "checks": {"redis": {"detail": ""}}})),
        (200, json.dumps({**sdk_healthy, "checks": {"redis": {"ok": None}}})),
        (200, json.dumps({**sdk_healthy, "checks": {"redis": "ok"}})),
        (200, json.dumps([sdk_healthy])),
        # HTTP 200 says only that the process answers: the body status is the verdict.
        (200, json.dumps({**healthy, "status": "degraded"})),
        (200, json.dumps({**sdk_healthy, "status": "degraded"})),
        (200, json.dumps({"ok": True, "canary": {"ok": True}})),
        (200, json.dumps({"checks": {}})),
        (200, "not-json"),
    ):
        with pytest.raises(SystemExit, match="live prod canary"):
            guard.check_prod_canary_health(
                served_ref="v1.0.0",
                repo_root=served,
                http_get=lambda _u, _t, reply=bad: reply,
            )

    repo = tmp_path / "uvrepo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "4.9.1"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "uv.lock")
    _git(repo, "commit", "-q", "-m", "lock 4.9.1")
    _git(repo, "tag", "v3.2.14")

    with pytest.raises(SystemExit, match=r"sdk 4\.9\.1: red line"):
        guard.assert_uv_lock_sdk_verified(
            "v3.2.14",
            repo,
            repo="o/r",
            token="tok",
            verdicts={"4.9.0": (True, "x"), "4.9.1": (False, "red line")},
        )
    with pytest.raises(SystemExit, match=r"sdk 4\.9\.1: no verdict"):
        guard.assert_uv_lock_sdk_verified(
            "v3.2.14", repo, repo="o/r", token="tok", verdicts={"4.9.0": (True, "x")}
        )
    guard.assert_uv_lock_sdk_verified(
        "v3.2.14", repo, repo="o/r", token="tok", verdicts={"4.9.1": (True, "x")}
    )

    # If uv.lock exists on disk in repo but is missing at `after`, fail closed.
    _git(repo, "rm", "-q", "uv.lock")
    _git(repo, "commit", "-q", "-m", "drop lock")
    _git(repo, "tag", "v3.2.15")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="cannot read v3.2.15:uv.lock"):
        guard.assert_uv_lock_sdk_verified(
            "v3.2.15", repo, repo="o/r", token="tok", verdicts={"4.9.1": (True, "x")}
        )


def test_require_upstream_post_checks_the_canary_of_the_release_that_production_serves(
    repo, monkeypatch
) -> None:
    """`before` is the release that production serves until the deploy; a promotion probe
    has no `before` and checks the candidate (#2239).

    ### Mutation evidence
    - `served_ref=after` fails this test.
    """
    seen: list[str] = []

    def _stop(*, served_ref: str, **_k):
        seen.append(served_ref)
        raise SystemExit("::error::stop after the health check")

    monkeypatch.setattr(guard, "check_prod_canary_health", _stop)
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "tok"}
    for before in ("v0.9.0", ""):
        with pytest.raises(SystemExit, match="stop after the health check"):
            guard.require_upstream_post(
                TAG,
                repo,
                before=before,
                required={"finance_report/app": "v0.2.61"},
                releases=lambda *_a, **_k: [],
                env=env,
            )
    assert seen == ["v0.9.0", TAG]


def test_require_upstream_post_checks_prod_canary_health_without_recovery_deadlock(
    repo, monkeypatch
) -> None:
    """App-only promotions fail closed on unhealthy prod Canary; Canary recovery itself is not deadlocked."""
    gh = FakeGitHub()
    commit = _git(repo, "rev-parse", f"{TAG}^{{commit}}")
    canary_gate = canary_lines(repo)[0].check("staging_gate")
    staging = _record(subject=f"tag:{TAG}", run=1)
    staging["checks"] = [
        {"name": canary_gate, "ok": True, "detail": f"[{TAG}] ok", "seconds": 1.0}
    ]
    gh.add(staging, run=1)
    ci = _record(env=writer.CI_ENV, subject=f"sha:{commit}", run=2)
    gh.add(ci, run=2, path=CI, event="push")
    monkeypatch.setattr(
        guard,
        "read_record",
        lambda *a, **k: stage_records.read_record(*a, opener=gh, **k),
    )

    def _down(*_a, **_k):
        raise SystemExit(
            "::error::upstream_post refused: live prod todo canary unhealthy"
        )

    monkeypatch.setattr(guard, "check_prod_canary_health", _down)
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "tok"}
    monkeypatch.setattr(guard, "check_staging_nightly_verdicts", lambda *_a, **_k: [])

    # App-only promotion (no canary gate in required) must refuse when prod canary is down.
    with pytest.raises(SystemExit, match="live prod todo canary unhealthy"):
        guard.require_upstream_post(
            TAG,
            repo,
            before="",
            required={"finance_report/app": "v0.2.61"},
            releases=lambda *_a, **_k: [],
            env=env,
        )

    # Canary recovery promotion (canary gate in required) bypasses live prod check in `pre`.
    _staging_digests(gh, repo, monkeypatch)
    guard.require_upstream_post(
        TAG,
        repo,
        before="v0.0.1",
        required={canary_gate: TAG},
        releases=lambda *_a, **_k: [TAG],
        env=env,
    )

    # Even when prod canary is healthy, missing `before` with non-empty `required` fails closed.
    monkeypatch.setattr(guard, "check_prod_canary_health", lambda **_k: None)
    with pytest.raises(SystemExit, match="no production marker \\(before\\)"):
        guard.require_upstream_post(
            TAG,
            repo,
            before="",
            required={"finance_report/app": "v0.2.61"},
            releases=lambda *_a, **_k: [],
            env=env,
        )


def test_check_prod_canary_health_reads_not_yet_in_production_from_served_ref(
    tmp_path,
) -> None:
    """When HEAD flips not_yet_in_production=False for first launch, served_ref=True skips prod probe."""
    repo = tmp_path / "repo"
    (repo / "harness").mkdir(parents=True)
    (repo / "harness" / "apps.yaml").write_text(
        "schema_version: 1\n"
        "apps:\n"
        "  - id: todo_v4_16\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.16\n",
        encoding="utf-8",
    )
    (repo / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    role: cross-repository-contract\n"
        "    app_releases:\n"
        "      todo_v4_16/app:\n"
        "        release_tag: v4.16.1\n",
        encoding="utf-8",
    )
    deploy_py = repo / "todo_v4_16" / "todo_v4_16" / "10.app" / "deploy.py"
    deploy_py.parent.mkdir(parents=True)
    deploy_py.write_text(
        "from common.deploy.deployer import Deployer\n"
        "class TodoV416Deployer(Deployer):\n"
        "    not_yet_in_production = True\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "served: staging only")
    _git(repo, "tag", "v4.10.4")

    # Simulate candidate release flipping not_yet_in_production = False on HEAD.
    deploy_py.write_text(
        "from common.deploy.deployer import Deployer\n"
        "class TodoV416Deployer(Deployer):\n"
        "    not_yet_in_production = False\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "candidate: graduate to prod")
    _git(repo, "tag", "v4.10.5")

    probed_urls: list[str] = []

    def fake_get(url: str, _timeout: float) -> tuple[int, str]:
        probed_urls.append(url)
        return 404, "{}"

    guard.check_prod_canary_health(
        served_ref="v4.10.4", repo_root=repo, http_get=fake_get
    )
    assert probed_urls == []

    with pytest.raises(SystemExit, match="HTTP 404"):
        guard.check_prod_canary_health(
            served_ref="v4.10.5", repo_root=repo, http_get=fake_get
        )
    assert probed_urls == ["https://todo-v4-16.zitian.party/api/health"]


def test_check_staging_nightly_verdicts_passes_when_critical_checks_ok() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=4)).isoformat()
    payload = json.dumps(
        {
            "ok": True,
            "governed_pointers": [
                {
                    "universe_id": "topt",
                    "freshness": "fresh",
                    "availability": "available",
                }
            ],
            "nightly_verdicts": [
                {"check": "output_invariants", "ok": True, "ran_at": fresh},
                {"check": "report_surface_proof", "ok": True, "ran_at": fresh},
                {"check": "macro_freshness", "ok": True, "ran_at": fresh},
                {"check": "market_data_freshness", "ok": True, "ran_at": fresh},
                {"check": "model_key_health", "ok": True, "ran_at": fresh},
                {"check": "research_cards", "ok": True, "ran_at": fresh},
                {"check": "nightly_backtest", "ok": True, "ran_at": fresh},
                {"check": "topt_baseline", "ok": True, "ran_at": fresh},
                {"check": "question_coverage@topt", "ok": True, "ran_at": fresh},
                {
                    "check": "datahub_confidence_report@topt",
                    "ok": True,
                    "ran_at": fresh,
                },
                {"check": "job_run_health", "ok": False, "ran_at": fresh},
                {
                    "check": "theme_purity@topt",
                    "kind": "fact",
                    "ok": False,
                    "ran_at": fresh,
                },
            ],
        }
    )
    probed: list[str] = []

    def fake_get(url: str, _timeout: float) -> tuple[int, str]:
        probed.append(url)
        return 200, payload

    assert (
        guard.check_staging_nightly_verdicts(
            {"truealpha/app": "v0.1.0"}, http_get=fake_get, now=now
        )
        == []
    )
    assert probed == ["https://truealpha-staging.truealpha.club/api/health"]


def test_check_staging_nightly_verdicts_skips_unrelated_services() -> None:
    probed: list[str] = []

    def fake_get(url: str, _timeout: float) -> tuple[int, str]:
        probed.append(url)
        return 500, "{}"

    assert (
        guard.check_staging_nightly_verdicts(
            {"finance_report/app": "v0.3.35"}, http_get=fake_get
        )
        == []
    )
    assert probed == []


def test_check_staging_nightly_verdicts_refuses_failing_missing_or_http_error() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=4)).isoformat()
    stale = (now - timedelta(hours=48)).isoformat()
    bad_payload = json.dumps(
        {
            "governed_pointers": [
                {
                    "universe_id": "topt",
                    "freshness": "fresh",
                    "availability": "available",
                }
            ],
            "nightly_verdicts": [
                {"check": "output_invariants", "ok": False, "ran_at": fresh},
                {"check": "report_surface_proof", "ok": True, "ran_at": fresh},
                {"check": "macro_freshness", "ok": True, "ran_at": stale},
                {"check": "research_cards", "ok": False, "ran_at": fresh},
            ],
        }
    )
    refusals = guard.check_staging_nightly_verdicts(
        {"truealpha/app:staging_gate": "v0.1.0"},
        http_get=lambda _u, _t: (200, bad_payload),
        now=now,
    )
    assert len(refusals) == 1
    assert "output_invariants=fail" in refusals[0]
    assert "macro_freshness=stale" in refusals[0]
    assert "research_cards=fail" in refusals[0]
    assert "market_data_freshness=missing" in refusals[0]
    assert "question_coverage@*=missing" in refusals[0]

    stale_pointer_payload = json.dumps(
        {
            "governed_pointers": [
                {
                    "universe_id": "topt",
                    "freshness": "stale",
                    "availability": "available",
                }
            ],
            "nightly_verdicts": [
                {"check": "output_invariants", "ok": True, "ran_at": fresh}
            ],
        }
    )
    ptr_refusals = guard.check_staging_nightly_verdicts(
        {"truealpha/app": "v0.1.0"},
        http_get=lambda _u, _t: (200, stale_pointer_payload),
        now=now,
    )
    assert len(ptr_refusals) == 1
    assert "governed_pointers" in ptr_refusals[0]

    http_refusals = guard.check_staging_nightly_verdicts(
        {"truealpha/app": "v0.1.0"},
        http_get=lambda _u, _t: (503, "{}"),
    )
    assert len(http_refusals) == 1
    assert "HTTP 503" in http_refusals[0]


def test_require_upstream_post_blocks_on_failing_staging_nightly_verdicts(
    repo, monkeypatch
) -> None:
    gh = FakeGitHub()
    commit = _git(repo, "rev-parse", f"{TAG}^{{commit}}")
    staging = _record(subject=f"tag:{TAG}", run=1)
    staging["checks"] = [
        {
            "name": "truealpha/app:staging_gate",
            "ok": True,
            "detail": "",
            "seconds": 1.0,
        }
    ]
    gh.add(staging, run=1)
    ci = _record(env=writer.CI_ENV, subject=f"sha:{commit}", run=2)
    gh.add(ci, run=2, path=CI, event="push")
    monkeypatch.setattr(
        guard,
        "read_record",
        lambda *a, **k: stage_records.read_record(*a, opener=gh, **k),
    )
    monkeypatch.setattr(guard, "check_prod_canary_health", lambda **_k: None)
    monkeypatch.setattr(
        guard,
        "check_staging_nightly_verdicts",
        lambda *_a, **_k: [
            "staging nightly_verdicts truealpha/app failed: macro_freshness=fail"
        ],
    )
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "tok"}
    with pytest.raises(SystemExit, match="macro_freshness=fail"):
        guard.require_upstream_post(
            TAG,
            repo,
            before="v0.0.1",
            required={"truealpha/app": "v0.1.0"},
            releases=lambda *_a: [TAG],
            env=env,
        )


@pytest.mark.usefixtures("finance_report_attached")
def test_assert_promoted_apps_canary_in_production_blocks_ungraduated_line(
    tmp_path: Path,
) -> None:
    """Promoting an App locking 4.16.x fails while todo_v4_16 still has not_yet_in_production=True."""
    repo = tmp_path / "repo"
    (repo / "harness").mkdir(parents=True)
    (repo / "harness" / "apps.yaml").write_text(
        "schema_version: 1\n"
        "apps:\n"
        "  - id: finance_report\n"
        "    repository: finance-report\n"
        "    path: .\n"
        "    stores: {postgres: own, redis: own}\n"
        "    images: [finance_report-backend]\n"
        "  - id: todo_v4_16\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.16\n",
        encoding="utf-8",
    )
    (repo / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    role: cross-repository-contract\n"
        "    app_releases:\n"
        "      todo_v4_16/app:\n"
        "        release_tag: v4.16.4\n",
        encoding="utf-8",
    )
    deploy_py = repo / "todo_v4_16" / "todo_v4_16" / "10.app" / "deploy.py"
    deploy_py.parent.mkdir(parents=True)
    deploy_py.write_text(
        "class AppDeployer(Deployer):\n    not_yet_in_production = True\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "canary staging only")
    _git(repo, "tag", "v4.10.28")

    # Blocking case: finance_report locks 4.16.2 while todo_v4_16 is staging-only.
    with pytest.raises(SystemExit, match="not_yet_in_production=True"):
        guard.assert_promoted_apps_canary_in_production(
            "v4.10.28",
            repo,
            required={"finance_report/app": "v0.3.54"},
            sdk_resolver=lambda _svc, _tag: "4.16.2",
        )

    # Allowed case: App locking 4.17.x passes because 4.17 is not in ungraduated lines.
    guard.assert_promoted_apps_canary_in_production(
        "v4.10.28",
        repo,
        required={"finance_report/app": "v0.3.40"},
        sdk_resolver=lambda _svc, _tag: "4.17.16",
    )

    # Graduation case: flipping not_yet_in_production = False in candidate ref unblocks 4.16.x.
    deploy_py.write_text(
        "class AppDeployer(Deployer):\n    not_yet_in_production = False\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "graduate todo_v4_16 to production")
    _git(repo, "tag", "v4.10.29")

    guard.assert_promoted_apps_canary_in_production(
        "v4.10.29",
        repo,
        required={"finance_report/app": "v0.3.54"},
        sdk_resolver=lambda _svc, _tag: "4.16.2",
    )


def test_require_upstream_post_refuses_hash_skip_when_app_version_changed_and_allows_unchanged(
    repo, monkeypatch
) -> None:
    """#2485: changed App versions require a real staging_gate; unchanged versions allow hash_skip."""
    # Tag the initial release (v0.2.61) as v3.1.22, then bump finance_report to v0.2.62 on v3.1.24.
    _git(repo, "tag", "v3.1.22", TAG)
    repos_yaml = repo / "harness" / "repos.yaml"
    repos_yaml.write_text(
        repos_yaml.read_text(encoding="utf-8").replace("v0.2.61", "v0.2.62"),
        encoding="utf-8",
    )
    _git(repo, "add", "harness/repos.yaml")
    _git(repo, "commit", "-q", "-m", "bump finance_report to v0.2.62")
    _git(repo, "tag", "v3.1.24")
    commit_after = _git(repo, "rev-parse", "v3.1.24^{commit}")

    gh = FakeGitHub()
    ci = _record(env=writer.CI_ENV, subject=f"sha:{commit_after}", run=2)
    gh.add(ci, run=2, path=CI, event="push")

    def _staging_record(tag: str, checks: list[dict], run: int) -> dict:
        rec = _record(subject=f"tag:{tag}", run=run)
        rec["checks"] = checks
        return rec

    # Staging record for v3.1.24 has only hash_skip for changed finance_report@v0.2.62
    # and hash_skip for unchanged todo_v4_16@v4.16.13 + real gate for todo_v4_17@v4.17.1.
    gh.add(
        _staging_record(
            "v3.1.24",
            [
                {
                    "name": "finance_report/app:hash_skip",
                    "ok": True,
                    "detail": "[v0.2.62] skipped",
                    "seconds": 0.0,
                },
                {
                    "name": "todo_v4_16/app:hash_skip",
                    "ok": True,
                    "detail": "[v4.16.13] skipped",
                    "seconds": 0.0,
                },
                {
                    "name": "todo_v4_17/app:staging_gate#4.17.1",
                    "ok": True,
                    "detail": "[v4.17.1] ok",
                    "seconds": 1.0,
                },
            ],
            run=1,
        ),
        run=1,
    )
    monkeypatch.setattr(
        guard,
        "read_record",
        lambda *a, **k: stage_records.read_record(*a, opener=gh, **k),
    )
    monkeypatch.setattr(guard, "check_prod_canary_health", lambda **_k: None)
    monkeypatch.setattr(guard, "check_staging_nightly_verdicts", lambda *_a, **_k: [])
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "tok"}
    required = {
        "finance_report/app": "v0.2.62",
        "todo_v4_16/app:staging_gate#4.16.13": "v4.16.13",
        "todo_v4_17/app:staging_gate#4.17.1": "v4.17.1",
    }

    # Changed finance_report@v0.2.62 with hash_skip only -> refused!
    with pytest.raises(
        SystemExit, match=r"missing staging_gate for finance_report/app@v0.2\.62"
    ):
        guard.require_upstream_post(
            "v3.1.24",
            repo,
            before="v3.1.22",
            required=required,
            releases=lambda *_a: ["v3.1.24"],
            env=env,
        )

    # Zero-SHA before also fails closed on changed_gates (even for unchanged versions).
    with pytest.raises(
        SystemExit, match=r"missing staging_gate for finance_report/app@v0\.2\.62"
    ):
        guard.require_upstream_post(
            "v3.1.24",
            repo,
            before="0" * 40,
            required=required,
            releases=lambda *_a: ["v3.1.24"],
            env=env,
        )

    # Once a real staging_gate for changed finance_report@v0.2.62 exists in window,
    # unchanged Canary line todo_v4_16/app:hash_skip is still accepted.
    gh.add(
        _staging_record(
            "v3.1.23",
            [
                {
                    "name": "finance_report/app:staging_gate",
                    "ok": True,
                    "detail": "[v0.2.62] real gate ok",
                    "seconds": 2.0,
                }
            ],
            run=3,
        ),
        run=3,
    )
    _staging_digests(gh, repo, monkeypatch, "v3.1.24")
    guard.require_upstream_post(
        "v3.1.24",
        repo,
        before="v3.1.22",
        required=required,
        releases=lambda *_a: ["v3.1.23", "v3.1.24"],
        env=env,
    )


def test_staging_prod_digest_continuity_and_require_upstream_post_refusal(
    world, monkeypatch
) -> None:
    """#2373 Slice 1: candidate Production digests must match verified staging.operation digests."""
    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64
    repo_img = "ghcr.io/wangzitian0/infra2-canary-todo"

    assert (
        guard.check_staging_prod_digest_continuity(
            {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
            [
                {
                    "checks": [
                        {
                            "name": f"digest:todo_v4_16/app:{repo_img}",
                            "ok": True,
                            "detail": digest_a,
                        }
                    ]
                }
            ],
            resolve_digest=lambda _r, _v: digest_a,
        )
        == []
    )

    mismatch = guard.check_staging_prod_digest_continuity(
        {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
        [
            {
                "checks": [
                    {
                        "name": f"digest:todo_v4_16/app:{repo_img}",
                        "ok": True,
                        "detail": digest_a,
                    }
                ]
            }
        ],
        resolve_digest=lambda _r, _v: digest_b,
    )
    assert any("mismatch" in msg for msg in mismatch)

    # Chronological op_window (oldest -> newest): newest Staging digest wins, not oldest.
    chronological_records = [
        {
            "checks": [
                {
                    "name": f"digest:todo_v4_16/app:{repo_img}",
                    "ok": True,
                    "detail": digest_a,
                }
            ]
        },
        {
            "checks": [
                {
                    "name": f"digest:todo_v4_16/app:{repo_img}",
                    "ok": True,
                    "detail": digest_b,
                }
            ]
        },
    ]
    assert (
        guard.check_staging_prod_digest_continuity(
            {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
            chronological_records,
            resolve_digest=lambda _r, _v: digest_b,
        )
        == []
    )
    stale_match = guard.check_staging_prod_digest_continuity(
        {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
        chronological_records,
        resolve_digest=lambda _r, _v: digest_a,
    )
    assert any("mismatch" in msg for msg in stale_match)
    failed_latest = guard.check_staging_prod_digest_continuity(
        {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
        [
            chronological_records[0],
            {
                "checks": [
                    {
                        "name": f"digest:todo_v4_16/app:{repo_img}",
                        "ok": False,
                        "detail": "bad",
                    }
                ]
            },
        ],
        resolve_digest=lambda _r, _v: digest_a,
    )
    assert any("staging digest check failed" in msg for msg in failed_latest)

    # Full require_upstream_post path fails closed when staging.operation digest mismatches candidate prod.
    _green(world)
    op = _record(subject=f"tag:{TAG}", phase="operation", run=1)
    # One Staging digest of each Canary line of the release: each runs the same image.
    op["checks"] = [
        {"name": f"digest:{line.service}:{repo_img}", "ok": True, "detail": digest_a}
        for line in canary_lines(world.repo)
    ]
    assert op["checks"]
    world.add(op, run=1)
    monkeypatch.setattr(
        "common.deploy.preflight.resolve_image_component_digest",
        lambda *_a, **_k: digest_b,
    )
    with pytest.raises(SystemExit, match="candidate digest mismatch"):
        _pre(world)

    monkeypatch.setattr(
        "common.deploy.preflight.resolve_image_component_digest",
        lambda *_a, **_k: digest_a,
    )
    assert _pre(world) == 0


def test_an_unread_or_red_staging_operation_record_is_not_dropped(
    world, monkeypatch
) -> None:
    """#2519 G6: `require_upstream_post` kept a Staging operation record only when the whole
    record was green and readable. An unread one hid the newest digest of a unit (an older
    record then decided), and a red one hid its own failed digest check."""
    _green(world)
    _staging_digests(world, world.repo, monkeypatch)
    assert _pre(world) == 0

    real = guard.read_record

    def unread_operation(*args, **kwargs):
        if kwargs.get("phase") == "operation":
            return stage_records.Reading(stage_records.EXIT_UNREADABLE, "api down")
        return real(*args, **kwargs)

    monkeypatch.setattr(guard, "read_record", unread_operation)
    with pytest.raises(SystemExit, match=r"staging operation v\S+: api down"):
        _pre(world)
    monkeypatch.setattr(guard, "read_record", real)


def test_a_red_staging_operation_record_speaks_through_its_failed_digest_check(
    world, monkeypatch
) -> None:
    """#2519 G6: the only Staging operation record of the release is red; its failed digest
    check refuses the promotion, where the record was dropped and the cause was lost."""
    _green(world)
    red = _record(subject=f"tag:{TAG}", phase="operation", run=3)
    red["checks"] = [
        {"name": f"digest:{svc}:{image}", "ok": False, "detail": "bad", "seconds": 0.0}
        for svc in (
            "finance_report/app",
            *(line.service for line in canary_lines(world.repo)),
        )
        for image in service_spec(svc).image_repositories
    ]
    world.add(red, run=3)
    monkeypatch.setattr(
        "common.deploy.preflight.resolve_image_component_digest",
        lambda *_a, **_k: DIGEST,
    )
    with pytest.raises(SystemExit, match="staging digest check failed"):
        _pre(world)


def test_a_not_evaluated_staging_digest_never_matches_a_production_digest() -> None:
    """R2: a skipped digest check of the writer refuses, even when its text would match."""
    # The newest Staging operation deployed the unit with no digest in its result.
    checks = reconcile.component_digest_checks(
        [{"service": "todo_v4_16/app", "returncode": 0, "stdout": ""}], dry_run=False
    )
    assert [c.status for c in checks] == ["skipped"]
    older = {
        "checks": [
            {
                "name": checks[0].name,
                "ok": True,
                "detail": "sha256:" + "a" * 64,
            }
        ]
    }
    newest = {"checks": [dataclasses.asdict(checks[0])]}
    refusals = guard.check_staging_prod_digest_continuity(
        {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"},
        [older, newest],
        resolve_digest=lambda _r, _v: checks[0].detail,
    )
    assert refusals == [
        "staging digest check failed for todo_v4_16/app@v4.16.9 "
        f"(ghcr.io/wangzitian0/infra2-canary-todo): {reconcile.DIGEST_NOT_EVALUATED}"
    ]


def test_a_required_service_with_no_staging_digest_is_refused(monkeypatch) -> None:
    """#2519 (R2): no Staging operation digest to compare is not evaluated, never a pass.

    The guard refused a missing digest only when some other digest was in the window; a
    window with no digest check at all (unread or red operation records, or records from
    before 2026-12-17) passed in silence.
    """
    repo_img = "ghcr.io/wangzitian0/infra2-canary-todo"
    required = {"todo_v4_16/app:staging_gate#4.16.9": "v4.16.9"}
    lookups: list[tuple[str, str]] = []

    def resolve(repo: str, ver: str) -> str:
        lookups.append((repo, ver))
        return "sha256:" + "a" * 64

    none_recorded = [
        f"no Staging operation digest was recorded for todo_v4_16/app@v4.16.9 ({repo_img})"
    ]
    for window in ([], [{"checks": [{"name": "deploy", "ok": True, "detail": ""}]}]):
        assert guard.check_staging_prod_digest_continuity(required, window) == (
            none_recorded
        )
        assert (
            guard.check_staging_prod_digest_continuity(
                required, window, resolve_digest=resolve
            )
            == none_recorded
        )
    assert lookups == []

    def unknown(svc: str):
        raise KeyError(svc)

    monkeypatch.setattr("common.deploy.contract.service_spec", unknown)
    assert guard.check_staging_prod_digest_continuity(required, []) == [
        "no Staging operation digest was recorded for todo_v4_16/app@v4.16.9: "
        "the service is unknown"
    ]

    monkeypatch.setattr(
        "common.deploy.contract.service_spec",
        lambda _svc: dataclasses.make_dataclass("S", [("image_repositories", tuple)])(
            ()
        ),
    )
    assert guard.check_staging_prod_digest_continuity(required, []) == [
        "no Staging operation digest was recorded for todo_v4_16/app@v4.16.9: "
        "the service names no image repository"
    ]


def test_staging_nightly_url_derived_from_apps_yaml() -> None:
    """#2488: STAGING_NIGHTLY_VERDICT URL is derived from harness/apps.yaml, not hardcoded."""
    assert (
        guard._staging_health_url("truealpha/app", ROOT)
        == "https://truealpha-staging.truealpha.club/api/health"
    )
