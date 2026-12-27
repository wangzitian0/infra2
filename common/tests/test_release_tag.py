"""The release tag tool (#1644 Q3, #2188): a tag on ``origin/main`` at a D3 Staging trigger, at most one per ``MIN_INTERVAL``."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone

import pytest

from common.deploy import release_tag
from common.deploy.release_tag import Tag, Waiting

MAIN = "a" * 40
OLD = "b" * 40
TAG_OBJECT = "d" * 40
TAGS = {"v3.2.9": Tag("c" * 40, "c" * 40), "v3.2.59": Tag(TAG_OBJECT, OLD)}
MADE = datetime(2026, 11, 27, 8, 13, 13, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 27, 8, 17, tzinfo=timezone.utc)
LATER = datetime(2026, 11, 27, 8, 43, 13, tzinfo=timezone.utc)
COMMITTED = datetime(2026, 11, 27, 7, 50, tzinfo=timezone.utc)
DUE = Waiting(4, COMMITTED, "infra2 4")


def _made(name: str) -> datetime:
    assert name == "v3.2.59"
    return MADE


def test_a_tag_waits_30_minutes_after_the_newest_tag() -> None:
    """Release v3.2.60 was made 4 minutes after v3.2.59 and got the verdict of that train."""

    def unread(_name: str) -> Waiting:
        raise AssertionError("the pull requests are read only after MIN_INTERVAL")

    decision = release_tag.decide(MAIN, TAGS, _made, NOW, unread)
    assert decision == release_tag.Decision(
        "wait",
        "v3.2.59 was made at 2026-11-27T08:13Z; the next tag is free at 2026-11-27T08:43Z",
    )
    cut = release_tag.decide(MAIN, TAGS, _made, LATER, lambda _name: DUE)
    assert (cut.action, cut.tag, cut.sha) == ("cut", "v3.2.60", MAIN)


@pytest.mark.parametrize(
    ("prs", "oldest", "action"),
    [
        (3, datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc), "hold"),  # 3.7 h
        (4, datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc), "cut"),
        (1, datetime(2026, 11, 27, 4, 43, tzinfo=timezone.utc), "cut"),  # 4.0 h
    ],
)
def test_a_tag_is_cut_only_at_a_d3_staging_trigger(prs, oldest, action) -> None:
    """Tags v3.2.124 and v3.2.125 each carried one infra2 commit and one App pull request."""
    batch = Waiting(prs, oldest, f"infra2 {prs}")
    decision = release_tag.decide(MAIN, TAGS, _made, LATER, lambda _name: batch)
    assert decision.action == action
    assert decision.reason.startswith(
        f"{prs} merged PRs wait after v3.2.59 (trigger 4), the oldest"
    )


def test_the_waiting_prs_add_the_app_commits_of_each_changed_pin(
    tmp_path, monkeypatch
) -> None:
    """An App pin that moves adds the App commits between its two release tags."""
    monkeypatch.setattr(release_tag, "canary_lines", lambda *_args, **_kwargs: ())
    pins = {
        "BASE": "  - id: truealpha\n    role: external-application\n    release_tag: v0.3.48\n",
        MAIN: "  - id: truealpha\n    role: external-application\n    release_tag: v0.3.50\n",
    }
    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        out = ""
        if argv[:2] == ["gh", "api"] and "{owner}/{repo}" in argv[2]:
            out = '[2, ["2026-11-27T07:50:00Z", "2026-11-27T08:30:00Z"]]'
        elif argv[:2] == ["gh", "api"]:
            out = '[3, ["2026-11-26T01:00:00Z"]]'
        elif argv[1] == "show":
            out = "repositories:\n" + pins[argv[2].split(":")[0]]
        return subprocess.CompletedProcess(argv, 0, out, "")

    batch = release_tag.waiting_prs("BASE", MAIN, tmp_path, runner)
    assert batch == Waiting(5, COMMITTED, "infra2 2, truealpha/app v0.3.48..v0.3.50 3")
    assert [
        "gh",
        "api",
        "repos/wangzitian0/truealpha/compare/v0.3.48...v0.3.50",
    ] == calls[-1][:3]

    def unreadable(argv, **kwargs):
        if argv[1] == "show":
            return subprocess.CompletedProcess(argv, 128, "", "missing object")
        return runner(argv, **kwargs)

    with pytest.raises(RuntimeError, match="git show failed"):
        release_tag.waiting_prs("BASE", MAIN, tmp_path, unreadable)


def _commit_pins(root, pins: dict[str, str]) -> str:
    """Commit the App table and the release pins of ``pins`` in ``root``; return the commit."""
    rows, releases = "apps:\n", ""
    for app, tag in pins.items():
        if app != "truealpha":
            rows += (
                f"  - id: {app}\n    repository: infra2-sdk\n    path: canary/todo\n"
                "    stores: {postgres: shared, redis: shared}\n"
                f"    images: [infra2-canary-todo]\n    release_line: v{tag[1:].rsplit('.', 1)[0]}\n"
            )
            releases += f"      {app}/app:\n        release_tag: {tag}\n"
    repos = (
        f"repositories:\n  - id: infra2-sdk\n    app_releases:\n{releases}"
        "  - id: truealpha\n    role: external-application\n"
        f"    release_tag: {pins['truealpha']}\n"
    )
    (root / "harness").mkdir(exist_ok=True)
    (root / "harness/apps.yaml").write_text(rows, encoding="utf-8")
    (root / "harness/repos.yaml").write_text(repos, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for argv in (["add", "harness"], ["commit", "--no-gpg-sign", "-qm", "pins"]):
        subprocess.run([*git, *argv], cwd=root, check=True)
    head = ["git", "rev-parse", "HEAD"]
    return subprocess.run(
        head, cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    ("moved", "action", "named"),
    [
        ({"todo_v9_1": "v9.1.5"}, "cut", "todo_v9_1/app v9.1.4..v9.1.5"),
        ({"todo_v9_2": "v9.2.0"}, "cut", "todo_v9_2/app (new)..v9.2.0"),
        ({"truealpha": "v0.3.50"}, "hold", ""),
    ],
)
def test_a_changed_canary_pin_is_a_staging_trigger(
    tmp_path, moved, action, named
) -> None:
    """The business Apps wait for the Canary proof of a new infra2-sdk version, not 4 hours."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    before = {"todo_v9_1": "v9.1.4", "truealpha": "v0.3.48"}
    base = _commit_pins(tmp_path, before)
    head = _commit_pins(tmp_path, before | moved)

    def runner(argv, **kwargs):
        if argv[0] == "gh":
            out = '[1, ["2026-11-27T08:30:00Z"]]'
        elif argv[1] == "fetch":  # the test repository has no origin
            out = ""
        else:
            return subprocess.run(argv, check=False, **kwargs)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def waiting(_name: str) -> Waiting:
        return release_tag.waiting_prs(base, head, tmp_path, runner)

    decision = release_tag.decide(head, TAGS, _made, LATER, waiting)
    assert decision.action == action
    assert named in decision.reason
    assert ("a Canary pin changed" in decision.reason) is bool(named)
    early = release_tag.decide(head, TAGS, _made, NOW, waiting)
    assert early.action == "wait"


def test_an_unreadable_canary_table_leaves_the_count_and_age_triggers(tmp_path) -> None:
    """A broken ``harness/apps.yaml`` at the head must not hold a batch that is due."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    pins = {"todo_v9_1": "v9.1.4", "truealpha": "v0.3.48"}
    base = _commit_pins(tmp_path, pins)
    (tmp_path / "harness/apps.yaml").write_text("not a mapping", encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for argv in (["add", "harness"], ["commit", "--no-gpg-sign", "-qm", "broken"]):
        subprocess.run([*git, *argv], cwd=tmp_path, check=True)

    def runner(argv, **kwargs):
        if argv[0] == "gh":
            out = '[9, ["2026-11-27T08:30:00Z"]]'
        elif argv[1] == "fetch":  # the test repository has no origin
            out = ""
        else:
            return subprocess.run(argv, check=False, **kwargs)
        return subprocess.CompletedProcess(argv, 0, out, "")

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert base != head
    batch = release_tag.waiting_prs(base, head, tmp_path, runner)
    assert batch.canary == ""
    decision = release_tag.decide(head, TAGS, _made, LATER, lambda _name: batch)
    assert decision.action == "cut"


def test_no_tag_and_no_time_read_when_the_newest_tag_is_the_head_of_main() -> None:
    def unread(_name: str):
        raise AssertionError("the tag time is not needed")

    decision = release_tag.decide(OLD, TAGS, unread, NOW, unread)
    assert decision == release_tag.Decision(
        "none", "v3.2.59 is the head of origin/main"
    )


class _Git:
    """Answer the read commands of the tool; record each command that changes a ref."""

    def __init__(
        self, *, fail: str = "", annotated: bool = True, made: datetime | None = None
    ) -> None:
        self.fail, self.annotated, self.made = fail, annotated, made
        self.read: list[list[str]] = []
        self.commands: list[list[str]] = []
        self.cwds: set[object] = set()

    def __call__(self, argv, **kwargs):
        assert argv[0] == "git" and kwargs.get("timeout")
        self.cwds.add(kwargs.get("cwd"))
        out, code = "", 1 if argv[1] == self.fail else 0
        if argv[1] == "ls-remote":
            # v3.2.59 is an annotated tag: its commit is on the peeled row.
            out = (
                f"{MAIN}\trefs/heads/main\n"
                f"{TAG_OBJECT}\trefs/tags/v3.2.59\n"
                f"{OLD}\trefs/tags/v3.2.59^{{}}\n"
                f"{MAIN}\trefs/tags/v4.14.2-canary\n"
            )
        elif argv[1] == "cat-file":
            stamp = int((self.made or MADE).timestamp())
            if argv[-1] == TAG_OBJECT and self.annotated:
                out = (
                    f"object {OLD}\ntype commit\ntag v3.2.59\n"
                    f"tagger t t <t@example.com> {stamp} +0800\n\nRelease\n"
                )
            else:
                # A commit: the author time is another time and is not the answer.
                out = (
                    f"tree {'e' * 40}\nparent {'f' * 40}\n"
                    f"author a a <a@example.com> 1700000000 +0000\n"
                    f"committer c c <c@example.com> {int(COMMITTED.timestamp())} +0000\n"
                    f"gpgsig -----BEGIN\n\ncommitter x <x@example.com> 1 +0000\n"
                )
        if argv[1] in ("ls-remote", "cat-file") or (
            argv[1] == "fetch" and argv[-1].startswith("refs/tags/")
        ):
            self.read.append(argv)
        else:
            self.commands.append(argv)
        return subprocess.CompletedProcess(argv, code, out, "refused" if code else "")


def _main(git: _Git, tmp_path, *argv: str, now: datetime = LATER) -> int:
    return release_tag.main(
        list(argv), root=tmp_path, runner=git, now=lambda: now, waiting=lambda *_: DUE
    )


def test_the_tool_reads_origin_with_git_and_the_time_of_the_tag_object(
    tmp_path, capsys
) -> None:
    git = _Git()
    assert _main(git, tmp_path) == 0
    assert git.read == [
        ["git", "ls-remote", "origin", "refs/heads/main", "refs/tags/v*"],
        ["git", "fetch", "--quiet", "--no-tags", "origin", "refs/tags/v3.2.59"],
        ["git", "cat-file", "-p", TAG_OBJECT],
    ]
    assert git.commands == []
    assert git.cwds == {tmp_path}
    assert "release tag: cut v3.2.60 at aaaaaaaa" in capsys.readouterr().out
    assert release_tag.remote_refs(tmp_path, git) == (
        MAIN,
        {"v3.2.59": Tag(TAG_OBJECT, OLD)},
    )


def test_a_lightweight_tag_uses_the_committer_time_of_its_commit(tmp_path) -> None:
    git = _Git(annotated=False)
    light = Tag(OLD, OLD)
    assert release_tag.tag_time("v3.2.59", light, tmp_path, git, LATER) == COMMITTED


def test_a_tagger_time_in_the_future_uses_the_commit_time(tmp_path) -> None:
    """A wrong clock on the tagging machine must not hold each later tag for days."""
    ahead = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
    tag = TAGS["v3.2.59"]
    late = _Git(made=ahead)
    assert release_tag.tag_time("v3.2.59", tag, tmp_path, late, LATER) == COMMITTED
    assert release_tag.tag_time("v3.2.59", tag, tmp_path, _Git(), LATER) == MADE


def test_push_tags_the_commit_of_origin_main(tmp_path, capsys) -> None:
    git = _Git()
    assert _main(git, tmp_path, "--push", "-m", "Release notes") == 0
    assert git.commands == [
        ["git", "fetch", "--quiet", "--no-tags", "origin", MAIN],
        ["git", "tag", "-a", "v3.2.60", "-m", "Release notes", MAIN],
        ["git", "push", "origin", "refs/tags/v3.2.60"],
    ]
    assert git.cwds == {tmp_path}
    assert "release tag: pushed v3.2.60 at aaaaaaaa" in capsys.readouterr().out


def test_wait_exits_3_and_pushes_nothing(tmp_path, capsys) -> None:
    git = _Git()
    assert _main(git, tmp_path, "--push", now=NOW) == 3
    assert git.commands == []
    assert "release tag: wait: v3.2.59 was made at" in capsys.readouterr().out


def test_a_failed_push_exits_4_and_deletes_the_tag_of_this_run(
    tmp_path, capsys
) -> None:
    git = _Git(fail="push")
    assert _main(git, tmp_path, "--push") == 4
    assert git.commands[-1] == ["git", "tag", "-d", "v3.2.60"]
    out = capsys.readouterr().out
    assert "release tag: failed v3.2.60: git push failed: refused" in out
    assert "pushed" not in out


def test_a_failed_tag_deletes_no_tag(tmp_path, capsys) -> None:
    """The name exists in this checkout: this run made no tag, so it deletes none."""
    git = _Git(fail="tag")
    assert _main(git, tmp_path, "--push") == 4
    assert [argv[1] for argv in git.commands] == ["fetch", "tag"]
    assert "release tag: failed v3.2.60: git tag failed" in capsys.readouterr().out


def test_an_interrupt_in_the_push_deletes_the_tag_of_this_run(tmp_path) -> None:
    class _Interrupted(_Git):
        def __call__(self, argv, **kwargs):
            if argv[1] == "push":
                self.commands.append(argv)
                raise KeyboardInterrupt
            return super().__call__(argv, **kwargs)

    git = _Interrupted()
    with pytest.raises(KeyboardInterrupt):
        _main(git, tmp_path, "--push")
    assert git.commands[-1] == ["git", "tag", "-d", "v3.2.60"]
    # SIGTERM takes the same path: the handler of main() raises SystemExit.
    with pytest.raises(SystemExit) as stopped:
        release_tag._terminate(15, None)
    assert stopped.value.code == 143


@pytest.mark.parametrize("source", ["ls-remote", "cat-file"])
def test_an_unreadable_source_exits_4_and_pushes_nothing(
    tmp_path, capsys, source
) -> None:
    git = _Git(fail=source)
    assert _main(git, tmp_path, "--push") == 4
    assert git.commands == []
    assert f"release tag: unreadable: git {source} failed" in capsys.readouterr().out


def test_active_production_operation_holds_tag_cut_with_exit_3(
    tmp_path, capsys
) -> None:
    git = _Git()
    rc = release_tag.main(
        ["--push"],
        root=tmp_path,
        runner=git,
        now=lambda: LATER,
        waiting=lambda *_: DUE,
        prod_active=lambda: ([48245340181], ""),
    )
    assert rc == 3
    assert git.commands == []
    assert (
        "production operation in progress (run 48245340181)" in capsys.readouterr().out
    )

    err_rc = release_tag.main(
        ["--push"],
        root=tmp_path,
        runner=git,
        now=lambda: LATER,
        waiting=lambda *_: DUE,
        prod_active=lambda: ([], "gh api failed"),
    )
    assert err_rc == 4
    assert "prod check failed" in capsys.readouterr().out


def test_skip_if_prod_active_flag_uses_runner_and_handles_timeout(
    tmp_path, capsys
) -> None:
    import json
    from types import SimpleNamespace

    def active_runner(argv, **_kwargs):
        url = argv[2]
        if "runs?status=in_progress" in url:
            body = json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 999,
                            "display_title": "Reconcile IaC Inputs (PROD v3.2.1)",
                            "status": "in_progress",
                            "created_at": "2026-11-10T10:00:00Z",
                            "html_url": "https://github.com/o/r/actions/runs/999",
                        }
                    ]
                }
            )
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        if "runs/999/jobs" in url:
            body = json.dumps(
                {
                    "jobs": [
                        {
                            "name": "operation (deploy, smoke, marker)",
                            "status": "in_progress",
                        }
                    ]
                }
            )
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        raise AssertionError(f"unexpected call: {argv}")

    rc = release_tag.main(
        ["--skip-if-prod-active", "--push"],
        root=tmp_path,
        runner=active_runner,
        now=lambda: LATER,
        waiting=lambda *_: DUE,
    )
    assert rc == 3
    assert "production operation in progress (run 999)" in capsys.readouterr().out

    def raising_prod_active():
        raise subprocess.TimeoutExpired(["gh", "api"], 30)

    rc_exc = release_tag.main(
        ["--skip-if-prod-active"],
        root=tmp_path,
        runner=_Git(),
        now=lambda: LATER,
        waiting=lambda *_: DUE,
        prod_active=raising_prod_active,
    )
    assert rc_exc == 4
    assert "release tag: unreadable:" in capsys.readouterr().out


def _seed_repos_yaml(root) -> str:
    content = (
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    # comment kept\n"
        "    release_tag: v0.3.39\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.3.58\n"
    )
    path = root / "harness" / "repos.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return content


def test_revert_app_pins_refuses_tag_without_production_marker(
    tmp_path, capsys
) -> None:
    _seed_repos_yaml(tmp_path)

    def runner(argv, **_kwargs):
        assert argv[:3] == ["git", "ls-remote", "origin"]
        return subprocess.CompletedProcess(
            argv,
            0,
            f"{TAG_OBJECT}\trefs/tags/v4.10.14\n{OLD}\trefs/tags/v4.10.14^{{}}\n",
            "",
        )

    rc = release_tag.main(["--revert-to", "v4.10.14"], root=tmp_path, runner=runner)
    assert rc == 4
    assert "lacks refs/tags/production/v4.10.14" in capsys.readouterr().out


def test_revert_app_pins_dry_run_and_write_preserves_comments(tmp_path, capsys) -> None:
    original = _seed_repos_yaml(tmp_path)
    target_yaml = (
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.3.35\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.3.56\n"
    )

    def runner(argv, **_kwargs):
        if argv[1] == "ls-remote":
            return subprocess.CompletedProcess(
                argv,
                0,
                (
                    f"{TAG_OBJECT}\trefs/tags/v4.10.6\n"
                    f"{OLD}\trefs/tags/v4.10.6^{{}}\n"
                    f"{OLD}\trefs/tags/production/v4.10.6\n"
                ),
                "",
            )
        if argv[1] == "fetch":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1] == "show":
            assert argv[2] == f"{OLD}:harness/repos.yaml"
            return subprocess.CompletedProcess(argv, 0, target_yaml, "")
        raise AssertionError(f"unexpected git call: {argv}")

    rc_dry = release_tag.main(["--revert-to", "v4.10.6"], root=tmp_path, runner=runner)
    assert rc_dry == 0
    dry_out = capsys.readouterr().out
    assert "revert-plan to v4.10.6" in dry_out
    assert "finance_report/app v0.3.39 -> v0.3.35" in dry_out
    assert (tmp_path / "harness/repos.yaml").read_text(encoding="utf-8") == original

    rc_write = release_tag.main(
        ["--revert-to", "v4.10.6", "--write"], root=tmp_path, runner=runner
    )
    assert rc_write == 0
    write_out = capsys.readouterr().out
    assert "reverted harness/repos.yaml to v4.10.6" in write_out
    updated = (tmp_path / "harness/repos.yaml").read_text(encoding="utf-8")
    assert "# comment kept" in updated
    assert "release_tag: v0.3.35" in updated
    assert "release_tag: v0.3.56" in updated
