"""The Canary of each SDK line and the proof rule of an SDK pin (common/deploy/canary_lines.py, #2239)."""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

import pytest

from common.deploy import canary_lines as lines_mod
from common.deploy.canary_lines import (
    CanaryLine,
    canary_lines,
    line_for_slot,
    line_of,
    record_line_checks,
    sdk_pin_verdicts,
    version_key,
)
from common.deploy.canary_pin import CanarySlot, load_canary_slots

REPO_ROOT = Path(__file__).resolve().parents[2]
NEW = CanaryLine("4.15", "4.15.5", "platform/todo", "v4-15", "platform-todo-v4-15", "s")
OLD = CanaryLine("4.14", "4.14.4", "platform/todo", "v4-14", "platform-todo-v4-14", "s")
LINES = (NEW, OLD)


def _record(subject: str, checks: dict[str, bool], units=()) -> dict:
    return {
        "subject": subject,
        "units": list(units),
        "checks": [{"name": name, "ok": ok} for name, ok in checks.items()],
    }


def test_version_key_and_line_of_accept_only_x_y_z() -> None:
    assert version_key("4.15.10") > version_key("4.15.9")
    assert line_of("4.14.4") == "4.14"
    for bad in ("4.15", "v4.15.5", "4.15.5rc1", ""):
        with pytest.raises(ValueError, match="is not X.Y.Z"):
            version_key(bad)


def test_canary_lines_reads_each_slot_of_the_checkout_newest_line_first() -> None:
    slots = load_canary_slots(REPO_ROOT)
    lines = canary_lines(REPO_ROOT)
    assert len(lines) >= len(slots) >= 1
    assert [line.version for line in lines] == sorted(
        (line.version for line in lines), key=version_key, reverse=True
    )
    assert len({line.line for line in lines}) == len(lines)
    for line in lines:
        assert line.line == line_of(line.version)
        assert (
            line.check("staging_gate") == f"{line.service}:staging_gate#{line.version}"
        )


def test_line_for_slot_gives_the_names_of_one_slot() -> None:
    def slot(name: str, version: str, primary: bool) -> CanarySlot:
        return CanarySlot(
            slot=name,
            version=version,
            digest="sha256:" + "a" * 64,
            compose_service=f"todo-{name}",
            container_prefix=f"platform-todo-{name}",
            otel_service_name=f"platform-todo-{name}",
            database="db",
            pg_role="role",
            redis_key_prefix="r",
            s3_key_prefix="s",
            primary=primary,
        )

    newest = line_for_slot(slot("v4-15", "4.15.5", True))
    older = line_for_slot(slot("v4-14", "4.14.4", False))
    assert newest.host("staging") == "todo-v4-15-staging.zitian.party"
    assert newest.host("production") == "todo-v4-15.zitian.party"
    # Only the alias of the primary slot has the SSO routes (measured 2026-12-07).
    assert newest.sso_host("staging") == "todo-staging.zitian.party"
    assert newest.public_host("production") == "todo.zitian.party"
    assert newest.signal == "todo-canary-status"
    assert older.sso_host("staging") == ""
    assert older.public_host("staging") == "todo-v4-14-staging.zitian.party"
    assert older.signal == "todo-v4-14-canary-status"
    assert older.container("staging") == "platform-todo-v4-14-staging"
    assert older.container("prod") == "platform-todo-v4-14"
    for wrong in ("Production", "preview", ""):
        with pytest.raises(ValueError, match="unknown Canary environment"):
            older.host(wrong)
    with pytest.raises(ValueError, match="is not a Canary line check"):
        older.check("hash_skip")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()


def _slots_yaml(*slots: tuple[str, str, bool]) -> str:
    rows = "".join(
        f"- slot: {name}\n  version: {version}\n  digest: sha256:{'a' * 64}\n"
        f"  compose_service: todo-{name}\n  primary: {str(primary).lower()}\n"
        for name, version, primary in slots
    )
    return "slots:\n" + rows


def two_line_repo(tmp_path: Path) -> Path:
    """A repository whose tag v1.0.0 has Canary line 4.14 only; HEAD adds line 4.15."""
    root = tmp_path / "lines"
    stack = root / "platform/30.todo"
    stack.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.test")
    _git(root, "config", "user.name", "t")
    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-14", "4.14.4", True)), encoding="utf-8"
    )
    _git(root, "add", "platform")
    _git(root, "commit", "-q", "-m", "one line")
    _git(root, "tag", "v1.0.0")
    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-14", "4.14.4", False), ("v4-15", "4.15.6", True)),
        encoding="utf-8",
    )
    _git(root, "commit", "-q", "-am", "two lines")
    return root


def test_canary_lines_at_a_ref_reads_that_ref_and_fails_closed(tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "no slots")
    _git(repo, "tag", "v1.0.0")
    stack = repo / "platform/30.todo"
    stack.mkdir(parents=True)
    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-14", "4.14.4", False), ("v4-15", "4.15.5", True)),
        encoding="utf-8",
    )
    _git(repo, "add", "platform")
    _git(repo, "commit", "-q", "-m", "two lines")
    _git(repo, "tag", "v1.0.1")
    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-14", "4.15.4", False), ("v4-15", "4.15.5", True)),
        encoding="utf-8",
    )
    _git(repo, "commit", "-q", "-am", "two Canaries of one line")
    _git(repo, "tag", "v1.0.2")

    assert [line.version for line in canary_lines(repo, ref="v1.0.1")] == [
        "4.15.5",
        "4.14.4",
    ]
    with pytest.raises(
        ValueError, match="cannot read v1.0.0:platform/30.todo/slots.yaml"
    ):
        canary_lines(repo, ref="v1.0.0")
    with pytest.raises(ValueError, match="two Canaries of one SDK line"):
        canary_lines(repo, ref="v1.0.2")


def test_record_line_checks_reads_only_line_checks() -> None:
    record = _record(
        "tag:v1",
        {
            "platform/todo:staging_gate#4.15.5": True,
            "platform/todo:canary_verify#4.14.4": False,
            "platform/todo:hash_skip#4.15.5": True,
            "finance_report/app:staging_gate": True,
            "platform/todo:staging_gate": False,
        },
        units=["sdk:4.14.4"],
    )
    # A record with line checks ignores its unlined checks and its sdk unit.
    assert record_line_checks(record) == {
        "4.15": [("staging_gate", "4.15.5", True)],
        "4.14": [("canary_verify", "4.14.4", False)],
    }
    legacy = _record(
        "tag:v0",
        {"platform/todo:staging_gate": True, "canary_verify": True},
        units=["platform/todo", "sdk:4.15.2"],
    )
    assert record_line_checks(legacy) == {
        "4.15": [("staging_gate", "4.15.2", True), ("canary_verify", "4.15.2", True)]
    }
    assert (
        record_line_checks(_record("tag:v0", {"platform/todo:staging_gate": True}))
        == {}
    )


class _Counted:
    """The records, and how many of them the rule read."""

    def __init__(self, records: list[dict]) -> None:
        self.records, self.read = records, 0

    def __iter__(self):
        for record in self.records:
            self.read += 1
            yield record


def test_the_newest_deciding_record_of_each_line_decides_its_pins() -> None:
    records = _Counted(
        [
            # An operation record that is all green has no staging_gate: it does not decide.
            _record("tag:v5", {"platform/todo:canary_verify#4.15.5": True}),
            _record(
                "tag:v4",
                {
                    "platform/todo:staging_gate#4.15.5": False,
                    "platform/todo:staging_gate#4.14.4": True,
                },
            ),
            _record("tag:v3", {"platform/todo:staging_gate#4.15.5": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.15.5", "4.14.4", "4.14.3", "4.14.5"], records, LINES)
    assert found["4.15.5"][0] is False and "tag:v4" in found["4.15.5"][1]
    assert found["4.14.4"] == (True, "Canary line 4.14 proved 4.14.4 in tag:v4")
    assert found["4.14.3"][0] is True
    assert found["4.14.5"][0] is False and "older than 4.14.5" in found["4.14.5"][1]
    assert records.read == 2  # both lines are decided at tag:v4


def test_a_red_check_of_a_newer_patch_does_not_refuse_an_older_pin() -> None:
    """A red Canary release must not stop the Apps that pin an older, proved patch."""
    records = _Counted(
        [
            _record("tag:v7", {"platform/todo:staging_gate#4.15.6": False}),
            _record("tag:v6", {"platform/todo:staging_gate#4.15.5": True}),
            _record("tag:v5", {"platform/todo:staging_gate#4.15.6": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.15.7", "4.15.6", "4.15.5", "4.15.4"], records, LINES)
    # The red record decides the pins that are not older than its version.
    assert found["4.15.6"][0] is False and "tag:v7" in found["4.15.6"][1]
    assert found["4.15.7"][0] is False and "tag:v7" in found["4.15.7"][1]
    # An older pin reads the next record.
    assert found["4.15.5"] == (True, "Canary line 4.15 proved 4.15.5 in tag:v6")
    assert found["4.15.4"] == (True, "Canary line 4.15 proved 4.15.5 in tag:v6")
    assert records.read == 2  # tag:v5 is not read: each pin is decided at tag:v6


def test_a_red_check_of_the_pinned_patch_refuses_it_after_an_older_proof() -> None:
    records = [
        _record("tag:v3", {"platform/todo:canary_verify#4.15.5": False}),
        _record("tag:v2", {"platform/todo:staging_gate#4.15.5": True}),
    ]
    found = sdk_pin_verdicts(["4.15.5", "4.15.4"], records, LINES)
    assert found["4.15.5"] == (
        False,
        "a Staging record of Canary line 4.15 (tag:v3) has red checks canary_verify#4.15.5",
    )
    # The red record is newer than the proof of 4.15.5: no pin passes on that proof.
    assert found["4.15.4"] == (
        False,
        "a Staging record of Canary line 4.15 (tag:v3) has red checks canary_verify#4.15.5; "
        "that record is newer than the proof of 4.15.5 in tag:v2",
    )


def test_a_red_check_at_the_newest_proof_refuses_the_line_and_ends_the_scan() -> None:
    """The newest proof decides. An older proof is not read after a newer red check.

    ### Mutation evidence
    - A rule that reads on to the proof of `tag:v4` passes 4.15.5 and fails this test.
    - A rule that lets the proof of `tag:v6` pass its pins fails this test.
    """
    records = _Counted(
        [
            _record("tag:v7", {"platform/todo:staging_gate#4.15.6": False}),
            _record("tag:v6", {"platform/todo:staging_gate#4.15.6": True}),
            _record("tag:v5", {"platform/todo:staging_gate#4.15.7": True}),
            _record("tag:v4", {"platform/todo:staging_gate#4.15.5": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.15.5", "4.15.4"], records, LINES)
    for pin in ("4.15.5", "4.15.4"):
        assert found[pin][0] is False
        assert found[pin][1].endswith("newer than the proof of 4.15.6 in tag:v6")
    assert records.read == 2  # the scan of the line ends at its newest proof


def test_a_red_check_with_no_older_proof_refuses_each_pin_of_the_line() -> None:
    records = [_record("tag:v7", {"platform/todo:staging_gate#4.15.6": False})]
    found = sdk_pin_verdicts(["4.15.6", "4.15.5"], records, LINES)
    assert found["4.15.6"][0] is False and "tag:v7" in found["4.15.6"][1]
    assert found["4.15.5"] == (
        False,
        "a Staging record of Canary line 4.15 (tag:v7) has red checks staging_gate#4.15.6, "
        "and no older Staging record that was read proves Canary line 4.15",
    )


def test_a_red_check_of_one_line_does_not_cancel_the_proof_of_another_line() -> None:
    """### Mutation evidence
    - A rule that keeps one red version for all lines refuses 4.15.5 and fails this test.
    """
    records = [
        _record("tag:v3", {"platform/todo:staging_gate#4.14.4": False}),
        _record(
            "tag:v2",
            {
                "platform/todo:staging_gate#4.15.5": True,
                "platform/todo:staging_gate#4.14.4": True,
            },
        ),
    ]
    found = sdk_pin_verdicts(["4.15.5", "4.14.4", "4.14.3"], records, LINES)
    assert found["4.15.5"] == (True, "Canary line 4.15 proved 4.15.5 in tag:v2")
    assert found["4.14.4"][0] is False and "tag:v3" in found["4.14.4"][1]
    assert found["4.14.3"][0] is False
    assert found["4.14.3"][1].endswith("newer than the proof of 4.14.4 in tag:v2")


def test_the_oldest_red_version_of_a_record_decides() -> None:
    """### Mutation evidence
    - A rule that reads the newest red version of the record passes 4.15.5 and fails this test.
    """
    records = [
        _record(
            "tag:v3",
            {
                "platform/todo:staging_gate#4.15.5": False,
                "platform/todo:canary_verify#4.15.6": False,
            },
        ),
        _record("tag:v2", {"platform/todo:staging_gate#4.15.5": True}),
    ]
    found = sdk_pin_verdicts(["4.15.6", "4.15.5", "4.15.4"], records, LINES)
    assert found["4.15.6"][0] is False and "tag:v3" in found["4.15.6"][1]
    assert found["4.15.5"][0] is False and "tag:v3" in found["4.15.5"][1]
    assert found["4.15.4"][0] is False
    assert found["4.15.4"][1].endswith("newer than the proof of 4.15.5 in tag:v2")


_PATCHES = ("4.15.4", "4.15.5", "4.15.6")


def _histories(depth: int):
    """Each history of at most ``depth`` records: one check of one patch, green or red."""
    kinds = [(patch, ok) for patch in _PATCHES for ok in (True, False)]
    for length in range(1, depth + 1):
        yield from itertools.product(kinds, repeat=length)


def test_a_pin_passes_only_on_the_newest_proof_with_no_newer_red_check_at_its_version() -> (
    None
):
    """The rule over each history of 1 to 4 records of one line (1554 histories, 3 pins).

    A pin passes when, and only when, the newest green ``staging_gate`` of the history has a
    version ``>=`` the pin and each newer record is red at a version newer than that proof.
    Thus an older proof never passes a pin, and a red Canary release of a newer patch does
    not refuse a pin that the newest proof covers.
    """
    passes = 0
    for history in _histories(4):
        records = [
            _record(f"tag:r{index}", {f"platform/todo:staging_gate#{patch}": ok})
            for index, (patch, ok) in enumerate(history)
        ]
        found = sdk_pin_verdicts(_PATCHES, records, LINES)
        proofs = [index for index, (_patch, green) in enumerate(history) if green]
        for pin in _PATCHES:
            ok, reason = found[pin]
            expected = False
            if proofs:
                proved = version_key(history[proofs[0]][0])
                expected = proved >= version_key(pin) and all(
                    version_key(red_patch) > proved
                    for red_patch, _green in history[: proofs[0]]
                )
            assert ok is expected, (history, pin, reason)
            if ok:
                passes += 1
                assert reason.endswith(f"in tag:r{proofs[0]}"), (history, pin, reason)
    assert passes > 0


def test_a_pin_of_a_line_with_no_canary_is_refused_with_no_record_read() -> None:
    records = _Counted([_record("tag:v1", {"platform/todo:staging_gate#4.16.0": True})])
    found = sdk_pin_verdicts(["4.16.0"], records, LINES)
    assert found["4.16.0"][0] is False
    assert "no Canary serves SDK line 4.16" in found["4.16.0"][1]
    assert records.read == 0


def test_a_line_with_no_deciding_record_is_refused() -> None:
    found = sdk_pin_verdicts(
        ["4.14.4"],
        [_record("tag:v1", {"platform/todo:staging_gate#4.15.5": True})],
        LINES,
    )
    assert found["4.14.4"] == (
        False,
        "no Staging record holds a staging_gate of Canary line 4.14",
    )


def test_a_checkout_with_no_release_tag_raises_its_own_error(monkeypatch) -> None:
    """A shallow clone holds no tag: the scan must not answer "no proof" (#2276)."""
    monkeypatch.setattr(lines_mod, "release_tags_newest_first", lambda *_a: [])
    with pytest.raises(
        lines_mod.NoReleaseTagError, match="holds no infra2 release tag"
    ):
        lines_mod.read_sdk_pin_verdicts(["4.15.5"], repo="o/r", token="t", lines=LINES)


def test_read_sdk_pin_verdicts_needs_a_repo_and_a_token(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(ValueError, match="requires repo and token"):
        lines_mod.read_sdk_pin_verdicts(["4.15.5"], repo="o/r")


def test_canary_lines_combines_app_path_row_and_legacy_slot(tmp_path) -> None:
    """#2239 Slice 5: Canary App rows from apps.yaml + repos.yaml combine with legacy slots."""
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
    (harness / "repos.yaml").write_text(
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
    stack = tmp_path / "platform/30.todo"
    stack.mkdir(parents=True)
    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-14", "4.14.4", False)),
        encoding="utf-8",
    )

    lines = canary_lines(tmp_path)
    assert [item.line for item in lines] == ["4.15", "4.14"]
    app_line, slot_line = lines
    assert app_line.is_app_path is True
    assert app_line.service == "todo_v4_15/app"
    assert app_line.host("staging") == "todo-v4-15-staging.zitian.party"
    assert app_line.sso_host("staging") == "todo-v4-15-staging.zitian.party"
    assert app_line.container("staging") == "todo_v4_15-app-staging"
    assert app_line.effective_telemetry_service == "todo-v4-15-app"
    assert app_line.check("staging_gate") == "todo_v4_15/app:staging_gate#4.15.8"
    assert slot_line.is_app_path is False
    assert slot_line.sso_host("staging") == ""

    (stack / "slots.yaml").write_text(
        _slots_yaml(("v4-15", "4.15.7", True)),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="two Canaries of one SDK line"):
        canary_lines(tmp_path)


def test_sdk_pin_prior_proofs_detects_older_passing_proof_behind_red_check() -> None:
    records = [
        _record("tag:v3", {"platform/todo:canary_verify#4.15.5": False}),
        _record("tag:v2", {"platform/todo:staging_gate#4.15.5": True}),
    ]
    # sdk_pin_verdicts stays strict; sdk_pin_prior_proofs reports the older proof.
    assert lines_mod.sdk_pin_verdicts(["4.15.5"], records, LINES)["4.15.5"][0] is False
    found = lines_mod.sdk_pin_prior_proofs(
        ["4.15.5", "4.15.4", "4.15.6", "4.14.4", "4.12.0"],
        records,
        LINES,
    )
    assert found["4.15.5"] == (
        True,
        "Canary line 4.15 previously proved 4.15.5 in tag:v2",
    )
    assert found["4.15.4"] == (
        True,
        "Canary line 4.15 previously proved 4.15.5 in tag:v2",
    )
    assert found["4.15.6"][0] is False and "older than 4.15.6" in found["4.15.6"][1]
    assert found["4.14.4"][0] is False and "no Staging record" in found["4.14.4"][1]
    assert found["4.12.0"][0] is False and "no Canary serves" in found["4.12.0"][1]


@pytest.mark.parametrize(
    ("version", "inside"),
    [
        ("4.8.9", False),
        ("4.9.0", True),
        ("4.10.0", True),
        ("4.15.15", True),
        ("5.0.0", False),
        ("not-a-version", False),
    ],
)
def test_app_sdk_range_in_canary_lines(version: str, inside: bool) -> None:
    assert lines_mod.APP_SDK_RANGE == ("4.9.0", "5.0.0")
    assert lines_mod.in_app_sdk_range(version) is inside
