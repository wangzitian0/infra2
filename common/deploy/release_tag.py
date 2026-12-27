"""Cut the next infra2 release tag on ``origin/main`` at a D3 Staging trigger or a Canary pin change.

A release tag starts the Staging train. On 2026-11-27 the repository got 23 release tags in
9.5 hours, one tag after each fix. Tag v3.2.60 was made 4 minutes after v3.2.59, waited
behind it, and was refused for the red Canary check of v3.2.59. This tool cuts no tag:

* when the newest release tag is the head of ``origin/main``;
* within ``MIN_INTERVAL`` after the newest release tag was made;
* while no Staging trigger of Standing decisions D3 (Workspace tier) holds and no Canary pin
  changed (``hold``).

The D3 Staging trigger: ``STAGING_TAG_PRS`` merged pull requests wait after the newest release
tag, or the oldest of them waited ``STAGING_TAG_AGE_HOURS`` (``common/core/constants.py``). The
pull requests that wait are the commits of this repository after the newest tag (a squash
merge is one commit), plus the commits of each App repository between the two App release tags that
those commits pin in ``harness/repos.yaml``. The age is the time since the oldest commit of
this repository reached ``origin/main``: an App pull request waits for this train only from
the merge of its pin.

A Canary pin that changed since the newest release tag cuts the tag after ``MIN_INTERVAL``,
whatever the count and the age: the business Apps wait for the Canary proof of that infra2-sdk
version (``canary_lines.sdk_pin_verdicts``). The Canaries are the rows of ``harness/apps.yaml``
with a ``release_line``; their pins are in ``harness/repos.yaml``.

The longest tag train of that day took 26 minutes (v3.2.62). A train that takes more than
``MIN_INTERVAL`` makes the next tag wait behind it in the concurrency group of the train
workflow. The pull requests that merge within ``MIN_INTERVAL`` ride one tag.

By default, the tool reads git and the compare API of GitHub without listing workflow runs
(#970, #1646, ``test_guard_lists_no_runs``). When ``--skip-if-prod-active`` is passed, it
queries ``common.core.harness.prod_queue.has_active_production_operation`` so automated Staging
tag cuts hold while a Production ``operation`` job holds the shared host. It does not inspect
a dispatch replay; the concurrency group of the train workflow puts a tag behind that run.

Without ``--push`` the tool prints the decision and changes nothing. Exit code 0: ``cut`` or
``none``. Exit code 3: ``wait`` or ``hold``. Exit code 4: a source is not readable, or the tag or the
push failed.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.core.constants import (
    APP_SOURCES,
    HARNESS_REPOS_YAML,
    REPO_ROOT,
    STAGING_TAG_AGE_HOURS,
    STAGING_TAG_PRS,
    parse_repos_yaml_release_tags,
)
from common.core.harness.prod_queue import has_active_production_operation
from common.deploy.canary_lines import canary_lines
from common.deploy.release_markers import RELEASE_TAG_RE, version_key
from common.deploy.train_queue import compare_commits_gh, summarize_queue

MIN_INTERVAL = timedelta(minutes=30)
#: A tagger time later than the local clock by more than this is a wrong clock.
CLOCK_SKEW = timedelta(minutes=5)
ORIGIN = "origin"
#: ``wait`` and ``hold`` exit 3: an uncaught exception exits 1, and it must not read as "no tag due".
EXIT_OK, EXIT_WAIT, EXIT_UNREADABLE = 0, 3, 4

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Decision:
    """``action`` is ``cut``, ``wait``, ``hold`` or ``none``; ``tag`` and ``sha`` are set for ``cut``."""

    action: str
    reason: str
    tag: str = ""
    sha: str = ""


@dataclass(frozen=True)
class Tag:
    """A release tag of ``origin``: its own object and the commit that it names."""

    obj: str
    commit: str


@dataclass(frozen=True)
class Waiting:
    """The merged pull requests that ride the next tag, and when the oldest reached ``main``.

    ``canary`` names the Canary pins that changed since the newest release tag.
    """

    prs: int
    oldest: datetime | None
    detail: str
    canary: str = ""


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _git(runner: Runner, root: Path, *argv: str, timeout: int = 60) -> str:
    """The stdout of one git command. ``RuntimeError`` on a non-zero exit."""
    done = runner(
        ["git", *argv], cwd=root, capture_output=True, text=True, timeout=timeout
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {argv[0]} failed: {(done.stderr or '').strip()}")
    return done.stdout or ""


def decide(
    main_sha: str,
    tags: Mapping[str, Tag],
    made_at: Callable[[str], datetime],
    now: datetime,
    waiting: Callable[[str], Waiting],
) -> Decision:
    """The decision from the head of ``origin/main`` and the release tags of ``origin``.

    ``made_at`` gives the time when a tag was made, and ``waiting`` gives the pull requests
    after a tag. Each is called for the newest tag, and only when ``origin/main`` is ahead of
    it; ``waiting`` only after ``MIN_INTERVAL``.
    """
    if not main_sha or not tags:
        raise ValueError("origin has no main branch or no release tag")
    newest = max(tags, key=version_key)
    if tags[newest].commit == main_sha:
        return Decision("none", f"{newest} is the head of origin/main")
    made = made_at(newest)
    free = made + MIN_INTERVAL
    if now < free:
        return Decision(
            "wait",
            f"{newest} was made at {_utc(made)}; the next tag is free at {_utc(free)}",
        )
    batch = waiting(newest)
    hours = (now - batch.oldest).total_seconds() / 3600 if batch.oldest else 0.0
    counts = (
        f"{batch.prs} merged PRs wait after {newest} (trigger {STAGING_TAG_PRS}), "
        f"the oldest {hours:.1f} h (trigger {STAGING_TAG_AGE_HOURS:g} h): {batch.detail}"
    )
    if batch.canary:
        counts = f"a Canary pin changed after {newest}: {batch.canary}; {counts}"
    elif batch.prs < STAGING_TAG_PRS and hours < STAGING_TAG_AGE_HOURS:
        return Decision("hold", counts)
    major, minor, patch = version_key(newest)
    return Decision(
        "cut",
        counts,
        tag=f"v{major}.{minor}.{patch + 1}",
        sha=main_sha,
    )


def remote_refs(
    root: Path, runner: Runner = subprocess.run
) -> tuple[str, dict[str, Tag]]:
    """``(main commit, {release tag: Tag})`` of ``origin``, from one ``git ls-remote``.

    An annotated tag has a peeled row ``<tag>^{}``; that row holds its commit.
    """
    out = _git(runner, root, "ls-remote", ORIGIN, "refs/heads/main", "refs/tags/v*")
    refs = dict(reversed(line.split()) for line in out.splitlines() if line)
    tags = {
        name: Tag(obj=sha, commit=refs.get(f"refs/tags/{name}^{{}}", sha))
        for ref, sha in refs.items()
        if RELEASE_TAG_RE.fullmatch(name := ref.removeprefix("refs/tags/"))
    }
    return refs.get("refs/heads/main", ""), tags


def _compare(
    runner: Runner, root: Path, repo: str, base: str, head: str
) -> tuple[int, list[datetime]]:
    """``(commits, committer times)`` of ``base...head`` in the GitHub repository ``repo``."""
    return compare_commits_gh(runner, root, repo, base, head)


def _app_pins(runner: Runner, root: Path, rev: str) -> dict[str, str]:
    """``{App service: release tag}`` of ``harness/repos.yaml`` at ``rev``.

    ``RuntimeError`` when git cannot read the file: an empty answer would drop the App pull
    requests from the count and hold the tag in silence.
    """
    import yaml

    from common.deploy.yaml_text import safe_load_text

    path = HARNESS_REPOS_YAML.relative_to(REPO_ROOT).as_posix()
    text = _git(runner, root, "show", f"{rev}:{path}")
    data = safe_load_text(yaml, text)
    return parse_repos_yaml_release_tags(data if isinstance(data, Mapping) else None)


def waiting_prs(
    base: str, main_sha: str, root: Path, runner: Runner = subprocess.run
) -> Waiting:
    """The merged pull requests of the train in ``base..main_sha`` (module docstring)."""
    prs, times = _compare(runner, root, "{owner}/{repo}", base, main_sha)
    _git(runner, root, "fetch", "--quiet", "--no-tags", ORIGIN, main_sha)
    pinned = _app_pins(runner, root, base)
    current = _app_pins(runner, root, main_sha)
    parts = [f"infra2 {prs}"]
    for service, tag in sorted(current.items()):
        old = pinned.get(service)
        if old and old != tag and service in APP_SOURCES:
            count, _ = _compare(runner, root, APP_SOURCES[service], old, tag)
            prs += count
            parts.append(f"{service} {old}..{tag} {count}")
    canary = []
    try:
        canary = [
            f"{line.service} {pinned.get(line.service, '(new)')}..{current[line.service]}"
            for line in canary_lines(root, ref=main_sha)
            if pinned.get(line.service) != current[line.service]
        ]
    # The count and age triggers must not depend on this table.
    except Exception as error:  # noqa: BLE001
        print(f"release tag: Canary pins not read: {error}", file=sys.stderr)
    summary = summarize_queue(times, now=datetime.now(timezone.utc))
    return Waiting(prs, summary.oldest_at, ", ".join(parts), ", ".join(canary))


def _header_time(text: str, key: str) -> datetime | None:
    """The time of the ``key`` line (``tagger`` or ``committer``) in the header of an object."""
    for line in text.splitlines():
        if not line:
            return None
        if line.startswith(f"{key} "):
            return datetime.fromtimestamp(int(line.split()[-2]), tz=timezone.utc)
    return None


def tag_time(
    name: str, tag: Tag, root: Path, runner: Runner, now: datetime
) -> datetime:
    """When the tag was made: the ``tagger`` time of an annotated tag.

    The ``committer`` time of the commit is used in two cases. A lightweight tag has no time
    of its own. A tagger time in the future is a wrong clock on the tagging machine; without
    this case the tool waits until that time. The commit time is earlier than the push, so
    the interval is then shorter than 30 minutes.
    """
    _git(runner, root, "fetch", "--quiet", "--no-tags", ORIGIN, f"refs/tags/{name}")
    made = _header_time(_git(runner, root, "cat-file", "-p", tag.obj), "tagger")
    if made is None or made > now + CLOCK_SKEW:
        made = _header_time(
            _git(runner, root, "cat-file", "-p", tag.commit), "committer"
        )
    if made is None:
        raise ValueError(f"the object of {name} holds no tagger or committer time")
    return made


def cut(decision: Decision, message: str, root: Path, runner: Runner) -> None:
    """Create the annotated tag on the commit of ``origin/main`` and push it.

    A failed push deletes the local tag of this run, so the next run can make it again.
    """
    _git(runner, root, "fetch", "--quiet", "--no-tags", ORIGIN, decision.sha)
    _git(runner, root, "tag", "-a", decision.tag, "-m", message, decision.sha)
    try:
        _git(runner, root, "push", ORIGIN, f"refs/tags/{decision.tag}", timeout=120)
    except (
        BaseException
    ):  # also an interrupt: a local tag left behind stops each later run
        runner(
            ["git", "tag", "-d", decision.tag],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
        )
        raise


def revert_app_pins(
    target_tag: str,
    *,
    root: Path = REPO_ROOT,
    runner: Runner = subprocess.run,
    write: bool = False,
) -> tuple[dict[str, tuple[str, str]], str]:
    """Compute (and optionally write) a forward-revert of App pins to a prod-verified tag.

    Verifies that both ``refs/tags/<target_tag>`` and ``refs/tags/production/<target_tag>``
    exist on ``origin`` before reading ``harness/repos.yaml`` from the target release tag.
    """
    if not RELEASE_TAG_RE.fullmatch(target_tag):
        raise ValueError(f"invalid release tag {target_tag!r} (expected vX.Y.Z)")
    marker_ref = f"refs/tags/production/{target_tag}"
    release_ref = f"refs/tags/{target_tag}"
    out = _git(
        runner,
        root,
        "ls-remote",
        ORIGIN,
        release_ref,
        f"{release_ref}^{{}}",
        marker_ref,
    )
    found_refs = {line.split()[1]: line.split()[0] for line in out.splitlines() if line}
    if release_ref not in found_refs:
        raise ValueError(f"{target_tag} does not exist on {ORIGIN}")
    if marker_ref not in found_refs:
        raise ValueError(
            f"{target_tag} lacks {marker_ref}; only production-verified releases may be revert targets"
        )
    _git(runner, root, "fetch", "--quiet", "--no-tags", ORIGIN, release_ref)
    target_rev = found_refs.get(f"{release_ref}^{{}}", found_refs[release_ref])
    target_pins = _app_pins(runner, root, target_rev)
    import yaml

    from common.deploy.yaml_text import safe_load_text

    rel_path = HARNESS_REPOS_YAML.relative_to(REPO_ROOT).as_posix()
    current_data = safe_load_text(
        yaml, (Path(root) / rel_path).read_text(encoding="utf-8")
    )
    current_pins = parse_repos_yaml_release_tags(
        current_data if isinstance(current_data, Mapping) else None
    )
    diff = {
        svc: (cur_pin, target_pins[svc])
        for svc, cur_pin in sorted(current_pins.items())
        if svc in target_pins and cur_pin != target_pins[svc]
    }
    if not diff:
        return {}, f"release tag: revert-none: {rel_path} already matches {target_tag}"
    summary = ", ".join(f"{svc} {cur} -> {tgt}" for svc, (cur, tgt) in diff.items())
    if write:
        from common.deploy.pin_sync_bot import update_repos_yaml_release_tags

        update_repos_yaml_release_tags(
            Path(root), {svc: tgt for svc, (_cur, tgt) in diff.items()}
        )
        return diff, f"release tag: reverted {rel_path} to {target_tag}: {summary}"
    return diff, f"release tag: revert-plan to {target_tag}: {summary}"


def _terminate(signum: int, _frame: object) -> None:
    """SIGTERM as an exception, so ``cut`` deletes the tag of this run before the exit."""
    raise SystemExit(128 + signum)


def main(
    argv: list[str] | None = None,
    *,
    root: Path = REPO_ROOT,
    runner: Runner = subprocess.run,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    waiting: Callable[[str, str], Waiting] | None = None,
    prod_active: Callable[[], tuple[list[int], str]] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--push", action="store_true", help="create and push the tag")
    parser.add_argument("-m", "--message", default="", help="the tag message")
    parser.add_argument(
        "--skip-if-prod-active",
        action="store_true",
        help="hold with exit 3 if a production operation job is in progress",
    )
    parser.add_argument(
        "--revert-to",
        default="",
        metavar="TAG",
        help="plan (or with --write apply) a forward-revert of App release pins to production-verified TAG",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="with --revert-to, write the reverted App release pins into harness/repos.yaml",
    )
    args = parser.parse_args(argv)
    if args.revert_to:
        try:
            _diff, msg = revert_app_pins(
                args.revert_to, root=root, runner=runner, write=args.write
            )
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"release tag: revert failed: {exc}")
            return EXIT_UNREADABLE
        print(msg)
        return EXIT_OK
    moment = now()
    try:
        if args.skip_if_prod_active or prod_active is not None:
            check_prod = prod_active or (
                lambda: has_active_production_operation(root, runner=runner)
            )
            active_ids, prod_err = check_prod()
            if prod_err:
                print(f"release tag: unreadable: prod check failed: {prod_err}")
                return EXIT_UNREADABLE
            if active_ids:
                joined = ", ".join(str(run_id) for run_id in active_ids)
                print(
                    f"release tag: hold: production operation in progress (run {joined})"
                )
                return EXIT_WAIT
        main_sha, tags = remote_refs(root, runner)
        read = waiting or (lambda base, head: waiting_prs(base, head, root, runner))
        decision = decide(
            main_sha,
            tags,
            lambda name: tag_time(name, tags[name], root, runner, moment),
            moment,
            lambda name: read(tags[name].commit, main_sha),
        )
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"release tag: unreadable: {exc}")
        return EXIT_UNREADABLE
    if decision.action == "cut" and args.push:
        previous = signal.signal(signal.SIGTERM, _terminate)
        try:
            cut(decision, args.message or f"Release {decision.tag}", root, runner)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"release tag: failed {decision.tag}: {exc}")
            return EXIT_UNREADABLE
        finally:
            signal.signal(signal.SIGTERM, previous)
    done = "pushed" if decision.action == "cut" and args.push else decision.action
    target = f" {decision.tag} at {decision.sha[:8]}" if decision.tag else ""
    print(f"release tag: {done}{target}: {decision.reason}")
    return EXIT_WAIT if decision.action in ("wait", "hold") else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
