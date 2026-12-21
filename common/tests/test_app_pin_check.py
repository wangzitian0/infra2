"""The App pin check of a pull request (#1644 Q2): the train ``pre`` checks, before the merge."""

from __future__ import annotations

import subprocess
from unittest.mock import create_autospec

import pytest

from common.deploy import app_pin_check, preflight, reconcile_iac_inputs
from common.deploy.reconcile_iac_inputs import (
    UnverifiedPreviewError,
    UnverifiedSdkError,
)

REPOS_YAML = """\
repositories:
  - id: finance-report
    role: external-application
    release_tag: {fr}
  - id: truealpha
    role: external-application
    release_tag: {ta}
"""


def _git(root, *argv: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *argv],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture
def checkout(tmp_path):
    """A repository whose base commit holds the tags fr-1 and ta-1, with ta-2 in the work tree."""
    harness = tmp_path / "harness"
    harness.mkdir()
    _git(tmp_path, "init", "-q")
    (harness / "repos.yaml").write_text(REPOS_YAML.format(fr="fr-1", ta="ta-1"))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    (harness / "repos.yaml").write_text(REPOS_YAML.format(fr="fr-1", ta="ta-2"))
    return tmp_path


@pytest.fixture
def train(monkeypatch):
    """Record the calls to the two functions that the train ``pre`` phase calls."""
    calls: list[object] = []
    answers: dict[str, BaseException] = {}

    def on_main(tag, deploy_type, *, service, **_kwargs):
        calls.append((service, tag, deploy_type))
        if "on_main" in answers:
            raise answers["on_main"]

    def sdk_verified(pins, *, repo_root, **_kwargs):
        calls.append(list(pins))
        if "sdk" in answers:
            raise answers["sdk"]

    def preview_verified(pins, *, repo_root, **_kwargs):
        calls.append(("preview", list(pins)))
        if "preview" in answers:
            raise answers["preview"]

    def schema_problem(service, tag):
        calls.append(("schema", service, tag))
        if "schema_unread" in answers:
            raise answers["schema_unread"]
        return str(answers.get("schema", ""))

    def hooks_problem(service, tag):
        calls.append(("hooks", service, tag))
        if "hooks_unread" in answers:
            raise answers["hooks_unread"]
        return str(answers.get("hooks", ""))

    # autospec: a call that the real signature refuses raises TypeError here too.
    monkeypatch.setattr(app_pin_check, "schema_check_problem", schema_problem)
    monkeypatch.setattr(app_pin_check, "hooks_manifest_problem", hooks_problem)
    for module, name, fake in (
        (preflight, "assert_app_version_ref_on_main", on_main),
        (reconcile_iac_inputs, "assert_app_sdk_versions_verified", sdk_verified),
        (reconcile_iac_inputs, "assert_app_preview_verified", preview_verified),
    ):
        monkeypatch.setattr(
            module, name, create_autospec(getattr(module, name), side_effect=fake)
        )
    return calls, answers


def test_each_moved_pin_goes_to_the_train_checks(checkout, train, capsys) -> None:
    calls, _ = train
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 0
    assert calls == [
        ("truealpha/app", "ta-2", "staging"),
        ("schema", "truealpha/app", "ta-2"),
        ("hooks", "truealpha/app", "ta-2"),
        [("truealpha/app", "ta-2")],
        ("preview", [("truealpha/app", "ta-2")]),
    ]
    assert "app pin check: ok (truealpha/app@ta-2)" in capsys.readouterr().out


def test_no_moved_pin_calls_no_train_check(checkout, train, capsys) -> None:
    calls, _ = train
    _git(checkout, "commit", "-qam", "move the tag")
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 0
    assert calls == []
    assert "app pin check: ok, no App pin moves" in capsys.readouterr().out


def test_an_unreadable_base_is_an_error_and_not_no_pin_moved(checkout, capsys) -> None:
    assert app_pin_check.main(["--base", "no-such-commit"], root=checkout) == 1
    assert "not readable at 'no-such-commit'" in capsys.readouterr().out


def test_an_sdk_with_no_canary_pass_fails_before_the_merge(
    checkout, train, capsys
) -> None:
    """Release v3.2.64: the train refused truealpha/app in ``pre`` for this fact."""
    train[1]["sdk"] = UnverifiedSdkError("truealpha/app@ta-2 has no Canary pass")
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    out = capsys.readouterr().out
    assert "the Staging train refuses this pin: truealpha/app@ta-2 has no" in out
    assert app_pin_check.CANARY_FIRST in out


def test_a_schema_check_the_staging_gate_refuses_fails_before_the_merge(
    checkout, train, capsys
) -> None:
    """Release v0.3.65 of truealpha: ``image_repository`` was empty, and the train found it in
    ``staging.operation`` (v4.10.36). The pull request that moves the pin finds it first."""
    train[1]["schema"] = (
        "truealpha/app: runtime-hooks.manifest.json schema_check.image_repository "
        "must be a non-empty string"
    )
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    out = capsys.readouterr().out
    assert (
        "the Staging train refuses this pin: truealpha/app@ta-2: truealpha/app: "
        "runtime-hooks.manifest.json schema_check.image_repository" in out
    )


def test_an_unreadable_manifest_is_unread_and_not_a_refusal(
    checkout, train, capsys
) -> None:
    train[1]["schema_unread"] = OSError("raw.githubusercontent.com is not reachable")
    assert (
        app_pin_check.main(
            ["--base", "HEAD"], root=checkout, max_attempts=1, sleep=lambda _s: None
        )
        == 1
    )
    out = capsys.readouterr().out
    assert "a source is not readable: truealpha/app@ta-2 manifest: OSError" in out
    assert "refuses this pin" not in out


def test_the_default_schema_check_reads_the_file_at_the_commit_of_the_tag(
    monkeypatch,
) -> None:
    """The default resolves the tag to its commit, then reads the manifest of that commit."""
    from common.deploy import git_refs, schema_gate

    monkeypatch.setattr(
        git_refs, "resolve_to_sha", lambda tag, *, repo, **_kw: f"{tag}|{repo}"
    )
    seen: list[tuple[str, str]] = []

    def problem(service, sha, **_kw):
        seen.append((service, sha))
        return "empty"

    monkeypatch.setattr(schema_gate, "declared_schema_check_problem", problem)
    assert app_pin_check.schema_check_problem("truealpha/app", "ta-2") == "empty"
    assert seen == [
        ("truealpha/app", "ta-2|https://github.com/wangzitian0/truealpha.git")
    ]
    # No registered repository: the gate raises for it too, so the door does not pass it.
    with pytest.raises(ValueError, match="no source repository is registered"):
        app_pin_check.schema_check_problem("no-such/app", "ta-2")


def test_a_hooks_manifest_that_the_staging_audit_refuses_fails_the_pin(
    checkout, train, capsys
) -> None:
    """The cell of a slot with no check fails ``staging.operation``; here it fails the pull
    request that moves the pin (#2519 slice 2.2)."""
    _, answers = train
    answers["hooks"] = (
        "truealpha/app: no check runs in cell 'staging.post' (slot 'staging_gate')"
    )
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    assert (
        "refuses this pin: truealpha/app@ta-2: truealpha/app: no check runs in cell"
        in capsys.readouterr().out
    )


def test_an_unreadable_hooks_manifest_is_not_a_verdict(checkout, train, capsys) -> None:
    _, answers = train
    answers["hooks_unread"] = RuntimeError("failed to fetch hooks manifest")
    assert (
        app_pin_check.main(["--base", "HEAD"], root=checkout, sleep=lambda _s: None)
        == 1
    )
    out = capsys.readouterr().out
    assert (
        "a source is not readable: truealpha/app@ta-2 hooks manifest: RuntimeError"
        in out
    )
    assert "refuses this pin" not in out


@pytest.mark.parametrize(
    ("audit", "verdict"),
    [
        ({"ok": True, "services": {"a/app": {"ok": True}}, "errors": []}, ""),
        (
            {
                "ok": False,
                "services": {"a/app": {"ok": False}},
                "errors": ["a/app: unsupplied required_env 'X'"],
            },
            "a/app: unsupplied required_env 'X'",
        ),
    ],
)
def test_the_default_hooks_check_is_the_names_audit_of_the_staging_operation(
    monkeypatch, audit, verdict
) -> None:
    seen: list[dict] = []

    def fake_audit(*_a, **kw):
        seen.append(kw)
        return audit

    monkeypatch.setattr(reconcile_iac_inputs, "audit_app_hooks", fake_audit)
    assert app_pin_check.hooks_manifest_problem("a/app", "v1") == verdict
    # names mode: no ambient env, the pin is the one that this pull request moves
    assert seen == [{"services": ["a/app"], "pinned_tags": {"a/app": "v1"}}]


@pytest.mark.parametrize(
    "audit",
    [
        {
            "ok": False,
            "services": {"a/app": {"ok": False, "error": "x"}},
            "errors": [
                "a/app: failed to fetch hooks manifest runtime-hooks.manifest.json: 502"
            ],
        },
        {
            "ok": False,
            "services": {"a/app": {"ok": False}},
            "errors": ["a/app: git ls-remote failed for https://github.com/x/y.git"],
        },
        {"ok": False, "services": {}, "errors": []},
    ],
)
def test_a_hooks_audit_that_could_not_read_gives_no_verdict(monkeypatch, audit) -> None:
    monkeypatch.setattr(
        reconcile_iac_inputs, "audit_app_hooks", lambda *_a, **_k: audit
    )
    with pytest.raises(RuntimeError):
        app_pin_check.hooks_manifest_problem("a/app", "v1")


def test_a_tag_that_is_off_the_app_main_fails(checkout, train, capsys) -> None:
    train[1]["on_main"] = ValueError("version_ref 'ta-2' is not on main")
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    assert (
        "refuses this pin: truealpha/app@ta-2: version_ref" in capsys.readouterr().out
    )


def test_a_checkout_with_no_release_tag_fails_and_is_not_skipped(
    checkout, train, capsys
) -> None:
    """A step with a shallow checkout must fail: a skip would pass each pin (#2276)."""
    from common.deploy.canary_lines import NoReleaseTagError

    train[1]["sdk"] = NoReleaseTagError("this checkout holds no infra2 release tag")
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    out = capsys.readouterr().out
    assert "holds no infra2 release tag" in out
    assert "SKIPPED" not in out
    assert app_pin_check.TRAIN_REFUSES not in out


@pytest.mark.parametrize(
    ("check", "error"),
    [
        ("sdk", RuntimeError("stage_records: the artifact listing is unread")),
        ("sdk", ValueError("failed to fetch the lock of truealpha/app")),
        ("sdk", OSError("network is unreachable")),
        ("on_main", RuntimeError("the GitHub compare API failed")),
        ("preview", RuntimeError("preview artifacts unreadable")),
    ],
)
def test_an_unreadable_source_retries_then_fails_closed(
    checkout, train, capsys, check, error
) -> None:
    """#2376: unreadable sources retry boundedly and fail closed with exit 1."""
    calls, answers = train
    answers[check] = error
    sleeps: list[float] = []
    assert (
        app_pin_check.main(["--base", "HEAD"], root=checkout, sleep=sleeps.append) == 1
    )
    out = capsys.readouterr().out
    assert "::error::app pin check: failed, a source is not readable:" in out
    assert str(error) in out
    assert "SKIPPED" not in out
    assert "app pin check: ok" not in out
    assert len(sleeps) == app_pin_check.MAX_READ_ATTEMPTS - 1


def test_transient_unreadable_source_recovers_on_retry(
    checkout, monkeypatch, capsys
) -> None:
    """A transient API error recovers within the bounded retry window and passes."""
    attempts = {"on_main": 0}

    def flaky_on_main(tag, deploy_type, *, service, **_kwargs):
        attempts["on_main"] += 1
        if attempts["on_main"] == 1:
            raise RuntimeError("transient 502")

    monkeypatch.setattr(preflight, "assert_app_version_ref_on_main", flaky_on_main)
    monkeypatch.setattr(app_pin_check, "schema_check_problem", lambda *_a: "")
    monkeypatch.setattr(app_pin_check, "hooks_manifest_problem", lambda *_a: "")
    monkeypatch.setattr(
        reconcile_iac_inputs,
        "assert_app_sdk_versions_verified",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        reconcile_iac_inputs,
        "assert_app_preview_verified",
        lambda *_a, **_k: None,
    )
    sleeps: list[float] = []
    assert (
        app_pin_check.main(["--base", "HEAD"], root=checkout, sleep=sleeps.append) == 0
    )
    assert attempts["on_main"] == 2
    assert sleeps == [app_pin_check.RETRY_BACKOFF_SECONDS]
    assert "app pin check: ok (truealpha/app@ta-2)" in capsys.readouterr().out


def test_an_unverified_preview_fails_before_the_merge(checkout, train, capsys) -> None:
    """#2464: non-canary pin with failed preview.runtime is refused before merge."""
    train[1]["preview"] = UnverifiedPreviewError("truealpha/app@ta-2 preview failed")
    assert app_pin_check.main(["--base", "HEAD"], root=checkout) == 1
    out = capsys.readouterr().out
    assert (
        "the Staging train refuses this pin: truealpha/app@ta-2 preview failed" in out
    )


def test_canary_pin_is_exempt_from_preview_gate_without_github_token(
    tmp_path, monkeypatch
) -> None:
    """#2464: Canary todo_v4_16/app bypasses preview.runtime gate even without GITHUB_TOKEN."""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_16\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.16\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    reconcile_iac_inputs.assert_app_preview_verified(
        [("todo_v4_16/app", "v4.16.6")], repo_root=tmp_path
    )
