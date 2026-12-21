"""The Canary of each SDK line and the proof rule of an SDK pin (common/deploy/canary_lines.py, #2239)."""

from __future__ import annotations

import itertools
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from common.deploy import canary_lines as lines_mod
from common.deploy.canary_lines import (
    CanaryLine,
    canary_lines,
    line_for_app,
    line_of,
    record_line_checks,
    sdk_pin_verdicts,
    version_key,
)
from common.deploy.instance_names import AppRow, load_app_rows

REPO_ROOT = Path(__file__).resolve().parents[2]
NEW = CanaryLine("4.17", "4.17.5", "platform/todo", "v4-17", "c-v4-17", "s", "t", "d")
OLD = CanaryLine("4.16", "4.16.4", "platform/todo", "v4-16", "c-v4-16", "s", "t", "d")
LINES = (NEW, OLD)


def _record(subject: str, checks: dict[str, bool], units=()) -> dict:
    return {
        "subject": subject,
        "units": list(units),
        "checks": [{"name": name, "ok": ok} for name, ok in checks.items()],
    }


def test_version_key_and_line_of_accept_only_x_y_z() -> None:
    assert version_key("4.17.10") > version_key("4.17.9")
    assert line_of("4.16.4") == "4.16"
    for bad in ("4.17", "v4.17.5", "4.17.5rc1", ""):
        with pytest.raises(ValueError, match="is not X.Y.Z"):
            version_key(bad)


def test_canary_lines_reads_each_app_canary_of_the_checkout_newest_line_first() -> None:
    lines = canary_lines(REPO_ROOT)
    assert len(lines) >= 1
    assert [line.version for line in lines] == sorted(
        (line.version for line in lines), key=version_key, reverse=True
    )
    assert len({line.line for line in lines}) == len(lines)
    for line in lines:
        expected_line = (
            lines_mod.major_of(line.version)
            if lines_mod._is_major_line(line.line)
            else line_of(line.version)
        )
        assert line.line == expected_line
        assert (
            line.check("staging_gate") == f"{line.service}:staging_gate#{line.version}"
        )


def test_line_for_app_gives_the_names_of_one_canary_app() -> None:
    def row(app_id: str, release_line: str) -> AppRow:
        return AppRow(
            id=app_id,
            repository="sdk-repo",
            path="canary/todo",
            stores={"postgres": "shared", "redis": "shared"},
            images=("infra2-canary-todo",),
            release_line=release_line,
        )

    newest = line_for_app(row("todo_v4_17", "v4.17"), "v4.17.5")
    older = line_for_app(row("todo_v4_16", "v4.16"), "v4.16.4")
    assert newest.host("staging") == "todo-v4-17-staging.zitian.party"
    assert newest.host("production") == "todo-v4-17.zitian.party"
    assert newest.signal == "todo-v4-17-app-http"
    assert older.signal == "todo-v4-16-app-http"
    assert older.container("staging") == "todo_v4_16-app-staging"
    assert older.container("prod") == "todo_v4_16-app"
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


def _apps_yaml(*rows: tuple[str, str]) -> str:
    items = "".join(
        f"  - id: {app_id}\n"
        f"    repository: sdk-repo\n"
        f"    path: canary/todo\n"
        f"    stores: {{postgres: shared, redis: shared}}\n"
        f"    images: [infra2-canary-todo]\n"
        f"    release_line: v{line}\n"
        for app_id, line in rows
    )
    return f"schema_version: 1\napps:\n{items}"


def _repos_yaml(*releases: tuple[str, str]) -> str:
    entries = "".join(
        f"      {app_id}/app:\n        release_tag: v{version}\n"
        for app_id, version in releases
    )
    return (
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        f"{entries}"
    )


def canary_release_tags(
    pinned: Mapping[str, str] | None = None,
    apps_yaml: Path = REPO_ROOT / "harness" / "apps.yaml",
) -> dict[str, str]:
    """``<id>/app -> release tag`` for each Canary row of the App table, in its order.

    A fixture that copies ``harness/apps.yaml`` needs a release tag for each Canary row.
    ``pinned`` gives the tag of each row that a test asserts on; each other row gets
    the first release of its line. So a new Canary row needs no edit of the fixture.
    """
    pinned = pinned or {}
    tags: dict[str, str] = {}
    for row in load_app_rows(apps_yaml):
        if row.release_line is None:
            continue
        zeros = ".0" if "." in row.release_line else ".0.0"
        service = f"{row.id}/app"
        tags[service] = pinned.get(service, f"{row.release_line}{zeros}")
    return tags


def two_line_repo(tmp_path: Path) -> Path:
    """A repository whose tag v1.0.0 has Canary line 4.16 only; HEAD adds line 4.17."""
    root = tmp_path / "lines"
    harness = root / "harness"
    harness.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.test")
    _git(root, "config", "user.name", "t")
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.16")), encoding="utf-8"
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.16.4")), encoding="utf-8"
    )
    _git(root, "add", "harness")
    _git(root, "commit", "-q", "-m", "one line")
    _git(root, "tag", "v1.0.0")
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.16"), ("todo_v4_17", "4.17")), encoding="utf-8"
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.16.4"), ("todo_v4_17", "4.17.6")),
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
    _git(repo, "commit", "-q", "-m", "no canary rows")
    _git(repo, "tag", "v1.0.0")
    harness = repo / "harness"
    harness.mkdir(parents=True)
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.16"), ("todo_v4_17", "4.17")),
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.16.4"), ("todo_v4_17", "4.17.5")),
        encoding="utf-8",
    )
    _git(repo, "add", "harness")
    _git(repo, "commit", "-q", "-m", "two lines")
    _git(repo, "tag", "v1.0.1")
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.17"), ("todo_v4_17", "4.17")),
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.17.4"), ("todo_v4_17", "4.17.5")),
        encoding="utf-8",
    )
    _git(repo, "commit", "-q", "-am", "two Canaries of one line")
    _git(repo, "tag", "v1.0.2")

    assert [line.version for line in canary_lines(repo, ref="v1.0.1")] == [
        "4.17.5",
        "4.16.4",
    ]
    with pytest.raises(ValueError, match="cannot read v1.0.0:harness/apps.yaml"):
        canary_lines(repo, ref="v1.0.0")
    with pytest.raises(ValueError, match="two Canaries of one SDK line"):
        canary_lines(repo, ref="v1.0.2")


def test_record_line_checks_reads_only_line_checks() -> None:
    record = _record(
        "tag:v1",
        {
            "todo_v4_17/app:staging_gate#4.17.5": True,
            "todo_v4_16/app:canary_verify#4.16.4": False,
            "todo_v4_17/app:hash_skip#4.17.5": True,
            "finance_report/app:staging_gate": True,
            "todo_v4_17/app:staging_gate": False,
        },
        units=["sdk:4.16.4"],
    )
    # A record with line checks ignores its unlined checks and its sdk unit.
    assert record_line_checks(record) == {
        "4.17": [("staging_gate", "4.17.5", True)],
        "4.16": [("canary_verify", "4.16.4", False)],
    }
    assert (
        record_line_checks(_record("tag:v0", {"todo_v4_17/app:staging_gate": True}))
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
            _record("tag:v5", {"platform/todo:canary_verify#4.17.5": True}),
            _record(
                "tag:v4",
                {
                    "platform/todo:staging_gate#4.17.5": False,
                    "platform/todo:staging_gate#4.16.4": True,
                },
            ),
            _record("tag:v3", {"platform/todo:staging_gate#4.17.5": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.17.5", "4.16.4", "4.16.3", "4.16.5"], records, LINES)
    assert found["4.17.5"][0] is False and "tag:v4" in found["4.17.5"][1]
    assert found["4.16.4"] == (True, "Canary line 4.16 proved 4.16.4 in tag:v4")
    assert found["4.16.3"][0] is True
    assert found["4.16.5"][0] is False and "older than 4.16.5" in found["4.16.5"][1]
    assert records.read == 2  # both lines are decided at tag:v4


def test_a_red_check_of_a_newer_patch_does_not_refuse_an_older_pin() -> None:
    """A red Canary release must not stop the Apps that pin an older, proved patch."""
    records = _Counted(
        [
            _record("tag:v7", {"platform/todo:staging_gate#4.17.6": False}),
            _record("tag:v6", {"platform/todo:staging_gate#4.17.5": True}),
            _record("tag:v5", {"platform/todo:staging_gate#4.17.6": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.17.7", "4.17.6", "4.17.5", "4.17.4"], records, LINES)
    # The red record decides the pins that are not older than its version.
    assert found["4.17.6"][0] is False and "tag:v7" in found["4.17.6"][1]
    assert found["4.17.7"][0] is False and "tag:v7" in found["4.17.7"][1]
    # An older pin reads the next record.
    assert found["4.17.5"] == (True, "Canary line 4.17 proved 4.17.5 in tag:v6")
    assert found["4.17.4"] == (True, "Canary line 4.17 proved 4.17.5 in tag:v6")
    assert records.read == 2  # tag:v5 is not read: each pin is decided at tag:v6


def test_a_red_check_of_the_pinned_patch_refuses_it_after_an_older_proof() -> None:
    records = [
        _record("tag:v3", {"platform/todo:canary_verify#4.17.5": False}),
        _record("tag:v2", {"platform/todo:staging_gate#4.17.5": True}),
    ]
    found = sdk_pin_verdicts(["4.17.5", "4.17.4"], records, LINES)
    assert found["4.17.5"] == (
        False,
        "a Staging record of Canary line 4.17 (tag:v3) has red checks canary_verify#4.17.5",
    )
    # The red record is newer than the proof of 4.17.5: no pin passes on that proof.
    assert found["4.17.4"] == (
        False,
        "a Staging record of Canary line 4.17 (tag:v3) has red checks canary_verify#4.17.5; "
        "that record is newer than the proof of 4.17.5 in tag:v2",
    )


def test_a_red_check_at_the_newest_proof_refuses_the_line_and_ends_the_scan() -> None:
    """The newest proof decides. An older proof is not read after a newer red check.

    ### Mutation evidence
    - A rule that reads on to the proof of `tag:v4` passes 4.17.5 and fails this test.
    - A rule that lets the proof of `tag:v6` pass its pins fails this test.
    """
    records = _Counted(
        [
            _record("tag:v7", {"platform/todo:staging_gate#4.17.6": False}),
            _record("tag:v6", {"platform/todo:staging_gate#4.17.6": True}),
            _record("tag:v5", {"platform/todo:staging_gate#4.17.7": True}),
            _record("tag:v4", {"platform/todo:staging_gate#4.17.5": True}),
        ]
    )
    found = sdk_pin_verdicts(["4.17.5", "4.17.4"], records, LINES)
    for pin in ("4.17.5", "4.17.4"):
        assert found[pin][0] is False
        assert found[pin][1].endswith("newer than the proof of 4.17.6 in tag:v6")
    assert records.read == 2  # the scan of the line ends at its newest proof


def test_a_red_check_with_no_older_proof_refuses_each_pin_of_the_line() -> None:
    records = [_record("tag:v7", {"platform/todo:staging_gate#4.17.6": False})]
    found = sdk_pin_verdicts(["4.17.6", "4.17.5"], records, LINES)
    assert found["4.17.6"][0] is False and "tag:v7" in found["4.17.6"][1]
    assert found["4.17.5"] == (
        False,
        "a Staging record of Canary line 4.17 (tag:v7) has red checks staging_gate#4.17.6, "
        "and no older Staging record that was read proves Canary line 4.17",
    )


def test_a_red_check_of_one_line_does_not_cancel_the_proof_of_another_line() -> None:
    """### Mutation evidence
    - A rule that keeps one red version for all lines refuses 4.17.5 and fails this test.
    """
    records = [
        _record("tag:v3", {"platform/todo:staging_gate#4.16.4": False}),
        _record(
            "tag:v2",
            {
                "platform/todo:staging_gate#4.17.5": True,
                "platform/todo:staging_gate#4.16.4": True,
            },
        ),
    ]
    found = sdk_pin_verdicts(["4.17.5", "4.16.4", "4.16.3"], records, LINES)
    assert found["4.17.5"] == (True, "Canary line 4.17 proved 4.17.5 in tag:v2")
    assert found["4.16.4"][0] is False and "tag:v3" in found["4.16.4"][1]
    assert found["4.16.3"][0] is False
    assert found["4.16.3"][1].endswith("newer than the proof of 4.16.4 in tag:v2")


def test_the_oldest_red_version_of_a_record_decides() -> None:
    """### Mutation evidence
    - A rule that reads the newest red version of the record passes 4.17.5 and fails this test.
    """
    records = [
        _record(
            "tag:v3",
            {
                "platform/todo:staging_gate#4.17.5": False,
                "platform/todo:canary_verify#4.17.6": False,
            },
        ),
        _record("tag:v2", {"platform/todo:staging_gate#4.17.5": True}),
    ]
    found = sdk_pin_verdicts(["4.17.6", "4.17.5", "4.17.4"], records, LINES)
    assert found["4.17.6"][0] is False and "tag:v3" in found["4.17.6"][1]
    assert found["4.17.5"][0] is False and "tag:v3" in found["4.17.5"][1]
    assert found["4.17.4"][0] is False
    assert found["4.17.4"][1].endswith("newer than the proof of 4.17.5 in tag:v2")


_PATCHES = ("4.17.4", "4.17.5", "4.17.6")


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
    records = _Counted([_record("tag:v1", {"platform/todo:staging_gate#4.18.0": True})])
    found = sdk_pin_verdicts(["4.18.0"], records, LINES)
    assert found["4.18.0"][0] is False
    assert "no Canary serves SDK line 4.18" in found["4.18.0"][1]
    assert records.read == 0


def test_a_line_with_no_deciding_record_is_refused() -> None:
    found = sdk_pin_verdicts(
        ["4.16.4"],
        [_record("tag:v1", {"platform/todo:staging_gate#4.17.5": True})],
        LINES,
    )
    assert found["4.16.4"] == (
        False,
        "no Staging record holds a staging_gate of Canary line 4.16",
    )


def test_a_checkout_with_no_release_tag_raises_its_own_error(monkeypatch) -> None:
    """A shallow clone holds no tag: the scan must not answer "no proof" (#2276)."""
    monkeypatch.setattr(lines_mod, "release_tags_newest_first", lambda *_a: [])
    with pytest.raises(
        lines_mod.NoReleaseTagError, match="holds no infra2 release tag"
    ):
        lines_mod.read_sdk_pin_verdicts(["4.17.5"], repo="o/r", token="t", lines=LINES)


def test_read_sdk_pin_verdicts_needs_a_repo_and_a_token(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(ValueError, match="requires repo and token"):
        lines_mod.read_sdk_pin_verdicts(["4.17.5"], repo="o/r")


def test_canary_lines_reads_app_path_rows_and_rejects_duplicate_lines(tmp_path) -> None:
    """#2239 Slice 5: Canary App rows from apps.yaml + repos.yaml drive canary_lines()."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.16"), ("todo_v4_17", "4.17")),
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.16.4"), ("todo_v4_17", "4.17.8")),
        encoding="utf-8",
    )

    lines = canary_lines(tmp_path)
    assert [item.line for item in lines] == ["4.17", "4.16"]
    app_line, older_line = lines
    assert app_line.service == "todo_v4_17/app"
    assert app_line.host("staging") == "todo-v4-17-staging.zitian.party"
    assert app_line.container("staging") == "todo_v4_17-app-staging"
    assert app_line.telemetry_service == "todo-v4-17-app"
    assert app_line.check("staging_gate") == "todo_v4_17/app:staging_gate#4.17.8"
    assert older_line.host("staging") == "todo-v4-16-staging.zitian.party"

    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_16", "4.17"), ("todo_v4_17", "4.17")),
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_16", "4.17.7"), ("todo_v4_17", "4.17.8")),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="two Canaries of one SDK line"):
        canary_lines(tmp_path)


def test_sdk_pin_prior_proofs_detects_older_passing_proof_behind_red_check() -> None:
    records = [
        _record("tag:v3", {"platform/todo:canary_verify#4.17.5": False}),
        _record("tag:v2", {"platform/todo:staging_gate#4.17.5": True}),
    ]
    # sdk_pin_verdicts stays strict; sdk_pin_prior_proofs reports the older proof.
    assert lines_mod.sdk_pin_verdicts(["4.17.5"], records, LINES)["4.17.5"][0] is False
    found = lines_mod.sdk_pin_prior_proofs(
        ["4.17.5", "4.17.4", "4.17.6", "4.16.4", "4.12.0"],
        records,
        LINES,
    )
    assert found["4.17.5"] == (
        True,
        "Canary line 4.17 previously proved 4.17.5 in tag:v2",
    )
    assert found["4.17.4"] == (
        True,
        "Canary line 4.17 previously proved 4.17.5 in tag:v2",
    )
    assert found["4.17.6"][0] is False and "older than 4.17.6" in found["4.17.6"][1]
    assert found["4.16.4"][0] is False and "no Staging record" in found["4.16.4"][1]
    assert found["4.12.0"][0] is False and "no Canary serves" in found["4.12.0"][1]


@pytest.mark.parametrize(
    ("version", "inside"),
    [
        ("4.8.9", False),
        ("4.9.0", True),
        ("4.10.0", True),
        ("4.17.15", True),
        ("5.0.0", False),
        ("not-a-version", False),
    ],
)
def test_app_sdk_range_in_canary_lines(version: str, inside: bool) -> None:
    assert lines_mod.APP_SDK_RANGE == ("4.9.0", "5.0.0")
    assert lines_mod.in_app_sdk_range(version) is inside


def test_canary_lines_supports_major_line_v4(tmp_path: Path) -> None:
    """#2394: release_line: v4 accepts any 4.Y.Z tag without requiring a new stack."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_16\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4\n",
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
        "      todo_v4_16/app:\n"
        "        release_tag: v4.18.0\n",
        encoding="utf-8",
    )
    lines = canary_lines(tmp_path)
    assert len(lines) == 1
    assert lines[0].line == "4"
    assert lines[0].version == "4.18.0"
    assert lines[0].service == "todo_v4_16/app"


def test_sdk_pin_verdicts_major_line_v4_monotonic_downward_proof() -> None:
    """#2394: major release_line v4 proves any 4.x pin in APP_SDK_RANGE <= proved P."""
    v4_canary = CanaryLine(
        "4",
        "4.18.0",
        "todo_v4_16/app",
        "todo_v4_16",
        "todo_v4_16-app",
        "todo-v4-16-app-http",
        "todo-v4-16-app",
        "zitian.party",
    )
    records = [
        _record(
            "tag:v10",
            {
                "todo_v4_16/app:staging_gate#4.18.0": True,
                # A red check of the retired platform/todo slot in an old record never
                # revokes the v4 Canary proof.
                "platform/todo:staging_gate#4.16.4": False,
            },
        ),
    ]
    found = sdk_pin_verdicts(
        ["4.8.9", "4.9.0", "4.16.4", "4.17.15", "4.18.0", "4.18.1", "5.0.0"],
        records,
        (v4_canary,),
    )
    proved = (True, "Canary line 4 proved 4.18.0 in tag:v10")
    assert found["4.8.9"][0] is False
    assert found["4.9.0"] == proved
    assert found["4.16.4"] == proved
    assert found["4.17.15"] == proved
    assert found["4.18.0"] == proved
    assert found["4.18.1"][0] is False and "older than 4.18.1" in found["4.18.1"][1]
    assert found["5.0.0"][0] is False

    # A red v4 Canary at 4.18.0 does not block older proved 4.17.16.
    mixed_records = [
        _record("tag:v11", {"todo_v4_16/app:staging_gate#4.18.0": False}),
        _record("tag:v10", {"todo_v4_16/app:staging_gate#4.17.16": True}),
    ]
    mixed = sdk_pin_verdicts(
        ["4.17.15", "4.17.16", "4.18.0"], mixed_records, (v4_canary,)
    )
    assert mixed["4.17.15"][0] is True
    assert mixed["4.17.16"][0] is True
    assert mixed["4.18.0"][0] is False


def test_app_patch_pin_passes_when_canary_proved_patch_and_uv_lock_stays_on_line_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invariant 4: an App pinning 4.99.2 passes when Canary proved 4.99.2 while uv.lock is 4.99.0."""
    from common.deploy import app_pin_check, reconcile_iac_inputs

    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        _apps_yaml(("todo_v4_99", "4.99")), encoding="utf-8"
    )
    (harness / "repos.yaml").write_text(
        _repos_yaml(("todo_v4_99", "4.99.2")), encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "infra2-sdk"\nversion = "4.99.0"\n',
        encoding="utf-8",
    )

    lines = canary_lines(tmp_path)
    records = [_record("tag:v9", {"todo_v4_99/app:staging_gate#4.99.2": True})]
    verdicts = sdk_pin_verdicts(["4.99.2", "4.100.0"], records, lines)
    assert verdicts["4.99.2"] == (True, "Canary line 4.99 proved 4.99.2 in tag:v9")
    assert verdicts["4.100.0"][0] is False

    monkeypatch.setattr(
        reconcile_iac_inputs,
        "locked_sdk_version_for_app_ref",
        lambda *_a, **_kw: "4.99.2",
    )
    monkeypatch.setattr(
        reconcile_iac_inputs,
        "read_sdk_pin_verdicts",
        lambda versions, **_kw: sdk_pin_verdicts(versions, records, lines),
    )
    refusals, unread = app_pin_check.check_pins(
        {"finance_report/app": "v0.9.1"},
        root=tmp_path,
        on_main=lambda *_a, **_kw: None,
        preview_verified=lambda *_a, **_kw: None,
        schema_problem=lambda *_a: "",
        hooks_problem=lambda *_a: "",
    )
    assert refusals == []
    assert unread == []


def test_repo_dual_canary_lines_4_16_and_4_17_resolve_independently() -> None:
    """Repo config runs both v4.16 (todo_v4_16) and v4.17 (todo_v4_17) Canaries in parallel."""
    from common.deploy.canary_lines import canary_line_for_version

    lines = canary_lines()
    by_line = {line.line: line for line in lines}
    assert by_line["4.16"].service == "todo_v4_16/app"
    v16 = by_line["4.16"].version
    assert v16.startswith("4.16.")
    assert by_line["4.17"].service == "todo_v4_17/app"
    v17 = by_line["4.17"].version
    assert v17.startswith("4.17.")

    assert canary_line_for_version("4.16.0", lines) == by_line["4.16"]
    assert canary_line_for_version(v17, lines) == by_line["4.17"]

    records = [
        _record(
            "tag:v4.10.99",
            {
                f"todo_v4_16/app:staging_gate#{v16}": True,
                f"todo_v4_17/app:staging_gate#{v17}": False,
            },
        ),
    ]
    verdicts = sdk_pin_verdicts(["4.16.0", v17], records, lines)
    assert verdicts["4.16.0"][0] is True
    assert verdicts[v17][0] is False


def test_canary_lines_rejects_more_than_max_canary_lines(tmp_path: Path) -> None:
    """MAX_CANARY_LINES caps active Canary lines to prevent unbounded slot sprawl."""
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        + "".join(
            f"  - id: todo_v4_{n}\n"
            f"    repository: infra2-sdk\n"
            f"    path: canary/todo\n"
            f"    stores: {{postgres: shared, redis: shared}}\n"
            f"    images: [infra2-canary-todo]\n"
            f"    release_line: v4.{n}\n"
            for n in (16, 17, 18, 19)
        ),
        encoding="utf-8",
    )
    (tmp_path / "harness" / "repos.yaml").write_text(
        "repositories:\n  - id: infra2-sdk\n    app_releases:\n"
        + "".join(
            f"      todo_v4_{n}/app:\n        release_tag: v4.{n}.0\n"
            for n in (16, 17, 18, 19)
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="MAX_CANARY_LINES=3"):
        canary_lines(tmp_path)
