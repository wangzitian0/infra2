"""Unit tests for PR-bot App release and Canary SDK pin synchronization (#2193)."""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

import common.deploy.pin_sync_bot as pin_sync_bot
import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy.dependencies import explain_fanout, load_dependency_manifest
from common.deploy.reconcile_iac_inputs import MANIFEST_PATH

# finance_report is this module's example App (common/tests/conftest.py).
pytestmark = pytest.mark.usefixtures("finance_report_attached")

ROOT = Path(__file__).resolve().parents[2]


SHA = "a" * 40
_FAKE_COPY = "finance_report/finance_report/10.app/env.manifest.json"
_CANARY_COPY = "todo_v4_99/todo_v4_99/10.app/env.manifest.json"


def _record_manifest_writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Stub write_app_manifest_copies in pin_sync_bot and record calls."""
    calls: list[dict[str, object]] = []

    def _fake_write(refs, *, root, fetcher=None):
        calls.append({"refs": dict(refs), "root": root})
        return [_FAKE_COPY]

    monkeypatch.setattr(pin_sync_bot, "write_app_manifest_copies", _fake_write)
    return calls


@pytest.fixture(autouse=True)
def _stub_guards(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stub remote GitHub compare, SDK, and preview verification unless exercised."""
    monkeypatch.setattr(
        pin_sync_bot, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        pin_sync_bot, "declared_schema_check_problem", lambda *_a, **_kw: ""
    )
    # The graduation of a Canary line reads the App table of the repository root; its own
    # cases are in test_canary_graduation.py.
    monkeypatch.setattr(pin_sync_bot, "_graduate_lines_of", lambda *_a, **_kw: {})
    if "sdk" not in request.node.name.lower():
        monkeypatch.setattr(
            pin_sync_bot, "assert_app_sdk_version_verified", lambda *_a, **_kw: None
        )
    if "preview" not in request.node.name.lower():
        monkeypatch.setattr(
            pin_sync_bot, "check_app_preview_verified", lambda *_a, **_kw: (True, "ok")
        )


def test_sync_app_releases_updates_repos_yaml_when_remote_tag_advances(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Update harness/repos.yaml in place while preserving YAML comments."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    # keep this comment\n"
        "    release_tag: v0.2.46\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )

    def _fake_remote(repo_url: str, **_kw):
        if "finance_report" in repo_url:
            return (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA})
        return ("2" * 40, {"v0.2.80": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_remote)
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.22")
    writes = _record_manifest_writes(monkeypatch)

    rc = pin_sync_bot.main(
        [
            "--repo-root",
            str(tmp_path),
            "--sync-app-releases",
            "--apply-repos-yaml",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["needs_update"] is True
    assert out["updates"] == {"finance_report/app": "v0.2.47"}
    assert out["repos_yaml_updated"] is True
    assert writes == [{"refs": {"finance_report/app": SHA}, "root": tmp_path}]
    assert out["manifests_updated"] == [_FAKE_COPY]
    assert out["next_infra_tag"] == "v3.1.23"

    updated_text = repos_yaml.read_text(encoding="utf-8")
    assert "# keep this comment" in updated_text
    assert "release_tag: v0.2.47" in updated_text
    assert "release_tag: v0.2.80" in updated_text


def test_sync_app_releases_create_pr_pushes_branch_restores_head_and_opens_or_updates_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Commit harness/repos.yaml and manifest copies, push pr_branch, reset HEAD, and open or edit PR."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )

    def _fake_remote(repo_url: str, **_kw):
        if "finance_report" in repo_url:
            return (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA})
        return ("2" * 40, {"v0.2.80": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_remote)
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.22")
    _record_manifest_writes(monkeypatch)

    calls: list[list[str]] = []
    open_prs_response = "[]"

    def _runner(cmd, **_kw):
        argv = [str(x) for x in cmd]
        calls.append(argv)
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="orig123456\n", stderr=""
            )
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=open_prs_response, stderr=""
            )
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="https://github.com/wangzitian0/infra2/pull/1501\n",
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    res = pin_sync_bot.sync_app_releases(
        tmp_path,
        apply_repos_yaml=True,
        create_pr=True,
        pr_branch="chore/sync-app-releases",
        runner=_runner,
    )
    assert res["pr_created"] is True
    assert res["pr_updated"] is False
    assert res["pr_url"] == "https://github.com/wangzitian0/infra2/pull/1501"
    assert res["pr_number"] == 1501
    assert res["pr_branch"] == "chore/sync-app-releases"
    assert [
        "git",
        "push",
        "--force-with-lease",
        "origin",
        "HEAD:refs/heads/chore/sync-app-releases",
    ] in calls
    assert ["git", "reset", "--hard", "orig123456"] in calls
    assert any(c[:3] == ["gh", "pr", "create"] for c in calls)
    assert ["git", "add", "harness/repos.yaml", _FAKE_COPY] in calls
    created = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    title = created[created.index("--title") + 1]
    body = created[created.index("--body") + 1]
    assert (
        title == "chore(train): advance app release tags (finance_report/app=v0.2.47)"
    )
    assert "### Updated App Release Pins" in body
    assert "SDK lock" not in body

    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )
    calls.clear()
    open_prs_response = json.dumps(
        [{"number": 1501, "url": "https://github.com/wangzitian0/infra2/pull/1501"}]
    )
    res2 = pin_sync_bot.sync_app_releases(
        tmp_path,
        apply_repos_yaml=True,
        create_pr=True,
        pr_branch="chore/sync-app-releases",
        runner=_runner,
    )
    assert res2["pr_created"] is False
    assert res2["pr_updated"] is True
    assert res2["pr_number"] == 1501
    assert any(c[:4] == ["gh", "pr", "edit", "1501"] for c in calls)


def test_sync_app_releases_create_pr_surfaces_gh_stderr_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Write captured gh stderr before re-raising CalledProcessError."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )

    def _fake_remote(repo_url: str, **_kw):
        if "finance_report" in repo_url:
            return (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA})
        return ("2" * 40, {"v0.2.80": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_remote)
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.22")
    _record_manifest_writes(monkeypatch)

    def _failing_runner(cmd, **_kw):
        argv = [str(x) for x in cmd]
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="orig123456\n", stderr=""
            )
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if argv[:3] in (["gh", "pr", "create"], ["gh", "pr", "edit"]):
            raise subprocess.CalledProcessError(
                1,
                argv,
                output="",
                stderr="GraphQL: GitHub Actions is not permitted to create or approve pull requests",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(subprocess.CalledProcessError):
        pin_sync_bot.sync_app_releases(
            tmp_path,
            apply_repos_yaml=True,
            create_pr=True,
            pr_branch="chore/sync-app-releases",
            runner=_failing_runner,
        )
    err = capsys.readouterr().err
    assert (
        "gh pr command failed (exit 1): GraphQL: GitHub Actions is not permitted to create or approve pull requests"
        in err
    )


def test_sync_app_releases_holds_tag_with_unverified_sdk_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hold candidate App tags that pin an unverified infra2-sdk version."""
    lock_rel = "uv" + ".lock"
    sample_lock = (ROOT / lock_rel).read_text(encoding="utf-8")
    current_match = re.search(r"infra2_sdk-([0-9]+\.[0-9]+\.[0-9]+)-", sample_lock)
    assert current_match
    locked_ver = current_match.group(1)

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    initial_yaml = (
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    path: repos/finance_report\n"
        "    source: https://github.com/wangzitian0/finance_report\n"
        "    release_tag: v0.2.69\n"
        "    sdk_lock: apps/backend/" + lock_rel + "\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    path: repos/truealpha\n"
        "    source: https://github.com/wangzitian0/truealpha\n"
        "    release_tag: v0.2.96\n"
        "    sdk_lock: " + lock_rel + "\n"
    )
    repos_yaml.write_text(initial_yaml, encoding="utf-8")

    def _fake_refs(repo_url: str, **_kw):
        if "finance_report" in repo_url:
            return (SHA, {"v0.2.69": "1" * 40, "v0.2.70": SHA})
        return ("2" * 40, {"v0.2.96": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_refs)
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.74")
    _record_manifest_writes(monkeypatch)

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        if argv[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(argv, 0, stdout=sample_lock, stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    held_res = pin_sync_bot.sync_app_releases(
        tmp_path,
        apply_repos_yaml=True,
        sdk_verdicts_override={
            locked_ver: (False, "Canary line has red checks staging_gate#test")
        },
        runner=_runner,
    )
    assert held_res["updates"] == {}
    assert held_res["repos_yaml_updated"] is False
    assert "red checks staging_gate#test" in str(
        held_res["apps"]["finance_report/app"]["sdk_held_reason"]
    )
    assert repos_yaml.read_text(encoding="utf-8") == initial_yaml
    assert "::warning::" in capsys.readouterr().err

    ok_res = pin_sync_bot.sync_app_releases(
        tmp_path,
        apply_repos_yaml=True,
        sdk_verdicts_override={locked_ver: (True, "proved")},
        runner=_runner,
    )
    assert ok_res["updates"] == {"finance_report/app": "v0.2.70"}
    assert ok_res["repos_yaml_updated"] is True


def test_sync_app_releases_missing_token_sdk_record_fails_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Raise on missing GitHub token or corrupt SDK stage record instead of holding."""
    lock_rel = "uv" + ".lock"
    sample_lock = (ROOT / lock_rel).read_text(encoding="utf-8")

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    path: repos/finance_report\n"
        "    source: https://github.com/wangzitian0/finance_report\n"
        "    release_tag: v0.2.69\n"
        "    sdk_lock: apps/backend/" + lock_rel + "\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_kw: (SHA, {"v0.2.69": "1" * 40, "v0.2.70": SHA}),
    )

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        if argv[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(argv, 0, stdout=sample_lock, stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(ValueError, match="requires repo and token"):
        pin_sync_bot.sync_app_releases(
            tmp_path,
            services=("finance_report/app",),
            create_pr=True,
            runner=_runner,
        )

    monkeypatch.setattr(
        reconcile,
        "locked_sdk_version_for_app_ref",
        lambda *_a, **_kw: "4.10.0",
    )
    with pytest.raises(ValueError, match="requires repo and token"):
        pin_sync_bot.main(
            [
                "--repo-root",
                str(tmp_path),
                "--sync-app-releases",
                "--sync-service",
                "finance_report/app",
                "--create-pr",
            ]
        )
    assert "sdk_held_reason" not in capsys.readouterr().out

    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            json.JSONDecodeError("bad json", "{", 1)
        ),
    )
    with pytest.raises(json.JSONDecodeError):
        pin_sync_bot.sync_app_releases(
            tmp_path,
            services=("finance_report/app",),
            create_pr=True,
            runner=_runner,
        )


def test_open_or_update_pr_used_by_app_sync() -> None:
    """Verify sync_app_releases delegates PR creation to _open_or_update_pr."""
    source_path = ROOT / "common" / "deploy" / "pin_sync_bot.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    callees: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "sync_app_releases":
            callees[node.name] = {
                sub.func.id
                for sub in ast.walk(node)
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
            }
    assert "_open_or_update_pr" in callees["sync_app_releases"]


def test_sync_app_releases_holds_previously_reverted_tag_until_newer_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Hold candidate tags that were already pinned and reverted in harness/repos.yaml history."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    for step_tag in ("v0.3.19", "v0.3.20", "v0.3.19"):
        repos_yaml.write_text(
            "schema_version: 1\n"
            "repositories:\n"
            "  - id: finance-report\n"
            "    role: external-application\n"
            f"    release_tag: {step_tag}\n"
            "  - id: truealpha\n"
            "    role: external-application\n"
            "    release_tag: v0.3.41\n",
            encoding="utf-8",
        )
        if not (tmp_path / ".git").exists():
            subprocess.run(
                ["git", "init"], cwd=tmp_path, check=True, capture_output=True
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=tmp_path,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test User"],
                cwd=tmp_path,
                check=True,
                capture_output=True,
            )
        subprocess.run(
            ["git", "add", "harness/repos.yaml"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", f"pin finance_report {step_tag}"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    remote_fr_tag = {"tag": "v0.3.20"}

    def _fake_remote(repo_url: str, **_kw):
        if "finance_report" in repo_url:
            return (SHA, {"v0.3.19": "1" * 40, remote_fr_tag["tag"]: SHA})
        return ("2" * 40, {"v0.3.41": "3" * 40, "v0.3.42": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_remote)
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.2.107")
    writes = _record_manifest_writes(monkeypatch)

    res = pin_sync_bot.sync_app_releases(tmp_path, apply_repos_yaml=True)
    assert res["updates"] == {"truealpha/app": "v0.3.42"}
    assert "reverted" in str(res["apps"]["finance_report/app"]["reverted_held_reason"])
    assert "::warning::" in capsys.readouterr().err
    assert writes == [{"refs": {"truealpha/app": "2" * 40}, "root": tmp_path}]

    remote_fr_tag["tag"] = "v0.3.21"
    res2 = pin_sync_bot.sync_app_releases(tmp_path, apply_repos_yaml=True)
    assert res2["updates"] == {"finance_report/app": "v0.3.21"}


@pytest.mark.parametrize("service", sorted(reconcile.SERVICE_TO_APP_REPO_ID))
def test_update_repos_yaml_release_tags_changes_only_the_repository_of_the_service(
    tmp_path: Path, service: str
) -> None:
    """An edit of the real file changes the `release_tag` of one repository and no other value."""
    import yaml

    (tmp_path / "harness").mkdir()
    before = (ROOT / reconcile.HARNESS_REPOS_PATH).read_text(encoding="utf-8")
    (tmp_path / reconcile.HARNESS_REPOS_PATH).write_text(before, encoding="utf-8")

    assert pin_sync_bot.update_repos_yaml_release_tags(tmp_path, {service: "v9.9.9"})

    old = yaml.safe_load(before)
    new = yaml.safe_load(
        (tmp_path / reconcile.HARNESS_REPOS_PATH).read_text(encoding="utf-8")
    )
    repo_id = reconcile.SERVICE_TO_APP_REPO_ID[service]
    for entry in old["repositories"]:
        if entry["id"] == repo_id:
            entry["release_tag"] = "v9.9.9"
    assert new == old


def test_update_repos_yaml_release_tags_never_reads_a_tag_of_the_next_entry(
    tmp_path: Path,
) -> None:
    (tmp_path / "harness").mkdir()
    path = tmp_path / reconcile.HARNESS_REPOS_PATH
    path.write_text(
        "apps:\n"
        "  - id: truealpha\n"
        "repositories:\n"
        "  - id: truealpha\n"
        "    path: repos/truealpha\n"
        "  - id: finance-report\n"
        "    release_tag: v0.1.0\n",
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="could not locate release_tag for 'truealpha'"
    ):
        pin_sync_bot.update_repos_yaml_release_tags(
            tmp_path, {"truealpha/app": "v0.2.0"}
        )
    assert "release_tag: v0.1.0" in path.read_text(encoding="utf-8")


def test_update_repos_yaml_updates_nested_app_releases_and_sync_filters_line(
    tmp_path: Path, monkeypatch
) -> None:
    """#2239 Slice 5: app_releases updates and release_line filtering."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_16\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.16\n",
        encoding="utf-8",
    )
    repos_path = harness / "repos.yaml"
    repos_path.write_text(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_16/app:\n"
        "        release_tag: v4.16.8\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=tmp_path,
        check=True,
    )
    monkeypatch.setattr(pin_sync_bot, "APP_SOURCES", {"todo_v4_16/app": "example/sdk"})
    assert pin_sync_bot.update_repos_yaml_release_tags(
        tmp_path, {"todo_v4_16/app": "v4.16.9"}
    )
    assert "release_tag: v4.16.9" in repos_path.read_text(encoding="utf-8")

    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_k: (
            "sha-main",
            {"v4.16.9": "sha-4169", "v4.16.10": "sha-41610", "v4.17.0": "sha-4170"},
        ),
    )
    result = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_16/app",),
        canary_ci_verdicts_override={"todo_v4_16/app": (True, "ci+ghcr ok")},
    )
    assert result["updates"] == {"todo_v4_16/app": "v4.16.10"}

    # A Canary row is held for a manifest that the schema gate cannot run, as an App row is.
    held = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_16/app",),
        canary_ci_verdicts_override={"todo_v4_16/app": (True, "ci+ghcr ok")},
        schema_problem=lambda svc, sha: f"{svc}: manifest of {sha} is empty",
    )
    assert held["updates"] == {}
    assert "manifest of sha-41610 is empty" in str(
        held["apps"]["todo_v4_16/app"]["schema_held_reason"]
    )


def test_sync_app_releases_bumps_canary_sdk_lock_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Canary App sync atomically bumps pyproject.toml, uv.lock, repos.yaml, and manifests on minor/major jump (#2397, #2394)."""
    locked_ver = "4.99.0"
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_99\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4\n",
        encoding="utf-8",
    )
    repos_path = harness / "repos.yaml"
    repos_path.write_text(
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    path: repos/infra2-sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/wangzitian0/infra2-sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_99/app:\n"
        "        release_tag: v4.99.0\n",
        encoding="utf-8",
    )
    wheel_base = "https://github.com/wangzitian0/infra2-sdk/releases/download/"
    wheel_name_prefix = "infra2" + "_sdk-"
    old_wheel_suffix = f"v{locked_ver}/{wheel_name_prefix}{locked_ver}-py3-none-any.whl"
    new_wheel_suffix = f"v4.100.0/{wheel_name_prefix}4.100.0-py3-none-any.whl"
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\ndependencies = [\n"
        f'  "infra2-sdk @ {wheel_base}{old_wheel_suffix}",\n'
        "]\n",
        encoding="utf-8",
    )
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(
        f'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "{locked_ver}"\n',
        encoding="utf-8",
    )
    manifest_path = tmp_path / MANIFEST_PATH
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
        "services:\n"
        "  platform/alerting:\n    depends_on:\n      - uv.lock\n"
        "  bootstrap/iac-runner:\n    depends_on:\n      - uv.lock\n"
        # Selected only through the App manifest copy of the commit.
        "  platform/portal:\n    depends_on:\n      - todo_v4_99/**\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pin_sync_bot, "APP_SOURCES", {"todo_v4_99/app": "wangzitian0/infra2-sdk"}
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v4.10.9")
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_k: (
            "sha-main",
            {"v4.99.0": "sha-0", "v4.100.0": "sha-latest"},
        ),
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "assert_app_version_ref_on_main",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "write_app_manifest_copies",
        lambda *_a, **_kw: [_CANARY_COPY],
    )

    dry = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path, services=("todo_v4_99/app",), dry_run=True
    )
    assert dry["updates"] == {"todo_v4_99/app": "v4.100.0"}
    assert dry["apps"]["todo_v4_99/app"]["needs_sdk_lock_bump"] is True

    calls: list[list[str]] = []

    def _failing_runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        calls.append(argv)
        if argv[:2] == ["uv", "lock"]:
            raise subprocess.CalledProcessError(1, argv, stderr="wheel missing")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    held = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_99/app",),
        apply_repos_yaml=True,
        canary_ci_verdicts_override={"todo_v4_99/app": (True, "ci+ghcr ok")},
        runner=_failing_runner,
    )
    assert held["updates"] == {}
    assert held["apps"]["todo_v4_99/app"]["needs_update"] is False
    assert "uv lock failed" in str(held["apps"]["todo_v4_99/app"]["sdk_held_reason"])
    assert old_wheel_suffix in pyproject.read_text(encoding="utf-8")
    assert "::warning::" in capsys.readouterr().err

    calls.clear()

    def _ok_runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        calls.append(argv)
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, stdout="orig123\n", stderr="")
        if argv == ["git", "rev-parse", "HEAD^{tree}"]:
            return subprocess.CompletedProcess(argv, 0, stdout="tree_new\n", stderr="")
        if argv[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no branch")
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="https://github.com/wangzitian0/infra2/pull/2406\n",
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    bumped = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_99/app",),
        apply_repos_yaml=True,
        create_pr=True,
        canary_ci_verdicts_override={"todo_v4_99/app": (True, "ci+ghcr ok")},
        runner=_ok_runner,
    )
    assert bumped["updates"] == {"todo_v4_99/app": "v4.100.0"}
    assert bumped["pr_created"] is True
    assert bumped["pr_number"] == 2406
    created = next(argv for argv in calls if argv[:3] == ["gh", "pr", "create"])
    title = created[created.index("--title") + 1]
    body = created[created.index("--body") + 1]
    # One string for the commit and the title; the SDK move is named in it.
    commit = next(argv for argv in calls if "commit" in argv)
    assert commit[commit.index("-m") + 1] == title
    assert title == (
        "chore(train): advance app release tags "
        "(todo_v4_99/app=v4.100.0, infra2-sdk lock=v4.100.0)"
    )
    assert "### Updated App Release Pins" in body
    assert "### Also moves this repository's own SDK lock" in body
    assert f"- `infra2-sdk`: `{locked_ver}` -> `4.100.0`" in body
    assert "`review_required` (exit 3)" in body
    assert "- Wave 0 of the train also rebuilds `bootstrap/iac-runner`" in body
    # The services are those that explain_fanout selects for the committed files
    # (lock files, repos.yaml and the App manifest copy), minus bootstrap/*, which
    # build_plan skips (the runner has its own Wave 0 line). The list is exact: no
    # missing and no made-up service.
    selected = explain_fanout(
        ["pyproject.toml", "uv.lock", "harness/repos.yaml", _CANARY_COPY],
        manifest=load_dependency_manifest(tmp_path / MANIFEST_PATH),
        repo_root=tmp_path,
    ).selected
    assert "bootstrap/iac-runner" in selected, (
        "the fixture must select a bootstrap service"
    )
    listed = re.findall(r"^  - `([^`]+)`: (.+)$", body, flags=re.MULTILINE)
    assert listed == sorted(
        (svc, why) for svc, why in selected.items() if not svc.startswith("bootstrap/")
    )
    assert [svc for svc, _ in listed] == ["platform/alerting", "platform/portal"]
    assert new_wheel_suffix in pyproject.read_text(encoding="utf-8")
    assert "release_tag: v4.100.0" in repos_path.read_text(encoding="utf-8")
    expected_pkg = "infra2-sdk" + "==4.100.0"
    assert ["uv", "lock", "--upgrade-package", expected_pkg] in calls
    added = [argv for argv in calls if argv[:2] == ["git", "add"]]
    assert added == [
        [
            "git",
            "add",
            "pyproject.toml",
            "uv.lock",
            "harness/repos.yaml",
            "todo_v4_99/todo_v4_99/10.app/env.manifest.json",
        ]
    ]


def test_sdk_lock_section_names_each_effect_only_when_its_file_is_in_the_commit(
    tmp_path: Path,
) -> None:
    """Review line needs pyproject.toml, runner line needs uv.lock; empty selection says none."""
    old, new = "4.99.0", "4.100.0"
    both = pin_sync_bot._sdk_lock_section(
        tmp_path, old, new, ["pyproject.toml", "uv.lock"]
    )
    assert both[0].endswith("(`pyproject.toml`, `uv.lock`)")
    assert f"- `infra2-sdk`: `{old}` -> `{new}`" in both
    assert any("`review_required` (exit 3)" in line for line in both)
    assert "  - none" in both
    assert both[-1].startswith(
        "- Wave 0 of the train also rebuilds `bootstrap/iac-runner`"
    )
    lock_only = pin_sync_bot._sdk_lock_section(tmp_path, old, new, ["uv.lock"])
    assert lock_only[0].endswith("(`uv.lock`)")
    assert not any("review_required" in line for line in lock_only)
    assert any("Wave 0" in line for line in lock_only)
    pyproject_only = pin_sync_bot._sdk_lock_section(
        tmp_path, old, new, ["pyproject.toml"]
    )
    assert pyproject_only[0].endswith("(`pyproject.toml`)")
    assert any("review_required" in line for line in pyproject_only)
    assert not any("Wave 0" in line for line in pyproject_only)


def test_sync_app_releases_decouples_canary_patch_from_uv_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2488: SDK patch updates advance pyproject.toml/uv.lock alongside matching Canary line; older lines stay decoupled."""
    locked_ver = "4.99.0"
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_98\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.98\n"
        "  - id: todo_v4_99\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4\n",
        encoding="utf-8",
    )
    repos_path = harness / "repos.yaml"
    repos_path.write_text(
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    path: repos/infra2-sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/wangzitian0/infra2-sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_98/app:\n"
        "        release_tag: v4.98.0\n"
        "      todo_v4_99/app:\n"
        "        release_tag: v4.99.0\n",
        encoding="utf-8",
    )
    wheel_base = "https://github.com/wangzitian0/infra2-sdk/releases/download/"
    wheel_name_prefix = "infra2" + "_sdk-"
    pyproject_text = (
        "[project]\ndependencies = [\n"
        f'  "infra2-sdk @ {wheel_base}v{locked_ver}/{wheel_name_prefix}{locked_ver}-py3-none-any.whl",\n'
        "]\n"
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(pyproject_text, encoding="utf-8")
    lock_text = (
        f'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "{locked_ver}"\n'
    )
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(lock_text, encoding="utf-8")

    monkeypatch.setattr(
        pin_sync_bot,
        "APP_SOURCES",
        {
            "todo_v4_98/app": "wangzitian0/infra2-sdk",
            "todo_v4_99/app": "wangzitian0/infra2-sdk",
        },
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v4.10.9")
    remote_tags = {
        "v4.98.0": "sha-4980",
        "v4.98.5": "sha-4985",
        "v4.99.0": "sha-4990",
        "v4.99.2": "sha-4992",
    }
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_k: ("sha-main", remote_tags),
    )
    monkeypatch.setattr(
        pin_sync_bot, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "write_app_manifest_copies",
        lambda *_a, **_kw: [],
    )
    uv_calls: list[list[str]] = []

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        if argv[:2] == ["uv", "lock"]:
            uv_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    older_res = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_98/app",),
        apply_repos_yaml=True,
        canary_ci_verdicts_override={"todo_v4_98/app": (True, "ci+ghcr ok")},
        runner=_runner,
    )
    assert older_res["updates"] == {"todo_v4_98/app": "v4.98.5"}
    assert older_res["apps"]["todo_v4_98/app"]["needs_sdk_lock_bump"] is False
    assert uv_calls == []
    assert pyproject.read_text(encoding="utf-8") == pyproject_text

    patch_res = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_99/app",),
        apply_repos_yaml=True,
        canary_ci_verdicts_override={"todo_v4_99/app": (True, "ci+ghcr ok")},
        runner=_runner,
    )
    assert patch_res["updates"] == {"todo_v4_99/app": "v4.99.2"}
    assert patch_res["apps"]["todo_v4_99/app"]["needs_sdk_lock_bump"] is True
    expected_patch_pkg = "infra2-sdk" + "==4.99.2"
    assert uv_calls == [["uv", "lock", "--upgrade-package", expected_patch_pkg]]
    assert f"v4.99.2/{wheel_name_prefix}4.99.2-py3-none-any.whl" in pyproject.read_text(
        encoding="utf-8"
    )
    assert "release_tag: v4.99.2" in repos_path.read_text(encoding="utf-8")

    # A minor jump (4.100.0 vs uv.lock 4.99.2) also triggers needs_sdk_lock_bump.
    remote_tags["v4.100.0"] = "sha-41000"
    res_minor = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path,
        services=("todo_v4_99/app",),
        dry_run=True,
    )
    assert res_minor["updates"] == {"todo_v4_99/app": "v4.100.0"}
    assert res_minor["apps"]["todo_v4_99/app"]["needs_sdk_lock_bump"] is True


def test_open_or_update_pr_skips_force_push_when_tree_sha_matches(
    tmp_path: Path,
) -> None:
    """Identical tree SHA on origin/<pr_branch> avoids clobbering green CI checks."""
    calls: list[list[str]] = []

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        calls.append(argv)
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, stdout="orig123\n", stderr="")
        if argv in (
            ["git", "rev-parse", "HEAD^{tree}"],
            ["git", "rev-parse", "origin/chore/canary-sdk-pin^{tree}"],
        ):
            return subprocess.CompletedProcess(
                argv, 0, stdout="same_tree_sha\n", stderr=""
            )
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    [{"number": 2400, "url": "https://github.com/w/i/pull/2400"}]
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    res = pin_sync_bot._open_or_update_pr(
        tmp_path,
        pr_branch="chore/canary-sdk-pin",
        commit_msg="chore: pin",
        pr_body="body",
        paths_to_add=["uv.lock"],
        runner=_runner,
    )
    assert res == {
        "pr_created": False,
        "pr_updated": False,
        "pr_url": "https://github.com/w/i/pull/2400",
        "pr_number": 2400,
    }
    assert not any(argv[:2] == ["git", "push"] for argv in calls)
    assert not any(argv[:3] == ["gh", "pr", "edit"] for argv in calls)
    assert ["git", "reset", "--hard", "orig123"] in calls


def _keep_head_runner(
    calls: list[list[str]],
    *,
    owned_files_equal: bool,
    main_ts: str = "1000000\n",
    base_ts: str = "999000\n",
):
    """Fake runner: the trees differ (main moved); the sync files and the base age vary."""

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        calls.append(argv)
        out = ""
        code = 0
        if argv == ["git", "rev-parse", "HEAD"]:
            out = "orig123\n"
        elif argv == ["git", "rev-parse", "HEAD^{tree}"]:
            out = "local_tree\n"
        elif argv == ["git", "rev-parse", "origin/chore/sync^{tree}"]:
            out = "remote_tree\n"
        elif argv[:3] == ["git", "diff", "--quiet"]:
            code = 0 if owned_files_equal else 1
        elif argv[:2] == ["git", "merge-base"]:
            out = "basesha\n"
        elif argv[:4] == ["git", "show", "-s", "--format=%ct"]:
            out = main_ts if argv[4] == "orig123" else base_ts
        elif argv[:3] == ["gh", "pr", "list"]:
            out = json.dumps([{"number": 7, "url": "https://github.com/w/i/pull/7"}])
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    return _runner


@pytest.mark.parametrize(
    ("owned_files_equal", "main_ts", "pushes"),
    [
        (True, "1000000\n", False),  # only main moved, base 1000 s old: keep the head
        (False, "1000000\n", True),  # the sync files differ: push
        (
            True,
            str(999000 + 12 * 3600 + 1) + "\n",
            True,
        ),  # base older than the lag limit
        (True, "not-a-number\n", True),  # unreadable time: the old behavior
    ],
)
def test_open_or_update_pr_keeps_its_head_when_only_main_moved(
    tmp_path: Path, owned_files_equal: bool, main_ts: str, pushes: bool
) -> None:
    """A sync run every 15 minutes must not reset the checks and the gate's quiet period."""
    calls: list[list[str]] = []
    res = pin_sync_bot._open_or_update_pr(
        tmp_path,
        pr_branch="chore/sync",
        commit_msg="chore: pin",
        pr_body="body",
        paths_to_add=["harness/repos.yaml"],
        runner=_keep_head_runner(
            calls, owned_files_equal=owned_files_equal, main_ts=main_ts
        ),
    )
    assert any(argv[:2] == ["git", "push"] for argv in calls) is pushes
    assert any(argv[:3] == ["gh", "pr", "edit"] for argv in calls) is pushes
    assert res["pr_updated"] is pushes
    assert res["pr_number"] == 7


def test_sync_app_releases_preview_runtime_passing_red_missing_and_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#2321 Slice 6: non-canary Apps require a green preview.runtime record; Canary Apps do not."""
    from common.tests.test_stage_records import FakeGitHub, _record

    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: finance_report\n"
        "    repository: finance-report\n"
        "    path: .\n"
        "    stores: {postgres: own, redis: own}\n"
        "    images: [finance_report-backend]\n"
        "  - id: todo_v4_99\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n"
        "  - id: infra2-sdk\n"
        "    role: cross-repository-contract\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_99/app:\n"
        "        release_tag: v4.99.0\n",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "4.99.0"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "APP_SOURCES",
        {
            "finance_report/app": "wangzitian0/finance_report",
            "todo_v4_99/app": "wangzitian0/infra2-sdk",
        },
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v4.10.9")
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda repo_url, **_kw: (
            (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA})
            if "finance_report" in repo_url
            else ("c" * 40, {"v4.99.0": "2" * 40, "v4.99.2": "c" * 40})
        ),
    )

    # 1. Missing token -> unreadable -> both non-canary and canary held (#2373 Slice 2).
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    unreadable_tok = pin_sync_bot.sync_app_releases(tmp_path)
    assert unreadable_tok["updates"] == {}
    assert unreadable_tok["apps"]["todo_v4_99/app"]["needs_sdk_lock_bump"] is True
    assert "GITHUB_TOKEN" in str(
        unreadable_tok["apps"]["finance_report/app"]["preview_held_reason"]
    )
    assert "GITHUB_TOKEN" in str(
        unreadable_tok["apps"]["todo_v4_99/app"]["preview_held_reason"]
    )
    assert "::warning::" in capsys.readouterr().err

    # 2. FakeGitHub missing record -> held.
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")

    def _preview_opener(base_gh):
        def _open(request, timeout=0):
            if "/repos/wangzitian0/finance_report/compare/" in request.full_url:
                from common.tests.test_stage_records import _Raw

                return _Raw(b'{"status": "identical"}')
            return base_gh(request, timeout=timeout)

        return _open

    gh = FakeGitHub()
    monkeypatch.setattr(
        pin_sync_bot,
        "read_preview_ancestor_record",
        lambda *a, **kw: __import__(
            "common.deploy.stage_record_reader",
            fromlist=["read_preview_ancestor_record"],
        ).read_preview_ancestor_record(*a, opener=_preview_opener(gh), **kw),
    )
    missing_res = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",)
    )
    assert missing_res["updates"] == {}
    assert "no artifact of that name" in str(
        missing_res["apps"]["finance_report/app"]["preview_held_reason"]
    )
    assert "::warning::" in capsys.readouterr().err

    # 3. FakeGitHub red preview_gate -> held.
    red_rec = _record(
        env="preview.runtime", phase="post", subject=f"sha:{SHA}", run=901
    )
    red_rec["ref"] = "refs/heads/main"
    red_rec["event"] = "dispatch"
    red_rec["units"] = [f"app:finance_report@{SHA}", "sdk:4.99.0"]
    red_rec["checks"] = [
        {"name": "deploy", "ok": True},
        {"name": "preview_gate", "ok": False},
        {"name": "teardown", "ok": True},
    ]
    gh.add(
        red_rec,
        run=901,
        path=".github/workflows/deploy.yml",
        event="workflow_dispatch",
        head_branch="main",
        head_sha="b" * 40,
    )
    red_res = pin_sync_bot.sync_app_releases(tmp_path, services=("finance_report/app",))
    assert red_res["updates"] == {}
    assert "failed check preview_gate" in str(
        red_res["apps"]["finance_report/app"]["preview_held_reason"]
    )
    assert "::warning::" in capsys.readouterr().err

    # 4. FakeGitHub unreadable (exception raised) -> held, never crashes.
    monkeypatch.setattr(
        pin_sync_bot,
        "read_preview_ancestor_record",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("api 503")),
    )
    err_res = pin_sync_bot.sync_app_releases(tmp_path, services=("finance_report/app",))
    assert err_res["updates"] == {}
    assert "api 503" in str(
        err_res["apps"]["finance_report/app"]["preview_held_reason"]
    )
    assert "::warning::" in capsys.readouterr().err

    # 5. FakeGitHub passing preview.runtime -> advances cleanly.
    gh_ok = FakeGitHub()
    ok_rec = _record(env="preview.runtime", phase="post", subject=f"sha:{SHA}", run=902)
    ok_rec["ref"] = "refs/heads/main"
    ok_rec["event"] = "dispatch"
    ok_rec["units"] = [f"app:finance_report@{SHA}", "sdk:4.99.0"]
    ok_rec["checks"] = [
        {"name": "deploy", "ok": True},
        {"name": "preview_gate", "ok": True},
        {"name": "teardown", "ok": True},
    ]
    gh_ok.add(
        ok_rec,
        run=902,
        path=".github/workflows/deploy.yml",
        event="workflow_dispatch",
        head_branch="main",
        head_sha="b" * 40,
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "read_preview_ancestor_record",
        lambda *a, **kw: __import__(
            "common.deploy.stage_record_reader",
            fromlist=["read_preview_ancestor_record"],
        ).read_preview_ancestor_record(*a, opener=_preview_opener(gh_ok), **kw),
    )
    pass_res = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",)
    )
    assert pass_res["updates"] == {"finance_report/app": "v0.2.47"}
    assert pass_res["apps"]["finance_report/app"]["preview_held_reason"] == ""

    # 6. preview_verdicts_override also drives pass and hold cleanly.
    override_held = pin_sync_bot.sync_app_releases(
        tmp_path,
        services=("finance_report/app",),
        preview_verdicts_override={SHA: (False, "preview gate red")},
    )
    assert override_held["updates"] == {}
    assert "preview gate red" in str(
        override_held["apps"]["finance_report/app"]["preview_held_reason"]
    )
    override_ok = pin_sync_bot.sync_app_releases(
        tmp_path,
        services=("finance_report/app",),
        preview_verdicts_override={SHA: (True, "passed")},
    )
    assert override_ok["updates"] == {"finance_report/app": "v0.2.47"}
    assert override_ok["apps"]["finance_report/app"]["preview_held_reason"] == ""


def test_sync_holds_a_pin_whose_schema_check_the_staging_gate_would_refuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Replay of v4.10.36: ``schema_check.image_repository`` was empty at the release commit.

    The schema gate of ``staging.operation`` raised for it. The sync reads the same file and
    opens no pull request for that tag; an unreadable file holds it too."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_kw: (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA}),
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.22")
    seen: list[tuple[str, str]] = []

    def empty_repository(service: str, sha: str) -> str:
        seen.append((service, sha))
        return (
            f"{service}: runtime-hooks.manifest.json schema_check.image_repository "
            "must be a non-empty string"
        )

    held = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",), schema_problem=empty_repository
    )
    entry = held["apps"]["finance_report/app"]
    assert held["updates"] == {}
    assert seen == [("finance_report/app", SHA)]
    assert "image_repository must be a non-empty string" in entry["schema_held_reason"]
    assert entry["schema_held_reason"].endswith("holding")

    def unreadable(service: str, sha: str) -> str:
        raise RuntimeError("HTTP 503")

    unread = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",), schema_problem=unreadable
    )
    assert unread["updates"] == {}
    assert "unreadable (RuntimeError: HTTP 503)" in str(
        unread["apps"]["finance_report/app"]["schema_held_reason"]
    )

    ok = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",), schema_problem=lambda *_a: ""
    )
    assert ok["updates"] == {"finance_report/app": "v0.2.47"}
    assert ok["apps"]["finance_report/app"]["schema_held_reason"] == ""


def test_sync_reads_the_manifest_of_the_release_commit_through_the_fetcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The default read is ``declared_schema_check_problem`` of the gate, on the file at the
    commit of the release tag, through ``manifest_fetcher``."""
    from common.deploy import schema_gate

    monkeypatch.setattr(
        pin_sync_bot,
        "declared_schema_check_problem",
        schema_gate.declared_schema_check_problem,
    )
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.46\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_kw: (SHA, {"v0.2.46": "1" * 40, "v0.2.47": SHA}),
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v3.1.22")
    urls: list[str] = []
    schema_check: dict[str, object] = {"image_repository": "", "metadata": "a:B"}

    def fetch(url: str) -> bytes:
        urls.append(url)
        return json.dumps(
            {
                "schema_version": 3,
                "service": "finance_report/app",
                "checks": [],
                "schema_check": schema_check,
            }
        ).encode()

    held = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",), manifest_fetcher=fetch
    )
    assert held["updates"] == {}
    assert urls and urls[0].endswith(f"/{SHA}/runtime-hooks.manifest.json")
    assert "image_repository" in str(
        held["apps"]["finance_report/app"]["schema_held_reason"]
    )

    schema_check["image_repository"] = "ghcr.io/example/finance_report-backend"
    passed = pin_sync_bot.sync_app_releases(
        tmp_path, services=("finance_report/app",), manifest_fetcher=fetch
    )
    assert passed["updates"] == {"finance_report/app": "v0.2.47"}
    assert passed["apps"]["finance_report/app"]["schema_held_reason"] == ""


def test_check_canary_sdk_ci_verified_checks_runs_and_ghcr_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2373 Slice 2: Canary release_line upgrades verify GitHub CI check-runs + GHCR digest."""
    from common.tests.test_stage_records import _Raw

    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    good_digest = "sha256:" + "d" * 64

    def _ok_open(_req, timeout=0):
        return _Raw(
            json.dumps(
                {
                    "check_runs": [
                        {"name": "ci", "status": "completed", "conclusion": "success"}
                    ]
                }
            ).encode()
        )

    ok, detail = pin_sync_bot.check_canary_sdk_ci_verified(
        "todo_v4_16/app",
        "v4.16.9",
        "a" * 40,
        opener=_ok_open,
        resolve_digest=lambda *_a: good_digest,
    )
    assert ok is True
    assert "GHCR digest verified" in detail

    def _red_open(_req, timeout=0):
        return _Raw(
            json.dumps(
                {
                    "check_runs": [
                        {
                            "name": "canary-build",
                            "status": "completed",
                            "conclusion": "failure",
                        }
                    ]
                }
            ).encode()
        )

    ok_red, detail_red = pin_sync_bot.check_canary_sdk_ci_verified(
        "todo_v4_16/app",
        "v4.16.9",
        "a" * 40,
        opener=_red_open,
        resolve_digest=lambda *_a: good_digest,
    )
    assert ok_red is False
    assert "canary-build" in detail_red

    ok_missing, detail_missing = pin_sync_bot.check_canary_sdk_ci_verified(
        "todo_v4_16/app",
        "v4.16.9",
        "a" * 40,
        opener=_ok_open,
        resolve_digest=lambda *_a: None,
    )
    assert ok_missing is False
    assert "no digest" in detail_missing
