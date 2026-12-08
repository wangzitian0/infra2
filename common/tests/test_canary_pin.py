"""The Canary Todo image pin and the app SDK range (common/deploy/canary_pin.py, infra2-sdk#247)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from common.deploy import canary_pin
from common.deploy.canary_pin import (
    load_canary_slots,
    CANARY_IMAGE_REPOSITORY,
    CanaryPinError,
    canary_image_from_compose_text,
    in_app_sdk_range,
)
from common.deploy import reconcile_iac_inputs as reconcile
from common.deploy.canary_lines import canary_lines

REPO_ROOT = Path(__file__).resolve().parents[2]
DIGEST = "sha256:" + "a" * 64


def _compose(todo: str) -> str:
    return f"services:\n  todo:\n{todo}"


def _write_two_slot_todo_dir(tmp_path: Path) -> Path:
    """Create an isolated 2-slot platform/30.todo fixture for multi-slot sync/retire tests."""
    import shutil

    from common.deploy.canary_pin import load_canary_slots, sync_canary_pin_files

    todo_dir = tmp_path / "platform/30.todo"
    todo_dir.mkdir(parents=True)
    for fname in ("slots.yaml", "compose.yaml", "preview.compose.yaml", "deploy.py"):
        shutil.copy2(REPO_ROOT / "platform/30.todo" / fname, todo_dir / fname)
    slots_file = todo_dir / "slots.yaml"
    slots_file.write_text(
        slots_file.read_text(encoding="utf-8").replace(
            "primary: false", "primary: true", 1
        ),
        encoding="utf-8",
    )
    sync_canary_pin_files(tmp_path, "4.15.0", "sha256:" + "e" * 64)
    assert [s.slot for s in load_canary_slots(tmp_path)] == ["v4-14", "v4-15"]
    return todo_dir


def test_the_checkout_pins_one_published_canary_image() -> None:
    ref, version, digest = canary_image_from_compose_text(
        (REPO_ROOT / "platform/30.todo/compose.yaml").read_text(encoding="utf-8")
    )
    assert ref == f"{CANARY_IMAGE_REPOSITORY}:v{version}@{digest}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert in_app_sdk_range(version)
    platform_line = next(
        line for line in canary_lines() if line.service == "platform/todo"
    )
    assert platform_line.version == version


def test_the_preview_compose_runs_the_same_canary_image() -> None:
    staging = canary_image_from_compose_text(
        (REPO_ROOT / "platform/30.todo/compose.yaml").read_text(encoding="utf-8")
    )
    preview = canary_image_from_compose_text(
        (REPO_ROOT / "platform/30.todo/preview.compose.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert preview == staging


def test_the_app_source_is_not_in_infra2() -> None:
    """The app lives in infra2-sdk canary/todo. A copy here would drift from the image."""
    for name in ("app.py", "ui.py", "Dockerfile"):
        assert not (REPO_ROOT / "platform/30.todo" / name).exists(), name


@pytest.mark.parametrize(
    ("todo", "reason"),
    [
        (
            f"    build: .\n    image: {CANARY_IMAGE_REPOSITORY}:v3.35.0@{DIGEST}\n",
            "must not build",
        ),
        (f"    image: {CANARY_IMAGE_REPOSITORY}:v3.35.0\n", "is not"),
        (f"    image: {CANARY_IMAGE_REPOSITORY}@{DIGEST}\n", "is not"),
        (f"    image: ghcr.io/someone/else:v3.35.0@{DIGEST}\n", "is not"),
        (f"    image: {CANARY_IMAGE_REPOSITORY}:latest@{DIGEST}\n", "is not"),
        ("    container_name: x\n", "is not"),
    ],
)
def test_an_invalid_pin_fails_closed(todo: str, reason: str) -> None:
    with pytest.raises(CanaryPinError, match=reason):
        canary_image_from_compose_text(_compose(todo))


def test_the_line_checks_name_the_canary_image_not_the_runner(
    tmp_path, monkeypatch
) -> None:
    """A Canary check names the SDK of the slot image; the plan writes no ``sdk:`` unit (#2239)."""
    compose = tmp_path / "platform/30.todo/compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text(
        "services:\n  todo-v9-8:\n"
        f"    image: {CANARY_IMAGE_REPOSITORY}:v9.8.7@{DIGEST}\n"
        "    command: "
        + json.dumps(
            [
                "sh",
                "-c",
                'export SERVICE_VERSION="v9.8.7" && '
                f"{canary_pin.SCHEMA_MIGRATION_STEP} && {canary_pin.APP_START}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (compose.parent / "slots.yaml").write_text(
        "slots:\n"
        "- slot: v9-8\n"
        "  version: 9.8.7\n"
        f"  digest: {DIGEST}\n"
        "  compose_service: todo-v9-8\n"
        "  primary: true\n",
        encoding="utf-8",
    )
    (line,) = canary_lines(tmp_path)
    assert line.check("staging_gate") == "platform/todo:staging_gate#9.8.7"
    plan = reconcile.build_plan(["platform/12.alerting/compose.yaml"])
    assert not [u for u in reconcile.plan_units(plan) if u.startswith("sdk:")]


def _one_slot_tree(tmp_path: Path, command: str) -> Path:
    compose = tmp_path / "platform/30.todo/compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text(
        "services:\n  todo-v9-8:\n"
        f"    image: {CANARY_IMAGE_REPOSITORY}:v9.8.7@{DIGEST}\n"
        "    command: " + json.dumps(["sh", "-c", command]) + "\n",
        encoding="utf-8",
    )
    (compose.parent / "slots.yaml").write_text(
        "slots:\n- slot: v9-8\n  version: 9.8.7\n"
        f"  digest: {DIGEST}\n  compose_service: todo-v9-8\n  primary: true\n",
        encoding="utf-8",
    )
    return tmp_path


_STEP = canary_pin.SCHEMA_MIGRATION_STEP
_START = canary_pin.APP_START


@pytest.mark.parametrize(
    "command",
    [
        # No migration step: the app would start with no schema.
        f'export SERVICE_VERSION="v9.8.7" && {_START}',
        # The step before the export of the slot: it would migrate the shared database.
        f'{_STEP} && export SERVICE_VERSION="v9.8.7" && {_START}',
        # The step after the app: exec never returns.
        f'export SERVICE_VERSION="v9.8.7" && {_START} && {_STEP}',
    ],
)
def test_a_slot_command_without_the_migration_step_last_fails_closed(
    tmp_path: Path, command: str
) -> None:
    """The Canary image owns its schema: each slot migrates it before the app starts."""
    with pytest.raises(CanaryPinError, match="command must end with"):
        load_canary_slots(_one_slot_tree(tmp_path, command))


def test_a_slot_command_with_the_migration_step_last_loads(tmp_path: Path) -> None:
    command = f'export SERVICE_VERSION="v9.8.7" && {_STEP} && {_START}'
    (slot,) = load_canary_slots(_one_slot_tree(tmp_path, command))
    assert slot.version == "9.8.7"


def test_an_unreadable_pin_fails_closed(tmp_path) -> None:
    with pytest.raises((FileNotFoundError, CanaryPinError)):
        canary_lines(tmp_path)


@pytest.mark.parametrize(
    ("version", "inside"),
    [
        ("4.8.9", False),
        ("4.9.0", True),
        ("4.10.0", True),
        ("4.14.2", True),
        ("5.0.0", False),
        ("not-a-version", False),
    ],
)
def test_the_app_sdk_range(version: str, inside: bool) -> None:
    assert in_app_sdk_range(version) is inside


def test_canary_slots_and_retirement_guard() -> None:
    from common.deploy.canary_pin import can_retire_canary_slot, load_canary_slots

    slots = load_canary_slots(REPO_ROOT)
    assert [s.slot for s in slots] == ["v4-14"]
    # The SDK pin PR moves each version: the test checks that each slot names its line.
    assert [s.slot for s in slots] == [
        "v" + "-".join(s.version.split(".")[:2]) for s in slots
    ]
    assert [s.primary for s in slots] == [False]

    pkg = "infra2" + "-sdk"
    whl_pkg = "infra2" + "_sdk"
    safe, refs = can_retire_canary_slot(
        "4.11.2",
        {
            "infra2": f'name = "{pkg}"\nversion = "4.13.0"\n',
            "truealpha": f'name = "{pkg}"\nurl = "https://example.invalid/{whl_pkg}-4.13.0-py3-none-any.whl"\n',
        },
    )
    assert safe is True and refs == ()

    safe_in_use, refs_in_use = can_retire_canary_slot(
        "4.11.2",
        {
            "infra2": f'name = "{pkg}"\nversion = "4.13.0"\n',
            "finance_report": f'name = "{pkg}"\nversion = "4.11.2"\n',
        },
    )
    assert safe_in_use is False and refs_in_use == ("finance_report",)


def test_load_canary_slots_rejects_service_version_drift(tmp_path) -> None:
    import shutil
    from common.deploy.canary_pin import load_canary_slots, primary_canary_slot

    todo_dir = tmp_path / "platform/30.todo"
    todo_dir.mkdir(parents=True)
    for fname in ("slots.yaml", "compose.yaml"):
        shutil.copy2(REPO_ROOT / "platform/30.todo" / fname, todo_dir / fname)
    primary_version = primary_canary_slot(tmp_path).version
    compose = (todo_dir / "compose.yaml").read_text(encoding="utf-8")
    (todo_dir / "compose.yaml").write_text(
        compose.replace(
            f'SERVICE_VERSION="v{primary_version}"', 'SERVICE_VERSION="v4.12.9"'
        ),
        encoding="utf-8",
    )
    with pytest.raises(CanaryPinError, match=f'SERVICE_VERSION="v{primary_version}"'):
        load_canary_slots(tmp_path)


def test_sync_canary_pin_files_patch_and_minor_bump(tmp_path) -> None:
    from common.deploy.canary_pin import (
        load_canary_slots,
        primary_canary_slot,
        sync_canary_pin_files,
    )

    todo_dir = _write_two_slot_todo_dir(tmp_path)

    patch_digest = "sha256:" + "b" * 64
    primary_version = primary_canary_slot(tmp_path).version
    updated_patch = sync_canary_pin_files(tmp_path, primary_version, patch_digest)
    assert set(updated_patch) == {
        "platform/30.todo/slots.yaml",
        "platform/30.todo/compose.yaml",
        "platform/30.todo/preview.compose.yaml",
    }
    assert primary_canary_slot(tmp_path).version == primary_version
    assert primary_canary_slot(tmp_path).digest == patch_digest
    assert f'SERVICE_VERSION="v{primary_version}"' in (
        todo_dir / "compose.yaml"
    ).read_text(encoding="utf-8")

    minor_digest = "sha256:" + "d" * 64
    updated_minor = sync_canary_pin_files(tmp_path, "4.16.0", minor_digest)
    assert set(updated_minor) == {
        "platform/30.todo/slots.yaml",
        "platform/30.todo/compose.yaml",
        "platform/30.todo/preview.compose.yaml",
    }
    slots = load_canary_slots(tmp_path)
    assert [s.slot for s in slots] == ["v4-14", "v4-15", "v4-16"]
    assert [s.primary for s in slots] == [False, False, True]
    promoted = primary_canary_slot(tmp_path)
    assert promoted.version == "4.16.0"
    assert promoted.database == "todo_v4_16"
    assert promoted.pg_role == "todo_v4_16_app"
    from common.tests.conftest import load_repo_module

    deploy_mod = load_repo_module(
        str(todo_dir / "deploy.py"), "todo_deploy_minor_bump_test"
    )
    probe_names = {p.name: p.target for p in deploy_mod.TodoDeployer.probes}
    assert probe_names["todo-canary-status"] == (
        "http://platform-todo-v4-16${ENV_SUFFIX}:8000/api/canary/status"
    )
    assert probe_names["todo-v4-15-canary-status"] == (
        "http://platform-todo-v4-15${ENV_SUFFIX}:8000/api/canary/status"
    )
    assert probe_names["todo-v4-14-canary-status"] == (
        "http://platform-todo-v4-14${ENV_SUFFIX}:8000/api/canary/status"
    )
    assert (
        "platform-todo-v4-16${ENV_SUFFIX}"
        in deploy_mod.TodoDeployer.secrets[0].app_containers
    )


def test_retire_canary_slot_removes_non_primary_slot_and_guards_primary(
    tmp_path,
) -> None:
    from common.deploy.canary_pin import (
        load_canary_slots,
        retire_canary_slot,
    )

    todo_dir = _write_two_slot_todo_dir(tmp_path)

    primary = next(s for s in load_canary_slots(tmp_path) if s.primary)
    secondary = next(s for s in load_canary_slots(tmp_path) if not s.primary)

    with pytest.raises(CanaryPinError, match="primary"):
        retire_canary_slot(tmp_path, primary.slot)
    with pytest.raises(CanaryPinError, match="no slot"):
        retire_canary_slot(tmp_path, "v9-99")

    updated = retire_canary_slot(tmp_path, secondary.slot)
    assert set(updated) == {
        "platform/30.todo/slots.yaml",
        "platform/30.todo/compose.yaml",
    }
    remaining = load_canary_slots(tmp_path)
    assert [s.slot for s in remaining] == [primary.slot]
    assert secondary.compose_service not in (todo_dir / "compose.yaml").read_text(
        encoding="utf-8"
    )
    with pytest.raises(CanaryPinError, match="primary|only"):
        retire_canary_slot(tmp_path, primary.slot)


def test_retire_unused_canary_slots_only_removes_unreferenced_non_primary(
    tmp_path,
) -> None:
    from common.deploy.canary_pin import (
        load_canary_slots,
        retire_unused_canary_slots,
    )

    _write_two_slot_todo_dir(tmp_path)

    pkg = "infra2" + "-sdk"
    in_use = retire_unused_canary_slots(
        tmp_path, {"finance_report": f'name = "{pkg}"\nversion = "4.14.4"\n'}
    )
    assert in_use == []
    assert [s.slot for s in load_canary_slots(tmp_path)] == ["v4-14", "v4-15"]

    retired = retire_unused_canary_slots(
        tmp_path, {"finance_report": f'name = "{pkg}"\nversion = "4.15.0"\n'}
    )
    assert set(retired) == {
        "platform/30.todo/slots.yaml",
        "platform/30.todo/compose.yaml",
    }
    assert [s.slot for s in load_canary_slots(tmp_path)] == ["v4-15"]


def test_a_verified_sdk_outside_the_range_is_still_held(monkeypatch) -> None:
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_for_app_ref", lambda *a, **k: "4.4.0"
    )
    with pytest.raises(
        reconcile.UnverifiedSdkError, match="outside the accepted app range"
    ):
        reconcile.assert_app_sdk_version_verified(
            "finance_report/app", "v0.0.1", verdicts={"4.4.0": (True, "test")}
        )


def test_an_sdk_inside_the_range_still_needs_the_canary(monkeypatch) -> None:
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_for_app_ref", lambda *a, **k: "4.10.0"
    )
    with pytest.raises(reconcile.UnverifiedSdkError, match="4.10.0: red line"):
        reconcile.assert_app_sdk_version_verified(
            "finance_report/app",
            "v0.0.1",
            verdicts={"4.9.0": (True, "test"), "4.10.0": (False, "red line")},
        )
    with pytest.raises(reconcile.UnverifiedSdkError, match="4.10.0: no verdict"):
        reconcile.assert_app_sdk_version_verified(
            "finance_report/app", "v0.0.1", verdicts={"4.9.0": (True, "test")}
        )
    assert (
        reconcile.assert_app_sdk_version_verified(
            "finance_report/app", "v0.0.1", verdicts={"4.10.0": (True, "proved")}
        )
        == "4.10.0"
    )


def test_canary_verify_production_fallback_never_reads_the_new_pin(tmp_path) -> None:
    from common.observability import canary_verify

    compose = tmp_path / "platform/30.todo/compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text(
        _compose(f"    image: {CANARY_IMAGE_REPOSITORY}:v9.8.7@{DIGEST}\n")
    )

    def no_git(*_a, **_k):
        raise OSError("no git")

    staging = canary_verify._resolve_locked_sdk_version(
        environment="staging", repo_root=tmp_path, runner=no_git
    )
    production = canary_verify._resolve_locked_sdk_version(
        environment="production", repo_root=tmp_path, runner=no_git
    )
    assert staging == "9.8.7"
    assert production == ""


def test_probe_health_reads_the_pin_format_that_canary_pin_owns() -> None:
    """probe_health runs in the hook cwd without `common` on the path, so it keeps its own
    regex. This test keeps the two in step on the real compose and on invalid pins."""
    from common.tests.conftest import load_repo_module

    probe = load_repo_module(
        "platform/30.todo/probe_health.py", "probe_health_pin_format"
    )
    real = (REPO_ROOT / "platform/30.todo/compose.yaml").read_text(encoding="utf-8")
    from common.deploy.canary_pin import load_canary_slots

    slots = load_canary_slots(REPO_ROOT)
    assert set(probe.CANARY_PIN_RE.findall(real)) == {s.version for s in slots}
    assert canary_image_from_compose_text(real)[1] == slots[0].version
    for bad in (
        f"{CANARY_IMAGE_REPOSITORY}:v3.35.0",
        f"{CANARY_IMAGE_REPOSITORY}@{DIGEST}",
        f"ghcr.io/someone/else:v3.35.0@{DIGEST}",
        f"{CANARY_IMAGE_REPOSITORY}:latest@{DIGEST}",
    ):
        assert probe.CANARY_PIN_RE.findall(bad) == [], bad
        with pytest.raises(CanaryPinError):
            canary_image_from_compose_text(_compose(f"    image: {bad}\n"))


def test_rewrite_canary_pin_replaces_exactly_one_pin() -> None:
    from common.deploy.canary_pin import rewrite_canary_pin

    new_digest = "sha256:" + "c" * 64
    text = _compose(f"    image: {CANARY_IMAGE_REPOSITORY}:v3.35.0@{DIGEST}\n")
    out = rewrite_canary_pin(text, "3.36.0", new_digest)
    assert f"v3.36.0@{new_digest}" in out
    assert canary_image_from_compose_text(out)[1:] == ("3.36.0", new_digest)
    with pytest.raises(CanaryPinError, match="found 2"):
        rewrite_canary_pin(
            text + f"# {CANARY_IMAGE_REPOSITORY}:v1.0.0@{DIGEST}\n",
            "3.36.0",
            new_digest,
        )
    with pytest.raises(CanaryPinError, match="found 0"):
        rewrite_canary_pin("services: {}\n", "3.36.0", new_digest)
    with pytest.raises(CanaryPinError, match="invalid pin"):
        rewrite_canary_pin(text, "latest", new_digest)


def test_an_app_sdk_of_a_line_with_no_canary_fails_before_any_record_read(
    monkeypatch,
) -> None:
    """A version of a line that no Canary serves fails closed with no stage-record read."""
    from common.deploy import canary_lines as lines_mod
    from common.deploy import stage_record_reader

    newest = canary_lines()[0].version
    major, minor, _ = (int(p) for p in newest.split("."))
    no_canary_line = f"{major}.{minor + 1}.0"

    def no_read(*_a, **_k):
        pytest.fail("must refuse without a read of the stage records")
        yield {}

    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(stage_record_reader, "canary_proof_records", no_read)
    monkeypatch.setattr(lines_mod, "release_tags_newest_first", lambda *_a: [])
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_for_app_ref", lambda *_a, **_k: no_canary_line
    )
    with pytest.raises(reconcile.UnverifiedSdkError, match="no Canary serves SDK line"):
        reconcile.assert_app_sdk_versions_verified([("finance_report/app", "v9.9.9")])


def test_resolve_canary_digest_reads_the_registry_header() -> None:
    import io
    import json as _json

    from common.deploy.canary_pin import resolve_canary_digest

    seen: list[str] = []

    class _Reply(io.BytesIO):
        def __init__(self, body: bytes = b"", headers: dict | None = None):
            super().__init__(body)
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def opener(target, timeout):
        url = getattr(target, "full_url", target)
        seen.append(f"{getattr(target, 'method', 'GET')} {url}")
        if "/token?" in url:
            return _Reply(_json.dumps({"token": "t"}).encode())
        assert target.headers["Authorization"] == "Bearer t"
        accept = target.headers["Accept"]
        assert "application/vnd.oci.image.index.v1+json" in accept
        assert "application/vnd.docker.distribution.manifest.v2+json" in accept
        return _Reply(headers={"Docker-Content-Digest": "sha256:" + "d" * 64})

    assert resolve_canary_digest("3.35.1", opener=opener) == "sha256:" + "d" * 64
    assert (
        seen[1]
        == "HEAD https://ghcr.io/v2/wangzitian0/infra2-canary-todo/manifests/v3.35.1"
    )

    def bad(target, timeout):
        url = getattr(target, "full_url", target)
        if "/token?" in url:
            return _Reply(_json.dumps({"token": "t"}).encode())
        return _Reply(headers={})

    with pytest.raises(CanaryPinError, match="no digest"):
        resolve_canary_digest("3.35.1", opener=bad)


def test_only_a_manifest_404_means_not_published() -> None:
    import io
    import json as _json
    import urllib.error

    from common.deploy.canary_pin import CanaryImageMissing, resolve_canary_digest

    class _Reply(io.BytesIO):
        headers: dict = {}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def manifest_404(target, timeout):
        url = getattr(target, "full_url", target)
        if "/token?" in url:
            return _Reply(_json.dumps({"token": "t"}).encode())
        raise urllib.error.HTTPError(url, 404, "not found", None, None)

    with pytest.raises(CanaryImageMissing):
        resolve_canary_digest("9.9.9", opener=manifest_404)

    def token_404(target, timeout):
        raise urllib.error.HTTPError(
            getattr(target, "full_url", target), 404, "x", None, None
        )

    with pytest.raises(urllib.error.HTTPError):
        resolve_canary_digest("9.9.9", opener=token_404)


def test_canary_todo_cold_start_window() -> None:
    import yaml

    for rel in (
        "platform/30.todo/compose.yaml",
        "platform/30.todo/preview.compose.yaml",
    ):
        doc = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        services = [
            svc
            for name, svc in doc["services"].items()
            if name == "todo" or name.startswith("todo-")
        ]
        assert services, rel
        for service in services:
            hc = service["healthcheck"]
            start_period = int(str(hc["start_period"]).rstrip("s"))
            interval = int(str(hc["interval"]).rstrip("s"))
            retries = int(hc["retries"])
            assert start_period >= 45, rel
            assert interval <= 10, rel
            assert retries >= 6, rel
            assert start_period + interval * retries >= 105, rel
