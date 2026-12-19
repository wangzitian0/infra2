"""Move the pin of a red App release back to its last Staging-green release (#2520 slice 3.4).

The ``sync-inputs`` job of ``.github/workflows/reconcile-iac-inputs.yml`` runs this after the
release tag step. A revert is only for a release defect, and every doubt means no revert. It
reads the Staging ``post`` records of the newest release tags and, for each App unit (a key of
``release_tag`` in ``harness/repos.yaml``; not a Canary line, which follows its infra2-sdk
release and is only reported), finds the newest verdict of that unit. A unit is red when:

* its own ``<unit>:staging_gate`` check is red, or
* its ``<unit>:post`` check is not evaluated because its own deploy failed (the ``operation``
  record shows a failed deploy command that holds this unit alone), or because one of its own
  ``<unit>:...`` checks of ``operation`` is red.

It is not red, and nothing reverts, when:

* a dependency, its prover, the platform or the train was red (not its own cause);
* that record has more than one red unit (any cause), or no green unit next to the red one:
  an environment red, not attributable to one release. A revert needs exactly one red unit
  in the record while at least one other unit of it is green. A release that breaks two Apps
  at once is not reverted automatically;
* the unit was red in one record only. EVERY red kind (own gate, own deploy, own operation
  check) needs the same release red in the records of two release tags (the next record
  decides). No text of a failure is read to guess its cause: the deploy of an App has a single
  attempt and its check keeps only the tail of its stderr;
* the owner re-pinned the red release after a revert of it, and the red records are older
  than that re-pin.

The red release is the pin of the unit at that tag; the plan applies only while ``main`` still
pins that release. The last Staging-green release is the pin of the unit at the newest older
release tag whose Staging ``post`` record has a green ``staging_gate`` for that pin
(``staging_gates_verdict``), read for at most ``GREEN_SCAN_TAGS`` tags and not below the
production marker (an unreadable marker plans nothing). One pull request for each red unit
moves only that unit's pin (and the manifest copies that ``app_manifest_sync --check``
derives from it); a closed pull request for the same red release is not opened again. Each
plan starts from ``origin/main`` and leaves nothing behind. The red verdict stays in the
record and the ledger; the pull request never marks the red release green. Only
``staging.release_validation`` records are read: a production record or run reverts nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.core.constants import REPO_ROOT
from common.deploy.app_manifest_sync import write_copies as write_manifest_copies
from common.deploy.pin_sync_bot import (
    REVERT_COMMIT_PREFIX,
    _open_or_update_pr,
    revert_pins,
    update_repos_yaml_release_tags,
)
from common.deploy.reconcile_iac_inputs import (
    HARNESS_REPOS_PATH,
    _canary_app_services,
    default_github_repository,
    load_app_release_tags,
)
from common.deploy.release_markers import (
    _merged_release_tags,
    production_marker,
    version_key,
)
from common.deploy.stage_record_reader import (
    EXIT_UNREADABLE,
    read_record,
    staging_gates_verdict,
)

STAGING_ENV = "staging.release_validation"
#: Newest release tags whose ``post`` record is read for a red unit.
RED_SCAN_TAGS = 3
#: Older release tags read for the last Staging-green release of a red unit.
GREEN_SCAN_TAGS = 12
#: Records of two release tags in which the same release must be red, whatever the kind.
CONFIRMING_RECORDS = 2
BRANCH_PREFIX = "chore/revert-red-app-"
MARKER_ANCHOR = "production marker"
_NOT_EVALUATED = "not evaluated: "
_DEPLOY_HEADS = ("staging", "prod")

Record = Mapping[str, Any]
Runner = Callable[..., subprocess.CompletedProcess]


class RecordUnread(RuntimeError):
    """GitHub did not answer a record read: an unread record is not an absent record."""


@dataclass(frozen=True)
class Verdict:
    """The verdict of one unit in one ``post`` record: ``green``, ``red``, ``unknown`` or ``absent``.

    A red verdict has a ``kind``: ``gate``, ``check`` or ``deploy``."""

    state: str
    reason: str
    kind: str = ""


@dataclass(frozen=True)
class RevertPlan:
    service: str
    red_release: str
    green_release: str
    red_tag: str
    green_tag: str
    reason: str
    run_url: str
    confirmed_tags: tuple[str, ...] = ()
    #: ``""`` when ``green_tag`` has a green Staging gate of the release; ``MARKER_ANCHOR`` when
    #: no tag in reach has one and ``green_tag`` is the production marker that pins it.
    anchor: str = ""

    @property
    def branch(self) -> str:
        return BRANCH_PREFIX + re.sub(r"[^a-z0-9]+", "-", self.service.lower()).strip(
            "-"
        )

    @property
    def title(self) -> str:
        return (
            f"{REVERT_COMMIT_PREFIX}{self.service} to {self.green_release} "
            f"({self.red_release} is red at Staging in {self.red_tag})"
        )


@dataclass(frozen=True)
class Held:
    """A unit that has no revert, and why."""

    service: str
    reason: str


def _checks(record: Record) -> list[Mapping[str, Any]]:
    return [c for c in record.get("checks") or () if isinstance(c, Mapping)]


def _is_gate(name: str, service: str) -> bool:
    gate = f"{service}:staging_gate"
    return name == gate or name.startswith(gate + "#")


def green_in(record: Record, service: str, release: str) -> bool:
    """``record`` holds a green gate of ``service`` for ``release`` (``staging_gates_verdict``)."""
    names = {
        str(c.get("name"))
        for c in _checks(record)
        if _is_gate(str(c.get("name") or ""), service)
    }
    required = dict.fromkeys(names or {service}, release)
    return staging_gates_verdict([record], required)[0]


def _own_deploy_failure(service: str, operation: Record | None) -> str:
    """``""`` when ``operation`` shows a failed deploy command that holds ``service`` alone."""
    if operation is None:
        return "its deploy failed, and the operation record is unread"
    for check in _checks(operation):
        name = str(check.get("name") or "")
        head, _, rest = name.partition(":")
        if head not in _DEPLOY_HEADS or check.get("ok") is True or check.get("skipped"):
            continue
        units = [u.strip() for u in rest.split(",") if u.strip()]
        if service in units:
            if units == [service]:
                return ""
            others = ", ".join(u for u in units if u != service)
            return f"its deploy command also holds {others}"
    return "its deploy failed, and no failed deploy command of the operation names it"


def unit_verdict(
    service: str,
    release: str,
    post: Record,
    operation: Callable[[], Record | None] = lambda: None,
) -> Verdict:
    """The verdict of ``service`` at ``release`` in one Staging ``post`` record.

    Red: its own gate is red, or it was not evaluated for a cause of its own. Unknown: any other
    reason that it was not evaluated (a dependency, its prover or the train), or a gate for
    another release. Absent: the record holds no check of
    it (the unit was not in that train).
    """
    if post.get("env") != STAGING_ENV:
        return Verdict("unknown", f"not a Staging record (env {post.get('env')!r})")
    checks = _checks(post)
    for check in checks:
        name = str(check.get("name") or "")
        if _is_gate(name, service) and check.get("ok") is not True:
            if check.get("skipped"):
                continue
            reason = f"{name} is red: {check.get('detail') or ''}"[:300]
            return Verdict("red", reason, "gate")
    own = next((c for c in checks if c.get("name") == f"{service}:post"), None)
    if own is not None:
        why = str(own.get("detail") or "").removeprefix(_NOT_EVALUATED)
        if why.startswith("its deploy failed"):
            problem = _own_deploy_failure(service, operation())
            if problem:
                return Verdict("unknown", problem)
            return Verdict("red", "its own deploy failed", "deploy")
        if why.startswith("red in operation: "):
            rest = why.removeprefix("red in operation: ")
            names = [n.strip() for n in rest.split(",")]
            if names and all(
                n.startswith((f"{service}:", f"digest:{service}:")) for n in names
            ):
                reason = f"its own check is red in operation: {rest}"
                return Verdict("red", reason, "check")
        return Verdict(
            "unknown", f"not evaluated for a cause that is not its own: {why}"
        )
    if green_in(post, service, release):
        return Verdict("green", "its staging_gate is green")
    if any(
        _is_gate(str(c.get("name") or ""), service)
        or c.get("name") == f"{service}:hash_skip"
        for c in checks
    ):
        return Verdict("unknown", f"its gate does not cover {release}")
    return Verdict("absent", "the record holds no check of it")


def _unit_state(record: Record) -> tuple[set[str], set[str]]:
    """``(units, red units)`` of a record: each unit that has a check, and each that has one
    that is not green (red, or not evaluated)."""
    units: set[str] = set()
    reds: set[str] = set()
    for check in _checks(record):
        head = str(check.get("name") or "").partition(":")[0]
        if "/" not in head:
            continue
        units.add(head)
        if check.get("ok") is not True:
            reds.add(head)
    return units, reds


def _not_attributable(tag: str, record: Record) -> str:
    """Why a red of ``record`` cannot be put on one release, or ``""``.

    A revert needs exactly one red unit in the record while at least one other unit of it is
    green: with two red units, or with no green unit, a fault of the environment (the host,
    Dokploy, GHCR, a provider) is as likely as a defect of a release. No text is read."""
    units, reds = _unit_state(record)
    if len(reds) > 1:
        return f"two units red in one record ({tag}): not attributable to one release"
    if reds and units <= reds:
        return f"no green unit in one record ({tag}): not attributable to one release"
    return ""


def plan_reverts(
    tags: Sequence[str],
    *,
    current_pins: Mapping[str, str],
    pins_at: Callable[[str], Mapping[str, str]],
    read_post: Callable[[str], Record | None],
    read_operation: Callable[[str], Record | None],
    marker: str,
    excluded: Collection[str] = (),
    repinned: Callable[[str, str, str], str] = lambda *_: "",
    red_scan_tags: int = RED_SCAN_TAGS,
    green_scan_tags: int = GREEN_SCAN_TAGS,
) -> tuple[list[RevertPlan], list[Held]]:
    """One plan for each red App unit, and the units that were red or unknown with no plan.

    ``tags`` are the release tags. ``excluded`` are units that are reported and never reverted
    (the Canary lines). ``repinned(service, release, tag)`` says why the owner's re-pin of a
    reverted release makes the red record of ``tag`` stale, or ``""``. An empty ``marker`` (the production marker is unread) plans nothing.
    A ``RecordUnread`` from a reader stops the call: nothing is planned from a read that did
    not answer.
    """
    if not marker:
        return [], [
            Held("*", "the production marker is unread: no revert without its bound")
        ]
    ordered = sorted(tags, key=version_key, reverse=True)
    posts: dict[str, Record | None] = {}

    def post_of(tag: str) -> Record | None:
        if tag not in posts:
            posts[tag] = read_post(tag)
        return posts[tag]

    #: red records of the current pin, newest first: (tag, verdict, run url)
    reds: dict[str, list[tuple[str, Verdict, str]]] = {}
    closed: set[str] = set()
    notes: dict[str, str] = {}
    greens: set[str] = set()
    for tag in ordered[:red_scan_tags]:
        post = post_of(tag)
        if post is None:
            continue
        pins = pins_at(tag)
        services = sorted(set(current_pins) & set(pins))
        verdicts = {
            svc: unit_verdict(svc, pins[svc], post, lambda tag=tag: read_operation(tag))
            for svc in services
        }
        unattributable = _not_attributable(tag, post)
        for service in services:
            verdict = verdicts[service]
            release = pins[service]
            if service in excluded:
                if verdict.state == "red":
                    notes.setdefault(
                        service,
                        f"{tag}: a Canary line is red ({verdict.reason}); it follows its "
                        "infra2-sdk release: no revert, reported only",
                    )
                continue
            if service in greens or service in closed:
                continue
            if verdict.state == "red" and unattributable:
                verdict = Verdict("unknown", unattributable)
            if release != current_pins[service]:
                # A verdict about another release says nothing about the pin of main.
                if verdict.state == "red":
                    notes.setdefault(
                        service,
                        f"{release} was red at {tag}, and main pins {current_pins[service]}",
                    )
            elif verdict.state == "red":
                reds.setdefault(service, []).append(
                    (tag, verdict, str(post.get("run_url") or ""))
                )
            elif verdict.state == "green":
                if service in reds:
                    closed.add(service)  # an older green: the scan below names it
                else:
                    greens.add(service)
            elif verdict.state == "unknown":
                notes.setdefault(service, f"{tag}: {verdict.reason}")
    plans: list[RevertPlan] = []
    held: list[Held] = [
        Held(s, why)
        for s, why in sorted(notes.items())
        if s not in reds and s not in greens
    ]
    for service, found_reds in sorted(reds.items()):
        red_tag, red_verdict, run_url = found_reds[0]
        red_release = current_pins[service]
        if _pin_key(red_release) is None:
            held.append(
                Held(
                    service,
                    f"main pins {red_release}, which is not a release tag: no revert",
                )
            )
            continue
        confirming = [t for t, _, _ in found_reds]
        if len(confirming) < CONFIRMING_RECORDS:
            held.append(
                Held(
                    service,
                    f"red once, at {red_tag}: {red_verdict.reason}; one red record is not "
                    "enough, the next record decides",
                )
            )
            continue
        stale = repinned(service, red_release, red_tag)
        if stale:
            held.append(Held(service, stale))
            continue
        older = [
            t
            for t in ordered
            if version_key(marker) <= version_key(t) < version_key(red_tag)
        ]
        found: RevertPlan | None = None
        why = ""
        for tag in older[:green_scan_tags]:
            record = post_of(tag)
            if record is None:
                continue
            green = pins_at(tag).get(service)
            if not green or record.get("env") != STAGING_ENV:
                continue
            if not green_in(record, service, green):
                continue
            if green == red_release:
                why = (
                    f"{red_release} was green at {tag}: a red of the release alone is "
                    "not proven; no revert"
                )
                break
            green_key = _pin_key(green)
            if green_key is None or green_key > version_key(red_release):
                continue
            found = RevertPlan(
                service,
                red_release,
                green,
                red_tag,
                tag,
                red_verdict.reason,
                run_url,
                tuple(confirming),
            )
            break
        if found is None and not why:
            found, why = _marker_anchor(
                service,
                red_release,
                red_tag,
                marker,
                pins_at,
                red_verdict.reason,
                run_url,
                confirming,
            )
        if found is not None:
            plans.append(found)
        else:
            held.append(
                Held(
                    service,
                    why
                    or (
                        f"no Staging-green release of {service} older than {red_tag} within "
                        f"{min(green_scan_tags, len(older))} tags, not below the production "
                        f"marker {marker}"
                    ),
                )
            )
    return plans, held


def _pin_key(pin: str) -> tuple[int, ...] | None:
    """The order key of an App pin, or None when the pin is not ``vX.Y.Z`` (a pre-release such
    as ``v1.2.3-rc1``): such a pin has no place in the order of releases, so no revert is
    planned from or to it."""
    try:
        return version_key(pin)
    except ValueError:
        return None


def _marker_anchor(
    service: str,
    red_release: str,
    red_tag: str,
    marker: str,
    pins_at: Callable[[str], Mapping[str, str]],
    reason: str,
    run_url: str,
    confirming: Sequence[str],
) -> tuple[RevertPlan | None, str]:
    """The release that production runs, as the last green release when no Staging record in
    reach holds a green gate of the unit (a train that does not redeploy a unit writes no
    check of it). The production promotion required the marker tag to be whole-green on
    Staging, and reverting to its pin equals production. Never the red release, and never a
    release newer than it. Returns ``(plan, "")`` or ``(None, why not)``."""
    pinned = pins_at(marker).get(service)
    named = (
        f"no Staging-green release of {service} older than {red_tag}, and the {MARKER_ANCHOR}"
        f" {marker}"
    )
    if not pinned:
        return None, f"{named} pins no release of {service}"
    if pinned == red_release:
        return None, f"{named} pins {pinned}, the red release itself: no revert"
    if _pin_key(pinned) is None:
        return (
            None,
            f"{named} pins {pinned}, which is not a release tag: no revert target",
        )
    if version_key(pinned) > version_key(red_release):
        return None, (
            f"{named} pins {pinned}, newer than the red release {red_release}: no downgrade"
            " target"
        )
    return (
        RevertPlan(
            service,
            red_release,
            pinned,
            red_tag,
            marker,
            reason,
            run_url,
            tuple(confirming),
            MARKER_ANCHOR,
        ),
        "",
    )


def render_pr_body(plan: RevertPlan) -> str:
    confirmed = ", ".join(f"`{t}`" for t in plan.confirmed_tags)
    lines = [
        "Automated revert of a red App release (#2520 slice 3.4).",
        "",
        "### Moved App release pin (`harness/repos.yaml`)",
        f"- `{plan.service}`: `{plan.red_release}` -> `{plan.green_release}`",
        "",
        "### Why",
        f"- Red verdict at Staging in `{plan.red_tag}`: {plan.reason}",
        f"- Run: {plan.run_url or '<no run url in the record>'}",
    ]
    if confirmed:
        lines.append(
            f"- The same release was red in the Staging records of {confirmed}: one red "
            "record is not enough, and a cause that every unit or two units share is not "
            "a release defect."
        )
    lines += [
        (
            f"- `{plan.green_release}` is the last green release of this App. No Staging "
            f"gate of this unit is green in the records in reach, so the anchor is the "
            f"{MARKER_ANCHOR} {plan.green_tag} pins {plan.green_release}: production "
            f"runs it, and the promotion required that tag to be whole-green at Staging."
            if plan.anchor
            else f"- `{plan.green_release}` is the last Staging-green release of this App: "
            f"its gate is green in `{plan.green_tag}`."
        ),
        "",
        f"This pull request does not mark `{plan.red_release}` green. The red verdict "
        "stays in the stage record and the delivery ledger of that run, and the red "
        "release is not promoted.",
        "",
        "### Limits",
        "- The sync job holds the red release only when a newer App release tag exists "
        "(the hold reads every revert commit of `harness/repos.yaml`, whatever its age). "
        "A recovery from a flake alone, with no newer tag, needs the owner or a newer App "
        "release tag.",
        "- No automatic retry. A closed revert pull request is not opened again for the "
        "same red release.",
        "- A revert needs exactly one red unit in the record, with another unit green, and "
        "the same release red in two records. A release that breaks two Apps at once is "
        "not reverted automatically.",
    ]
    return "\n".join(lines)


def _git(root: Path, runner: Runner, *argv: str) -> subprocess.CompletedProcess:
    return runner(["git", *argv], cwd=root, capture_output=True, text=True)


def _base_commit(root: Path, runner: Runner) -> str:
    """``origin/main`` when it resolves, else ``HEAD``: every plan starts from it."""
    for ref in ("origin/main", "HEAD"):
        done = _git(root, runner, "rev-parse", "--verify", "-q", ref)
        if done.returncode == 0 and (done.stdout or "").strip():
            return done.stdout.strip()
    raise ValueError("no origin/main and no HEAD to start a revert from")


def _untracked(root: Path, runner: Runner) -> set[str]:
    done = _git(root, runner, "ls-files", "--others", "--exclude-standard")
    return set((done.stdout or "").split("\n")) - {""}


def _closed_revert_pr(plan: RevertPlan, root: Path, runner: Runner) -> str:
    """Why a closed pull request holds ``plan``, or ``""``. An unreadable list holds it too."""
    listed = runner(
        [
            "gh",
            "pr",
            "list",
            "--head",
            plan.branch,
            "--state",
            "closed",
            "--json",
            "number,url,title",
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return f"the closed pull requests of {plan.branch} are unreadable"
    try:
        items = json.loads(listed.stdout or "[]")
    except ValueError:
        return f"the closed pull requests of {plan.branch} are unreadable"
    for item in items if isinstance(items, list) else ():
        if isinstance(item, Mapping) and f"({plan.red_release} is red" in str(
            item.get("title") or ""
        ):
            return f"{item.get('url') or item.get('number')} was closed for {plan.red_release}"
    return ""


def apply_plan(
    plan: RevertPlan,
    repo_root: Path,
    *,
    create_pr: bool,
    runner: Runner = subprocess.run,
    manifest_fetcher: Callable[[str], bytes] | None = None,
    open_pr: Callable[..., dict[str, object]] = _open_or_update_pr,
) -> dict[str, object]:
    """Write the pin (and the manifest copies of it) and open or update the pull request.

    The plan starts from ``origin/main`` and, whatever happens, the tree and the branch go
    back to it, so a failed plan leaves nothing in the next pull request."""
    result: dict[str, object] = {"service": plan.service, "branch": plan.branch}
    if not create_pr:
        return {**result, "dry_run": True}
    closed = _closed_revert_pr(plan, repo_root, runner)
    if closed:
        return {**result, "held": closed}
    base = _base_commit(repo_root, runner)
    before = _untracked(repo_root, runner)
    try:
        _git(repo_root, runner, "reset", "--hard", base)
        if not update_repos_yaml_release_tags(
            repo_root, {plan.service: plan.green_release}
        ):
            return {**result, "held": "harness/repos.yaml already holds that pin"}
        copies = write_manifest_copies(
            {plan.service: plan.green_release},
            root=repo_root,
            fetcher=manifest_fetcher,
        )
        opened = open_pr(
            repo_root,
            pr_branch=plan.branch,
            commit_msg=plan.title,
            pr_body=render_pr_body(plan),
            paths_to_add=list(dict.fromkeys([HARNESS_REPOS_PATH, *copies])),
            runner=runner,
        )
        return {**result, **opened}
    finally:
        _git(repo_root, runner, "reset", "--hard", base)
        stray = sorted(_untracked(repo_root, runner) - before)
        if stray:
            _git(repo_root, runner, "clean", "-fd", "--", *stray)


def apply_all(
    plans: Sequence[RevertPlan],
    repo_root: Path,
    *,
    create_pr: bool,
    runner: Runner = subprocess.run,
    manifest_fetcher: Callable[[str], bytes] | None = None,
    open_pr: Callable[..., dict[str, object]] = _open_or_update_pr,
) -> tuple[list[dict[str, object]], bool]:
    """``apply_plan`` for each plan. One failed plan does not stop or touch the next."""
    applied: list[dict[str, object]] = []
    failed = False
    for plan in plans:
        print(
            f"revert_red_app: {plan.service}: {plan.red_release} -> {plan.green_release} "
            f"({plan.reason})"
        )
        try:
            applied.append(
                apply_plan(
                    plan,
                    repo_root,
                    create_pr=create_pr,
                    runner=runner,
                    manifest_fetcher=manifest_fetcher,
                    open_pr=open_pr,
                )
            )
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            failed = True
            print(
                f"::error::revert_red_app: {plan.service}: {type(exc).__name__}: {exc}"
            )
    return applied, failed


def repin_guard(
    root: Path, runner: Runner = subprocess.run
) -> Callable[[str, str, str], str]:
    """``repinned`` of ``plan_reverts``: the owner pinned again a release that a revert commit
    moved back, and the release tag of the red record is an ancestor of that re-pin commit,
    so the record is older than the re-pin and says nothing about it."""
    reverted = revert_pins(root, runner=runner)

    def guard(service: str, release: str, tag: str) -> str:
        if not any(
            before.get(service) == release and after.get(service) != release
            for before, after in reverted
        ):
            return ""
        log = _git(
            root, runner, "log", "--format=%H", "-n", "60", "--", HARNESS_REPOS_PATH
        )
        repin = ""
        for sha in (log.stdout or "").split():
            if (
                load_app_release_tags(root, rev=sha, runner=runner).get(service)
                != release
            ):
                break
            repin = sha  # the oldest commit of the run that pins ``release``
        if (
            repin
            and _git(root, runner, "merge-base", "--is-ancestor", tag, repin).returncode
            == 0
        ):
            return (
                f"{release} was reverted and pinned again at {repin[:12]}, after the "
                f"red record of {tag}: that record is stale, the next record decides"
            )
        return ""

    return guard


def _record_reader(repo: str, token: str, phase: str) -> Callable[[str], Record | None]:
    def read(tag: str) -> Record | None:
        reading = read_record(
            repo,
            token,
            env=STAGING_ENV,
            subject=f"tag:{tag}",
            phase=phase,
            event="push",
            on_main=True,
        )
        if reading.exit_code == EXIT_UNREADABLE:
            raise RecordUnread(reading.detail)
        return reading.record

    return read


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner = subprocess.run,
    read_post: Callable[[str], Record | None] | None = None,
    read_operation: Callable[[str], Record | None] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help="push one branch and open or update one pull request for each red App",
    )
    parser.add_argument("--output-json", default="", help="optional output JSON path")
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    repo = default_github_repository()
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if read_post is None:
        if not token:
            print("revert_red_app: GITHUB_TOKEN is required to read the stage records")
            return 2
        read_post = _record_reader(repo, token, "post")
        read_operation = _record_reader(repo, token, "operation")
    assert read_operation is not None
    current = load_app_release_tags(root, runner=runner)
    tags = _merged_release_tags("v*.*.*", repo_root=root, runner=runner)
    try:
        marker = production_marker(repo_root=root, runner=runner)
    except (ValueError, subprocess.SubprocessError, OSError) as exc:
        # The bound is unknown: no revert (a bound that fails open could revert below production).
        print(
            f"::warning::revert_red_app: the production marker is unread, no revert planned: {exc}"
        )
        return 0
    pins_cache: dict[str, Mapping[str, str]] = {}

    def pins_at(tag: str) -> Mapping[str, str]:
        if tag not in pins_cache:
            pins_cache[tag] = load_app_release_tags(root, rev=tag, runner=runner)
        return pins_cache[tag]

    try:
        plans, held = plan_reverts(
            tags,
            current_pins=current,
            pins_at=pins_at,
            read_post=read_post,
            read_operation=read_operation,
            marker=marker,
            excluded=_canary_app_services(root),
            repinned=repin_guard(root, runner),
        )
    except RecordUnread as exc:
        # An unread record plans nothing; the next run reads it again.
        print(
            f"::warning::revert_red_app: a record is unread, no revert planned: {exc}"
        )
        return 0
    for item in held:
        print(f"revert_red_app: {item.service}: no revert: {item.reason}")
    applied, failed = apply_all(plans, root, create_pr=args.create_pr, runner=runner)
    summary = {
        "plans": applied,
        "held": [{"service": h.service, "reason": h.reason} for h in held],
    }
    print(json.dumps(summary, sort_keys=True))
    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(summary, indent=2), encoding="utf-8"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
