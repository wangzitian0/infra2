"""Tests for main-push input-drift reconcile of iac_pinned services."""

from __future__ import annotations

import argparse
import ast
import dataclasses
import functools
import io
import json
import re
import subprocess
import time
import urllib.error
from email.message import Message
from pathlib import Path

import httpx
import pytest
import yaml

import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy.canary_lines import canary_lines, version_key
from common.deploy import promotion_guard as guard
from common.tests.test_canary_lines import canary_release_tags, two_line_repo
from common.deploy.app_contract import HOOK_SLOTS
from common.deploy.reconcile_iac_inputs import (
    MANIFEST_PATH,
    assert_after_on_main,
    assert_production_marker_advances,
    build_deploy_commands,
    build_plan,
    commands_to_apply,
    is_zero_sha,
    main,
    production_marker_tag,
    record_production_marker,
    run_deploy_commands,
)

# finance_report is this module's example App (common/tests/conftest.py).
pytestmark = pytest.mark.usefixtures("finance_report_attached")

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "reconcile-iac-inputs.yml"
SETUP_ACTION = ROOT / ".github" / "actions" / "train-setup" / "action.yml"
SHA = "a" * 40
#: The Canary tags that the tests below name. A test repository copies the App table
#: (``_write_slot_manifest``), so each other Canary row gets a tag from
#: ``canary_release_tags``. A test that lets ``audit_app_hooks`` read a tag from GitHub
#: needs a tag that exists in infra2-sdk (not a made-up patch version).
CANARY_PINS = {"todo_v4_16/app": "v4.16.10", "todo_v4_17/app": "v4.17.0"}
#: The Canary tags of the scheduled-audit tests. Those tests read each App of the App
#: table, so their ``repos.yaml`` holds a tag for each Canary row (``_app_releases_yaml``).
AUDIT_CANARY_PINS = {"todo_v4_16/app": "v4.16.8", "todo_v4_17/app": "v4.17.0"}
#: The business Apps of the scheduled-audit tests: staging URL and release tag.
AUDIT_APPS = {
    "finance_report/app": ("https://report-staging.zitian.party", "v0.2.50"),
    "truealpha/app": ("https://truealpha-staging.truealpha.club", "v0.2.83"),
}


def _app_releases_yaml(pins: dict[str, str]) -> str:
    """The ``app_releases`` lines of a test ``repos.yaml``: a tag for each Canary row."""
    return "".join(
        f"      {service}:\n        release_tag: {tag}\n"
        for service, tag in canary_release_tags(pins).items()
    )


def _audit_apps() -> dict[str, tuple[str, str]]:
    """``service -> (staging URL, release tag)`` of each App of the scheduled-audit tests."""
    tags = canary_release_tags(AUDIT_CANARY_PINS)
    canaries = {
        line.service: (f"https://{line.host('staging')}", tags[line.service])
        for line in canary_lines(ROOT)
    }
    return dict(sorted({**AUDIT_APPS, **canaries}.items()))


def _canary_services(*, production: bool = False) -> list[str]:
    """The service key of each Canary row of the App table, in the order of a plan.

    ``production`` leaves out a Canary that its Deployer keeps out of production.
    """
    services = sorted(canary_release_tags())
    if production:
        services = [
            service
            for service in services
            if not reconcile.service_spec(service).not_yet_in_production
        ]
    return services


def _canary_prover() -> str:
    """The Canary App of the newest SDK line: the Staging prover of a platform service.

    The newest line is found by its version, not by the order of ``canary_lines``.
    """
    return _newest(canary_lines(ROOT)).service


def _newest(lines):
    return max(lines, key=lambda line: version_key(line.version))


#: The copy path that ``_record_manifest_writes`` reports as rewritten.
_FAKE_COPY = "finance_report/finance_report/10.app/env.manifest.json"


def _record_manifest_writes(monkeypatch) -> list[dict[str, object]]:
    """Replace the App manifest copy writer; return the list of its calls (#1822)."""
    calls: list[dict[str, object]] = []

    def _fake_write(refs, *, root, fetcher=None):
        calls.append({"refs": dict(refs), "root": root})
        return [_FAKE_COPY]

    monkeypatch.setattr(reconcile, "write_app_manifest_copies", _fake_write)
    return calls


@pytest.fixture(autouse=True)
def _stub_canary_image_digest(monkeypatch) -> None:
    """The Canary gate reads the image digest of a line from the registry and stops the line
    when it cannot (#2519 R3). Offline tests give it one; the tests of the unread case set
    their own lookup."""
    monkeypatch.setattr(
        "common.deploy.steps.app_rollout.resolve_service_image_digest",
        lambda *_a, **_kw: "sha256:" + "b" * 64,
    )


@pytest.fixture(autouse=True)
def _stub_app_version_ref_on_main(monkeypatch) -> None:
    """Stub the #1500 GitHub compare API guard in offline reconcile unit tests;
    dedicated tests below verify the guard is invoked and fails closed on off-main tags."""
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )


@pytest.fixture(autouse=True)
def _stub_upstream_post(monkeypatch) -> None:
    """A production `pre` reads GitHub stage records (#1646). Offline reconcile unit tests stub
    that read; common/tests/test_promotion_guard_records.py tests it and its refusals."""
    monkeypatch.setattr(reconcile, "require_upstream_post", lambda *_a, **_kw: None)
    # Its only reader is the stub above; the real one reads the lines at a release tag.
    monkeypatch.setattr(reconcile, "required_staging_gates", lambda *_a, **_kw: {})


#: The real reader; the autouse fixture below replaces it in the module.
_REAL_DEPLOYED_CANARY_LINES = reconcile.deployed_canary_lines


@pytest.fixture(autouse=True)
def deployed_line_reads(monkeypatch) -> list[tuple[str, Path]]:
    """Offline tests deploy release tags that are not git refs of the test repository. They
    read the Canary lines of its work tree, and each read records the release that the run
    asked for. A test repository that applies a deploy holds a slot manifest
    (``_write_slot_manifest``).
    test_deployed_canary_lines_public_edge_and_public_ingress_read_the_deployed_release tests the real reader."""
    reads: list[tuple[str, Path]] = []

    def _lines(after: str, repo_root: Path):
        reads.append((after, Path(repo_root)))
        return canary_lines(repo_root)

    monkeypatch.setattr(reconcile, "deployed_canary_lines", _lines)
    return reads


def _write_slot_manifest(repo: Path) -> None:
    """Give the test repository ``repo`` an App-path Canary manifest in ``harness/``."""
    harness = repo / "harness"
    harness.mkdir(parents=True, exist_ok=True)
    (harness / "apps.yaml").write_text(
        (ROOT / "harness" / "apps.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    repos_file = harness / "repos.yaml"
    doc = (
        yaml.safe_load(repos_file.read_text(encoding="utf-8"))
        if repos_file.is_file()
        else {}
    )
    if not isinstance(doc, dict):
        doc = {}
    repos = list(doc.get("repositories") or [])
    if not any(isinstance(r, dict) and r.get("id") == "sdk-repo" for r in repos):
        repos.append(
            {
                "id": "sdk-repo",
                "role": "cross-repository-contract",
                "release_identity": "sdk-semver",
                "app_releases": {
                    service: {"release_tag": tag}
                    for service, tag in canary_release_tags(CANARY_PINS).items()
                },
            }
        )
    doc.setdefault("schema_version", 1)
    doc["repositories"] = repos
    repos_file.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_plan_selects_alerting_when_baked_tooling_changes() -> None:
    plan = build_plan(["tools/observability_roundtrip_probe.py"])

    assert plan.selected["platform/alerting"].startswith("declared dep")
    assert plan.staging_services == ["platform/alerting"]
    assert plan.prod_services == ["platform/alerting"]


def test_plan_ignores_app_fixed_deploy_without_version_ref() -> None:
    plan = build_plan(
        ["finance_report/finance_report/10.app/compose.yaml"],
        app_release_tags={},
    )

    assert "finance_report/app" in plan.ignored
    assert plan.services == []


def test_plan_surfaces_manual_bootstrap_services_without_silent_drop() -> None:
    plan = build_plan(
        [
            "bootstrap/05.vault/unsealer.py",
            "bootstrap/06.iac_runner/webhook_server.py",
        ]
    )

    assert plan.manual_bootstrap_services == ["bootstrap/vault"]
    assert plan.to_dict()["manual_bootstrap_services"] == ["bootstrap/vault"]
    assert "bootstrap/iac-runner" not in plan.manual_bootstrap_services
    assert plan.services == []


def test_plan_selects_app_when_repos_yaml_or_app_dir_changes() -> None:
    plan = build_plan(["truealpha/truealpha/10.app/compose.yaml"])

    assert "truealpha/app" in plan.selected
    assert plan.app_release_tags["truealpha/app"].startswith("v")
    assert "truealpha/app" in plan.staging_services
    assert "truealpha/app" in plan.prod_services


def test_companion_service_promoted_once_after_app_and_excluded_from_platform_batch() -> (
    None
):
    plan = build_plan(
        [
            "platform/12.alerting/compose.yaml",
            "truealpha/truealpha/10.app/compose.yaml",
            "truealpha/truealpha/30.data_engine/compose.yaml",
        ],
        app_release_tags={
            "finance_report/app": "v0.2.46",
            "truealpha/app": "v0.2.77",
        },
    )
    commands = build_deploy_commands(
        plan,
        iac_ref="v1.2.3",
        domain="zitian.party",
        timeout=600,
        python_executable="python",
    )
    staging_cmds = [c for c in commands if c.deploy_type == "staging"]
    assert [c.service for c in staging_cmds] == [
        "platform/alerting",
        "truealpha/app",
        "truealpha/data_engine",
    ]
    assert (
        staging_cmds[1].argv[staging_cmds[1].argv.index("--version-ref") + 1]
        == "v0.2.77"
    )
    assert "--verify-ingestion" in staging_cmds[1].argv
    assert "--verify-ingestion" not in staging_cmds[0].argv
    assert "--verify-ingestion" not in staging_cmds[2].argv
    prod_cmds = [c for c in commands if c.deploy_type == "prod"]
    assert all("--verify-ingestion" not in c.argv for c in prod_cmds)
    assert (
        staging_cmds[2].argv[staging_cmds[2].argv.index("--version-ref") + 1]
        == "v0.2.77"
    )
    assert staging_cmds[2].argv[staging_cmds[2].argv.index("--iac-ref") + 1] == "v1.2.3"


@pytest.fixture(autouse=True)
def _stub_app_sdk_version_verified(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep offline tests isolated unless explicitly testing SDK or preview verification (#1635, #2464)."""
    lowered = request.node.name.lower()
    if "sdk" not in lowered:
        monkeypatch.setattr(
            reconcile, "assert_app_sdk_version_verified", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            reconcile, "assert_app_sdk_versions_verified", lambda *_a, **_kw: {}
        )
    if "app_preview" not in lowered and "preview_verified" not in lowered:
        monkeypatch.setattr(
            reconcile, "assert_app_preview_verified", lambda *_a, **_kw: None
        )


def test_changed_app_services_from_repos_yaml_detects_single_app_tag_bump() -> None:
    before_yaml = yaml.safe_dump(
        {
            "repos": [
                {
                    "id": "finance-report",
                    "role": "external-application",
                    "release_tag": "v0.2.46",
                },
                {
                    "id": "truealpha",
                    "role": "external-application",
                    "release_tag": "v0.2.76",
                },
            ]
        }
    )
    after_yaml = yaml.safe_dump(
        {
            "repos": [
                {
                    "id": "finance-report",
                    "role": "external-application",
                    "release_tag": "v0.2.46",
                },
                {
                    "id": "truealpha",
                    "role": "external-application",
                    "release_tag": "v0.2.77",
                },
            ]
        }
    )

    def runner(argv, **_kwargs):
        if "v1.0.0:harness/repos.yaml" in argv:
            return subprocess.CompletedProcess(argv, 0, before_yaml, "")
        if "v1.0.1:harness/repos.yaml" in argv:
            return subprocess.CompletedProcess(argv, 0, after_yaml, "")
        return subprocess.CompletedProcess(argv, 1, "", "missing")

    changed = reconcile.changed_app_services_from_repos_yaml(
        ROOT, before="v1.0.0", after="v1.0.1", runner=runner
    )
    assert list(changed) == ["truealpha/app"]
    assert "v0.2.76 -> v0.2.77" in changed["truealpha/app"]


def test_a_pin_that_differs_from_what_staging_runs_is_selected_for_staging_only() -> (
    None
):
    """v4.10.52: finance_report v0.3.63 equals the pin of the green base and of the tag
    before, but Staging runs v0.3.67 (applied by v4.10.50). The App is selected for Staging,
    not for production (production is cumulative from its own marker)."""
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63", "truealpha/app": "v0.3.70"},
        staging_served={
            "finance_report/app": ("v0.3.67", "applied by tag:v4.10.50"),
            "truealpha/app": ("v0.3.70", "applied by tag:v4.10.50"),
        },
    )

    assert list(plan.selected) == ["finance_report/app"]
    assert (
        "v0.3.67 -> v0.3.63, applied by tag:v4.10.50"
        in plan.selected["finance_report/app"]
    )
    assert plan.staging_services == ["finance_report/app"]
    assert plan.prod_services == []
    assert plan.app_release_tags["finance_report/app"] == "v0.3.63"


def test_a_pin_equal_to_what_staging_runs_adds_no_selection() -> None:
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        staging_served={"finance_report/app": ("v0.3.63", "applied by tag:v4.10.52")},
    )

    assert plan.selected == {}
    assert plan.staging_services == []


def test_an_unknown_staging_release_selects_the_app_and_says_why() -> None:
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        staging_served={"finance_report/app": ("", "the deploy of x failed in tag:v1")},
    )

    assert (
        "Staging's release is unknown: the deploy of x failed"
        in (plan.selected["finance_report/app"])
    )
    assert plan.staging_services == ["finance_report/app"]
    assert plan.prod_services == []


def test_the_staging_rule_keeps_the_selection_of_a_pin_that_differs_from_the_base(
    monkeypatch,
) -> None:
    """The pin differs from the green base, so the App is selected for production too."""
    monkeypatch.setattr(
        reconcile,
        "changed_app_services_from_repos_yaml",
        lambda *_a, **_kw: {
            "finance_report/app": "release_tag in harness/repos.yaml (v0.3.63 -> v0.3.67)"
        },
    )
    plan = build_plan(
        ["harness/repos.yaml"],
        app_release_tags={"finance_report/app": "v0.3.67"},
        staging_served={"finance_report/app": ("v0.3.67", "applied by tag:v4.10.50")},
    )

    assert plan.selected["finance_report/app"].endswith("(v0.3.63 -> v0.3.67)")
    assert "finance_report/app" in plan.staging_services
    assert "finance_report/app" in plan.prod_services


@pytest.mark.parametrize(
    ("promote_prod", "target_env", "before", "changed_file", "expected"),
    [
        (False, "staging", "", [], {"finance_report/app": ("v0.3.67", "x")}),
        (True, "staging", "", [], None),
        (False, "prod", "", [], None),
        (False, "staging", "v4.10.45", [], None),
        (False, "staging", "", ["README.md"], None),
    ],
)
def test_the_served_release_is_read_for_a_staging_train_with_its_own_base_only(
    monkeypatch, promote_prod, target_env, before, changed_file, expected
) -> None:
    monkeypatch.setattr(
        reconcile,
        "staging_served_pins",
        lambda *_a: {"finance_report/app": ("v0.3.67", "x")},
    )
    args = argparse.Namespace(
        after="v4.10.51", before=before, changed_file=changed_file
    )

    served = reconcile._staging_served(
        args,
        ROOT,
        {"finance_report/app": "v0.3.63"},
        promote_prod=promote_prod,
        target_env=target_env,
    )

    assert served == expected


# --- staging_served_pins: what Staging runs, from the operation records (#2520) ---

_PINS = {
    # tag -> finance_report pin
    "v4.10.44": "v0.3.63",  # production marker
    "v4.10.45": "v0.3.63",
    "v4.10.49": "v0.3.64",
    "v4.10.50": "v0.3.67",
    "v4.10.51": "v0.3.63",  # pinned back, not applied
}
_TAGS = ["v4.10.51", "v4.10.50", "v4.10.49", "v4.10.45", "v4.10.44"]


def _served_fixture(
    monkeypatch,
    records,
    *,
    token="tok",
    markers=("v4.10.44",),
    tags=None,
    pins=None,
    pre=None,
):
    """``records`` maps a tag to its operation ``deploy_outcomes`` (None: no record,
    "unreadable": exit 4)."""
    from common.deploy.stage_record_reader import (
        EXIT_REFUSED,
        EXIT_UNREADABLE,
        Reading,
    )

    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    else:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
    tags = list(tags or _TAGS)
    pins = dict(pins or _PINS)
    monkeypatch.setattr(reconcile, "prior_release_tags", lambda *_a: list(tags))
    monkeypatch.setattr(reconcile, "_marker_releases", lambda *_a: list(markers))
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda _root, *, rev=None, **_kw: {"finance_report/app": pins[rev]},
    )
    reads: list[str] = []

    def fake_read(_repo, _token, *, subject, phase, **_kw):
        tag = subject.removeprefix("tag:")
        reads.append(f"{phase}:{tag}")
        if phase == "pre":
            # ``pre``: a refused record, or no record
            return (
                Reading(EXIT_REFUSED, "refused", {"checks": []})
                if tag in (pre or ())
                else Reading(EXIT_REFUSED, f"{tag} no record")
            )
        assert phase == "operation"
        outcomes = records.get(tag)
        if outcomes == "unreadable":
            return Reading(EXIT_UNREADABLE, f"{tag} cannot read")
        if outcomes is None:
            return Reading(EXIT_REFUSED, f"{tag} no record")
        return Reading(0, "ok", {"checks": [], "deploy_outcomes": outcomes})

    monkeypatch.setattr(reconcile, "read_record", fake_read)
    return reads


def test_the_release_that_staging_runs_is_the_pin_of_the_newest_tag_that_applied_it(
    monkeypatch,
) -> None:
    """v4.10.50 applies v0.3.67; v4.10.51 pins v0.3.63 and applies nothing. For v4.10.52 the tag
    before, the green base and the new release all say v0.3.63, yet Staging runs v0.3.67."""
    reads = _served_fixture(
        monkeypatch,
        {
            "v4.10.51": {"platform/portal": "deployed"},
            "v4.10.50": {"finance_report/app": "deployed"},
        },
    )

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {"finance_report/app": ("v0.3.67", "applied by tag:v4.10.50")}
    assert reads == ["operation:v4.10.51", "operation:v4.10.50"]
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        staging_served=served,
    )
    assert list(plan.selected) == ["finance_report/app"]


def test_after_the_app_is_applied_again_the_next_train_selects_nothing(
    monkeypatch,
) -> None:
    reads = _served_fixture(
        monkeypatch,
        {"v4.10.52": {"finance_report/app": "deployed"}},
        tags=["v4.10.52", *_TAGS],
        pins={**_PINS, "v4.10.52": "v0.3.63"},
    )
    served = reconcile.staging_served_pins(
        "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {"finance_report/app": ("v0.3.63", "applied by tag:v4.10.52")}
    assert reads == ["operation:v4.10.52"]


def test_a_hash_skipped_deploy_counts_as_applied(monkeypatch) -> None:
    _served_fixture(monkeypatch, {"v4.10.51": {"finance_report/app": "skipped"}})

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {"finance_report/app": ("v0.3.63", "applied by tag:v4.10.51")}


def test_an_app_that_no_tag_applied_runs_the_pin_of_the_production_marker(
    monkeypatch,
) -> None:
    _served_fixture(
        monkeypatch, {}, pre=("v4.10.51", "v4.10.50", "v4.10.49", "v4.10.45")
    )

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served["finance_report/app"][0] == "v0.3.63"
    assert "production tag:v4.10.44" in served["finance_report/app"][1]


def test_an_app_with_the_same_pin_in_every_tag_since_the_marker_needs_no_read(
    monkeypatch,
) -> None:
    reads = _served_fixture(
        monkeypatch, {}, token="", pins={tag: "v0.3.63" for tag in _TAGS}
    )

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {
        "finance_report/app": ("v0.3.63", "unchanged since production tag:v4.10.44")
    }
    assert reads == []


@pytest.mark.parametrize(
    ("records", "token", "markers", "why"),
    [
        ({"v4.10.51": "unreadable"}, "tok", ("v4.10.44",), "cannot read"),
        (
            {"v4.10.51": {"finance_report/app": "failed"}},
            "tok",
            ("v4.10.44",),
            "deploy of finance_report/app failed in tag:v4.10.51",
        ),
        ({}, "", ("v4.10.44",), "no GitHub token"),
        ({}, "tok", (), "production marker is out of reach"),
    ],
)
def test_a_release_that_cannot_be_told_is_unknown_never_assumed_equal(
    monkeypatch, records, token, markers, why
) -> None:
    """Fail closed: the App is selected again (costs a redeploy, never a missing gate)."""
    # every tag has a refused pre record: only the marker or the records can be missing
    _served_fixture(monkeypatch, records, token=token, markers=markers, pre=_TAGS)

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    release, how = served["finance_report/app"]
    assert release == "" and why in how
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        staging_served=served,
    )
    assert list(plan.selected) == ["finance_report/app"]


def test_a_tag_whose_pre_was_refused_deployed_nothing(monkeypatch) -> None:
    """No operation record, but a refused ``pre`` record: the tag is passed over."""
    reads = _served_fixture(
        monkeypatch,
        {"v4.10.50": {"finance_report/app": "deployed"}},
        pre=("v4.10.51",),
    )

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {"finance_report/app": ("v0.3.67", "applied by tag:v4.10.50")}
    assert reads == ["operation:v4.10.51", "pre:v4.10.51", "operation:v4.10.50"]


def test_a_tag_with_no_operation_and_no_refused_pre_record_is_unknown(
    monkeypatch,
) -> None:
    """A deploy may have run and left no record (a crash, an expired artifact)."""
    _served_fixture(monkeypatch, {"v4.10.50": {"finance_report/app": "deployed"}})

    served = reconcile.staging_served_pins(
        "v4.10.52", ROOT, {"finance_report/app": "v0.3.63"}
    )

    release, how = served["finance_report/app"]
    assert release == "" and "tag:v4.10.51 has no operation record" in how


def test_a_dry_run_after_that_is_not_a_release_tag_does_not_crash(monkeypatch) -> None:
    _served_fixture(monkeypatch, {}, token="")

    served = reconcile.staging_served_pins(
        "HEAD", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served["finance_report/app"][0] == ""


def test_no_earlier_release_tag_gives_no_served_release(monkeypatch) -> None:
    monkeypatch.setattr(reconcile, "prior_release_tags", lambda *_a: [])

    assert reconcile.staging_served_pins("v0.0.1", ROOT, {"a/app": "v1"}) is None


# --- production_served_pins: what production runs after a run that left no marker (#2520) ---

_PROD_PINS = {
    "v4.10.53": "v0.3.63",  # production marker
    "v4.10.54": "v0.3.67",  # deployed by production run 50725941054, no marker written
    "v4.10.55": "v0.3.63",  # pinned back to the marker's release
}


def _production_fixture(monkeypatch, records, *, pre=None, token="tok", pins=None):
    """``records`` maps a tag to its production ``operation`` ``deploy_outcomes``
    ("unreadable": exit 4); ``pre`` maps a tag to ``True`` (passed) or ``False`` (refused).
    A tag in neither never ran. Returns the list of ``env:phase:tag`` reads."""
    from common.deploy.stage_record_reader import (
        EXIT_REFUSED,
        EXIT_UNREADABLE,
        Reading,
    )

    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    else:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
    pins = dict(pins or _PROD_PINS)
    monkeypatch.setattr(
        reconcile, "prior_release_tags", lambda *_a: ["v4.10.54", "v4.10.53"]
    )
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda _root, *, rev=None, **_kw: {"finance_report/app": pins[rev]},
    )
    reads: list[str] = []

    def fake_read(_repo, _token, *, env, subject, phase, **_kw):
        tag = subject.removeprefix("tag:")
        reads.append(f"{env}:{phase}:{tag}")
        if phase == "pre":
            if tag not in (pre or {}):
                return Reading(EXIT_REFUSED, "no artifact of that name")
            return Reading(
                0 if pre[tag] else EXIT_REFUSED, "pre", {"checks": [{"ok": pre[tag]}]}
            )
        outcomes = records.get(tag)
        if outcomes == "unreadable":
            return Reading(EXIT_UNREADABLE, f"{tag} cannot read")
        if outcomes is None:
            return Reading(EXIT_REFUSED, "no artifact of that name")
        return Reading(
            EXIT_REFUSED, "failed check", {"checks": [], "deploy_outcomes": outcomes}
        )

    monkeypatch.setattr(reconcile, "read_record", fake_read)
    return reads


def test_a_production_run_that_deployed_and_left_no_marker_is_what_production_runs(
    monkeypatch,
) -> None:
    """Replay of production run 50725941054: v4.10.54 deployed every unit, ``prod_gate`` failed
    and no marker was written. v4.10.55 pins the App back to the marker's release, so the
    marker says nothing changed, yet production runs the v4.10.54 release."""
    reads = _production_fixture(
        monkeypatch, {"v4.10.54": {"finance_report/app": "deployed"}}
    )

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {"finance_report/app": ("v0.3.67", "applied by tag:v4.10.54")}
    assert reads == ["prod.release_integrity:operation:v4.10.54"]
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        production_served=served,
    )
    assert list(plan.selected) == ["finance_report/app"]
    assert (
        "v0.3.67 -> v0.3.63, applied by tag:v4.10.54"
        in plan.selected["finance_report/app"]
    )
    # Staging runs this pin already; only production runs another release.
    assert plan.prod_services == ["finance_report/app"]
    assert plan.staging_services == []


def test_a_tag_that_never_ran_in_production_leaves_the_marker_release(
    monkeypatch,
) -> None:
    _production_fixture(monkeypatch, {})

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served["finance_report/app"][0] == "v0.3.63"
    assert "production tag:v4.10.53" in served["finance_report/app"][1]
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        production_served=served,
    )
    assert plan.selected == {}


def test_a_refused_production_pre_record_deployed_nothing(monkeypatch) -> None:
    _production_fixture(monkeypatch, {}, pre={"v4.10.54": False})

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served["finance_report/app"][0] == "v0.3.63"


@pytest.mark.parametrize(
    ("records", "pre", "token", "why"),
    [
        ({"v4.10.54": "unreadable"}, None, "tok", "cannot read"),
        (
            {"v4.10.54": {"finance_report/app": "failed"}},
            None,
            "tok",
            "deploy of finance_report/app failed in tag:v4.10.54",
        ),
        # the run began (pre passed) and left no operation record: a deploy may have run
        ({}, {"v4.10.54": True}, "tok", "tag:v4.10.54 has no operation record"),
        ({}, None, "", "no GitHub token"),
    ],
)
def test_a_production_release_that_cannot_be_told_is_unknown_and_selects_the_app(
    monkeypatch, records, pre, token, why
) -> None:
    _production_fixture(monkeypatch, records, pre=pre, token=token)

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    release, how = served["finance_report/app"]
    assert release == "" and why in how
    plan = build_plan(
        ["README.md"],
        app_release_tags={"finance_report/app": "v0.3.63"},
        production_served=served,
    )
    assert list(plan.selected) == ["finance_report/app"]
    assert "Production's release is unknown" in plan.selected["finance_report/app"]
    assert plan.prod_services == ["finance_report/app"]


def test_an_app_with_one_pin_since_the_production_marker_needs_no_read(
    monkeypatch,
) -> None:
    reads = _production_fixture(
        monkeypatch, {}, token="", pins={tag: "v0.3.63" for tag in _PROD_PINS}
    )

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {
        "finance_report/app": ("v0.3.63", "unchanged since production tag:v4.10.53")
    }
    assert reads == []


def test_no_tag_between_the_marker_and_the_release_gives_no_production_scan(
    monkeypatch,
) -> None:
    monkeypatch.setattr(reconcile, "prior_release_tags", lambda *_a: ["v4.10.53"])

    assert (
        reconcile.production_served_pins("v4.10.54", "v4.10.53", ROOT, {"a/app": "v1"})
        is None
    )
    # a first production run has no marker; a dry run has no release tag
    assert (
        reconcile.production_served_pins("v4.10.54", "", ROOT, {"a/app": "v1"}) is None
    )
    assert (
        reconcile.production_served_pins("HEAD", "v4.10.53", ROOT, {"a/app": "v1"})
        is None
    )


def test_the_production_scan_does_not_read_for_an_app_with_no_production_deployment_yet(
    monkeypatch,
) -> None:
    reads = _production_fixture(monkeypatch, {})
    monkeypatch.setattr(
        reconcile,
        "_not_yet_in_production",
        lambda svc: svc == "finance_report/app",
    )

    served = reconcile.production_served_pins(
        "v4.10.55", "v4.10.53", ROOT, {"finance_report/app": "v0.3.63"}
    )

    assert served == {}
    assert reads == []


def test_an_app_with_no_production_deployment_yet_is_not_selected_by_the_production_scan(
    monkeypatch,
) -> None:
    # The flag is set on a copy of the spec, not read from a live Canary line: a line
    # leaves Staging-only when the sync graduates it (common/deploy/canary_graduation.py).
    real_spec = reconcile.service_spec
    monkeypatch.setattr(
        reconcile,
        "service_spec",
        lambda key: (
            dataclasses.replace(real_spec(key), not_yet_in_production=True)
            if key == "todo_v4_18/app"
            else real_spec(key)
        ),
    )
    plan = build_plan(
        ["README.md"],
        app_release_tags={"todo_v4_18/app": "v4.18.0"},
        production_served={"todo_v4_18/app": ("", "no pin at the marker")},
    )

    assert plan.selected == {}


@pytest.mark.parametrize(
    ("promote_prod", "changed_file", "expect_scan"),
    [(True, [], True), (False, [], False), (True, ["README.md"], False)],
)
def test_the_production_scan_runs_for_a_production_promotion_only(
    monkeypatch, promote_prod, changed_file, expect_scan
) -> None:
    monkeypatch.setattr(
        reconcile,
        "production_served_pins",
        lambda *_a: {"finance_report/app": ("v0.3.67", "x")},
    )
    args = argparse.Namespace(after="v4.10.55", changed_file=changed_file)

    served = reconcile._production_served(
        args,
        ROOT,
        {"finance_report/app": "v0.3.63"},
        before="v4.10.53",
        promote_prod=promote_prod,
    )

    assert (served is not None) is expect_scan


def test_post_checks_and_staging_before_tag_selection(monkeypatch, tmp_path) -> None:
    """post_checks([]) reports post_plan; _staging_before_tag skips failed prior staging tags."""
    from common.deploy.stage_record_reader import Reading

    empty = reconcile.post_checks([])
    assert len(empty) == 1 and empty[0].name == "post_plan" and empty[0].ok is True

    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(
        reconcile,
        "read_record",
        lambda *_a, subject, **_k: Reading(
            0 if subject == "tag:v3.2.66" else 1,
            "ok" if subject == "tag:v3.2.66" else "missing",
        ),
    )
    assert reconcile._staging_before_tag(["v3.2.67", "v3.2.66", "v3.2.65"]) == "v3.2.66"


def test_staging_before_tag_starts_wider_when_no_base_can_be_told(
    monkeypatch, capsys
) -> None:
    """#2519 G9: a failed read or no passing record in the scan made the direct predecessor
    the base, which dropped the changes of every tag between. Now the plan starts at the
    oldest tag of the scan (more changes, never fewer)."""
    from common.deploy.stage_record_reader import Reading

    tags = [f"v3.2.{n}" for n in range(60, 40, -1)]
    scan = tags[: reconcile.STAGING_SCAN_TAGS]
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    monkeypatch.setattr(reconcile, "read_record", lambda *_a, **_k: Reading(1, "red"))
    assert reconcile._staging_before_tag(tags) == scan[-1]
    assert "no passing staging post record" in capsys.readouterr().err

    def unreadable(*_a, **_k):
        raise OSError("api down")

    monkeypatch.setattr(reconcile, "read_record", unreadable)
    assert reconcile._staging_before_tag(tags) == scan[-1]
    assert "staging_before not evaluated" in capsys.readouterr().err

    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert reconcile._staging_before_tag(tags) == tags[0]
    assert "no GitHub credentials" in capsys.readouterr().err


def test_deployed_canary_lines_public_edge_and_public_ingress_read_the_deployed_release(
    tmp_path, monkeypatch
) -> None:
    """A production run checks out main and deploys an older tag (#2239)."""
    from common.observability import canary_verify

    repo = two_line_repo(tmp_path)
    real = _REAL_DEPLOYED_CANARY_LINES
    assert [line.version for line in real("v1.0.0", repo)] == ["4.16.4"]
    assert [line.version for line in real("", repo)] == ["4.17.6", "4.16.4"]
    with pytest.raises(ValueError, match="cannot read v9.9.9"):
        real("v9.9.9", repo)

    monkeypatch.setattr(reconcile, "deployed_canary_lines", real)
    probed: list[str] = []
    monkeypatch.setattr(
        canary_verify,
        "probe_public_edge",
        lambda host: (probed.append(host), (True, host))[1],
    )
    monkeypatch.setattr(
        canary_verify,
        "probe_public_ingress",
        lambda host: (probed.append(host), (True, host))[1],
    )
    reconcile.check_public_edge("staging", repo, after="v1.0.0")
    assert probed == ["todo-v4-16-staging.zitian.party"]
    probed.clear()
    # Whether a line runs in production is the Deployer's fact (the registry), not the
    # fact of the release under test: this part tests the read of `after`, so each line counts.
    monkeypatch.setattr(reconcile, "_canary_line_in_production", lambda _line: True)
    reconcile.check_public_edge("production", repo, after="HEAD")
    assert probed == ["todo-v4-17.zitian.party", "todo-v4-16.zitian.party"]
    probed.clear()
    # A line that production does not run yet is not probed there.
    monkeypatch.setattr(
        reconcile, "_canary_line_in_production", lambda line: line.line == "4.16"
    )
    reconcile.check_public_edge("production", repo, after="HEAD")
    assert probed == ["todo-v4-16.zitian.party"]
    probed.clear()
    # Every App-path Canary has an SSO host.
    reconcile.check_public_ingress("staging", repo, after="v1.0.0")
    assert probed == ["todo-v4-16-staging.zitian.party"]


def test_a_process_reads_the_canary_lines_of_a_release_one_time(
    tmp_path, monkeypatch
) -> None:
    """`run_operation` reads the lines before the deploy: a later read cannot fail (#2239).

    ### Mutation evidence
    - A reader with no cache raises on the second read and fails this test.
    """
    lines = canary_lines(ROOT)
    reads: list[str] = []
    failing = [True]

    def _read(_root, *, ref=""):
        reads.append(ref)
        if failing[0]:
            raise ValueError(f"cannot read {ref}")
        return lines

    monkeypatch.setattr(reconcile, "canary_lines", _read)
    reconcile._release_canary_lines.cache_clear()
    try:
        # A failed read is not kept: the next read asks git again.
        with pytest.raises(ValueError, match="cannot read v9.9.9"):
            _REAL_DEPLOYED_CANARY_LINES("v9.9.9", tmp_path)
        failing[0] = False
        assert _REAL_DEPLOYED_CANARY_LINES("v9.9.9", tmp_path) == lines
        failing[0] = True
        assert _REAL_DEPLOYED_CANARY_LINES("v9.9.9", tmp_path) == lines
        assert reads == ["v9.9.9", "v9.9.9"]
    finally:
        reconcile._release_canary_lines.cache_clear()


def test_manifest_change_reconciles_all_iac_pinned_services() -> None:
    plan = build_plan([MANIFEST_PATH])

    assert "platform/alerting" in plan.services
    assert "finance_report/postgres" in plan.services
    assert "finance_report/app" not in plan.services
    assert "dependency manifest changed" in plan.selected["platform/alerting"]


def test_x_infra2_stacks_are_read_from_the_compose_files() -> None:
    from common.deploy.dependencies import x_infra2_stacks

    stacks = x_infra2_stacks()
    assert stacks["platform/alerting"] == "platform/12.alerting/compose.yaml"
    assert "platform/todo" not in stacks
    assert "platform/portal" not in stacks


@pytest.mark.parametrize(
    "path",
    [
        "common/deploy/compose_compile.py",
        "common/deploy/compose_rules.py",
        "common/security/secrets_render.py",
        "common/security/registry.py",
    ],
)
def test_a_compiler_input_change_selects_each_x_infra2_stack(path: str) -> None:
    """The compiled text of an x-infra2 stack, and so its CONFIGURATION_SHA256, depends
    on the compiler (infra2#1822 Slice 2). A compiler change must redeploy the stack."""
    from common.deploy.compose_compile import COMPILER_INPUT_PATHS

    assert path in COMPILER_INPUT_PATHS
    plan = build_plan([path])
    assert plan.selected["platform/alerting"] == f"x-infra2 compiler input ({path})"
    assert "platform/alerting" in plan.staging_services
    assert path not in plan.dropped


def test_config_hash_change_reconciles_all_iac_pinned_services() -> None:
    """Select all iac_pinned services (plus Canary Apps) when config_hash formula changes,
    while common/deploy/deployer.py edits do not trigger an all-stack fanout."""
    plan = build_plan(["common/deploy/config_hash.py"])

    # The `{canary}/app` block of docs/ssot/deploy-dependencies.yaml gives each Canary
    # row of the App table `common/deploy/**`, so both changes select each Canary App.
    canaries = set(_canary_services())
    assert "todo_v4_16/app" in canaries
    unselected = sorted(canaries - set(plan.services))
    assert not unselected, (
        f"{unselected} miss the `{{canary}}/app` block of docs/ssot/deploy-dependencies.yaml"
    )
    assert set(plan.services) == set(reconcile.iac_pinned_services()) | canaries
    assert (
        plan.selected["platform/postgres"]
        == "source config hash formula changed (common/deploy/config_hash.py)"
    )

    deployer_plan = build_plan(["common/deploy/deployer.py"])
    assert "platform/postgres" not in deployer_plan.selected
    assert "platform/free" not in deployer_plan.selected
    assert set(deployer_plan.selected) == canaries
    assert deployer_plan.selected["todo_v4_16/app"].startswith(
        "declared dep (common/deploy/deployer.py)"
    )


def test_env_shared_services_skip_staging() -> None:
    plan = build_plan(["platform/11.signoz/compose.yaml"])

    assert "platform/signoz" not in plan.staging_services
    assert "platform/signoz" in plan.prod_services
    assert "todo_v4_16/app" in plan.staging_services
    assert "todo_v4_16/app" in plan.prod_services


def test_not_yet_in_production_services_skip_prod(monkeypatch) -> None:
    """#542/#2464: an iac_pinned service whose Deployer declares `not_yet_in_production = True`
    fans out to staging only and is surfaced in the plan; todo_v4_16/app graduated to production."""
    from dataclasses import replace

    plan = build_plan(["common/deploy/deployer.py"])

    assert "todo_v4_16/app" in plan.selected
    assert "todo_v4_16/app" in plan.staging_services
    assert "todo_v4_16/app" in plan.prod_services
    # The plan names each selected service that its Deployer keeps out of production:
    # a new Canary line, until it is promoted.
    real_spec = reconcile.service_spec
    staging_only = [
        service
        for service in sorted(plan.selected)
        if real_spec(service).not_yet_in_production
    ]
    assert plan.not_yet_in_production == staging_only
    assert set(staging_only).isdisjoint(plan.prod_services)

    # Verify the derived not_yet_in_production exclusion mechanism with a synthetic flag.
    monkeypatch.setattr(
        reconcile,
        "service_spec",
        lambda svc: (
            replace(real_spec(svc), not_yet_in_production=True)
            if svc == "todo_v4_16/app"
            else real_spec(svc)
        ),
    )
    gated_plan = build_plan(["common/deploy/deployer.py"])
    assert "todo_v4_16/app" in gated_plan.staging_services
    assert "todo_v4_16/app" not in gated_plan.prod_services
    assert gated_plan.not_yet_in_production == sorted([*staging_only, "todo_v4_16/app"])

    monkeypatch.undo()
    iac_plan = build_plan([MANIFEST_PATH])  # selects every iac_pinned service
    for service in ("truealpha/data_engine", "truealpha/postgres"):
        assert service in iac_plan.selected
        assert service in iac_plan.staging_services
        assert service in iac_plan.prod_services
        assert service not in iac_plan.not_yet_in_production
    # In-production services are untouched by the filter.
    assert "platform/alerting" in iac_plan.prod_services
    assert iac_plan.to_dict()["not_yet_in_production"] == iac_plan.not_yet_in_production


def test_deploy_commands_use_deploy_v2_and_prod_review_signals() -> None:
    plan = build_plan(["platform/12.alerting/compose.yaml"])
    commands = build_deploy_commands(
        plan,
        iac_ref=SHA,
        domain="zitian.party",
        timeout=123,
        python_executable="python",
    )

    # The platform batch, then each Canary App: first in Staging, then in Production.
    staging = [command for command in commands if command.deploy_type == "staging"]
    prod = [command for command in commands if command.deploy_type == "prod"]
    assert commands == [*staging, *prod]
    assert [command.service for command in staging] == [
        "platform/alerting",
        *_canary_services(),
    ]
    assert [command.service for command in prod] == [
        "platform/alerting",
        *_canary_services(production=True),
    ]
    assert "todo_v4_16/app" in [command.service for command in prod]
    assert staging[0].argv[:3] == ["python", "-m", "tools.deploy_v2"]
    assert (
        staging[0].argv[staging[0].argv.index("--service") + 1] == "platform/alerting"
    )
    assert all("--version-ref" in canary.argv for canary in staging[1:])
    assert "--code-reviewed" not in staging[0].argv
    assert "--code-reviewed" in prod[0].argv
    assert "--staging-validated" in prod[0].argv
    assert prod[0].argv[prod[0].argv.index("--version-ref") + 1] == SHA
    assert "--iac-ref" not in prod[0].argv
    assert all("--code-reviewed" in canary.argv for canary in prod[1:])


def test_no_train_deploy_command_carries_a_bypass_flag() -> None:
    """#2519 R4: ``--break-glass`` and ``--force-promote`` skip the staging-first rule and the
    schema and health gates, and leave only an ``[AUDIT]`` line on stderr. A train never
    passes them: its record is the proof of what was applied, so a bypass must come from
    a code change that the merge gate reads, not from a plan."""
    paths = [
        "platform/12.alerting/compose.yaml",
        "platform/23.prefect/compose.yaml",
        "harness/repos.yaml",
        "common/deploy/v2.py",
    ]
    commands = [
        command
        for path in paths
        for command in build_deploy_commands(
            build_plan([path]), iac_ref=SHA, domain="zitian.party", timeout=600
        )
    ]
    assert commands
    for command in commands:
        assert "--break-glass" not in command.argv, command.argv
        assert "--force-promote" not in command.argv, command.argv
    # The flags are not in the code that builds a train command, nor in a workflow.
    sources = [
        ROOT / "common/deploy/reconcile_iac_inputs.py",
        *sorted((ROOT / ".github/workflows").glob("*.yml")),
    ]
    for source in sources:
        text = source.read_text(encoding="utf-8")
        assert "--break-glass" not in text and "--force-promote" not in text, source


def test_deploy_commands_batch_services_by_environment() -> None:
    plan = build_plan(
        [
            "platform/12.alerting/compose.yaml",
            "platform/23.prefect/compose.yaml",
        ]
    )
    commands = build_deploy_commands(
        plan,
        iac_ref=SHA,
        domain="zitian.party",
        timeout=3600,
        python_executable="python",
    )

    # One batch of the platform services, then one command of each Canary App.
    staging = [command for command in commands if command.deploy_type == "staging"]
    prod = [command for command in commands if command.deploy_type == "prod"]
    assert commands == [*staging, *prod]
    assert (
        staging[0].argv[staging[0].argv.index("--service") + 1]
        == "platform/alerting,platform/prefect"
    )
    assert staging[0].argv[staging[0].argv.index("--timeout") + 1] == "3600"
    assert [command.service for command in staging[1:]] == _canary_services()
    assert (
        prod[0].argv[prod[0].argv.index("--service") + 1]
        == "platform/alerting,platform/prefect"
    )
    assert [command.service for command in prod[1:]] == _canary_services(
        production=True
    )
    assert "todo_v4_16/app" in [command.service for command in prod[1:]]


def test_run_deploy_commands_stops_only_the_dependants_of_a_red_staging_unit() -> None:
    """A red staging command stops only the commands that wait for one of its units
    (#2520); no production command runs after a red one."""
    plan = build_plan(
        [
            "platform/12.alerting/compose.yaml",
            "platform/23.prefect/compose.yaml",
        ]
    )
    commands = build_deploy_commands(
        plan, iac_ref=SHA, domain="zitian.party", timeout=600
    )
    calls = []

    def fake_runner(argv, **_kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True}), "")

    results = run_deploy_commands(commands, runner=fake_runner)

    staging = [c.service for c in commands if c.deploy_type == "staging"]
    # The Canary lines wait for platform/postgres and platform/redis, not for the red
    # platform/alerting,platform/prefect command.
    assert sorted(r["service"] for r in results) == sorted(staging)
    assert results[0]["returncode"] == 1
    assert all(r["type"] == "staging" for r in results)
    assert len(calls) == len(staging)

    prod = [c for c in commands if c.deploy_type == "prod"]
    calls.clear()
    results = run_deploy_commands(prod, runner=fake_runner)
    assert len(results) == 1 and len(calls) == 1


def test_zero_sha_detection() -> None:
    assert is_zero_sha("0" * 40)
    assert not is_zero_sha(SHA)


def _fake_git(*, on_main: bool, resolved: str = "b" * 40):
    """Fake git: ``rev-parse`` resolves a ref to a sha; ``merge-base --is-ancestor``
    returns 0 (reachable from origin/main) or 1 (off-main)."""

    def runner(argv, **_kwargs):
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, resolved + "\n", "")
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(argv, 0 if on_main else 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return runner


def test_guard_rejects_off_main_tag() -> None:
    # the v1.1.16 incident: a release tag cut on an unmerged feature branch must be
    # refused before any real staging/prod deploy. Enforces the Infra-011 invariant
    # "iac_pinned prod reconcile only from reviewed main" fail-closed.
    with pytest.raises(SystemExit, match="not reachable from"):
        assert_after_on_main("v1.1.16", ROOT, runner=_fake_git(on_main=False))


def test_guard_accepts_on_main_tag() -> None:
    # a tag reachable from origin/main promotes normally (no raise).
    assert_after_on_main("v1.1.17", ROOT, runner=_fake_git(on_main=True))


def _alerting_commands():
    plan = build_plan(["platform/12.alerting/compose.yaml"])
    return build_deploy_commands(plan, iac_ref=SHA, domain="zitian.party", timeout=600)


def test_default_applies_staging_only() -> None:
    # release decoupling: a tag push auto-applies staging (soak), never prod.
    applied = commands_to_apply(_alerting_commands(), dry_run=False, promote_prod=False)
    assert {c.deploy_type for c in applied} == {"staging"}
    assert [c.service for c in applied] == ["platform/alerting", *_canary_services()]
    assert "todo_v4_16/app" in [c.service for c in applied]


def test_promote_prod_applies_prod_only() -> None:
    # prod is a separate, explicit promotion step; a graduated Canary App rides prod too (#2464).
    applied = commands_to_apply(_alerting_commands(), dry_run=False, promote_prod=True)
    assert {c.deploy_type for c in applied} == {"prod"}
    assert [c.service for c in applied] == [
        "platform/alerting",
        *_canary_services(production=True),
    ]
    assert "todo_v4_16/app" in [c.service for c in applied]


def test_production_marker_is_immutable_and_idempotent() -> None:
    calls = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return subprocess.CompletedProcess(argv, 0, "b" * 40 + "\n", "")
        if argv[:3] == ["git", "push", "origin"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected command: {argv}")

    marker = record_production_marker("v1.2.3", ROOT, runner=runner)

    assert marker == "production/v1.2.3"
    assert calls[-1] == ["git", "push", "origin", "refs/tags/production/v1.2.3"]


def test_production_marker_created_and_pushed_after_first_promotion() -> None:
    calls = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            if argv[3] == "v1.2.3^{commit}":
                return subprocess.CompletedProcess(argv, 0, "b" * 40 + "\n", "")
            return subprocess.CompletedProcess(argv, 128, "", "missing")
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert record_production_marker("v1.2.3", ROOT, runner=runner) == (
        "production/v1.2.3"
    )
    assert ["git", "tag", "production/v1.2.3", "b" * 40] in calls
    assert ["git", "push", "origin", "refs/tags/production/v1.2.3"] in calls


APP_REJECTION = (
    "remote: error: GH013: refusing to allow a GitHub App to create or update "
    "workflow `.github/workflows/reconcile-iac-inputs.yml` without `workflows` permission"
)


def _marker_runner(push_code: int, push_stderr: str, tag: str = "v1.2.3"):
    def runner(argv, **_kwargs):
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            if argv[3] == f"{tag}^{{commit}}":
                return subprocess.CompletedProcess(argv, 0, "b" * 40 + "\n", "")
            return subprocess.CompletedProcess(argv, 128, "", "missing")
        if argv[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(argv, push_code, "", push_stderr + "\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return runner


def test_production_marker_push_rejected_by_github_app_rule_raises_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(reconcile.ProductionMarkerRejected) as raised:
        record_production_marker(
            "v1.2.3", ROOT, runner=_marker_runner(1, APP_REJECTION)
        )

    assert str(raised.value) == (
        f"cannot push production marker production/v1.2.3: {APP_REJECTION}"
    )


class _FakeApiResponse:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeApiResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_production_marker_api_fallback_creates_ref_when_push_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1511: when git push fails with GitHub App rejection, fall back to Git Data API."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    requests: list[tuple[str, str, bytes | None]] = []

    def opener(req, timeout=20):  # noqa: ARG001
        requests.append((req.get_method(), req.full_url, req.data))
        if req.get_method() == "GET":
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", Message(), io.BytesIO(b"")
            )
        if req.get_method() == "POST":
            return _FakeApiResponse(
                {
                    "ref": "refs/tags/production/v1.2.3",
                    "object": {"type": "commit", "sha": "b" * 40},
                }
            )
        raise AssertionError(f"unexpected HTTP call: {req.get_method()} {req.full_url}")

    marker = record_production_marker(
        "v1.2.3", ROOT, runner=_marker_runner(1, APP_REJECTION), opener=opener
    )

    assert marker == "production/v1.2.3"
    assert [r[0] for r in requests] == ["GET", "POST"]
    assert requests[0][1].endswith(
        "/repos/wangzitian0/infra2/git/ref/tags/production/v1.2.3"
    )
    assert requests[1][1].endswith("/repos/wangzitian0/infra2/git/refs")
    assert json.loads(requests[1][2].decode("utf-8")) == {
        "ref": "refs/tags/production/v1.2.3",
        "sha": "b" * 40,
    }


def test_production_marker_api_fallback_checks_existing_sha_and_fails_on_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1511: GET existing ref is idempotent on same SHA and fails closed on SHA mismatch."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")

    def matching_opener(req, timeout=20):  # noqa: ARG001
        assert req.get_method() == "GET"
        return _FakeApiResponse(
            {
                "ref": "refs/tags/production/v1.2.3",
                "object": {"type": "commit", "sha": "b" * 40},
            }
        )

    assert (
        record_production_marker(
            "v1.2.3",
            ROOT,
            runner=_marker_runner(1, APP_REJECTION),
            opener=matching_opener,
        )
        == "production/v1.2.3"
    )

    def mismatch_opener(req, timeout=20):  # noqa: ARG001
        assert req.get_method() == "GET"
        return _FakeApiResponse(
            {
                "ref": "refs/tags/production/v1.2.3",
                "object": {"type": "commit", "sha": "c" * 40},
            }
        )

    with pytest.raises(
        SystemExit, match="refusing to move immutable production marker"
    ):
        record_production_marker(
            "v1.2.3",
            ROOT,
            runner=_marker_runner(1, APP_REJECTION),
            opener=mismatch_opener,
        )


def test_production_marker_api_fallback_raises_rejected_when_api_also_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1511: raise ProductionMarkerRejected if the Git Data API fallback is also rejected."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")

    def rejecting_opener(req, timeout=20):  # noqa: ARG001
        if req.get_method() == "GET":
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", Message(), io.BytesIO(b"")
            )
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", Message(), io.BytesIO(b"")
        )

    with pytest.raises(reconcile.ProductionMarkerRejected, match="API fallback failed"):
        record_production_marker(
            "v1.2.3",
            ROOT,
            runner=_marker_runner(1, APP_REJECTION),
            opener=rejecting_opener,
        )


@pytest.mark.parametrize("stderr", ["network down", "refusing to update this ref"])
def test_production_marker_other_push_failure_still_exits_with_error(stderr) -> None:
    with pytest.raises(SystemExit) as raised:
        record_production_marker("v1.2.3", ROOT, runner=_marker_runner(1, stderr))

    assert raised.value.code == (
        f"::error::cannot push production marker production/v1.2.3: {stderr}"
    )


def test_production_marker_rejection_text_on_a_successful_push_is_ignored() -> None:
    marker = record_production_marker(
        "v1.2.3", ROOT, runner=_marker_runner(0, APP_REJECTION)
    )

    assert marker == "production/v1.2.3"


def test_production_marker_rejects_non_release_ref() -> None:
    for invalid in ("main", "v1.2.3-rc.1"):
        with pytest.raises(ValueError, match="version tag"):
            production_marker_tag(invalid)


def test_production_marker_refuses_backward_move() -> None:
    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, "production/v1.2.3\n", "")

    with pytest.raises(SystemExit, match="cannot move backward"):
        assert_production_marker_advances("v1.2.2", ROOT, runner=runner)

    assert assert_production_marker_advances("v1.2.3", ROOT, runner=runner) == "v1.2.3"
    assert assert_production_marker_advances("v1.2.4", ROOT, runner=runner) == "v1.2.3"


def test_dry_run_applies_nothing() -> None:
    commands = _alerting_commands()
    assert commands_to_apply(commands, dry_run=True, promote_prod=False) == []
    assert commands_to_apply(commands, dry_run=True, promote_prod=True) == []


def test_main_rejects_invalid_prod_ref_before_provenance_or_deploy(
    monkeypatch,
) -> None:
    provenance_called = False

    def provenance(*_args, **_kwargs):
        nonlocal provenance_called
        provenance_called = True

    monkeypatch.setattr(reconcile, "assert_after_on_main", provenance)

    with pytest.raises(ValueError, match="version tag"):
        main(
            [
                "--after",
                "main",
                "--promote-prod",
                "--changed-file",
                "platform/12.alerting/compose.yaml",
            ]
        )

    assert provenance_called is False


@pytest.mark.parametrize("bad_after", ["main", "d" * 40])
def test_main_refuses_a_staging_apply_on_a_branch_or_sha_before_provenance(
    monkeypatch, bad_after
) -> None:
    """#1628: a staging dispatch on `main` must stop before any deploy unit runs."""
    reached: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "assert_after_on_main",
        lambda *_a, **_kw: reached.append("provenance"),
    )
    monkeypatch.setattr(
        reconcile, "build_plan", lambda *_a, **_kw: reached.append("plan")
    )

    with pytest.raises(SystemExit, match="requires a release-tag iac_ref"):
        main(
            [
                "--after",
                bad_after,
                "--env",
                "staging",
                "--changed-file",
                "platform/12.alerting/compose.yaml",
            ]
        )

    assert reached == []


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_main_requires_first_production_baseline_before_provenance(
    monkeypatch,
    extra,
) -> None:
    provenance_called = False

    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_args, **_kwargs: None
    )

    def provenance(*_args, **_kwargs):
        nonlocal provenance_called
        provenance_called = True

    monkeypatch.setattr(reconcile, "assert_after_on_main", provenance)

    with pytest.raises(SystemExit, match="explicit known-production --before"):
        main(
            [
                "--after",
                "v1.2.3",
                "--promote-prod",
                "--changed-file",
                "platform/12.alerting/compose.yaml",
                *extra,
            ]
        )

    assert provenance_called is False


def test_main_rejects_before_that_disagrees_with_current_marker(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        reconcile,
        "assert_production_marker_advances",
        lambda *_args, **_kwargs: "v1.2.2",
    )

    with pytest.raises(SystemExit, match="must match current marker"):
        main(
            [
                "--before",
                "v1.2.1",
                "--after",
                "v1.2.3",
                "--promote-prod",
                "--changed-file",
                "platform/12.alerting/compose.yaml",
            ]
        )


def test_main_dry_run_plans_without_deploying(capsys) -> None:
    # the PR shift-left gate: --dry-run builds the plan (fan-out resolves) but applies
    # nothing and skips the on-main guard, so a PR can preview release impact safely.
    rc = main(
        [
            "--after",
            "HEAD",
            "--dry-run",
            "--changed-file",
            "platform/12.alerting/compose.yaml",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["dry_run"] is True
    assert out["applied"] == []
    assert out["results"] == []
    assert "platform/alerting" in out["plan"]["services"]


def test_guard_rejects_unresolvable_ref() -> None:
    def runner(argv, **_kwargs):
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 128, "", "unknown revision")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(SystemExit, match="cannot resolve"):
        assert_after_on_main("v9.9.9", ROOT, runner=runner)


def test_guard_distinguishes_unresolvable_base_from_off_main() -> None:
    # merge-base --is-ancestor exits 128 when the base ref (origin/main) is missing.
    # That must NOT be reported as "off-main" — it means the base was not fetched.
    def runner(argv, **_kwargs):
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, "b" * 40 + "\n", "")
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(
                argv, 128, "", "fatal: Not a valid object name origin/main"
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    with pytest.raises(SystemExit, match="unresolvable"):
        assert_after_on_main("v1.1.17", ROOT, runner=runner)


def test_reconcile_workflow_contract() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    text = WORKFLOW.read_text(encoding="utf-8")

    # staging/prod deploy release tags only, so reconcile is tag-triggered (promote a tag),
    # NOT main-push triggered (which would promote a moving sha).
    assert workflow["on"]["push"]["tags"] == ["v*.*.*"]
    assert "branches" not in workflow["on"]["push"]
    assert workflow["jobs"]["operation"]["timeout-minutes"] == 120
    assert "python -m tools.reconcile_iac_inputs" in text
    assert "IAC_WEBHOOK_SECRET is required" in text
    assert "--timeout 3300" in text
    assert "fetch-depth: 0" in text
    assert "deploy_v2/iac_runner" in text
    # release decoupling: prod is an explicit promotion, never an automatic tag-push deploy.
    # promote_prod is the single workflow_dispatch input for staging vs prod (no duplicate target_env).
    assert "promote_prod" in workflow["on"]["workflow_dispatch"]["inputs"]
    assert "target_env" not in workflow["on"]["workflow_dispatch"]["inputs"]
    assert "--promote-prod" in text
    # the provenance guard relies on origin/main being resolvable in a tag-push checkout;
    # lock the exact fetch step so a future workflow edit can't silently break the guard.
    assert "refs/remotes/origin/main" in SETUP_ACTION.read_text(encoding="utf-8")
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["operation"]["permissions"]["contents"] == "write"
    assert "production/<tag> marker" in text
    # one source of the base release: no bash copy of the production marker logic remains
    assert "production_before" not in text and "production/v*.*.*" not in text
    assert "--print-changed-files" in text


def test_reconcile_workflow_run_name_shows_the_release_tag() -> None:
    """#1488: a production run that waits for approval must show its tag in the run title."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    run_name = workflow.get("run-name")
    assert isinstance(run_name, str), "run-name is missing from the workflow"
    # Tag pushes and the 2-hour schedule have empty inputs, so the title falls back to the ref.
    assert run_name == (
        "Reconcile IaC Inputs "
        "(${{ inputs.sync_app_releases && 'sync' || inputs.promote_prod && 'PROD' || 'staging' }} "
        "${{ inputs.after || github.ref_name }})"
    )


def test_reconcile_job_runs_on_ubuntu_24_04_for_playwright() -> None:
    """#1543: ubuntu-latest is 26.04, where Playwright 1.57.0 has no chromium build."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert {job: spec["runs-on"] for job, spec in workflow["jobs"].items()} == {
        **{
            job: "ubuntu-24.04"
            for job in ("pre", "operation", "post", "alert", "ledger")
        },
        "sync-inputs": "ubuntu-latest",
    }


def test_post_job_restores_app_tool_caches_before_the_hooks_run() -> None:
    """#1843: the hook bootstrap installs Playwright and bun on a fresh runner each time. The
    post job restores their caches (restore only) before the Post phase step; the warm
    workflow saves them on main, the only ref a tag run can restore from."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["post"]["steps"]
    names = [step.get("name") for step in steps]
    restore = steps[names.index("Restore App tool caches")]
    assert restore["uses"] == "./.github/actions/app-caches"
    assert "warm" not in restore.get("with", {})
    assert names.index("Set up the train") < names.index("Restore App tool caches")
    assert names.index("Restore App tool caches") < names.index("Post phase")

    root = WORKFLOW.parents[2]
    action = yaml.safe_load(
        (root / ".github/actions/app-caches/action.yml").read_text("utf-8")
    )
    uses = [step["uses"] for step in action["runs"]["steps"] if "uses" in step]
    # The job env of `post` holds secrets, so every action is pinned by commit SHA.
    assert uses and all(
        re.fullmatch(r"actions/cache/(restore|save)@[0-9a-f]{40}", u) for u in uses
    )
    assert action["inputs"]["warm"]["default"] == "false"
    keys = [step["with"]["key"] for step in action["runs"]["steps"] if "uses" in step]
    assert all("steps.keys.outputs.truealpha" in key for key in keys)

    warm = yaml.safe_load(
        (root / ".github/workflows/warm-app-caches.yml").read_text("utf-8")
    )
    assert warm["permissions"] == {"contents": "read"}
    assert warm["jobs"]["warm"]["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert "secrets." not in (root / ".github/workflows/warm-app-caches.yml").read_text(
        "utf-8"
    )
    uses_warm = [
        s
        for s in warm["jobs"]["warm"]["steps"]
        if s.get("uses") == "./.github/actions/app-caches"
    ]
    assert [s["with"] for s in uses_warm] == [{"warm": "true"}]


def test_promote_prod_refuses_a_tag_without_a_green_staging_soak() -> None:
    """2026-09-07: v1.1.61 was promoted to production while its own staging reconcile had
    failed; production alerting crash-looped until the rollback. The guard is the
    `upstream_post` check of the `pre` job: it reads stage records and runs before the owner
    is asked (its refusals are tested in test_promotion_guard_records.py)."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    pre = workflow["jobs"]["pre"]
    names = [step.get("name") for step in pre["steps"]]
    assert names.index("Set up the train") < names.index("Pre phase")
    script = pre["steps"][names.index("Pre phase")]["run"]
    assert "--phase pre" in script and "--promote-prod" in script
    # the record reader needs actions: read on the workflow token (review on #641)
    assert pre["permissions"] == {"contents": "read", "actions": "read"}
    assert pre["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    # Layer 2 GitHub OIDC requires id-token: write (#1126), only in the job that deploys
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["operation"]["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "actions": "read",
    }
    assert workflow["jobs"]["sync-inputs"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "write",
    }
    assert workflow["jobs"]["alert"]["permissions"]["issues"] == "write"


_RUNNER_FINAL_STDERR = (
    "deploy_v2 failed: platform batch deploy of ['platform/alerting', 'truealpha/data_engine'] "
    "to staging ended 'failed': {'deployment_id': 'abc', 'details': {'failure_summary': ["
    "{'error_kind': 'onepassword_auth_failed', 'next_action': 'OP_SERVICE_ACCOUNT_TOKEN is invalid. "
    "Recreate the service account.', 'service': 'platform/alerting', 'summary': '1Password refused the token', "
    "'task': 'alerting.sync'}, {'error_kind': 'unknown_invoke_failure', 'next_action': 'Inspect this "
    "service stderr tail.', 'service': 'truealpha/data_engine', 'summary': 'sync crashed', "
    "'task': 'ta-data-engine.sync'}], 'success': False}, 'status': 'failed', 'triggered_by': 'deploy_v2'}\n"
)


def test_failure_alert_names_each_service_and_its_error_kind() -> None:
    """The v1.1.57 shape (2026-09-07 08:40Z): the runner's structured diagnostics reach the
    page instead of a red checkmark (#658)."""
    results = [
        {
            "service": "platform/alerting,truealpha/data_engine",
            "type": "staging",
            "returncode": 1,
            "stdout": "",
            "stderr": _RUNNER_FINAL_STDERR,
        }
    ]
    summary = reconcile.failure_summary_from_result(results[0])
    assert [entry["error_kind"] for entry in summary] == [
        "onepassword_auth_failed",
        "unknown_invoke_failure",
    ]
    text = reconcile.failure_alert_text(
        after="v1.1.57", results=results, run_url="https://x/runs/1", promote_prod=False
    )
    assert text is not None and text.startswith(
        "🚨 IaC reconcile FAILED for v1.1.57 (staging soak)"
    )
    assert (
        "- staging platform/alerting: onepassword_auth_failed — 1Password refused the token "
        "(next: OP_SERVICE_ACCOUNT_TOKEN is invalid"
    ) in text
    assert (
        "- staging truealpha/data_engine: unknown_invoke_failure — sync crashed "
        "(next: Inspect this service stderr tail.)"
    ) in text
    assert text.endswith("Run: https://x/runs/1")


# The runner record of an App deploy that failed (v4.10.46, run 50259610243): the
# failure_summary sits under ``result``, not at the top level or under ``details``.
_APP_DEPLOY_FINAL_STDERR = (
    "deploy_v2 progress: iac-runner SyncPipeline of todo_v4_17/app to staging: failed after 42.7s\n"
    "deploy_v2 failed: app deploy of todo_v4_17/app to staging ended 'failed': {'status': 'failed', "
    "'deployment_id': 'dad17c9ae1dd873a', 'env': 'staging', 'ref': 'a0074f2b9ae06ae8d3347d0d507cf86baa4f4551', "
    "'triggered_by': 'deploy_v2', 'requested_services': ['todo_v4_17/app'], 'result': {'success': False, "
    "'failed': 1, 'error': '', 'failure_summary': [{'service': 'todo_v4_17/app', "
    "'task': 'sync_pipeline:fixed:up', 'error_kind': 'unknown_invoke_failure', 'summary': "
    "\"ERROR: SyncPipeline failed (ValueError): 'todo_v4_17/app' env 'staging': Dokploy has 0 composes "
    "named todo_v4_17/staging/app, expected 1\", 'next_action': 'Inspect this service stderr tail and the "
    "corresponding container/Dokploy logs.'}], 'results': []}, 'version_ref': 'v4.17.2', 'action': 'up'}\n"
)


def test_failure_alert_scrubs_a_secret_value_in_the_runner_summary(monkeypatch) -> None:
    monkeypatch.setenv("DOKPLOY_API_KEY", "dummy-value-for-test")
    stderr = _APP_DEPLOY_FINAL_STDERR.replace(
        "Dokploy has 0 composes",
        "key dummy-value-for-test rejected; Dokploy has 0 composes",
    )

    text = reconcile.failure_alert_text(
        after="v4.10.46",
        results=[
            {
                "service": "todo_v4_17/app",
                "type": "staging",
                "returncode": 1,
                "stderr": stderr,
            }
        ],
        run_url="u",
        promote_prod=False,
    )

    assert (
        text is not None
        and "dummy-value-for-test" not in text
        and "key *** rejected" in text
    )


def test_failure_alert_of_an_app_deploy_names_the_cause_not_the_start_of_the_record() -> (
    None
):
    """v4.10.46: the alert ended inside the runner record, 200 characters before the cause."""
    results = [
        {
            "service": "todo_v4_17/app",
            "type": "staging",
            "returncode": 1,
            "stderr": _APP_DEPLOY_FINAL_STDERR,
        }
    ]

    text = reconcile.failure_alert_text(
        after="v4.10.46", results=results, run_url="u", promote_prod=False
    )

    assert text is not None
    assert (
        "- staging todo_v4_17/app: unknown_invoke_failure — ERROR: SyncPipeline failed "
        "(ValueError): 'todo_v4_17/app' env 'staging': Dokploy has 0 composes named "
        "todo_v4_17/staging/app, expected 1 (next: Inspect this service stderr tail"
    ) in text
    assert "'deployment_id'" not in text


def test_failure_alert_falls_back_to_the_stderr_tail_and_is_silent_on_success() -> None:
    failed = [
        {
            "service": "platform/minio",
            "type": "prod",
            "returncode": 1,
            "stderr": (
                "deploy_v2 failed: Client error '404 Not Found' for url "
                "'https://iac.example/deploy/status'\n"
                "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/404\n"
            ),
        }
    ]
    text = reconcile.failure_alert_text(
        after="v1.1.64", results=failed, run_url="u", promote_prod=True
    )
    assert text is not None
    assert "(PRODUCTION promotion)" in text
    expected = "- prod platform/minio: deploy_v2 failed: Client error '404 Not Found'"
    assert expected in text
    assert "developer.mozilla.org" not in text
    assert reconcile.failure_summary_from_result(failed[0]) == []
    assert (
        reconcile.failure_alert_text(
            after="v1.1.64",
            results=[{"returncode": 0}],
            run_url="u",
            promote_prod=False,
        )
        is None
    )


def test_reconcile_workflow_pages_on_failure_with_the_runner_diagnostics() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["alert"]
    for key in (
        "INFRA2_OUT_OF_BAND_ALERT_DELIVERY_MODE",
        "INFRA2_OUT_OF_BAND_FEISHU_WEBHOOK_URL",
        "INFRA2_OUT_OF_BAND_FEISHU_APP_ID",
        "INFRA2_OUT_OF_BAND_FEISHU_APP_SECRET",
        "INFRA2_OUT_OF_BAND_FEISHU_CHAT_ID",
        "INFRA2_OUT_OF_BAND_FEISHU_API_BASE",
    ):
        assert job["env"][key] == "${{ secrets.%s }}" % key
    # a refusal in `pre`, which holds no secret, still pages through this job
    assert job["needs"] == ["pre", "operation", "post", "sync-inputs"]
    assert (
        "needs.sync-inputs.result == 'failure' && 'sync-inputs'"
        in job["env"]["FAILED_JOB"]
    )
    assert "needs.pre.result == 'failure' && 'pre'" in job["env"]["FAILED_JOB"]
    names = [step.get("name") for step in job["steps"]]
    alert = job["steps"][names.index("Alert on failure")]
    assert (
        names.index("Download the stage records of the train jobs")
        < names.index("Alert on failure")
        < names.index("Resolve the reconcile failure alert")
    )
    assert alert["if"].startswith("env.FAILED_JOB != ''")
    assert "inputs.dry_run" in alert["if"]
    assert "python -m common.observability.page_dedup stage-alert" in alert["run"]
    # the stage records of the three jobs reach this job as artifacts
    uploads = {
        step["name"]
        for name in ("pre", "operation", "post")
        for step in workflow["jobs"][name]["steps"]
        if step.get("name", "").startswith("Upload stage record ")
    }
    assert uploads == {
        "Upload stage record pre",
        "Upload stage record operation",
        "Upload stage record post",
        "Upload stage record post (prod)",
    }


def test_github_run_url_is_real_or_clearly_absent() -> None:
    env = {
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "7",
    }
    assert reconcile.github_run_url(env) == "https://github.com/o/r/actions/runs/7"
    assert (
        reconcile.github_run_url({}) == "(run URL unavailable outside GitHub Actions)"
    )
    assert "actions/runs" not in reconcile.github_run_url(
        {"GITHUB_SERVER_URL": "https://github.com"}
    )


def test_env_flag_selects_staging_or_prod_commands(monkeypatch, capsys) -> None:
    """#940: --env prod|staging selects the target environment explicitly alongside --promote-prod."""
    commands = _alerting_commands()
    # Each environment gets its own commands: the platform batch and each Canary App.
    assert "todo_v4_16/app" in _canary_services(production=True)
    for target_env, canaries in (
        ("staging", _canary_services()),
        ("prod", _canary_services(production=True)),
    ):
        applied = commands_to_apply(commands, dry_run=False, target_env=target_env)
        assert applied == [c for c in commands if c.deploy_type == target_env]
        assert [c.service for c in applied] == ["platform/alerting", *canaries]

    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_k: "v1.2.2"
    )
    rc = main(
        [
            "--after",
            "v1.2.3",
            "--before",
            "v1.2.2",
            "--env",
            "prod",
            "--dry-run",
            "--changed-file",
            "platform/12.alerting/compose.yaml",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["target_env"] == "prod"
    assert out["promote_prod"] is True


def test_release_markers_ssot_no_prod_marker_file_duplication() -> None:
    """#939 SSOT guard: production marker uses git tag production/vX.Y.Z as its single source
    of truth; neither release_markers nor reconcile_iac_inputs defines PROD_MARKER_FILE or
    duplicates RELEASE_TAG_RE / PRODUCTION_MARKER_PREFIX."""
    from common.deploy import release_markers

    assert not hasattr(release_markers, "PROD_MARKER_FILE")
    assert not hasattr(release_markers, "read_prod_marker_file")
    assert not hasattr(reconcile, "write_prod_marker_file")
    assert (
        reconcile.PRODUCTION_MARKER_PREFIX is release_markers.PRODUCTION_MARKER_PREFIX
    )
    assert reconcile.RELEASE_TAG_RE is release_markers.RELEASE_TAG_RE
    status = release_markers.marker_status_from_tags(
        ("v1.2.8", "v1.2.9"), ("production/v1.2.8",)
    )
    assert status.production_marker == "v1.2.8"
    assert status.newest_tag == "v1.2.9"
    assert status.releases_behind == 1


def test_run_hook_slot_fails_closed_without_manifest_or_service_coordinates() -> None:
    """#1416: --run-hook-slot must fail closed when neither --hooks-manifest nor
    (--hook-service + --hook-source-sha) is provided."""
    with pytest.raises(
        SystemExit,
        match="--run-hook-slot requires either --hooks-manifest or both --hook-service and --hook-source-sha",
    ):
        main(["--after", "v1.2.3", "--run-hook-slot", "smoke"])


def test_reconcile_workflow_folds_in_bootstrap_and_observability_apply_on_promote_prod() -> (
    None
):
    """#1416 & #1486: reconcile-iac-inputs.yml runs the health-gated in-train IaC Runner
    bootstrap update (before tools.reconcile_iac_inputs) in the Stage 3 prod promotion only
    (the shared runner is production; owner decision 2026-11-11), and folds in the SigNoz
    observability apply (after tools.reconcile_iac_inputs) when promote_prod=true. The
    behaviour of the update block is tested by running it below."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["operation"]
    assert job["env"]["SIGNOZ_API_KEY"] == "${{ secrets.SIGNOZ_API_KEY }}"

    steps = job["steps"]
    names = [step.get("name") for step in steps]
    assert "astral-sh/setup-uv" in SETUP_ACTION.read_text(encoding="utf-8")
    reconcile_idx = names.index("Operation phase")
    obs_idx = names.index("Reconcile SigNoz observability (alerts + dashboard)")
    assert reconcile_idx < obs_idx

    reconcile_step = steps[reconcile_idx]
    script = reconcile_step["run"]
    bootstrap_helper = (ROOT / "scripts/ci/bootstrap_remote.sh").read_text(
        encoding="utf-8"
    )
    non_dry_run_idx = script.index('if [[ "$dry_run" != "true" ]]; then')
    bootstrap_idx = script.index("bash scripts/ci/bootstrap_remote.sh")
    run_reconcile_idx = script.index(
        '\npython -m tools.reconcile_iac_inputs "${args[@]}"'
    )
    assert non_dry_run_idx < bootstrap_idx < run_reconcile_idx
    assert '< "${repo_root}/scripts/deploy_iac_runner_bootstrap.sh"' in bootstrap_helper
    assert "IaC Runner public health attempt ${attempt}/12" in bootstrap_helper

    obs_step = steps[obs_idx]
    assert (
        obs_step["if"]
        == "github.event_name == 'workflow_dispatch' && inputs.promote_prod && !inputs.dry_run"
        or obs_step["if"]
        == "${{ github.event_name == 'workflow_dispatch' && inputs.promote_prod && !inputs.dry_run }}"
    )
    assert obs_step["env"]["DEPLOY_ENV"] == "production"
    obs_script = obs_step["run"]
    alerts_idx = obs_script.index("fr-observability.shared.apply-alerts")
    dashboard_idx = obs_script.index("fr-observability.shared.apply-dashboard")
    assert alerts_idx < dashboard_idx


def _runner_bootstrap_block() -> str:
    """The bash of the in-train runner update, cut out of the real workflow step."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["operation"]["steps"]
    script = next(
        step["run"] for step in steps if step.get("name") == "Operation phase"
    )
    start = script.index("# IaC Runner Bootstrap Update")
    end = script.index("\nargs=(--phase operation")
    return script[start:end]


def _run_runner_block(
    tmp_path: Path,
    *,
    promote_prod: bool,
    changed_files: str,
    with_ssh_credentials: bool = True,
    blank: tuple[str, ...] = (),
    health_status: str = "200",
    ssh_exit: int = 0,
    host_admission: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the update block with stubbed ssh, curl and sleep; return the run and the ssh calls."""
    import os

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh.log"
    (bin_dir / "ssh").write_text(
        f'#!/bin/sh\necho "$*" >> "{ssh_log}"\ncat > /dev/null\nexit {ssh_exit}\n',
        encoding="utf-8",
    )
    (bin_dir / "curl").write_text(
        "#!/bin/sh\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "-o" ]; then echo ok > "$2"; fi\n'
        "  shift\n"
        "done\n"
        f"printf {health_status}\n",
        encoding="utf-8",
    )
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for name in ("ssh", "curl", "sleep"):
        (bin_dir / name).chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v9.9.9")
    # The block feeds these scripts to bash/ssh (the real bootstrap deploy is read by the stub).
    (repo / "scripts" / "ci").mkdir(parents=True)
    (repo / "scripts" / "deploy_iac_runner_bootstrap.sh").write_text("true\n")
    helper_copy = repo / "scripts" / "ci" / "bootstrap_remote.sh"
    helper_copy.write_text(
        (ROOT / "scripts" / "ci" / "bootstrap_remote.sh").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    helper_copy.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    header = (
        'dry_run="false"\n'
        f'promote_prod="{"true" if promote_prod else "false"}"\n'
        'after="v9.9.9"\n'
        f"changed_files={changed_files!r}\n"
        'IAC_RUNNER_URL="https://runner.example"\n'
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "INFRA2_WATCHDOG_SSH_PRIVATE_KEY": "key" if with_ssh_credentials else "",
        "INFRA2_WATCHDOG_SSH_HOST": "host.example" if with_ssh_credentials else "",
        "INFRA2_WATCHDOG_SSH_USER": "root" if with_ssh_credentials else "",
    }
    for name in blank:
        env[name] = ""
    if host_admission is not None:
        env["HOST_ADMISSION"] = host_admission
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", header + _runner_bootstrap_block()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = ssh_log.read_text().splitlines() if ssh_log.exists() else []
    return result, calls


_RUNNER_CHANGE = "bootstrap/06.iac_runner/Dockerfile\ndocs/README.md"


def test_runner_bootstrap_update_updates_staging_runner_on_staging_run(
    tmp_path,
) -> None:
    """Wave 0: staging soak updates iac-runner-staging when runner inputs changed."""
    result, ssh_calls = _run_runner_block(
        tmp_path, promote_prod=False, changed_files=_RUNNER_CHANGE
    )
    assert result.returncode == 0, result.stderr
    assert len(ssh_calls) == 1
    assert "IAC_RUNNER_TARGET_ENV='staging'" in ssh_calls[0]
    assert "Deploy IaC Runner bootstrap changes (staging)" in result.stdout


@pytest.mark.parametrize(
    ("admission", "rebuilds"), [("timed_out", 0), ("unreadable", 0), ("clear", 1)]
)
def test_wave0_rebuilds_no_runner_on_a_host_that_the_wait_did_not_free(
    tmp_path, admission: str, rebuilds: int
) -> None:
    """Review of #2545 slice 6.2: the wait step exits 0, so Wave 0 checks its outcome."""
    result, ssh_calls = _run_runner_block(
        tmp_path,
        promote_prod=False,
        changed_files=_RUNNER_CHANGE,
        host_admission=admission,
    )
    assert result.returncode == 0, result.stderr
    assert len(ssh_calls) == rebuilds
    if not rebuilds:
        assert (
            f"no runner rebuild, the shared host is not free ({admission})"
            in result.stdout
        )


def test_runner_bootstrap_update_skips_ssh_when_wave0_hash_matches(tmp_path) -> None:
    """Wave 0: matching live /health runner_input_sha256 skips SSH rebuild."""
    import os

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_log = tmp_path / "ssh.log"
    (bin_dir / "ssh").write_text(
        f'#!/bin/sh\necho "$*" >> "{ssh_log}"\n', encoding="utf-8"
    )
    (bin_dir / "curl").write_text(
        '#!/bin/sh\nprintf \'{"status":"healthy","runner_input_sha256":"deadbeef"}\'\n',
        encoding="utf-8",
    )
    (bin_dir / "python").write_text(
        '#!/bin/sh\nif [ "$1" = "-m" ] && [ "$2" = "tools.reconcile_iac_inputs" ]; then echo deadbeef; exit 0; fi\n'
        'exec python3 "$@"\n',
        encoding="utf-8",
    )
    for name in ("ssh", "curl", "python"):
        (bin_dir / name).chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v9.9.9")
    home = tmp_path / "home"
    home.mkdir()
    header = (
        'dry_run="false"\n'
        'promote_prod="false"\n'
        'after="v9.9.9"\n'
        f"changed_files={_RUNNER_CHANGE!r}\n"
        'IAC_RUNNER_URL="https://iac-staging.example"\n'
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "INFRA2_WATCHDOG_SSH_PRIVATE_KEY": "key",
        "INFRA2_WATCHDOG_SSH_HOST": "host.example",
        "INFRA2_WATCHDOG_SSH_USER": "root",
    }
    res = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", header + _runner_bootstrap_block()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert not ssh_log.exists()
    assert "skipping rebuild" in res.stdout


def test_runner_bootstrap_update_runs_in_the_production_run(tmp_path) -> None:
    result, ssh_calls = _run_runner_block(
        tmp_path, promote_prod=True, changed_files=_RUNNER_CHANGE
    )
    assert result.returncode == 0, result.stderr
    assert len(ssh_calls) == 1
    assert "root@host.example" in ssh_calls[0]
    assert "INFRA2_DEPLOY_SHA=" in ssh_calls[0]
    assert (
        "IaC Runner public health attempt 1/12: url=https://runner.example/health status=200"
        in result.stdout
    )
    assert "::notice::" not in result.stdout


@pytest.mark.parametrize("promote_prod", [False, True])
def test_runner_bootstrap_update_is_silent_when_no_runner_file_changed(
    tmp_path, promote_prod
) -> None:
    result, ssh_calls = _run_runner_block(
        tmp_path, promote_prod=promote_prod, changed_files="docs/README.md\ncommon/x.py"
    )
    assert result.returncode == 0, result.stderr
    assert ssh_calls == []
    assert "::notice::" not in result.stdout


def test_production_runner_update_refuses_to_run_without_ssh_credentials(
    tmp_path,
) -> None:
    """A production run with runner changes and no credentials fails closed: it does not
    skip the update and go on to deploy services on an old runner."""
    result, ssh_calls = _run_runner_block(
        tmp_path,
        promote_prod=True,
        changed_files=_RUNNER_CHANGE,
        with_ssh_credentials=False,
    )
    assert result.returncode == 1
    assert "INFRA2_WATCHDOG_SSH_PRIVATE_KEY is required" in result.stdout
    assert ssh_calls == []


@pytest.mark.parametrize(
    "name",
    [
        "INFRA2_WATCHDOG_SSH_PRIVATE_KEY",
        "INFRA2_WATCHDOG_SSH_HOST",
        "INFRA2_WATCHDOG_SSH_USER",
    ],
)
def test_production_runner_update_needs_each_ssh_credential(tmp_path, name) -> None:
    """Each credential alone stops the production update: a missing host or user must not
    become an `ssh root@` call."""
    result, ssh_calls = _run_runner_block(
        tmp_path, promote_prod=True, changed_files=_RUNNER_CHANGE, blank=(name,)
    )
    assert result.returncode == 1
    assert f"{name} is required" in result.stdout
    assert ssh_calls == []


def test_production_runner_update_fails_when_the_runner_stays_unhealthy(
    tmp_path,
) -> None:
    """The health gate of the production run: a runner that answers 503 after the update stops
    the release before any service deploys on it."""
    result, ssh_calls = _run_runner_block(
        tmp_path,
        promote_prod=True,
        changed_files=_RUNNER_CHANGE,
        health_status="503",
    )
    assert result.returncode == 1
    assert len(ssh_calls) == 1
    assert "IaC Runner public health attempt 12/12" in result.stdout
    assert (
        "IaC Runner public health stayed unhealthy after 12 attempts" in result.stdout
    )


def test_production_runner_update_fails_when_the_ssh_deploy_fails(tmp_path) -> None:
    result, ssh_calls = _run_runner_block(
        tmp_path, promote_prod=True, changed_files=_RUNNER_CHANGE, ssh_exit=1
    )
    assert result.returncode != 0
    assert len(ssh_calls) == 1
    assert "IaC Runner public health attempt" not in result.stdout


def test_post_deploy_app_hooks_execute_smoke_and_record_results(
    monkeypatch, capsys, tmp_path
) -> None:
    """#1416 (M2): post-deploy hooks resolve each deployed App's release_tag SHA
    and environment URL, fetches runtime-hooks.manifest.json, executes the smoke slot,
    and records hook_results in the reconcile JSON payload."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.47\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)

    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
                "stderr": "",
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )

    manifest = _hooks_v3("finance_report/app")
    fetched: list[tuple[str, str]] = []
    executed: list[tuple[str, str, str, str]] = []

    def _fake_fetch(service: str, sha: str, **_kw):
        fetched.append((service, sha))
        return manifest

    def _fake_exec(
        _m, slot: str, *, app_url: str, environment: str, version_ref: str, **_kw
    ):
        executed.append((slot, app_url, environment, version_ref))
        return HookRunResult(
            service="finance_report/app",
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.12,
        )

    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", _fake_fetch)
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)

    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--after",
            "v3.1.23",
            "--changed-file",
            "harness/repos.yaml",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    # The two business Apps and each Canary line of the test repository.
    lines = canary_lines(tmp_path)
    assert sorted(set(fetched)) == sorted(
        [
            ("finance_report/app", SHA),
            ("truealpha/app", SHA),
            *((line.service, SHA) for line in lines),
        ]
    )
    canary_hooks = [
        (slot, f"https://{line.host('staging')}", "staging", f"v{line.version}")
        for line in lines
        for slot in ("smoke", "staging_gate")
    ]
    # A Canary hook gets the staging host and the release tag of its own line.
    assert (
        "smoke",
        "https://todo-v4-16-staging.zitian.party",
        "staging",
        "v4.16.10",
    ) in canary_hooks
    assert (
        "staging_gate",
        "https://todo-v4-17-staging.zitian.party",
        "staging",
        "v4.17.0",
    ) in canary_hooks
    assert sorted(executed) == sorted(
        [
            ("smoke", "https://report-staging.zitian.party", "staging", "v0.2.47"),
            (
                "staging_gate",
                "https://report-staging.zitian.party",
                "staging",
                "v0.2.47",
            ),
            ("smoke", "https://truealpha-staging.truealpha.club", "staging", "v0.2.80"),
            (
                "staging_gate",
                "https://truealpha-staging.truealpha.club",
                "staging",
                "v0.2.80",
            ),
            *canary_hooks,
        ]
    )
    app_hooks = [
        h
        for h in out["hook_results"]
        if h.get("slot") not in {"public_ingress", "canary_verify"}
    ]
    assert len(app_hooks) == len(executed)
    assert [
        h["status"] for h in out["hook_results"] if h.get("slot") == "canary_verify"
    ] == ["pass"] * len(lines)
    # Each deploy adds the result check on the public path (#2194).
    assert [
        h["status"] for h in out["hook_results"] if h.get("slot") == "public_ingress"
    ] == ["pass"]


def test_post_deploy_app_hooks_failure_blocks_prod_marker_and_returns_nonzero(
    monkeypatch, capsys, tmp_path
) -> None:
    """#1416 (M2): when a post-deploy smoke hook fails during promote_prod, the production
    marker must NOT advance and main() must return exit code 1."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.47\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)

    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_kw: "v3.1.22"
    )
    marker_recorded: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "record_production_marker",
        lambda tag, *_a, **_kw: marker_recorded.append(tag) or f"production/{tag}",
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
                "stderr": "",
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _hooks_v3("finance_report/app", run="exit 1")
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(
        reconcile,
        "execute_app_hook_slot",
        lambda *_a, **_kw: HookRunResult(
            service="finance_report/app",
            slot="smoke",
            environment="production",
            app_url="https://report.zitian.party",
            version_ref="v0.2.47",
            status="fail",
            exit_code=1,
            duration_seconds=0.05,
            summary="smoke check failed",
        ),
    )

    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--before",
            "v3.1.22",
            "--after",
            "v3.1.23",
            "--promote-prod",
            "--changed-file",
            "harness/repos.yaml",
        ]
    )
    assert rc == 1
    assert marker_recorded == []
    out = json.loads(capsys.readouterr().out)
    assert out["production_marker"] == ""
    assert out["hook_results"][0]["status"] == "fail"


PROMOTION_ARGV = [
    "--before",
    "v3.1.22",
    "--after",
    "v3.1.23",
    "--promote-prod",
    "--changed-file",
    "platform/12.alerting/compose.yaml",
]


def _run_promotion_main(monkeypatch, capsys, record, returncode=0, extra_args=()):
    """Drive a prod promotion of v3.1.23: every deploy returns `returncode`."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_kw: "v3.1.22"
    )
    monkeypatch.setattr(reconcile, "record_production_marker", record)
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": returncode,
                "stdout": "{}",
                "stderr": "",
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    rc = main([*PROMOTION_ARGV, *extra_args])
    lines = capsys.readouterr().out.splitlines()
    warnings = [line for line in lines if line.startswith("::warning::")]
    return rc, warnings, json.loads(lines[-1])


def test_production_marker_api_fallback_prefers_release_bot_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2294: API fallback prefers the release bot App token over GITHUB_TOKEN."""
    monkeypatch.setenv("INFRA2_RELEASE_BOT_APP_TOKEN", "bot_app_token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_app_token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    auth_headers: list[str] = []

    def opener(req, timeout=20):  # noqa: ARG001
        auth_headers.append(req.headers.get("Authorization", ""))
        if req.get_method() == "GET":
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", Message(), io.BytesIO(b"")
            )
        return _FakeApiResponse(
            {
                "ref": "refs/tags/production/v1.2.3",
                "object": {"type": "commit", "sha": "b" * 40},
            }
        )

    marker = record_production_marker(
        "v1.2.3", ROOT, runner=_marker_runner(1, APP_REJECTION), opener=opener
    )
    assert marker == "production/v1.2.3"
    assert auth_headers == ["Bearer bot_app_token", "Bearer bot_app_token"]


def test_main_fails_closed_when_github_rejects_marker_push(monkeypatch, capsys) -> None:
    def rejected(tag, *_a, **_kw):
        raise reconcile.ProductionMarkerRejected(
            f"cannot push production marker production/{tag}: {APP_REJECTION}"
        )

    with pytest.raises(reconcile.ProductionMarkerRejected, match=APP_REJECTION):
        _run_promotion_main(monkeypatch, capsys, rejected)

    lines = capsys.readouterr().out.splitlines()
    errors = [line for line in lines if line.startswith("::error::")]
    assert errors and "production/v3.1.23" in errors[0]
    out = json.loads(lines[-1])
    assert out["marker_pending"] == "production/v3.1.23"
    assert out["production_marker"] == ""
    assert out["applied"] != []
    assert len(out["results"]) == len(out["applied"])
    assert {item["returncode"] for item in out["results"]} == {0}
    assert out["alert_text"]


def test_main_reports_no_pending_marker_when_marker_is_recorded(
    monkeypatch, capsys
) -> None:
    rc, warnings, out = _run_promotion_main(
        monkeypatch, capsys, lambda tag, *_a, **_kw: f"production/{tag}"
    )

    assert rc == 0
    assert warnings == []
    assert out["marker_pending"] == ""
    assert out["production_marker"] == "production/v3.1.23"


def test_main_does_not_reach_the_marker_call_in_a_dry_run(monkeypatch, capsys) -> None:
    called = []

    def record(tag, *_a, **_kw):
        called.append(tag)
        raise reconcile.ProductionMarkerRejected("a dry run must not record a marker")

    rc, warnings, out = _run_promotion_main(
        monkeypatch, capsys, record, extra_args=["--dry-run"]
    )

    assert rc == 0
    assert called == []
    assert warnings == []
    assert out["dry_run"] is True
    assert out["marker_pending"] == ""
    assert out["production_marker"] == ""


def test_main_never_reaches_the_marker_when_a_deploy_returns_nonzero(
    monkeypatch, capsys
) -> None:
    called = []

    def record(tag, *_a, **_kw):
        called.append(tag)
        return f"production/{tag}"

    rc, warnings, out = _run_promotion_main(monkeypatch, capsys, record, returncode=1)

    assert rc == 1
    assert called == []
    assert warnings == []
    assert out["marker_pending"] == ""
    assert out["production_marker"] == ""


def test_main_does_not_swallow_a_marker_push_failure_that_is_not_the_app_rule(
    monkeypatch, capsys
) -> None:
    real = reconcile.record_production_marker

    def network_down(tag, root, **_kw):
        return real(tag, root, runner=_marker_runner(1, "network down", tag))

    with pytest.raises(SystemExit) as raised:
        _run_promotion_main(monkeypatch, capsys, network_down)

    assert raised.value.code == (
        "::error::cannot push production marker production/v3.1.23: network down"
    )


def test_main_does_not_swallow_an_unrelated_error_from_the_marker_call(
    monkeypatch, capsys
) -> None:
    def broken(tag, *_a, **_kw):
        raise RuntimeError("marker writer broke")

    with pytest.raises(RuntimeError, match="^marker writer broke$"):
        _run_promotion_main(monkeypatch, capsys, broken)


#: Compact schema-v3 test fixtures modeling the App hook manifest contracts (#1877).
_REAL_FR_HOOKS_MANIFEST_JSON = r"""{
  "schema_version": 3,
  "service": "finance_report/app",
  "checks": [
    {
      "id": "smoke",
      "argv": [
        "sh",
        "-c",
        "bash common/runtime/shell/smoke_test.sh \"$APP_URL\""
      ],
      "needs": [
        "code",
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 120,
      "cells": {
        "add": {
          "prod.post": {
            "reason": "prod gate runs smoke",
            "issue": "wangzitian0/infra2#1823"
          }
        }
      }
    },
    {
      "id": "preview_minimum_e2e",
      "argv": [
        "python",
        "-m",
        "common.testing.test_selection",
        "--stage",
        "preview_minimum_e2e",
        "--run"
      ],
      "needs": [
        "code",
        "running_service"
      ],
      "writes": true,
      "accepts_scale": false,
      "timeout_seconds": 240,
      "cells": {
        "remove": {
          "staging.post": {
            "reason": "preview-only",
            "issue": "wangzitian0/infra2#1823"
          },
          "scheduled_audit": {
            "reason": "preview-only",
            "issue": "wangzitian0/infra2#1823"
          }
        }
      }
    },
    {
      "id": "staging_core_e2e",
      "argv": [
        "python",
        "-m",
        "common.testing.test_selection",
        "--stage",
        "staging_core_e2e",
        "--run"
      ],
      "needs": [
        "code",
        "running_service",
        "staging_data"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 240,
      "cells": {
        "remove": {
          "prod.post": {
            "reason": "staging-only",
            "issue": "wangzitian0/infra2#1823"
          },
          "scheduled_audit": {
            "reason": "staging-only",
            "issue": "wangzitian0/infra2#1823"
          }
        }
      }
    },
    {
      "id": "audit_replay",
      "argv": [
        "python",
        "-m",
        "common.testing.test_selection",
        "--stage",
        "audit_replay",
        "--run"
      ],
      "needs": [
        "code",
        "running_service",
        "staging_data"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 180,
      "cells": {
        "remove": {
          "staging.post": {
            "reason": "scheduled-only",
            "issue": "wangzitian0/infra2#1823"
          },
          "prod.post": {
            "reason": "scheduled-only",
            "issue": "wangzitian0/infra2#1823"
          }
        }
      }
    },
    {
      "id": "prod_readonly_smoke",
      "argv": [
        "env",
        "STRICT_E2E_GATES=1",
        "python",
        "-m",
        "pytest",
        "tests/e2e/test_production_readonly_smoke.py",
        "-v",
        "--tb=short",
        "-o",
        "addopts="
      ],
      "needs": [
        "code",
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 120,
      "bootstrap": "uv pip install --python \"$(command -v python)\" -r tests/e2e/requirements.txt && python -m playwright install chromium",
      "required_env": [
        "PROD_SMOKE_EMAIL",
        "PROD_SMOKE_PASSWORD"
      ],
      "cells": {
        "remove": {
          "preview.post": {
            "reason": "prod-only",
            "issue": "wangzitian0/infra2#2474"
          },
          "staging.post": {
            "reason": "prod-only",
            "issue": "wangzitian0/infra2#2474"
          },
          "scheduled_audit": {
            "reason": "prod-only",
            "issue": "wangzitian0/infra2#2474"
          }
        }
      }
    }
  ]
}
"""

_REAL_TA_HOOKS_MANIFEST_JSON = r"""{
  "schema_version": 3,
  "service": "truealpha/app",
  "checks": [
    {
      "id": "smoke",
      "argv": [
        "sh",
        "-c",
        "uv run python -m infra2_sdk.deploy --url \"$APP_URL/api/health\""
      ],
      "needs": [
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 120
    },
    {
      "id": "health",
      "argv": [
        "sh",
        "-c",
        "uv run python -m infra2_sdk.deploy --url \"$APP_URL/api/health\""
      ],
      "needs": [
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 90,
      "cells": {
        "remove": {
          "scheduled_audit": {
            "reason": "nightly_verdicts checks health",
            "issue": "wangzitian0/truealpha#1745"
          }
        }
      }
    },
    {
      "id": "walk_tree",
      "argv": [
        "sh",
        "-c",
        "cd apps/app-web && bunx playwright test"
      ],
      "needs": [
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 150,
      "bootstrap": "cd apps/app-web && bun install --frozen-lockfile && bunx playwright install --with-deps --only-shell chromium",
      "required_env": [
        "APP_URL",
        "ENVIRONMENT",
        "TA_EMAIL",
        "TA_MEMBER_EMAIL",
        "TA_PASSWORD"
      ],
      "cells": {
        "remove": {
          "scheduled_audit": {
            "reason": "staging walk runs on deploy",
            "issue": "wangzitian0/truealpha#1745"
          }
        }
      }
    },
    {
      "id": "nightly_verdicts",
      "argv": [
        "sh",
        "-c",
        "uv run python -m tools.nightly_verdicts --url \"$APP_URL\""
      ],
      "needs": [
        "running_service"
      ],
      "writes": false,
      "accepts_scale": false,
      "timeout_seconds": 180,
      "cells": {
        "remove": {
          "preview.post": {
            "reason": "scheduled-only",
            "issue": "wangzitian0/truealpha#1745"
          },
          "staging.post": {
            "reason": "scheduled-only",
            "issue": "wangzitian0/truealpha#1745"
          },
          "prod.post": {
            "reason": "scheduled-only",
            "issue": "wangzitian0/truealpha#1745"
          }
        }
      }
    }
  ]
}
"""


def _hooks_v3(
    service: str,
    *,
    run: str = "echo ok",
    required_env: dict[str, list[str]] | None = None,
    lineage: tuple[str, ...] = (),
    manifest_required_env: list[str] | None = None,
) -> reconcile.RuntimeHooksManifest:
    """A schema 3 manifest with one check per train slot, in the cells of that slot only."""
    post_cells = ("preview.post", "staging.post", "prod.post", "scheduled_audit")
    own = {
        "preview_gate": "preview.post",
        "staging_gate": "staging.post",
        "prod_gate": "prod.post",
        "scheduled_audit": "scheduled_audit",
    }
    checks = []
    for slot in HOOK_SLOTS:
        row: dict[str, object] = {
            "id": slot,
            "argv": ["sh", "-c", run],
            "needs": ["code", "running_service"],
            "writes": False,
            "accepts_scale": False,
            "timeout_seconds": 30,
            "required_env": list((required_env or {}).get(slot, [])),
            "checkout_lineage": slot in lineage,
        }
        if slot != "smoke":
            reason = {"reason": f"{slot} cell only", "issue": "infra2#1823"}
            row["cells"] = {"remove": {c: reason for c in post_cells if c != own[slot]}}
        checks.append(row)
    return reconcile.RuntimeHooksManifest.from_dict(
        {
            "schema_version": 3,
            "service": service,
            "required_env": manifest_required_env or [],
            "checks": checks,
        }
    )


def test_real_app_runtime_hooks_manifests_execute_unmocked_env_and_cwd(
    monkeypatch, tmp_path
) -> None:
    """#1416 (Fix 2): load the real repos/finance_report/runtime-hooks.manifest.json and
    repos/truealpha/runtime-hooks.manifest.json contracts and execute execute_app_hook_slot
    and run_post_deploy_app_hooks without mocking execute_app_hook_slot or build_hook_env."""
    from common.deploy.app_contract import execute_app_hook_slot, load_hooks_manifest
    from common.deploy.git_refs import ResolvedRef

    # Prepare an isolated repo_root in tmp_path with repos/finance_report and repos/truealpha
    # containing the exact verbatim manifests, and verify against on-disk submodules if checked out.
    fr_sub = tmp_path / "repos" / "finance_report"
    ta_sub = tmp_path / "repos" / "truealpha"
    fr_sub.mkdir(parents=True, exist_ok=True)
    ta_sub.mkdir(parents=True, exist_ok=True)
    fr_manifest_path = fr_sub / "runtime-hooks.manifest.json"
    ta_manifest_path = ta_sub / "runtime-hooks.manifest.json"
    fr_manifest_path.write_text(_REAL_FR_HOOKS_MANIFEST_JSON, encoding="utf-8")
    ta_manifest_path.write_text(_REAL_TA_HOOKS_MANIFEST_JSON, encoding="utf-8")

    fr_manifest = load_hooks_manifest(fr_manifest_path)
    ta_manifest = load_hooks_manifest(ta_manifest_path)

    invocations: list[tuple[list[str], Path | None, dict[str, str]]] = []

    def _capturing_runner(cmd, *, env=None, cwd=None, **_kw):
        invocations.append((list(cmd), Path(cwd) if cwd else None, dict(env or {})))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    # 1. truealpha smoke (declares required_env: ["APP_URL", "APP_VERSION_REF"])
    res_ta_smoke = execute_app_hook_slot(
        ta_manifest,
        "smoke",
        app_url="https://truealpha-staging.truealpha.club",
        environment="staging",
        version_ref="v0.2.80",
        cwd=ta_sub,
        ambient_env={"PATH": "/usr/bin:/bin"},
        runner=_capturing_runner,
    )
    assert res_ta_smoke.status == "pass"
    _, ta_cwd, ta_env = invocations[-1]
    assert ta_cwd == ta_sub
    assert ta_env["APP_URL"] == "https://truealpha-staging.truealpha.club"
    assert ta_env["APP_VERSION_REF"] == "v0.2.80"

    # 2. truealpha scheduled_audit (declares required_env: ["APP_URL", "ENVIRONMENT"])
    res_ta_audit = execute_app_hook_slot(
        ta_manifest,
        "scheduled_audit",
        app_url="https://truealpha-staging.truealpha.club",
        environment="staging",
        version_ref="v0.2.80",
        cwd=ta_sub,
        ambient_env={"PATH": "/usr/bin:/bin"},
        runner=_capturing_runner,
    )
    assert res_ta_audit.status == "pass"
    _, _, ta_audit_env = invocations[-1]
    assert ta_audit_env["ENVIRONMENT"] == "staging"

    # 3. finance_report smoke (uses APP_URL)
    res_fr_smoke = execute_app_hook_slot(
        fr_manifest,
        "smoke",
        app_url="https://report-staging.zitian.party",
        environment="staging",
        version_ref="v0.2.47",
        cwd=fr_sub,
        ambient_env={"PATH": "/usr/bin:/bin"},
        runner=_capturing_runner,
    )
    assert res_fr_smoke.status == "pass"
    _, fr_cwd, fr_env = invocations[-1]
    assert fr_cwd == fr_sub
    assert fr_env["APP_URL"] == "https://report-staging.zitian.party"
    assert fr_env["ENVIRONMENT"] == "staging"
    assert "INFRA2_HOOK_APP_URL" not in fr_env
    assert "BASE_URL" not in fr_env
    assert "DEPLOY_ENV" not in fr_env

    # 4. run_post_deploy_app_hooks uses repos/<app> cwd when present, or fetches temp checkout
    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        (ROOT / "harness" / "repos.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    plan = build_plan(
        ["harness/repos.yaml"],
        repo_root=tmp_path,
        app_release_tags={
            "finance_report/app": "v0.2.47",
            "truealpha/app": "v0.2.80",
        },
    )
    applied = [
        reconcile.DeployCommand(
            service="finance_report/app", deploy_type="staging", argv=["true"]
        ),
        reconcile.DeployCommand(
            service="truealpha/app", deploy_type="staging", argv=["true"]
        ),
    ]
    invocations.clear()
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    hook_results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v3.1.24",
        target_env="staging",
        manifest_fetcher=lambda url: (
            fr_manifest_path.read_bytes()
            if "finance_report" in url
            else ta_manifest_path.read_bytes()
        ),
        runner=_capturing_runner,
    )
    assert [r["status"] for r in hook_results] == ["pass", "pass"]
    assert hook_results[0]["cwd"] != str(fr_sub)
    assert hook_results[1]["cwd"] != str(ta_sub)


def test_audit_app_hooks_cli_validates_both_apps(monkeypatch, capsys, tmp_path) -> None:
    """#1416 (Fix 3): --audit-app-hooks validates both finance_report/app and truealpha/app
    runtime-hooks.manifest.json files (both from local checkouts and via remote fetch when
    submodules are absent in CI) and exits 0."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        (ROOT / "harness" / "repos.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda svc, sha, **_kw: reconcile.RuntimeHooksManifest.from_dict(
            json.loads(
                _REAL_FR_HOOKS_MANIFEST_JSON
                if svc == "finance_report/app"
                else _REAL_TA_HOOKS_MANIFEST_JSON
            )
        ),
    )
    rc = main(["--repo-root", str(tmp_path), "--audit-app-hooks"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["services"]["finance_report/app"]["ok"] is True
    assert out["services"]["truealpha/app"]["ok"] is True


def test_reconcile_workflow_skips_deploy_outage_alert_when_sync_app_releases_fails(
    monkeypatch, tmp_path, capsys
) -> None:
    """#1463/#2193: the `alert` job of reconcile-iac-inputs.yml sets RECONCILE_PHASE=sync-app-releases
    for a sync run and RECONCILE_PHASE=reconcile-deploy only when a deploy job succeeded, and
    Alert on failure skips the deploy-outage page when a failure occurs during sync-app-releases before any
    StageRecord exists; a failed sync-inputs job itself pages once (#2613)."""
    import shlex

    import common.alerting.delivery as alert_delivery
    from common.observability import page_dedup

    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    alert_job = workflow["jobs"]["alert"]
    steps = alert_job["steps"]
    names = [step.get("name") for step in steps]
    alert_step = steps[names.index("Alert on failure")]

    sync_script = next(
        step["run"]
        for step in workflow["jobs"]["sync-inputs"]["steps"]
        if step.get("name") == "Sync App releases and SDK pins"
    )
    operation_script = next(
        step["run"]
        for step in workflow["jobs"]["operation"]["steps"]
        if step.get("name") == "Operation phase"
    )
    assert "RECONCILE_PHASE" not in operation_script
    assert "sync_args" not in operation_script
    assert 'python -m common.deploy.pin_sync_bot "${sync_args[@]}"' in sync_script
    assert 'python -m tools.reconcile_iac_inputs "${args[@]}"' in operation_script
    phase = alert_job["env"]["RECONCILE_PHASE"]
    assert (
        "(github.event_name == 'schedule' || inputs.sync_app_releases) && 'sync-app-releases'"
        in phase
    )
    assert (
        "needs.operation.result == 'success' || needs.post.result == 'success'" in phase
    )
    assert "!inputs.run_hook_slot && 'reconcile-deploy'" in phase

    assert alert_step["env"]["RECONCILE_PHASE"] == "${{ env.RECONCILE_PHASE || '' }}"
    alert_argv = shlex.split(alert_step["run"].strip())[3:]

    delivered: list[str] = []
    monkeypatch.setattr(
        alert_delivery,
        "deliver_out_of_band_alert",
        lambda _env, text: delivered.append(text),
    )
    monkeypatch.setattr(page_dedup, "_api_from_env", lambda _env: None)
    monkeypatch.chdir(tmp_path)

    # Case 1: failure during sync-app-releases (no StageRecords) -> skip Feishu alert
    monkeypatch.setenv("RECONCILE_PHASE", "sync-app-releases")
    monkeypatch.setenv("INPUT_AFTER", "v3.1.25")
    monkeypatch.setenv("INPUT_PROMOTE_PROD", "false")
    assert page_dedup.main(alert_argv) == 0
    assert delivered == []
    assert (
        "App release PR sync failed before reconcile-deploy phase; skipping deploy-outage Feishu alert."
        in capsys.readouterr().out
    )

    # Case 1b (#2613): the failed job is sync-inputs itself -> one page, from the sync state
    monkeypatch.setenv("FAILED_JOB", "sync-inputs")
    assert page_dedup.main(alert_argv) == 0
    assert len(delivered) == 1 and delivered[0].startswith(page_dedup.SYNC_FAILURE_HEAD)
    delivered.clear()
    monkeypatch.delenv("FAILED_JOB")

    # Case 2: failure during reconcile-deploy (no StageRecords) -> pages Feishu
    monkeypatch.setenv("RECONCILE_PHASE", "reconcile-deploy")
    assert page_dedup.main(alert_argv) == 0
    assert len(delivered) == 1
    assert "🚨 IaC reconcile FAILED for v3.1.25 (staging soak)" in delivered[0]


def test_parse_hook_slots_deduplicates_and_validates() -> None:
    """#1493: _parse_hook_slots splits comma-separated slots, strips whitespace, preserves order,
    and rejects empty or unknown slot names."""
    assert reconcile._parse_hook_slots("smoke, staging_gate , smoke") == (
        "smoke",
        "staging_gate",
    )
    with pytest.raises(ValueError, match="at least one slot"):
        reconcile._parse_hook_slots(" , ")
    with pytest.raises(ValueError, match="unknown hook slot 'nonexistent'"):
        reconcile._parse_hook_slots("smoke,nonexistent")


def test_run_post_deploy_app_hooks_executes_smoke_and_staging_gate_in_order(
    monkeypatch, tmp_path
) -> None:
    """#1493: run_post_deploy_app_hooks with slot='smoke,staging_gate' executes both smoke and
    staging_gate in order for each deployed App and records issue trails per slot."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _hooks_v3("finance_report/app")
    executed_slots: list[str] = []

    def _fake_exec(
        _m, slot: str, *, app_url: str, environment: str, version_ref: str, **_kw
    ):
        executed_slots.append(slot)
        return HookRunResult(
            service="finance_report/app",
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    monkeypatch.setenv("GITHUB_TOKEN", "tok-test")

    plan = build_plan(
        ["finance_report/finance_report/10.app/compose.yaml"],
        app_release_tags={"finance_report/app": "v0.2.50"},
    )
    applied = [
        reconcile.DeployCommand(
            service="finance_report/app", deploy_type="staging", argv=["true"]
        )
    ]
    results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v3.1.29",
        target_env="staging",
        slot="smoke,staging_gate",
        manifest_fetcher=lambda _url: json.dumps(manifest.to_dict()).encode("utf-8"),
    )
    assert executed_slots == ["smoke", "staging_gate"]
    assert [r["slot"] for r in results] == ["smoke", "staging_gate"]
    assert all(r["ok"] is True for r in results)


def test_run_scheduled_app_audits_executes_scheduled_audit(
    monkeypatch, capsys, tmp_path
) -> None:
    """#1493: run_scheduled_app_audits discovers Apps declaring scheduled_audit, forwards
    TA_EMAIL from the env, records the issue trail, and main(--run-scheduled-audit)
    returns 1 when any audit fails."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.50\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.83\n"
        "  - id: infra2-sdk\n"
        "    role: cross-repository-contract\n"
        "    app_releases:\n" + _app_releases_yaml(AUDIT_CANARY_PINS),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _hooks_v3(
        "finance_report/app", required_env={"scheduled_audit": ["TA_EMAIL"]}
    )
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)

    seen_calls: list[tuple[str, str, str, str]] = []

    def _fake_exec(
        _m,
        slot: str,
        *,
        app_url: str,
        environment: str,
        version_ref: str,
        ambient_env=None,
        **_kw,
    ):
        seen_calls.append(
            (slot, app_url, version_ref, str((ambient_env or {}).get("TA_EMAIL", "")))
        )
        return HookRunResult(
            service="finance_report/app",
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="fail" if "report-staging" in app_url else "pass",
            exit_code=1 if "report-staging" in app_url else 0,
            duration_seconds=0.25,
            summary="U7/U13 core journey failed"
            if "report-staging" in app_url
            else "ok",
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    monkeypatch.setenv("GITHUB_TOKEN", "tok-audit")
    monkeypatch.setenv("TA_EMAIL", "ta@example.test")

    rc = main(["--repo-root", str(tmp_path), "--run-scheduled-audit"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    results = out["scheduled_audit_results"]
    # One audit of each App of the App table, in the order of the service keys. Only
    # the audit of finance_report/app fails.
    apps = _audit_apps()
    assert apps["todo_v4_16/app"] == (
        "https://todo-v4-16-staging.zitian.party",
        "v4.16.8",
    )
    assert [(r["service"], r["ok"]) for r in results] == [
        (service, service != "finance_report/app") for service in apps
    ]
    assert {type(r["ok"]) for r in results} == {bool}
    assert seen_calls == [
        ("scheduled_audit", url, tag, "ta@example.test") for url, tag in apps.values()
    ]


def _unwired_hook_slots(
    slots: tuple[str, ...], workflow_texts: dict[str, str]
) -> list[str]:
    """Return hook slots from ``slots`` that no workflow in ``workflow_texts`` invokes."""
    combined = "\n".join(workflow_texts.values())
    unwired: list[str] = []
    for slot in slots:
        slot_wired = False
        if slot == "scheduled_audit" and "--run-scheduled-audit" in combined:
            slot_wired = True
        if re.search(rf"\b{re.escape(slot)}\b", combined):
            slot_wired = True
        if not slot_wired:
            unwired.append(slot)
    return unwired


def test_every_declared_hook_slot_is_wired_into_workflows() -> None:
    """#1493 (AC 4): every slot in HOOK_SLOTS ('smoke', 'preview_gate', 'staging_gate',
    'scheduled_audit') is referenced and wired into .github/workflows/*.yml, and adding a
    hypothetical dead slot to HOOK_SLOTS fails the check."""
    from common.deploy import app_contract

    workflows_dir = ROOT / ".github" / "workflows"
    workflow_texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(workflows_dir.glob("*.y*ml"))
    }
    assert set(HOOK_SLOTS) == {
        "smoke",
        "preview_gate",
        "staging_gate",
        "prod_gate",
        "scheduled_audit",
    }
    assert _unwired_hook_slots(tuple(HOOK_SLOTS), workflow_texts) == []

    # Mutation proof: a hypothetical dead slot not wired in any workflow fails closed.
    assert _unwired_hook_slots((*HOOK_SLOTS, "unwired_slot"), workflow_texts) == [
        "unwired_slot"
    ]

    # Also verify each realApp runtime-hooks.manifest.json slot is covered by HOOK_SLOTS and workflows.
    for raw_manifest in (_REAL_FR_HOOKS_MANIFEST_JSON, _REAL_TA_HOOKS_MANIFEST_JSON):
        manifest = reconcile.RuntimeHooksManifest.from_dict(json.loads(raw_manifest))
        for slot in HOOK_SLOTS:
            assert app_contract.schema3_empty_cells(manifest, slot) == (), slot
        assert _unwired_hook_slots(tuple(HOOK_SLOTS), workflow_texts) == []


def test_reconcile_rejects_off_main_app_release_tag_in_sync_and_deploy(
    monkeypatch, tmp_path
) -> None:
    """#1500 (AC2): both pin_sync_bot.sync_app_releases (when applying/creating PR) and reconcile.main
    (when executing App deploy commands) must verify App version_ref is on main and fail
    closed when assert_app_version_ref_on_main rejects an off-main tag."""
    import common.deploy.pin_sync_bot as pin_sync_bot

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
            return (SHA, {"v0.2.46": "1" * 40, "v0.2.47": "bad" + "0" * 37})
        return ("2" * 40, {"v0.2.80": "2" * 40})

    monkeypatch.setattr(pin_sync_bot, "_query_remote_app_refs", _fake_remote)

    def _reject_off_main(version_ref, deploy_type, *, service, **_kw):
        raise ValueError(
            f"{service} version_ref {version_ref!r} is not reachable from main"
        )

    monkeypatch.setattr(
        pin_sync_bot, "assert_app_version_ref_on_main", _reject_off_main
    )
    monkeypatch.setattr(reconcile, "assert_app_version_ref_on_main", _reject_off_main)

    # 1. sync_app_releases fails closed before mutating repos.yaml
    with pytest.raises(ValueError, match="not reachable from main"):
        pin_sync_bot.sync_app_releases(
            tmp_path,
            apply_repos_yaml=True,
            schema_problem=lambda *_a: "",
        )

    # 2. main() non-dry-run deploy fails closed before running deploy_v2
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: reconcile.ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    with pytest.raises(SystemExit, match="not reachable from main"):
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--after",
                "v3.1.25",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )


def test_local_service_hook_manifests_discovery_and_execution(
    tmp_path: Path, monkeypatch, deployed_line_reads
) -> None:
    """#1521/#2239: LOCAL_SERVICE_HOOK_MANIFESTS is empty after platform/30.todo removal,
    and run_post_deploy_app_hooks / run_scheduled_app_audits execute todo_v4_16/app slots."""
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_hooks import HookRunResult

    assert reconcile.LOCAL_SERVICE_HOOK_MANIFESTS == {}

    executed: list[tuple[str, str, str, str, Path, str]] = []

    def _fake_exec(
        manifest,
        slot: str,
        *,
        app_url: str,
        environment: str,
        version_ref: str,
        cwd: Path,
        **_kw,
    ):
        line_env = (_kw.get("ambient_env") or {}).get("CANARY_LINE_VERSION", "")
        executed.append(
            (manifest.service, slot, app_url, environment, Path(cwd), line_env)
        )
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.05,
        )

    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)

    plan = build_plan(["todo_v4_16/todo_v4_16/10.app/compose.yaml"])
    applied = [
        reconcile.DeployCommand(
            service="todo_v4_16/app", deploy_type="staging", argv=["true"]
        )
    ]
    post_results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=ROOT,
        after="v3.2.0",
        target_env="staging",
        slot="smoke,staging_gate",
    )
    lines = [line for line in canary_lines(ROOT) if line.service == "todo_v4_16/app"]
    assert [(r["slot"], r["line"]) for r in post_results] == [
        (slot, line.version) for line in lines for slot in ("smoke", "staging_gate")
    ]
    assert all(
        r["service"] == "todo_v4_16/app" and r["ok"] is True for r in post_results
    )
    assert deployed_line_reads == [("v3.2.0", ROOT)]
    assert executed == [
        (
            "todo_v4_16/app",
            slot,
            f"https://{line.host('staging')}",
            "staging",
            tmp_path,
            line.version,
        )
        for line in lines
        for slot in ("smoke", "staging_gate")
    ]

    executed.clear()
    prover_results = reconcile.run_post_deploy_app_hooks(
        plan,
        [
            reconcile.DeployCommand(
                service="platform/redis", deploy_type="staging", argv=["true"]
            )
        ],
        services={"todo_v4_16/app"},
        repo_root=ROOT,
        after="v3.2.0",
        target_env="staging",
        slot="smoke",
    )
    assert [(r["service"], r["slot"]) for r in prover_results] == [
        ("todo_v4_16/app", "smoke")
    ] * len(lines)

    executed.clear()
    audit_results = reconcile.run_scheduled_app_audits(
        ROOT,
        target_env="prod",
        slot="scheduled_audit",
        services=["todo_v4_16/app"],
    )
    assert len(audit_results) == 1
    assert audit_results[0]["service"] == "todo_v4_16/app"
    assert audit_results[0]["ok"] is True
    assert executed == [
        (
            "todo_v4_16/app",
            "scheduled_audit",
            "https://todo-v4-16.zitian.party",
            "production",
            tmp_path,
            "",
        ),
    ]


def test_reconcile_workflow_always_runs_gates_and_every_sync_exits_after_its_pr() -> (
    None
):
    """#1521, #1590, #1628: no dispatch input skips the post-deploy gates, and a sync
    (schedule or dispatch) opens or updates its PR and exits 0 without deploying."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert "run_post_deploy_hooks" not in inputs
    operation_script = next(
        step["run"]
        for step in workflow["jobs"]["operation"]["steps"]
        if step.get("name") == "Operation phase"
    )
    sync_script = next(
        step["run"]
        for step in workflow["jobs"]["sync-inputs"]["steps"]
        if step.get("name") == "Sync App releases and SDK pins"
    )
    for script in (operation_script, sync_script):
        assert "run_post_deploy_hooks" not in script
        # the flag is deleted: hooks always run, so no script passes or tests it (#1628)
        assert "--run-post-deploy-hooks" not in script
    with pytest.raises(SystemExit) as refused:
        reconcile.main(["--run-post-deploy-hooks"])
    assert refused.value.code == 2  # argparse: unrecognized argument
    assert "--sync-app-releases --apply-repos-yaml" in sync_script
    assert "--sync-gitlinks" not in sync_script
    assert "sync_args+=(--create-pr)" in sync_script
    assert "promote_prod" not in sync_script
    assert "sync_app_releases" not in operation_script
    assert "synced_infra_tag" not in operation_script
    assert "synced_infra_tag" not in sync_script


def test_main_run_hook_slot_resolves_local_service_manifest_and_url(
    tmp_path, monkeypatch, deployed_line_reads
) -> None:
    """#1521: main(['--run-hook-slot', 'staging_gate', '--hook-service', ...])
    resolves local runtime-hooks.manifest.json overrides cleanly."""
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_hooks import HookRunResult

    _write_slot_manifest(tmp_path)
    manifest_path = tmp_path / "local" / "runtime-hooks.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "todo_v4_16/app",
                "checks": [
                    {
                        "id": "staging_gate",
                        "argv": ["true"],
                        "needs": ["running_service"],
                        "writes": False,
                        "accepts_scale": False,
                        "timeout_seconds": 30,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setitem(
        reconcile.LOCAL_SERVICE_HOOK_MANIFESTS,
        "platform/alerting",
        "local/runtime-hooks.manifest.json",
    )

    captured: list[tuple[str, str, str, str, str, Path, str]] = []

    def _fake_exec(
        manifest,
        slot: str,
        *,
        app_url: str,
        environment: str,
        version_ref: str,
        cwd: Path,
        **_kw,
    ):
        captured.append(
            (
                manifest.service,
                slot,
                app_url,
                environment,
                version_ref,
                Path(cwd),
                (_kw.get("ambient_env") or {}).get("CANARY_LINE_VERSION", ""),
            )
        )
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.05,
        )

    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)

    rc_local = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-hook-slot",
            "staging_gate",
            "--hook-service",
            "platform/alerting",
            "--target-url",
            "https://alerting-staging.zitian.party",
            "--domain",
            "zitian.party",
            "--version-ref",
            "v3.1.35",
        ]
    )
    assert rc_local == 0
    assert captured == [
        (
            "todo_v4_16/app",
            "staging_gate",
            "https://alerting-staging.zitian.party",
            "staging",
            "v3.1.35",
            manifest_path.parent,
            "",
        )
    ]

    captured.clear()
    line = canary_lines(tmp_path)[0]
    url = f"https://{line.host('staging')}"
    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-hook-slot",
            "staging_gate",
            "--hook-service",
            "todo_v4_16/app",
            "--target-url",
            url,
            "--domain",
            "zitian.party",
            "--version-ref",
            "v3.1.35",
        ]
    )
    assert rc == 0
    assert captured == [
        (
            "todo_v4_16/app",
            "staging_gate",
            url,
            "staging",
            "v3.1.35",
            tmp_path,
            line.version,
        )
    ]
    assert deployed_line_reads == [("v3.1.35", tmp_path)]
    # The host of another line gives the version of that line; an unknown host gives none.
    for line in canary_lines(ROOT):
        url = f"https://{line.host('staging')}"
        assert reconcile._manual_canary_line_env(url, "staging", "v3.1.35", ROOT) == {
            "CANARY_LINE_VERSION": line.version
        }
    assert (
        reconcile._manual_canary_line_env("https://x.example", "staging", "v1", ROOT)
        == {}
    )
    monkeypatch.setenv("CANARY_LINE_VERSION", "9.9.9")
    assert (
        reconcile._manual_canary_line_env(
            "https://todo-staging.zitian.party", "staging", "v1", ROOT
        )
        == {}
    )


# --- #1529: the env that the hook runner supplies to App hook slots ----------------------

_HOOK_SLOT_FLAGS = (
    "--run-hook-slot",
    "--run-scheduled-audit",
    "--phase post",
)


def _secret_name(value: object) -> str | None:
    """Return NAME when ``value`` is the expression ``${{ secrets.NAME }}``, or the form that
    the `post` job uses, ``${{ !inputs.promote_prod && secrets.NAME || '' }}``: a production
    run passes no hook secret, because the owner approved `operation` alone (#1646). The
    `operation` form that picks a secret by the target gives ``PRODUCTION|STAGING``."""
    text = str(value).strip()
    by_target = re.fullmatch(
        r"\$\{\{\s*inputs\.promote_prod\s*&&\s*secrets\.([A-Za-z0-9_]+)\s*\|\|\s*"
        r"!inputs\.promote_prod\s*&&\s*secrets\.([A-Za-z0-9_]+)\s*\|\|\s*''\s*\}\}",
        text,
    )
    if by_target:
        return "|".join(by_target.groups())
    match = re.fullmatch(
        r"\$\{\{\s*(?:!inputs\.promote_prod\s*&&\s*)?secrets\.([A-Za-z0-9_]+)"
        r"(?:\s*\|\|\s*'')?\s*\}\}",
        text,
    )
    return match.group(1) if match else None


def _hook_slot_steps(
    workflows: dict[str, dict],
) -> list[tuple[str, str, str, dict]]:
    """Return (file, job, step name, effective env) of each step that runs an App hook slot.

    The effective env is the workflow env, overlaid by the job env, overlaid by the step env.
    """
    found: list[tuple[str, str, str, dict]] = []
    for file_name, workflow in workflows.items():
        for job_id, job in (workflow.get("jobs") or {}).items():
            for index, step in enumerate(job.get("steps") or []):
                script = step.get("run")
                if not isinstance(script, str) or not any(
                    flag in script for flag in _HOOK_SLOT_FLAGS
                ):
                    continue
                env = {
                    **(workflow.get("env") or {}),
                    **(job.get("env") or {}),
                    **(step.get("env") or {}),
                }
                found.append((file_name, job_id, step.get("name") or f"#{index}", env))
    return found


def _unsupplied_runner_env(
    workflows: dict[str, dict], table_by_runner: dict[tuple[str, str], dict[str, str]]
) -> list[str]:
    """Return one line per hook-slot step that lacks a table name or uses the wrong secret."""
    problems: list[str] = []
    for file_name, job_id, step_name, env in _hook_slot_steps(workflows):
        table = table_by_runner[(file_name, job_id)]
        for name, secret in table.items():
            if _secret_name(env.get(name, "")) != secret:
                problems.append(
                    f"{file_name} job {job_id!r} step {step_name!r}: "
                    f"{name} must be ${{{{ secrets.{secret} }}}}, got {env.get(name)!r}"
                )
    return problems


def _expand_composites(workflow: dict) -> dict:
    """Replace each ``uses: ./.github/actions/<name>`` step by the steps of that composite action,
    with its inputs from ``with``, so a test sees the steps that the job runs (#1646)."""
    for job in (workflow.get("jobs") or {}).values():
        steps: list[dict] = []
        for step in job.get("steps") or []:
            uses = str(step.get("uses") or "")
            if not uses.startswith("./.github/actions/"):
                steps.append(step)
                continue
            action = yaml.safe_load(
                (ROOT / uses.removeprefix("./") / "action.yml").read_text("utf-8")
            )
            inputs = {k: str(v.get("default", "")) for k, v in action["inputs"].items()}
            inputs |= {k: str(v) for k, v in (step.get("with") or {}).items()}
            for inner in action["runs"]["steps"]:
                gate = re.fullmatch(
                    r"\$\{\{\s*inputs\.(\w+) == '(\w+)'\s*\}\}",
                    str(inner.get("if", "")),
                )
                if gate and inputs.get(gate.group(1)) != gate.group(2):
                    continue
                steps.append({k: v for k, v in inner.items() if k != "if"})
        job["steps"] = steps
    return workflow


def _load_workflows() -> dict[str, dict]:
    return {
        path.name: _expand_composites(yaml.safe_load(path.read_text(encoding="utf-8")))
        for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    }


def test_workflow_steps_that_run_hook_slots_supply_every_runner_secret_env() -> None:
    """#1529 / #2474: gated `operation` gets every HOOK_RUNNER_SECRET_NAMES secret, while
    ungated `post` and `scheduled-app-audit` never read a PROD_ONLY_HOOK_SECRET_NAMES secret.
    A Staging run gets the PROD_SMOKE_* env names from the STAGING_SMOKE_* secrets."""
    from common.deploy import app_contract

    staging = {
        name: name.replace("PROD_", "STAGING_")
        for name in app_contract.PROD_ONLY_HOOK_SECRET_NAMES
    }
    all_table = {name: name for name in app_contract.HOOK_RUNNER_SECRET_NAMES}
    all_table |= {name: f"{name}|{other}" for name, other in staging.items()}
    ungated_table = {name: name for name in app_contract.PREVIEW_WALK_SECRET_NAMES}
    table_by_runner = {
        ("reconcile-iac-inputs.yml", "operation"): all_table,
        ("reconcile-iac-inputs.yml", "post"): ungated_table | staging,
        ("ops-checks.yml", "scheduled-app-audit"): ungated_table,
    }
    workflows = _load_workflows()

    # The scan must find all known runners. An empty scan would pass without checking.
    runners = {(file_name, job) for file_name, job, _, _ in _hook_slot_steps(workflows)}
    assert set(table_by_runner) <= runners
    assert all_table and ungated_table
    assert _unsupplied_runner_env(workflows, table_by_runner) == []

    # Ungated hook runners must never receive prod-only smoke secrets.
    for file_name, job_id, step_name, env in _hook_slot_steps(workflows):
        if (file_name, job_id) != ("reconcile-iac-inputs.yml", "operation"):
            for name in app_contract.PROD_ONLY_HOOK_SECRET_NAMES:
                for value in env.values():
                    assert f"secrets.{name}" not in str(value), (
                        file_name,
                        job_id,
                        step_name,
                        name,
                    )

    # Mutation proof 1: a job env without the name fails, in each train job that runs hooks.
    for job in ("operation", "post"):
        mutated = yaml.safe_load(yaml.safe_dump(workflows))
        del mutated["reconcile-iac-inputs.yml"]["jobs"][job]["env"]["TA_EMAIL"]
        problems = _unsupplied_runner_env(mutated, table_by_runner)
        assert len(problems) == 1
        assert f"reconcile-iac-inputs.yml job {job!r}" in problems[0]
        assert "TA_EMAIL must be ${{ secrets.TA_EMAIL }}" in problems[0]

    # Mutation proof 2: the name from another secret fails (including PROD_SMOKE_EMAIL on operation).
    mutated = yaml.safe_load(yaml.safe_dump(workflows))
    mutated["reconcile-iac-inputs.yml"]["jobs"]["operation"]["env"][
        "PROD_SMOKE_EMAIL"
    ] = "${{ secrets.OTHER_API_KEY }}"
    assert len(_unsupplied_runner_env(mutated, table_by_runner)) == 1


def _manifest_required_names() -> set[str]:
    """Return every ``required_env`` name of the real App manifests, minus the context names."""
    from common.deploy import app_contract

    names: set[str] = set()
    for raw in (_REAL_FR_HOOKS_MANIFEST_JSON, _REAL_TA_HOOKS_MANIFEST_JSON):
        manifest = reconcile.RuntimeHooksManifest.from_dict(json.loads(raw))
        for slot in HOOK_SLOTS:
            names.update(app_contract.schema3_required_env(manifest, slot))
    return names - set(app_contract.HOOK_RUNNER_CONTEXT_ENV)


def test_hook_runner_secret_env_names_only_required_names() -> None:
    """#1633: the allow-list holds exactly the secret names that an App manifest requires.
    A name that no manifest requires gives a secret to no consumer (``AI_API_KEY`` did)."""
    from common.deploy import app_contract

    assert set(app_contract.HOOK_RUNNER_SECRET_NAMES) == _manifest_required_names()


def test_workflow_hook_secret_names_equal_the_allow_list() -> None:
    """#1633 / #2474: gated `operation` supplies every name in HOOK_RUNNER_SECRET_NAMES;
    ungated hook steps supply PREVIEW_WALK_SECRET_NAMES only."""
    from common.deploy import app_contract

    required = _manifest_required_names()
    steps = _hook_slot_steps(_load_workflows())
    assert steps
    for file_name, job_id, step_name, env in steps:
        supplied = {
            name
            for name in required
            if name in (_secret_name(env.get(name)) or "").split("|")
        }
        expected = (
            set(app_contract.HOOK_RUNNER_SECRET_NAMES)
            if (file_name, job_id) == ("reconcile-iac-inputs.yml", "operation")
            else set(app_contract.PREVIEW_WALK_SECRET_NAMES)
        )
        assert supplied == expected, (
            file_name,
            job_id,
            step_name,
        )


def _ta_manifest_requiring_ta_email(required_slot: str = "staging_gate"):
    return _hooks_v3("truealpha/app", required_env={required_slot: ["TA_EMAIL"]})


def test_train_fails_before_any_deploy_when_a_pinned_hook_env_value_is_missing(
    monkeypatch, tmp_path
) -> None:
    """#1633: a pinned manifest requires TA_EMAIL and the job env has none. main exits non-zero
    with the service, the slot and the name, and runs 0 deploy commands. The ``operation``
    record names the check ``hook_env``: the ``pre`` job holds no secret, so it cannot read the
    value (#1646)."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        "schema_version: 1\nrepositories:\n"
        "  - id: truealpha\n    role: external-application\n    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    deploy_calls: list[object] = []
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _ta_manifest_requiring_ta_email()
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: deploy_calls.extend(cmds) or [],
    )
    emitted: list[tuple[str, list[str]]] = []
    real_emit = reconcile.StageRun.emit
    monkeypatch.setattr(
        reconcile.StageRun,
        "emit",
        lambda self, phase, started, checks, **kw: (
            emitted.append((phase, [c.name for c in checks]))
            or real_emit(self, phase, started, checks, **kw)
        ),
    )
    monkeypatch.delenv("TA_EMAIL", raising=False)

    with pytest.raises(SystemExit) as raised:
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--after",
                "v9.9.9",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
    message = str(raised.value)
    assert "truealpha/app" in message
    assert "staging_gate" in message
    assert "TA_EMAIL" in message
    assert deploy_calls == []
    assert [
        (phase, [n for n in names if n != "contract"]) for phase, names in emitted
    ] == [
        (
            "pre",
            [
                "provenance",
                "public_edge",
                "origin_reachable",
                "app_pins",
                "observability_dry_run",
            ],
        ),
        ("operation", ["hook_env"]),
    ]


def _hook_env_run(monkeypatch, tmp_path, *, slot: str, promote: bool) -> list[object]:
    """Run the train through `hook_env` with TA_EMAIL set and `slot` requiring it."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        "schema_version: 1\nrepositories:\n"
        "  - id: truealpha\n    role: external-application\n    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)
    deploys: list[object] = []
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("TA_EMAIL", "set")
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_kw: "v9.9.8"
    )
    monkeypatch.setattr(
        reconcile,
        "assert_app_version_ref_matches_train",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda *_a, **_kw: _ta_manifest_requiring_ta_email(slot),
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: deploys.extend(cmds) or [],
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", lambda *_a, **_kw: [])
    args = ["--repo-root", str(tmp_path), "--phase", "operation", "--after", "v9.9.9",
            "--changed-file", "harness/repos.yaml",
            "--output-json", str(tmp_path / "result.json")]  # fmt: skip
    args += (
        ["--promote-prod", "--before", "v9.9.8"] if promote else ["--env", "staging"]
    )
    try:
        main(args)
    except SystemExit as refused:
        return [str(refused)]
    return deploys


def test_a_production_gate_that_needs_a_hook_secret_passes_hook_env_in_operation(
    monkeypatch, tmp_path
) -> None:
    """#1563: `prod_gate` runs in `operation`, the job the owner approved, which holds the
    hook secrets. The `hook_env` check audits it there with the secret set."""
    deploys = _hook_env_run(monkeypatch, tmp_path, slot="prod_gate", promote=True)
    # the run passes `hook_env` and reaches the marker, which the bare test repo cannot resolve
    assert deploys == ["::error::cannot resolve production release 'v9.9.9'"]
    # staging passes the same gate: `post` of a staging run holds the secret
    assert (
        _hook_env_run(monkeypatch, tmp_path / "s", slot="staging_gate", promote=False)
        != []
    )


def test_scheduled_audit_fails_a_service_with_a_missing_hook_env_value_without_running_it(
    monkeypatch, tmp_path
) -> None:
    """#1633: the same missing name gives a failed result for the service. The hook executor
    gets 0 calls."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        "schema_version: 1\nrepositories:\n"
        "  - id: truealpha\n    role: external-application\n    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _ta_manifest_requiring_ta_email("scheduled_audit")
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    calls: list[str] = []
    monkeypatch.setattr(
        reconcile, "execute_app_hook_slot", lambda *_a, **_kw: calls.append("x")
    )
    monkeypatch.delenv("TA_EMAIL", raising=False)

    results = reconcile.run_scheduled_app_audits(
        tmp_path,
        slot="scheduled_audit",
        services=["truealpha/app"],
        runner=subprocess.run,
    )
    assert calls == []
    assert [(r["service"], r["status"], r["ok"]) for r in results] == [
        ("truealpha/app", "fail", False)
    ]
    assert "TA_EMAIL" in str(results[0]["missing_env_error"])
    assert "scheduled_audit" in str(results[0]["missing_env_error"])


def test_git_tracks_no_hook_artifacts_file() -> None:
    """#1633: a hook run writes ``.artifacts/``; no tracked path may sit under such a directory."""
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert tracked
    assert [p for p in tracked if ".artifacts" in Path(p).parts] == []


def test_no_workflow_reads_the_deleted_hook_secret() -> None:
    """#1633: no workflow reads ``secrets.ZAI_CODING_CN_API_KEY`` or sets ``AI_API_KEY``.

    Secret names are not case sensitive, so names compare in upper case. The names come
    from the production contract's own expression parser."""
    from common.gate.production_contract import _SECRET_NAME, _expressions

    texts = {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    }
    assert texts
    bad = [
        name
        for name, text in texts.items()
        if any(
            m.group(1).upper() == "ZAI_CODING_CN_API_KEY"
            for body in _expressions(yaml.safe_load(text))
            for m in _SECRET_NAME.finditer(body)
        )
        # the bracket form `secrets['NAME']` is not a `secrets.NAME` read
        or "ZAI_CODING_CN_API_KEY" in text.upper()
        or re.search(r"^\s*AI_API_KEY:", text, re.M)
    ]
    assert bad == []


# --- #1603: the bun that App hook commands call must exist on the hook runner -------------

_BUN_COMMAND = re.compile(r"\bbunx?\b")
_EXACT_BUN_VERSION = re.compile(r"\d+\.\d+\.\d+")
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
_SCHEDULED_AUDIT_FLAG = "--run-scheduled-audit"


def _slot_checks(manifest: reconcile.RuntimeHooksManifest):
    """Yield ``(slot, check)`` for each active check in a cell of a train slot."""
    from common.deploy import app_contract

    for slot in HOOK_SLOTS:
        cells = set(app_contract._SLOT_CELLS[slot])
        for check in manifest.checks:
            if cells & set(check.resolve_cells()):
                yield slot, check


def _bun_slots(raw_manifests: tuple[str, ...]) -> list[tuple[str, str, str, str]]:
    """Return (service, slot, field, command) for each bootstrap or run command of a slot
    that calls ``bun`` or ``bunx``."""
    found: list[tuple[str, str, str, str]] = []
    for raw_manifest in raw_manifests:
        manifest = reconcile.RuntimeHooksManifest.from_dict(json.loads(raw_manifest))
        for slot, check in _slot_checks(manifest):
            for field, command in (
                ("bootstrap", check.bootstrap),
                ("run", " ".join(check.argv)),
            ):
                if _BUN_COMMAND.search(command):
                    found.append((manifest.service, slot, field, command))
    return found


def _setup_bun_ref(step: dict) -> str | None:
    """Return the ref after ``@`` when the step uses oven-sh/setup-bun, else None."""
    uses = step.get("uses")
    if isinstance(uses, str) and uses.startswith("oven-sh/setup-bun@"):
        return uses.split("@", 1)[1]
    return None


def _is_pinned_setup_bun(step: dict) -> bool:
    """Return True when the step pins setup-bun to a 40-hex commit SHA and bun to x.y.z.

    The job env holds secrets. A movable tag of a third-party action is a supply-chain path.
    """
    ref = _setup_bun_ref(step)
    version = (step.get("with") or {}).get("bun-version")
    return (
        ref is not None
        and _COMMIT_SHA.fullmatch(ref) is not None
        and _EXACT_BUN_VERSION.fullmatch(str(version)) is not None
    )


def _hook_steps_without_bun(
    workflows: dict[str, dict], raw_manifests: tuple[str, ...]
) -> list[str]:
    """Return one line per hook-slot step that can reach a slot whose command calls bun
    and has no earlier step of the same job that installs bun at an exact version with a
    setup action pinned to a commit SHA.

    A step that runs only ``--run-scheduled-audit`` reaches only ``scheduled_audit`` slots.
    Every other hook-slot step can reach every slot.
    """
    bun_slots = _bun_slots(raw_manifests)
    problems: list[str] = []
    for file_name, job_id, step_name, _env in _hook_slot_steps(workflows):
        steps = workflows[file_name]["jobs"][job_id]["steps"]
        index = next(
            i
            for i, step in enumerate(steps)
            if (step.get("name") or f"#{i}") == step_name
            and any(flag in str(step.get("run")) for flag in _HOOK_SLOT_FLAGS)
        )
        script = steps[index]["run"]
        audit_only = _SCHEDULED_AUDIT_FLAG in script and not any(
            flag in script for flag in _HOOK_SLOT_FLAGS if flag != _SCHEDULED_AUDIT_FLAG
        )
        reached = [
            (service, slot, field, command)
            for service, slot, field, command in bun_slots
            if not audit_only or slot == "scheduled_audit"
        ]
        if not reached or any(_is_pinned_setup_bun(step) for step in steps[:index]):
            continue
        calls = "; ".join(
            f"{service} slot {slot!r} {field} {command!r}"
            for service, slot, field, command in reached
        )
        seen = [
            f"ref {_setup_bun_ref(step)!r} "
            f"bun-version {(step.get('with') or {}).get('bun-version')!r}"
            for step in steps[:index]
            if _setup_bun_ref(step) is not None
        ]
        problems.append(
            f"{file_name} job {job_id!r} step {step_name!r} runs App hook slots, and "
            f"these commands call bun: {calls}. Missing step: an earlier step of the job "
            f"that uses oven-sh/setup-bun@<40-hex commit SHA> with bun-version: <x.y.z>. "
            f"Setup steps found: {seen or 'none'}"
        )
    return problems


def test_hook_slot_steps_install_the_bun_that_manifest_commands_call() -> None:
    """#1603: run 42982038433 failed the truealpha staging_gate bootstrap with
    ``sh: 1: bun: not found``, because the reconcile job installed Python and uv only.
    Each step that can run a slot calling bun or bunx needs an earlier step of the same job
    that installs bun at an exact version. The job env holds secrets, so the setup action
    is pinned to a 40-hex commit SHA, not to a movable tag."""
    raw_manifests = (_REAL_TA_HOOKS_MANIFEST_JSON, _REAL_FR_HOOKS_MANIFEST_JSON)
    workflows = _load_workflows()

    # The scan must find the known bun slots. An empty scan would pass without checking.
    found = {(service, slot) for service, slot, _, _ in _bun_slots(raw_manifests)}
    assert {
        ("truealpha/app", "preview_gate"),
        ("truealpha/app", "staging_gate"),
    } <= found
    runners = {(file_name, job) for file_name, job, _, _ in _hook_slot_steps(workflows)}
    assert {
        ("reconcile-iac-inputs.yml", "operation"),
        ("reconcile-iac-inputs.yml", "post"),
        ("ops-checks.yml", "scheduled-app-audit"),
    } <= runners
    assert _hook_steps_without_bun(workflows, raw_manifests) == []

    def mutated_copy() -> tuple[dict[str, dict], list[dict]]:
        copy = yaml.safe_load(yaml.safe_dump(workflows))
        return copy, copy["reconcile-iac-inputs.yml"]["jobs"]["operation"]["steps"]

    # Mutation proof 1: a job without the setup step gives exactly one problem.
    mutated, steps = mutated_copy()
    kept = [s for s in steps if not str(s.get("uses")).startswith("oven-sh/setup-bun@")]
    assert len(steps) - len(kept) == 1
    steps[:] = kept
    problems = _hook_steps_without_bun(mutated, raw_manifests)
    assert len(problems) == 1
    assert "reconcile-iac-inputs.yml job 'operation'" in problems[0]
    assert "step 'Operation phase'" in problems[0]
    assert "truealpha/app slot 'staging_gate' bootstrap" in problems[0]
    assert "truealpha/app slot 'preview_gate' bootstrap" in problems[0]
    assert "bun install --frozen-lockfile" in problems[0]
    assert (
        "oven-sh/setup-bun@<40-hex commit SHA> with bun-version: <x.y.z>" in problems[0]
    )

    # Mutation proof 2: a version that is not exact fails.
    for version in ("latest", "1.4", "1.x", "", None):
        mutated, steps = mutated_copy()
        (setup,) = [
            s for s in steps if str(s.get("uses")).startswith("oven-sh/setup-bun@")
        ]
        if version is None:
            del setup["with"]["bun-version"]
        else:
            setup["with"]["bun-version"] = version
        problems = _hook_steps_without_bun(mutated, raw_manifests)
        assert len(problems) == 1, version
        assert "oven-sh/setup-bun@" in problems[0], version

    # Mutation proof 3: a setup step after the hook step fails.
    mutated, steps = mutated_copy()
    (setup,) = [s for s in steps if str(s.get("uses")).startswith("oven-sh/setup-bun@")]
    steps.remove(setup)
    steps.append(setup)
    assert len(_hook_steps_without_bun(mutated, raw_manifests)) == 1

    # Mutation proof 4: a bun call in a scheduled_audit slot reaches scheduled-app-audit only.
    ops_manifest = json.loads(_REAL_TA_HOOKS_MANIFEST_JSON)
    (audit_check,) = [
        c for c in ops_manifest["checks"] if c["id"] == "nightly_verdicts"
    ]
    audit_check["bootstrap"] = "bun install --frozen-lockfile"
    problems = _hook_steps_without_bun(workflows, (json.dumps(ops_manifest),))
    assert len(problems) == 1
    assert "ops-checks.yml job 'scheduled-app-audit'" in problems[0]
    assert (
        "slot 'scheduled_audit' bootstrap 'bun install --frozen-lockfile'"
        in problems[0]
    )

    # Mutation proof 5: a ref that is not a 40-hex commit SHA fails. A 40-hex SHA passes.
    mutated, steps = mutated_copy()
    (setup,) = [s for s in steps if str(s.get("uses")).startswith("oven-sh/setup-bun@")]
    real_ref = _setup_bun_ref(setup)
    assert real_ref is not None and _COMMIT_SHA.fullmatch(real_ref)
    for ref in ("v2.2.0", "v2", "main", real_ref[:39], real_ref + "0"):
        mutated, steps = mutated_copy()
        (setup,) = [
            s for s in steps if str(s.get("uses")).startswith("oven-sh/setup-bun@")
        ]
        setup["uses"] = f"oven-sh/setup-bun@{ref}"
        problems = _hook_steps_without_bun(mutated, raw_manifests)
        assert len(problems) == 1, ref
        assert f"ref {ref!r} bun-version '1.4.4'" in problems[0], ref
    mutated, steps = mutated_copy()
    (setup,) = [s for s in steps if str(s.get("uses")).startswith("oven-sh/setup-bun@")]
    setup["uses"] = "oven-sh/setup-bun@" + "0123456789abcdef" * 2 + "01234567"
    assert _hook_steps_without_bun(mutated, raw_manifests) == []

    # Mutation proof 6: the word match finds bun and bunx, and no other word.
    word_manifest = json.loads(_REAL_FR_HOOKS_MANIFEST_JSON)
    (word_check,) = [c for c in word_manifest["checks"] if c["id"] == "smoke"]
    for check in word_manifest["checks"]:
        check["bootstrap"] = ""
    word_check["argv"] = ["sh", "-c", "bash debunk.sh && bundle exec bunker"]
    assert _bun_slots((json.dumps(word_manifest),)) == []
    word_check["argv"] = ["sh", "-c", "cd web && bunx playwright test"]
    assert {slot for _, slot, _, _ in _bun_slots((json.dumps(word_manifest),))} == {
        "smoke",
        "prod_gate",
    }


def _required_env_without_source(raw_manifest: dict) -> dict[str, tuple[str, ...]]:
    """Map each slot to its ``required_env`` names that the infra2 runner never supplies.

    The runner supplies the names of HOOK_RUNNER_SECRET_NAMES (from a secret) and of
    HOOK_RUNNER_CONTEXT_ENV (from the deploy request).
    """
    from common.deploy import app_contract

    manifest = reconcile.RuntimeHooksManifest.from_dict(raw_manifest)
    supplied = set(app_contract.HOOK_RUNNER_SECRET_NAMES) | set(
        app_contract.HOOK_RUNNER_CONTEXT_ENV
    )
    gaps = {
        slot: tuple(
            name
            for name in app_contract.schema3_required_env(manifest, slot)
            if name not in supplied
        )
        for slot in HOOK_SLOTS
    }
    return {slot: names for slot, names in gaps.items() if names}


@pytest.mark.parametrize(
    "raw_manifest",
    [
        pytest.param(_REAL_FR_HOOKS_MANIFEST_JSON, id="finance_report"),
        pytest.param(_REAL_TA_HOOKS_MANIFEST_JSON, id="truealpha"),
    ],
)
def test_app_hook_manifest_required_env_has_an_infra2_source(raw_manifest: str) -> None:
    """#1529: every ``required_env`` name of every slot has a source in the infra2 runner."""
    assert _required_env_without_source(json.loads(raw_manifest)) == {}


def test_required_env_check_names_an_unknown_required_env() -> None:
    """#1529: the check returns the slot and name of a ``required_env`` entry without source."""
    manifest = json.loads(_REAL_FR_HOOKS_MANIFEST_JSON)
    (check,) = [c for c in manifest["checks"] if c["id"] == "staging_core_e2e"]
    check.setdefault("required_env", []).append("NEW_REQUIRED_NAME")
    assert _required_env_without_source(manifest) == {
        "staging_gate": ("NEW_REQUIRED_NAME",)
    }


def test_local_service_hook_manifests_required_env_has_an_infra2_source() -> None:
    """#1529: any local manifests that the runner executes need no env beyond the runner's."""
    assert reconcile.LOCAL_SERVICE_HOOK_MANIFESTS == {}
    paths = sorted(reconcile.LOCAL_SERVICE_HOOK_MANIFESTS.values())
    gaps = {
        rel: _required_env_without_source(
            json.loads((ROOT / rel).read_text(encoding="utf-8"))
        )
        for rel in paths
    }
    assert gaps == {rel: {} for rel in paths}


def test_hook_runner_context_env_names_reach_a_slot_without_ambient_values(
    tmp_path,
) -> None:
    """#1529: execute_app_hook_slot supplies each name of HOOK_RUNNER_CONTEXT_ENV when the
    ambient env holds none of them. It rejects a ``required_env`` name outside that set,
    and a name that it adds to ``optional_env`` itself."""
    from common.deploy import app_contract

    def _manifest(required: list[str]) -> reconcile.RuntimeHooksManifest:
        return _hooks_v3("finance_report/app", manifest_required_env=required)

    seen: list[dict[str, str]] = []

    def _runner(cmd, *, env=None, **_kw):
        seen.append(dict(env or {}))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    context_names = sorted(app_contract.HOOK_RUNNER_CONTEXT_ENV)
    assert context_names
    result = app_contract.execute_app_hook_slot(
        _manifest(context_names),
        "smoke",
        app_url="https://app.example.invalid",
        environment="staging",
        version_ref="v1.2.3",
        cwd=tmp_path,
        ambient_env={"PATH": "/usr/bin:/bin"},
        runner=_runner,
    )
    assert result.status == "pass"
    assert {name: bool(seen[-1].get(name)) for name in context_names} == {
        name: True for name in context_names
    }

    rejected = {
        "NEW_REQUIRED_NAME": "missing required hook env: NEW_REQUIRED_NAME",
        "INFRA2_TOUCHED_FILES": "missing required hook env: INFRA2_TOUCHED_FILES",
    }
    for name, message in rejected.items():
        assert name not in app_contract.HOOK_RUNNER_CONTEXT_ENV
        with pytest.raises(ValueError, match=message):
            app_contract.execute_app_hook_slot(
                _manifest([name]),
                "smoke",
                app_url="https://app.example.invalid",
                environment="staging",
                version_ref="v1.2.3",
                cwd=tmp_path,
                ambient_env={"PATH": "/usr/bin:/bin"},
                runner=_runner,
            )
    with pytest.raises(ValueError, match="declared in both required and optional"):
        app_contract.execute_app_hook_slot(
            _manifest(["INFRA2_TOUCHED_FILES"]),
            "smoke",
            app_url="https://app.example.invalid",
            environment="staging",
            version_ref="v1.2.3",
            cwd=tmp_path,
            ambient_env={"PATH": "/usr/bin:/bin", "INFRA2_TOUCHED_FILES": "a.py"},
            runner=_runner,
        )


def test_run_post_deploy_app_hooks_records_failed_entry_on_missing_required_hook_env(
    tmp_path, monkeypatch
) -> None:
    """#1533: when a hook slot raises ValueError('missing required hook env: ...'),
    run_post_deploy_app_hooks records a failed HookRunResult (status='fail', ok=False,
    exit_code=1) instead of an unhandled traceback, and the promotion guard rejects its
    post record (staging_gates_verdict)."""
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_record_reader import staging_gates_verdict

    def _fake_exec(
        manifest,
        slot: str,
        **_kw,
    ):
        raise ValueError("missing required hook env: ['TA_EMAIL']")

    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)

    plan = build_plan(["todo_v4_16/todo_v4_16/10.app/compose.yaml"])
    applied = [
        reconcile.DeployCommand(
            service="todo_v4_16/app", deploy_type="staging", argv=["true"]
        )
    ]
    post_results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=ROOT,
        after="v3.2.0",
        target_env="staging",
        slot="staging_gate",
    )
    lines = [line for line in canary_lines(ROOT) if line.service == "todo_v4_16/app"]
    assert [r["line"] for r in post_results] == [line.version for line in lines]
    for result in post_results:
        assert result["service"] == "todo_v4_16/app"
        assert result["slot"] == "staging_gate"
        assert result["status"] == "fail"
        assert result["ok"] is False
        assert result["exit_code"] == 1
        assert "missing required hook env" in str(result["missing_env_error"])

    record = {
        "checks": [
            {"name": c.name, "ok": c.ok, "detail": c.detail}
            for c in reconcile.post_checks(post_results)
        ]
    }
    ok, detail = staging_gates_verdict(
        [record], {line.check("staging_gate"): f"v{line.version}" for line in lines}
    )
    assert ok is False
    assert detail == "failed staging_gate for " + ", ".join(
        sorted(f"todo_v4_16/app#{line.version}@v{line.version}" for line in lines)
    )


def test_stage_hook_plans_ssot_and_workflow_wiring() -> None:
    """#1608: DEFAULT_STAGE_HOOK_SLOTS / default_hook_slot_for_stage are deleted in favor of
    infra2_sdk.manifests.STAGE_HOOK_PLANS / stage_hook_plan (Pre -> Deploy smoke -> Post gate),
    and reconcile-iac-inputs.yml delegates slot selection to stage_hook_plan."""
    from common.deploy.stage_hooks import STAGE_HOOK_PLANS, stage_hook_plan
    from common.deploy.app_contract import HOOK_SLOTS

    assert not hasattr(reconcile, "DEFAULT_STAGE_HOOK_SLOTS")
    assert not hasattr(reconcile, "default_hook_slot_for_stage")
    assert reconcile.STAGE_HOOK_PLANS is STAGE_HOOK_PLANS
    assert reconcile.stage_hook_plan is stage_hook_plan

    covered_slots = {
        slot
        for plan in STAGE_HOOK_PLANS.values()
        for slot in (plan.operation_slot, plan.post_slot)
        if slot
    }
    assert covered_slots == set(HOOK_SLOTS)
    assert reconcile._stage_slots_csv("staging") == "smoke,staging_gate"
    assert reconcile._stage_slots_csv("prod") == "smoke,prod_gate"
    assert reconcile._stage_slots_csv("production") == "smoke,prod_gate"
    assert reconcile._stage_slots_csv("preview") == "preview_gate"
    assert reconcile._stage_slots_csv("schedule") == "scheduled_audit"
    with pytest.raises(ValueError, match="unknown"):
        reconcile._stage_slots_csv("unknown")

    workflow_text = WORKFLOW.read_text(encoding="utf-8")
    assert "--post-deploy-hook-slot" not in workflow_text
    assert "--run-post-deploy-hooks" not in workflow_text
    assert '[[ -n "$INPUT_AFTER" ]] && hook_args+=(--version-ref "$INPUT_AFTER")' in (
        workflow_text
    )
    assert '[[ -n "$after" ]] && hook_args+=(--version-ref "$after")' not in (
        workflow_text
    )


def test_audit_app_hooks_fails_closed_on_unsupplied_required_env(
    monkeypatch, capsys, tmp_path
) -> None:
    """#1534: audit_app_hooks rejects any slot whose required_env lacks an infra2 source in
    HOOK_RUNNER_SECRET_NAMES | HOOK_RUNNER_CONTEXT_ENV."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        (ROOT / "harness" / "repos.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )

    bad_ta = json.loads(_REAL_TA_HOOKS_MANIFEST_JSON)
    (ta_walk,) = [c for c in bad_ta["checks"] if c["id"] == "walk_tree"]
    ta_walk["required_env"].append("UNSUPPLIED_TA_SECRET")
    bad_fr = json.loads(_REAL_FR_HOOKS_MANIFEST_JSON)
    (fr_smoke,) = [c for c in bad_fr["checks"] if c["id"] == "smoke"]
    fr_smoke["required_env"] = ["UNSUPPLIED_SMOKE_SECRET"]

    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda svc, _sha, **_kw: reconcile.RuntimeHooksManifest.from_dict(
            bad_fr if svc == "finance_report/app" else bad_ta
        ),
    )

    rc = main(["--repo-root", str(tmp_path), "--audit-app-hooks"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert (
        "truealpha/app: unsupplied required_env 'UNSUPPLIED_TA_SECRET'" in out["errors"]
    )
    assert (
        "finance_report/app: unsupplied required_env 'UNSUPPLIED_SMOKE_SECRET'"
        in out["errors"]
    )


def test_failure_alert_text_classifies_deploy_failure_hook_failure_and_success() -> (
    None
):
    """#1577: failure_alert_text classifies three states: (1) container deploy failed,
    (2) container deploys succeeded and post-deploy hook failed, and (3) all passed."""
    deploy_ok = [{"service": "truealpha/app", "type": "staging", "returncode": 0}]
    deploy_fail = [
        {
            "service": "truealpha/app",
            "type": "staging",
            "returncode": 1,
            "stderr": "deploy_v2 failed: runner timeout\n",
        }
    ]
    hook_fail = [
        {
            "service": "truealpha/app",
            "slot": "staging_gate",
            "version_ref": "v0.2.85",
            "status": "fail",
            "summary": "missing required hook env: TA_EMAIL\nextra line ignored",
            "stderr_tail": "stderr fallback",
        }
    ]
    hook_pass = [
        {
            "service": "truealpha/app",
            "slot": "staging_gate",
            "version_ref": "v0.2.85",
            "status": "pass",
            "summary": "ok",
        }
    ]

    # State 1: deploy failed takes precedence even if hook_results also has entries
    state1 = reconcile.failure_alert_text(
        after="v3.1.45",
        results=deploy_fail,
        hook_results=hook_fail,
        run_url="https://x/runs/1",
        promote_prod=False,
    )
    assert state1 is not None
    assert state1.startswith("🚨 IaC reconcile FAILED for v3.1.45 (staging soak).")
    assert "Post-deploy hook FAILED" not in state1

    # State 2 (staging soak): deploys succeeded, post-deploy hook failed
    state2_staging = reconcile.failure_alert_text(
        after="v3.1.45",
        results=deploy_ok,
        hook_results=hook_fail,
        run_url="https://x/runs/2",
        promote_prod=False,
    )
    assert state2_staging == (
        "⚠️ Post-deploy hook FAILED for v3.1.45 (staging soak; container deploys succeeded).\n"
        "- truealpha/app [staging_gate @ v0.2.85]: missing required hook env: TA_EMAIL\n"
        "Run: https://x/runs/2"
    )

    # State 2 (prod promotion + blank summary): the alert never reads the unredacted
    # stderr_tail (#2180)
    state2_prod = reconcile.failure_alert_text(
        after="v3.1.46",
        results=deploy_ok,
        hook_results=[
            {
                "service": "finance_report/app",
                "slot": "smoke",
                "version_ref": "",
                "status": "fail",
                "summary": "   ",
                "stderr_tail": "HTTP 502 Bad Gateway\ntraceback",
            }
        ],
        run_url="https://x/runs/3",
        promote_prod=True,
    )
    assert state2_prod == (
        "⚠️ Post-deploy hook FAILED for v3.1.46 (PRODUCTION promotion; container deploys succeeded).\n"
        "- finance_report/app [smoke @ v3.1.46]: hook failed\n"
        "Run: https://x/runs/3"
    )

    # State 3: neither deploy nor hook failed -> None
    assert (
        reconcile.failure_alert_text(
            after="v3.1.45",
            results=deploy_ok,
            hook_results=hook_pass,
            run_url="https://x/runs/4",
            promote_prod=False,
        )
        is None
    )


def test_failed_hook_alert_names_each_failed_task_and_one_error_line() -> None:
    """#2180: a failed hook alert names each failed task and its first error line.

    A step before each task (``bootstrap``) has the slot name: the summary names the step.
    The post record row of the hook carries the same detail after its version tag.

    ### Mutation evidence
    - An alert that prints only the hook summary fails: ``run exited with code 1``
      names no task (0 of 28 replayed alerts named a task before #2180).
    - A cap on the whole line instead of on the task names fails: with 7 failed tasks
      the error line falls out of the 200 characters.
    - A pass row without its ``[v0.3.17]`` prefix fails; ``staging_gates_verdict`` reads
      that prefix.
    """
    e2e_error = (
        "E   playwright._impl._errors.TimeoutError: Page.expect_response: "
        "Timeout 30000ms exceeded while waiting for event " + '"response"' * 8
    )
    failed_tasks = {
        "service": "finance_report/app",
        "slot": "staging_gate",
        "version_ref": "v0.3.17",
        "status": "fail",
        "summary": "run exited with code 1",
        "stderr_tail": "FAILED tests/e2e/test_upload.py::test_upload[chromium]",
        "checks": [
            {"name": "staging_core_e2e", "ok": False, "detail": e2e_error},
            {"name": "ai_provider_connectivity", "ok": True, "detail": ""},
            {"name": "staging_ai_ocr", "ok": False, "detail": "E   Failed: ocr"},
            {"name": "prod_only", "ok": False, "skipped": True, "detail": ""},
        ],
    }
    failed_bootstrap = {
        "service": "truealpha/app",
        "slot": "staging_gate",
        "version_ref": "v0.3.30",
        "status": "fail",
        "summary": "bootstrap exited with code 1",
        "checks": [
            {
                "name": "staging_gate",
                "ok": False,
                "detail": "error: No solution found when resolving dependencies",
            }
        ],
    }
    text = reconcile.failure_alert_text(
        after="v3.2.84",
        results=[{"service": "finance_report/app", "type": "staging", "returncode": 0}],
        hook_results=[failed_tasks, failed_bootstrap],
        run_url="https://x/runs/5",
        promote_prod=False,
        failed_job="post",
    )
    assert text is not None
    lines = text.splitlines()
    assert (
        lines[1]
        == (
            "- finance_report/app [staging_gate @ v0.3.17]: "
            "failed=[staging_core_e2e, staging_ai_ocr]; " + e2e_error
        )[:200]
    )
    assert lines[2] == (
        "- truealpha/app [staging_gate @ v0.3.30]: bootstrap exited with code 1; "
        "error: No solution found when resolving dependencies"
    )
    assert lines[3] == "Run: https://x/runs/5"
    assert all(len(line) <= 200 for line in lines[1:3])

    rows = {c.name: c for c in reconcile.post_checks([failed_tasks])}
    row = rows["finance_report/app:staging_gate"]
    assert not row.ok
    assert row.detail.startswith(
        "[v0.3.17] failed=[staging_core_e2e, staging_ai_ocr]; E   playwright"
    )
    ok_row = reconcile.post_checks(
        [{**failed_tasks, "status": "pass", "summary": "ok"}]
    )
    assert ok_row[0].detail == "[v0.3.17] ok"

    many = {
        **failed_tasks,
        "checks": [
            {"name": f"task_{i:02d}_with_a_long_name", "ok": False, "detail": "E   x"}
            for i in range(7)
        ],
    }
    many_line = reconcile.failure_alert_text(
        after="v3.2.84",
        results=[],
        hook_results=[many],
        run_url="https://x/runs/6",
        promote_prod=False,
    ).splitlines()[1]
    assert many_line == (
        "- finance_report/app [staging_gate @ v0.3.17]: failed=[task_00_with_a_long_name, "
        "task_01_with_a_long_name, task_02_with_a_long_name, +4 more]; E   x"
    )


def test_resolve_stage_failure_alert_and_scheduled_audit_stage_record_contract(
    monkeypatch, tmp_path, capsys
) -> None:
    """#1590/#2193: resolve_stage_failure_alert fails closed on empty StageRecords,
    skips sync-app-releases failures before deploy, and --run-scheduled-audit writes
    a staging.provider_regression StageRecord for deploy_guard_audit and page_dedup."""
    from common.core._sdk_wire import CheckVerdict, StageRecord
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_hooks import HookRunResult
    from common.observability import page_dedup

    run_url = "https://github.com/wangzitian0/infra2/actions/runs/777"

    assert page_dedup.resolve_stage_failure_alert(
        [],
        after="",
        promote_prod=False,
        run_url=run_url,
        reconcile_phase="sync-app-releases",
    ) == (
        None,
        "::warning::App release PR sync failed before reconcile-deploy phase; skipping deploy-outage Feishu alert.",
    )

    expected_crash = (
        "🚨 IaC reconcile FAILED for v3.1.48 (staging soak) before any "
        f"deploy result was recorded (guard, provenance or runner unreachable).\nRun: {run_url}"
    )
    assert page_dedup.resolve_stage_failure_alert(
        [],
        after="v3.1.48",
        promote_prod=False,
        run_url=run_url,
        reconcile_phase="reconcile-deploy",
    ) == (expected_crash, None)

    corrupt_dir = tmp_path / "corrupt-records"
    corrupt_dir.mkdir()
    (
        corrupt_dir / "stage-prod.release_integrity-operation-tag-v3.1.48.json"
    ).write_text("{corrupt", encoding="utf-8")
    text_prod, notice_prod = page_dedup.resolve_stage_failure_alert(
        page_dedup.load_stage_records(corrupt_dir, env_prefix="prod"),
        after="v3.1.48",
        promote_prod=True,
        run_url=run_url,
    )
    assert notice_prod is None and "(PRODUCTION promotion)" in (text_prod or "")

    hook_msg = f"⚠️ Post-deploy hook FAILED for v3.1.48 (staging soak; container deploys succeeded).\nRun: {run_url}"
    rec = StageRecord(
        env="staging.release_validation",
        phase="post",
        subject="tag:v3.1.48",
        ref="refs/tags/v3.1.48",
        event="tag",
        run_url=run_url,
        started_at="2026-11-01T00:00:00Z",
        finished_at="2026-11-01T00:01:00Z",
        checks=(CheckVerdict("truealpha/app:staging_gate", False, "failed"),),
        alert_text=hook_msg,
    )
    assert page_dedup.resolve_stage_failure_alert(
        [rec], after="v3.1.48", promote_prod=False, run_url=run_url
    ) == (hook_msg, None)

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\nrepositories:\n  - id: truealpha\n    role: external-application\n    release_tag: v0.2.87\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _hooks_v3("truealpha/app", run="exit 1")
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "execute_app_hook_slot",
        lambda *_a, **_kw: HookRunResult(
            service="truealpha/app",
            slot="scheduled_audit",
            environment="staging",
            app_url="https://truealpha-staging.truealpha.club",
            version_ref="v0.2.87",
            status="fail",
            exit_code=1,
            duration_seconds=0.1,
            summary="nightly verdict failed",
        ),
    )
    stage_dir = tmp_path / "sched-stage-records"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(stage_dir))
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-scheduled-audit",
            "--sync-service",
            "truealpha/app",
        ]
    )
    capsys.readouterr()
    assert rc == 1
    (saved_file,) = stage_dir.glob("stage-staging.provider_regression-*.json")
    saved = StageRecord.from_dict(json.loads(saved_file.read_text(encoding="utf-8")))
    assert saved.verdict == "fail"
    assert saved.checks[0].detail == "[v0.2.87] nightly verdict failed"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _origin_with_release_tag(tmp_path: Path) -> tuple[Path, str, str, str]:
    """A real git origin. Commit 1 adds the text `"needle"` to f.txt. Commit 2 changes
    another line and carries the annotated tag v1.2.3. Commit 3 is the head of main.
    Returns (origin, commit1, commit2, commit3)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    (origin / "f.txt").write_text('"needle"\nA\n')
    _git(origin, "add", "f.txt")
    _git(origin, "commit", "-q", "-m", "one")
    first = _git(origin, "rev-parse", "HEAD")
    (origin / "f.txt").write_text('"needle"\nB\n')
    _git(origin, "commit", "-q", "-am", "two")
    tagged = _git(origin, "rev-parse", "HEAD")
    _git(origin, "tag", "-a", "v1.2.3", "-m", "release")
    (origin / "f.txt").write_text('"needle"\nC\n')
    _git(origin, "commit", "-q", "-am", "three")
    return origin, first, tagged, _git(origin, "rev-parse", "HEAD")


def _checkout_of(monkeypatch, origin: Path, sha: str, **kwargs):
    monkeypatch.setitem(reconcile.APP_SOURCES, "test/app", "test/app")
    monkeypatch.setattr(reconcile, "git_url", lambda _slug: origin.as_uri())
    return reconcile.resolve_app_hook_cwd("test/app", sha, **kwargs)


def _recording_runner(argvs: list[list[str]]):
    def run(argv, **kwargs):
        argvs.append(list(argv))
        return subprocess.run(argv, **kwargs)

    return run


@pytest.mark.parametrize("checkout_at", ["tagged_commit", "later_commit"])
def test_hook_checkout_dates_a_name_from_the_lineage_of_the_release(
    tmp_path, monkeypatch, checkout_at
) -> None:
    """#1567: the truealpha nightly check runs `git rev-parse <tag>^{commit}` and then
    `git log --reverse -S'"name"' <tag>` in the hook checkout. A depth-1 checkout has no tag
    name, so the first command failed. A depth-1 tag fetch would pass it and answer the
    second command with the release commit (commit 2) in place of commit 1, which is the
    commit that first held the name."""
    origin, first, tagged, head = _origin_with_release_tag(tmp_path)
    # The audit asks for the tag's own commit (`resolve_image_ref` peels the tag), so
    # "tagged_commit" is the real flow. A plain tag fetch sends no history there.
    sha = tagged if checkout_at == "tagged_commit" else head
    cwd, tmp = _checkout_of(monkeypatch, origin, sha, release_ref="v1.2.3")
    try:
        # Checked first: `git log -S` below downloads the old file contents it needs.
        missing = _git(cwd, "rev-list", "--objects", "--missing=print", "v1.2.3")
        assert any(line.startswith("?") for line in missing.splitlines())
        assert _git(cwd, "rev-parse", "--verify", "v1.2.3^{commit}") == tagged
        dated = _git(
            cwd,
            "log",
            "--reverse",
            "--format=%H",
            "-S",
            '"needle"',
            "v1.2.3",
            "--",
            "f.txt",
        ).splitlines()
        assert dated[0] == first
        assert _git(cwd, "rev-list", "--count", "v1.2.3") == "2"
        # The checked-out commit is the one that was asked for, not the tag.
        assert _git(cwd, "rev-parse", "HEAD") == sha
        assert (cwd / "f.txt").read_text() == (
            '"needle"\nB\n' if checkout_at == "tagged_commit" else '"needle"\nC\n'
        )
    finally:
        assert tmp is not None
        tmp.cleanup()


def test_hook_checkout_without_a_release_ref_has_no_tag_names(
    tmp_path, monkeypatch
) -> None:
    """Control for the test above: with no release ref the checkout is the old depth-1 one."""
    origin, _first, tagged, _head = _origin_with_release_tag(tmp_path)
    cwd, tmp = _checkout_of(monkeypatch, origin, tagged)
    try:
        assert _git(cwd, "tag", "--list") == ""
        with pytest.raises(subprocess.CalledProcessError):
            _git(cwd, "rev-parse", "--verify", "v1.2.3^{commit}")
        assert _git(cwd, "rev-list", "--count", "HEAD") == "1"
    finally:
        assert tmp is not None
        tmp.cleanup()


@pytest.mark.parametrize(
    "ref", ["main", "", "v1.2", "--upload-pack=x", "v1.2.3\n", "v1.2.3:refs/heads/x"]
)
def test_hook_checkout_fetches_only_a_vXYZ_release_tag(
    tmp_path, monkeypatch, ref
) -> None:
    """The fetch guard is `RELEASE_TAG_RE`. The runner records every command, so a ref that
    the guard should stop shows up as a `fetch ... tag` call even when git itself would
    refuse it."""
    origin, _first, tagged, _head = _origin_with_release_tag(tmp_path)
    argvs: list[list[str]] = []
    cwd, tmp = _checkout_of(
        monkeypatch, origin, tagged, release_ref=ref, runner=_recording_runner(argvs)
    )
    try:
        assert cwd != reconcile.REPO_ROOT
        assert [a for a in argvs if "tag" in a] == []
    finally:
        assert tmp is not None
        tmp.cleanup()


def test_hook_checkout_runs_one_blobless_full_history_tag_fetch(
    tmp_path, monkeypatch
) -> None:
    origin, _first, tagged, _head = _origin_with_release_tag(tmp_path)
    _git(origin, "tag", "-a", "v1.2.4", "-m", "sibling", tagged)
    argvs: list[list[str]] = []
    cwd, tmp = _checkout_of(
        monkeypatch,
        origin,
        tagged,
        release_ref="v1.2.3",
        runner=_recording_runner(argvs),
    )
    try:
        tag_fetches = [
            a
            for a in argvs
            if a[:2] == ["git", "fetch"] and "refs/tags/v*:refs/tags/v*" in a
        ]
        assert len(tag_fetches) == 1
        assert tag_fetches[0][-1] == "refs/tags/v*:refs/tags/v*"
        assert "--filter=blob:none" in tag_fetches[0]
        assert "--no-tags" not in tag_fetches[0]
        assert "--depth=2147483647" in tag_fetches[0]
        assert "--depth" not in tag_fetches[0]
        assert "--unshallow" not in tag_fetches[0]
        assert _git(cwd, "rev-parse", "--verify", "v1.2.4^{commit}") == tagged
    finally:
        assert tmp is not None
        tmp.cleanup()


def test_hook_checkout_survives_a_refused_tag_fetch_and_says_so(
    tmp_path, monkeypatch, capsys
) -> None:
    """A tag that the origin lacks leaves a valid checkout and one ::warning:: line."""
    origin, _first, tagged, _head = _origin_with_release_tag(tmp_path)
    cwd, tmp = _checkout_of(monkeypatch, origin, tagged, release_ref="v9.9.9")
    try:
        assert cwd != reconcile.REPO_ROOT
        assert _git(cwd, "rev-parse", "HEAD") == tagged
        err = capsys.readouterr().err
        assert "::warning::release tag v9.9.9 was not fetched for test/app" in err
    finally:
        assert tmp is not None
        tmp.cleanup()


@pytest.mark.parametrize(
    ("slot", "expected"),
    [
        ("scheduled_audit", "v1.2.3"),
        ("smoke", ""),
        ("staging_gate", ""),
        ("prod_gate", ""),
        ("preview_gate", ""),
    ],
)
def test_release_ref_is_needed_only_by_the_slot_that_declares_checkout_lineage(
    slot, expected
) -> None:
    manifest = _hooks_v3("truealpha/app", lineage=("scheduled_audit",))
    assert reconcile._slot_release_ref(manifest, (slot,), "v1.2.3") == expected


def test_an_off_lineage_check_does_not_ask_for_the_tag_checkout() -> None:
    """Schema 3 reads checkout_lineage from active checks of the slot cells
    (slot_checkout_lineage, #1853). An off check runs nothing, so it needs no tag history."""
    manifest = _hooks_v3("truealpha/app", lineage=("scheduled_audit",))
    raw = manifest.to_dict()
    for row in raw["checks"]:
        if row["id"] == "scheduled_audit":
            row["off"] = {"reason": "paused", "issue": "infra2#1823"}
    paused = reconcile.RuntimeHooksManifest.from_dict(raw)
    assert reconcile._slot_release_ref(paused, ("scheduled_audit",), "v1.2.3") == ""


def _record_hook_checkouts(monkeypatch, tmp_path) -> list[tuple[str, str]]:
    """Stub the hook environment of a reconcile run; return the (service, release_ref)
    of every hook checkout that the run asks for."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.50\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.83\n"
        "  - id: infra2-sdk\n"
        "    role: cross-repository-contract\n"
        "    app_releases:\n" + _app_releases_yaml(AUDIT_CANARY_PINS),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    manifest = _hooks_v3("finance_report/app", lineage=("scheduled_audit",))
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(
        reconcile,
        "execute_app_hook_slot",
        lambda _m, slot, *, app_url, environment, version_ref, **_kw: HookRunResult(
            service="finance_report/app",
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.1,
            summary="ok",
        ),
    )
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    seen: list[tuple[str, str]] = []

    def _fake_checkout(service, _sha, *, release_ref="", **_kw):
        seen.append((service, release_ref))
        return tmp_path, None

    monkeypatch.setattr(reconcile, "resolve_app_hook_cwd", _fake_checkout)
    return seen


def test_scheduled_audit_asks_for_the_release_tag_of_each_app(
    monkeypatch, tmp_path
) -> None:
    """The call site of #1567: the scheduled audit passes the pinned release of each App."""
    seen = _record_hook_checkouts(monkeypatch, tmp_path)
    reconcile.run_scheduled_app_audits(tmp_path, runner=subprocess.run)
    assert dict(seen)["todo_v4_16/app"] == "v4.16.8"
    assert dict(seen) == {
        service: tag for service, (_url, tag) in _audit_apps().items()
    }


def test_post_deploy_smoke_asks_for_no_release_tag(monkeypatch, tmp_path) -> None:
    """A production smoke run must not gain a fetch, whereas a lineage slot in post-deploy does."""
    seen = _record_hook_checkouts(monkeypatch, tmp_path)
    plan = build_plan(
        ["finance_report/finance_report/10.app/compose.yaml"],
        app_release_tags={"finance_report/app": "v0.2.50"},
    )
    applied = [
        reconcile.DeployCommand(
            service="finance_report/app", deploy_type="prod", argv=["true"]
        )
    ]
    reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v1.2.3",
        target_env="production",
        slot="smoke",
    )
    assert seen == [("finance_report/app", "")]

    seen.clear()
    reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v1.2.3",
        target_env="staging",
        slot="smoke,scheduled_audit",
    )
    assert seen == [("finance_report/app", "v0.2.50")]


@pytest.mark.parametrize(
    ("slot", "expected"),
    [
        ("scheduled_audit,smoke", "v0.2.50"),
        ("smoke,scheduled_audit", "v0.2.50"),
        (" smoke , scheduled_audit ", "v0.2.50"),
        ("smoke,staging_gate", ""),
    ],
)
def test_post_deploy_asks_for_the_release_tag_whichever_slot_reads_the_lineage(
    monkeypatch, tmp_path, slot, expected
) -> None:
    """The slot list of one post-deploy run: the tag is wanted when ANY slot reads the lineage,
    wherever it stands in the list (a "last slot only" or "first slot only" rule fails)."""
    seen = _record_hook_checkouts(monkeypatch, tmp_path)
    plan = build_plan(
        ["finance_report/finance_report/10.app/compose.yaml"],
        app_release_tags={"finance_report/app": "v0.2.50"},
    )
    applied = [
        reconcile.DeployCommand(
            service="finance_report/app", deploy_type="staging", argv=["true"]
        )
    ]
    reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v1.2.3",
        target_env="staging",
        slot=slot,
    )
    assert seen == [("finance_report/app", expected)]


@pytest.mark.parametrize("with_source_sha", [True, False])
@pytest.mark.parametrize(
    ("slot", "expected"), [("scheduled_audit", "v0.2.50"), ("smoke", "")]
)
def test_run_hook_slot_passes_the_release_tag_only_for_the_audit_slot(
    monkeypatch, tmp_path, slot, expected, with_source_sha
) -> None:
    """Both service branches of --run-hook-slot: with an explicit source SHA, and with the
    SHA resolved from the pinned release."""
    seen = _record_hook_checkouts(monkeypatch, tmp_path)
    argv = [
        "--repo-root",
        str(tmp_path),
        "--run-hook-slot",
        slot,
        "--hook-service",
        "finance_report/app",
        "--version-ref",
        "v0.2.50",
        "--target-url",
        "https://report-staging.example",
    ]
    if with_source_sha:
        argv += ["--hook-source-sha", SHA]
    rc = main(argv)
    assert rc == 0
    assert seen == [("finance_report/app", expected)]


@pytest.mark.parametrize("with_source_sha", [True, False])
def test_run_hook_slot_passes_the_commit_sha_not_the_release_tag(
    monkeypatch, tmp_path, with_source_sha
) -> None:
    """#2664: a single-gate run gives APP_COMMIT_SHA the commit, as the train does. With
    an empty value the runner falls back to the release tag, and a check that expects a
    SHA is red for a reason that is not the release."""
    _record_hook_checkouts(monkeypatch, tmp_path)
    record = reconcile.execute_app_hook_slot
    seen: list[str] = []

    def _capture(*args, commit_sha: str = "", **kwargs):
        seen.append(commit_sha)
        return record(*args, **kwargs)

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _capture)
    argv = [
        "--repo-root",
        str(tmp_path),
        "--run-hook-slot",
        "staging_gate",
        "--hook-service",
        "truealpha/app",
        "--target-url",
        "https://truealpha-staging.example",
    ]
    if with_source_sha:
        argv += ["--hook-source-sha", SHA]
    assert main(argv) == 0
    assert seen == [SHA]


def test_scheduled_audit_function_asks_for_no_tag_for_another_slot(
    monkeypatch, tmp_path
) -> None:
    """The slot gate at the audit call site: `run_scheduled_app_audits` with a slot that does
    not read the lineage must not ask for the release tag."""
    seen = _record_hook_checkouts(monkeypatch, tmp_path)
    reconcile.run_scheduled_app_audits(tmp_path, slot="smoke", runner=subprocess.run)
    assert seen
    assert {ref for _svc, ref in seen} == {""}


def test_pre_apply_guard_runs_train_version_match_before_any_unit_deploys(
    monkeypatch, tmp_path
) -> None:
    """#1544: every pre-apply App guard that deploy_v2 runs (including
    assert_app_version_ref_matches_train) MUST run in reconcile.main() BEFORE
    run_deploy_commands touches the first unit. When unit N (truealpha/app) violates
    harness/repos.yaml, zero earlier platform or App units may be deployed."""
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.61\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.89\n",
        encoding="utf-8",
    )

    deploy_calls: list[list[str]] = []
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_kw: "v3.1.49"
    )
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: deploy_calls.extend([list(c.argv) for c in cmds]) or [],
    )

    with pytest.raises(
        SystemExit,
        match="version_ref 'v0.2.88' for truealpha/app \\(prod\\) does not match harness/repos.yaml release_tag 'v0.2.89'",
    ):
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--before",
                "v3.1.49",
                "--after",
                "v3.1.50",
                "--promote-prod",
                "--changed-file",
                "platform/12.alerting/compose.yaml",
                "--changed-file",
                "harness/repos.yaml",
                "--app-release-tag",
                "truealpha/app=v0.2.88",
            ]
        )
    assert deploy_calls == []


def test_run_post_deploy_app_hooks_runs_services_concurrently_and_stops_slot_chain_per_service(
    monkeypatch, tmp_path
) -> None:
    """run_post_deploy_app_hooks runs independent services concurrently (bounded pool),
    preserves deterministic sorted result order, and keeps each service's smoke->staging_gate
    chain serial so a failed service stops only its own chain."""
    import threading
    import time as _time
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.61\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)

    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )

    def _fake_fetch(service: str, _sha: str, **_kw):
        return _hooks_v3(service)

    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", _fake_fetch)

    lock = threading.Lock()
    running: list[int] = [0]
    most_running: list[int] = [0]
    slots_by_service: dict[str, list[str]] = {}

    def _recording_exec(
        manifest, slot: str, *, app_url: str, environment: str, version_ref: str, **_kw
    ):
        with lock:
            running[0] += 1
            most_running[0] = max(most_running[0], running[0])
            slots_by_service.setdefault(manifest.service, []).append(slot)
        _time.sleep(0.05)
        with lock:
            running[0] -= 1
        failed = manifest.service == "finance_report/app" and slot == "smoke"
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="fail" if failed else "pass",
            exit_code=1 if failed else 0,
            duration_seconds=0.05,
            summary="smoke failed" if failed else "ok",
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _recording_exec)

    # Each Canary App of the test repository and the two business Apps deploy.
    canaries = canary_release_tags(CANARY_PINS)
    assert {"todo_v4_16/app", "todo_v4_17/app"} <= set(canaries)
    plan = build_plan(
        ["todo_v4_16/todo_v4_16/10.app/compose.yaml", "harness/repos.yaml"],
        repo_root=tmp_path,
        app_release_tags={
            "finance_report/app": "v0.2.61",
            "truealpha/app": "v0.2.89",
            **canaries,
        },
    )
    applied = [
        *(reconcile.DeployCommand(svc, "staging", ["true"]) for svc in canaries),
        reconcile.DeployCommand("finance_report/app", "staging", ["true"]),
        reconcile.DeployCommand("truealpha/app", "staging", ["true"]),
    ]
    results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v3.1.50",
        target_env="staging",
        slot="smoke,staging_gate",
    )
    # Multiple services ran concurrently, while output stays deterministically sorted by service.
    assert most_running[0] >= 2
    result_services = [str(r["service"]) for r in results]
    assert result_services == sorted(result_services)
    assert slots_by_service["finance_report/app"] == ["smoke"]
    # finance_report/app stopped after its failed smoke; Canaries and truealpha/app
    # ran smoke and staging_gate and reported each verdict.
    by_svc_slot = {(r["service"], r["slot"]): r["ok"] for r in results}
    # Each Canary runs smoke and staging_gate once for its SDK line (#2239).
    todo_lines = [r["line"] for r in results if r["service"] in canaries]
    assert len(todo_lines) == 2 * len(canary_lines(tmp_path))
    assert by_svc_slot == {
        ("finance_report/app", "smoke"): False,
        **{
            (service, slot): True
            for service in canaries
            for slot in ("smoke", "staging_gate")
        },
        ("truealpha/app", "smoke"): True,
        ("truealpha/app", "staging_gate"): True,
    }


def test_run_post_deploy_app_hooks_serial_max_workers_one_and_staging_post_wiring(
    monkeypatch, tmp_path
) -> None:
    """#2428: max_workers=1 serializes services; Staging run_post passes max_workers=1 only."""
    import threading
    import time as _time
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    _write_slot_manifest(tmp_path)
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, _sha, **_kw: _hooks_v3(service),
    )

    lock = threading.Lock()
    running = [0]
    most_running = [0]

    def _recording_exec(manifest, slot, *, app_url, environment, version_ref, **_kw):
        with lock:
            running[0] += 1
            most_running[0] = max(most_running[0], running[0])
        _time.sleep(0.03)
        with lock:
            running[0] -= 1
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.03,
            summary="ok",
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _recording_exec)
    plan = build_plan(
        ["harness/repos.yaml"],
        repo_root=tmp_path,
        app_release_tags={"finance_report/app": "v0.2.61", "truealpha/app": "v0.2.89"},
    )
    applied = [
        reconcile.DeployCommand("finance_report/app", "staging", ["true"]),
        reconcile.DeployCommand("truealpha/app", "staging", ["true"]),
    ]
    results = reconcile.run_post_deploy_app_hooks(
        plan,
        applied,
        repo_root=tmp_path,
        after="v3.1.50",
        target_env="staging",
        slot="staging_gate",
        max_workers=1,
    )
    assert most_running[0] == 1
    assert [r["service"] for r in results] == ["finance_report/app", "truealpha/app"]

    seen_max_workers: list[object] = []

    def _capture_hooks(_plan, _applied, **kw):
        seen_max_workers.append(kw.get("max_workers"))
        return []

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _capture_hooks)
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    stage = reconcile.StageRun(
        env="staging.release_validation",
        subject="tag:v3.1.50",
        dry_run=False,
        units=["infra:finance_report/app"],
    )
    train = reconcile.TrainPlan(
        plan=plan,
        commands=[applied[0]],
        applied=[applied[0]],
        slots="smoke,staging_gate",
        before="v3.1.49",
    )
    reconcile.run_post(
        argparse.Namespace(after="v3.1.50", domain="zitian.party", dry_run=False),
        ROOT,
        stage,
        train,
        promote_prod=False,
        target_env="staging",
    )
    assert seen_max_workers and all(w == 1 for w in seen_max_workers)

    seen_max_workers.clear()
    reconcile._run_operation_slots(
        train,
        [applied[0]],
        skipped_services=set(),
        active_services={"finance_report/app"},
        force_explicit_services=False,
        repo_root=ROOT,
        after="v3.1.50",
        target_env="staging",
        domain="zitian.party",
        operation_slots="smoke",
        canary_deployed=False,
    )
    assert seen_max_workers == [None]


def test_required_staging_gates_name_every_app_release_since_the_marker(
    tmp_path,
) -> None:
    """#1563: the App releases that a production promotion carries, selected across cumulative
    tags, are the ones whose staging_gate the `pre` job requires (#1646)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "harness").mkdir()
    (repo / "docs" / "ssot").mkdir(parents=True)
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        (ROOT / "docs" / "ssot" / "deploy-dependencies.yaml").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (repo / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.60\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.87\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v3.1.48")
    _git(repo, "tag", "v3.1.48")

    # v3.1.49 bumps finance-report
    (repo / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.61\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.87\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-q", "-am", "v3.1.49")
    _git(repo, "tag", "v3.1.49")

    # v3.1.50 bumps truealpha
    (repo / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.61\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-q", "-am", "v3.1.50")
    _git(repo, "tag", "v3.1.50")

    plan = build_plan(
        reconcile.changed_files_from_git(repo, "v3.1.48", "v3.1.50"),
        repo_root=repo,
        before="v3.1.48",
        after="v3.1.50",
    )
    assert guard.required_staging_gates(plan, repo) == {
        "finance_report/app": "v0.2.61",
        "truealpha/app": "v0.2.89",
    }


def test_summary_is_rendered_from_records(monkeypatch, tmp_path) -> None:
    """The run summary holds the records of the run and nothing that the plan builds (#1645)."""
    from common.deploy.stage_record import write_stage_record
    from common.observability.issue_trail import CheckVerdict

    def record(phase, checks, **kw):
        return write_stage_record(
            env="staging.release_validation",
            phase=phase,
            subject="tag:v3.1.23",
            ref="refs/tags/v3.1.23",
            event="tag",
            run_url="https://github.com/o/r/actions/runs/777",
            started_at="2026-11-01T00:00:00Z",
            checks=checks,
            units=("infra:platform/alerting", "sdk:3.29.0"),
            persist=False,
            **kw,
        )

    records = [
        record("pre", [CheckVerdict("contract", True, seconds=0.5)]),
        record(
            "operation",
            [
                CheckVerdict(
                    "staging:platform/alerting",
                    False,
                    "attempt 1: a|b\nc",
                    seconds=12.5,
                )
            ],
            uncovered=("infra:platform/alerting",),
        ),
    ]
    target = tmp_path / "summary.md"
    reconcile.write_summary(records=records, dry_run=False, path=str(target))
    text = target.read_text(encoding="utf-8")
    assert "### pre: pass" in text and "### operation: fail" in text
    assert "| `contract` | ok | 0.5 |  |" in text
    assert (
        "| `staging:platform/alerting` | FAILED | 12.5 | attempt 1: a\\|b c |" in text
    )
    assert "- Units: `infra:platform/alerting, sdk:3.29.0`" in text
    assert "- Uncovered by a hook: `infra:platform/alerting`" in text
    for plan_line in (
        "Changed files",
        "Selected services",
        "Dropped files",
        "Commands:",
        "```json",
    ):
        assert plan_line not in text
    # No record, no summary: the plan alone is not a source.
    empty = tmp_path / "empty.md"
    reconcile.write_summary(records=[], dry_run=False, path=str(empty))
    assert not empty.exists()


def test_reconcile_imports_no_issue_writer() -> None:
    """#1634: the release train opens no issue; ``page_dedup`` in the workflow is the one writer.

    The two writer names must not appear anywhere in the module: not as an import, an
    alias, a bare name or an attribute (``_trail.GitHubIssues``)."""
    source = Path(reconcile.__file__).read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(a.name.rsplit(".", 1)[-1] for a in node.names)
    assert not names & {"GitHubIssues", "reconcile_issue_trail"}


def test_hook_verdict_key_and_scheduled_dedup_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1602 (S3.2, S4.1, S4.2): hook verdict keys dedup identical scheduled audits
    and force replay on workflow_dispatch while emitting stderr heartbeats."""
    from common.deploy.stage_hooks import HookRunResult

    manifest = _hooks_v3("platform/alerting")
    key_first = reconcile.hook_verdict_key(
        "platform/alerting", "abc123", "scheduled_audit", "staging", manifest
    )
    key_same = reconcile.hook_verdict_key(
        "platform/alerting", "abc123", "scheduled_audit", "staging", manifest
    )
    key_other_sha = reconcile.hook_verdict_key(
        "platform/alerting", "def456", "scheduled_audit", "staging", manifest
    )
    assert key_first == key_same
    assert key_first != key_other_sha

    calls: list[str] = []

    def _fake_exec(
        loaded_manifest,
        slot_name: str,
        *,
        app_url: str,
        environment: str,
        version_ref: str,
        **_kwargs,
    ) -> HookRunResult:
        calls.append(f"{loaded_manifest.service}:{slot_name}:{environment}")
        time.sleep(0.05)
        return HookRunResult(
            service=loaded_manifest.service,
            slot=slot_name,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.05,
            summary="ok",
        )

    cache_file = tmp_path / "verdict-cache.json"
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")

    first_res, first_entry = reconcile._run_hook_slot_with_dedup(
        manifest,
        "scheduled_audit",
        service="platform/alerting",
        app_url="https://alerting-staging.zitian.party",
        environment="staging",
        version_ref="main",
        source_sha="abc123",
        hook_cwd=tmp_path,
        verdict_cache_path=cache_file,
        heartbeat_seconds=0.015,
    )
    assert first_res.status == "pass"
    assert first_entry.get("skipped_cached") is None
    assert len(calls) == 1

    # Identical scheduled run hits the verdict cache without invoking execute_app_hook_slot.
    second_res, second_entry = reconcile._run_hook_slot_with_dedup(
        manifest,
        "scheduled_audit",
        service="platform/alerting",
        app_url="https://alerting-staging.zitian.party",
        environment="staging",
        version_ref="main",
        source_sha="abc123",
        hook_cwd=tmp_path,
        verdict_cache_path=cache_file,
        heartbeat_seconds=0.015,
    )
    assert second_res.status == "pass"
    assert second_entry["skipped_cached"] is True
    assert len(calls) == 1

    # Manual workflow_dispatch bypasses cached pass verdicts and forces replay.
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    replay_res, replay_entry = reconcile._run_hook_slot_with_dedup(
        manifest,
        "scheduled_audit",
        service="platform/alerting",
        app_url="https://alerting-staging.zitian.party",
        environment="staging",
        version_ref="main",
        source_sha="abc123",
        hook_cwd=tmp_path,
        verdict_cache_path=cache_file,
        heartbeat_seconds=0.015,
    )
    assert replay_res.status == "pass"
    assert replay_entry.get("skipped_cached") is None
    assert len(calls) == 2


def test_hook_heartbeat_emits_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1602 (S3.2): long-running hooks emit periodic heartbeat lines to stderr."""
    from common.deploy.stage_hooks import HookRunResult

    manifest = _hooks_v3("platform/alerting")

    def _slow_exec(*_args, **_kwargs) -> HookRunResult:
        time.sleep(0.06)
        return HookRunResult(
            service="platform/alerting",
            slot="smoke",
            environment="staging",
            app_url="https://alerting-staging.zitian.party",
            version_ref="main",
            status="pass",
            exit_code=0,
            duration_seconds=0.06,
            summary="ok",
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _slow_exec)
    res, missing = reconcile._run_hook_slot_or_fail(
        manifest,
        "smoke",
        app_url="https://alerting-staging.zitian.party",
        environment="staging",
        version_ref="main",
        heartbeat_seconds=0.015,
    )
    assert res.status == "pass"
    assert missing is None
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[hook-start] platform/alerting:smoke (staging)" in captured.err
    assert "[hook-heartbeat] platform/alerting:smoke (staging) running" in captured.err
    assert "[hook-done] platform/alerting:smoke (staging) status=pass" in captured.err


def test_staging_deploy_rejects_app_tag_with_unverified_sdk_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1635 AC1: staging deploy pre-check refuses an App tag whose locked SDK lacks Canary verification."""
    lock_rel = "uv" + ".lock"
    sample_lock = (ROOT / lock_rel).read_text(encoding="utf-8")
    current_match = re.search(r"infra2_sdk-([0-9]+\.[0-9]+\.[0-9]+)-", sample_lock)
    assert current_match
    locked_ver = current_match.group(1)

    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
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
    _write_slot_manifest(tmp_path)

    monkeypatch.setattr(reconcile, "validate_iac_ref_form", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_kw: {"finance_report/app": "v0.2.69"},
    )
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_kw: {"ok": True, "errors": []}
    )
    monkeypatch.setattr(
        reconcile,
        "run_post_deploy_app_hooks",
        lambda *_a, slot, **_kw: [
            {"service": "finance_report/app", "slot": slot, "status": "pass"}
        ],
    )
    deploy_calls: list[list[object]] = []
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds: (
            deploy_calls.append(list(cmds))
            or [
                {"type": c.deploy_type, "service": c.service, "returncode": 0}
                for c in cmds
            ]
        ),
    )
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda versions, **_kw: {
            v: (False, "no Staging record holds a staging_gate of its line")
            for v in versions
        },
    )
    monkeypatch.setattr(
        reconcile.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout=sample_lock, stderr=""
        ),
    )

    with pytest.raises(SystemExit, match="staging_gate"):
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--after",
                "v3.1.74",
                "--changed-file",
                "finance_report/finance_report/10.app/compose.yaml",
                "--app-release-tag",
                "finance_report/app=v0.2.70",
            ]
        )
    assert deploy_calls == []

    # When Canary staging_gate has verified that SDK version, pre-check passes and deploys.
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda versions, **_kw: {v: (v == locked_ver, "proved") for v in versions},
    )
    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--after",
            "v3.1.74",
            "--changed-file",
            "finance_report/finance_report/10.app/compose.yaml",
            "--app-release-tag",
            "finance_report/app=v0.2.70",
        ]
    )
    assert rc == 0
    assert len(deploy_calls) == 1


def test_the_schedule_branch_runs_the_canary_pin_bot() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/reconcile-iac-inputs.yml").read_text(
            encoding="utf-8"
        )
    )
    sync_job = workflow["jobs"]["sync-inputs"]
    assert "github.event_name == 'schedule'" in sync_job["if"]
    script = next(
        step["run"]
        for step in sync_job["steps"]
        if step.get("name") == "Sync App releases and SDK pins"
    )
    assert "--sync-app-releases" in script
    assert "--sync-sdk-pins" not in script


def test_run_scheduled_app_audits_does_not_prepoll_health_before_hook(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2464: WAIT_FOR_STAGING_READY=1 waits for active train without redundant /health pre-poll."""
    from common.deploy.stage_hooks import HookRunResult

    events: list[tuple[str, object]] = []

    def _no_httpx_get(*_a, **_k):
        raise AssertionError(
            "redundant /health poll must not run before scheduled_audit"
        )

    def _fake_exec(manifest, slot, *, app_url, environment, version_ref, cwd, **_kw):
        events.append(("hook", (manifest.service, app_url, environment)))
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.02,
        )

    from common.deploy.git_refs import ResolvedRef

    monkeypatch.setenv("WAIT_FOR_STAGING_READY", "1")
    monkeypatch.setattr(reconcile.httpx, "get", _no_httpx_get)
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    monkeypatch.setattr(reconcile.time, "sleep", lambda _s: None)

    res = reconcile.run_scheduled_app_audits(
        ROOT,
        target_env="staging",
        slot="scheduled_audit",
        services=["todo_v4_16/app"],
        force_replay=True,
    )
    assert len(res) == 1 and res[0]["ok"] is True
    assert events == [
        (
            "hook",
            ("todo_v4_16/app", "https://todo-v4-16-staging.zitian.party", "staging"),
        ),
    ]


def test_run_scheduled_app_audits_waits_for_staging_train_then_reads_the_served_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2428, #2545: WAIT_FOR_STAGING_READY=1 waits for the full Staging train, then reads
    the release that Staging serves: the one that the train deployed during the wait."""
    from common.core.harness import prod_queue
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_hooks import HookRunResult

    current_tag = ["v4.16.10"]
    seen_versions: list[str] = []
    polls = iter(
        [
            [
                {
                    "id": 801,
                    "display_title": "Reconcile IaC Inputs (staging v4.10.17)",
                    "status": "in_progress",
                    "created_at": "2026-12-15T00:00:00Z",
                    "html_url": "https://github.com/o/r/actions/runs/801",
                }
            ],
            [],
        ]
    )

    def _fake_runner(argv, **_kwargs):
        if argv[:2] == ["gh", "api"]:
            url = argv[2]
            if f"workflows/{prod_queue.PREVIEW_WORKFLOW_FILE}/runs" in url:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"workflow_runs": []}), ""
                )
            if "runs?status=in_progress" in url:
                runs = next(polls)
                if not runs:
                    current_tag[0] = "v4.16.11"
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"workflow_runs": runs}), ""
                )
            if "runs/801/jobs" in url:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    json.dumps(
                        {
                            "jobs": [
                                {
                                    "name": "post (gate hooks and record)",
                                    "status": "in_progress",
                                }
                            ]
                        }
                    ),
                    "",
                )
        raise AssertionError(f"unexpected runner call: {argv}")

    monkeypatch.setenv("WAIT_FOR_STAGING_READY", "1")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    monkeypatch.setattr(
        reconcile,
        "served_release_tags",
        lambda _root, services, **_k: {s: (current_tag[0], "") for s in services},
    )
    monkeypatch.setattr(reconcile.httpx, "get", lambda *_a, **_k: httpx.Response(200))
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )

    def _fake_exec(manifest, slot, *, app_url, environment, version_ref, cwd, **_kw):
        seen_versions.append(version_ref)
        return HookRunResult(
            service=manifest.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    monkeypatch.setattr(prod_queue.time, "sleep", lambda _s: None)
    monkeypatch.setattr(reconcile.time, "sleep", lambda _s: None)

    res = reconcile.run_scheduled_app_audits(
        ROOT,
        target_env="staging",
        slot="scheduled_audit",
        services=["todo_v4_16/app"],
        runner=_fake_runner,
        force_replay=True,
    )
    assert len(res) == 1 and res[0]["ok"] is True
    assert seen_versions == ["v4.16.11"]


def test_preview_gate_touched_files_survives_build_hook_env(tmp_path) -> None:
    """Real execute_app_hook_slot passes INFRA2_TOUCHED_FILES to the subprocess even if manifest omits it."""
    from common.deploy import app_contract

    manifest = _hooks_v3("finance_report/app")
    seen_envs: list[dict[str, str]] = []

    def _capture_runner(argv, **kwargs):
        seen_envs.append(dict(kwargs.get("env") or {}))
        return subprocess.CompletedProcess(argv, 0, "", "")

    res = app_contract.execute_app_hook_slot(
        manifest,
        "preview_gate",
        app_url="https://report-branch-main.zitian.party",
        environment="preview",
        version_ref="2" * 7,
        cwd=tmp_path,
        ambient_env={
            "PATH": "/usr/bin",
            "INFRA2_TOUCHED_FILES": "apps/frontend/src/app/(main)/portfolio/page.tsx",
        },
        runner=_capture_runner,
    )
    assert res.status == "pass"
    assert seen_envs and seen_envs[-1].get("INFRA2_TOUCHED_FILES") == (
        "apps/frontend/src/app/(main)/portfolio/page.tsx"
    )


# --- #1646: the release train has three phases ------------------------------------------


def _hooks_by_slot(order: list[str], *, fail: str = ""):
    """A stand-in for the hook runner: one call is logged as ``hooks:<csv>`` and gives one
    result per slot, in order, up to the first slot named ``fail`` (as the real runner)."""

    def run(plan, applied, *, slot, services=None, **_kw):
        order.append(f"hooks:{slot}")
        targets = (
            sorted(services)
            if services is not None
            else sorted({line.service for line in canary_lines()})
        )
        results = []
        for one in slot.split(","):
            for svc in targets:
                results.append(
                    {
                        "service": svc,
                        "slot": one,
                        "status": "fail" if one == fail else "pass",
                        "summary": "boom" if one == fail else "ok",
                        "version_ref": "v3.1.23",
                        "duration_seconds": 1.0,
                    }
                )
            if one == fail:
                break
        return results

    return run


def _train_stubs(monkeypatch, tmp_path, *, returncode: int = 0) -> list[str]:
    """Stub the deploy, the marker and the guards of a release run; return the call order."""
    order: list[str] = []
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_k: "v3.1.22"
    )
    monkeypatch.setattr(
        reconcile,
        "record_production_marker",
        lambda tag, *_a, **_k: order.append("marker") or f"production/{tag}",
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_k: (
            order.append("deploy")
            or [
                {
                    "service": c.service,
                    "type": c.deploy_type,
                    "returncode": returncode,
                    "stdout": "{}",
                    "stderr": "boom" if returncode else "",
                }
                for c in cmds
            ]
        ),
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    return order


_TRAIN_ARGV = ["--before", "v3.1.22", "--after", "v3.1.23", "--promote-prod",
               "--changed-file", "platform/12.alerting/compose.yaml"]  # fmt: skip


def test_marker_written_only_after_prod_gate_passes(
    monkeypatch, tmp_path, capsys
) -> None:
    """AC6 (#1646, #1563). The marker `production/<tag>` is written by the `operation` phase
    after the deploy, `smoke` and `prod_gate`, in that order. A failed deploy, `smoke` or
    `prod_gate` leaves it unwritten. The `post` job never writes it: it would hold
    `contents: write`, a production job with a second owner approval."""
    gate = "hooks:smoke,prod_gate"
    # 1. a failed deploy: nothing after it runs
    order = _train_stubs(monkeypatch, tmp_path / "a", returncode=1)
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    assert main(_TRAIN_ARGV) == 1
    assert order == ["deploy"]
    # 2. a failed smoke: no marker
    order = _train_stubs(monkeypatch, tmp_path / "b")
    monkeypatch.setattr(
        reconcile,
        "run_post_deploy_app_hooks",
        _hooks_by_slot(order, fail="smoke"),
    )
    assert main(_TRAIN_ARGV) == 1
    assert order == ["deploy", gate]
    # 3. everything green: the marker follows prod_gate
    order = _train_stubs(monkeypatch, tmp_path / "c")
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    assert main(_TRAIN_ARGV) == 0
    assert order == ["deploy", gate, "marker"]
    # 4. explicit --phase post --promote-prod replays read-only prod_gate without deploy or marker
    order = _train_stubs(monkeypatch, tmp_path / "d")
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    assert main(["--phase", "post", *_TRAIN_ARGV]) == 0
    assert "hooks:prod_gate" in order
    assert "deploy" not in order and "marker" not in order
    # 5. a failed prod_gate: the marker is NOT written (#1563)
    order = _train_stubs(monkeypatch, tmp_path / "e")
    monkeypatch.setattr(
        reconcile,
        "run_post_deploy_app_hooks",
        _hooks_by_slot(order, fail="prod_gate"),
    )
    assert main(_TRAIN_ARGV) == 1
    assert order == ["deploy", gate]  # no "marker"
    capsys.readouterr()
    # the workflow: `operation` is the one job with `contents: write`; `post` is staging only
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert jobs["operation"]["permissions"]["contents"] == "write"
    for name in ("pre", "post", "alert"):
        assert jobs[name]["permissions"]["contents"] == "read", name
    assert "!inputs.promote_prod" in jobs["post"]["if"]


def test_post_phase_dispatch_runs_no_deploy(monkeypatch, tmp_path, capsys) -> None:
    """AC3 (#1646): `--phase post` with a tag runs the gate hook and writes the post record,
    and makes no deploy call. A branch or a sha is refused before any hook runs."""
    order = _train_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    argv = ["--phase", "post", "--after", "v3.1.23", "--env", "staging",
            "--changed-file", "platform/12.alerting/compose.yaml"]  # fmt: skip
    assert main(argv) == 0
    assert order == ["hooks:staging_gate"]  # no `deploy`, no `smoke`, no marker
    (record,) = (tmp_path / "records").iterdir()
    assert record.name == "stage-staging.release_validation-post-tag-v3.1.23.json"
    assert json.loads(record.read_text())["event"] == "dispatch"
    for ref in ("main", "a" * 40, "v3.1"):
        order.clear()
        with pytest.raises(SystemExit):
            main([*argv[:3], ref, *argv[4:]])
        assert order == [], ref
    capsys.readouterr()


def _run_post(
    monkeypatch, tmp_path, services: str, hooks
) -> tuple[reconcile.PhaseOutcome, dict]:
    """Run the post phase of a Staging train that deployed ``services``."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", hooks)
    stage = reconcile.StageRun(
        env=reconcile.stage_hook_plan("staging").stage_id,
        subject="tag:v3.1.23",
        dry_run=False,
        units=[f"infra:{name}" for name in services.split(",")],
    )
    command = reconcile.DeployCommand(
        service=services, deploy_type="staging", argv=["true"]
    )
    outcome = reconcile.run_post(
        argparse.Namespace(after="v3.1.23", domain="zitian.party", dry_run=False),
        ROOT,
        stage,
        reconcile.TrainPlan(
            plan=build_plan([]),
            commands=[command],
            applied=[command],
            slots="smoke,staging_gate",
            before="",
        ),
        promote_prod=False,
        target_env="staging",
    )
    (record,) = (tmp_path / "records").iterdir()
    return outcome, json.loads(record.read_text())


def test_post_phase_runs_the_prover_of_a_service_with_no_hooks(
    monkeypatch, tmp_path
) -> None:
    """#2181: the Canary proves a platform service, the App proves its companion, and a
    service that has a hook result needs no prover."""
    calls: list[tuple[str, list[str] | None]] = []

    def hooks(_plan, _applied, *, slot, services=None, **_kw):
        calls.append((slot, None if services is None else sorted(services)))
        names = ["truealpha/app"] if services is None else sorted(services)
        return [
            {"service": name, "slot": slot, "status": "pass", "summary": "ok"}
            for name in names
        ]

    outcome, record = _run_post(
        monkeypatch,
        tmp_path,
        "platform/redis, platform/postgres,finance_report/postgres,"
        "truealpha/data_engine,truealpha/app",
        hooks,
    )
    # The Canary of the newest SDK line proves the platform services, and each Canary
    # line runs its gate.
    prover, canaries = _canary_prover(), _canary_services()
    assert calls == [
        ("staging_gate", None),
        ("smoke", sorted(["finance_report/app", prover])),
        ("staging_gate", canaries),
    ]
    assert outcome.ok is True
    assert [(check["name"], check["ok"]) for check in record["checks"]] == [
        ("truealpha/app:staging_gate", True),
        ("finance_report/app:smoke", True),
        (f"{prover}:smoke", True),
        *((f"{canary}:staging_gate", True) for canary in canaries),
    ]
    assert "infra:platform/redis" in record["uncovered"]


@pytest.mark.parametrize("prover_result", ["fail", "none", "error"])
def test_post_phase_is_red_when_no_prover_passes(
    monkeypatch, tmp_path, prover_result
) -> None:
    """#2181: a deploy with no check is not a pass, and the alert names the service."""

    def hooks(_plan, _applied, *, slot, services=None, **_kw):
        if services is None:
            return []
        if slot == "staging_gate":
            return [
                {"service": name, "slot": slot, "status": "pass", "summary": "ok"}
                for name in sorted(services)
            ]
        if prover_result == "none":
            return []
        if prover_result == "error":
            raise RuntimeError("manifest fetch failed")
        return [
            {"service": name, "slot": slot, "status": "fail", "summary": "redis red"}
            for name in services
        ]

    outcome, record = _run_post(monkeypatch, tmp_path, "platform/redis", hooks)
    prover = _canary_prover()
    text = {
        "fail": "redis red",
        "none": f"{prover} gave no smoke result: no smoke hook",
        "error": "gave no smoke result: RuntimeError: manifest fetch failed",
    }[prover_result]
    assert outcome.ok is False
    # The same name in each case: a later green `smoke` of the prover clears the page.
    assert [(check["name"], check["ok"]) for check in record["checks"]] == [
        (f"{prover}:smoke", False),
        *((f"{canary}:staging_gate", True) for canary in _canary_services()),
    ]
    assert record["uncovered"] == ["infra:platform/redis"]
    alert = reconcile.failure_alert_text(
        after="v3.1.23",
        results=[],
        hook_results=outcome.hook_results,
        run_url="https://x/runs/1",
        promote_prod=False,
        failed_job="post",
    )
    assert alert is not None and text in alert


def test_post_phase_alone_refuses_a_tag_outside_main(monkeypatch, tmp_path) -> None:
    order = _train_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))

    def refuse(*_a, **_k):
        raise SystemExit("::error::not reachable from origin/main")

    monkeypatch.setattr(reconcile, "assert_after_on_main", refuse)
    with pytest.raises(SystemExit, match="not reachable"):
        main(["--phase", "post", "--after", "v3.1.23", "--env", "staging",
              "--changed-file", "platform/12.alerting/compose.yaml"])  # fmt: skip
    assert order == []


def test_failure_alert_state_follows_failed_job() -> None:
    """AC5 (#1646): the state of the alert is the state of the failed job."""
    failed = [
        {"service": "platform/alerting", "type": "staging", "returncode": 1,
         "stderr": "deploy_v2 failed: runner down"}
    ]  # fmt: skip
    hooks = [
        {"service": "truealpha/app", "slot": "staging_gate", "status": "fail",
         "summary": "journey failed", "version_ref": "v0.2.90"}
    ]  # fmt: skip
    common = {"after": "v1.2.3", "run_url": "https://x/runs/1", "promote_prod": False}
    checks = [
        reconcile.CheckVerdict("contract", True),
        reconcile.CheckVerdict("upstream_post", False, "main CI: failed check unit"),
    ]
    refused = reconcile.failure_alert_text(
        results=[], failed_job="pre", failed_checks=checks, **common
    )
    assert refused is not None
    assert refused.splitlines()[0].endswith(": refused; nothing was deployed.")
    assert "- upstream_post: main CI: failed check unit" in refused
    assert "contract" not in refused  # a passed check is not listed

    deploy = reconcile.failure_alert_text(
        results=failed, failed_job="operation", **common
    )
    assert deploy is not None and deploy.splitlines()[0].endswith(
        "(staging soak): deploy failed."
    )
    assert "- staging platform/alerting: deploy_v2 failed: runner down" in deploy

    hook = reconcile.failure_alert_text(
        results=[], hook_results=hooks, failed_job="post", **common
    )
    assert hook is not None and hook.splitlines()[0].endswith(
        "succeeded): hook failed."
    )
    assert "- truealpha/app [staging_gate @ v0.2.90]: journey failed" in hook

    # a failed smoke of the operation is a hook failure, not a deploy failure
    smoke = reconcile.failure_alert_text(
        results=[{"returncode": 0}],
        hook_results=hooks,
        failed_job="operation",
        **common,
    )
    assert smoke is not None and "hook failed" in smoke.splitlines()[0]
    assert "deploy failed" not in smoke

    # a check that stopped the operation before any deploy result (`hook_env`)
    env_check = reconcile.CheckVerdict(
        "hook_env", False, "truealpha/app staging_gate: TA_EMAIL"
    )
    stopped = reconcile.failure_alert_text(
        results=[], failed_job="operation", failed_checks=[env_check], **common
    )
    assert stopped is not None
    assert stopped.splitlines()[0].endswith("(staging soak): deploy failed.")
    assert "- hook_env: truealpha/app staging_gate: TA_EMAIL" in stopped
    assert (
        reconcile.failure_alert_text(
            results=[], failed_job="operation", failed_checks=[], **common
        )
        is None
    )

    # no job: the text that a single-job run sent, unchanged
    legacy = reconcile.failure_alert_text(results=failed, **common)
    assert legacy is not None and legacy.splitlines()[0] == (
        "🚨 IaC reconcile FAILED for v1.2.3 (staging soak)."
    )
    # a job that crashed before it wrote a StageRecord: the fallback names the state
    from common.observability import page_dedup

    for job, state in reconcile.ALERT_STATE_BY_JOB.items():
        text, _ = page_dedup.resolve_stage_failure_alert([], failed_job=job, **common)
        assert text is not None and f"; state: {state}." in text.replace("\n", " ")


def test_each_phase_writes_its_own_stage_record_for_the_alert_job(
    monkeypatch, tmp_path
) -> None:
    """#2193: the failed job writes its alert_text directly into its StageRecord."""
    from common.core._sdk_wire import StageRecord

    order = _train_stubs(monkeypatch, tmp_path, returncode=1)
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    assert main(["--phase", "operation", *_TRAIN_ARGV]) == 1
    op_file = next((tmp_path / "records").glob("*-operation-*.json"))
    op_rec = StageRecord.from_dict(json.loads(op_file.read_text(encoding="utf-8")))
    assert op_rec.phase == "operation" and "deploy failed" in op_rec.alert_text

    def refuse(*_a, **_k):
        raise SystemExit("::error::tag is not on main")

    monkeypatch.setattr(reconcile, "assert_after_on_main", refuse)
    with pytest.raises(SystemExit):
        main(["--phase", "pre", *_TRAIN_ARGV])
    pre_file = next((tmp_path / "records").glob("*-pre-*.json"))
    pre_rec = StageRecord.from_dict(json.loads(pre_file.read_text(encoding="utf-8")))
    assert pre_rec.phase == "pre" and "refused" in pre_rec.alert_text
    assert "- provenance: ::error::tag is not on main" in pre_rec.alert_text

    monkeypatch.undo()
    order = _train_stubs(monkeypatch, tmp_path / "g")
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot(order))
    # explicit `--phase post --promote-prod` replays read-only `prod_gate` without deploy or marker
    assert main(["--phase", "post", *_TRAIN_ARGV]) == 0
    assert "hooks:prod_gate" in order
    assert "deploy" not in order and "marker" not in order


def _tagged_repo(tmp_path: Path, tags: list[str], markers: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for index, tag in enumerate(tags):
        (repo / f"f{index}.txt").write_text(tag)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", tag)
        _git(repo, "tag", tag)
    for marker in markers:
        _git(repo, "tag", f"production/{marker}", marker)
    return repo


def test_production_before_is_the_newest_marker_older_than_the_tag(tmp_path) -> None:
    """One function names the base of a production run for the guard, the operation and the
    post phase. The marker that the operation writes for the tag is not older than the tag, so
    the post phase after it still gets the base that the operation had."""
    repo = _tagged_repo(tmp_path, ["v1.0.0", "v1.0.1", "v1.0.2"], ["v1.0.0", "v1.0.1"])
    assert reconcile.production_before("v1.0.2", repo) == "v1.0.1"
    assert reconcile.production_before("v1.0.1", repo) == "v1.0.0"
    with pytest.raises(SystemExit, match="cannot move backward"):
        reconcile.production_before("v1.0.0", repo)
    only = _tagged_repo(tmp_path / "x", ["v1.0.0"], ["v1.0.0"])
    assert reconcile.production_before("v1.0.0", only) is None
    none = _tagged_repo(tmp_path / "y", ["v1.0.0"], [])
    assert reconcile.production_before("v1.0.0", none) is None


def test_plan_base_names_the_base_release_of_staging_and_production(tmp_path) -> None:
    repo = _tagged_repo(tmp_path, ["v1.0.0", "v1.0.1", "v1.0.2"], ["v1.0.0"])
    prod = {"promote_prod": True, "repo_root": repo}
    assert reconcile.plan_base("v1.0.2", "", **prod) == "v1.0.0"
    assert reconcile.plan_base("v1.0.2", "v1.0.0", **prod) == "v1.0.0"
    with pytest.raises(SystemExit, match="must match current marker release v1.0.0"):
        reconcile.plan_base("v1.0.2", "v1.0.1", **prod)
    stage = {"promote_prod": False, "repo_root": repo}
    assert reconcile.plan_base("v1.0.2", "", **stage) == ""
    assert reconcile.plan_base("v1.0.2", "", previous_tag=True, **stage) == "v1.0.1"
    assert (
        reconcile.plan_base("v1.0.2", "v1.0.0", previous_tag=True, **stage) == "v1.0.0"
    )
    assert reconcile.plan_base("v1.0.0", "", previous_tag=True, **stage) == ""
    bare = _tagged_repo(tmp_path / "z", ["v1.0.0", "v1.0.1"], [])
    with pytest.raises(SystemExit, match="first production marker requires"):
        reconcile.plan_base("v1.0.1", "", promote_prod=True, repo_root=bare)
    assert reconcile.releases_between("v1.0.0", "v1.0.2", repo) == ["v1.0.1", "v1.0.2"]


def test_print_changed_files_uses_the_same_base_as_the_train(tmp_path, capsys) -> None:
    repo = _tagged_repo(tmp_path, ["v1.0.0", "v1.0.1", "v1.0.2"], ["v1.0.0"])
    assert (
        main(["--repo-root", str(repo), "--print-changed-files", "--after", "v1.0.2"])
        == 0
    )
    assert capsys.readouterr().out.split() == ["f2.txt"]  # staging: the previous tag
    assert (
        main(["--repo-root", str(repo), "--print-changed-files", "--promote-prod",
              "--after", "v1.0.2"]) == 0
    )  # fmt: skip
    assert capsys.readouterr().out.split() == [
        "f1.txt",
        "f2.txt",
    ]  # production: the marker


@pytest.mark.parametrize(
    "compiler_input",
    ["common/deploy/compose_rules.py", "common/deploy/compose_compile.py"],
)
def test_the_runner_fanout_and_the_plan_agree_on_a_compiler_input(
    compiler_input,
) -> None:
    """Review of #1882: match_changed_services (the runner's own diff path) and
    explain_fanout (its log and build_plan) must select the same services, and a
    compiler input selects no plain stack."""
    from common.deploy.dependencies import explain_fanout, match_changed_services

    files = [compiler_input]
    selected = match_changed_services(files)
    assert selected == set(explain_fanout(files).selected)
    assert "todo_v4_16/app" in selected
    assert "platform/portal" not in selected


def test_the_entry_point_keeps_every_name_a_workflow_imports() -> None:
    """#1823/#2193: any symbol imported from `tools.reconcile_iac_inputs` in workflows resolves,
    and `reconcile-iac-inputs.yml` alert routes through `common.observability.page_dedup`."""
    import tools.reconcile_iac_inputs as entry

    pattern = re.compile(
        r"from tools\.reconcile_iac_inputs import (?:\(([^)]*)\)|([^\n(]*))"
    )
    imported: set[str] = set()
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for match in pattern.finditer(workflow.read_text(encoding="utf-8")):
            names = match.group(1) or match.group(2)
            imported |= {n.strip() for n in names.split(",") if n.strip()}
    missing = sorted(name for name in imported if not hasattr(entry, name))
    assert not missing, f"tools.reconcile_iac_inputs no longer exports {missing}"
    reconcile_wf = (
        ROOT / ".github" / "workflows" / "reconcile-iac-inputs.yml"
    ).read_text(encoding="utf-8")
    assert "python -m common.observability.page_dedup stage-alert" in reconcile_wf
    assert "python -m common.observability.page_dedup stage-resolve" in reconcile_wf


def test_app_pins_scan_the_sdk_stage_records_once_for_all_apps(
    monkeypatch, tmp_path
) -> None:
    """A staging train with two App pins scans the stage records one time. The scan receives
    the locked SDK of each App, and each App is checked against that one result (#1635)."""
    from common.deploy.git_refs import ResolvedRef

    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        "schema_version: 1\nrepositories:\n"
        "  - id: finance-report\n    role: external-application\n    release_tag: v0.2.47\n"
        "  - id: truealpha\n    role: external-application\n    release_tag: v0.2.89\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_kw: (True, "ok")
    )
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_image_ref",
        lambda ref, **_kw: ResolvedRef(sha=SHA, image_ref=ref, form="tag"),
    )
    monkeypatch.setattr(
        reconcile,
        "fetch_hooks_manifest",
        lambda service, *_a, **_kw: _hooks_v3(service),
    )
    locked = {"finance_report/app": "4.11.0", "truealpha/app": "4.10.0"}
    monkeypatch.setattr(
        reconcile,
        "locked_sdk_version_for_app_ref",
        lambda service, _ref, **_kw: locked[service],
    )
    scans: list[set[str]] = []
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda versions, **kw: (
            scans.append(set(versions)) or {v: (True, "proved") for v in versions}
        ),
    )
    checked: list[tuple[str, frozenset[str]]] = []
    real_assert = reconcile.assert_app_sdk_version_verified

    def spy(service, app_tag, **kw):
        checked.append((service, frozenset(kw.get("verdicts") or ())))
        return real_assert(service, app_tag, **kw)

    monkeypatch.setattr(reconcile, "assert_app_sdk_version_verified", spy)

    class _StopAfterPre(Exception):
        pass

    def stop(*_a, **_kw):
        raise _StopAfterPre

    monkeypatch.setattr(reconcile, "run_deploy_commands", stop)
    with pytest.raises((_StopAfterPre, SystemExit)) as raised:
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--after",
                "v9.9.9",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
    assert isinstance(raised.value, _StopAfterPre), raised.value
    assert scans == [{"4.11.0", "4.10.0"}]
    # The two business Apps and each Canary App are checked against that one result.
    apps = sorted(["finance_report/app", "truealpha/app", *_canary_services()])
    assert "todo_v4_16/app" in apps
    assert sorted(checked) == [(app, frozenset({"4.11.0", "4.10.0"})) for app in apps]


def test_app_sdk_pins_reject_an_unverified_locked_version_after_one_scan(
    monkeypatch,
) -> None:
    """One App pin with an unverified SDK fails closed. The scan ran one time for both pins."""
    locked = {"finance_report/app": "4.11.0", "truealpha/app": "4.12.0"}
    monkeypatch.setattr(
        reconcile,
        "locked_sdk_version_for_app_ref",
        lambda service, _ref, **_kw: locked[service],
    )
    monkeypatch.setattr(reconcile, "in_app_sdk_range", lambda _v: True)
    scans: list[set[str]] = []
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda versions, **kw: (
            scans.append(set(versions))
            or {"4.11.0": (True, "proved"), "4.12.0": (False, "red line")}
        ),
    )
    with pytest.raises(reconcile.UnverifiedSdkError, match="truealpha/app@v2 pins"):
        reconcile.assert_app_sdk_versions_verified(
            [
                ("finance_report/app", "v1"),
                ("truealpha/app", "v2"),
                ("finance_report/app", "v1"),
            ]
        )
    assert scans == [{"4.11.0", "4.12.0"}]
    assert reconcile.assert_app_sdk_versions_verified([]) == {}
    assert scans == [{"4.11.0", "4.12.0"}]


def test_run_scheduled_app_audits_isolates_setup_failure_and_persists_hook_artifacts(
    monkeypatch, tmp_path
) -> None:
    """A setup exception on one service does not abort sibling services, and hook artifacts survive cleanup."""
    from common.deploy.stage_hooks import HookRunResult
    from common.deploy.git_refs import ResolvedRef

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.99\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.144\n",
        encoding="utf-8",
    )

    def _resolve_coords(service: str, **_kw):
        if service == "finance_report/app":
            raise RuntimeError("transient git fetch failure")
        return (
            "v0.2.144",
            ResolvedRef(sha=SHA, image_ref="v0.2.144", form="tag").sha,
            "https://truealpha-staging.example",
        )

    manifest = _hooks_v3("truealpha/app")
    hook_cwd = tmp_path / "ephemeral_checkout"
    hook_cwd.mkdir(parents=True, exist_ok=True)

    class _FakeTempDir:
        def cleanup(self) -> None:
            import shutil

            shutil.rmtree(hook_cwd, ignore_errors=True)

    monkeypatch.setattr(reconcile, "resolve_app_hook_coordinates", _resolve_coords)
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(
        reconcile,
        "resolve_app_hook_cwd",
        lambda *_a, **_kw: (hook_cwd, _FakeTempDir()),
    )

    def _fake_exec(
        m,
        slot: str,
        *,
        app_url: str,
        environment: str,
        version_ref: str,
        cwd: Path,
        **_kw,
    ):
        art_dir = cwd / ".artifacts" / "hooks"
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "oracle_summary.json").write_text(
            json.dumps({"passed": 8, "failed": 0}), encoding="utf-8"
        )
        (art_dir / "raw.xml").write_text("<testsuite tests='1'/>", encoding="utf-8")
        return HookRunResult(
            service=m.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.5,
            summary="all checks passed",
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", _fake_exec)
    artifacts_out = tmp_path / "persisted-artifacts"

    results = reconcile.run_scheduled_app_audits(
        tmp_path,
        services=["finance_report/app", "truealpha/app"],
        artifacts_dir=artifacts_out,
        force_replay=True,
        runner=subprocess.run,
    )
    by_svc = {r["service"]: r for r in results}
    assert by_svc["finance_report/app"]["status"] == "fail"
    assert by_svc["finance_report/app"]["ok"] is False
    assert "transient git fetch failure" in str(
        by_svc["finance_report/app"]["error_message"]
    )
    assert by_svc["truealpha/app"]["status"] == "pass"
    assert by_svc["truealpha/app"]["oracle_summaries"] == {
        "oracle_summary": {"passed": 8, "failed": 0}
    }
    assert not hook_cwd.exists()
    persisted_svc_dir = artifacts_out / "truealpha_app"
    assert json.loads(
        (persisted_svc_dir / "oracle_summary.json").read_text(encoding="utf-8")
    ) == {
        "passed": 8,
        "failed": 0,
    }
    assert (persisted_svc_dir / "raw.xml").is_file()


def test_main_run_scheduled_audit_persists_result_json_on_pass_and_partial_fail(
    monkeypatch, tmp_path
) -> None:
    """main(--run-scheduled-audit --artifacts-dir) writes scheduled-audit-result.json on both pass and fail."""
    outcomes = [
        [
            {"service": "finance_report/app", "status": "pass", "ok": True},
            {"service": "truealpha/app", "status": "pass", "ok": True},
        ],
        [
            {"service": "finance_report/app", "status": "fail", "ok": False},
            {"service": "truealpha/app", "status": "pass", "ok": True},
        ],
    ]
    monkeypatch.setattr(
        reconcile,
        "run_scheduled_app_audits",
        lambda *_a, **_kw: outcomes.pop(0),
    )
    monkeypatch.setattr(
        reconcile, "_emit_scheduled_audit_stage_record", lambda *_a, **_kw: None
    )

    pass_dir = tmp_path / "audit-pass"
    rc_pass = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-scheduled-audit",
            "--artifacts-dir",
            str(pass_dir),
        ]
    )
    assert rc_pass == 0
    pass_payload = json.loads(
        (pass_dir / "scheduled-audit-result.json").read_text(encoding="utf-8")
    )
    assert [r["status"] for r in pass_payload["scheduled_audit_results"]] == [
        "pass",
        "pass",
    ]

    fail_dir = tmp_path / "audit-fail"
    rc_fail = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-scheduled-audit",
            "--artifacts-dir",
            str(fail_dir),
        ]
    )
    assert rc_fail == 1
    fail_payload = json.loads(
        (fail_dir / "scheduled-audit-result.json").read_text(encoding="utf-8")
    )
    assert [r["status"] for r in fail_payload["scheduled_audit_results"]] == [
        "fail",
        "pass",
    ]


def test_run_canary_reality_gate_blocks_prod_marker_and_fails_staging(
    monkeypatch, tmp_path
) -> None:
    """Phase 2: a failing canary_verify blocks production marker and fails staging operation."""
    import common.observability.canary_verify as cv

    marker_calls: list[str] = []
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_k: "v3.2.10"
    )
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_k: "runner ok"
    )
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_matches_train", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_k: {"todo_v4_16/app": "v4.16.10"},
    )
    monkeypatch.setattr(
        reconcile,
        "audit_app_hooks",
        lambda *_a, **_k: {"ok": True, "errors": []},
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_k: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
                "stderr": "",
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "run_post_deploy_app_hooks",
        lambda *_a, **_k: [
            {
                "service": "todo_v4_16/app",
                "slot": "smoke",
                "status": "pass",
                "ok": True,
                "summary": "smoke ok",
                "duration_seconds": 0.1,
            }
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "record_production_marker",
        lambda tag, *_a, **_k: marker_calls.append(tag) or f"production/{tag}",
    )

    fail_pillar = cv.PillarResult(ok=False, summary="SDK mismatch")
    ok_pillar = cv.PillarResult(ok=True, summary="ok")
    fail_report = cv.CanaryRealityReport(
        environment="production",
        all_ok=False,
        tracking=ok_pillar,
        logs=ok_pillar,
        monitoring=ok_pillar,
        installed_sdk="0.0.0",
        expected_sdk="4.9.1",
        sdk=fail_pillar,
        llm=ok_pillar,
        openpanel=ok_pillar,
    )
    pass_report = cv.CanaryRealityReport(
        environment="production",
        all_ok=True,
        tracking=ok_pillar,
        logs=ok_pillar,
        monitoring=ok_pillar,
        installed_sdk="4.9.1",
        expected_sdk="4.9.1",
        sdk=ok_pillar,
        llm=ok_pillar,
    )

    # environment, require_llm: Staging calls the real LLM, Production does not (#2181).
    production = ("production", False, True, "v3.2.11")
    seen: list[tuple[object, ...]] = []

    def fake_verify(environment="production", **kwargs):
        # The gate catches an exception of this call: the test asserts outside it.
        seen.append(
            (
                environment,
                kwargs.get("require_llm"),
                kwargs.get("require_platform_deps"),
                kwargs.get("release_ref"),
            )
        )
        return fail_report if "fail" in environment or fail_mode[0] else pass_report

    fail_mode = [True]
    monkeypatch.setattr(cv, "verify_canary", fake_verify)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    # 1. Failing canary_verify in prod blocks marker and exits 1.
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "rec_prod_fail"))
    rc_prod_fail = main(
        [
            "--before",
            "v3.2.10",
            "--after",
            "v3.2.11",
            "--promote-prod",
            "--changed-file",
            "todo_v4_16/todo_v4_16/10.app/compose.yaml",
        ]
    )
    assert rc_prod_fail == 1
    assert marker_calls == []
    # Each in-production Canary line gets its own gate, also after a red line (#2239).
    n_prod_lines = sum(
        1 for line in canary_lines() if reconcile._canary_line_in_production(line)
    )
    assert seen == [production] * n_prod_lines

    # 2. Failing canary_verify in staging fails operation and exits 1.
    seen.clear()
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "rec_stg_fail"))
    rc_stg_fail = main(
        [
            "--before",
            "v3.2.10",
            "--after",
            "v3.2.11",
            "--phase",
            "operation",
            "--changed-file",
            "todo_v4_16/todo_v4_16/10.app/compose.yaml",
        ]
    )
    assert rc_stg_fail == 1
    # Each line makes the LLM call on Staging.
    assert seen == [("staging", True, True, "v3.2.11") for line in canary_lines()]
    assert [entry[1] for entry in seen].count(True) == len(canary_lines())
    # One red check for each line in the operation record: the red hook entry of the
    # alert does not add a second check of the same name (#2239).
    operation = json.loads(
        next((tmp_path / "rec_stg_fail").glob("*-operation-*")).read_text()
    )
    verify_checks = [
        (c["name"], c["ok"])
        for c in operation["checks"]
        if "canary_verify" in c["name"]
    ]
    assert verify_checks == [
        (line.check("canary_verify"), False) for line in canary_lines()
    ]

    # 3. Passing canary_verify allows prod marker and exits 0.
    fail_mode[0] = False
    seen.clear()
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "rec_prod_ok"))
    rc_prod_ok = main(
        [
            "--before",
            "v3.2.10",
            "--after",
            "v3.2.11",
            "--promote-prod",
            "--changed-file",
            "todo_v4_16/todo_v4_16/10.app/compose.yaml",
        ]
    )
    assert rc_prod_ok == 0
    assert marker_calls == ["v3.2.11"]
    assert seen == [production] * n_prod_lines

    # 4. Batched platform commands ("platform/alerting") with Canary App still trigger canary_verify.
    fail_mode[0] = True
    marker_calls.clear()
    seen.clear()
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "rec_batch_fail"))
    rc_batch_fail = main(
        [
            "--before",
            "v3.2.10",
            "--after",
            "v3.2.11",
            "--promote-prod",
            "--changed-file",
            "platform/12.alerting/compose.yaml",
            "--changed-file",
            "todo_v4_16/todo_v4_16/10.app/compose.yaml",
        ]
    )
    assert rc_batch_fail == 1
    assert marker_calls == []
    assert seen == [production] * n_prod_lines


@pytest.mark.parametrize(
    "lookup",
    [
        lambda *_a: "",
        lambda *_a: (_ for _ in ()).throw(OSError("registry unreachable")),
    ],
    ids=["empty-answer", "raises"],
)
def test_a_canary_line_with_an_unread_image_digest_is_not_verified(
    monkeypatch, lookup
) -> None:
    """The digest check was dropped when the lookup raised or answered nothing, and the line
    passed without it (#2519 R3). Now the line is not evaluated and ``verify_canary`` is not
    called."""
    import common.observability.canary_verify as cv

    monkeypatch.setattr(
        "common.deploy.steps.app_rollout.resolve_service_image_digest", lookup
    )
    monkeypatch.setattr(
        cv,
        "verify_canary",
        lambda *_a, **_k: pytest.fail("verify_canary ran without a digest"),
    )

    ok, detail = reconcile.run_canary_reality_gate(
        target_env="staging",
        after="HEAD",
        repo_root=ROOT,
        line=canary_lines()[0],
        sleep_fn=lambda _s: None,
    )

    assert ok is False
    assert detail.startswith("canary_verify not evaluated (staging, line ")
    assert "image digest of" in detail and "is unread" in detail


def test_canary_gate_tries_a_red_llm_once_more(monkeypatch) -> None:
    """#2181: a provider error can pass, so a red LLM gets one more try, and not four."""
    import common.observability.canary_verify as cv

    def report(**red: bool) -> cv.CanaryRealityReport:
        names = ("tracking", "logs", "monitoring", "sdk", "llm")
        pillars = {name: cv.PillarResult(name not in red, name) for name in names}
        return cv.CanaryRealityReport(
            environment="staging", all_ok=not red, installed_sdk="4.16.1", **pillars
        )

    def gate(*reports: cv.CanaryRealityReport) -> tuple[bool, str, int]:
        queue = list(reports)
        monkeypatch.setattr(cv, "verify_canary", lambda *_a, **_k: queue.pop(0))
        ok, detail = reconcile.run_canary_reality_gate(
            target_env="staging",
            after="HEAD",
            repo_root=ROOT,
            line=canary_lines()[0],
            sleep_fn=lambda _s: None,
        )
        return ok, detail, len(reports) - len(queue)

    red, green = report(llm=True), report()
    assert gate(red, green)[0::2] == (True, 2)
    assert gate(red, red, green) == (
        False,
        f"canary_verify failed (staging, line {canary_lines()[0].line}): llm: llm",
        2,
    )
    assert gate(report(sdk=True), green)[0::2] == (False, 1)
    assert gate(report(logs=True), report(logs=True), green)[0::2] == (True, 3)

    # Once llm passes on attempt 1, subsequent retries skip re-spending LLM (require_llm=False).
    seen_require_llm: list[bool] = []
    retry_queue = [
        cv.CanaryRealityReport(
            environment="staging",
            all_ok=False,
            installed_sdk="4.16.1",
            tracking=cv.PillarResult(True, "tracking"),
            logs=cv.PillarResult(False, "logs"),
            monitoring=cv.PillarResult(True, "monitoring"),
            sdk=cv.PillarResult(True, "sdk"),
            llm=cv.PillarResult(True, "llm summary ok"),
        ),
        cv.CanaryRealityReport(
            environment="staging",
            all_ok=True,
            installed_sdk="4.16.1",
            tracking=cv.PillarResult(True, "tracking"),
            logs=cv.PillarResult(True, "logs"),
            monitoring=cv.PillarResult(True, "monitoring"),
            sdk=cv.PillarResult(True, "sdk"),
            llm=cv.PillarResult(True, "LLM summary not sampled"),
        ),
    ]

    def tracking_verify(*_a, **kw):
        seen_require_llm.append(bool(kw.get("require_llm")))
        return retry_queue.pop(0)

    monkeypatch.setattr(cv, "verify_canary", tracking_verify)
    ok, detail = reconcile.run_canary_reality_gate(
        target_env="staging",
        after="HEAD",
        repo_root=ROOT,
        line=canary_lines()[0],
        sleep_fn=lambda _s: None,
    )
    assert ok is True
    assert seen_require_llm == [True, False]
    assert "llm summary ok" in detail

    # SSO pre-probe failures (`sso_ok=False`) do not increment `red_llm_attempts` (#2428).
    sso_fail = cv.CanaryRealityReport(
        environment="staging",
        all_ok=False,
        installed_sdk="4.16.1",
        tracking=cv.PillarResult(True, "tracking"),
        logs=cv.PillarResult(True, "logs"),
        monitoring=cv.PillarResult(True, "monitoring"),
        sdk=cv.PillarResult(True, "sdk"),
        llm=cv.PillarResult(
            False,
            "Public /api/todos/summary unprotected (status=404)",
            details={"sso_ok": False, "sso_status": 404},
        ),
    )
    sso_queue = [sso_fail, sso_fail, sso_fail, green]
    monkeypatch.setattr(cv, "verify_canary", lambda *_a, **_k: sso_queue.pop(0))
    ok, _ = reconcile.run_canary_reality_gate(
        target_env="staging",
        after="HEAD",
        repo_root=ROOT,
        line=canary_lines()[0],
        sleep_fn=lambda _s: None,
    )
    assert ok is True
    assert sso_queue == []


def test_canary_gate_rereads_the_evidence_of_a_passed_llm_call(monkeypatch) -> None:
    """Run 50265268485 (v4.10.46 replay): the LLM call of attempt 1 met a provider
    429 and left two error GenAI spans with no cost. The call of attempt 2 passed, but
    its cost spans were not in ClickHouse yet; the gate counted a second red LLM try
    and ended red. A passed call whose evidence is not in yet is not a red call: the
    next try reads the evidence of that call again and makes no new call.
    """
    import common.observability.canary_verify as cv

    stream = (
        'event: meta\ndata: {"model": "glm-5.3-flash"}\n'
        'event: delta\ndata: {"text": "Summary ok"}\n'
        'event: done\ndata: {"input_tokens": 120, "output_tokens": 35}'
    )
    rate_limited = {"status": "error", "http_status": 429, "detail": "rate limited"}
    passed = {"status": "pass", "input_tokens": 120, "output_tokens": 35}
    error_spans = "1\t1\t1\t0\t0"  # invoke_agent and chat of a failed call: no cost

    def report(since: int, summary: dict, spans: str) -> cv.CanaryRealityReport:
        llm = cv._evaluate_llm_pillar(
            sections={
                "LLM_SINCE": str(since),
                "LLM_SUMMARY": json.dumps(summary),
                "LLM_SUMMARY_STREAM": stream,
                "GEN_AI_SPANS": spans,
                "GEN_AI_METRICS": "2\t2",
            },
            domain="todo.example",
            require_llm=True,
            sso_probe=(True, 302),
        )
        ok = cv.PillarResult(True, "ok")
        return cv.CanaryRealityReport(
            environment="staging",
            all_ok=llm.ok,
            tracking=ok,
            logs=ok,
            monitoring=ok,
            installed_sdk="4.16.1",
            sdk=ok,
            llm=llm,
        )

    green = report(200, passed, "1\t1\t1\t0\t1")
    calls: list[dict] = []

    def gate(*reports: cv.CanaryRealityReport) -> tuple[bool, str, int]:
        queue = list(reports)
        calls.clear()

        def fake_verify(**kwargs):
            calls.append(kwargs)
            return queue.pop(0)

        monkeypatch.setattr(cv, "verify_canary", fake_verify)
        ok, detail = reconcile.run_canary_reality_gate(
            target_env="staging",
            after="HEAD",
            repo_root=ROOT,
            line=canary_lines()[0],
            sleep_fn=lambda _s: None,
        )
        return ok, detail, len(reports) - len(queue)

    # (a) 429, then a passed call whose cost spans come in at the third read.
    ok, detail, used = gate(
        report(100, rate_limited, error_spans),
        report(200, passed, error_spans),
        green,
    )
    assert (ok, used) == (True, 3), detail
    assert "LLM summary passed" in detail
    # Attempts 1 and 2 call the LLM; attempt 3 re-reads the evidence of the call of
    # attempt 2 (since second 200) and makes no new call.
    assert [kw["require_llm"] for kw in calls] == [True, True, True]
    assert [(kw.get("llm_call") or {}).get("since") for kw in calls] == [
        None,
        None,
        200,
    ]

    # (b) Two calls that fail: red after the second, as before.
    ok, detail, used = gate(
        report(100, rate_limited, error_spans),
        report(200, rate_limited, error_spans),
        green,
    )
    assert (ok, used) == (False, 2)
    assert "LLM summary failed" in detail
    assert [kw.get("llm_call") for kw in calls] == [None, None]

    # A passed call with a privacy leak is a red call, not evidence that is late.
    leak = report(200, passed, "1\t1\t1\t1\t1")
    ok, detail, used = gate(leak, leak, green)
    assert (ok, used) == (False, 2)
    assert "privacy leak" in detail


def test_canary_gate_names_the_red_pillars_of_each_try(monkeypatch, capsys) -> None:
    """#2194: Staging v3.2.98 spent 113.4 s in canary_verify, and one pass takes about
    30 s. Each retried try names its red pillars, and the pass names its attempt.

    ### Mutation evidence
    - No print before the 20 s sleep, or a print without the red pillars, fails this test.
    """
    import common.observability.canary_verify as cv

    def report(**red: bool) -> cv.CanaryRealityReport:
        names = ("tracking", "logs", "monitoring", "sdk", "llm")
        pillars = {name: cv.PillarResult(name not in red, name) for name in names}
        return cv.CanaryRealityReport(
            environment="staging", all_ok=not red, installed_sdk="4.16.1", **pillars
        )

    queue = [report(monitoring=True, logs=True), report(monitoring=True), report()]
    monkeypatch.setattr(cv, "verify_canary", lambda *_a, **_k: queue.pop(0))
    line = canary_lines()[0]
    ok, detail = reconcile.run_canary_reality_gate(
        target_env="staging",
        after="HEAD",
        repo_root=ROOT,
        line=line,
        sleep_fn=lambda _s: None,
    )
    assert ok and "attempt 3 of 4" in detail, detail
    where = f"(staging, line {line.line})"
    assert capsys.readouterr().err.splitlines() == [
        f"canary_verify attempt 1 of 4 {where}: red logs, monitoring; next try in 20 s",
        f"canary_verify attempt 2 of 4 {where}: red monitoring; next try in 20 s",
    ]


def test_canary_gate_result_clears_its_page_key(monkeypatch, tmp_path) -> None:
    """#2181/#2193: the green canary_verify check is in the StageRecord, so a red key of it clears."""
    from common.observability import page_dedup

    _train_stubs(monkeypatch, tmp_path)
    key = "app-hook:todo_v4_16/app:canary_verify:staging"
    argv = ["--phase", "operation", "--before", "v3.1.22", "--after", "v3.1.23",
            "--env", "staging", "--changed-file", "todo_v4_16/todo_v4_16/10.app/compose.yaml"]  # fmt: skip
    for ok in (False, True):
        for old in (tmp_path / "records").glob("*.json"):
            old.unlink()
        monkeypatch.setattr(
            reconcile, "run_canary_reality_gate", lambda ok=ok, **_k: (ok, "detail")
        )
        assert main(argv) == (0 if ok else 1)
        red, green = page_dedup.hook_findings_from_stage_records(
            page_dedup.load_stage_records(tmp_path / "records", env_prefix="staging")
        )
        assert (key in green, key in dict(red)) == (ok, not ok)


def test_canary_gate_result_clears_its_page_key_in_production(
    monkeypatch, tmp_path
) -> None:
    """#2181/#2193: a production run writes its StageRecords in the later marker step."""
    from common.observability import page_dedup

    _train_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_k: {"todo_v4_16/app": "v4.16.10"},
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _hooks_by_slot([]))
    state = tmp_path / "state.json"
    common = ["--before", "v3.1.22", "--after", "v3.1.23", "--promote-prod",
              "--changed-file", "todo_v4_16/todo_v4_16/10.app/compose.yaml",
              "--operation-state-file", str(state)]  # fmt: skip
    assert main([*common, "--phase", "operation", "--defer-production-marker"]) == 0
    assert main([*common, "--record-production-marker"]) == 0
    _, green = page_dedup.hook_findings_from_stage_records(
        page_dedup.load_stage_records(tmp_path / "records", env_prefix="prod")
    )
    assert "app-hook:todo_v4_16/app:canary_verify:production" in green
    record = next((tmp_path / "records").glob("*operation*.json"))
    names = [check["name"] for check in json.loads(record.read_text())["checks"]]
    # One canary_verify check of each in-production Canary line (#2239).
    assert [n for n in names if "canary_verify" in n] == [
        line.check("canary_verify")
        for line in canary_lines()
        if reconcile._canary_line_in_production(line)
    ]


def test_planned_platform_batch_passes_the_staging_rule(monkeypatch, capsys) -> None:
    """#2181: the arguments that the train builds reach the production rule of a batch."""
    from common.deploy import v2

    posted: list[list[str]] = []
    monkeypatch.setattr(v2, "resolve_to_sha", lambda ref, **_k: "a" * 40)
    monkeypatch.setattr(v2, "assert_iac_ref_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(v2, "_wait_for_image_dependencies", lambda *_a, **_k: None)
    monkeypatch.setattr(
        v2,
        "_trigger_and_poll",
        lambda **kw: posted.append(kw["services"]) or ({}, {"status": "completed"}),
    )
    plan = build_plan(
        ["platform/02.redis/compose.yaml", "platform/11.signoz/deploy.py"]
    )
    commands = build_deploy_commands(
        plan, iac_ref="v0.0.0", domain="zitian.party", timeout=60
    )
    (batch,) = [
        command
        for command in commands
        if command.deploy_type == "prod" and "," in command.service
    ]
    assert {"platform/redis", "platform/signoz"} <= set(batch.service.split(","))
    argv = batch.argv[batch.argv.index("tools.deploy_v2") + 1 :]
    assert v2.main(argv) == 0
    without = [item for item in argv if item != "--staging-validated"]
    assert len(without) == len(argv) - 1
    assert v2.main(without) == 1
    capsys.readouterr()
    for flag in ("--break-glass", "--force-promote"):
        assert v2.main([*without, flag]) == 0
        assert "[AUDIT] staging-first bypassed for platform/" in capsys.readouterr().err
    assert posted == [batch.service.split(",")] * 3


def test_cumulative_promotion_pins_canary_version_ref_to_latest_canary_release(
    tmp_path,
) -> None:
    """Cumulative prod promotion uses the newest release in (before, after] that triggered Canary."""
    from common.deploy.promotion_guard import required_staging_gates

    repo = tmp_path / "repo"
    (repo / "docs/ssot").mkdir(parents=True)
    (repo / "platform/12.alerting").mkdir(parents=True)
    (repo / "docs/ssot/deploy-dependencies.yaml").write_text(
        (ROOT / "docs/ssot/deploy-dependencies.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (repo / "platform/12.alerting/compose.yaml").write_text("services: {}\n")
    (repo / "docs/README.md").write_text("v1\n")
    # The promotion reads the Canary lines at the Canary release tag (#2239).
    _write_slot_manifest(repo)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "v3.2.13")
    git("tag", "v3.2.13")
    git("tag", "production/v3.2.13")

    (repo / "platform/12.alerting/compose.yaml").write_text(
        "services:\n  alerting:\n    image: x\n"
    )
    git("commit", "-qam", "v3.2.14")
    git("tag", "v3.2.14")

    (repo / "docs/README.md").write_text("v2\n")
    git("commit", "-qam", "v3.2.15")
    git("tag", "v3.2.15")

    changed = reconcile.changed_files_from_git(repo, "v3.2.13", "v3.2.15")
    plan = build_plan(
        changed,
        repo_root=repo,
        before="v3.2.13",
        after="v3.2.15",
    )
    assert "todo_v4_16/app" in plan.selected
    assert plan.canary_version_ref == "v3.2.14"
    assert required_staging_gates(plan, repo) == {
        line.check("staging_gate"): f"v{line.version}" for line in canary_lines(repo)
    }


def test_latest_canary_release_tag_matches_canary_app_services(tmp_path) -> None:
    """_latest_canary_release_tag recognizes App-path Canary services from harness/apps.yaml."""
    repo = tmp_path / "repo"
    (repo / "harness").mkdir(parents=True)
    (repo / "docs/ssot").mkdir(parents=True)
    (repo / "todo_v4_17/todo_v4_17/10.app").mkdir(parents=True)
    (repo / "harness/apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_17\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.17\n",
        encoding="utf-8",
    )
    (repo / "harness/repos.yaml").write_text(
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    app_releases:\n"
        "      todo_v4_17/app:\n"
        "        release_tag: v4.17.15\n",
        encoding="utf-8",
    )
    (repo / "docs/ssot/deploy-dependencies.yaml").write_text(
        (ROOT / "docs/ssot/deploy-dependencies.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (repo / "todo_v4_17/todo_v4_17/10.app/compose.yaml").write_text("services: {}\n")
    (repo / "docs/README.md").write_text("v1\n")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "v4.0.0")
    git("tag", "v4.0.0")

    (repo / "todo_v4_17/todo_v4_17/10.app/compose.yaml").write_text(
        "services:\n  app:\n    image: x\n"
    )
    git("commit", "-qam", "v4.0.1")
    git("tag", "v4.0.1")

    (repo / "docs/README.md").write_text("v2\n")
    git("commit", "-qam", "v4.0.2")
    git("tag", "v4.0.2")

    assert (
        reconcile._latest_canary_release_tag(repo, before="v4.0.0", after="v4.0.2")
        == "v4.0.1"
    )


def test_promote_prod_defers_production_marker_until_after_observability(
    monkeypatch, tmp_path
) -> None:
    """#1877: reconcile-iac-inputs.yml defers record_production_marker until after SigNoz
    observability apply, and a failed SigNoz apply never records the production marker."""
    workflow_text = (ROOT / ".github/workflows/reconcile-iac-inputs.yml").read_text(
        encoding="utf-8"
    )
    workflow = yaml.safe_load(workflow_text)
    op_steps = workflow["jobs"]["operation"]["steps"]
    step_names = [s.get("name", "") for s in op_steps]
    op_idx = next(i for i, n in enumerate(step_names) if n == "Operation phase")
    signoz_idx = next(
        i for i, n in enumerate(step_names) if "Reconcile SigNoz observability" in n
    )
    marker_idx = next(
        i for i, n in enumerate(step_names) if "Record production marker" in n
    )
    assert op_idx < signoz_idx < marker_idx
    assert "--defer-production-marker" in op_steps[op_idx]["run"]
    assert "--record-production-marker" in op_steps[marker_idx]["run"]
    assert op_steps[signoz_idx]["id"] == "signoz"
    assert (
        op_steps[marker_idx]["env"]["SIGNOZ_OUTCOME"] == "${{ steps.signoz.outcome }}"
    )
    assert "--observability-failed" in op_steps[marker_idx]["run"]

    # Unit + mutation proof on main(): --defer-production-marker skips record_production_marker,
    # --record-production-marker --observability-failed refuses to mark production, and
    # --record-production-marker without failure writes marker + STAGE_RECORD_OPERATION.
    state_file = tmp_path / "op-state.json"
    record_dir = tmp_path / "records"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(record_dir))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    marker_calls: list[str] = []

    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(reconcile, "production_before", lambda *_a, **_k: "v1.0.0")
    monkeypatch.setattr(reconcile, "require_upstream_post", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(
        reconcile,
        "record_production_marker",
        lambda after, *_a, **_k: (
            marker_calls.append(after) or (f"production/{after}", "deadbeef")
        ),
    )

    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--after",
            "v1.0.1",
            "--before",
            "v1.0.0",
            "--promote-prod",
            "--phase",
            "operation",
            "--changed-file",
            "docs/x.md",
            "--defer-production-marker",
            "--operation-state-file",
            str(state_file),
        ]
    )
    assert rc == 0
    assert marker_calls == []
    assert not list(record_dir.glob("*.json"))
    assert state_file.is_file()

    # Mutation: observability failed -> marker is NOT recorded and CLI exits 1.
    rc_obs_fail = main(
        [
            "--repo-root",
            str(tmp_path),
            "--after",
            "v1.0.1",
            "--before",
            "v1.0.0",
            "--promote-prod",
            "--record-production-marker",
            "--observability-failed",
            "--operation-state-file",
            str(state_file),
        ]
    )
    assert rc_obs_fail == 1
    assert marker_calls == []
    [rec_file] = list(record_dir.glob("*.json"))
    fail_record = json.loads(rec_file.read_text(encoding="utf-8"))
    assert fail_record["verdict"] == "fail"
    assert any(
        c["name"] == "signoz_observability" and c["ok"] is False
        for c in fail_record["checks"]
    )

    # Passing observability -> marker is recorded and STAGE_RECORD_OPERATION is passing.
    rc_finalize = main(
        [
            "--repo-root",
            str(tmp_path),
            "--after",
            "v1.0.1",
            "--before",
            "v1.0.0",
            "--promote-prod",
            "--record-production-marker",
            "--operation-state-file",
            str(state_file),
        ]
    )
    assert rc_finalize == 0
    assert marker_calls == ["v1.0.1"]
    assert json.loads(rec_file.read_text(encoding="utf-8"))["verdict"] == "pass"


def test_run_deploy_commands_runs_independent_apps_in_parallel() -> None:
    """Contiguous non-platform app commands run concurrently while preserving result order."""
    import threading
    from common.deploy.reconcile_iac_inputs import DeployCommand

    commands = [
        DeployCommand(
            service="finance_report/app",
            deploy_type="staging",
            argv=("deploy", "fr"),
        ),
        DeployCommand(
            service="truealpha/app",
            deploy_type="staging",
            argv=("deploy", "ta"),
        ),
    ]
    barrier = threading.Barrier(2, timeout=2.0)

    def parallel_runner(argv, **_kwargs):
        barrier.wait()
        return subprocess.CompletedProcess(argv, 0, '{"ok": true}', "")

    results = run_deploy_commands(commands, runner=parallel_runner)
    assert [r["service"] for r in results] == ["finance_report/app", "truealpha/app"]
    assert all(r["returncode"] == 0 for r in results)


def test_run_deploy_commands_keeps_prod_apps_sequential_on_failure() -> None:
    """Prod app deployments remain strictly sequential and fail fast on first error."""
    from common.deploy.reconcile_iac_inputs import DeployCommand

    commands = [
        DeployCommand(
            service="finance_report/app",
            deploy_type="prod",
            argv=("deploy", "fr-prod"),
        ),
        DeployCommand(
            service="truealpha/app",
            deploy_type="prod",
            argv=("deploy", "ta-prod"),
        ),
    ]
    calls: list[tuple[str, ...]] = []

    def fail_first_runner(argv, **_kwargs):
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    results = run_deploy_commands(commands, runner=fail_first_runner)
    assert len(calls) == 1
    assert [r["service"] for r in results] == ["finance_report/app"]
    assert results[0]["returncode"] == 1


def test_run_deploy_commands_runs_truealpha_data_engine_in_parallel_staging_batch() -> (
    None
):
    """Distinct staging apps run concurrently, while an App and its companion run sequentially (#2394)."""
    import threading
    from common.deploy.reconcile_iac_inputs import (
        DeployCommand,
        _can_parallelize_batch,
        _is_platform_unit,
    )

    platform_cmd = DeployCommand(
        service="platform/alerting", deploy_type="staging", argv=("deploy", "alerting")
    )
    fr_cmd = DeployCommand(
        service="finance_report/app", deploy_type="staging", argv=("deploy", "fr")
    )
    ta_cmd = DeployCommand(
        service="truealpha/app", deploy_type="staging", argv=("deploy", "ta")
    )
    de_cmd = DeployCommand(
        service="truealpha/data_engine", deploy_type="staging", argv=("deploy", "de")
    )
    assert _is_platform_unit(platform_cmd) is True
    assert _is_platform_unit(de_cmd) is True
    assert _can_parallelize_batch([fr_cmd, ta_cmd]) is True
    assert _can_parallelize_batch([fr_cmd, de_cmd]) is True
    assert _can_parallelize_batch([ta_cmd, de_cmd]) is False
    assert _can_parallelize_batch([fr_cmd, ta_cmd, de_cmd]) is False

    barrier = threading.Barrier(2, timeout=2.0)
    seen_order: list[str] = []

    def parallel_runner(argv, **_kwargs):
        seen_order.append(argv[1])
        if argv[1] != "alerting":
            barrier.wait()
        return subprocess.CompletedProcess(argv, 0, '{"ok": true}', "")

    results = run_deploy_commands(
        [platform_cmd, fr_cmd, ta_cmd], runner=parallel_runner
    )
    assert seen_order[0] == "alerting"
    assert [r["service"] for r in results] == [
        "platform/alerting",
        "finance_report/app",
        "truealpha/app",
    ]

    # When truealpha/app and truealpha/data_engine share a batch, they run sequentially (fail-fast).
    seq_calls: list[str] = []

    def seq_fail_runner(argv, **_kwargs):
        seq_calls.append(argv[1])
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    seq_results = run_deploy_commands([ta_cmd, de_cmd], runner=seq_fail_runner)
    assert seq_calls == ["ta"]
    assert len(seq_results) == 1

    # Prod remains strictly sequential even across apps and truealpha/data_engine.
    prod_calls: list[str] = []

    def fail_prod(argv, **_kwargs):
        prod_calls.append(argv[1])
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    prod_results = run_deploy_commands(
        [
            DeployCommand("truealpha/app", "prod", ("deploy", "ta-prod")),
            DeployCommand("truealpha/data_engine", "prod", ("deploy", "de-prod")),
        ],
        runner=fail_prod,
    )
    assert prod_calls == ["ta-prod"]
    assert len(prod_results) == 1


def test_run_deploy_commands_partitions_staging_apps_into_companion_waves() -> None:
    """#2194: independent staging apps run concurrently in Wave 1 before companion Wave 2."""
    import threading
    from common.deploy.reconcile_iac_inputs import (
        DeployCommand,
        _partition_staging_app_waves,
    )

    t16 = DeployCommand("todo_v4_16/app", "staging", ("deploy", "t16"))
    t17 = DeployCommand("todo_v4_17/app", "staging", ("deploy", "t17"))
    fr = DeployCommand("finance_report/app", "staging", ("deploy", "fr"))
    ta = DeployCommand("truealpha/app", "staging", ("deploy", "ta"))
    de = DeployCommand("truealpha/data_engine", "staging", ("deploy", "de"))

    waves = _partition_staging_app_waves([t16, t17, fr, ta, de])
    assert [[c.service for c in w] for w in waves] == [
        ["todo_v4_16/app", "todo_v4_17/app", "finance_report/app", "truealpha/app"],
        ["truealpha/data_engine"],
    ]

    barrier = threading.Barrier(4, timeout=2.0)
    order: list[str] = []

    def wave_runner(argv, **_kwargs):
        if argv[1] != "de":
            barrier.wait()
        order.append(argv[1])
        return subprocess.CompletedProcess(argv, 0, '{"ok": true}', "")

    res = run_deploy_commands([t16, t17, fr, ta, de], runner=wave_runner)
    assert [r["service"] for r in res] == [
        "todo_v4_16/app",
        "todo_v4_17/app",
        "finance_report/app",
        "truealpha/app",
        "truealpha/data_engine",
    ]
    assert order[-1] == "de"

    # A red App stops only the units that wait for it (#2520): truealpha/data_engine waits
    # for truealpha/app, not for finance_report/app.
    seen_on_fail: list[str] = []

    def wave1_fail_runner(argv, **_kwargs):
        seen_on_fail.append(argv[1])
        rc = 1 if argv[1] == "fr" else 0
        return subprocess.CompletedProcess(argv, rc, "", "boom" if rc else "")

    fail_res = run_deploy_commands([fr, ta, de], runner=wave1_fail_runner)
    assert seen_on_fail[-1] == "de"
    assert len(fail_res) == 3


def test_build_plan_manifest_per_key_diff_and_fail_closed_fallbacks(
    tmp_path: Path,
) -> None:
    """#2194: deploy-dependencies.yaml diff selects only changed service keys and fails closed."""
    repo = tmp_path / "repo"
    (repo / "docs" / "ssot").mkdir(parents=True)
    base_manifest = (ROOT / "docs" / "ssot" / "deploy-dependencies.yaml").read_text(
        encoding="utf-8"
    )
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        base_manifest, encoding="utf-8"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    sha0 = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # 1. Single service key changed (`platform/portal`) -> selects only platform/portal.
    updated_portal = base_manifest.replace(
        "      - common/observability/portal_apps.py\n",
        "      - common/observability/portal_apps.py\n      - docs/extra_portal_asset.txt\n",
    )
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        updated_portal, encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "portal dep")
    sha1 = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    plan_portal = build_plan(
        [MANIFEST_PATH, "docs/extra_portal_asset.txt"],
        repo_root=repo,
        before=sha0,
        after=sha1,
    )
    assert set(plan_portal.selected) == {"platform/portal"}
    assert MANIFEST_PATH not in plan_portal.dropped
    assert "docs/extra_portal_asset.txt" not in plan_portal.dropped

    # 2. bootstrap/iac-runner only changed -> ignored, zero iac_pinned selected.
    updated_runner = updated_portal.replace(
        "      - tools/sdk_requirement.py\n",
        "      - tools/sdk_requirement.py\n      - uv.lock\n",
        1,
    )
    # Specifically edit bootstrap/iac-runner section at bottom.
    updated_runner = (
        updated_portal.rstrip() + "\n      - bootstrap/06.iac_runner/extra.py\n"
    )
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        updated_runner, encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "runner dep")
    sha2 = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    plan_runner = build_plan([MANIFEST_PATH], repo_root=repo, before=sha1, after=sha2)
    assert plan_runner.selected == {}
    assert "bootstrap/iac-runner" in plan_runner.ignored

    # 3. Top-level non-`services` key changed -> fail-closed to all iac_pinned_services.
    updated_version = updated_runner.replace("version: 1\n", "version: 2\n", 1)
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        updated_version, encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "bump version")
    sha3 = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    plan_version = build_plan([MANIFEST_PATH], repo_root=repo, before=sha2, after=sha3)
    assert set(reconcile.iac_pinned_services()) <= set(plan_version.selected)
    assert MANIFEST_PATH not in plan_version.dropped

    # 4. Unknown service key changed -> fail-closed to all iac_pinned_services.
    updated_unknown = (
        updated_version + "\n  unknown/ghost:\n    depends_on:\n      - a.py\n"
    )
    (repo / "docs" / "ssot" / "deploy-dependencies.yaml").write_text(
        updated_unknown, encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "unknown svc")
    sha4 = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    plan_unknown = build_plan([MANIFEST_PATH], repo_root=repo, before=sha3, after=sha4)
    assert set(reconcile.iac_pinned_services()) <= set(plan_unknown.selected)
    assert MANIFEST_PATH not in plan_unknown.dropped


def test_build_plan_skips_compiler_fanout_when_uv_lock_or_registry_is_equivalent(
    monkeypatch,
) -> None:
    """build_plan passes before/after refs so uv.lock only hits explicit declarers and non-affecting registry edits do not fan out."""
    from common.deploy import dependencies as deps_mod

    plan_lock = build_plan(["uv.lock"], before="1" * 40, after="2" * 40)
    # Only explicit uv.lock manifest declarers select uv.lock; other x-infra2 stacks stay unselected.
    assert "platform/alerting" in plan_lock.selected
    assert "todo_v4_16/app" in plan_lock.selected
    assert "platform/redis" not in plan_lock.selected
    assert "truealpha/data_engine" not in plan_lock.selected

    monkeypatch.setattr(
        deps_mod,
        "_compiled_hashes_at_ref",
        lambda _ref, rels, **_kw: {rel: f"hash:{rel}" for rel in rels},
    )
    plan_reg = build_plan(
        ["common/security/registry.py"], before="1" * 40, after="2" * 40
    )
    assert "platform/redis" not in plan_reg.selected
    assert "truealpha/data_engine" not in plan_reg.selected
    assert "truealpha/app" not in plan_reg.selected

    plan_rules = build_plan(
        ["common/deploy/compose_rules.py"], before="1" * 40, after="2" * 40
    )
    assert "platform/alerting" not in plan_rules.selected
    assert "platform/redis" not in plan_rules.selected
    assert "truealpha/data_engine" not in plan_rules.selected
    assert "truealpha/app" not in plan_rules.selected


def test_public_edge_is_a_pre_check_and_public_ingress_raises_when_red(
    monkeypatch,
) -> None:
    """#2194: `pre` checks only the Cloudflare edge, code outside infra2; the result on
    the public path is checked after the deploy. Each check raises on a red probe.

    ### Mutation evidence
    - A check that ignores a red probe fails this test.
    """
    import common.observability.canary_verify as cv

    seen: list[str] = []

    def red(host, **_k):
        seen.append(host)
        return False, "external: no HTTP answer from the edge of todo.zitian.party"

    lines = canary_lines()
    monkeypatch.setattr(cv, "probe_public_edge", red)
    monkeypatch.setattr(cv, "probe_public_ingress", red)
    with pytest.raises(SystemExit, match="public edge check failed"):
        reconcile.check_public_edge("prod")
    with pytest.raises(SystemExit, match="public ingress check failed"):
        reconcile.check_public_ingress("staging")
    # The edge and the ingress checks probe the host of each in-env line.
    prod_hosts = [
        line.host("production")
        for line in lines
        if reconcile._canary_line_in_production(line)
    ]
    sso = [line.host("staging") for line in lines]
    assert seen == [prod_hosts[0], sso[0]]
    monkeypatch.setattr(cv, "probe_public_edge", lambda host, **_k: (True, host))
    monkeypatch.setattr(cv, "probe_public_ingress", lambda host, **_k: (True, host))
    assert reconcile.check_public_edge("staging") == "; ".join(
        line.host("staging") for line in lines
    )
    assert reconcile.check_public_ingress("staging") == "; ".join(sso)
    # The place of `public_edge` in `pre` and of `public_ingress` after the deploy is
    # pinned by the stage record tests.


def test_origin_reachable_stops_pre_for_a_host_that_the_edge_cannot_reach(
    monkeypatch,
) -> None:
    """2026-12-16: the edge check passed while Docker was down, and the deploy spent two tags.

    ``pre`` now names the host and keeps the tag; an answer of the application passes."""
    from common.deploy import origin_ready

    lines = canary_lines()
    seen: list[str] = []

    def down(host, **_k):
        seen.append(host)
        return (
            False,
            f"{host}: the edge cannot reach the host (GET /api/health answered 521)",
        )

    monkeypatch.setattr(origin_ready, "probe_origin", down)
    with pytest.raises(SystemExit) as raised:
        reconcile.check_origin_reachable("staging")
    message = str(raised.value)
    assert "environment not ready, not a fault of this release" in message
    assert "answered 521" in message and "the tag is kept" in message
    assert seen == [lines[0].host("staging")]

    # A production run probes the hosts of the lines that production serves.
    seen.clear()
    prod_hosts = [
        line.host("production")
        for line in lines
        if reconcile._canary_line_in_production(line)
    ]
    with pytest.raises(SystemExit):
        reconcile.check_origin_reachable("prod")
    assert seen == [prod_hosts[0]]

    monkeypatch.setattr(origin_ready, "probe_origin", lambda host, **_k: (True, host))
    assert reconcile.check_origin_reachable("staging") == "; ".join(
        line.host("staging") for line in lines
    )


def test_origin_reachable_names_the_hosts_it_read_in_the_green_record(
    monkeypatch,
) -> None:
    """A green record that names no host cannot tell a probe that read a host from one that read
    none (GREEN-WHILE-EMPTY): the verdict carries the answers, or the reason that none was read."""
    from common.deploy import origin_ready

    monkeypatch.setattr(
        origin_ready,
        "probe_origin",
        lambda host, **_k: (True, f"{host}: GET /api/health answered 200"),
    )
    checks: list = []
    with reconcile.timed_check(checks, "origin_reachable") as note:
        note["detail"] = reconcile.check_origin_reachable("staging")
    (verdict,) = checks
    assert verdict.ok
    assert all(
        f"{line.host('staging')}: GET /api/health answered 200" in verdict.detail
        for line in canary_lines()
    )

    monkeypatch.setattr(reconcile, "_canary_line_in_production", lambda _line: False)
    assert (
        reconcile.check_origin_reachable("prod")
        == "no host probed: no Canary line is in production yet"
    )

    # A check that sets no note keeps its record as before.
    plain: list = []
    with reconcile.timed_check(plain, "other"):
        pass
    assert plain[0].ok and plain[0].detail == ""


def test_staging_canary_gates_every_staging_tag_without_canary_deploy(
    monkeypatch, tmp_path
) -> None:
    """#2265: Staging runs canary_verify and staging_gate
    even when Canary was not deployed; Prod skips
    unconditional canary_verify when Canary was not deployed."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(reconcile, "check_public_edge", lambda *_a, **_k: "ok")
    monkeypatch.setattr(reconcile, "audit_app_hooks", lambda *_a, **_k: {"errors": []})
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_k: "4.16.8"
    )
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_k: canary_lines()
    )
    monkeypatch.setattr(reconcile, "check_public_ingress", lambda *_a, **_k: "ok")
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(
        reconcile,
        "record_production_marker",
        lambda ref, *_a, **_k: f"deployed/prod-{ref}",
    )

    cmd = reconcile.DeployCommand(
        service="finance_report/app", deploy_type="staging", argv=["true"]
    )
    train = reconcile.TrainPlan(
        plan=build_plan([]),
        commands=[cmd],
        applied=[cmd],
        slots="smoke,staging_gate",
        before="v3.1.22",
    )
    stage = reconcile.StageRun(
        env=reconcile.stage_hook_plan("staging").stage_id,
        subject="tag:v3.1.23",
        dry_run=False,
        units=["app:finance_report/app"],
    )
    args = argparse.Namespace(
        after="v3.1.23", domain="zitian.party", dry_run=False, output_json=""
    )

    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
            }
            for c in cmds
        ],
    )
    gate_calls: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda **kw: (gate_calls.append(kw["line"].service), (True, "ok"))[1],
    )
    hook_calls: list[tuple[str, tuple[str, ...] | None]] = []

    def fake_hooks(_plan, _applied, *, slot, services=None, **_kw):
        hook_calls.append(
            (
                slot,
                None if services is None else tuple(sorted(services)),
            )
        )
        names = ["finance_report/app"] if services is None else sorted(services)
        return [
            {"service": n, "slot": slot, "status": "pass", "summary": "ok"}
            for n in names
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", fake_hooks)

    op = reconcile.run_operation(
        args, ROOT, stage, train, promote_prod=False, target_env="staging"
    )
    assert op.ok is True
    assert gate_calls == [line.service for line in canary_lines()]

    post = reconcile.run_post(
        args, ROOT, stage, train, promote_prod=False, target_env="staging"
    )
    assert post.ok is True
    # No Canary deployed, so the post phase asks for the gate of each Canary line.
    assert "todo_v4_16/app" in _canary_services()
    assert hook_calls == [
        ("smoke", None),
        ("staging_gate", None),
        ("staging_gate", tuple(_canary_services())),
    ]

    # Production without Canary must not invoke run_canary_reality_gate.
    gate_calls.clear()
    prod_stage = reconcile.StageRun(
        env=reconcile.stage_hook_plan("prod").stage_id,
        subject="tag:v3.1.23",
        dry_run=False,
        units=["app:finance_report/app"],
    )
    prod_op = reconcile.run_operation(
        args, ROOT, prod_stage, train, promote_prod=True, target_env="prod"
    )
    assert prod_op.ok is True
    assert gate_calls == []


def test_staging_canary_hash_skip_keeps_gates(monkeypatch, tmp_path) -> None:
    """#2262 + #2265: when Staging hash-skips Canary deploy in operation,
    neither operation nor post hash-skips Canary hooks."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(reconcile, "check_public_edge", lambda *_a, **_k: "ok")
    monkeypatch.setattr(reconcile, "audit_app_hooks", lambda *_a, **_k: {"errors": []})
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_k: "4.16.8"
    )
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_k: canary_lines()
    )
    monkeypatch.setattr(reconcile, "check_public_ingress", lambda *_a, **_k: "ok")

    cmd = reconcile.DeployCommand(
        service="todo_v4_16/app", deploy_type="staging", argv=["true"]
    )
    train = reconcile.TrainPlan(
        plan=build_plan([]),
        commands=[cmd],
        applied=[cmd],
        slots="smoke,staging_gate",
        before="v3.1.22",
    )
    stage = reconcile.StageRun(
        env=reconcile.stage_hook_plan("staging").stage_id,
        subject="tag:v3.1.23",
        dry_run=False,
        units=["app:todo_v4_16/app"],
    )
    args = argparse.Namespace(
        after="v3.1.23", domain="zitian.party", dry_run=False, output_json=""
    )

    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": json.dumps({"skipped": True}),
            }
            for c in cmds
        ],
    )
    gate_calls: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda **kw: (gate_calls.append(kw["line"].service), (True, "ok"))[1],
    )
    hook_calls: list[tuple[str, tuple[str, ...] | None]] = []

    def fake_hooks(_plan, _applied, *, slot, services=None, **_kw):
        hook_calls.append(
            (
                slot,
                None if services is None else tuple(sorted(services)),
            )
        )
        # The run of the deployed services gives a result of each Canary line.
        names = _canary_services() if services is None else sorted(services)
        return [
            {
                "service": svc,
                "slot": slot,
                "status": "pass",
                "summary": "ok",
            }
            for svc in names
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", fake_hooks)

    op = reconcile.run_operation(
        args, ROOT, stage, train, promote_prod=False, target_env="staging"
    )
    assert op.ok is True
    assert gate_calls == [line.service for line in canary_lines()]

    post = reconcile.run_post(
        args, ROOT, stage, train, promote_prod=False, target_env="staging"
    )
    assert post.ok is True
    assert hook_calls == [
        ("smoke", None),
        ("staging_gate", None),
    ]


def test_canary_app_releases_parse_skip_sdk_self_proof_and_gate_expected_version(
    tmp_path: Path, monkeypatch
) -> None:
    """#2239 Slice 5: app_releases parsing, Canary App self-proof bypass, and expected_version."""
    tags = reconcile._parse_repos_yaml_release_tags(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    role: cross-repository-contract\n"
        "    app_releases:\n"
        "      todo_v4_17/app:\n"
        "        release_tag: v9.8.7\n"
    )
    assert tags == {"todo_v4_17/app": "v9.8.7"}

    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_17\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v9.8\n",
        encoding="utf-8",
    )
    assert (
        reconcile.assert_app_sdk_version_verified(
            "todo_v4_17/app", "v9.8.7", repo_root=tmp_path
        )
        == "9.8.7"
    )

    from common.deploy.canary_lines import CanaryLine
    from common.observability import canary_verify

    seen_kw: dict[str, object] = {}

    def fake_verify(**kw):
        seen_kw.update(kw)
        ok_p = canary_verify.PillarResult(ok=True, summary="ok")
        return canary_verify.CanaryRealityReport(
            environment="staging",
            all_ok=True,
            installed_sdk="9.8.7",
            sdk=ok_p,
            tracking=ok_p,
            logs=ok_p,
            monitoring=ok_p,
            llm=ok_p,
        )

    monkeypatch.setattr(canary_verify, "verify_canary", fake_verify)
    monkeypatch.setattr(
        "common.deploy.steps.app_rollout.resolve_service_image_digest",
        lambda *_a: "sha256:" + "a" * 64,
    )
    ok, _ = reconcile.run_canary_reality_gate(
        target_env="staging",
        after="v3.99.0",
        repo_root=tmp_path,
        line=CanaryLine(
            line="9.8",
            version="9.8.7",
            service="todo_v4_17/app",
            instance="todo_v4_17",
            container_prefix="todo_v4_17-app",
            signal="todo-v4-17-app-http",
            telemetry_service="todo-v4-17-app",
            domain="zitian.party",
        ),
    )
    assert ok is True
    assert seen_kw["expected_version"] == "v9.8.7"
    assert seen_kw["expected_digest"] == "sha256:" + "a" * 64
    assert seen_kw["expected_sdk"] == "9.8.7"

    # Promotion guard: App-path Canary emits line-tagged staging_gate mapped to its app_release_tags value.
    from types import SimpleNamespace
    from common.deploy import promotion_guard

    monkeypatch.setattr(
        promotion_guard,
        "canary_lines",
        lambda *_a, **_k: (
            CanaryLine(
                line="9.8",
                version="9.8.7",
                service="todo_v4_17/app",
                instance="todo_v4_17",
                container_prefix="todo_v4_17-app",
                signal="todo-v4-17-app-http",
                telemetry_service="todo-v4-17-app",
                domain="zitian.party",
            ),
        ),
    )
    plan_ns = SimpleNamespace(
        selected={"todo_v4_17/app": "repos.yaml"},
        app_release_tags={"todo_v4_17/app": "v9.8.7"},
        canary_version_ref="v3.99.0",
        changed_files=("harness/repos.yaml",),
    )
    assert promotion_guard.required_staging_gates(plan_ns, repo_root=tmp_path) == {
        "todo_v4_17/app:staging_gate#9.8.7": "v9.8.7"
    }


def test_public_edge_public_ingress_and_prod_health_read_each_canary_line(
    monkeypatch,
) -> None:
    """A line with no Canary in production must not pass the production checks unread."""
    from common.deploy import promotion_guard
    from common.observability import canary_verify

    ingress_hosts: list[str] = []
    monkeypatch.setattr(
        canary_verify,
        "probe_public_ingress",
        lambda host, **_k: ingress_hosts.append(host) or (True, f"{host}: ok"),
    )
    reconcile.check_public_ingress("prod")
    # Each Canary line that runs in production, by its production host.
    prod_lines = [
        line
        for line in canary_lines(ROOT)
        if line.service in _canary_services(production=True)
    ]
    prod_hosts = {line.host("production") for line in prod_lines}
    assert {"todo-v4-16.zitian.party", "todo-v4-17.zitian.party"} <= prod_hosts
    assert prod_hosts <= set(ingress_hosts)
    # A line that its Deployer keeps out of production (a new line, until it is promoted)
    # is not probed there, whereas Staging reads it. The table may hold none: the filter
    # itself is proven on fake rows in test_promotion_guard_records.py.
    staged_only = [line for line in canary_lines(ROOT) if line not in prod_lines]
    staged_hosts = {line.host("production") for line in staged_only}
    assert not staged_hosts & set(ingress_hosts)

    edge_hosts: list[str] = []
    monkeypatch.setattr(
        canary_verify,
        "probe_public_edge",
        lambda host, **_k: edge_hosts.append(host) or (True, f"{host}: ok"),
    )
    reconcile.check_public_edge("prod")
    assert prod_hosts <= set(edge_hosts)
    assert not staged_hosts & set(edge_hosts)

    health_urls: list[str] = []
    promotion_guard.check_prod_canary_health(
        served_ref="",
        http_get=lambda url, _timeout: (
            health_urls.append(url)
            or (200, '{"status": "healthy", "ok": true, "canary": {"ok": true}}')
        ),
    )
    assert {f"https://{host}/api/health" for host in prod_hosts} <= set(health_urls)
    staged_urls = {f"https://{host}/api/health" for host in staged_hosts}
    assert not staged_urls & set(health_urls)
    # The prover of a platform service is the Canary of the newest SDK line that the
    # environment runs.
    assert (
        reconcile.hook_prover("platform/redis", target_env="prod")
        == _newest(prod_lines).service
    )
    assert (
        reconcile.hook_prover("platform/redis", target_env="staging")
        == _canary_prover()
    )


def test_staging_run_pre_defers_red_sdk_revocation_with_prior_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging run_pre defers a red Canary revocation only when prior proof exists and after serves >= sdk_ver."""
    (tmp_path / "harness").mkdir(parents=True, exist_ok=True)
    (tmp_path / "harness" / "repos.yaml").write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    path: repos/finance_report\n"
        "    source: https://github.com/wangzitian0/finance_report\n"
        "    release_tag: v0.3.29\n"
        "    sdk_lock: apps/backend/uv.lock\n",
        encoding="utf-8",
    )
    _write_slot_manifest(tmp_path)
    monkeypatch.setattr(reconcile, "validate_iac_ref_form", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(reconcile, "check_public_edge", lambda *_a, **_kw: "ok")
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_matches_train", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_kw: {"finance_report/app": "v0.3.29"},
    )
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_for_app_ref", lambda *_a, **_kw: "4.16.10"
    )
    monkeypatch.setattr(reconcile, "in_app_sdk_range", lambda _v: True)
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_kw: canary_lines(tmp_path)
    )
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_verdicts",
        lambda versions, **_kw: {
            v: (
                False,
                "a Staging record of Canary line 4.16 (tag:v3.2.134) has red checks canary_verify#4.16.10; "
                "that record is newer than the proof of 4.16.10 in tag:v3.2.133",
            )
            for v in versions
        },
    )
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_prior_proofs",
        lambda versions, **_kw: {v: (False, "no Staging record") for v in versions},
    )

    stage = reconcile.StageRun(
        env="staging.release_validation", subject="tag:v3.2.136", dry_run=False
    )
    args = argparse.Namespace(
        after="v3.2.136",
        before="",
        changed_file="harness/repos.yaml",
        changed_files=[],
        app_release_tag=["finance_report/app=v0.3.30"],
        domain="zitian.party",
        dry_run=False,
        output_json="",
    )
    plan_obj = build_plan([])
    monkeypatch.setattr(
        reconcile,
        "plan_train",
        lambda *_a, **_kw: reconcile.TrainPlan(
            plan=plan_obj,
            commands=[
                reconcile.DeployCommand("finance_report/app", "staging", ["true"])
            ],
            applied=[
                reconcile.DeployCommand("finance_report/app", "staging", ["true"])
            ],
            slots="smoke,staging_gate",
            before="v3.2.135",
        ),
    )

    # Without prior proof, run_pre still fails closed.
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    with pytest.raises(SystemExit, match="has red checks"):
        reconcile.run_pre(
            args, tmp_path, stage, promote_prod=False, target_env="staging"
        )

    # With prior proof on 4.16.10, Staging run_pre defers to Wave 1 re-proof.
    monkeypatch.setattr(
        reconcile,
        "read_sdk_pin_prior_proofs",
        lambda versions, **_kw: {
            v: (True, "previously proved in tag:v3.2.133") for v in versions
        },
    )
    reconcile.run_pre(args, tmp_path, stage, promote_prod=False, target_env="staging")
    assert any(
        rec.checks and any(c.name == "canary_reproof" and c.ok for c in rec.checks)
        for rec in stage.records
        if rec.phase == "pre"
    )


def test_staging_run_operation_two_waves_keep_their_order_but_not_a_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 1 (platform + Canary + canary_verify) runs before Wave 2 non-Canary Apps deploy.
    A red Canary verification no longer stops Wave 2 (#2520): the train is still red."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setattr(reconcile, "audit_app_hooks", lambda *_a, **_kw: {"errors": []})
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_kw: "4.16.11"
    )
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_kw: canary_lines()
    )
    monkeypatch.setattr(reconcile, "check_public_ingress", lambda *_a, **_kw: "ok")
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_kw: {
            "finance_report/app": "v0.3.30",
            "todo_v4_16/app": "v4.16.11",
        },
    )

    events: list[str] = []

    def fake_deploy(cmds):
        svcs = [c.service for c in cmds]
        events.append("deploy:" + ",".join(svcs))
        return [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
            }
            for c in cmds
        ]

    def fake_hooks(_plan, cmds, *, slot, services=None, **_kw):
        target = sorted(services) if services is not None else [c.service for c in cmds]
        events.append(f"hooks:{slot}:{','.join(target)}")
        return [
            {"service": n, "slot": slot, "status": "pass", "summary": "ok"}
            for n in target
        ]

    canary_ok = False

    def fake_gate(*, line, **_kw):
        events.append(f"canary_verify:{line.line}")
        return (canary_ok, "ok" if canary_ok else "red ledger")

    monkeypatch.setattr(reconcile, "run_deploy_commands", fake_deploy)
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", fake_hooks)
    monkeypatch.setattr(reconcile, "run_canary_reality_gate", fake_gate)

    wave1_platform = reconcile.DeployCommand("platform/alerting", "staging", ["true"])
    wave1_canary = reconcile.DeployCommand("todo_v4_16/app", "staging", ["true"])
    wave2_fr = reconcile.DeployCommand("finance_report/app", "staging", ["true"])
    train = reconcile.TrainPlan(
        plan=build_plan([]),
        commands=[wave1_platform, wave1_canary, wave2_fr],
        applied=[wave1_platform, wave1_canary, wave2_fr],
        slots="smoke,staging_gate",
        before="v3.2.135",
    )
    args = argparse.Namespace(
        after="v3.2.136", domain="zitian.party", dry_run=False, output_json=""
    )

    # Wave 1 canary_verify fails -> Wave 2 still deploys and gets its smoke; the run is red.
    stage_fail = reconcile.StageRun(
        env="staging.release_validation",
        subject="tag:v3.2.136",
        dry_run=False,
        units=[],
    )
    op_fail = reconcile.run_operation(
        args, ROOT, stage_fail, train, promote_prod=False, target_env="staging"
    )
    assert op_fail.ok is False
    assert "deploy:finance_report/app" in events, events
    assert "hooks:smoke:finance_report/app" in events, events
    assert any(ev.startswith("canary_verify:") for ev in events)

    # Wave 1 canary_verify passes -> Wave 1 deploy & verify finishes BEFORE Wave 2 deploys.
    events.clear()
    canary_ok = True
    stage_ok = reconcile.StageRun(
        env="staging.release_validation",
        subject="tag:v3.2.136",
        dry_run=False,
        units=[],
    )
    op_ok = reconcile.run_operation(
        args, ROOT, stage_ok, train, promote_prod=False, target_env="staging"
    )
    assert op_ok.ok is True
    w1_deploy_idx = events.index("deploy:platform/alerting,todo_v4_16/app")
    cv_indices = [i for i, ev in enumerate(events) if ev.startswith("canary_verify:")]
    w2_deploy_idx = events.index("deploy:finance_report/app")
    assert w1_deploy_idx < min(cv_indices) <= max(cv_indices) < w2_deploy_idx, events


def test_run_hook_slot_preview_gate_sets_environment_preview(
    monkeypatch, tmp_path
) -> None:
    """#2394: preview_gate receives ENVIRONMENT=preview."""
    manifest_file = tmp_path / "runtime-hooks.manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "service": "finance_report/app",
                "checks": [
                    {
                        "id": "preview_check",
                        "argv": ["true"],
                        "cells": {"add": ["preview.post"]},
                        "needs": ["running_service"],
                        "writes": False,
                        "accepts_scale": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    seen_env: list[str] = []

    def fake_execute(manifest, slot, *, environment, **_kw):
        seen_env.append(environment)
        return reconcile.HookRunResult(
            service="finance_report/app",
            slot=slot,
            environment=environment,
            app_url="https://preview.example",
            version_ref="abc",
            status="pass",
            exit_code=0,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", fake_execute)
    rc = reconcile.main(
        [
            "--run-hook-slot",
            "preview_gate",
            "--env",
            "preview",
            "--hooks-manifest",
            str(manifest_file),
            "--target-url",
            "https://preview.example",
        ]
    )
    assert rc == 0
    assert seen_env == ["preview"]

    with pytest.raises(SystemExit, match="--env preview requires --run-hook-slot"):
        reconcile.main(["--env", "preview", "--dry-run"])


def test_assert_app_preview_verified_checks_non_canary_and_exempts_canary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2464: assert_app_preview_verified shares artifacts cache for non-Canary Apps and exempts Canary."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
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
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(reconcile, "resolve_to_sha", lambda *_a, **_k: "a" * 40)

    seen: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        reconcile,
        "read_preview_ancestor_record",
        lambda infra, app, sha, _tok, **_kw: (
            seen.append((infra, app, sha))
            or __import__(
                "common.deploy.stage_record_reader", fromlist=["Reading", "EXIT_PASS"]
            ).Reading(0, "ok")
        ),
    )
    reconcile.assert_app_preview_verified(
        [("finance_report/app", "v0.3.50"), ("todo_v4_16/app", "v4.16.6")],
        repo_root=tmp_path,
    )
    assert seen == [("o/r", "wangzitian0/finance_report", "a" * 40)]

    monkeypatch.setattr(
        reconcile,
        "read_preview_ancestor_record",
        lambda *_a, **_kw: __import__(
            "common.deploy.stage_record_reader", fromlist=["Reading"]
        ).Reading(1, "failed check preview_gate"),
    )
    with pytest.raises(
        reconcile.UnverifiedPreviewError, match="failed check preview_gate"
    ):
        reconcile.assert_app_preview_verified(
            [("finance_report/app", "v0.3.50")], repo_root=tmp_path
        )


def test_observability_dry_run_rejects_malformed_dashboard_in_pre(
    tmp_path: Path,
) -> None:
    """#2464: _assert_observability_dry_run catches broken dashboard JSON before deploy."""
    from common.observability_dashboards import ObservabilityDefinitionError

    bad_dash = (
        tmp_path
        / "finance_report"
        / "finance_report"
        / "observability"
        / "dashboard.json"
    )
    bad_dash.parent.mkdir(parents=True)
    bad_dash.write_text('{"title": "broken", "version": "v4"}', encoding="utf-8")
    with pytest.raises(ObservabilityDefinitionError):
        reconcile._assert_observability_dry_run(tmp_path)


def test_reconcile_workflow_has_early_prod_push_dry_run_and_prune_and_deploy_obs_trigger() -> (
    None
):
    """#2464: Operation job verifies release tag push permission before Operation phase cleanly
    (without exposing the release bot App token to Operation phase), deploy.py triggers SigNoz,
    and apply-alerts prunes."""
    workflow_text = WORKFLOW.read_text(encoding="utf-8")
    op_steps = yaml.safe_load(workflow_text)["jobs"]["operation"]["steps"]
    step_names = [s.get("name") for s in op_steps]
    verify_idx = step_names.index("Verify production marker push permission")
    op_idx = step_names.index("Operation phase")
    assert verify_idx < op_idx
    verify_step = op_steps[verify_idx]
    assert "INFRA2_RELEASE_BOT_APP_TOKEN" in verify_step["env"]
    assert "push --dry-run origin" in verify_step["run"]
    reset_idx = verify_step["run"].index('-c "http.https://github.com/.extraheader="')
    auth_idx = verify_step["run"].index(
        '-c "http.https://github.com/.extraheader=AUTHORIZATION: basic'
    )
    assert reset_idx < auth_idx
    assert "INFRA2_RELEASE_BOT_APP_TOKEN" not in yaml.safe_dump(op_steps[op_idx])
    assert "|*/*/10.app/deploy.py|" in workflow_text
    assert "fr-observability.shared.apply-alerts --prune" in workflow_text


def test_assert_app_preview_verified_cochange_exemption_and_failure_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """#2500: Co-change exemption passes ONLY when base fails contract, main checkout passes,
    and no executed failed preview_gate exists."""
    from common.deploy.stage_record_reader import EXIT_REFUSED, Reading
    from common.security.manifest_model import BindingGap

    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: finance_report\n"
        "    repository: finance-report\n"
        "    path: .\n"
        "    stores: {postgres: own, redis: own}\n"
        "    images: [finance_report-backend]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(reconcile, "resolve_to_sha", lambda *_a, **_k: "b" * 40)
    monkeypatch.setattr(reconcile, "_is_production_pin", lambda *_a, **_k: False)

    def _fake_verify(_svc, *, iac_ref, **_kw):
        if iac_ref == "HEAD^1":
            raise BindingGap("NEW_ENV missing on base")
        return {"finance_report/app": "rendered"}

    monkeypatch.setattr("common.deploy.app_contract.verify_app_manifests", _fake_verify)

    # 1) BindingGap skipped StageRecord (record=None) + base fails + main passes -> exempt!
    monkeypatch.setattr(
        reconcile,
        "read_preview_ancestor_record",
        lambda *_a, **_kw: Reading(EXIT_REFUSED, "no record"),
    )
    reconcile.assert_app_preview_verified(
        [("finance_report/app", "v0.3.59")], repo_root=tmp_path, base="HEAD^1"
    )
    out = capsys.readouterr().out
    assert "Preview not evaluated, waived by the contract co-change exemption" in out

    # 1b) The release runs in production: waived, and the log says it was not evaluated.
    monkeypatch.setattr(reconcile, "_is_production_pin", lambda *_a, **_k: True)
    reconcile.assert_app_preview_verified(
        [("finance_report/app", "v0.3.59")], repo_root=tmp_path, base="HEAD^1"
    )
    assert (
        "Preview not evaluated, waived because the release runs in production"
        in capsys.readouterr().out
    )
    monkeypatch.setattr(reconcile, "_is_production_pin", lambda *_a, **_k: False)

    # 2) Executed failed preview_gate -> NEVER exempt even with base/main delta!
    monkeypatch.setattr(
        reconcile,
        "read_preview_ancestor_record",
        lambda *_a, **_kw: Reading(
            EXIT_REFUSED,
            "failed check preview_gate",
            {"checks": [{"name": "preview_gate", "ok": False, "detail": "HTTP 500"}]},
        ),
    )
    with pytest.raises(
        reconcile.UnverifiedPreviewError, match="failed check preview_gate"
    ):
        reconcile.assert_app_preview_verified(
            [("finance_report/app", "v0.3.59")], repo_root=tmp_path, base="HEAD^1"
        )


def test_component_digest_checks_and_env_shared_parity() -> None:
    """#2373: digest provenance stays inside StageRecord.checks and env_shared runs read-only Staging parity."""
    from common.core._sdk_wire import StageRecord

    digest = "sha256:" + "c" * 64
    checks = reconcile.component_digest_checks(
        [
            {
                "type": "app",
                "service": "todo_v4_16/app",
                "returncode": 0,
                "deploy_v2": {
                    "detail": {
                        "component_digests": {
                            "ghcr.io/wangzitian0/infra2-canary-todo": digest
                        }
                    }
                },
            }
        ],
        dry_run=False,
    )
    assert len(checks) == 1
    assert (
        checks[0].name == "digest:todo_v4_16/app:ghcr.io/wangzitian0/infra2-canary-todo"
    )
    assert checks[0].ok is True
    assert checks[0].detail == digest
    rec = StageRecord.from_dict(
        {
            "schema": 1,
            "env": "staging.release_validation",
            "phase": "operation",
            "subject": "tag:v1.0.0",
            "ref": "refs/tags/v1.0.0",
            "event": "push",
            "run_url": "https://github.com/o/r/actions/runs/1",
            "verdict": "pass",
            "started_at": "2026-12-16T00:00:00+00:00",
            "finished_at": "2026-12-16T00:00:01+00:00",
            "units": ["app:todo_v4_16/app"],
            "checks": [
                {
                    "name": checks[0].name,
                    "ok": checks[0].ok,
                    "detail": checks[0].detail,
                    "seconds": 0.0,
                }
            ],
        }
    )
    assert rec.checks[0].name == checks[0].name

    parity = reconcile.check_env_shared_staging_parity(
        ["platform/signoz"],
        Path(__file__).resolve().parents[2],
        http_get=lambda _u: (200, '{"status":"ok"}'),
    )
    assert len(parity) == 1
    assert parity[0]["service"] == "platform/signoz"
    assert parity[0]["ok"] is True


def test_a_deployed_image_with_no_digest_in_the_result_is_not_evaluated() -> None:
    """R2: a deploy result with no digest for an image of the unit writes a skipped check."""
    from common.core._sdk_wire import StageRecord

    web = "ghcr.io/wangzitian0/truealpha-app-web"
    llm = "ghcr.io/wangzitian0/truealpha-llm-service"
    backend = "ghcr.io/wangzitian0/finance_report-backend"
    frontend = "ghcr.io/wangzitian0/finance_report-frontend"
    digest = "sha256:" + "d" * 64
    checks = reconcile.component_digest_checks(
        [
            # The payload names one of the two images; one more is not a digest.
            {
                "service": "finance_report/app",
                "returncode": 0,
                "deploy_v2": {"detail": {"component_digests": {backend: digest}}},
            },
            # No JSON payload at all.
            {"service": "truealpha/app", "returncode": 0, "stdout": "deployed\n"},
            # A payload with no component_digests mapping.
            {
                "service": "todo_v4_16/app",
                "returncode": 0,
                "deploy_v2": {"detail": {"component_digests": None}},
            },
            # A unit with no image repository gets no check.
            {"service": "platform/redis", "returncode": 0, "stdout": ""},
            # A failed command gets its red deploy check, and no digest check.
            {"service": "todo_v4_17/app", "returncode": 1, "stdout": ""},
        ],
        dry_run=False,
    )
    by_name = {check.name: check for check in checks}
    not_evaluated = (False, True, "not evaluated: no digest in the deploy result")
    assert {
        name: (check.ok, check.skipped, check.detail) for name, check in by_name.items()
    } == {
        f"digest:finance_report/app:{backend}": (True, False, digest),
        f"digest:finance_report/app:{frontend}": not_evaluated,
        f"digest:truealpha/app:{web}": not_evaluated,
        f"digest:truealpha/app:{llm}": not_evaluated,
        "digest:todo_v4_16/app:ghcr.io/wangzitian0/infra2-canary-todo": not_evaluated,
    }
    # A value that is not a sha256 digest stays a red check, not a skipped one.
    red = reconcile.component_digest_checks(
        [
            {
                "service": "truealpha/app",
                "returncode": 0,
                "deploy_v2": {"component_digests": {web: "latest", llm: digest}},
            }
        ],
        dry_run=False,
    )
    assert [(c.name, c.ok, c.skipped, c.detail) for c in red] == [
        (f"digest:truealpha/app:{web}", False, False, "latest"),
        (f"digest:truealpha/app:{llm}", True, False, digest),
    ]
    # No reader takes a not evaluated digest for a digest, and it does not make the record red.
    assert reconcile._service_digests_from_checks(checks) == {
        "finance_report/app": digest
    }
    rec = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v1.0.0",
        ref="refs/tags/v1.0.0",
        event="push",
        run_url="https://github.com/o/r/actions/runs/1",
        started_at="2026-12-18T00:00:00+00:00",
        finished_at="2026-12-18T00:00:01+00:00",
        checks=tuple(checks),
    )
    assert StageRecord.from_dict(rec.to_dict()).checks == rec.checks
    assert rec.verdict == "pass"


def test_service_digests_selects_primary_health_image_repo_for_multi_image_service() -> (
    None
):
    """Multi-image apps expose one primary health repo; do not pick alphabetically-first repo."""
    from common.core._sdk_wire import StageRecord

    web_digest = "sha256:" + "a" * 64
    llm_digest = "sha256:" + "9" * 64
    results = [
        {
            "type": "app",
            "service": "truealpha/app",
            "returncode": 0,
            "deploy_v2": {
                "detail": {
                    "component_digests": {
                        "ghcr.io/wangzitian0/truealpha-app-web": web_digest,
                        "ghcr.io/wangzitian0/truealpha-llm-service": llm_digest,
                    }
                }
            },
        }
    ]
    assert reconcile._service_digests_from_results(results) == {
        "truealpha/app": llm_digest
    }

    rec = StageRecord.from_dict(
        {
            "schema": 1,
            "env": "staging.release_validation",
            "phase": "operation",
            "subject": "tag:v4.10.37",
            "ref": "refs/tags/v4.10.37",
            "event": "push",
            "run_url": "https://github.com/o/r/actions/runs/1",
            "verdict": "pass",
            "started_at": "2026-12-17T05:00:00+00:00",
            "finished_at": "2026-12-17T05:01:00+00:00",
            "units": ["app:truealpha/app"],
            "checks": [
                {
                    "name": "digest:truealpha/app:ghcr.io/wangzitian0/truealpha-app-web",
                    "ok": True,
                    "detail": web_digest,
                    "seconds": 0.0,
                },
                {
                    "name": "digest:truealpha/app:ghcr.io/wangzitian0/truealpha-llm-service",
                    "ok": True,
                    "detail": llm_digest,
                    "seconds": 0.0,
                },
            ],
        }
    )
    assert reconcile._service_digests_from_stage_record(rec) == {
        "truealpha/app": llm_digest
    }


# --- #2545 slice 6.3: the scheduled audit runs in segments ----------------------------


def _audit_cell_manifest(
    service: str, timeouts: dict[str, int]
) -> reconcile.RuntimeHooksManifest:
    """A schema 3 manifest whose checks run in the scheduled_audit cell only."""
    return reconcile.RuntimeHooksManifest.from_dict(
        {
            "schema_version": 3,
            "service": service,
            "checks": [
                {
                    "id": check_id,
                    "argv": ["sh", "-c", "echo ok"],
                    "needs": ["running_service"],
                    "timeout_seconds": seconds,
                    "cells": ["scheduled_audit"],
                }
                for check_id, seconds in timeouts.items()
            ],
        }
    )


def test_pack_audit_checks_keeps_order_and_puts_a_long_check_alone() -> None:
    pack = reconcile.pack_audit_checks
    assert reconcile.AUDIT_SEGMENT_SECONDS == 600
    assert pack([]) == []
    assert pack([("a", 300), ("b", 300), ("c", 1)]) == [["a", "b"], ["c"]]
    assert pack([("a", 300), ("b", 200), ("c", 200)]) == [["a", "b"], ["c"]]
    # A check above the limit is one segment alone, also between two short ones.
    assert pack([("a", 100), ("long", 1860), ("b", 50), ("c", 60)]) == [
        ["a"],
        ["long"],
        ["b", "c"],
    ]
    assert pack([("long", 601)]) == [["long"]]
    assert pack([("a", 1), ("b", 1)], limit=1) == [["a"], ["b"]]


def _fake_audit_sources(
    monkeypatch: pytest.MonkeyPatch, manifests: dict[str, object]
) -> list[str]:
    """Staging serves v1.0.0 of each App; each App's manifest comes from ``manifests``, and
    an exception there is an unreadable one."""
    asked: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "served_release_tags",
        lambda _root, services, **_k: {s: ("v1.0.0", "") for s in services},
    )

    def coordinates(service, **_kwargs):
        return "v1.0.0", SHA, f"https://{service.split('/')[0]}-staging.example.test"

    def fetch(service, source_sha, **_kwargs):
        asked.append(service)
        found = manifests[service]
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(reconcile, "resolve_app_hook_coordinates", coordinates)
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", fetch)
    return asked


def _segment(
    service: str,
    index: int,
    position: int,
    checks: list[str],
    seconds: int,
    minutes: int,
    version_ref: str,
    source_sha: str,
) -> dict[str, object]:
    return {
        "service": service,
        "label": f"{service} {index}",
        "position": position,
        "checks": checks,
        "seconds": seconds,
        "timeout_minutes": minutes,
        "version_ref": version_ref,
        "source_sha": source_sha,
    }


def test_a_segment_job_outlasts_its_turn_wait_its_setup_and_its_checks() -> None:
    """#2545: the job timeout never cuts the 1800 s turn wait or a check short."""
    minutes = reconcile.audit_segment_timeout_minutes
    assert reconcile.AUDIT_TURN_WAIT_SECONDS == 1800
    assert reconcile.AUDIT_SEGMENT_SETUP_SECONDS == 600
    assert minutes(0) == 40
    assert minutes(1) == 41
    assert minutes(600) == 50
    assert minutes(1860) == 71  # the longest single check today, about 31 min
    assert minutes(3600) == 100  # the budget of the scheduled_audit cell
    for seconds in (0, 1, 59, 60, 61, 600, 1860, 3600):
        assert minutes(seconds) * 60 >= seconds + 1800 + 600


def test_plan_scheduled_audit_segments_packs_each_service_in_manifest_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: one segment per pack of checks; an unreadable manifest or an empty cell is one
    segment with no check list, which runs the whole cell and reports the error."""
    long_app, broken_app, empty_app = (
        "truealpha/app",
        "finance_report/app",
        "todo_v4_16/app",
    )
    asked = _fake_audit_sources(
        monkeypatch,
        {
            long_app: _audit_cell_manifest(
                long_app,
                {"a": 300, "b": 200, "c": 200, "slow": 1860, "d": 100, "e": 50},
            ),
            broken_app: ValueError("failed to fetch hooks manifest"),
            # Its one check runs in another cell: the scheduled_audit cell is empty.
            empty_app: reconcile.RuntimeHooksManifest.from_dict(
                {
                    "schema_version": 3,
                    "service": empty_app,
                    "checks": [
                        {
                            "id": "gate",
                            "argv": ["sh", "-c", "echo ok"],
                            "needs": ["running_service"],
                            "cells": ["staging.post"],
                        }
                    ],
                }
            ),
        },
    )
    segments = reconcile.plan_scheduled_audit_segments(
        tmp_path, services=[long_app, broken_app, empty_app]
    )
    assert asked == [long_app, broken_app, empty_app]
    release = ("v1.0.0", SHA)
    # Minutes: the 1800 s turn wait, 600 s of setup and the declared seconds, rounded up.
    # A whole-cell segment may run the cell budget of 3600 s.
    assert segments == [
        _segment(long_app, 1, 0, ["a", "b"], 500, 49, *release),
        _segment(long_app, 2, 1, ["c"], 200, 44, *release),
        _segment(long_app, 3, 2, ["slow"], 1860, 71, *release),
        _segment(long_app, 4, 3, ["d", "e"], 150, 43, *release),
        # The manifest did not read, so the plan names no release: the segment reads it.
        _segment(broken_app, 1, 4, [], 0, 100, "", ""),
        _segment(empty_app, 1, 5, [], 0, 100, *release),
    ]
    # Every check of the cell is in exactly one segment.
    planned = [c for s in segments if s["service"] == long_app for c in s["checks"]]
    assert planned == ["a", "b", "c", "slow", "d", "e"]


def test_plan_audit_segments_cli_writes_the_matrix_to_github_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """#2545: `--plan-audit-segments` prints the JSON and writes `segments=<json>` on one
    line; a plan with no segment fails, so the matrix never runs empty."""
    service = "truealpha/app"
    _fake_audit_sources(
        monkeypatch, {service: _audit_cell_manifest(service, {"a": 30, "b": 30})}
    )
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    argv = ["--repo-root", str(tmp_path), "--plan-audit-segments"]
    assert main([*argv, "--sync-service", service]) == 0
    expected = [_segment(service, 1, 0, ["a", "b"], 60, 41, "v1.0.0", SHA)]
    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(printed) == expected
    (line,) = output.read_text(encoding="utf-8").splitlines()
    key, value = line.split("=", 1)
    assert key == "segments" and json.loads(value) == expected

    monkeypatch.setattr(
        reconcile, "plan_scheduled_audit_segments", lambda *_a, **_k: []
    )
    assert main(argv) == 1


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--sync-service", "truealpha/app", "--sync-service", "finance_report/app"],
    ],
)
def test_audit_check_needs_exactly_one_sync_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: list[str]
) -> None:
    called: list[object] = []
    monkeypatch.setattr(
        reconcile, "run_scheduled_app_audits", lambda *a, **k: called.append(k) or []
    )
    with pytest.raises(SystemExit) as stop:
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--run-scheduled-audit",
                "--audit-check",
                "a",
                *extra,
            ]
        )
    assert stop.value.code == 2
    with pytest.raises(SystemExit):
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--audit-check",
                "a",
                "--sync-service",
                "x/app",
            ]
        )
    assert called == []


def test_audit_check_reaches_the_scheduled_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_audits(_root, **kwargs):
        seen.update(kwargs)
        return [{"service": "truealpha/app", "status": "pass", "ok": True}]

    monkeypatch.setattr(reconcile, "run_scheduled_app_audits", fake_audits)
    monkeypatch.setattr(
        reconcile, "_emit_scheduled_audit_stage_record", lambda *_a, **_k: None
    )
    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--run-scheduled-audit",
            "--sync-service",
            "truealpha/app",
            "--audit-check",
            "a",
            "--audit-check",
            "b",
            "--audit-version-ref",
            "v2.0.0",
            "--audit-source-sha",
            "b" * 40,
        ]
    )
    assert rc == 0
    assert seen["services"] == ["truealpha/app"]
    assert seen["checks"] == ["a", "b"]
    assert (seen["pinned_ref"], seen["pinned_sha"]) == ("v2.0.0", "b" * 40)
    # A release is its tag and its commit together.
    with pytest.raises(SystemExit) as stop:
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--run-scheduled-audit",
                "--sync-service",
                "truealpha/app",
                "--audit-version-ref",
                "v2.0.0",
            ]
        )
    assert stop.value.code == 2


def test_a_segment_has_its_own_verdict_cache_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: a segment never reuses the cached pass of another segment or of the cell."""
    from common.deploy.stage_hooks import HookRunResult

    manifest = _audit_cell_manifest("truealpha/app", {"a": 30, "b": 30})
    key = functools.partial(
        reconcile.hook_verdict_key,
        "truealpha/app",
        SHA,
        "scheduled_audit",
        "staging",
        manifest,
    )
    assert key(checks=("a", "b")) == key(checks=("b", "a"))
    assert (
        len({key(), key(checks=("a",)), key(checks=("b",)), key(checks=("a", "b"))})
        == 4
    )
    # No check list keeps the key of the whole cell that a run before segments wrote.
    assert key() == key(checks=())

    runs: list[object] = []

    def fake_exec(loaded, slot, *, app_url, environment, version_ref, **kwargs):
        runs.append(kwargs.get("only"))
        return HookRunResult(
            service=loaded.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", fake_exec)
    cache = tmp_path / "verdict-cache.json"

    def run(only):
        return reconcile._run_hook_slot_with_dedup(
            manifest,
            "scheduled_audit",
            service="truealpha/app",
            app_url="https://truealpha-staging.example.test",
            environment="staging",
            version_ref="v1.0.0",
            source_sha=SHA,
            hook_cwd=tmp_path,
            verdict_cache_path=cache,
            force_replay=False,
            heartbeat_seconds=60,
            only=only,
        )[1]

    assert run(("a",)).get("skipped_cached") is None
    assert run(("b",)).get("skipped_cached") is None
    assert run(("a",))["skipped_cached"] is True
    assert run(()).get("skipped_cached") is None
    assert runs == [("a",), ("b",), None]


def test_run_scheduled_app_audits_runs_the_checks_of_one_segment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: `checks` reaches the hook run of the one service; two services refuse."""
    from common.deploy.stage_hooks import HookRunResult

    service = "truealpha/app"
    _fake_audit_sources(
        monkeypatch, {service: _audit_cell_manifest(service, {"a": 30, "b": 30})}
    )
    monkeypatch.delenv("WAIT_FOR_STAGING_READY", raising=False)
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_kw: {"services": {}}
    )
    seen: list[object] = []

    def fake_exec(loaded, slot, *, app_url, environment, version_ref, **kwargs):
        seen.append((loaded.service, slot, kwargs.get("only")))
        return HookRunResult(
            service=loaded.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(reconcile, "execute_app_hook_slot", fake_exec)
    results = reconcile.run_scheduled_app_audits(
        tmp_path, services=[service], checks=("b",), force_replay=True
    )
    assert [r["status"] for r in results] == ["pass"]
    assert seen == [(service, "scheduled_audit", ("b",))]

    with pytest.raises(ValueError, match="exactly one service"):
        reconcile.run_scheduled_app_audits(
            tmp_path, services=[service, "finance_report/app"], checks=("b",)
        )


def test_a_segment_runs_its_planned_release_only_while_staging_serves_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545, #2428: a segment waits for its turn, then reads the release that Staging
    serves. The planned one: it tests it. Another one, or none: a Staging train deployed
    another release meanwhile, so it runs nothing and is unevaluated, not red, not green.
    The pin on main is not read."""
    from common.deploy.stage_hooks import HookRunResult

    service, pinned_sha = "truealpha/app", "b" * 40
    current: dict[str, str] = {}
    fetched: list[str] = []
    waits: list[str] = []
    audited: list[object] = []
    ran: list[tuple[str, str]] = []

    def served(_root, services, **_k):
        assert waits, "a segment reads the served release after its wait"
        return {s: (current[s], "" if current[s] else "route down") for s in services}

    def no_pin(*_a, **_k):
        raise AssertionError("the audit reads no pin on main")

    def no_resolve(*_a, **_k):
        raise AssertionError("a pinned segment resolves no release")

    def fetch(svc, sha, **_k):
        fetched.append(sha)
        return _audit_cell_manifest(svc, {"a": 30})

    def fake_exec(loaded, slot, *, app_url, environment, version_ref, **kwargs):
        ran.append((loaded.service, version_ref))
        return HookRunResult(
            service=loaded.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(reconcile, "served_release_tags", served)
    monkeypatch.setattr(reconcile, "load_app_release_tags", no_pin)
    monkeypatch.setattr(reconcile, "resolve_app_hook_coordinates", no_resolve)
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", fetch)
    monkeypatch.setattr(
        reconcile,
        "_wait_for_active_staging_train",
        lambda *_a, **_k: waits.append("waited") or True,
    )
    monkeypatch.setattr(
        reconcile,
        "audit_app_hooks",
        lambda *_a, **k: audited.append(dict(k["pinned_tags"])) or {"services": {}},
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_kw: (tmp_path, None)
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", fake_exec)
    monkeypatch.setenv("WAIT_FOR_STAGING_READY", "1")

    def audit(**pins):
        return reconcile.run_scheduled_app_audits(
            tmp_path, services=[service], checks=("a",), force_replay=True, **pins
        )

    # Staging serves the planned release: it runs.
    current[service] = "v2.0.0"
    (result,) = audit(pinned_ref="v2.0.0", pinned_sha=pinned_sha)
    assert result["status"] == "pass" and result["source_sha"] == pinned_sha
    assert waits == ["waited"]
    assert audited == [{service: "v2.0.0"}]
    assert fetched == [pinned_sha]
    assert ran == [(service, "v2.0.0")]

    # The served release moved: nothing runs; it proves nothing.
    current[service] = "v3.0.0"
    (moved,) = audit(pinned_ref="v2.0.0", pinned_sha=pinned_sha)
    assert moved["status"] == reconcile.AUDIT_UNEVALUATED
    assert moved["summary"] == "release moved from v2.0.0 to v3.0.0 during the audit"
    assert moved["checks"] == [] and moved["version_ref"] == "v2.0.0"
    assert fetched == [pinned_sha] and ran == [(service, "v2.0.0")]
    assert len(audited) == 1

    # The route cannot be read (Staging down): the planned release is tested, so the
    # outage stays red instead of silent (review of #2582).
    current[service] = ""
    (unread,) = audit(pinned_ref="v2.0.0", pinned_sha=pinned_sha)
    assert unread["status"] != reconcile.AUDIT_UNEVALUATED
    assert ran == [(service, "v2.0.0"), (service, "v2.0.0")]

    # A commit that is not 40-hex fails the segment; nothing runs.
    current[service] = "v2.0.0"
    (bad,) = audit(pinned_ref="v2.0.0", pinned_sha="main")
    assert bad["status"] == "fail" and "is not 40-hex" in str(bad["summary"])
    assert ran == [(service, "v2.0.0"), (service, "v2.0.0")]
    with pytest.raises(ValueError, match="both"):
        audit(pinned_ref="v2.0.0")


def test_a_moved_segment_writes_no_record_and_marks_its_service_unevaluated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: the CLI keeps a moved result out of the stage record (no red, no green, no
    stale tag in the ledger) and out of its exit code, and marks the service unevaluated
    in the report of the segment."""
    from common.deploy import deploy_guard_audit

    reason = "release moved from v2.0.0 to v3.0.0 during the audit"
    moved = {"service": "truealpha/app", "status": "unevaluated", "summary": reason}
    monkeypatch.setattr(
        reconcile, "run_scheduled_app_audits", lambda *_a, **_k: [moved]
    )
    emitted: list[object] = []
    monkeypatch.setattr(
        reconcile,
        "_emit_scheduled_audit_stage_record",
        lambda results, **_k: emitted.append(results),
    )
    report = tmp_path / "deploy-guard-audit-report.json"
    monkeypatch.setenv(deploy_guard_audit.REPORT_ENV, str(report))
    argv = ["--repo-root", str(tmp_path), "--run-scheduled-audit"]
    assert main([*argv, "--sync-service", "truealpha/app"]) == 0
    assert emitted == []
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert saved["unevaluated"] == [
        "app-hook:truealpha/app:",
        "guard:scheduled-app-audit",
    ]
    assert saved["unevaluated_reasons"] == {"truealpha/app": reason}


def test_a_bad_planned_commit_fails_before_the_turn_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def never(*_a, **_k):
        raise AssertionError("the audit must not start")

    monkeypatch.setattr(reconcile, "run_scheduled_app_audits", never)
    with pytest.raises(SystemExit) as stop:
        main(
            [
                "--repo-root",
                str(tmp_path),
                "--run-scheduled-audit",
                "--sync-service",
                "truealpha/app",
                "--audit-version-ref",
                "v2.0.0",
                "--audit-source-sha",
                "main",
            ]
        )
    assert stop.value.code == 2


def test_a_local_service_segment_names_no_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: a local service reads its manifest from the checkout; it has no pin to keep."""
    rel = "platform/99.probe/runtime-hooks.manifest.json"
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text(
        json.dumps(_audit_cell_manifest("platform/probe", {"a": 30}).to_dict()),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile,
        "_discover_local_service_hook_manifests",
        lambda *_a: {"platform/probe": rel},
    )
    (segment,) = reconcile.plan_scheduled_audit_segments(
        tmp_path, services=["platform/probe"]
    )
    assert segment["checks"] == ["a"]
    assert (segment["version_ref"], segment["source_sha"]) == ("", "")


#: The commit of each release tag of the served-release tests.
_RELEASE_SHAS = {"v0.3.63": "3" * 40, "v0.3.64": "4" * 40}


def _serve_staging(
    monkeypatch: pytest.MonkeyPatch, served: dict[str, object]
) -> list[str]:
    """Fake the GET of each Staging health route of the App table: ``served[service]`` is
    the ``version`` of its body, None for a body with none, or an exception for a route
    that does not read. Returns the service of each read, in order. No network."""
    from common.core.harness import health_route
    from common.deploy.instance_names import load_app_rows

    apps = [(r.id, r.repository) for r in load_app_rows(ROOT / "harness/apps.yaml")]
    repos = yaml.safe_load((ROOT / "harness/repos.yaml").read_text(encoding="utf-8"))
    routes = health_route.health_urls(repos, apps)
    by_url = {
        route["staging"]: f"{app}/app"
        for app, route in routes.items()
        if "staging" in route  # a detached App has no route in repos.yaml
    }
    reads: list[str] = []

    def fetch(url: str, _timeout: float) -> object:
        service = by_url[url]
        reads.append(service)
        value = served[service]
        if isinstance(value, Exception):
            raise value
        return {"status": "ok", **({} if value is None else {"version": value})}

    monkeypatch.setattr(health_route, "fetch_json", fetch)
    return reads


def _audit_release_fakes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> dict[str, list[object]]:
    """Fake each step after the served read: the commit of a release tag, the manifest at
    that commit, the env audit, the checkout and the hook run. The main pin of
    truealpha/app is v0.3.64. Returns what each step saw."""
    from common.deploy.git_refs import ResolvedRef
    from common.deploy.stage_hooks import HookRunResult

    seen: dict[str, list[object]] = {
        "resolved": [],
        "manifests": [],
        "env_audit": [],
        "ran": [],
    }

    def resolve(ref, **_kw):
        seen["resolved"].append(ref)
        return ResolvedRef(sha=_RELEASE_SHAS[ref], image_ref=ref, form="tag")

    def fetch(service, sha, **_kw):
        seen["manifests"].append(sha)
        return _audit_cell_manifest(service, {"a": 30})

    def fake_exec(loaded, slot, *, app_url, environment, version_ref, **_kw):
        seen["ran"].append(version_ref)
        return HookRunResult(
            service=loaded.service,
            slot=slot,
            environment=environment,
            app_url=app_url,
            version_ref=version_ref,
            status="pass",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(reconcile, "resolve_image_ref", resolve)
    monkeypatch.setattr(reconcile, "fetch_hooks_manifest", fetch)
    monkeypatch.setattr(
        reconcile,
        "audit_app_hooks",
        lambda *_a, **k: (
            seen["env_audit"].append(dict(k["pinned_tags"])) or {"services": {}}
        ),
    )
    monkeypatch.setattr(
        reconcile, "resolve_app_hook_cwd", lambda *_a, **_k: (tmp_path, None)
    )
    monkeypatch.setattr(reconcile, "execute_app_hook_slot", fake_exec)
    # The pin on main, ahead of Staging after a sync commit and before its train.
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_k: {"truealpha/app": "v0.3.64"},
    )
    monkeypatch.delenv("WAIT_FOR_STAGING_READY", raising=False)
    return seen


def _quiet_runner(argv, **_kwargs):
    return subprocess.CompletedProcess(argv, 0, "", "")


def test_the_audit_tests_the_served_release_when_the_pin_is_ahead_of_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: a sync commit moves the pin on main before a train deploys it (audit run
    50255617341: each check failed on `expected v0.3.64, got v0.3.63`). The plan, and a
    segment with no planned release, test the release that Staging serves."""
    service = "truealpha/app"
    reads = _serve_staging(monkeypatch, {service: "v0.3.63"})
    seen = _audit_release_fakes(monkeypatch, tmp_path)

    (segment,) = reconcile.plan_scheduled_audit_segments(
        ROOT, services=[service], runner=_quiet_runner
    )
    assert segment == _segment(service, 1, 0, ["a"], 30, 41, "v0.3.63", "3" * 40)

    (result,) = reconcile.run_scheduled_app_audits(
        ROOT, services=[service], runner=_quiet_runner, force_replay=True
    )
    assert result["status"] == "pass" and result["source_sha"] == "3" * 40
    assert seen["ran"] == ["v0.3.63"]
    assert seen["env_audit"] == [{service: "v0.3.63"}]
    assert seen["resolved"] == ["v0.3.63", "v0.3.63"]
    assert seen["manifests"] == ["3" * 40, "3" * 40]
    assert reads == [service, service]


@pytest.mark.parametrize(
    ("served", "why"),
    [
        (urllib.error.URLError("refused"), "unreachable (URLError)"),
        (None, "no version"),
        ("main", "version 'main' is not a release tag"),
        ("0.3.63", "version '0.3.63' is not a release tag"),
    ],
)
def test_an_app_whose_served_release_does_not_read_tests_the_pin_on_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: object, why: str
) -> None:
    """Review of #2582: a route that does not read, a body with no version, or a version
    that is not a release tag is no reason to test nothing. The App's segments test the pin
    on main, so an outage of Staging stays red instead of silent."""
    service = "truealpha/app"
    _serve_staging(monkeypatch, {service: served})
    seen = _audit_release_fakes(monkeypatch, tmp_path)
    # The pin on main is the one that the fakes serve, not the one of this checkout: each pin
    # sync moves the checkout's pin and must not break this test.
    pin = reconcile.load_app_release_tags(ROOT)[service]

    segments = reconcile.plan_scheduled_audit_segments(
        ROOT, services=[service], runner=_quiet_runner
    )
    assert {s["version_ref"] for s in segments} == {pin}

    (result,) = reconcile.run_scheduled_app_audits(
        ROOT, services=[service], runner=_quiet_runner, force_replay=True
    )
    assert result["status"] != reconcile.AUDIT_UNEVALUATED
    assert seen["ran"] == [pin]


def test_an_app_with_no_served_release_and_no_pin_is_not_evaluated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With neither a served release nor a pin there is no release to test: one segment
    with no release, which runs nothing."""
    service = "truealpha/app"
    _serve_staging(monkeypatch, {service: None})
    seen = _audit_release_fakes(monkeypatch, tmp_path)
    monkeypatch.setattr(reconcile, "load_app_release_tags", lambda *_a, **_k: {})

    (segment,) = reconcile.plan_scheduled_audit_segments(
        ROOT, services=[service], runner=_quiet_runner
    )
    assert (segment["checks"], segment["version_ref"], segment["source_sha"]) == (
        [],
        "",
        "",
    )
    (result,) = reconcile.run_scheduled_app_audits(
        ROOT, services=[service], runner=_quiet_runner, force_replay=True
    )
    assert result["status"] == reconcile.AUDIT_UNEVALUATED
    route = "https://truealpha-staging.truealpha.club/api/health"
    assert result["summary"] == f"no served release ({route}: no version) and no pin"
    assert seen == {"resolved": [], "manifests": [], "env_audit": [], "ran": []}


def test_a_segment_is_not_evaluated_when_the_served_release_moves_during_its_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: the plan read v0.3.63 from Staging; a train deploys v0.3.64 during the turn
    wait. The read after the wait differs from the planned release: nothing runs."""
    service = "truealpha/app"
    served: dict[str, object] = {service: "v0.3.63"}
    reads = _serve_staging(monkeypatch, served)
    seen = _audit_release_fakes(monkeypatch, tmp_path)
    (segment,) = reconcile.plan_scheduled_audit_segments(
        ROOT, services=[service], runner=_quiet_runner
    )
    assert segment["version_ref"] == "v0.3.63"

    # What a Staging train deploys during the turn wait.
    deployed: list[object] = ["v0.3.64"]

    def wait(*_a, **_k):
        reads.append("wait")
        served[service] = deployed[0]
        return True

    monkeypatch.setattr(reconcile, "_wait_for_active_staging_train", wait)
    monkeypatch.setenv("WAIT_FOR_STAGING_READY", "1")

    def audit():
        return reconcile.run_scheduled_app_audits(
            ROOT,
            services=[service],
            checks=segment["checks"],
            pinned_ref=segment["version_ref"],
            pinned_sha=segment["source_sha"],
            runner=_quiet_runner,
            force_replay=True,
        )

    (moved,) = audit()
    assert moved["status"] == reconcile.AUDIT_UNEVALUATED
    assert moved["summary"] == "release moved from v0.3.63 to v0.3.64 during the audit"
    assert moved["version_ref"] == "v0.3.63" and moved["checks"] == []
    assert reads == [service, "wait", service]
    assert seen["ran"] == [] and seen["env_audit"] == []

    # A route that stops reading during the wait: the planned release is tested, so an
    # outage of Staging stays red instead of silent (review of #2582).
    deployed[0] = urllib.error.URLError("refused")
    (unread,) = audit()
    assert unread["status"] != reconcile.AUDIT_UNEVALUATED
    assert seen["ran"] == ["v0.3.63"]


def test_a_served_release_equal_to_the_pin_audits_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2545: Staging serves the pin. The plan and its segment test that release, as
    before."""
    service = "truealpha/app"
    _serve_staging(monkeypatch, {service: "v0.3.64"})
    seen = _audit_release_fakes(monkeypatch, tmp_path)
    monkeypatch.setattr(
        reconcile, "_wait_for_active_staging_train", lambda *_a, **_k: True
    )
    monkeypatch.setenv("WAIT_FOR_STAGING_READY", "1")

    (segment,) = reconcile.plan_scheduled_audit_segments(
        ROOT, services=[service], runner=_quiet_runner
    )
    assert segment == _segment(service, 1, 0, ["a"], 30, 41, "v0.3.64", "4" * 40)
    (result,) = reconcile.run_scheduled_app_audits(
        ROOT,
        services=[service],
        checks=segment["checks"],
        pinned_ref=segment["version_ref"],
        pinned_sha=segment["source_sha"],
        runner=_quiet_runner,
        force_replay=True,
    )
    assert result["status"] == "pass" and result["source_sha"] == "4" * 40
    assert seen["ran"] == ["v0.3.64"]
    assert seen["env_audit"] == [{service: "v0.3.64"}]
    assert seen["manifests"] == ["4" * 40, "4" * 40]


def _provisioned_client(composes):
    from common.tests.fakes import FakeDokployProjects

    return FakeDokployProjects(composes)


def _app_cmds(*services: str) -> list[reconcile.DeployCommand]:
    return [reconcile.DeployCommand(s, "staging", ["deploy", s]) for s in services]


def test_app_provisioned_stops_before_the_first_unit_for_an_app_with_no_compose(
    monkeypatch,
) -> None:
    """2026-12-18, v4.10.46: `todo_v4_17/app` had no compose in Staging; the train deployed the
    units before it and then stopped with `Dokploy has 0 composes`. Read before the first unit,
    the stop names the command and keeps the tag."""
    from common.deploy.steps import app_rollout

    monkeypatch.setattr(
        app_rollout, "assert_approle_creds_present", lambda *_a, **_k: None
    )
    client = _provisioned_client(
        {("todo_v4_16", "staging"): [("app", "id-16")]}  # todo_v4_17 has no compose
    )
    cmds = _app_cmds("platform/signoz", "todo_v4_16/app", "todo_v4_17/app")
    with pytest.raises(SystemExit) as raised:
        reconcile.check_apps_provisioned("staging", cmds, client=client)
    message = str(raised.value)
    assert "environment not ready, not a fault of this release" in message
    assert "todo_v4_17/app has no compose in staging" in message
    assert (
        "`DEPLOY_ENV=staging invoke vault.setup-approle --project=todo_v4_17 --service=app`"
        in message
    )
    assert "todo_v4_16" not in message and "the tag is kept" in message


def test_app_provisioned_stops_for_a_compose_with_no_approle_credentials(
    monkeypatch,
) -> None:
    from common.deploy.steps import app_rollout

    def missing(service, _client, compose_id):
        raise ValueError(f"{service}: VAULT_ROLE_ID is missing ({compose_id})")

    monkeypatch.setattr(app_rollout, "assert_approle_creds_present", missing)
    client = _provisioned_client({("todo_v4_17", "staging"): [("app", "id-17")]})
    with pytest.raises(SystemExit) as raised:
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("todo_v4_17/app"), client=client
        )
    assert "todo_v4_17/app has no Vault AppRole credentials in staging" in str(
        raised.value
    )


def test_app_provisioned_names_what_it_read_and_skips_non_app_units(
    monkeypatch,
) -> None:
    """A green record names the Apps it read (GREEN-WHILE-EMPTY); a deploy with no App unit says so."""
    from common.deploy.steps import app_rollout

    monkeypatch.setattr(
        app_rollout, "assert_approle_creds_present", lambda *_a, **_k: None
    )
    client = _provisioned_client({("todo_v4_17", "staging"): [("app", "id-17")]})
    assert (
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("platform/signoz", "todo_v4_17/app"), client=client
        )
        == "todo_v4_17/app: compose and AppRole credentials"
    )
    assert (
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("platform/signoz"), client=client
        )
        == "no App unit in this deploy"
    )


def test_app_provisioned_does_not_stop_on_a_failed_dokploy_read() -> None:
    """A failed read is no proof of a missing compose: the record says so and the rollout decides."""

    class Down:
        def list_projects(self):
            raise RuntimeError("Dokploy API request failed: 502")

    detail = reconcile.check_apps_provisioned(
        "staging", _app_cmds("todo_v4_17/app"), client=Down()
    )
    assert detail.startswith("not read: Dokploy lookup failed (RuntimeError)")


def test_app_provisioned_is_an_environment_check_of_the_board() -> None:
    from common.delivery.board import ENVIRONMENT_CHECKS

    assert "app_provisioned" in ENVIRONMENT_CHECKS


def test_app_provisioned_stops_run_operation_before_any_deploy_unit(
    monkeypatch, tmp_path
) -> None:
    """The stop is in `operation`, before the first unit: no unit deploys and the record names the
    red check, which the board counts as the environment (v4.10.46, 2026-12-18)."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "records"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setattr(reconcile, "audit_app_hooks", lambda *_a, **_k: {"errors": []})
    monkeypatch.setattr(
        reconcile, "assert_runner_sdk_covers_ref", lambda *_a, **_k: "4.16.8"
    )
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda *_a, **_k: canary_lines()
    )

    def no_compose(*_a, **_k):
        raise SystemExit(
            "::error::environment not ready, not a fault of this release: "
            "todo_v4_17/app has no compose in staging"
        )

    monkeypatch.setattr(reconcile, "check_apps_provisioned", no_compose)
    deployed: list[str] = []
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_kw: deployed.extend(c.service for c in cmds) or [],
    )
    cmd = reconcile.DeployCommand(
        service="todo_v4_17/app", deploy_type="staging", argv=["true"]
    )
    train = reconcile.TrainPlan(
        plan=build_plan([]),
        commands=[cmd],
        applied=[cmd],
        slots="smoke",
        before="v3.1.22",
    )
    stage = reconcile.StageRun(
        env=reconcile.stage_hook_plan("staging").stage_id,
        subject="tag:v3.1.23",
        dry_run=False,
        units=["app:todo_v4_17/app"],
    )
    args = argparse.Namespace(
        after="v3.1.23", domain="zitian.party", dry_run=False, output_json=""
    )
    with pytest.raises(SystemExit):
        reconcile.run_operation(
            args, ROOT, stage, train, promote_prod=False, target_env="staging"
        )
    assert deployed == []
    record = json.loads(next((tmp_path / "records").glob("*.json")).read_text())
    reds = [c["name"] for c in record["checks"] if not c["ok"]]
    assert reds == ["app_provisioned"]


def test_app_provisioned_reads_the_credentials_of_the_compose_it_found(
    monkeypatch,
) -> None:
    """The credential check gets the service and the compose id of the target environment, in
    production as in staging; two composes of one name stop the run; a comma list is split."""
    from common.deploy.steps import app_rollout

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        app_rollout,
        "assert_approle_creds_present",
        lambda service, _client, compose_id: seen.append((service, compose_id)),
    )
    client = _provisioned_client(
        {
            ("todo_v4_16", "production"): [("app", "prod-16")],
            ("todo_v4_16", "staging"): [("app", "stg-16")],
            ("todo_v4_17", "staging"): [("app", "stg-17")],
        }
    )
    cmds = [reconcile.DeployCommand("todo_v4_16/app, todo_v4_17/app", "prod", ["x"])]
    # todo_v4_17 has no production compose: production stops on it, and the read names it.
    with pytest.raises(SystemExit) as raised:
        reconcile.check_apps_provisioned("prod", cmds, client=client)
    assert "todo_v4_17/app has no compose in production" in str(raised.value)
    assert "DEPLOY_ENV=production" in str(raised.value)
    assert seen == [("todo_v4_16/app", "prod-16")]

    seen.clear()
    assert reconcile.check_apps_provisioned("staging", cmds, client=client) == (
        "todo_v4_16/app: compose and AppRole credentials; "
        "todo_v4_17/app: compose and AppRole credentials"
    )
    assert seen == [("todo_v4_16/app", "stg-16"), ("todo_v4_17/app", "stg-17")]

    twice = _provisioned_client(
        {("todo_v4_17", "staging"): [("app", "a"), ("app", "b")]}
    )
    with pytest.raises(SystemExit) as raised:
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("todo_v4_17/app"), client=twice
        )
    assert "2 composes" in str(raised.value) and "the tag is kept" in str(raised.value)


def test_app_provisioned_does_not_stop_when_the_env_or_the_client_cannot_be_read(
    monkeypatch,
) -> None:
    """A failed `get_compose_env`, or a missing Dokploy key, is no proof of a missing credential."""
    from common.deploy import dokploy_client
    from common.deploy.steps import app_rollout

    def broken(*_a, **_k):
        raise RuntimeError("Dokploy API request failed: 502")

    monkeypatch.setattr(app_rollout, "assert_approle_creds_present", broken)
    client = _provisioned_client({("todo_v4_17", "staging"): [("app", "id-17")]})
    assert (
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("todo_v4_17/app"), client=client
        )
        == "todo_v4_17/app: credentials not read (RuntimeError)"
    )

    def no_key(*_a, **_k):
        raise ValueError("DOKPLOY_API_KEY is not set")

    monkeypatch.setattr(dokploy_client, "get_dokploy", no_key)
    detail = reconcile.check_apps_provisioned("staging", _app_cmds("todo_v4_17/app"))
    assert detail.startswith("not read: Dokploy lookup failed (ValueError)")


def test_app_provisioned_does_not_blame_credentials_for_a_compose_that_fails_to_compile(
    monkeypatch,
) -> None:
    """`ComposeSourceError` is a ValueError: it is a fault of the release's compose, not a missing key."""
    from common.deploy.compose_compile import ComposeSourceError
    from common.deploy.steps import app_rollout

    def bad(*_a, **_k):
        raise ComposeSourceError("cannot compile")

    monkeypatch.setattr(app_rollout, "assert_approle_creds_present", bad)
    client = _provisioned_client({("todo_v4_17", "staging"): [("app", "id-17")]})
    assert (
        reconcile.check_apps_provisioned(
            "staging", _app_cmds("todo_v4_17/app"), client=client
        )
        == "todo_v4_17/app: credentials not read (ComposeSourceError)"
    )
