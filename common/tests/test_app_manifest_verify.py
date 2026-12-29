"""#1822: CI runs the real ``verify_app_manifests`` on each App stack, not a stub.

``test_deploy_v2.py`` stubs the verifier to ``{}``, so release v3.1.148 reached staging with
``CONFIGURATION_SHA256: missing``. These tests call the real verifier. The release manifests
come from the committed stack copies (a copy is the projection of the release manifests), so
the tests need no network.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from common.core.constants import DETACHED_APPS
from common.deploy import app_manifest_verify as verify
from common.deploy.app_contract import APP_UPSTREAM_MANIFESTS, service_stack_manifest
from common.deploy.instance_names import load_app_rows

ROOT = Path(__file__).resolve().parents[2]
# A release tag for each App row: the verifier refuses an App with no tag. A Canary row
# gets the first release of its line; a test that asserts a tag names it here.
TAGS = {
    "finance_report/app": "v0.2.95",
    "truealpha/app": "v0.2.139",
    **{
        f"{row.id}/app": f"{row.release_line}.0"
        for row in load_app_rows()
        if row.release_line
    },
    "todo_v4_16/app": "v4.16.9",
}
SETS = {"pinned": TAGS, "production": TAGS}


def _fetcher(url: str) -> bytes:
    for entries in APP_UPSTREAM_MANIFESTS.values():
        for service_id, path in entries:
            tag = TAGS.get(service_id.split("/")[0] + "/app", "")
            if tag and f"/{tag}/{path}" in url:
                return (ROOT / service_stack_manifest(service_id)).read_bytes()
    for entries in APP_UPSTREAM_MANIFESTS.values():
        for service_id, path in entries:
            if url.endswith("/" + path):
                return (ROOT / service_stack_manifest(service_id)).read_bytes()
    raise SystemExit(f"404 {url}")


def _reader(*, drop: str = ""):
    def read(_ref: str, path: str) -> str:
        text = (ROOT / path).read_text(encoding="utf-8")
        if drop and path.endswith("env.manifest.json"):
            data = json.loads(text)
            data["fields"] = [f for f in data["fields"] if f["env"] != drop]
            text = json.dumps(data)
        return text

    return read


def test_the_real_verifier_passes_the_committed_copies() -> None:
    assert (
        verify.verify_all(SETS, root=ROOT, fetcher=_fetcher, contract_reader=_reader())
        == []
    )


def test_a_manifest_copy_without_configuration_sha256_fails_all_three_stacks() -> None:
    """The v3.1.148 escape: the stack copy lacks a field that the release requires."""
    problems = verify.verify_all(
        {"pinned": TAGS},
        root=ROOT,
        fetcher=_fetcher,
        contract_reader=_reader(drop="CONFIGURATION_SHA256"),
    )
    for service in verify.VERIFIED_SERVICES:
        assert any(
            p.startswith(f"pinned {service}@") and "CONFIGURATION_SHA256: missing" in p
            for p in problems
        ), service


def test_each_service_runs_with_staging_and_prod_never_production(monkeypatch) -> None:
    calls: list[tuple[str, str, str, str]] = []

    def spy(service, **kw):
        calls.append((service, kw["source_sha"], kw["deploy_type"], kw["iac_ref"]))
        return {service: "template"}

    assert verify.verify_all(SETS, verifier=spy, fetcher=_fetcher) == []
    assert sorted(calls) == sorted(
        (svc, TAGS[svc.split("/")[0] + "/app"], dt, "HEAD")
        for svc in verify.VERIFIED_SERVICES
        for dt in ("staging", "prod")
    )


def test_pinned_and_production_tags_are_both_verified() -> None:
    seen: list[str] = []

    def spy(service, **kw):
        seen.append(kw["source_sha"])
        return {service: "t"}

    sets = {
        "pinned": TAGS,
        "production": {
            **TAGS,
            "finance_report/app": "v0.2.80",
            "truealpha/app": "v0.2.120",
            "todo_v4_16/app": "v4.16.8",
        },
    }
    assert verify.verify_all(sets, verifier=spy, fetcher=_fetcher) == []
    assert {"v0.2.139", "v4.16.9", "v0.2.120", "v4.16.8"} <= set(seen)
    # A detached App: no source to verify against.
    assert not {"v0.2.95", "v0.2.80"} & set(seen)


def test_a_missing_tag_and_an_empty_render_are_problems() -> None:
    problems = verify.verify_all(
        {"production": {"truealpha/app": "v0.2.80"}},
        verifier=lambda service, **kw: {},
        fetcher=_fetcher,
    )
    assert "production todo_v4_18/app: no App release tag" in problems
    assert any("the verifier rendered no template" in p for p in problems)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _repo_with_marker(tmp_path: Path, tag: str = "v0.2.80") -> Path:
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness/repos.yaml").write_text(
        "repositories:\n  - id: truealpha\n    role: external-application\n"
        f"    release_tag: {tag}\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "x")
    return tmp_path


def test_production_tags_come_from_repos_yaml_at_the_newest_marker(tmp_path) -> None:
    root = _repo_with_marker(tmp_path, "v0.2.80")
    _git(root, "tag", "production/v3.1.9")
    (root / "harness/repos.yaml").write_text(
        (root / "harness/repos.yaml").read_text().replace("v0.2.80", "v0.2.99")
    )
    _git(root, "commit", "-qam", "bump")
    _git(root, "tag", "production/v3.1.10")
    assert verify.production_app_tags(root) == {"truealpha/app": "v0.2.99"}
    _git(root, "tag", "-d", "production/v3.1.10")
    assert verify.production_app_tags(root) == {"truealpha/app": "v0.2.80"}


def test_no_production_marker_is_an_error_not_an_empty_set(tmp_path) -> None:
    root = _repo_with_marker(tmp_path)
    with pytest.raises(ValueError, match="no production/v"):
        verify.production_app_tags(root)


def test_main_fails_when_production_tags_are_unreadable(tmp_path, capsys) -> None:
    root = _repo_with_marker(tmp_path)
    assert verify.main([], root=root) == 1
    assert "no production/v" in capsys.readouterr().out


def test_infra_ci_runs_the_check_in_harness_check_after_fetching_the_markers() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra-ci.yml").read_text())
    steps = workflow["jobs"]["harness-check"]["steps"]
    names = [s.get("name", "") for s in steps]
    fetch = next(s for s in steps if s.get("name") == "Fetch the production markers")
    verify_step = next(
        s for s in steps if s.get("name") == "Verify App manifest sync and render"
    )
    assert "refs/tags/production/*" in fetch["run"]
    assert names.index(fetch["name"]) < names.index(verify_step["name"])
    assert "tools/app_manifest_sync.py --check" in verify_step["run"]
    assert "tools/app_manifest_verify.py" in verify_step["run"]
    shard_run = next(
        s
        for s in workflow["jobs"]["test-unit-shard"]["steps"]
        if s.get("name") == "Run infra unit tests"
    )
    assert "tools/app_manifest_verify.py" not in shard_run["run"]


def test_a_system_exit_of_the_fetch_is_a_problem_not_a_crash() -> None:
    def dead(_url: str) -> bytes:
        raise SystemExit("fetching failed: HTTP Error 503")

    problems = verify.verify_all({"pinned": TAGS}, root=ROOT, fetcher=dead)
    expected = len(verify.VERIFIED_SERVICES) * len(verify.VERIFIED_DEPLOY_TYPES)
    assert len(problems) == expected and all("503" in p for p in problems)


def test_the_check_derives_services_from_apps_yaml_and_covers_both_deploy_types() -> (
    None
):
    from common.deploy.instance_names import load_app_rows

    expected = tuple(
        f"{row.id}/{service}"
        for row in load_app_rows()
        if row.id not in DETACHED_APPS
        for service in row.services
    )
    assert verify.VERIFIED_SERVICES == expected
    assert DETACHED_APPS == {"finance_report"}
    assert "todo_v4_16/app" in verify.VERIFIED_SERVICES
    assert verify.VERIFIED_DEPLOY_TYPES == ("staging", "prod")


def test_production_set_skips_service_absent_from_production_apps_yaml(
    tmp_path: Path,
) -> None:
    """#2239 Slice 5: staging-only App missing in production marker does not fail prod check."""
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness/apps.yaml").write_text(
        "schema_version: 1\napps:\n  - id: finance_report\n", encoding="utf-8"
    )
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "prod marker")
    _git(tmp_path, "tag", "production/v3.9.0")

    sample_tags = {"finance_report/app": "v0.2.80"}
    problems = verify.verify_all(
        {"production": sample_tags},
        root=tmp_path,
        verifier=lambda service, **kw: {service: "ok"},
        fetcher=_fetcher,
    )
    assert problems == []
    pinned_problems = verify.verify_all(
        {"pinned": sample_tags},
        root=tmp_path,
        verifier=lambda service, **kw: {service: "ok"},
        fetcher=_fetcher,
    )
    assert "pinned truealpha/app: no App release tag" in pinned_problems


def test_an_unreadable_apps_yaml_at_the_marker_is_could_not_read_not_no_release_tag(
    tmp_path: Path,
) -> None:
    """#2519 (run 50419810427): a failed read of harness/apps.yaml at the production marker
    (a lazy blob fetch that stalled for 5 minutes) was taken for "the App is in production",
    so the check printed "no App release tag" about an App that production does not have."""
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness/other.txt").write_text("x\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "prod marker without apps.yaml")
    _git(tmp_path, "tag", "production/v3.9.0")

    problems = verify.verify_all(
        {"production": {"finance_report/app": "v0.2.80"}},
        root=tmp_path,
        verifier=lambda service, **kw: {service: "ok"},
        fetcher=_fetcher,
    )
    assert problems, "an unreadable source is a failed check, never an empty one"
    assert not any("no App release tag" in p for p in problems), problems
    assert any(
        "could not read" in p and "harness/apps.yaml" in p and "production/v3.9.0" in p
        for p in problems
    ), problems


def test_production_set_skips_service_marked_not_yet_in_production_at_marker(
    tmp_path: Path,
) -> None:
    """Staging-only Canary lines (`not_yet_in_production = True` at prod marker) skip prod verification."""
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness/apps.yaml").write_text(
        "schema_version: 1\napps:\n  - id: finance_report\n  - id: todo_v4_17\n",
        encoding="utf-8",
    )
    deploy_py = tmp_path / "todo_v4_17" / "todo_v4_17" / "10.app" / "deploy.py"
    deploy_py.parent.mkdir(parents=True)
    deploy_py.write_text(
        "class AppDeployer(Deployer):\n    not_yet_in_production = True\n",
        encoding="utf-8",
    )
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "prod marker with staging-only canary")
    _git(tmp_path, "tag", "production/v4.10.23")

    verified_services: list[str] = []

    def spy(service, **kw):
        verified_services.append(service)
        return {service: "ok"}

    problems = verify.verify_all(
        {
            "production": {
                "finance_report/app": "v0.3.54",
                "truealpha/app": "v0.3.62",
                "todo_v4_16/app": "v4.16.16",
                "todo_v4_17/app": "v4.17.2",
            }
        },
        root=tmp_path,
        verifier=spy,
        fetcher=_fetcher,
    )
    assert problems == []
    assert "todo_v4_17/app" not in verified_services
    assert "todo_v4_16/app" in verified_services
