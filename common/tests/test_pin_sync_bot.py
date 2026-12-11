"""Unit tests for PR-bot App release and Canary SDK pin synchronization (#2193)."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import urllib.error
from pathlib import Path

import pytest

import common.deploy.pin_sync_bot as pin_sync_bot
import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy.canary_lines import canary_lines
from common.deploy.canary_pin import (
    CANARY_COMPOSE_RELS,
    CANARY_SLOTS_REL,
    CanaryImageMissing,
)

ROOT = Path(__file__).resolve().parents[2]


def _newest_line_version(root: Path) -> str:
    """The pin of the newest Canary line: the one pin that the SDK bot moves."""
    return canary_lines(root)[0].version


SHA = "a" * 40
_FAKE_COPY = "finance_report/finance_report/10.app/env.manifest.json"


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
    """Stub remote GitHub compare and SDK verification unless the test exercises them."""
    monkeypatch.setattr(
        pin_sync_bot, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    if "sdk" not in request.node.name.lower():
        monkeypatch.setattr(
            pin_sync_bot, "assert_app_sdk_version_verified", lambda *_a, **_kw: None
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


def test_sync_sdk_pins_never_moves_the_pin_down_and_skips_an_unpublished_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep current Canary SDK pin on older versions or unpublished images; raise on HTTP 5xx."""
    for rel in (CANARY_SLOTS_REL, *CANARY_COMPOSE_RELS):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    current = _newest_line_version(tmp_path)
    major, minor, patch = (int(part) for part in current.split("."))
    monkeypatch.setattr(pin_sync_bot, "APP_SOURCES", {})

    def no_runner(*_a, **_k):
        raise AssertionError("no git or gh call expected")

    older = f"{major}.{minor - 1 if minor else 0}.{patch}" if minor else "0.0.1"
    res = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=True,
        latest_sdk=older,
        verified_versions=set(),
        digest_resolver=lambda _v: pytest.fail("no lookup for an older release"),
        runner=no_runner,
    )
    assert res["needs_canary_bump"] is False

    def not_yet(version: str) -> str:
        raise CanaryImageMissing(version)

    res = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=True,
        latest_sdk=f"{major}.{minor}.{patch + 1}",
        verified_versions=set(),
        digest_resolver=not_yet,
        runner=no_runner,
    )
    assert res["needs_canary_bump"] is True
    assert res["canary_image_published"] is False and res["pr_created"] is False
    assert _newest_line_version(tmp_path) == current

    def server_error(version: str) -> str:
        raise urllib.error.HTTPError("u", 503, "unavailable", None, None)

    with pytest.raises(urllib.error.HTTPError):
        pin_sync_bot.sync_sdk_pins(
            tmp_path,
            create_pr=True,
            latest_sdk=f"{major}.{minor}.{patch + 1}",
            verified_versions=set(),
            digest_resolver=server_error,
            runner=no_runner,
        )


def test_sync_sdk_pins_skips_scan_when_bumping_and_passes_wanted_when_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read no stage record during a Canary bump; read the verdict of the target when current."""
    for rel in (CANARY_SLOTS_REL, *CANARY_COMPOSE_RELS):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    current = _newest_line_version(tmp_path)
    major, minor, patch = (int(part) for part in current.split("."))
    newer = f"{major}.{minor}.{patch + 1}"
    monkeypatch.setattr(
        pin_sync_bot,
        "APP_SOURCES",
        {"finance_report/app": "w/f", "truealpha/app": "w/t"},
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")

    def fail_if_scanned(*_a, **_kw):
        raise AssertionError("read_sdk_pin_verdicts must not be called during bump")

    monkeypatch.setattr(pin_sync_bot, "read_sdk_pin_verdicts", fail_if_scanned)
    res_bump = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=False,
        latest_sdk=newer,
        verified_versions=None,
    )
    assert res_bump["needs_canary_bump"] is True
    assert res_bump["canary_verified"] is False
    assert res_bump["held_apps"] == ["finance_report/app", "truealpha/app"]
    assert res_bump["eligible_apps"] == []

    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_verdicts(versions, **kw):
        calls.append((list(versions), kw))
        return {current: (True, "proved")}

    monkeypatch.setattr(pin_sync_bot, "read_sdk_pin_verdicts", fake_verdicts)
    res_match = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=False,
        latest_sdk=current,
        verified_versions=None,
    )
    wanted = ([current], {"repo": "wangzitian0/infra2", "repo_root": tmp_path})
    assert calls == [wanted]
    assert res_match["needs_canary_bump"] is False
    assert res_match["canary_verified"] is True
    assert res_match["held_apps"] == []
    assert res_match["eligible_apps"] == ["finance_report/app", "truealpha/app"]

    monkeypatch.setattr(
        pin_sync_bot,
        "read_sdk_pin_verdicts",
        lambda versions, **kw: (
            calls.append((list(versions), kw)) or {current: (False, "red")}
        ),
    )
    res_unverified = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=False,
        latest_sdk=current,
        verified_versions=None,
    )
    assert calls[-1] == wanted
    assert res_unverified["canary_verified"] is False
    assert res_unverified["held_apps"] == ["finance_report/app", "truealpha/app"]
    assert res_unverified["eligible_apps"] == []


def test_sync_sdk_pins_holds_app_prs_until_canary_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advance Canary image pin first and hold App bumps until Staging verifies the SDK."""
    for rel in (CANARY_SLOTS_REL, *CANARY_COMPOSE_RELS):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    current = _newest_line_version(tmp_path)
    major, minor, patch = (int(part) for part in current.split("."))
    target = f"{major}.{minor}.{patch + 1}"
    digest = "sha256:" + "b" * 64

    calls: list[list[str]] = []

    def _runner(cmd, **_kw):
        argv = [str(item) for item in cmd]
        calls.append(argv)
        if argv == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, stdout="deadbeef\n", stderr="")
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="https://github.com/wangzitian0/infra2/pull/1800\n",
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(
        pin_sync_bot,
        "APP_SOURCES",
        {"finance_report/app": "w/f", "truealpha/app": "w/t"},
    )
    resolved: list[str] = []
    res_held = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=True,
        latest_sdk=f"v{target}",
        verified_versions={current},
        digest_resolver=lambda version: resolved.append(version) or digest,
        runner=_runner,
    )
    assert res_held["needs_canary_bump"] is True
    assert res_held["current_canary_sdk"] == current
    assert res_held["canary_digest"] == digest
    assert res_held["canary_verified"] is False
    assert res_held["held_apps"] == ["finance_report/app", "truealpha/app"]
    assert res_held["pr_created"] is True and res_held["pr_number"] == 1800
    assert resolved == [target]
    for rel in CANARY_COMPOSE_RELS:
        assert f"infra2-canary-todo:v{target}@{digest}" in (tmp_path / rel).read_text()
    assert _newest_line_version(tmp_path) == target
    assert ["uv", "lock"] not in calls
    added = [argv for argv in calls if argv[:2] == ["git", "add"]]
    assert added and all(rel in added[0] for rel in CANARY_COMPOSE_RELS)

    res_ready = pin_sync_bot.sync_sdk_pins(
        tmp_path,
        create_pr=True,
        latest_sdk=target,
        verified_versions={current, target},
        digest_resolver=lambda _v: pytest.fail("no bump: no digest lookup"),
        runner=_runner,
    )
    assert res_ready["needs_canary_bump"] is False
    assert res_ready["canary_verified"] is True
    assert res_ready["held_apps"] == []
    assert res_ready["eligible_apps"] == ["finance_report/app", "truealpha/app"]
    assert res_ready["pr_created"] is False


def test_open_or_update_pr_shared_by_app_and_sdk_sync() -> None:
    """Verify both sync_app_releases and sync_sdk_pins delegate PR creation to _open_or_update_pr."""
    source_path = ROOT / "common" / "deploy" / "pin_sync_bot.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    callees: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in (
            "sync_app_releases",
            "sync_sdk_pins",
        ):
            callees[node.name] = {
                sub.func.id
                for sub in ast.walk(node)
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
            }
    assert "_open_or_update_pr" in callees["sync_app_releases"]
    assert "_open_or_update_pr" in callees["sync_sdk_pins"]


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
    """#2239 Slice 5: app_releases updates, release_line filtering, and sync_sdk_pins guard."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_15\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.15\n",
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
        "      todo_v4_15/app:\n"
        "        release_tag: v4.15.8\n",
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
    monkeypatch.setattr(pin_sync_bot, "APP_SOURCES", {"todo_v4_15/app": "example/sdk"})
    assert pin_sync_bot.update_repos_yaml_release_tags(
        tmp_path, {"todo_v4_15/app": "v4.15.9"}
    )
    assert "release_tag: v4.15.9" in repos_path.read_text(encoding="utf-8")

    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_k: (
            "sha-main",
            {"v4.15.9": "sha-4159", "v4.15.10": "sha-41510", "v4.16.0": "sha-4160"},
        ),
    )
    result = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path, services=("todo_v4_15/app",)
    )
    assert result["updates"] == {"todo_v4_15/app": "v4.15.10"}

    from common.deploy.canary_lines import CanaryLine

    monkeypatch.setattr(
        pin_sync_bot,
        "canary_lines",
        lambda *_a, **_k: (
            CanaryLine(
                line="4.15",
                version="4.15.10",
                service="todo_v4_15/app",
                instance="todo_v4_15",
                container_prefix="todo_v4_15-app",
                signal="todo-v4-15-app-http",
                is_app_path=True,
            ),
        ),
    )
    sdk_res = pin_sync_bot.sync_sdk_pins(
        repo_root=tmp_path, latest_sdk="v4.15.11", verified_versions={"4.15.11"}
    )
    assert sdk_res["needs_canary_bump"] is False


def test_sync_app_releases_holds_canary_tag_newer_than_uv_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Canary App release_line sync holds tags newer than infra2 uv.lock until uv.lock advances (Refs #2239)."""
    locked_ver = "4.99.1"
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_99\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.99\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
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
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(
        f'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "{locked_ver}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pin_sync_bot, "APP_SOURCES", {"todo_v4_99/app": "wangzitian0/infra2-sdk"}
    )
    monkeypatch.setattr(pin_sync_bot, "newest_release_tag", lambda **_kw: "v4.10.9")
    remote_tags = {"tag": "v4.99.2"}
    monkeypatch.setattr(
        pin_sync_bot,
        "_query_remote_app_refs",
        lambda *_a, **_k: (
            "sha-main",
            {"v4.99.0": "sha-0", remote_tags["tag"]: "sha-latest"},
        ),
    )

    held = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path, services=("todo_v4_99/app",)
    )
    assert held["updates"] == {}
    assert held["apps"]["todo_v4_99/app"]["needs_update"] is False
    held_reason = str(held["apps"]["todo_v4_99/app"]["sdk_held_reason"])
    assert "uv.lock" in held_reason and locked_ver in held_reason
    assert "::warning::" in capsys.readouterr().err

    remote_tags["tag"] = f"v{locked_ver}"
    matched = pin_sync_bot.sync_app_releases(
        repo_root=tmp_path, services=("todo_v4_99/app",)
    )
    assert matched["updates"] == {"todo_v4_99/app": f"v{locked_ver}"}
    assert matched["apps"]["todo_v4_99/app"]["sdk_held_reason"] == ""
