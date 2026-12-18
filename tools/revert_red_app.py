"""Move the pin of a red App release back to its last Staging-green release (#2520 slice 3.4).

The ``sync-inputs`` job of ``.github/workflows/reconcile-iac-inputs.yml`` runs this after the
release tag step. It reads the Staging ``post`` records of the newest release tags and, for
each App unit (a key of ``app_releases``/``release_tag`` in ``harness/repos.yaml``), finds the
newest verdict of that unit. A unit is red when:

* its own ``<unit>:staging_gate`` check is red in the record, or
* its ``<unit>:post`` check is not evaluated because its own deploy failed (the
  ``operation`` record shows a failed deploy command that holds this unit alone), or because
  one of its own ``<unit>:...`` checks of ``operation`` is red.

A unit that was not evaluated because a dependency, its prover, the platform or the train was
red is not red: no other unit's fault reverts it. The red release is the pin of the unit at
that tag; the plan applies only while ``main`` still pins that release.

The last Staging-green release is the pin of the unit at the newest older release tag whose
Staging ``post`` record has a green ``staging_gate`` for that pin (``staging_gates_verdict``),
read for at most ``GREEN_SCAN_TAGS`` tags and not below the production marker. One pull
request for each red unit moves only that unit's pin (and the manifest copies that
``app_manifest_sync --check`` derives from it). The red verdict stays in the record and the
ledger; the pull request never marks the red release green. A production record or a
production run reverts nothing: only ``staging.release_validation`` records are read.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.core.constants import REPO_ROOT
from common.deploy.pin_sync_bot import (
    _open_or_update_pr,
    update_repos_yaml_release_tags,
)
from common.deploy.app_manifest_sync import write_copies as write_manifest_copies
from common.deploy.reconcile_iac_inputs import (
    HARNESS_REPOS_PATH,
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
BRANCH_PREFIX = "chore/revert-red-app-"
_NOT_EVALUATED = "not evaluated: "
_DEPLOY_HEADS = ("staging", "prod")

Record = Mapping[str, Any]
Runner = Callable[..., subprocess.CompletedProcess]


class RecordUnread(RuntimeError):
    """GitHub did not answer a record read: an unread record is not an absent record."""


@dataclass(frozen=True)
class Verdict:
    """The verdict of one unit in one ``post`` record: ``green``, ``red``, ``unknown`` or ``absent``."""

    state: str
    reason: str


@dataclass(frozen=True)
class RevertPlan:
    service: str
    red_release: str
    green_release: str
    red_tag: str
    green_tag: str
    reason: str
    run_url: str

    @property
    def branch(self) -> str:
        return BRANCH_PREFIX + re.sub(r"[^a-z0-9]+", "-", self.service.lower()).strip(
            "-"
        )

    @property
    def title(self) -> str:
        return (
            f"fix(train): revert {self.service} to {self.green_release} "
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
            return f"its deploy command also holds {', '.join(u for u in units if u != service)}"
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
    another release. Absent: the record holds no check of it (the unit was not in that train).
    """
    if post.get("env") != STAGING_ENV:
        return Verdict("unknown", f"not a Staging record (env {post.get('env')!r})")
    checks = _checks(post)
    for check in checks:
        name = str(check.get("name") or "")
        if _is_gate(name, service) and check.get("ok") is not True:
            if check.get("skipped"):
                continue
            return Verdict("red", f"{name} is red: {check.get('detail') or ''}"[:300])
    own = next((c for c in checks if c.get("name") == f"{service}:post"), None)
    if own is not None:
        why = str(own.get("detail") or "").removeprefix(_NOT_EVALUATED)
        if why.startswith("its deploy failed"):
            other = _own_deploy_failure(service, operation())
            if other:
                return Verdict("unknown", other)
            return Verdict("red", "its own deploy failed")
        if why.startswith("red in operation: "):
            names = [
                n.strip() for n in why.removeprefix("red in operation: ").split(",")
            ]
            if names and all(
                n.startswith((f"{service}:", f"digest:{service}:")) for n in names
            ):
                return Verdict("red", f"its own check is red in operation: {why[18:]}")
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


def plan_reverts(
    tags: Sequence[str],
    *,
    current_pins: Mapping[str, str],
    pins_at: Callable[[str], Mapping[str, str]],
    read_post: Callable[[str], Record | None],
    read_operation: Callable[[str], Record | None],
    marker: str | None = None,
    red_scan_tags: int = RED_SCAN_TAGS,
    green_scan_tags: int = GREEN_SCAN_TAGS,
) -> tuple[list[RevertPlan], list[Held]]:
    """One plan for each red App unit, and the units that were red or unknown with no plan.

    ``tags`` are the release tags, newest first. A ``RecordUnread`` from a reader stops the
    call: nothing is planned from a read that did not answer.
    """
    ordered = sorted(tags, key=version_key, reverse=True)
    posts: dict[str, Record | None] = {}

    def post_of(tag: str) -> Record | None:
        if tag not in posts:
            posts[tag] = read_post(tag)
        return posts[tag]

    decided: dict[str, tuple[str, str, str, str]] = {}
    notes: dict[str, str] = {}
    greens: set[str] = set()
    for tag in ordered[:red_scan_tags]:
        post = post_of(tag)
        if post is None:
            continue
        pins = pins_at(tag)
        for service in sorted(set(current_pins) & set(pins)):
            if service in decided or service in greens:
                continue
            release = pins[service]
            verdict = unit_verdict(
                service, release, post, lambda tag=tag: read_operation(tag)
            )
            if release != current_pins[service]:
                # A verdict about another release says nothing about the pin of main.
                if verdict.state == "red":
                    notes.setdefault(
                        service,
                        f"{release} was red at {tag}, and main pins {current_pins[service]}",
                    )
            elif verdict.state == "red":
                decided[service] = (
                    tag,
                    release,
                    verdict.reason,
                    str(post.get("run_url") or ""),
                )
            elif verdict.state == "green":
                greens.add(service)
            elif verdict.state == "unknown":
                notes.setdefault(service, f"{tag}: {verdict.reason}")
    plans: list[RevertPlan] = []
    held: list[Held] = [
        Held(s, why)
        for s, why in sorted(notes.items())
        if s not in decided and s not in greens
    ]
    for service, (red_tag, red_release, reason, run_url) in sorted(decided.items()):
        older = [t for t in ordered if version_key(t) < version_key(red_tag)]
        if marker:
            older = [t for t in older if version_key(t) >= version_key(marker)]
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
            if version_key(green) > version_key(red_release):
                continue
            found = RevertPlan(
                service,
                red_release,
                green,
                red_tag,
                tag,
                reason,
                run_url,
            )
            break
        if found is not None:
            plans.append(found)
        else:
            bound = f", not below the production marker {marker}" if marker else ""
            held.append(
                Held(
                    service,
                    why
                    or (
                        f"no Staging-green release of {service} older than {red_tag} within "
                        f"{min(green_scan_tags, len(older))} tags{bound}"
                    ),
                )
            )
    return plans, held


def render_pr_body(plan: RevertPlan) -> str:
    return "\n".join(
        [
            "Automated revert of a red App release (#2520 slice 3.4).",
            "",
            "### Moved App release pin (`harness/repos.yaml`)",
            f"- `{plan.service}`: `{plan.red_release}` -> `{plan.green_release}`",
            "",
            "### Why",
            f"- Red verdict at Staging in `{plan.red_tag}`: {plan.reason}",
            f"- Run: {plan.run_url or '<no run url in the record>'}",
            f"- `{plan.green_release}` is the last Staging-green release of this App: its "
            f"gate is green in `{plan.green_tag}`.",
            "",
            f"This pull request does not mark `{plan.red_release}` green. The red verdict "
            "stays in the stage record and the delivery ledger of that run, and the red "
            "release is not promoted. The sync job holds it until a newer App release tag exists.",
            "No automatic retry: fix the App and release a newer tag.",
        ]
    )


def apply_plan(
    plan: RevertPlan,
    repo_root: Path,
    *,
    create_pr: bool,
    runner: Runner = subprocess.run,
    manifest_fetcher: Callable[[str], bytes] | None = None,
    open_pr: Callable[..., dict[str, object]] = _open_or_update_pr,
) -> dict[str, object]:
    """Write the pin (and the manifest copies of it) and open or update the pull request."""
    result: dict[str, object] = {"service": plan.service, "branch": plan.branch}
    if not create_pr:
        return {**result, "dry_run": True}
    if not update_repos_yaml_release_tags(
        repo_root, {plan.service: plan.green_release}
    ):
        return {**result, "held": "harness/repos.yaml already holds that pin"}
    copies = write_manifest_copies(
        {plan.service: plan.green_release}, root=repo_root, fetcher=manifest_fetcher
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
        marker: str | None = production_marker(repo_root=root, runner=runner)
    except ValueError:
        marker = None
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
        )
    except RecordUnread as exc:
        # An unread record plans nothing; the next run reads it again.
        print(
            f"::warning::revert_red_app: a record is unread, no revert planned: {exc}"
        )
        return 0
    for item in held:
        print(f"revert_red_app: {item.service}: no revert: {item.reason}")
    applied: list[dict[str, object]] = []
    failed = False
    for plan in plans:
        print(
            f"revert_red_app: {plan.service}: {plan.red_release} -> {plan.green_release} "
            f"({plan.reason})"
        )
        try:
            applied.append(
                apply_plan(plan, root, create_pr=args.create_pr, runner=runner)
            )
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            failed = True
            print(
                f"::error::revert_red_app: {plan.service}: {type(exc).__name__}: {exc}"
            )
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
