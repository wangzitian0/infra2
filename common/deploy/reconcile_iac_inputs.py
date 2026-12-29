"""Reconcile IaC-pinned services whose deploy inputs changed between release tags.

This is the release-tag promotion layer for input-drift reconciliation: diff the
previous release tag -> the promoted tag -> deploy dependency fan-out -> deploy_v2/
iac_runner per affected service (pinned to the tag) -> Deployer config-hash gate decides
no-op vs restart. staging/prod accept tags only, so the promoted ref is always a tag.

The CLI entry point is ``tools/reconcile_iac_inputs.py``; this module holds its logic
(docs/ssot/core.harness.md §5.3).
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import functools
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Collection, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import httpx
import yaml

from common.core._sdk_wire import (
    failed_hook_detail,
    failed_hook_line,
    sdk_requirement_from_lock_text,
    sdk_version_from_lock_text,
)
from common.core.constants import (
    APP_REPO_ID_TO_SERVICE,
    APP_SDK_LOCKS,
    APP_SOURCES,
    DETACHED_APPS,
    NO_CANARY_SERVICE,
    REPO_ROOT,
    load_app_sdk_locks,
    parse_repos_yaml_release_tags,
)
from common.core.harness.prod_queue import HOST_ADMISSION_CHECK
from common.core.registry import domain_for_service, service_attrs
from common.deploy.app_contract import (
    ACCEPTED_HOOK_SCHEMA_VERSIONS,
    APP_HOOKS_MANIFEST_PATH,
    HOOK_RUNNER_CONTEXT_ENV,
    HOOK_RUNNER_SECRET_NAMES,
    HOOK_SLOTS,
    RuntimeHooksManifest,
    app_hooks_manifest_path,
    execute_app_hook_slot,
    fetch_hooks_manifest,
    git_url,
    hook_env_for_slot,
    load_hooks_manifest,
    schema3_empty_cells,
    schema3_required_env,
    slot_checkout_lineage,
)
from common.deploy.dependencies import (
    diff_manifest_changed_services,
    explain_fanout,
    matches_service_dependencies,
    resolve_after_manifest,
)
from common.deploy.transient_failure import classify_failure
from common.deploy.contract import all_service_keys, service_spec, validate_iac_ref_form
from common.deploy.preflight import (
    assert_app_version_ref_matches_train,
    assert_app_version_ref_on_main,
)
from common.deploy.env_config import app_compose_env_config
from common.deploy.github_api import API as GITHUB_API, github_headers
from common.deploy.stage_record import (
    RECORD_DIR,
    StageRecord,
    artifact_name,
    sdk_unit,
    utc_now,
    write_stage_record,
)
from common.deploy.canary_lines import (
    APP_SDK_RANGE,
    CanaryLine,
    canary_line_for_version,
    canary_lines,
    in_app_sdk_range,
    read_sdk_pin_prior_proofs,
    read_sdk_pin_verdicts,
)
from common.deploy.stage_record_reader import (
    EXIT_REFUSED,
    EXIT_UNREADABLE,
    Reading,
    read_preview_ancestor_record,
    read_record,
)
from common.deploy.preview_train import preview_apps
from common.deploy.yaml_text import safe_load_text
from common.deploy.release_markers import (
    PRODUCTION_MARKER_PREFIX,
    RELEASE_TAG_RE,
    version_key,
)
from common.deploy.promotion_guard import require_upstream_post, required_staging_gates
from common.observability.issue_trail import CheckVerdict, scrub
from common.deploy.stage_hooks import (  # noqa: F401
    STAGE_HOOK_PLANS,
    HookRunResult,
    StageHookPlan,
    cell_budget_seconds,
    cell_checks,
    stage_hook_plan,
)
from common.deploy.git_refs import (
    assert_after_on_main,
    classify_ref,
    resolve_image_ref,
    resolve_to_sha,
)

MANIFEST_PATH = "docs/ssot/deploy-dependencies.yaml"
HARNESS_REPOS_PATH = "harness/repos.yaml"
SERVICE_TO_APP_REPO_ID: dict[str, str] = {
    service: repo_id for repo_id, service in APP_REPO_ID_TO_SERVICE.items()
}


def _stage_slots_csv(stage: str) -> str:
    """Return comma-separated deploy+post hook slots for ``stage`` from ``STAGE_HOOK_PLANS`` (#1608)."""
    plan_spec = stage_hook_plan(stage)
    return ",".join(s for s in (plan_spec.operation_slot, plan_spec.post_slot) if s)


def _discover_local_service_hook_manifests(
    repo_root: Path = REPO_ROOT,
) -> dict[str, str]:
    """Discover local ``runtime-hooks.manifest.json`` files declared by registered IaC services."""
    manifests: dict[str, str] = {}
    for service_id, meta in sorted(service_attrs().items()):
        if not meta.compose_path:
            continue
        rel_dir = Path(meta.compose_path).parent
        rel_manifest = (rel_dir / APP_HOOKS_MANIFEST_PATH).as_posix()
        if (Path(repo_root) / rel_manifest).is_file():
            manifests[service_id] = rel_manifest
    return manifests


LOCAL_SERVICE_HOOK_MANIFESTS: dict[str, str] = _discover_local_service_hook_manifests()


def _local_service_app_url(
    service: str,
    target_env: str,
    domain: str,
) -> str:
    """Resolve the public HTTPS URL for a registered IaC service in ``target_env``."""
    meta = service_attrs().get(service)
    effective_domain = (meta.domain if meta and meta.domain else "") or domain
    subdomain = (meta.subdomain or meta.service) if meta else service.split("/")[-1]
    env_suffix = "" if target_env in ("prod", "production") else "-staging"
    return f"https://{subdomain}{env_suffix}.{effective_domain}"


SOURCE_HASH_FORMULA_PATHS = ("common/deploy/config_hash.py",)


@dataclass(frozen=True)
class ReconcilePlan:
    changed_files: list[str]
    selected: dict[str, str]
    ignored: dict[str, str]
    dropped: list[str]
    staging_services: list[str]
    prod_services: list[str]
    # Selected services deploying to STAGING ONLY because they have no
    # production deployment yet (ServiceSpec.not_yet_in_production, #542 —
    # derived from the Deployer's literal attr). Surfaced so a prod promotion
    # plan shows WHY a service is absent instead of failing on it (v1.1.34).
    not_yet_in_production: list[str] = field(default_factory=list)
    app_release_tags: dict[str, str] = field(default_factory=dict)
    canary_version_ref: str = ""
    manual_bootstrap_services: list[str] = field(default_factory=list)

    @property
    def services(self) -> list[str]:
        return sorted(set(self.staging_services) | set(self.prod_services))

    def to_dict(self) -> dict:
        return {
            "changed_files": self.changed_files,
            "selected": self.selected,
            "ignored": self.ignored,
            "dropped": self.dropped,
            "services": self.services,
            "staging_services": self.staging_services,
            "prod_services": self.prod_services,
            "not_yet_in_production": self.not_yet_in_production,
            "app_release_tags": dict(self.app_release_tags),
            "manual_bootstrap_services": self.manual_bootstrap_services,
        }


@dataclass(frozen=True)
class DeployCommand:
    service: str
    deploy_type: str
    argv: list[str]

    def to_dict(self) -> dict:
        return {
            "service": self.service,
            "type": self.deploy_type,
            "argv": self.argv,
        }


def is_zero_sha(value: str | None) -> bool:
    return bool(value) and set(value.strip()) == {"0"}


def production_marker_tag(release_tag: str) -> str:
    """Map an immutable release tag to its immutable production marker."""
    if not RELEASE_TAG_RE.fullmatch(release_tag):
        raise ValueError(
            f"production promotion requires a version tag, got {release_tag!r}"
        )
    return f"{PRODUCTION_MARKER_PREFIX}{release_tag}"


def _marker_releases(
    repo_root: Path, runner: Callable[..., subprocess.CompletedProcess]
) -> list[str]:
    """The release of every production marker; a marker that is not ``production/vX.Y.Z`` fails."""
    listed = runner(
        [
            "git",
            "tag",
            "--list",
            f"{PRODUCTION_MARKER_PREFIX}v*.*.*",
            "--sort=-version:refname",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        raise SystemExit(
            f"::error::cannot enumerate production markers: {listed.stderr.strip()}"
        )
    markers = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    invalid = [
        marker
        for marker in markers
        if not RELEASE_TAG_RE.fullmatch(marker.removeprefix(PRODUCTION_MARKER_PREFIX))
    ]
    if invalid:
        raise SystemExit(f"::error::invalid production marker(s): {', '.join(invalid)}")
    return [m.removeprefix(PRODUCTION_MARKER_PREFIX) for m in markers]


def assert_production_marker_advances(
    release_tag: str,
    repo_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """Validate marker history and return the current production release, if any."""
    production_marker_tag(release_tag)
    candidates = _marker_releases(repo_root, runner)
    if not candidates:
        return None

    current = max(candidates, key=version_key)
    if version_key(release_tag) < version_key(current):
        raise SystemExit(
            f"::error::production promotion cannot move backward from {current} "
            f"to {release_tag}; publish a newer revert release instead"
        )
    return current


def production_before(
    release_tag: str,
    repo_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """The release that a production run of ``release_tag`` starts from: the newest marker
    older than ``release_tag``, or None. The one source for the guard, the operation and the
    post phase. The operation writes the marker of ``release_tag``; the post phase after it
    still gets the same answer, because that marker is not older than itself.
    """
    current = assert_production_marker_advances(release_tag, repo_root, runner=runner)
    if current is None or version_key(current) < version_key(release_tag):
        return current
    older = [
        m
        for m in _marker_releases(repo_root, runner)
        if version_key(m) < version_key(release_tag)
    ]
    return max(older, key=version_key, default=None)


#: The Staging scans read the post records of at most this many prior release tags.
STAGING_SCAN_TAGS = 10


def prior_release_tags(after: str, repo_root: Path) -> list[str]:
    """The release tags merged into ``<after>^``, newest first; [] when git cannot list them."""
    listed = subprocess.run(
        [
            "git",
            "tag",
            "--list",
            "v*.*.*",
            "--sort=-v:refname",
            "--merged",
            f"{after}^",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return []
    return [t for t in listed.stdout.split() if RELEASE_TAG_RE.fullmatch(t)]


def _staging_before_tag(tags: Sequence[str]) -> str:
    """Return the newest prior tag with a passing staging post record.

    A tag whose record cannot be told (a failed read, or no passing record in the first
    ``STAGING_SCAN_TAGS`` tags) is not a base: the plan then starts at the oldest tag of that
    scan, so it holds more changes and never fewer (#2519 G9). The direct predecessor was the
    answer before, and it dropped the changes of each tag between. Without GitHub credentials
    (a local dry run; a workflow always has them) the direct predecessor stays, with a notice."""
    if not tags:
        return ""
    scan = list(tags)[:STAGING_SCAN_TAGS]
    widest = scan[-1]
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not (repo and token):
        # A local dry run holds no credentials; a workflow always does. Not read, so say so.
        print(
            "::warning::staging_before not evaluated: no GitHub credentials; "
            f"the plan starts at the direct predecessor {tags[0]}",
            file=sys.stderr,
        )
        return tags[0]
    staging_env = stage_hook_plan("staging").stage_id
    for tag in scan:
        try:
            reading = read_record(
                repo,
                token,
                env=staging_env,
                subject=f"tag:{tag}",
                phase="post",
                event="push",
            )
        except Exception as exc:  # noqa: BLE001 - an unread record is not a base
            print(
                f"::warning::staging_before not evaluated: lookup failed for {tag}: "
                f"{exc}; the plan starts at {widest}",
                file=sys.stderr,
            )
            return widest
        if reading.ok:
            return tag
    print(
        f"::warning::staging_before: no passing staging post record in the last "
        f"{len(scan)} tags; the plan starts at {widest}",
        file=sys.stderr,
    )
    return widest


#: The scan of ``staging_served_pins`` reads the operation records of at most this many tags.
STAGING_SERVED_SCAN_TAGS = 20


def staging_served_pins(
    after: str,
    repo_root: Path,
    app_tags: Mapping[str, str],
) -> dict[str, tuple[str, str]] | None:
    """For each App, ``(release, how we know)`` that Staging runs before the train of ``after``.

    ``("", why)`` means it cannot be told: the caller then treats the App as changed
    (fail closed). ``None`` means there is no earlier release tag.

    A tag that selects no App leaves the old release running, and a red train deploys Apps
    too, so the pins of the tag before say what Staging serves only where that tag applied
    them. The newest release tag whose Staging ``operation`` record applied an App
    (``deploy_outcomes`` ``deployed`` or ``skipped``) decides: Staging runs the pin of that
    tag. The scan goes from the newest tag back to the newest production marker, whose pin
    is the anchor (Staging verified it: production promotes only a verified tag). An App
    whose pin is the new pin in every tag of that range needs no read. A failed deploy, an
    unreadable record, a range longer than ``STAGING_SERVED_SCAN_TAGS`` or a missing GitHub
    token leave the release unknown (#2520).
    """
    tags = prior_release_tags(after, repo_root)
    if not tags:
        return None
    apps = sorted(app_tags)
    markers: list[str] = []
    if RELEASE_TAG_RE.fullmatch(after):
        try:
            markers = [
                m
                for m in _marker_releases(repo_root, subprocess.run)
                if version_key(m) < version_key(after)
            ]
        except SystemExit:
            markers = []
    marker = max(markers, key=version_key, default="")
    #: The range reaches the marker: its pin anchors the Apps that no tag applied.
    anchored = marker in tags and tags.index(marker) <= STAGING_SERVED_SCAN_TAGS
    window = tags[: tags.index(marker)] if anchored else tags[:STAGING_SERVED_SCAN_TAGS]
    pins_at = {tag: load_app_release_tags(repo_root, rev=tag) for tag in window}
    if anchored:
        pins_at[marker] = load_app_release_tags(repo_root, rev=marker)

    found: dict[str, tuple[str, str]] = {}
    if anchored:
        for svc in apps:
            if all(pins_at[tag].get(svc) == app_tags[svc] for tag in [*window, marker]):
                found[svc] = (app_tags[svc], f"unchanged since production tag:{marker}")
    todo = [svc for svc in apps if svc not in found]

    def unknown(why: str) -> dict[str, tuple[str, str]]:
        return {svc: found.get(svc, ("", why)) for svc in apps}

    if todo:
        applied, why = _applied_pins(
            window, todo, pins_at, env=stage_hook_plan("staging").stage_id
        )
        found.update(applied)
        if why:
            return unknown(why)
        todo = [svc for svc in todo if svc not in found]
    if todo and anchored:
        for svc in todo:
            pin = pins_at[marker].get(svc, "")
            found[svc] = (
                (pin, f"production tag:{marker}, no tag after it applied it")
                if pin
                else ("", f"{svc} has no pin at production tag:{marker}")
            )
    elif todo:
        why = (
            f"no operation record of the {len(window)} newest tags applied it and "
            "the production marker is out of reach"
        )
        for svc in todo:
            found[svc] = ("", why)
    return found


def _applied_pins(
    window: Sequence[str],
    todo: Sequence[str],
    pins_at: Mapping[str, Mapping[str, str]],
    *,
    env: str,
    never_ran_is_normal: bool = False,
) -> tuple[dict[str, tuple[str, str]], str]:
    """``({app: (pin, how)}, why)``: the Apps of ``todo`` that the ``operation`` record of a
    tag of ``window`` (newest first) applied, in ``env``. ``why`` is not empty when the scan
    cannot tell (no token, an unreadable record, a missing record that may hide a deploy):
    the Apps not in the first value are then unknown. A failed deploy of an App is an entry
    with an empty pin.

    A tag with no ``operation`` record: a refused ``pre`` record proves that nothing was
    deployed. Staging runs every tag, so any other case may hide a deploy (a crash before the
    upload, an expired artifact) and the release is unknown. Production runs only the tags
    that the owner promotes (``never_ran_is_normal``): no record at all means the tag never
    ran; a ``pre`` record that passed with no ``operation`` record is unknown."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not (repo and token):
        return {}, f"no GitHub token to read the {env} operation records"

    def read(tag: str, phase: str) -> Reading:
        try:
            return read_record(
                repo,
                token,
                env=env,
                subject=f"tag:{tag}",
                phase=phase,
                event="" if never_ran_is_normal else "push",
            )
        except Exception as exc:  # noqa: BLE001 - an unread record is an unknown release
            return Reading(
                EXIT_UNREADABLE,
                f"the {phase} record of tag:{tag} is unread ({exc})",
            )

    found: dict[str, tuple[str, str]] = {}
    left = list(todo)
    for tag in window:
        if not left:
            break
        reading = read(tag, "operation")
        if reading.exit_code == EXIT_UNREADABLE:
            return found, reading.detail
        if reading.record is None:
            refused = read(tag, "pre")
            if refused.exit_code == EXIT_UNREADABLE:
                return found, refused.detail
            if refused.record is None and never_ran_is_normal:
                continue
            if refused.record is None or refused.ok:
                return (
                    found,
                    f"tag:{tag} has no operation record and no refused pre record",
                )
            continue
        outcomes = reading.record.get("deploy_outcomes") or {}
        for svc in list(left):
            outcome = outcomes.get(svc)
            pin = pins_at[tag].get(svc, "")
            if outcome == "failed":
                found[svc] = ("", f"the deploy of {svc} failed in tag:{tag}")
            elif outcome in ("deployed", "skipped") and pin:
                found[svc] = (pin, f"applied by tag:{tag}")
            else:
                continue
            left.remove(svc)
    return found, ""


def _not_yet_in_production(service: str) -> bool:
    try:
        return service_spec(service).not_yet_in_production
    except ValueError:
        return False


#: The production scan reads the operation records of at most this many tags after the marker.
PRODUCTION_SERVED_SCAN_TAGS = 20


def production_served_pins(
    after: str,
    marker: str,
    repo_root: Path,
    app_tags: Mapping[str, str],
) -> dict[str, tuple[str, str]] | None:
    """For each App, ``(release, how we know)`` that production runs before the run of ``after``.

    A production marker is written only after a green run, but a run deploys every unit before
    its gate judges: v4.10.54 deployed all units, ``prod_gate`` failed and no marker was
    written. Production then runs a release that the marker does not name, and a later pin
    that moves back to the marker's release is no change against the marker. The newest tag
    after ``marker`` whose production ``operation`` record applied an App decides; an App that
    no such tag applied runs the pin of ``marker``. ``("", why)`` means it cannot be told (the
    caller selects the App); ``None`` means no tag lies between the marker and ``after``, so
    the marker is the only evidence.
    """
    if not (RELEASE_TAG_RE.fullmatch(after) and RELEASE_TAG_RE.fullmatch(marker)):
        return None
    window = [
        tag
        for tag in prior_release_tags(after, repo_root)
        if version_key(marker) < version_key(tag) < version_key(after)
    ]
    if not window:
        return None
    # An App with no production deployment yet has nothing to compare (``build_plan`` skips it).
    apps = sorted(svc for svc in app_tags if not _not_yet_in_production(svc))
    pins_at = {
        tag: load_app_release_tags(repo_root, rev=tag) for tag in [*window, marker]
    }
    found: dict[str, tuple[str, str]] = {}
    for svc in apps:
        if all(pins_at[tag].get(svc) == app_tags[svc] for tag in [*window, marker]):
            found[svc] = (app_tags[svc], f"unchanged since production tag:{marker}")
    todo = [svc for svc in apps if svc not in found]
    if todo and len(window) > PRODUCTION_SERVED_SCAN_TAGS:
        why = f"{len(window)} tags lie after production tag:{marker}, more than the scan reads"
        return {svc: found.get(svc, ("", why)) for svc in apps}
    applied, why = _applied_pins(
        window,
        todo,
        pins_at,
        env=stage_hook_plan("prod").stage_id,
        never_ran_is_normal=True,
    )
    found.update(applied)
    if why:
        return {svc: found.get(svc, ("", why)) for svc in apps}
    for svc in todo:
        if svc in found:
            continue
        pin = pins_at[marker].get(svc, "")
        found[svc] = (
            (pin, f"production tag:{marker}, no tag after it applied it")
            if pin
            else ("", f"{svc} has no pin at production tag:{marker}")
        )
    return found


def plan_base(
    after: str,
    before: str,
    *,
    promote_prod: bool,
    repo_root: Path,
    previous_tag: bool = False,
) -> str:
    """The ``before`` release of the change set of ``after``.

    Production is cumulative from its own marker (``production_before``): staging-only
    changes of vN+1 and vN+2 are not skipped when vN+3 is promoted. An explicit ``before``
    must equal that marker. Staging starts from ``before``, or from the newest prior tag
    with a passing staging post record (else direct predecessor) when ``previous_tag`` is true.
    """
    if promote_prod:
        marker = production_before(after, repo_root)
        if marker:
            if before and before != marker:
                raise SystemExit(
                    "::error::production before must match current marker release "
                    f"{marker}; got {before}"
                )
            return marker
        if not before:
            raise SystemExit(
                "::error::first production marker requires an explicit known-production "
                "--before release"
            )
        return before
    if before or not previous_tag:
        return before
    return _staging_before_tag(prior_release_tags(after, repo_root))


def releases_between(marker: str, after: str, repo_root: Path) -> list[str]:
    """The release tags newer than ``marker`` up to and including ``after`` (#1563)."""
    listed = subprocess.run(
        ["git", "tag", "--list", "v*.*.*"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(
        (
            t
            for t in listed.stdout.split()
            if RELEASE_TAG_RE.fullmatch(t)
            and version_key(marker) < version_key(t) <= version_key(after)
        ),
        key=version_key,
    )


class ProductionMarkerRejected(Exception):
    """GitHub refused the marker push of the workflow token (#1511)."""


class UnverifiedSdkError(ValueError):
    """App release pins an infra2-sdk version without Canary staging_gate pass (#1635)."""


class UnverifiedPreviewError(ValueError):
    """Non-canary App release has no passing preview.runtime StageRecord on main (#2464)."""


def _resolve_github_repo(
    repo_root: Path,
    runner: Callable[..., subprocess.CompletedProcess],
) -> str:
    """Resolve ``owner/repo`` from env or ``origin`` remote URL."""
    env_repo = (
        os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO") or ""
    ).strip()
    if "/" in env_repo:
        return env_repo
    remote = runner(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if remote.returncode != 0:
        return ""
    url = (remote.stdout or "").strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else ""


def _create_production_marker_via_api(
    marker: str,
    target_sha: str,
    repo: str,
    token: str,
    *,
    opener: Callable[..., Any],
) -> None:
    """Create ``refs/tags/<marker>`` via GitHub Git Data API, verifying immutability (#1511)."""
    headers = github_headers(token, "infra2-reconcile/1.0")
    ref_name = f"refs/tags/{marker}"
    encoded_marker = urllib.parse.quote(marker, safe="/")
    get_req = urllib.request.Request(
        f"{GITHUB_API}/repos/{repo}/git/ref/tags/{encoded_marker}",
        headers=headers,
        method="GET",
    )
    try:
        with opener(get_req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        entries = payload if isinstance(payload, list) else [payload]
        existing = next(
            (
                item
                for item in entries
                if isinstance(item, dict) and item.get("ref") == ref_name
            ),
            None,
        )
        if existing is not None:
            obj = existing.get("object") or {}
            obj_type = str(obj.get("type") or "")
            existing_sha = str(obj.get("sha") or "").strip().lower()
            if obj_type == "tag" and existing_sha:
                tag_req = urllib.request.Request(
                    f"{GITHUB_API}/repos/{repo}/git/tags/{existing_sha}",
                    headers=headers,
                    method="GET",
                )
                with opener(tag_req, timeout=20) as tag_resp:
                    tag_data = json.loads(tag_resp.read().decode("utf-8"))
                existing_sha = (
                    str((tag_data.get("object") or {}).get("sha") or "").strip().lower()
                )
            if existing_sha != target_sha:
                raise SystemExit(
                    f"::error::refusing to move immutable production marker {marker}: "
                    f"{existing_sha[:12]} != {target_sha[:12]}"
                )
            return
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise

    post_req = urllib.request.Request(
        f"{GITHUB_API}/repos/{repo}/git/refs",
        data=json.dumps({"ref": ref_name, "sha": target_sha}).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with opener(post_req, timeout=20):
        return


def record_production_marker(
    release_tag: str,
    repo_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    opener: Callable[..., Any] | None = None,
) -> str:
    """Record a successful explicit production promotion as an immutable tag.

    The marker advances only after all selected production deploys succeed.  A
    retry is idempotent when the existing marker resolves to the same commit;
    moving an existing marker is always refused.
    """
    marker = production_marker_tag(release_tag)
    resolved = runner(
        ["git", "rev-parse", "--verify", f"{release_tag}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if resolved.returncode != 0:
        raise SystemExit(f"::error::cannot resolve production release {release_tag!r}")
    target_sha = resolved.stdout.strip().lower()

    existing = runner(
        ["git", "rev-parse", "--verify", f"refs/tags/{marker}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if existing.returncode == 0:
        existing_sha = existing.stdout.strip().lower()
        if existing_sha != target_sha:
            raise SystemExit(
                f"::error::refusing to move immutable production marker {marker}: "
                f"{existing_sha[:12]} != {target_sha[:12]}"
            )
    else:
        tagged = runner(
            ["git", "tag", marker, target_sha],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if tagged.returncode != 0:
            raise SystemExit(
                f"::error::cannot create production marker {marker}: "
                f"{tagged.stderr.strip()}"
            )
    pushed = runner(
        ["git", "push", "origin", f"refs/tags/{marker}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if pushed.returncode != 0:
        detail = pushed.stderr.strip()
        # Measured in #1511: the Actions token cannot create a ref at a commit whose
        # workflow files differ from main via git push; fall back to Git Data API
        # using the release bot App token when present (#2294).
        if "refusing to allow a GitHub App" in pushed.stderr:
            print(f"::warning::cannot push production marker {marker}: {detail}")
            token = (
                os.environ.get("INFRA2_RELEASE_BOT_APP_TOKEN")
                or os.environ.get("GITHUB_TOKEN")
                or os.environ.get("GH_TOKEN")
                or ""
            ).strip()
            repo = _resolve_github_repo(repo_root, runner)
            if token and repo:
                try:
                    _create_production_marker_via_api(
                        marker,
                        target_sha,
                        repo,
                        token,
                        opener=opener or urllib.request.urlopen,
                    )
                    return marker
                except (
                    urllib.error.HTTPError,
                    urllib.error.URLError,
                    OSError,
                    ValueError,
                ) as api_exc:
                    print(
                        f"::error::GitHub API fallback failed for production marker "
                        f"{marker}: {api_exc}"
                    )
                    raise ProductionMarkerRejected(
                        f"cannot push production marker {marker}: {detail} "
                        f"(GitHub API fallback failed: {api_exc})"
                    ) from api_exc
            raise ProductionMarkerRejected(
                f"cannot push production marker {marker}: {detail}"
            )
        raise SystemExit(f"::error::cannot push production marker {marker}: {detail}")
    return marker


def changed_files_from_git(
    repo_root: Path, before: str | None, after: str
) -> list[str]:
    """Return changed files between two release tags (``before``..``after``).

    ``before`` is the previous release tag; when it is empty/all-zero (the first
    release has no predecessor) diff the tagged commit itself instead of a
    nonexistent range.
    """

    if before and not is_zero_sha(before):
        cmd = ["git", "diff", "--name-only", before, after]
    else:
        cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", after]
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        check=True,
        text=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def iac_pinned_services() -> list[str]:
    services: list[str] = []
    for service in all_service_keys():
        spec = service_spec(service)
        if spec.iac_pinned:
            services.append(service)
    return sorted(services)


def _parse_repos_yaml_release_tags(raw_text: str) -> dict[str, str]:
    data = safe_load_text(yaml, raw_text) or {}
    return parse_repos_yaml_release_tags(data)


def load_app_release_tags(
    repo_root: Path = REPO_ROOT,
    *,
    rev: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, str]:
    """Read App ``release_tag`` entries from ``harness/repos.yaml`` at ``rev`` or working tree."""
    if rev and not is_zero_sha(rev):
        shown = runner(
            ["git", "show", f"{rev}:{HARNESS_REPOS_PATH}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if shown.returncode != 0:
            return {}
        return _parse_repos_yaml_release_tags(shown.stdout or "")
    target = Path(repo_root) / HARNESS_REPOS_PATH
    if not target.is_file():
        return {}
    return _parse_repos_yaml_release_tags(target.read_text(encoding="utf-8"))


def changed_app_services_from_repos_yaml(
    repo_root: Path = REPO_ROOT,
    *,
    before: str | None = None,
    after: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, str]:
    """Return ``{service: reason}`` for Apps whose ``release_tag`` changed in ``harness/repos.yaml``."""
    after_tags = load_app_release_tags(repo_root, rev=after, runner=runner)
    if not after_tags:
        after_tags = load_app_release_tags(repo_root, rev=None, runner=runner)
    before_tags = (
        load_app_release_tags(repo_root, rev=before, runner=runner)
        if before and not is_zero_sha(before)
        else {}
    )
    selected: dict[str, str] = {}
    for service, after_tag in sorted(after_tags.items()):
        before_tag = before_tags.get(service)
        if before_tag != after_tag:
            detail = f"{before_tag} -> {after_tag}" if before_tag else after_tag
            selected[service] = f"release_tag in {HARNESS_REPOS_PATH} ({detail})"
    if not selected and not before_tags:
        for service, after_tag in sorted(after_tags.items()):
            selected[service] = f"release_tag in {HARNESS_REPOS_PATH} ({after_tag})"
    return selected


def locked_sdk_version_for_app_ref(
    service: str,
    ref: str,
    *,
    repo_root: Path = REPO_ROOT,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> str:
    """Fetch ``<app_repo>@<ref>:<sdk_lock>`` and extract its SDK version via ``common.core._sdk_wire`` (#1635)."""
    run = runner or subprocess.run
    repo_slug = APP_SOURCES.get(service)
    if not repo_slug:
        raise ValueError(f"unknown app service {service!r}")
    locks = load_app_sdk_locks(repo_root / HARNESS_REPOS_PATH)
    lock_rel = locks.get(service) or APP_SDK_LOCKS.get(service)
    if not lock_rel:
        raise ValueError(f"no sdk_lock configured for {service!r}")
    res = run(
        [
            "gh",
            "api",
            f"/repos/{repo_slug}/contents/{lock_rel}?ref={ref}",
            "-H",
            "Accept: application/vnd.github.raw",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise ValueError(
            f"failed to fetch {repo_slug}:{lock_rel}@{ref} ({detail or f'exit {res.returncode}'})"
        )
    label = f"{repo_slug}:{lock_rel}@{ref}"
    _ = sdk_requirement_from_lock_text(res.stdout, label=label)
    return sdk_version_from_lock_text(res.stdout, label=label)


def default_github_repository() -> str:
    """Return ``GITHUB_REPOSITORY`` or the default ``wangzitian0/infra2`` slug."""
    return (os.environ.get("GITHUB_REPOSITORY") or "").strip() or "wangzitian0/infra2"


def _canary_app_services(repo_root: Path = REPO_ROOT) -> frozenset[str]:
    """Service keys of Canary Apps in ``harness/apps.yaml`` (they prove themselves)."""
    apps_path = Path(repo_root) / "harness" / "apps.yaml"
    if not apps_path.is_file():
        return frozenset()
    try:
        from common.deploy.instance_names import load_app_rows

        return frozenset(
            f"{row.id}/app"
            for row in load_app_rows(apps_path)
            if row.release_line is not None
        )
    except (FileNotFoundError, ValueError):
        return frozenset()


def assert_app_sdk_version_verified(
    service: str,
    app_tag: str,
    *,
    repo_root: Path = REPO_ROOT,
    verdicts: Mapping[str, tuple[bool, str]] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    sdk_version: str = "",
) -> str:
    """Reject an App tag whose locked SDK has no Canary proof (``canary_lines`` proof rule, #2239).

    ``sdk_version`` is the locked SDK of ``app_tag`` when the caller already read it.
    ``verdicts`` (``version -> (ok, reason)``) replaces the read of the stage records.
    """
    if service in _canary_app_services(repo_root):
        return app_tag.strip().removeprefix("v")
    sdk_ver = sdk_version or locked_sdk_version_for_app_ref(
        service,
        app_tag,
        repo_root=repo_root,
        runner=runner,
    )
    if not in_app_sdk_range(sdk_ver):
        low, high = APP_SDK_RANGE
        raise UnverifiedSdkError(
            f"{service}@{app_tag} pins infra2-sdk {sdk_ver}, outside the accepted app "
            f"range [{low}, {high}) of common/deploy/canary_lines.py"
        )
    found = (
        dict(verdicts)
        if verdicts is not None
        else read_sdk_pin_verdicts(
            [sdk_ver], repo=default_github_repository(), repo_root=repo_root
        )
    )
    ok, reason = found.get(sdk_ver, (False, "no verdict"))
    if not ok:
        raise UnverifiedSdkError(
            f"{service}@{app_tag} pins infra2-sdk {sdk_ver}: {reason}"
        )
    return sdk_ver


def assert_app_sdk_versions_verified(
    pins: Sequence[tuple[str, str]],
    *,
    repo_root: Path = REPO_ROOT,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[tuple[str, str], str]:
    """Check the locked SDK of each ``(service, app_tag)`` with one scan of the stage records.

    The scan stops when the Canary line of each locked SDK version is decided.
    """
    unique = list(dict.fromkeys(pins))
    if not unique:
        return {}
    canary_svcs = _canary_app_services(repo_root)
    locked = {
        (svc, tag): (
            tag.strip().removeprefix("v")
            if svc in canary_svcs
            else locked_sdk_version_for_app_ref(
                svc, tag, repo_root=repo_root, runner=runner
            )
        )
        for svc, tag in unique
    }
    in_range = [
        v
        for (svc, _), v in locked.items()
        if svc not in canary_svcs and in_app_sdk_range(v)
    ]
    verdicts = (
        read_sdk_pin_verdicts(
            in_range, repo=default_github_repository(), repo_root=repo_root
        )
        if in_range
        else {}
    )
    return {
        (svc, tag): assert_app_sdk_version_verified(
            svc,
            tag,
            repo_root=repo_root,
            verdicts=verdicts,
            runner=runner,
            sdk_version=locked[(svc, tag)],
        )
        for svc, tag in unique
    }


def _is_production_pin(
    service: str,
    tag: str,
    *,
    repo_root: Path,
    runner: Callable[..., subprocess.CompletedProcess],
) -> bool:
    """True when ``service`` already shipped ``tag`` under a ``production/v*.*.*`` marker."""
    listed = runner(
        [
            "git",
            "-C",
            str(repo_root),
            "tag",
            "--list",
            f"{PRODUCTION_MARKER_PREFIX}v*.*.*",
            "--sort=-version:refname",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        return False
    for marker in listed.stdout.splitlines()[:25]:
        cleaned = marker.strip()
        if not cleaned:
            continue
        try:
            pinned = load_app_release_tags(repo_root, rev=cleaned)
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        if pinned.get(service) == tag:
            return True
    return False


def _has_executed_failed_preview_gate(record: Mapping[str, Any] | None) -> bool:
    """True when ``record`` contains a ``preview_gate`` check that ran and failed."""
    if not isinstance(record, Mapping):
        return False
    for check in record.get("checks") or ():
        if not isinstance(check, Mapping):
            continue
        if str(check.get("name") or "") == "preview_gate" and check.get("ok") is False:
            detail = str(check.get("detail") or "").strip().lower()
            if detail != "not run":
                return True
    return False


def _cochange_contract_exempt(
    service: str,
    sha: str,
    reading: Any,
    *,
    base: str,
    repo_root: Path,
    runner: Callable[..., subprocess.CompletedProcess],
) -> bool:
    """Allow a contract co-change PR only when all three deterministic conditions hold."""
    if not base or _has_executed_failed_preview_gate(getattr(reading, "record", None)):
        return False
    from common.deploy.app_contract import verify_app_manifests
    from common.security.manifest_model import BindingGap

    try:
        verify_app_manifests(
            service,
            source_sha=sha,
            deploy_type="preview",
            iac_ref=base,
            repo_root=repo_root,
            runner=runner,
        )
        return False
    except BindingGap:
        pass
    except Exception:  # noqa: BLE001 - non-BindingGap error or transport issue must not exempt
        return False
    try:
        verify_app_manifests(
            service,
            source_sha=sha,
            deploy_type="preview",
            iac_ref="main",
            repo_root=repo_root,
            runner=runner,
        )
    except Exception:  # noqa: BLE001 - current checkout still fails contract
        return False
    return True


def assert_app_preview_verified(
    pins: Sequence[tuple[str, str]] | Mapping[str, str],
    *,
    repo_root: Path = REPO_ROOT,
    base: str = "",
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> None:
    """Verify non-canary App pins against ``preview.runtime`` StageRecords on ``main`` (#2464)."""
    items = list(dict.fromkeys(pins.items() if isinstance(pins, Mapping) else pins))
    if not items:
        return
    apps_yaml = repo_root / "harness" / "apps.yaml"
    preview_map = preview_apps(apps_yaml) if apps_yaml.is_file() else dict(APP_SOURCES)
    preview_pins = [(svc, tag) for svc, tag in items if svc in preview_map]
    if not preview_pins:
        return
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        raise RuntimeError(
            "GITHUB_TOKEN is not set; cannot read preview.runtime stage records"
        )
    infra_repo = default_github_repository()
    artifacts_cache: list[dict[str, Any]] = []
    cmd_runner = runner or subprocess.run
    for svc, tag in preview_pins:
        app_repo = preview_map[svc]
        try:
            sha = resolve_to_sha(tag, repo=git_url(app_repo), runner=cmd_runner)
        except ValueError as exc:
            if "not found in" in str(exc):
                raise UnverifiedPreviewError(f"{svc}@{tag}: {exc}") from exc
            raise RuntimeError(str(exc)) from exc
        reading = read_preview_ancestor_record(
            infra_repo,
            app_repo,
            sha,
            token,
            env="preview.runtime",
            phase="post",
            event="workflow_dispatch",
            on_main=True,
            artifacts_cache=artifacts_cache,
        )
        if reading.exit_code == EXIT_REFUSED:
            # A waiver is not a pass: the log says that the Preview record was not evaluated.
            # The detail comes from a record: one line, so it cannot start a workflow command.
            detail = " ".join(str(reading.detail).split())
            if _is_production_pin(svc, tag, repo_root=repo_root, runner=cmd_runner):
                print(
                    f"::notice::{svc}@{tag} ({sha[:12]}): Preview not evaluated, waived "
                    f"because the release runs in production ({detail})"
                )
                continue
            if _cochange_contract_exempt(
                svc,
                sha,
                reading,
                base=base,
                repo_root=repo_root,
                runner=cmd_runner,
            ):
                print(
                    f"::notice::{svc}@{tag} ({sha[:12]}): Preview not evaluated, waived by "
                    f"the contract co-change exemption ({detail})"
                )
                continue
            raise UnverifiedPreviewError(f"{svc}@{tag} ({sha[:12]}): {reading.detail}")
        if not reading.ok:
            raise RuntimeError(f"{svc}@{tag} ({sha[:12]}): {reading.detail}")


def _staging_defer_red_canary_reproof(
    pins: Sequence[tuple[str, str]],
    exc: UnverifiedSdkError,
    *,
    after: str,
    repo_root: Path = REPO_ROOT,
) -> str:
    """Defer a Staging red-Canary revocation to Wave 1 re-proof when prior proof exists.

    Production never calls this helper. Never-proved SDK versions, out-of-range pins,
    and pins newer than the release's Canary line still raise ``exc`` in ``run_pre``.
    """
    if "has red checks" not in str(exc):
        raise exc
    canary_svcs = _canary_app_services(repo_root)
    non_canary = [
        (svc, tag) for svc, tag in dict.fromkeys(pins) if svc not in canary_svcs
    ]
    if not non_canary:
        raise exc
    try:
        lines_at_after = deployed_canary_lines(after, repo_root)
    except (ValueError, OSError, subprocess.SubprocessError) as line_exc:
        raise exc from line_exc
    locked: dict[tuple[str, str], str] = {}
    for svc, tag in non_canary:
        sdk_ver = locked_sdk_version_for_app_ref(svc, tag, repo_root=repo_root)
        if not in_app_sdk_range(sdk_ver):
            raise exc
        served = canary_line_for_version(sdk_ver, lines_at_after)
        if served is None or version_key(sdk_ver) > version_key(served.version):
            raise exc
        locked[(svc, tag)] = sdk_ver

    versions = list(dict.fromkeys(locked.values()))
    repo = default_github_repository()
    verdicts = read_sdk_pin_verdicts(versions, repo=repo, repo_root=repo_root)
    revoked_versions: list[str] = []
    for sdk_ver in versions:
        ok, reason = verdicts.get(sdk_ver, (False, "no verdict"))
        if ok:
            continue
        if "has red checks" not in reason:
            raise exc
        revoked_versions.append(sdk_ver)
    if not revoked_versions:
        raise exc
    prior = read_sdk_pin_prior_proofs(revoked_versions, repo=repo, repo_root=repo_root)
    for sdk_ver in revoked_versions:
        prior_ok, _ = prior.get(sdk_ver, (False, "no prior proof"))
        if not prior_ok:
            raise exc
    return "deferred red Canary revocation to Wave 1 re-proof for SDK " + ", ".join(
        revoked_versions
    )


#: Deepens the depth-1 hook checkout to the full history of a release tag. The checkout holds
#: the tag's own commit, so a plain tag fetch sends nothing and leaves it shallow. `--unshallow`
#: is not used: git refuses it on a complete repository.
_FULL_HISTORY_DEPTH = "--depth=2147483647"


def _slot_release_ref(
    manifest: RuntimeHooksManifest | Path,
    slots: Sequence[str],
    version_ref: str,
) -> str:
    """Return ``version_ref`` when any requested slot declares ``checkout_lineage=True``."""
    if not isinstance(manifest, RuntimeHooksManifest):
        return ""
    return version_ref if any(slot_checkout_lineage(manifest, s) for s in slots) else ""


def resolve_app_hook_cwd(
    service: str,
    source_sha: str,
    *,
    release_ref: str = "",
    repo_root: Path = REPO_ROOT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[Path, tempfile.TemporaryDirectory[str] | None]:
    """Return ``(app_cwd, temp_dir_or_none)`` containing an App checkout at ``source_sha`` (#1416).

    A ``vX.Y.Z`` ``release_ref`` is also fetched as a tag with its full commit history and no
    file contents (#1567). A depth-1 fetch of one commit carries no tag names, so an App check
    that runs ``git rev-parse <tag>^{commit}`` fails. Full history is on purpose: a check that
    dates a name with ``git log -S`` on a one-commit history gets the release date and not the
    date that the name first appeared.
    """
    repo_slug = APP_SOURCES.get(service, "")
    if not repo_slug:
        return Path(repo_root), None
    tmp_dir = tempfile.TemporaryDirectory(
        prefix=f"infra2-hook-{service.replace('/', '-')}-"
    )
    checkout_dir = Path(tmp_dir.name)
    try:
        runner(
            ["git", "init", "-q"],
            cwd=checkout_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        runner(
            ["git", "remote", "add", "origin", git_url(repo_slug)],
            cwd=checkout_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        runner(
            ["git", "fetch", "--depth", "1", "origin", source_sha],
            cwd=checkout_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        runner(
            ["git", "checkout", "-q", "FETCH_HEAD"],
            cwd=checkout_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        if RELEASE_TAG_RE.fullmatch(release_ref):
            fetched = runner(
                [
                    "git",
                    "fetch",
                    "-q",
                    "--filter=blob:none",
                    _FULL_HISTORY_DEPTH,
                    "origin",
                    "refs/tags/v*:refs/tags/v*",
                ],
                cwd=checkout_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            has_tag = (
                fetched.returncode == 0
                and runner(
                    [
                        "git",
                        "rev-parse",
                        "--verify",
                        "--quiet",
                        f"refs/tags/{release_ref}^{{commit}}",
                    ],
                    cwd=checkout_dir,
                    capture_output=True,
                    text=True,
                    check=False,
                ).returncode
                == 0
            )
            if not has_tag:
                # The checkout stays valid. The App check reports the missing tag itself.
                sys.stderr.write(
                    f"::warning::release tag {release_ref} was not fetched for {service}: "
                    f"{(fetched.stderr or fetched.stdout or '').strip()}\n"
                )
        return checkout_dir, tmp_dir
    except Exception:
        tmp_dir.cleanup()
        return Path(repo_root), None


def audit_app_hooks(
    repo_root: Path = REPO_ROOT,
    *,
    services: Sequence[str] = (),
    manifest_fetcher: Callable[[str], bytes] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ambient_env: Mapping[str, str] | None = None,
    pinned_tags: Mapping[str, str] | None = None,
    slots: Sequence[str] | None = None,
    target_env: str = "staging",
) -> dict[str, object]:
    """Validate ``runtime-hooks.manifest.json`` contracts for registered Apps (#1416).

    Names mode (``ambient_env`` is None) checks each ``required_env`` name against the
    runner sources. Value mode also builds the env of each slot from ``ambient_env`` and
    fails on a missing or empty value (#1633). ``pinned_tags`` and ``slots`` narrow the check
    to the release train: the pins at the deploy ref, and only the stage slots.
    """
    target_services = (
        [str(s) for s in services if str(s)] if services else sorted(APP_SOURCES.keys())
    )
    if pinned_tags is None:
        pinned_tags = load_app_release_tags(repo_root, runner=runner)
    checked: dict[str, dict[str, object]] = {}
    errors: list[str] = []

    for service in target_services:
        repo_slug = APP_SOURCES.get(service)
        if not repo_slug:
            errors.append(f"unknown app service {service!r}")
            continue
        pinned_tag = pinned_tags.get(service, "")
        manifest: RuntimeHooksManifest | None = None
        source = ""
        try:
            ref = pinned_tag or "main"
            resolved = resolve_image_ref(ref, repo=git_url(repo_slug), runner=runner)
            manifest = fetch_hooks_manifest(
                service,
                resolved.sha.lower(),
                hooks_path=app_hooks_manifest_path(service, repo_root),
                manifest_fetcher=manifest_fetcher,
            )
            source = (
                f"{repo_slug}@{resolved.sha[:12]}:"
                f"{app_hooks_manifest_path(service, repo_root)}"
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{service}: {exc}")
            checked[service] = {"ok": False, "error": str(exc)}
            continue

        supplied = set(HOOK_RUNNER_SECRET_NAMES) | set(HOOK_RUNNER_CONTEXT_ENV)
        slot_errors: list[str] = []
        if manifest.schema_version not in ACCEPTED_HOOK_SCHEMA_VERSIONS:
            slot_errors.append(
                f"expected schema_version in {list(ACCEPTED_HOOK_SCHEMA_VERSIONS)}, "
                f"got {manifest.schema_version!r}"
            )
        for slot_name in slots or HOOK_SLOTS:
            for cell in schema3_empty_cells(manifest, slot_name):
                slot_errors.append(
                    f"no check runs in cell {cell!r} (slot {slot_name!r})"
                )
            for env_name in schema3_required_env(manifest, slot_name):
                if env_name not in supplied:
                    message = f"unsupplied required_env {env_name!r}"
                    if message not in slot_errors:
                        slot_errors.append(message)
            if ambient_env is None:
                continue
            try:
                hook_env_for_slot(
                    manifest,
                    slot_name,
                    app_url=_app_url_for(service, target_env, "zitian.party"),
                    environment="production"
                    if target_env in ("prod", "production")
                    else "staging",
                    version_ref=pinned_tag or "main",
                    ambient_env=ambient_env,
                    commit_sha=resolved.sha.lower(),
                )
            except ValueError as exc:
                slot_errors.append(f"{slot_name}: {exc}")
        if slot_errors:
            errors.extend(f"{service}: {err}" for err in slot_errors)
            checked[service] = {
                "ok": False,
                "source": source,
                "pinned_tag": pinned_tag,
                "errors": slot_errors,
            }
        else:
            checked[service] = {
                "ok": True,
                "source": source,
                "pinned_tag": pinned_tag,
                "slots": list(slots or HOOK_SLOTS),
            }

    return {
        "ok": len(errors) == 0,
        "services": checked,
        "errors": errors,
    }


def _missing_env_errors(audit: Mapping[str, object]) -> dict[str, str]:
    """Return ``{service: message}`` for each audited service with a missing hook env value."""
    failures: dict[str, str] = {}
    for service, info in dict(audit.get("services", {})).items():  # type: ignore[call-overload]
        lines = [e for e in info.get("errors", ()) if "missing required hook env:" in e]
        if lines:
            failures[service] = f"{service}: " + "; ".join(lines)
    return failures


def _app_url_for(service: str, target_env: str, domain: str) -> str:
    """Return the public URL of an App service in ``target_env``."""
    norm_env = "prod" if target_env in ("prod", "production") else "staging"
    return app_compose_env_config(service, norm_env).app_url(
        domain=domain_for_service(service) or domain
    )


def resolve_app_hook_coordinates(
    service: str,
    *,
    repo_root: Path = REPO_ROOT,
    after: str = "",
    target_env: str = "staging",
    domain: str = "zitian.party",
    source_sha: str = "",
    app_url: str = "",
    version_ref: str = "",
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[str, str, str]:
    """Resolve ``(version_ref, source_sha, app_url)`` for an App hook invocation (#1416).

    A given ``version_ref`` is the release to resolve; else the pin at ``after`` is."""
    repo_slug = APP_SOURCES.get(service)
    if not repo_slug:
        raise ValueError(f"unknown app service {service!r}")
    if not version_ref:
        tags = load_app_release_tags(
            repo_root, rev=after or None, runner=runner
        ) or load_app_release_tags(repo_root, rev=None, runner=runner)
        version_ref = tags.get(service) or after or "main"
    resolved_sha = source_sha.strip()
    if not resolved_sha:
        resolved = resolve_image_ref(
            version_ref, repo=git_url(repo_slug), runner=runner
        )
        resolved_sha = resolved.sha.lower()
    return (
        version_ref,
        resolved_sha,
        app_url.strip() or _app_url_for(service, target_env, domain),
    )


def _parse_hook_slots(slot_spec: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated hook slot specification (#1493)."""
    raw_items = [part.strip() for part in str(slot_spec).split(",") if part.strip()]
    if not raw_items:
        raise ValueError("hook slot specification must name at least one slot")
    seen: list[str] = []
    for item in raw_items:
        if item not in HOOK_SLOTS:
            raise ValueError(f"unknown hook slot {item!r}; allowed: {list(HOOK_SLOTS)}")
        if item not in seen:
            seen.append(item)
    return tuple(seen)


def _hook_env_failure(
    service: str,
    slot: str,
    environment: str,
    app_url: str,
    version_ref: str,
    message: str,
) -> HookRunResult:
    """Return the failed result of a hook slot that never ran because of a missing env name."""
    return HookRunResult(
        service=service,
        slot=slot,
        environment=environment,
        app_url=app_url,
        version_ref=version_ref,
        status="fail",
        exit_code=1,
        duration_seconds=0.0,
        summary=message,
        stderr_tail=message,
    )


_HOOK_HEARTBEAT_SECONDS = 30.0
_VERDICT_CACHE_LOCK = threading.Lock()


def hook_verdict_key(
    service: str,
    source_sha: str,
    slot: str,
    environment: str,
    manifest: RuntimeHooksManifest | Mapping[str, object],
    *,
    checks: Collection[str] = (),
) -> str:
    """Return the deterministic SHA-256 verdict key for S4.1/S4.2 dedup (#1602).

    ``checks`` names the subset of the cell that ran (one audit segment, #2545): a segment
    never reuses the cached pass of another segment or of the whole cell.
    """
    manifest_dict = (
        manifest.to_dict() if hasattr(manifest, "to_dict") else dict(manifest)
    )
    manifest_hash = hashlib.sha256(
        json.dumps(manifest_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload: dict[str, object] = {
        "service": service,
        "source_sha": source_sha,
        "slot": slot,
        "environment": environment,
        "manifest_hash": manifest_hash,
    }
    if checks:
        payload["checks"] = sorted(set(checks))
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _resolve_verdict_cache_path(verdict_cache_path: Path | None) -> Path | None:
    if verdict_cache_path is not None:
        return Path(verdict_cache_path)
    raw = os.environ.get("INFRA2_HOOK_VERDICT_CACHE", "").strip()
    return Path(raw) if raw else None


def _should_force_hook_replay(force_replay: bool | None) -> bool:
    if force_replay is not None:
        return force_replay
    return os.environ.get("GITHUB_EVENT_NAME", "") not in ("", "schedule")


def _cached_pass_result(
    cache_path: Path | None,
    key: str,
    *,
    service: str,
    slot: str,
    environment: str,
    app_url: str,
    version_ref: str,
    force_replay: bool,
) -> HookRunResult | None:
    if cache_path is None or force_replay:
        return None
    with _VERDICT_CACHE_LOCK:
        if not cache_path.is_file():
            return None
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    entry = data.get(key) if isinstance(data, Mapping) else None
    if not isinstance(entry, Mapping) or entry.get("status") != "pass":
        return None
    return HookRunResult(
        service=service,
        slot=slot,
        environment=environment,
        app_url=app_url,
        version_ref=version_ref,
        status="pass",
        exit_code=0,
        duration_seconds=0.0,
        summary=f"skipped cached pass verdict ({key[:12]})",
    )


def _record_hook_verdict(cache_path: Path | None, key: str, res: HookRunResult) -> None:
    if cache_path is None:
        return
    with _VERDICT_CACHE_LOCK:
        data: dict[str, object] = {}
        if cache_path.is_file():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        data[key] = {
            "status": res.status,
            "exit_code": res.exit_code,
            "service": res.service,
            "slot": res.slot,
            "environment": res.environment,
        }
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(data, indent=2, sort_keys=True), encoding="utf-8"
        )


def _run_hook_slot_or_fail(
    manifest: RuntimeHooksManifest,
    slot: str,
    *,
    app_url: str,
    environment: str,
    version_ref: str,
    heartbeat_seconds: float = _HOOK_HEARTBEAT_SECONDS,
    **kwargs: object,
) -> tuple[HookRunResult, str | None]:
    """Run one hook slot with a periodic stderr heartbeat; missing env names return a failed result."""
    started = time.monotonic()
    stop_event = threading.Event()
    sys.stderr.write(f"[hook-start] {manifest.service}:{slot} ({environment})\n")
    sys.stderr.flush()

    def _emit_heartbeat() -> None:
        while not stop_event.wait(heartbeat_seconds):
            elapsed = time.monotonic() - started
            sys.stderr.write(
                f"[hook-heartbeat] {manifest.service}:{slot} ({environment}) "
                f"running ({elapsed:.1f}s)\n"
            )
            sys.stderr.flush()

    heartbeat_thread = threading.Thread(target=_emit_heartbeat, daemon=True)
    heartbeat_thread.start()
    try:
        res = execute_app_hook_slot(
            manifest,
            slot,
            app_url=app_url,
            environment=environment,
            version_ref=version_ref,
            **kwargs,  # type: ignore[arg-type]
        )
    except ValueError as exc:
        if "missing required hook env:" not in str(exc):
            raise
        message = str(exc)
        return (
            _hook_env_failure(
                manifest.service, slot, environment, app_url, version_ref, message
            ),
            message,
        )
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=1.0)
    elapsed = time.monotonic() - started
    sys.stderr.write(
        f"[hook-done] {manifest.service}:{slot} ({environment}) "
        f"status={res.status} ({elapsed:.1f}s)\n"
    )
    sys.stderr.flush()
    return res, None


def _build_hook_result_entry(
    res: HookRunResult,
    *,
    service: str,
    slot: str,
    app_url: str,
    source_sha: str,
    hook_cwd: Path,
    missing_env_error: str | None = None,
    verdict_key: str = "",
    skipped_cached: bool = False,
    line: str = "",
) -> dict[str, object]:
    entry = res.to_dict()
    entry["service"] = service
    entry["service_id"] = service
    entry["slot"] = slot
    if line:
        entry["line"] = line
    entry["ok"] = res.status == "pass"
    entry["app_url"] = app_url
    entry["source_sha"] = source_sha
    entry["cwd"] = str(hook_cwd)
    if verdict_key:
        entry["verdict_key"] = verdict_key
    if skipped_cached:
        entry["skipped_cached"] = True
    if missing_env_error is not None:
        entry["missing_env_error"] = missing_env_error
    return entry


def _run_hook_slot_with_dedup(
    manifest: RuntimeHooksManifest,
    slot: str,
    *,
    service: str,
    app_url: str,
    environment: str,
    version_ref: str,
    source_sha: str,
    hook_cwd: Path,
    verdict_cache_path: Path | None = None,
    force_replay: bool | None = None,
    heartbeat_seconds: float = _HOOK_HEARTBEAT_SECONDS,
    line: str = "",
    only: Collection[str] = (),
    **kwargs: object,
) -> tuple[HookRunResult, dict[str, object]]:
    """Run one hook slot of ``service``, or reuse its cached pass.

    ``line`` is the SDK version of a Canary line (#2239): each line has its own cache key
    and its own check name, and its rows get it as ``CANARY_LINE_VERSION``. ``only`` runs
    those checks of the cell (one audit segment, #2545) and joins the cache key.
    """
    if line:
        ambient = kwargs.get("ambient_env")
        kwargs["ambient_env"] = {
            **(os.environ if ambient is None else ambient),  # type: ignore[dict-item]
            "CANARY_LINE_VERSION": line,
        }
    if only:
        kwargs["only"] = tuple(only)
    key = hook_verdict_key(
        f"{service}#{line}" if line else service,
        source_sha,
        slot,
        environment,
        manifest,
        checks=only,
    )
    cache_path = _resolve_verdict_cache_path(verdict_cache_path)
    effective_force = _should_force_hook_replay(force_replay)
    cached = _cached_pass_result(
        cache_path,
        key,
        service=service,
        slot=slot,
        environment=environment,
        app_url=app_url,
        version_ref=version_ref,
        force_replay=effective_force,
    )
    if cached is not None:
        return cached, _build_hook_result_entry(
            cached,
            service=service,
            slot=slot,
            app_url=app_url,
            source_sha=source_sha,
            hook_cwd=hook_cwd,
            verdict_key=key,
            skipped_cached=True,
            line=line,
        )
    res, missing_env_error = _run_hook_slot_or_fail(
        manifest,
        slot,
        app_url=app_url,
        environment=environment,
        version_ref=version_ref,
        heartbeat_seconds=heartbeat_seconds,
        service_id=service,
        commit_sha=source_sha,
        **kwargs,
    )
    _record_hook_verdict(cache_path, key, res)
    return res, _build_hook_result_entry(
        res,
        service=service,
        slot=slot,
        app_url=app_url,
        source_sha=source_sha,
        hook_cwd=hook_cwd,
        missing_env_error=missing_env_error,
        verdict_key=key,
        line=line,
    )


def applied_services(applied: Sequence[DeployCommand]) -> set[str]:
    """The services that ``applied`` deploys: one command can name several."""
    return {
        part.strip()
        for cmd in applied
        for part in cmd.service.split(",")
        if part.strip()
    }


def hook_prover(service: str, *, target_env: str = "staging") -> str:
    """The service whose ``smoke`` hook runs after a deploy of a service with no hooks.

    The App of a companion, else the newest in-env Canary App: its health is green only when its
    writes to Postgres, Redis and S3 pass. It does not test the deployed service itself (#2181).
    """
    app = f"{service.split('/', 1)[0]}/app"
    if app in APP_SOURCES:
        return app
    env_name = _env_name(target_env)
    canary_svcs = sorted(_canary_app_services())
    fallback = canary_svcs[0] if canary_svcs else NO_CANARY_SERVICE
    try:
        lines = [
            line
            for line in canary_lines()
            if not (env_name == "production" and not _canary_line_in_production(line))
        ]
        return lines[0].service if lines else fallback
    except ValueError:
        return fallback


def run_post_deploy_app_hooks(
    plan: ReconcilePlan,
    applied: Sequence[DeployCommand],
    *,
    services: Collection[str] | None = None,
    repo_root: Path = REPO_ROOT,
    after: str = "",
    target_env: str = "staging",
    domain: str = "zitian.party",
    slot: str = "smoke",
    manifest_fetcher: Callable[[str], bytes] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    verdict_cache_path: Path | None = None,
    force_replay: bool | None = None,
    heartbeat_seconds: float = _HOOK_HEARTBEAT_SECONDS,
    canary_deployed: bool = True,
    max_workers: int | None = None,
    service_digests: Mapping[str, str] | None = None,
) -> list[dict[str, object]]:
    """Execute post-deploy verification hook slot(s) for each deployed App or local service (#1416, #1493, #1521).

    ``services`` replaces the deployed services: the provers of services with no hooks.
    Independent services run concurrently (bounded pool) while slots within a service stay serial.
    """
    slots = _parse_hook_slots(slot)
    local_manifests = _discover_local_service_hook_manifests(repo_root)
    hooked_services = {
        service
        for service in (applied_services(applied) if services is None else services)
        if service in APP_SOURCES
        or service in local_manifests
        or service in LOCAL_SERVICE_HOOK_MANIFESTS
    }

    def _run_for_service(service: str) -> list[dict[str, object]]:
        rel_local = local_manifests.get(service) or LOCAL_SERVICE_HOOK_MANIFESTS.get(
            service
        )
        local_path = (Path(repo_root) / rel_local) if rel_local else None
        if service not in APP_SOURCES and local_path is not None:
            if not local_path.is_file():
                local_path = REPO_ROOT / rel_local  # type: ignore[arg-type]
            manifest = load_hooks_manifest(local_path)
            version_ref = after or "main"
            source_sha = after or "local"
            app_url = _local_service_app_url(service, target_env, domain)
            hook_cwd = local_path.parent
            tmp_checkout = None
        else:
            version_ref = plan.app_release_tags.get(service) or after
            _, source_sha, app_url = resolve_app_hook_coordinates(
                service,
                repo_root=repo_root,
                after=after,
                target_env=target_env,
                domain=domain,
                runner=runner,
            )
            manifest = fetch_hooks_manifest(
                service,
                source_sha,
                manifest_fetcher=manifest_fetcher,
            )
            hook_cwd, tmp_checkout = resolve_app_hook_cwd(
                service,
                source_sha,
                release_ref=_slot_release_ref(manifest, slots, version_ref),
                repo_root=repo_root,
                runner=runner,
            )
        svc_results: list[dict[str, object]] = []
        hook_env_name = _env_name(target_env)
        # Canary lines run their hooks once per line with line-tagged check names (#2239).
        canary_svcs = _canary_app_services(repo_root)
        canary_for_service = (
            [
                line
                for line in deployed_canary_lines(after, repo_root)
                if line.service == service
            ]
            if service in canary_svcs
            else []
        )
        targets = (
            [
                (f"https://{line.host(hook_env_name)}", line.version)
                for line in canary_for_service
            ]
            if canary_for_service
            else [(app_url, "")]
        )
        extra_hook_ambient: dict[str, str] | None = None
        if service_digests:
            from common.deploy.steps.app_rollout import service_exposes_health_digest

            resolved_digest = str(service_digests.get(service) or "").strip()
            if resolved_digest and service_exposes_health_digest(service):
                extra_hook_ambient = {
                    **os.environ,
                    "APP_IMAGE_DIGEST": resolved_digest,
                }
        try:
            for target_url, line_version in targets:
                target_ambient = extra_hook_ambient
                if line_version and service_digests:
                    from common.deploy.steps.app_rollout import (
                        service_exposes_health_digest,
                    )

                    line_digest = str(
                        service_digests.get(f"{service}#{line_version}")
                        or service_digests.get(service)
                        or ""
                    ).strip()
                    if line_digest and service_exposes_health_digest(service):
                        target_ambient = {
                            **os.environ,
                            "APP_IMAGE_DIGEST": line_digest,
                        }
                for single_slot in slots:
                    hook_kwargs: dict[str, object] = {
                        "cwd": hook_cwd,
                        "runner": runner,
                    }
                    if target_ambient is not None:
                        hook_kwargs["ambient_env"] = target_ambient
                    res, entry = _run_hook_slot_with_dedup(
                        manifest,
                        single_slot,
                        service=service,
                        app_url=target_url,
                        environment=hook_env_name,
                        version_ref=version_ref,
                        source_sha=source_sha,
                        hook_cwd=hook_cwd,
                        verdict_cache_path=verdict_cache_path,
                        force_replay=force_replay,
                        heartbeat_seconds=heartbeat_seconds,
                        line=line_version,
                        **hook_kwargs,
                    )
                    svc_results.append(entry)
                    if res.status != "pass":
                        break
        finally:
            if tmp_checkout is not None:
                tmp_checkout.cleanup()
        return svc_results

    ordered_services = sorted(hooked_services)
    if not ordered_services:
        return []
    if len(ordered_services) == 1 or (max_workers is not None and max_workers <= 1):
        hook_results: list[dict[str, object]] = []
        for svc in ordered_services:
            hook_results.extend(_run_for_service(svc))
        return hook_results
    worker_limit = (
        min(4, len(ordered_services))
        if max_workers is None
        else min(max_workers, len(ordered_services))
    )
    hook_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_limit) as pool:
        futures = {svc: pool.submit(_run_for_service, svc) for svc in ordered_services}
        for svc in ordered_services:
            hook_results.extend(futures[svc].result())
    return hook_results


def _copy_hook_artifacts(
    hook_cwd: Path,
    manifest: RuntimeHooksManifest,
    service: str,
    artifacts_dir: Path | None,
) -> dict[str, object]:
    """Read `*summary*.json` from hook artifacts and persist the directory before cleanup."""
    artifacts_rel = str(
        getattr(manifest, "artifacts_dir", ".artifacts/hooks") or ".artifacts/hooks"
    )
    src_dir = (
        (hook_cwd / artifacts_rel)
        if not Path(artifacts_rel).is_absolute()
        else Path(artifacts_rel)
    )
    if not src_dir.is_dir():
        return {}
    summaries: dict[str, object] = {}
    for summary_file in sorted(src_dir.glob("*summary*.json")):
        try:
            summaries[summary_file.stem] = json.loads(
                summary_file.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            continue
    if artifacts_dir is not None:
        dest_dir = Path(artifacts_dir) / service.replace("/", "_")
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_dir, dest_dir, dirs_exist_ok=True)
    return summaries


#: The longest wait of the scheduled audit for its turn on the host (#2428).
AUDIT_TURN_WAIT_SECONDS = 1800


def _wait_for_active_staging_train(
    repo_root: Path,
    *,
    ambient_env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout_seconds: int = AUDIT_TURN_WAIT_SECONDS,
    poll_seconds: int = 15,
) -> bool:
    """Wait until no Staging train (`pre`, `operation`, `post`) and no Preview check runs
    (#2428, #2545)."""
    env = ambient_env if ambient_env is not None else os.environ
    token = (env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or "").strip()
    if not token:
        return False
    from common.core.harness.prod_queue import wait_for_audit_turn

    wait_for_audit_turn(
        repo_root,
        timeout_seconds=timeout_seconds,
        poll_seconds=poll_seconds,
        runner=runner,
        sleeper=time.sleep,
        monotonic=time.monotonic,
    )
    return True


def served_release_tags(
    repo_root: Path,
    services: Sequence[str],
    *,
    environment: str = "staging",
) -> dict[str, tuple[str, str]]:
    """``{App service: (release, problem)}``: the release tag that the ``environment``
    health route of each App serves, read as ``python -m tools.harness reality`` reads it
    (#2545). ``release`` is empty, and ``problem`` says why, when the route is missing or
    does not read, or its body gives no ``version`` or one that is not a release tag."""
    # The leaf module only: the status and delivery modules stay out of the release code.
    import common.core.harness.health_route as health_route
    from common.deploy.instance_names import load_app_rows

    root = Path(repo_root)
    apps = [
        (row.id, row.repository) for row in load_app_rows(root / "harness/apps.yaml")
    ]
    repos = safe_load_text(
        yaml, (root / HARNESS_REPOS_PATH).read_text(encoding="utf-8")
    )
    urls = health_route.health_urls(repos if isinstance(repos, Mapping) else {}, apps)
    served: dict[str, tuple[str, str]] = {}
    for service in services:
        url = urls.get(service.split("/", 1)[0], {}).get(environment, "")
        if not url:
            served[service] = (
                "",
                f"no {environment} health route in {HARNESS_REPOS_PATH}",
            )
            continue
        body, problem = health_route.read_health(url, health_route.fetch_json)
        version = health_route.body_text(body, "version")
        if problem or not version:
            served[service] = ("", f"{url}: {problem or 'no version'}")
        elif not RELEASE_TAG_RE.fullmatch(version):
            served[service] = ("", f"{url}: version {version!r} is not a release tag")
        else:
            served[service] = (version, "")
    return served


def _scheduled_audit_services(
    repo_root: Path, services: Sequence[str] | None
) -> tuple[dict[str, str], list[str]]:
    """``(local manifests, services)`` of the scheduled audit: ``services``, else each App and
    each local service with a hooks manifest."""
    local_manifests = _discover_local_service_hook_manifests(repo_root)
    default_services = sorted(set(APP_SOURCES.keys()) | set(local_manifests.keys()))
    target_services = (
        [str(s) for s in services if str(s)] if services else default_services
    )
    return local_manifests, target_services


def _scheduled_audit_manifest(
    service: str,
    *,
    repo_root: Path,
    local_manifests: Mapping[str, str],
    pinned_tags: Mapping[str, str],
    target_env: str,
    domain: str,
    manifest_fetcher: Callable[[str], bytes] | None,
    runner: Callable[..., subprocess.CompletedProcess],
    pinned_sha: str = "",
) -> tuple[RuntimeHooksManifest, str, str, str, Path | None]:
    """``(manifest, version_ref, source_sha, app_url, local_dir)`` of one audited service.

    A local service reads its manifest from this checkout, and ``local_dir`` is its hook
    cwd. An App reads it at its release in ``pinned_tags`` (the served one, #2545), and
    ``local_dir`` is None. ``pinned_sha`` is the commit of that release that the plan
    resolved: no resolve again.
    """
    rel_local = local_manifests.get(service) or LOCAL_SERVICE_HOOK_MANIFESTS.get(
        service
    )
    if service not in APP_SOURCES and rel_local:
        local_path = Path(repo_root) / rel_local
        if not local_path.is_file():
            local_path = REPO_ROOT / rel_local
        return (
            load_hooks_manifest(local_path),
            "main",
            "local",
            _local_service_app_url(service, target_env, domain),
            local_path.parent,
        )
    if not APP_SOURCES.get(service):
        raise ValueError(f"unknown app service {service!r}")
    if pinned_sha:
        if not re.fullmatch(r"[0-9a-f]{40}", pinned_sha):
            raise ValueError(f"pinned sha {pinned_sha!r} of {service} is not 40-hex")
        version_ref = pinned_tags.get(service) or "main"
        source_sha = pinned_sha
        app_url = _app_url_for(service, target_env, domain)
    else:
        version_ref, source_sha, app_url = resolve_app_hook_coordinates(
            service,
            repo_root=repo_root,
            version_ref=pinned_tags.get(service, ""),
            target_env=target_env,
            domain=domain,
            runner=runner,
        )
    manifest = fetch_hooks_manifest(
        service,
        source_sha,
        manifest_fetcher=manifest_fetcher,
    )
    return manifest, version_ref, source_sha, app_url, None


#: The most declared check time of one segment of the scheduled audit (#2545).
AUDIT_SEGMENT_SECONDS = 600
#: The time of a segment job outside its turn wait and its checks: setup, checkout of the
#: App, bootstrap, upload.
AUDIT_SEGMENT_SETUP_SECONDS = 600


def audit_segment_timeout_minutes(check_seconds: int) -> int:
    """The ``timeout-minutes`` of a segment job: its turn wait, its setup and the declared
    time of its checks. The job timeout never cuts a check or the wait short."""
    total = check_seconds + AUDIT_TURN_WAIT_SECONDS + AUDIT_SEGMENT_SETUP_SECONDS
    return -(-total // 60)


def pack_audit_checks(
    rows: Sequence[tuple[str, int]], limit: int = AUDIT_SEGMENT_SECONDS
) -> list[list[str]]:
    """Pack ``(check id, timeout seconds)`` rows, in order, into segments whose timeouts sum
    to at most ``limit``. A check above ``limit`` is one segment alone."""
    segments: list[list[str]] = []
    current: list[str] = []
    total = 0
    for check_id, seconds in rows:
        if current and total + seconds > limit:
            segments.append(current)
            current, total = [], 0
        current.append(check_id)
        total += seconds
        if total > limit:
            segments.append(current)
            current, total = [], 0
    if current:
        segments.append(current)
    return segments


def plan_scheduled_audit_segments(
    repo_root: Path = REPO_ROOT,
    *,
    target_env: str = "staging",
    domain: str = "zitian.party",
    services: Sequence[str] | None = None,
    manifest_fetcher: Callable[[str], bytes] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    limit: int = AUDIT_SEGMENT_SECONDS,
) -> list[dict[str, object]]:
    """The segments of the scheduled audit, one matrix job each (#2545).

    Each service of ``run_scheduled_app_audits`` gives the checks of its ``scheduled_audit``
    cell, in manifest order, packed by ``pack_audit_checks``. A service whose manifest
    cannot be read, or whose cell is empty, is one segment with no check list: it runs the
    whole cell and reports the error.

    Each segment of an App carries the release (``version_ref``, ``source_sha``) that
    Staging serves (``served_release_tags``), not the pin on main: a sync commit moves the
    pin before a train deploys it. A segment whose served release moved by its turn runs
    nothing (``run_scheduled_app_audits``). An App whose route does not read is planned with
    the pin on main, so an outage of Staging stays red; with no pin either it is one segment
    with no release that reads the route again at its turn. A local service has no release, and both are
    empty. ``position`` names its artifacts, and ``timeout_minutes`` is the timeout of
    its job.
    """
    slot = "scheduled_audit"
    local_manifests, target_services = _scheduled_audit_services(repo_root, services)
    served = served_release_tags(
        repo_root,
        [s for s in target_services if s in APP_SOURCES],
        environment="production" if target_env in ("prod", "production") else "staging",
    )
    segments: list[dict[str, object]] = []
    pins: dict[str, str] | None = None
    for service in target_services:
        rows: list[tuple[str, int]] = []
        version_ref = source_sha = ""
        release, problem = served.get(service, ("", ""))
        if service in APP_SOURCES and not release:
            # A route that does not read is no reason to test nothing: the checks run
            # against the pin on main, so an outage of Staging stays red (review of #2582).
            if pins is None:
                pins = load_app_release_tags(repo_root, runner=runner)
            release = pins.get(service, "")
            print(
                f"::warning::{service}: no served release ({problem}); its segments test "
                f"the pin on main ({release or 'none'})",
                file=sys.stderr,
            )
        if service not in APP_SOURCES or release:
            try:
                manifest, ref, sha, _url, local_dir = _scheduled_audit_manifest(
                    service,
                    repo_root=repo_root,
                    local_manifests=local_manifests,
                    pinned_tags={service: release} if release else {},
                    target_env=target_env,
                    domain=domain,
                    manifest_fetcher=manifest_fetcher,
                    runner=runner,
                )
                if local_dir is None:
                    version_ref, source_sha = ref, sha
                rows = [(c.id, c.timeout_seconds) for c in cell_checks(manifest, slot)]
            except Exception as exc:  # noqa: BLE001 - its whole-cell segment reports the error
                print(
                    f"::warning::{service}: no check list ({type(exc).__name__}: {exc}); "
                    "one segment runs the whole cell",
                    file=sys.stderr,
                )
        seconds = dict(rows)
        for index, checks in enumerate(pack_audit_checks(rows, limit) or [[]], 1):
            declared = sum(seconds[c] for c in checks)
            segments.append(
                {
                    "service": service,
                    "label": f"{service} {index}",
                    "position": len(segments),
                    "checks": checks,
                    "seconds": declared,
                    # A whole-cell segment may run as long as the cell budget.
                    "timeout_minutes": audit_segment_timeout_minutes(
                        declared if checks else cell_budget_seconds(slot)
                    ),
                    "version_ref": version_ref,
                    "source_sha": source_sha,
                }
            )
    return segments


#: The status of a scheduled audit result that proves nothing: its release moved during the
#: audit, or Staging serves no release. It is neither red nor green, and its service stays
#: unevaluated (#2545).
AUDIT_UNEVALUATED = "unevaluated"


def run_scheduled_app_audits(
    repo_root: Path = REPO_ROOT,
    *,
    target_env: str = "staging",
    slot: str = "scheduled_audit",
    domain: str = "zitian.party",
    base_domain: str = "",
    env_overrides: Mapping[str, str] | None = None,
    manifest_fetcher: Callable[[str], bytes] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    services: Sequence[str] | None = None,
    verdict_cache_path: Path | None = None,
    force_replay: bool | None = None,
    heartbeat_seconds: float = _HOOK_HEARTBEAT_SECONDS,
    artifacts_dir: Path | None = None,
    checks: Collection[str] = (),
    pinned_ref: str = "",
    pinned_sha: str = "",
) -> list[dict[str, object]]:
    """Execute a scheduled runtime hook slot across registered Apps and local services (#1493, #1521).

    ``checks`` runs those checks of the one service in ``services``: one segment of
    ``plan_scheduled_audit_segments`` (#2545). ``pinned_ref`` and ``pinned_sha`` are the
    release of that service that the plan read from Staging. After its turn wait the run
    reads the served release of each App (``served_release_tags``) and tests it. When it
    differs from the planned one, a Staging train deployed another release during the
    audit; when there is none, nothing proves which release runs. Then that App runs
    nothing and is ``unevaluated`` (no red, no green).
    """
    if slot not in HOOK_SLOTS:
        raise ValueError(f"unknown hook slot {slot!r}; allowed: {list(HOOK_SLOTS)}")
    effective_domain = base_domain.strip() or domain
    local_manifests, target_services = _scheduled_audit_services(repo_root, services)
    if (checks or pinned_sha) and len(target_services) != 1:
        raise ValueError(f"a segment needs exactly one service, got {target_services}")
    if bool(pinned_ref) != bool(pinned_sha):
        raise ValueError("a pinned release needs both its version_ref and source_sha")
    effective_ambient: dict[str, str] = dict(os.environ)
    if env_overrides:
        for k, v in env_overrides.items():
            if v is not None:
                effective_ambient[str(k)] = str(v)
    hook_env_name = "production" if target_env in ("prod", "production") else "staging"

    if (
        effective_ambient.get("WAIT_FOR_STAGING_READY") == "1"
        and hook_env_name == "staging"
    ):
        _wait_for_active_staging_train(
            repo_root,
            ambient_env=effective_ambient,
            runner=runner,
        )
    # Read the served releases after the wait: a Staging train may have deployed another
    # one meanwhile (#2428). An App whose served release differs from the planned one, or
    # that serves none, runs nothing: its checks would prove nothing (#2545).
    pinned_tags: dict[str, str] = {}
    unevaluated: dict[str, dict[str, object]] = {}
    for service, (release, problem) in served_release_tags(
        repo_root,
        [svc for svc in target_services if svc in APP_SOURCES],
        environment=hook_env_name,
    ).items():
        if not release:
            # A route that does not read is no reason to test nothing: the checks run
            # against the planned release, else the pin on main, so an outage of Staging
            # stays red (review of #2582).
            fallback = pinned_ref or load_app_release_tags(
                repo_root, runner=runner
            ).get(service, "")
            if fallback:
                print(
                    f"::warning::{service}: no served release ({problem}); it tests "
                    f"{fallback}",
                    file=sys.stderr,
                )
                pinned_tags[service] = fallback
                continue
            reason = f"no served release ({problem}) and no pin"
        elif pinned_sha and release != pinned_ref:
            reason = f"release moved from {pinned_ref} to {release} during the audit"
        else:
            pinned_tags[service] = release
            continue
        print(f"::warning::{service}: {reason}; it runs nothing")
        unevaluated[service] = {
            "service": service,
            "service_id": service,
            "slot": slot,
            "environment": hook_env_name,
            "version_ref": pinned_ref,
            "status": AUDIT_UNEVALUATED,
            "ok": False,
            "summary": reason,
            "checks": [],
        }

    app_targets = [
        svc for svc in target_services if svc in APP_SOURCES and svc in pinned_tags
    ]
    env_failures = (
        _missing_env_errors(
            audit_app_hooks(
                repo_root,
                services=app_targets,
                manifest_fetcher=manifest_fetcher,
                runner=runner,
                ambient_env=effective_ambient,
                pinned_tags=pinned_tags,
                slots=(slot,),
                target_env=target_env,
            )
        )
        if app_targets
        else {}
    )

    results: list[dict[str, object]] = []
    for service in target_services:
        if service in unevaluated:
            results.append(unevaluated[service])
            continue
        if service in env_failures:
            message = env_failures[service]
            version_ref = pinned_tags.get(service) or "main"
            app_url = _app_url_for(service, target_env, effective_domain)
            entry = _hook_env_failure(
                service, slot, hook_env_name, app_url, version_ref, message
            ).to_dict()
            entry.update(
                service=service,
                service_id=service,
                slot=slot,
                ok=False,
                app_url=app_url,
                missing_env_error=message,
            )
            results.append(entry)
            continue
        tmp_checkout = None
        try:
            # A slot is never skipped: an empty cell runs and fails (run_cell, #1849).
            manifest, version_ref, source_sha, app_url, hook_cwd = (
                _scheduled_audit_manifest(
                    service,
                    repo_root=repo_root,
                    local_manifests=local_manifests,
                    pinned_tags=pinned_tags,
                    target_env=target_env,
                    domain=effective_domain,
                    manifest_fetcher=manifest_fetcher,
                    runner=runner,
                    pinned_sha=pinned_sha,
                )
            )
            if hook_cwd is None:
                hook_cwd, tmp_checkout = resolve_app_hook_cwd(
                    service,
                    source_sha,
                    release_ref=_slot_release_ref(manifest, (slot,), version_ref),
                    repo_root=repo_root,
                    runner=runner,
                )
            _res, entry = _run_hook_slot_with_dedup(
                manifest,
                slot,
                service=service,
                app_url=app_url,
                environment=hook_env_name,
                version_ref=version_ref,
                source_sha=source_sha,
                hook_cwd=hook_cwd,
                verdict_cache_path=verdict_cache_path,
                force_replay=force_replay,
                heartbeat_seconds=heartbeat_seconds,
                only=checks,
                cwd=hook_cwd,
                ambient_env=effective_ambient,
                runner=runner,
            )
            summaries = _copy_hook_artifacts(hook_cwd, manifest, service, artifacts_dir)
            if summaries:
                entry["oracle_summaries"] = summaries
        except Exception as exc:  # noqa: BLE001 - isolate service audit failure so sibling services still run
            msg = f"{type(exc).__name__}: {exc}"
            entry = {
                "service": service,
                "service_id": service,
                "slot": slot,
                "environment": hook_env_name,
                "version_ref": pinned_tags.get(service) or "main",
                "app_url": _app_url_for(service, target_env, effective_domain)
                if service in APP_SOURCES
                else "",
                "status": "fail",
                "ok": False,
                "summary": msg,
                "error_message": msg,
                "checks": [],
            }
        finally:
            if tmp_checkout is not None:
                tmp_checkout.cleanup()
        results.append(entry)

    return results


def _latest_canary_release_tag(
    repo_root: Path | None,
    *,
    before: str | None,
    after: str | None,
) -> str:
    """Return the latest release tag in ``(before, after]`` that triggered a Canary service."""
    after_ref = str(after or "").strip()
    if (
        not after_ref
        or repo_root is None
        or not before
        or not RELEASE_TAG_RE.fullmatch(after_ref)
    ):
        return after_ref
    try:
        tags = releases_between(before, after_ref, repo_root)
        if len(tags) <= 1:
            return after_ref
        canary_services = _canary_app_services(repo_root)
        for tag in reversed(tags):
            prev = plan_base(
                tag, "", promote_prod=False, repo_root=repo_root, previous_tag=True
            )
            tag_files = changed_files_from_git(repo_root, prev or None, tag)
            selected = explain_fanout(
                tag_files,
                before_ref=prev or None,
                after_ref=tag,
                repo_root=repo_root,
            ).selected
            if (
                any(svc in selected for svc in canary_services)
                or MANIFEST_PATH in tag_files
                or any(path in SOURCE_HASH_FORMULA_PATHS for path in tag_files)
                or any(
                    matches_service_dependencies(svc, tag_files)
                    for svc in canary_services
                )
            ):
                return tag
    except (subprocess.CalledProcessError, OSError, ValueError):
        return after_ref
    return after_ref


def build_plan(
    changed_files: Sequence[str],
    *,
    repo_root: Path = REPO_ROOT,
    before: str | None = None,
    after: str | None = None,
    app_release_tags: Mapping[str, str] | None = None,
    staging_served: Mapping[str, tuple[str, str]] | None = None,
    production_served: Mapping[str, tuple[str, str]] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> ReconcilePlan:
    """The plan of ``after``. ``staging_served`` is ``staging_served_pins`` (a Staging plan
    only): an App whose pin differs from the release that Staging runs, or whose release cannot
    be told, is selected for Staging even when its pin equals the pin at ``before``. A red train
    deploys Apps too, so a pin that moved back to the green base is a change for the
    environment. ``production_served`` is ``production_served_pins`` (a production plan
    only): the same rule against the release that production runs, which a failed production
    run moves away from its marker; such an App is selected for production only."""
    files = sorted(dict.fromkeys(str(path) for path in changed_files if str(path)))
    changed_manifest_keys: list[str] | None = None
    manifest_fallback = False
    if MANIFEST_PATH in files:
        changed_manifest_keys, after_manifest = diff_manifest_changed_services(
            repo_root, before=before, after=after, runner=runner
        )
    else:
        _, after_manifest = resolve_after_manifest(
            repo_root, after=after, runner=runner
        )

    decision = explain_fanout(
        files,
        manifest=after_manifest,
        before_ref=before,
        after_ref=after,
        repo_root=repo_root,
    )
    selected: dict[str, str] = {}
    ignored: dict[str, str] = {}
    dropped = list(decision.dropped)

    effective_app_tags = (
        dict(app_release_tags)
        if app_release_tags is not None
        else (
            load_app_release_tags(repo_root, rev=after, runner=runner)
            or load_app_release_tags(repo_root, rev=None, runner=runner)
        )
    )

    if MANIFEST_PATH in files:
        if changed_manifest_keys is None:
            manifest_fallback = True
        else:
            for key in changed_manifest_keys:
                if key.startswith("bootstrap/"):
                    continue
                try:
                    service_spec(key)
                except ValueError:
                    manifest_fallback = True
                    break
        if manifest_fallback:
            for service in iac_pinned_services():
                selected.setdefault(
                    service, f"dependency manifest changed ({MANIFEST_PATH})"
                )

    formula_hits = [p for p in SOURCE_HASH_FORMULA_PATHS if p in files]
    if formula_hits:
        for service in iac_pinned_services():
            selected.setdefault(
                service, f"source config hash formula changed ({formula_hits[0]})"
            )

    if HARNESS_REPOS_PATH in files:
        repos_selected = changed_app_services_from_repos_yaml(
            repo_root, before=before, after=after, runner=runner
        )
        if not repos_selected and effective_app_tags:
            repos_selected = {
                svc: f"release_tag in {HARNESS_REPOS_PATH} ({tag})"
                for svc, tag in sorted(effective_app_tags.items())
            }
        for svc, reason in sorted(repos_selected.items()):
            selected[svc] = reason
        if repos_selected and HARNESS_REPOS_PATH in dropped:
            dropped.remove(HARNESS_REPOS_PATH)

    #: App -> reason, for Apps selected only because an environment runs another release.
    staging_drift: dict[str, str] = {}
    production_drift: dict[str, str] = {}
    for drift, served_by, label in (
        (staging_drift, staging_served, "Staging"),
        (production_drift, production_served, "Production"),
    ):
        for svc, tag in sorted(effective_app_tags.items()):
            if served_by is None or svc in selected:
                continue
            if label == "Production" and service_spec(svc).not_yet_in_production:
                continue
            served, how = served_by.get(svc, ("", "no record of it"))
            if served == tag:
                continue
            detail = (
                f"{served} -> {tag}, {how}"
                if served
                else f"{tag}, {label}'s release is unknown: {how}"
            )
            selected[svc] = drift[svc] = (
                f"release_tag in {HARNESS_REPOS_PATH} ({detail})"
            )
    if (staging_drift or production_drift) and HARNESS_REPOS_PATH in dropped:
        dropped.remove(HARNESS_REPOS_PATH)

    manifest_candidates = (
        [
            (key, f"dependency manifest changed ({MANIFEST_PATH})")
            for key in changed_manifest_keys
        ]
        if (MANIFEST_PATH in files and not manifest_fallback and changed_manifest_keys)
        else []
    )
    manifest_selected_any = manifest_fallback
    manual_bootstrap_services: list[str] = []
    for from_manifest, (service, reason) in [
        *((False, item) for item in sorted(decision.selected.items())),
        *((True, item) for item in manifest_candidates),
    ]:
        if service.startswith("bootstrap/"):
            if service == "bootstrap/iac-runner":
                ignored[service] = "managed by Wave 0 iac-runner bootstrap"
            else:
                if service not in manual_bootstrap_services:
                    manual_bootstrap_services.append(service)
                ignored[service] = (
                    "manual L1 bootstrap service (not automated by Wave 0 or deploy_v2; "
                    "requires explicit owner-approved deploy)"
                )
            continue
        try:
            spec = service_spec(service)
        except ValueError:
            ignored[service] = "not registered in deploy_v2 service registry"
            continue
        if not spec.iac_pinned:
            app_tag = effective_app_tags.get(service, "")
            if app_tag:
                selected.setdefault(service, f"{reason}; release_tag={app_tag}")
                if from_manifest:
                    manifest_selected_any = True
            else:
                ignored[service] = (
                    "not iac_pinned; fixed app deploys need an explicit version_ref"
                )
            continue
        if from_manifest:
            selected.setdefault(service, reason)
            manifest_selected_any = True
        else:
            selected[service] = reason

    if manifest_selected_any and MANIFEST_PATH in dropped:
        dropped.remove(MANIFEST_PATH)

    # No smoke of its own can prove a deploy of a detached App's stack, and another App's
    # smoke would report green for a service that it does not use.
    for service in [s for s in selected if s.split("/", 1)[0] in DETACHED_APPS]:
        del selected[service]
        ignored[service] = "detached App (DETACHED_APPS): the train does not deploy it"

    staging_services: list[str] = []
    prod_services: list[str] = []
    not_yet_in_production: list[str] = []
    for service in sorted(selected):
        spec = service_spec(service)
        # #542: a service with no production deployment yet (staging-scoped
        # rollout, e.g. truealpha #500) deploys to staging only — including it
        # in the prod fan-out is exactly what failed the v1.1.34 promote 2/14
        # (no prod composes / Vault provisioning to deploy to).
        if spec.not_yet_in_production:
            staging_services.append(service)
            not_yet_in_production.append(service)
        elif spec.env_shared:
            prod_services.append(service)
        elif staging_drift.get(service) == selected[service]:
            # Production is cumulative from its own marker and judges this pin there.
            staging_services.append(service)
        elif production_drift.get(service) == selected[service]:
            # Staging runs this pin already; production runs another release.
            prod_services.append(service)
        else:
            staging_services.append(service)
            prod_services.append(service)

    return ReconcilePlan(
        changed_files=files,
        selected=dict(sorted(selected.items())),
        ignored=dict(sorted(ignored.items())),
        dropped=sorted(dropped),
        staging_services=staging_services,
        prod_services=prod_services,
        not_yet_in_production=not_yet_in_production,
        app_release_tags=dict(sorted(effective_app_tags.items())),
        canary_version_ref=(
            _latest_canary_release_tag(repo_root, before=before, after=after)
            if any(
                svc in selected or matches_service_dependencies(svc, files)
                for svc in _canary_app_services(repo_root)
            )
            else ""
        ),
        manual_bootstrap_services=sorted(manual_bootstrap_services),
    )


def _single_service_deploy_command(
    service: str,
    deploy_type: str,
    *,
    version_ref: str,
    iac_ref: str,
    domain: str,
    timeout: int,
    staging_validated: bool,
    python_executable: str,
) -> DeployCommand:
    argv = [
        python_executable,
        "-m",
        "tools.deploy_v2",
        "--service",
        service,
        "--type",
        deploy_type,
    ]
    if version_ref:
        argv.extend(["--version-ref", version_ref])
    if iac_ref:
        argv.extend(["--iac-ref", iac_ref])
    argv.extend(["--domain", domain, "--timeout", str(timeout)])
    if deploy_type == "staging" and not service_spec(service).iac_pinned:
        argv.append("--verify-ingestion")
    if deploy_type == "prod":
        argv.append("--code-reviewed")
        if staging_validated:
            argv.append("--staging-validated")
    return DeployCommand(service=service, deploy_type=deploy_type, argv=argv)


def build_deploy_commands(
    plan: ReconcilePlan,
    *,
    iac_ref: str,
    domain: str,
    timeout: int,
    python_executable: str = sys.executable,
) -> list[DeployCommand]:
    commands: list[DeployCommand] = []
    for deploy_type, services in (
        ("staging", plan.staging_services),
        ("prod", plan.prod_services),
    ):
        if not services:
            continue
        app_services = [svc for svc in services if not service_spec(svc).iac_pinned]
        companion_services = {
            comp for svc in app_services for comp in service_spec(svc).companions
        }
        platform_services = [
            svc
            for svc in services
            if service_spec(svc).iac_pinned
            and service_spec(svc).artifact_source == "infra2"
            and svc not in companion_services
        ]
        infra_only_app_companions = [
            svc
            for svc in services
            if service_spec(svc).iac_pinned
            and service_spec(svc).artifact_source == "app"
            and svc not in companion_services
        ]
        if platform_services:
            argv = [
                python_executable,
                "-m",
                "tools.deploy_v2",
                "--service",
                ",".join(platform_services),
                "--type",
                deploy_type,
                "--version-ref",
                iac_ref,
                "--domain",
                domain,
                "--timeout",
                str(timeout),
            ]
            if deploy_type == "prod":
                argv.append("--code-reviewed")
                if set(platform_services) & set(plan.staging_services):
                    argv.append("--staging-validated")
            commands.append(
                DeployCommand(
                    service=",".join(platform_services),
                    deploy_type=deploy_type,
                    argv=argv,
                )
            )
        for companion in infra_only_app_companions:
            commands.append(
                _single_service_deploy_command(
                    companion,
                    deploy_type,
                    version_ref="",
                    iac_ref=iac_ref,
                    domain=domain,
                    timeout=timeout,
                    staging_validated=companion in plan.staging_services,
                    python_executable=python_executable,
                )
            )
        for app_svc in app_services:
            app_tag = plan.app_release_tags.get(app_svc)
            if not app_tag:
                raise ValueError(
                    f"missing release_tag in {HARNESS_REPOS_PATH} for {app_svc!r}"
                )
            staging_ok = app_svc in plan.staging_services
            commands.append(
                _single_service_deploy_command(
                    app_svc,
                    deploy_type,
                    version_ref=app_tag,
                    iac_ref=iac_ref,
                    domain=domain,
                    timeout=timeout,
                    staging_validated=staging_ok,
                    python_executable=python_executable,
                )
            )
            for companion in service_spec(app_svc).companions:
                spec = service_spec(companion)
                if deploy_type == "prod" and spec.not_yet_in_production:
                    continue
                if deploy_type == "staging" and spec.env_shared:
                    continue
                commands.append(
                    _single_service_deploy_command(
                        companion,
                        deploy_type,
                        version_ref=app_tag,
                        iac_ref=iac_ref,
                        domain=domain,
                        timeout=timeout,
                        staging_validated=staging_ok,
                        python_executable=python_executable,
                    )
                )
    return commands


def commands_to_apply(
    commands: Sequence[DeployCommand],
    *,
    dry_run: bool,
    promote_prod: bool = False,
    target_env: str | None = None,
) -> list[DeployCommand]:
    """Pick which deploy commands actually run, per the release-decoupling gate (#940).

    A release tag push **auto-applies staging** (soak); **prod is an explicit,
    separately-triggered promotion** (``--env prod`` / ``--promote-prod``), never automatic — so
    'cutting a tag' stops meaning 'touch prod'. ``--dry-run`` applies nothing
    (plan only). The complement (commands NOT selected) is surfaced as a plan so
    operators see the deferred prod promotion.
    """
    if dry_run:
        return []
    is_prod = promote_prod or (target_env in ("prod", "production"))
    wanted = "prod" if is_prod else "staging"
    return [command for command in commands if command.deploy_type == wanted]


# Owner decision (2026-11-05, #1439): the approval of a production tag covers at most two
# automatic retries of a failed unit, in the same run and on the same tag (same command).
MAX_UNIT_RETRIES = 2
UNIT_RETRY_BACKOFF_SECONDS = (30.0, 90.0)


def _is_platform_unit(command: DeployCommand) -> bool:
    """True for a unit of iac_pinned services (the runner path). An app unit goes through
    promote, whose failure rolls production back; it is never retried."""
    names = [name for name in command.service.split(",") if name]
    try:
        return bool(names) and all(service_spec(name).iac_pinned for name in names)
    except Exception:  # noqa: BLE001 - an unknown service is not retried
        return False


def _run_one_command(
    command: DeployCommand,
    *,
    runner: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None],
    clock: Callable[[], str],
) -> dict:
    """Execute one deploy command with platform-only bounded backoff retries."""
    attempts: list[dict] = []
    began = time.monotonic()
    while True:
        attempt = {"n": len(attempts) + 1, "cause": None, "at": clock()}
        attempts.append(attempt)
        completed = runner(command.argv, capture_output=True, text=True)
        if completed.returncode == 0:
            break
        transient, attempt["cause"] = classify_failure(completed.stderr)
        if not (transient and _is_platform_unit(command)):
            break
        if attempt["n"] > MAX_UNIT_RETRIES:
            break
        pause = UNIT_RETRY_BACKOFF_SECONDS[attempt["n"] - 1]
        print(
            f"reconcile retry: {command.deploy_type} {command.service}: attempt "
            f"{attempt['n'] + 1} of {MAX_UNIT_RETRIES + 1} after {attempt['cause']} "
            f"(same command, same tag; waiting {pause:g}s)",
            file=sys.stderr,
            flush=True,
        )
        sleep(pause)
    record = {
        "service": command.service,
        "type": command.deploy_type,
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "attempts": attempts,
        "seconds": round(time.monotonic() - began, 3),
    }
    if completed.returncode == 0 and completed.stdout.strip():
        try:
            record["deploy_v2"] = json.loads(completed.stdout)
        except json.JSONDecodeError:
            record["deploy_v2_parse_error"] = "stdout was not JSON"
    return record


def _is_app_artifact_command(command: DeployCommand) -> bool:
    """True for app-artifact service commands eligible for concurrent staging."""
    names = [name for name in command.service.split(",") if name]
    if not names:
        return False
    try:
        return all(service_spec(name).artifact_source == "app" for name in names)
    except Exception:  # noqa: BLE001 - unknown services stay sequential
        return False


def _can_parallelize_batch(batch: Sequence[DeployCommand]) -> bool:
    """True when contiguous staging app-artifact commands share no companion dependency."""
    if len(batch) <= 1:
        return False
    if any(
        command.deploy_type != "staging" or not _is_app_artifact_command(command)
        for command in batch
    ):
        return False
    batch_services = {
        name for command in batch for name in command.service.split(",") if name
    }
    for name in batch_services:
        try:
            companions = service_spec(name).companions
        except Exception:  # noqa: BLE001 - unknown services remain sequential
            return False
        if any(companion in batch_services for companion in companions):
            return False
    return True


def _partition_staging_app_waves(
    batch: Sequence[DeployCommand],
) -> list[list[DeployCommand]]:
    """Partition contiguous staging app-artifact commands into companion dependency waves."""
    if len(batch) <= 1 or any(
        command.deploy_type != "staging" or not _is_app_artifact_command(command)
        for command in batch
    ):
        return [[command] for command in batch]

    cmd_services: list[set[str]] = []
    companions_by_idx: list[set[str]] = []
    try:
        for command in batch:
            names = {name for name in command.service.split(",") if name}
            cmd_services.append(names)
            companions_by_idx.append(
                {comp for name in names for comp in service_spec(name).companions}
            )
    except Exception:  # noqa: BLE001 - unknown services stay sequential
        return [[command] for command in batch]

    n = len(batch)
    edges: list[list[int]] = [[] for _ in range(n)]
    in_degree = [0] * n
    for i in range(n):
        for j in range(n):
            if i != j and (companions_by_idx[i] & cmd_services[j]):
                edges[i].append(j)
                in_degree[j] += 1

    waves: list[list[DeployCommand]] = []
    ready = [i for i in range(n) if in_degree[i] == 0]
    scheduled = 0
    while ready:
        waves.append([batch[i] for i in ready])
        scheduled += len(ready)
        next_ready: list[int] = []
        for i in ready:
            for j in edges[i]:
                in_degree[j] -= 1
                if in_degree[j] == 0:
                    next_ready.append(j)
        next_ready.sort()
        ready = next_ready

    if scheduled != n:
        return [[command] for command in batch]
    return waves


def unit_dependencies() -> dict[str, frozenset[str]]:
    """The units that each App service waits for in a Staging deploy (#2520).

    From the App rows of ``harness/apps.yaml``: an App waits for its stores (``own``:
    ``<app>/<store>``, ``shared``: ``platform/<store>``), and a companion also for its App.
    Every other unit waits for nothing.
    """
    from common.deploy.instance_names import load_app_rows

    edges: dict[str, frozenset[str]] = {}
    for row in load_app_rows(REPO_ROOT / "harness" / "apps.yaml"):
        stores = frozenset(
            f"{row.id}/{store}" if place == "own" else f"platform/{store}"
            for store, place in row.stores.items()
        )
        edges[f"{row.id}/app"] = stores
        for companion in row.companions:
            edges[f"{row.id}/{companion}"] = stores | {f"{row.id}/app"}
    return edges


def red_dependencies(
    command: DeployCommand,
    red: Collection[str],
    edges: Mapping[str, Collection[str]],
) -> list[str]:
    """The red units that ``command`` waits for (``unit_dependencies``)."""
    return sorted(
        {
            dep
            for svc in applied_services([command])
            for dep in edges.get(svc, ())
            if dep in red
        }
    )


def run_deploy_commands(
    commands: Sequence[DeployCommand],
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], str] = lambda: datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    ),
) -> list[dict]:
    """Run deploy commands sequentially for platform/prod units and in companion waves across staging apps.

    Platform and prod units retain dependency order (with bounded retry backoff for
    transient platform faults). Contiguous staging app-artifact commands are partitioned
    into topological waves by `companions`, and independent commands in a wave run
    concurrently. Production stops at the first non-zero exit. A red staging command stops
    only the later commands that wait for one of its units (``unit_dependencies``, #2520):
    such a command does not run and has no result.
    """
    results: list[dict] = []
    red: set[str] = set()
    edges = (
        unit_dependencies()
        if any(command.deploy_type == "staging" for command in commands)
        else {}
    )
    for (deploy_type, _), group in itertools.groupby(
        commands,
        key=lambda command: (
            command.deploy_type,
            not _is_app_artifact_command(command),
        ),
    ):
        batch = list(group)
        fail_fast = deploy_type != "staging"
        if fail_fast and red:
            break
        failed = False
        for wave in _partition_staging_app_waves(batch):
            runnable = []
            for command in wave:
                if red_dependencies(command, red, edges):
                    red |= applied_services([command])
                else:
                    runnable.append(command)
            if len(runnable) == 1:
                wave_records = [
                    _run_one_command(
                        runnable[0], runner=runner, sleep=sleep, clock=clock
                    )
                ]
            elif runnable:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=len(runnable)
                ) as executor:
                    futures = [
                        executor.submit(
                            _run_one_command,
                            command,
                            runner=runner,
                            sleep=sleep,
                            clock=clock,
                        )
                        for command in runnable
                    ]
                    wave_records = [future.result() for future in futures]
            else:
                wave_records = []
            results.extend(wave_records)
            for record in wave_records:
                if record["returncode"] != 0:
                    failed = True
                    red |= {
                        s.strip()
                        for s in str(record["service"]).split(",")
                        if s.strip()
                    }
            if failed and fail_fast:
                break
        if failed and fail_fast:
            break
    return results


_RUNNER_FINAL_RE = re.compile(
    r"ended '(?P<status>[a-z_]+)': (?P<payload>\{.*\})\s*$", re.S
)


def failure_summary_from_result(result: Mapping[str, object]) -> list[dict]:
    """The iac-runner's per-service diagnostics behind a failed deploy_v2 command.

    deploy_v2 raises with the runner's final status record appended as a Python literal
    (``... ended 'failed': {...}``); that record carries ``failure_summary`` — one entry per
    failed service with the runner's ``error_kind`` / ``summary`` / ``next_action`` — at the
    top level, under ``details`` or under ``result`` (an App deploy, v4.10.46: the first two
    missed it and the alert ended inside the record, before the cause). Anything unparseable
    yields an empty list so the caller falls back to the stderr tail; the alert is never
    silent because parsing failed.
    """
    stderr = str(result.get("stderr") or "")
    match = _RUNNER_FINAL_RE.search(stderr)
    if not match:
        return []
    try:
        final = ast.literal_eval(match.group("payload"))
    except (ValueError, SyntaxError):
        return []
    if not isinstance(final, dict):
        return []
    for candidate in (final, final.get("details"), final.get("result")):
        if isinstance(candidate, dict) and isinstance(
            candidate.get("failure_summary"), list
        ):
            return [
                entry
                for entry in candidate["failure_summary"]
                if isinstance(entry, dict)
            ]
    return []


def github_run_url(env: Mapping[str, str]) -> str:
    """The Actions run URL, or a clear placeholder when any part is missing (a local
    run must not produce the misleading "actions/runs")."""
    parts = (
        env.get("GITHUB_SERVER_URL"),
        env.get("GITHUB_REPOSITORY"),
        env.get("GITHUB_RUN_ID"),
    )
    if not all(parts):
        return "(run URL unavailable outside GitHub Actions)"
    server, repository, run_id = parts
    return f"{server}/{repository}/actions/runs/{run_id}"


#: The state of a failure alert, from the train job that failed (#1646).
ALERT_STATE_BY_JOB = {
    "pre": "refused",
    "operation": "deploy failed",
    "post": "hook failed",
}


def failure_alert_text(
    *,
    after: str,
    results: Sequence[Mapping[str, object]],
    run_url: str,
    promote_prod: bool,
    hook_results: Sequence[Mapping[str, object]] = (),
    failed_job: str = "",
    failed_checks: Sequence[CheckVerdict] = (),
) -> str | None:
    """One Feishu message for a failed reconcile: which tag, which environment, and per
    service the runner's error_kind and next action — the earliest machine-readable point
    of every deploy-chain incident of 2026-09-04..08 (infra2#658), or an explicit
    post-deploy hook alert when container deploys succeeded (#1577). ``None`` when nothing
    failed.

    ``failed_job`` is the train job that failed (``pre``, ``operation``, ``post``). It sets
    the state in ``ALERT_STATE_BY_JOB``: ``pre`` is "refused" and lists the ``failed_checks``;
    ``operation`` is "deploy failed" (a failed ``smoke`` hook is "hook failed"); ``post`` is
    "hook failed". Without a job the text is the one that a single-job run sent.
    """
    kind = "PRODUCTION promotion" if promote_prod else "staging soak"
    if failed_job == "pre":
        lines = [
            f"🛑 IaC reconcile REFUSED for {after} ({kind}): {ALERT_STATE_BY_JOB['pre']}; "
            "nothing was deployed."
        ]
        lines += [
            f"- {check.name}: {check.detail.strip()[:200] or 'failed'}"
            for check in failed_checks
            if not check.ok
        ]
        lines.append(f"Run: {run_url}")
        return "\n".join(lines)
    failed = [item for item in results if item.get("returncode") != 0]
    state = f": {ALERT_STATE_BY_JOB['operation']}." if failed_job and failed else ""
    if failed:
        lines = [f"🚨 IaC reconcile FAILED for {after} ({kind}){state or '.'}"]
        for item in failed:
            env = str(item.get("type") or "?")
            services = str(item.get("service") or "?")
            summary = failure_summary_from_result(item)
            if summary:
                for entry in summary:
                    # The summary is a raw output line of the runner: scrub secret values.
                    cause = scrub(str(entry.get("summary") or ""), os.environ).strip()
                    action = str(entry.get("next_action") or "").strip()
                    text = (
                        f"{cause[:200]} (next: {action[:120]})"
                        if cause and action
                        else cause or action
                    )
                    lines.append(
                        f"- {env} {entry.get('service') or services}: {entry.get('error_kind') or 'unknown'}"
                        f" — {text}"
                    )
            else:
                stderr_lines = [
                    line.strip()
                    for line in str(item.get("stderr") or "").strip().splitlines()
                    if line.strip()
                ]
                # deploy_v2's own verdict line names the failure; the lines after it are
                # library boilerplate ("For more information check: https://developer...")
                # — the first real page (v1.1.73, 2026-09-08 11:01Z) quoted the boilerplate.
                verdict = [
                    line
                    for line in stderr_lines
                    if line.startswith("deploy_v2 failed:")
                ]
                detail = (verdict or stderr_lines or ["no diagnostic"])[-1]
                lines.append(f"- {env} {services}: {detail[:200]}")
        # A Staging train goes on after a red unit (#2520): name the other red units too.
        lines += [
            failed_hook_line(item, default_vref=after or "?")
            for item in hook_results
            if item.get("status") != "pass"
        ]
        lines += [
            f"- {check.name}: {check.detail.strip()[:200]}"
            for check in failed_checks
            if check.skipped
        ]
        lines.append(f"Run: {run_url}")
        return "\n".join(lines)

    failed_hooks = [item for item in hook_results if item.get("status") != "pass"]
    if failed_hooks:
        head = f"⚠️ Post-deploy hook FAILED for {after} ({kind}; container deploys succeeded)."
        lines = [head[:-1] + f": {ALERT_STATE_BY_JOB['post']}." if failed_job else head]
        lines += [
            failed_hook_line(item, default_vref=after or "?") for item in failed_hooks
        ]
        lines += [
            f"- {check.name}: {check.detail.strip()[:200]}"
            for check in failed_checks
            if check.skipped
        ]
        lines.append(f"Run: {run_url}")
        return "\n".join(lines)

    # a phase that stopped on a check before any deploy result (``hook_env`` of the operation)
    if failed_job and any(not check.ok for check in failed_checks):
        lines = [
            f"🚨 IaC reconcile FAILED for {after} ({kind}): {ALERT_STATE_BY_JOB[failed_job]}."
        ]
        lines += [
            f"- {check.name}: {check.detail.strip()[:200] or 'failed'}"
            for check in failed_checks
            if not check.ok
        ]
        lines.append(f"Run: {run_url}")
        return "\n".join(lines)

    return None


HASH_SKIP_DETAIL = "unchanged config/image hash; deploy and gate skipped"


def _extract_deploy_v2_payload(
    item: Mapping[str, object],
) -> Mapping[str, object] | None:
    dv2 = item.get("deploy_v2")
    if isinstance(dv2, Mapping):
        return dv2
    raw_stdout = item.get("stdout")
    if isinstance(raw_stdout, str) and raw_stdout.strip():
        for line in reversed(raw_stdout.strip().splitlines()):
            line_s = line.strip()
            if line_s.startswith("{") and line_s.endswith("}"):
                try:
                    parsed_out = json.loads(line_s)
                except ValueError:
                    parsed_out = None
                if isinstance(parsed_out, Mapping):
                    return parsed_out
    return None


def deploy_outcomes_from_results(
    results: Sequence[Mapping[str, object]],
) -> dict[str, str]:
    """Extract per-service deploy outcomes ('deployed', 'skipped', 'failed') from deploy_v2 results."""
    outcomes: dict[str, str] = {}
    for item in results:
        services = [
            s.strip() for s in str(item.get("service") or "").split(",") if s.strip()
        ]
        if not services:
            continue
        if item.get("returncode") != 0:
            for svc in services:
                outcomes[svc] = "failed"
            continue
        for svc in services:
            outcomes.setdefault(svc, "deployed")
        dv2 = _extract_deploy_v2_payload(item)
        if not isinstance(dv2, Mapping):
            continue
        detail = dv2.get("detail") if isinstance(dv2.get("detail"), Mapping) else dv2
        if len(services) == 1 and (
            detail.get("skipped") is True
            or detail.get("action") == "skipped"
            or dv2.get("skipped") is True
            or dv2.get("action") == "skipped"
        ):
            outcomes[services[0]] = "skipped"
        candidate_lists: list[object] = [
            detail.get("results"),
            dv2.get("results"),
        ]
        for container_key in ("iac_runner_final", "iac_runner"):
            final = detail.get(container_key)
            if isinstance(final, Mapping):
                candidate_lists.append(final.get("results"))
                for res_key in ("result", "details"):
                    res_obj = final.get(res_key)
                    if isinstance(res_obj, Mapping):
                        candidate_lists.append(res_obj.get("results"))
        for entries in candidate_lists:
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                entry_svc = str(entry.get("service") or "").strip()
                if entry_svc not in services:
                    continue
                if entry.get("success") is False:
                    outcomes[entry_svc] = "failed"
                elif entry.get("skipped") is True or entry.get("action") == "skipped":
                    outcomes[entry_svc] = "skipped"
    return outcomes


_HARNESS_DIRS = frozenset({"tools", "common", "harness", ".github"})


def plan_units(plan: ReconcilePlan) -> tuple[str, ...]:
    """The units of a stage record: services of the plan and changed harness trees.

    The check name of each Canary line names the SDK release it proves (#2239), so the
    record holds no ``sdk:`` unit."""
    harness = {f.split("/", 1)[0] for f in plan.dropped if "/" in f} & _HARNESS_DIRS
    return (
        *(f"{'app' if s in APP_SOURCES else 'infra'}:{s}" for s in plan.services),
        *(f"harness:{d}" for d in sorted(harness)),
    )


def host_admission(environ: Mapping[str, str]) -> CheckVerdict | None:
    """The wait of the step `Wait for peer train operation on shared host`, as a check.

    With `--github-env`, `prod_queue` writes HOST_ADMISSION (clear, timed_out, unreadable),
    HOST_ADMISSION_SECONDS and HOST_ADMISSION_DETAIL into the job env and exits 0. None when
    the step did not write them (a dry run, a production promotion). Red: the release was not
    judged, because the host stayed busy or the wait could not read the runs (#2545).
    """
    outcome = (environ.get("HOST_ADMISSION") or "").strip()
    if not outcome:
        return None
    try:
        seconds = float(environ.get("HOST_ADMISSION_SECONDS") or 0)
    except ValueError:
        seconds = 0.0
    detail = f"{outcome}: {(environ.get('HOST_ADMISSION_DETAIL') or '').strip()}"
    return CheckVerdict(
        HOST_ADMISSION_CHECK, outcome == "clear", detail[:300], seconds=seconds
    )


@contextmanager
def timed_check(checks: list[CheckVerdict], name: str):
    """Append one check for the block: green when it ends, red (and re-raise) when it raises.

    The block may set ``note["detail"]``; a green check carries it, so that its record names
    what was read (an empty green record cannot tell a probe that read a host from one that read
    none)."""
    began = time.monotonic()
    note: dict[str, str] = {}
    try:
        yield note
    except BaseException as exc:
        detail = str(exc) or type(exc).__name__
        checks.append(
            CheckVerdict(
                name, False, detail[:300], seconds=round(time.monotonic() - began, 3)
            )
        )
        raise
    checks.append(
        CheckVerdict(
            name,
            True,
            note.get("detail", "")[:300],
            seconds=round(time.monotonic() - began, 3),
        )
    )


class StageRun:
    """The records that one process writes. ``emit`` writes one record; the ``alert`` job of the
    workflow renders the card from the records of all three jobs (#1646)."""

    def __init__(
        self, *, env: str, subject: str, dry_run: bool, units: Sequence[str] = ()
    ) -> None:
        self.env, self.subject, self.dry_run, self.units = (
            env,
            subject,
            dry_run,
            tuple(units),
        )
        github_event = os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch")
        self.event = {"push": "tag", "schedule": "schedule"}.get(
            github_event, "dispatch"
        )
        self.ref = os.environ.get("GITHUB_REF") or subject
        self.run_url = github_run_url(os.environ)
        self.records: list[StageRecord] = []

    def emit(
        self,
        phase: str,
        started_at: str,
        checks: Sequence[CheckVerdict],
        uncovered: Sequence[str] = (),
        *,
        deploy_outcomes: Mapping[str, str] | None = None,
        alert_text: str = "",
    ) -> None:
        """A record that cannot be written is a warning: a record must not stop a deploy."""
        try:
            record = write_stage_record(
                env=self.env,
                phase=phase,
                subject=self.subject,
                ref=self.ref,
                event=self.event,
                run_url=self.run_url,
                started_at=started_at,
                checks=checks,
                units=self.units,
                uncovered=uncovered,
                deploy_outcomes=deploy_outcomes,
                alert_text=alert_text,
                persist=not self.dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"::warning::stage record {phase} not written: {type(exc).__name__}: {exc}"
            )
            return
        self.records.append(record)


_DIGEST_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _service_digests_from_checks(
    checks: Iterable[object],
) -> dict[str, str]:
    """Select each service's primary health-container ``sha256:...`` digest."""
    from common.deploy.steps.app_rollout import _primary_health_image_repo

    by_svc_repo: dict[str, dict[str, str]] = {}
    for check in checks:
        ok = getattr(check, "ok", False)
        name = str(getattr(check, "name", "") or "")
        if not ok or not name.startswith("digest:"):
            continue
        parts = name.split(":", 2)
        if len(parts) != 3:
            continue
        _, svc, repo = parts
        digest_s = str(getattr(check, "detail", "") or "").strip()
        if _DIGEST_SHA256_RE.fullmatch(digest_s):
            by_svc_repo.setdefault(svc, {}).setdefault(repo, digest_s)

    out: dict[str, str] = {}
    for svc, repo_digests in by_svc_repo.items():
        primary_repo = _primary_health_image_repo(svc.split("#", 1)[0])
        if primary_repo is not None:
            if primary_repo in repo_digests:
                out[svc] = repo_digests[primary_repo]
        else:
            out[svc] = next(iter(repo_digests.values()))
    return out


def _service_digests_from_results(
    results: Sequence[Mapping[str, object]],
) -> dict[str, str]:
    """Extract passing ``{service: sha256:...}`` map from deploy_v2 results."""
    return _service_digests_from_checks(component_digest_checks(results, dry_run=False))


def _service_digests_from_stage_record(
    record: StageRecord | None,
) -> dict[str, str]:
    """Extract passing ``{service: sha256:...}`` map from an operation ``StageRecord``."""
    if record is None:
        return {}
    return _service_digests_from_checks(record.checks)


#: Detail of a ``digest:`` check whose digest the deploy result does not carry (R2 of
#: ``docs/ssot/ops.pipeline.md`` section 2.0: not evaluated, never a pass).
DIGEST_NOT_EVALUATED = "not evaluated: no digest in the deploy result"


def component_digest_checks(
    results: Sequence[Mapping[str, object]], *, dry_run: bool
) -> list[CheckVerdict]:
    """Emit schema-safe ``digest:<service>:<repo>`` verdicts inside ``StageRecord.checks``.

    Each image repository of a unit that a successful deploy command names gets one check:
    green with a ``sha256:`` digest, red with another value, and skipped (not evaluated)
    when the deploy result carries no digest for it.
    """
    if dry_run:
        return []
    checks: list[CheckVerdict] = []
    seen: set[str] = set()
    unread: list[str] = []
    for item in results:
        if item.get("returncode") != 0:
            continue
        services = [
            s.strip() for s in str(item.get("service") or "").split(",") if s.strip()
        ]
        if not services:
            continue
        repo_to_service: dict[str, str] = {}
        for svc in services:
            try:
                spec = service_spec(svc)
            except KeyError:
                continue
            for repo in getattr(spec, "image_repositories", ()) or ():
                repo_to_service[str(repo)] = svc
                unread.append(f"digest:{svc}:{repo}")
        dv2 = _extract_deploy_v2_payload(item)
        detail = (
            (dv2.get("detail") if isinstance(dv2.get("detail"), Mapping) else dv2)
            if isinstance(dv2, Mapping)
            else {}
        )
        digests = detail.get("component_digests")
        if not isinstance(digests, Mapping):
            continue
        for repo, raw_digest in sorted(digests.items()):
            svc = repo_to_service.get(str(repo), services[0])
            check_name = f"digest:{svc}:{repo}"
            if check_name in seen:
                continue
            seen.add(check_name)
            digest_s = str(raw_digest or "").strip()
            checks.append(
                CheckVerdict(
                    check_name,
                    bool(_DIGEST_SHA256_RE.fullmatch(digest_s)),
                    digest_s,
                )
            )
    # An image of a deployed unit with no digest in the result is not evaluated, not left
    # out, so a reader tells an unread digest from a unit that has no image.
    for check_name in dict.fromkeys(unread):
        if check_name not in seen:
            seen.add(check_name)
            checks.append(
                CheckVerdict(check_name, False, DIGEST_NOT_EVALUATED, skipped=True)
            )
    return checks


def operation_checks(results: Sequence[dict], *, dry_run: bool) -> list[CheckVerdict]:
    """One check for each deploy command that ran. A run without a command has one green check."""
    if not results:
        return [
            CheckVerdict(
                "deploy", True, "dry run" if dry_run else "no deploy command applied"
            )
        ]
    checks = []
    for item in results:
        attempts = item.get("attempts") or []
        detail = (
            "; ".join(f"attempt {a['n']}: {a['cause'] or 'ok'}" for a in attempts)
            if len(attempts) > 1
            else ""
        )
        if item.get("returncode") != 0 and not detail:
            detail = str(item.get("stderr") or "")[-200:]
        checks.append(
            CheckVerdict(
                f"{item['type']}:{item['service']}",
                item.get("returncode") == 0,
                detail,
                seconds=float(item.get("seconds") or 0.0),
            )
        )
    return checks


#: The first part of the name of a deploy check (``operation_checks``).
_DEPLOY_CHECK_TYPES = ("staging", "prod")


def check_units(name: str) -> tuple[str, ...]:
    """The services that one check of an ``operation`` record judges; ``()`` for the train.

    ``staging:<a>,<b>`` (a deploy), ``digest:<service>:<image>`` and
    ``<service>:<check>[#<line>]`` name their services. ``hook_env``, ``runner_sdk``,
    ``canary_lines`` and ``host_admission`` run before any deploy and judge the train (#2520).
    """
    head, sep, rest = name.partition(":")
    if not sep:
        return ()
    if head in _DEPLOY_CHECK_TYPES:
        return tuple(s.strip() for s in rest.split(",") if s.strip())
    if head == "digest":
        return (rest.split(":", 1)[0].split("#", 1)[0],)
    return (head,) if "/" in head else ()


def _field(item: object, key: str, default: object = None) -> Any:
    """``key`` of a record or check, read from a ``StageRecord`` or from its JSON."""
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def operation_unit_verdicts(
    record: StageRecord | Mapping[str, Any],
    deployed: Iterable[str],
    live: Iterable[str] = (),
) -> dict[str, str]:
    """For each service, why it gets no ``post`` gate after this ``operation``; ``""`` when
    its operation passed (#2520).

    ``deployed`` are the services that the train deploys: each needs the deploy outcome
    ``deployed`` or ``skipped``. ``live`` are services that ``post`` gates though the train
    did not deploy them (a live Canary line). A service passes when no red check judges it
    (``check_units``); a not-evaluated check is not red. A red check that judges no service
    stopped the train before any deploy, so then no service passes.
    """
    outcomes = dict(_field(record, "deploy_outcomes") or {})
    reds: dict[str, list[str]] = {}
    not_run: dict[str, str] = {}
    train_reds: list[str] = []
    for check in _field(record, "checks") or ():
        name = str(_field(check, "name", ""))
        units = check_units(name)
        if _field(check, "skipped") is True:
            # A deploy that did not run: a dependency of the unit is red (``run_operation``).
            if name.partition(":")[0] in _DEPLOY_CHECK_TYPES:
                for svc in units:
                    not_run[svc] = str(_field(check, "detail", "") or "")
            continue
        if _field(check, "ok") is True:
            continue
        if not units:
            train_reds.append(name)
        for svc in units:
            reds.setdefault(svc, []).append(name)
    deployed = set(deployed)
    verdicts: dict[str, str] = {}
    for svc in sorted(deployed | set(live)):
        if train_reds:
            why = f"the train stopped before any deploy: {', '.join(train_reds)}"
        elif outcomes.get(svc) == "failed":
            why = "its deploy failed"
        elif svc in reds:
            why = f"red in operation: {', '.join(reds[svc])}"
        elif svc in deployed and outcomes.get(svc) not in ("deployed", "skipped"):
            why = not_run.get(svc) or "not deployed: no deploy outcome"
        else:
            why = ""
        verdicts[svc] = why
    return verdicts


def post_checks(hook_results: Sequence[dict]) -> list[CheckVerdict]:
    """One check for each hook slot that ran. No hook ran: one green post_plan check.

    The check of a Canary line ends with ``#<sdk version>`` (``CanaryLine.check``, #2239).

    The detail starts with ``[<version_ref>]`` when the hook has a version: the guard of a
    production promotion reads it back (``staging_gates_verdict``, #1563). A failed hook
    then names its failed tasks and one error line (``failed_hook_detail``, #2180).
    """
    if not hook_results:
        return [
            CheckVerdict(
                "post_plan", True, "0 post hook slots scheduled for applied services"
            )
        ]
    return [
        CheckVerdict(
            f"{item['service']}:{item['slot']}"
            + (f"#{item['line']}" if item.get("line") else ""),
            item.get("status") == "pass",
            (
                (f"[{item['version_ref']}] " if item.get("version_ref") else "")
                + (
                    str(item.get("summary") or "")
                    if item.get("status") == "pass"
                    else failed_hook_detail(item)
                )
            )[:300],
            seconds=float(item.get("duration_seconds") or 0.0),
        )
        for item in hook_results
    ]


def _scheduled_audit_stage_checks(
    hook_results: Sequence[Mapping[str, Any]],
) -> list[CheckVerdict]:
    """Expand per-service `scheduled_audit` sub-checks into unique StageRecord verdicts."""
    if not hook_results:
        return [
            CheckVerdict("scheduled_audit", False, "no scheduled_audit service ran")
        ]
    checks: list[CheckVerdict] = []
    seen: set[str] = set()
    for item in hook_results:
        service = str(item.get("service") or "unknown")
        slot = str(item.get("slot") or "scheduled_audit")
        vref = str(item.get("version_ref") or "").strip()
        vref_prefix = f"[{vref}] " if vref else ""
        sub_checks = item.get("checks") or ()
        if not sub_checks:
            base_name = f"{service}:{slot}"
            name = base_name if base_name not in seen else f"{base_name}#{len(seen)}"
            seen.add(name)
            raw_detail = str(item.get("summary") or item.get("error_message") or "")
            checks.append(
                CheckVerdict(
                    name=name,
                    ok=(item.get("status") == "pass"),
                    detail=(vref_prefix + raw_detail).strip()[:300],
                    seconds=max(0.0, float(item.get("duration_seconds") or 0.0)),
                )
            )
            continue
        for sub in sub_checks:
            sub_name = str(sub.get("name") or "check")
            base_name = f"{service}:{sub_name}"
            name = base_name if base_name not in seen else f"{base_name}#{len(seen)}"
            seen.add(name)
            skipped = bool(sub.get("skipped"))
            ok = False if skipped else bool(sub.get("ok"))
            raw_detail = str(sub.get("detail") or "")
            checks.append(
                CheckVerdict(
                    name=name,
                    ok=ok,
                    detail=(vref_prefix + raw_detail).strip()[:300],
                    seconds=max(0.0, float(sub.get("seconds") or 0.0)),
                    skipped=skipped,
                )
            )
    return checks


def _emit_scheduled_audit_stage_record(
    hook_results: Sequence[Mapping[str, Any]],
    *,
    repo_root: Path,
    started_at: str,
) -> StageRecord | None:
    """Emit the `staging.provider_regression` post record for `scheduled_audit` runs."""
    try:
        sha = (os.environ.get("GITHUB_SHA") or "").strip()
        if not sha:
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        github_event = os.environ.get("GITHUB_EVENT_NAME", "workflow_dispatch")
        event = {"push": "tag", "schedule": "schedule"}.get(github_event, "dispatch")
        ref = os.environ.get("GITHUB_REF") or "refs/heads/main"
        persist = bool(
            os.environ.get("GITHUB_ACTIONS") or os.environ.get("STAGE_RECORD_DIR")
        )
        return write_stage_record(
            env=stage_hook_plan("schedule").stage_id,
            phase="post",
            subject=f"sha:{sha}",
            ref=ref,
            event=event,
            run_url=github_run_url(os.environ),
            started_at=started_at,
            checks=_scheduled_audit_stage_checks(hook_results),
            units=(sdk_unit(),),
            persist=persist,
        )
    except Exception as exc:  # noqa: BLE001 - stage record failure must not crash scheduled audit
        print(
            f"::warning::scheduled_audit stage record not written: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None


def _cell(text: str) -> str:
    """One Markdown table cell: no pipe and no line break."""
    return " ".join(text.replace("|", "\\|").split())[:400]


def write_summary(
    *,
    records: Sequence[StageRecord],
    dry_run: bool,
    path: str | None = None,
) -> None:
    """Render the stage records of this run as the job summary. The records are the only source."""
    target = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not (target and records):
        return
    last = records[-1]
    lines = [
        "## IaC Input Reconcile",
        "",
        f"- Mode: `{'dry-run' if dry_run else 'apply'}`",
        f"- Stage: `{last.env}` `{last.subject}` ({last.event})",
        f"- Units: `{', '.join(last.units) or 'none'}`",
        f"- Uncovered by a hook: `{', '.join(last.uncovered) or 'none'}`",
    ]
    for record in records:
        lines += [
            "",
            f"### {record.phase}: {record.verdict}",
            "",
            "| check | result | seconds | detail |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| `{c.name}` | {'ok' if c.ok else 'FAILED'} | {c.seconds:g} | {_cell(c.detail)} |"
            for c in record.checks
        ]
    with open(target, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


PHASES = ("pre", "operation", "post")


@dataclass
class TrainPlan:
    """What every phase of one release run needs. Each phase builds it again from git."""

    plan: ReconcilePlan
    commands: list[DeployCommand]
    applied: list[DeployCommand]
    slots: str
    before: str


@dataclass
class PhaseOutcome:
    """What an operation or post phase returns: pass or fail, and what it ran."""

    ok: bool
    results: list[dict] = field(default_factory=list)
    hook_results: list[dict[str, object]] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)


def _staging_served(
    args: argparse.Namespace,
    repo_root: Path,
    app_tags: Mapping[str, str],
    *,
    promote_prod: bool,
    target_env: str,
) -> dict[str, tuple[str, str]] | None:
    """The release that Staging runs for each App, for a Staging plan whose base the train
    chose itself; ``None`` otherwise (production is cumulative from its marker)."""
    if promote_prod or target_env != "staging" or args.changed_file or args.before:
        return None
    return staging_served_pins(args.after, repo_root, app_tags)


def _production_served(
    args: argparse.Namespace,
    repo_root: Path,
    app_tags: Mapping[str, str],
    *,
    before: str,
    promote_prod: bool,
) -> dict[str, tuple[str, str]] | None:
    """The release that production runs for each App, for a production plan whose base is the
    production marker (``before``); ``None`` otherwise."""
    if not promote_prod or args.changed_file:
        return None
    return production_served_pins(args.after, before, repo_root, app_tags)


def plan_train(
    args: argparse.Namespace,
    repo_root: Path,
    *,
    before: str,
    promote_prod: bool,
    target_env: str,
) -> TrainPlan:
    """The plan, the deploy commands and the hook slots of ``args.after``."""
    changed_files = (
        list(args.changed_file)
        if args.changed_file
        else changed_files_from_git(repo_root, before or None, args.after)
    )
    tag_overrides: dict[str, str] | None = None
    if args.app_release_tag:
        tag_overrides = load_app_release_tags(
            repo_root, rev=args.after
        ) or load_app_release_tags(repo_root)
        for item in args.app_release_tag:
            if "=" not in item:
                raise SystemExit(
                    f"::error::expected SERVICE=TAG for --app-release-tag, got {item!r}"
                )
            svc, tag = item.split("=", 1)
            tag_overrides[svc.strip()] = tag.strip()
    plan = build_plan(
        changed_files,
        repo_root=repo_root,
        before=before or None,
        after=args.after,
        app_release_tags=tag_overrides,
        staging_served=_staging_served(
            args,
            repo_root,
            tag_overrides
            or load_app_release_tags(repo_root, rev=args.after)
            or load_app_release_tags(repo_root),
            promote_prod=promote_prod,
            target_env=target_env,
        ),
        production_served=_production_served(
            args,
            repo_root,
            tag_overrides
            or load_app_release_tags(repo_root, rev=args.after)
            or load_app_release_tags(repo_root),
            before=before,
            promote_prod=promote_prod,
        ),
    )
    if plan.manual_bootstrap_services:
        print(
            "::warning::Unautomated L1 bootstrap service(s) changed: "
            + ", ".join(plan.manual_bootstrap_services)
            + " — requires explicit owner-approved bootstrap deploy."
        )
    commands = build_deploy_commands(
        plan, iac_ref=args.after, domain=args.domain, timeout=args.timeout
    )
    return TrainPlan(
        plan=plan,
        commands=commands,
        applied=commands_to_apply(
            commands,
            dry_run=args.dry_run,
            promote_prod=promote_prod,
            target_env=target_env,
        ),
        slots=args.post_deploy_hook_slot or _stage_slots_csv(target_env),
        before=before,
    )


def split_hook_slots(slots: str, target_env: str) -> tuple[str, str]:
    """``(operation slots, post slots)`` as CSV. Staging: the operation slot of the stage plan
    (``smoke``) runs in the operation phase and the gate in the post phase. Production: both
    run in the operation phase, ``smoke`` first, so the marker follows ``prod_gate`` (#1563)
    and the ``post`` job needs no ``contents: write``."""
    operation_slot = stage_hook_plan(target_env).operation_slot
    parsed = _parse_hook_slots(slots)
    if target_env == "prod":
        return (
            ",".join(
                [s for s in parsed if s == operation_slot]
                + [s for s in parsed if s != operation_slot]
            ),
            "",
        )
    return (
        ",".join(slot for slot in parsed if slot == operation_slot),
        ",".join(slot for slot in parsed if slot != operation_slot),
    )


def assert_release_ref(
    args: argparse.Namespace, repo_root: Path, target_env: str
) -> None:
    """The ref is a release tag on main. ``--dry-run`` plans only, so it may read any ref."""
    if args.dry_run:
        return
    try:
        validate_iac_ref_form(target_env, classify_ref(args.after))
    except ValueError as exc:
        raise SystemExit(f"::error::{exc}") from exc
    assert_after_on_main(args.after, repo_root)


def _write_payload(
    args: argparse.Namespace, payload: dict[str, object], stage: "StageRun"
) -> None:
    print(json.dumps(payload, sort_keys=True))
    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
    write_summary(records=stage.records, dry_run=args.dry_run)


def _alert_payload(
    args: argparse.Namespace,
    job: str,
    *,
    promote_prod: bool,
    failed_checks: Sequence[CheckVerdict] = (),
    results: Sequence[Mapping[str, object]] = (),
    hook_results: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Alert summary fields written into the ``StageRecord`` artifact for the ``alert`` job."""
    return {
        "phase": job,
        "alert_text": failure_alert_text(
            after=args.after,
            results=results,
            hook_results=hook_results,
            run_url=github_run_url(os.environ),
            promote_prod=promote_prod,
            failed_job=job,
            failed_checks=failed_checks,
        ),
        "hook_results": list(hook_results),
        "results": list(results),
        "promote_prod": promote_prod,
        "dry_run": args.dry_run,
    }


def _assert_observability_dry_run(repo_root: Path) -> None:
    """Validate checked-in SigNoz alerts/dashboards and OpenPanel analytics offline (#2189, #2464)."""
    from common.observability.definitions import assert_observability_dry_run

    assert_observability_dry_run(repo_root)


def run_pre(
    args: argparse.Namespace,
    repo_root: Path,
    stage: StageRun,
    *,
    promote_prod: bool,
    target_env: str,
) -> TrainPlan:
    """Phase ``pre``: guards that change no state. A failure writes a red record and re-raises."""
    checks: list[CheckVerdict] = []
    started = utc_now()
    try:
        before = ""
        with timed_check(checks, "contract"):
            # Validate the durable desired-state coordinate before any production side
            # effect. A branch, SHA, or pre-release must never deploy successfully and
            # only then fail while trying to record its marker.
            before = plan_base(
                args.after,
                args.before,
                promote_prod=promote_prod,
                repo_root=repo_root,
                previous_tag=not args.changed_file,
            )
            if not args.dry_run:
                try:
                    validate_iac_ref_form(target_env, classify_ref(args.after))
                except ValueError as exc:
                    raise SystemExit(f"::error::{exc}") from exc
        # Fail-closed BEFORE planning/deploying: an apply run must promote a release tag
        # (a branch such as `main` is refused, #1628) that is reachable from reviewed main
        # (Infra-011). dry-run is plan-only, so it may inspect any ref.
        if not args.dry_run:
            with timed_check(checks, "provenance"):
                assert_after_on_main(args.after, repo_root)
            # A fixed check of code outside infra2 before each deploy: the Cloudflare edge
            # of the environment answers. A 5xx of a broken Canary passes, so a repair
            # deploy is not stopped; the result is checked after the deploy (#2194).
            with timed_check(checks, "public_edge"):
                check_public_edge(target_env, repo_root, after=args.after)
            # A host that the edge cannot reach is no fault of this release: stop before
            # the deploy spends the tag, and re-run this run when the host is back (#2517).
            with timed_check(checks, "origin_reachable") as note:
                note["detail"] = check_origin_reachable(
                    target_env, repo_root, after=args.after
                )
        train = plan_train(
            args,
            repo_root,
            before=before,
            promote_prod=promote_prod,
            target_env=target_env,
        )
        stage.units = plan_units(train.plan)
        deferred_reproof_detail = ""
        if train.applied and not args.dry_run:
            with timed_check(checks, "app_pins"):
                pins: list[tuple[str, str]] = []
                for cmd in train.applied:
                    is_bootstrap = "--bootstrap" in cmd.argv
                    for svc in (s.strip() for s in cmd.service.split(",") if s.strip()):
                        if svc in APP_SOURCES:
                            app_tag = train.plan.app_release_tags.get(svc, "")
                            if app_tag:
                                try:
                                    assert_app_version_ref_matches_train(
                                        svc,
                                        app_tag,
                                        cmd.deploy_type,
                                        bootstrap=is_bootstrap,
                                        iac_ref=args.after,
                                        repo_root=repo_root,
                                    )
                                    assert_app_version_ref_on_main(
                                        app_tag,
                                        cmd.deploy_type,
                                        service=svc,
                                        repo_root=repo_root,
                                    )
                                except (ValueError, RuntimeError) as exc:
                                    raise SystemExit(f"::error::{exc}") from exc
                                pins.append((svc, app_tag))
                if not promote_prod:
                    # One scan of the stage records for all App pins of this run.
                    try:
                        assert_app_sdk_versions_verified(pins, repo_root=repo_root)
                    except UnverifiedSdkError as exc:
                        try:
                            deferred_reproof_detail = _staging_defer_red_canary_reproof(
                                pins, exc, after=args.after, repo_root=repo_root
                            )
                        except (ValueError, RuntimeError) as defer_exc:
                            raise SystemExit(f"::error::{defer_exc}") from defer_exc
                    except (ValueError, RuntimeError) as exc:
                        raise SystemExit(f"::error::{exc}") from exc
                    try:
                        assert_app_preview_verified(pins, repo_root=repo_root)
                    except (UnverifiedPreviewError, ValueError, RuntimeError) as exc:
                        raise SystemExit(f"::error::{exc}") from exc
        if deferred_reproof_detail:
            checks.append(
                CheckVerdict("canary_reproof", True, deferred_reproof_detail[:300])
            )
        if promote_prod and not args.dry_run:
            with timed_check(checks, "upstream_post"):
                require_upstream_post(
                    args.after,
                    repo_root,
                    before=train.before,
                    required=required_staging_gates(train.plan, repo_root),
                    releases=releases_between,
                )
        if not args.dry_run:
            with timed_check(checks, "observability_dry_run"):
                _assert_observability_dry_run(repo_root)
    except BaseException as exc:
        if all(check.ok for check in checks):
            checks.append(CheckVerdict("plan", False, str(exc)[:300]))
        pre_payload = _alert_payload(
            args, "pre", promote_prod=promote_prod, failed_checks=checks
        )
        stage.emit(
            "pre",
            started,
            checks,
            alert_text=str(pre_payload.get("alert_text") or ""),
        )
        _write_payload(args, pre_payload, stage)
        raise
    stage.emit("pre", started, checks)
    return train


def _service_post_version_ref(
    service: str, *, plan: ReconcilePlan | None, after: str
) -> str:
    """Resolve the release ref recorded on ``post`` checks for ``service``."""
    if plan is not None:
        app_key = (
            service if service in APP_SOURCES else f"{service.split('/', 1)[0]}/app"
        )
        if app_key in APP_SOURCES:
            return (plan.app_release_tags.get(app_key) or after).strip()
    return after.strip()


#: A ``hash_skip`` that carries a gate names its record: ``carried from tag:<tag> <run_url>``.
_CARRIED_FROM = re.compile(r"; carried from tag:\S+ \S+/actions/runs/\d+")


def hash_skip_checks(
    skipped_versions: Mapping[str, str],
    *,
    tags: Sequence[str],
    env: str,
    gate_slot: str,
) -> list[CheckVerdict]:
    """One ``<service>:hash_skip`` check for each App that ``post`` did not gate again (#2519).

    ``tags`` are the release tags before this one, newest first (``prior_release_tags``).
    The ``post`` records of the first ``STAGING_SCAN_TAGS`` of them, the scan of
    ``_staging_before_tag``, are read with ``read_record`` until one holds a gate of the same
    release: ``<service>:<gate_slot>`` with the ``[<version>]`` detail, or a ``hash_skip`` of
    that version that names a record. A green gate passes, carried from that record (its
    subject and ``run_url`` in the detail). A red gate, an unread record before it, or no
    gate within the scan is not evaluated (``skipped``), never a pass: ``run_post`` then runs
    the gate of that App instead. The detail starts with ``[<version>]`` for
    ``staging_gates_verdict``.
    """
    if not skipped_versions:
        return []
    scan = list(tags)[:STAGING_SCAN_TAGS]
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    #: tag -> (record or None, why it is unread or "")
    read: dict[str, tuple[Mapping[str, Any] | None, str]] = {}

    def post_record(tag: str) -> tuple[Mapping[str, Any] | None, str]:
        if tag not in read:
            try:
                reading = read_record(
                    repo,
                    token,
                    env=env,
                    subject=f"tag:{tag}",
                    phase="post",
                    event="push",
                )
                unread = reading.detail if reading.exit_code == EXIT_UNREADABLE else ""
                read[tag] = (reading.record, unread)
            except Exception as exc:  # noqa: BLE001 - an unread record is not evaluated
                read[tag] = (
                    None,
                    f"tag:{tag} post is unread ({type(exc).__name__}: {exc})",
                )
        return read[tag]

    def carried_from(svc: str, ver: str) -> tuple[bool, str]:
        """(True, "<subject> <run_url>") of a green gate, else (False, why not)."""
        if not (repo and token):
            return False, "no GitHub token to read the Staging post records"
        if not ver:
            return False, f"{svc} has no release version to match"
        for tag in scan:
            record, unread = post_record(tag)
            if unread:
                return False, unread
            gates = [
                check
                for check in (record or {}).get("checks") or ()
                if isinstance(check, Mapping)
                and str(check.get("detail") or "").startswith(f"[{ver}]")
                and (
                    check.get("name") == f"{svc}:{gate_slot}"
                    or (
                        check.get("name") == f"{svc}:hash_skip"
                        and _CARRIED_FROM.search(str(check.get("detail") or ""))
                    )
                )
            ]
            if not gates:
                continue
            run_url = (record or {}).get("run_url")
            if all(check.get("ok") is True for check in gates):
                return True, f"tag:{tag} {run_url}"
            return False, (
                f"tag:{tag} post ({run_url}) has a red {gate_slot} of {svc}@{ver}"
            )
        span = f"{scan[0]}..{scan[-1]}" if scan else "(no release tag before this one)"
        return False, f"no post record of {span} holds a {gate_slot} of {svc}@{ver}"

    checks: list[CheckVerdict] = []
    for svc, ver in sorted(skipped_versions.items()):
        ver = str(ver or "").strip()
        prefix = f"[{ver}] " if ver else ""
        ok, why = carried_from(svc, ver)
        checks.append(
            CheckVerdict(
                f"{svc}:hash_skip",
                True,
                f"{prefix}{HASH_SKIP_DETAIL}; carried from {why}",
                seconds=0.0,
            )
            if ok
            else CheckVerdict(
                f"{svc}:hash_skip",
                False,
                f"{prefix}not evaluated: {why}"[:300],
                seconds=0.0,
                skipped=True,
            )
        )
    return checks


def emit_post_record(
    stage: StageRun,
    started: str,
    hook_results: Sequence[dict[str, object]],
    *,
    skip_checks: Sequence[CheckVerdict] = (),
    alert_text: str = "",
) -> None:
    """The ``post`` record: one check for each gate hook or hash-skipped unit, and uncovered units."""
    hooked = {str(item["service"]) for item in hook_results}
    covered = hooked | {c.name.removesuffix(":hash_skip") for c in skip_checks}
    checks = [*(post_checks(hook_results) if hook_results else []), *skip_checks] or (
        post_checks(())
    )
    stage.emit(
        "post",
        started,
        checks,
        uncovered=[
            unit
            for unit in stage.units
            if unit.split(":", 1)[0] in ("app", "infra")
            and unit.split(":", 1)[1] not in covered
        ],
        alert_text=alert_text,
    )


RUNNER_HEALTH_ATTEMPTS = 3
# The /health ``task_sdk`` value of a runner that runs each deploy task under the
# uv.lock of its ref (bootstrap/06.iac_runner/sync_runner.py ``prepare_ref_env``).
RUNNER_TASK_SDK_REF_LOCK = "ref_lock"


def locked_sdk_version_at_ref(ref: str, repo_root: Path) -> str:
    """The infra2-sdk version that ``<ref>:uv.lock`` of this repository locks."""
    res = subprocess.run(
        ["git", "show", f"{ref}:uv.lock"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise ValueError(f"cannot read {ref}:uv.lock: {res.stderr.strip()}")
    return sdk_version_from_lock_text(res.stdout, label=f"{ref}:uv.lock")


def _read_runner_health(runner_url: str) -> dict[str, object]:
    """The JSON body of ``<runner_url>/health``. A 503 (degraded) body is still read."""
    url = f"{runner_url.rstrip('/')}/health"
    last_error = ""
    for attempt in range(1, RUNNER_HEALTH_ATTEMPTS + 1):
        try:
            # httpx, not urllib: Cloudflare answers 403 with an HTML page to the urllib
            # User-Agent, so the body is not JSON (staging v3.1.177). A 503 body is read.
            response = httpx.get(url, timeout=10.0)
            body = json.loads(response.content.decode("utf-8", "replace"))
            if isinstance(body, dict):
                return body
            last_error = f"body is {type(body).__name__}, not an object"
        except (OSError, ValueError, httpx.HTTPError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < RUNNER_HEALTH_ATTEMPTS:
            time.sleep(5)
    raise RuntimeError(f"cannot read {url}: {last_error}")


def assert_runner_sdk_covers_ref(
    after: str,
    repo_root: Path,
    *,
    runner_url: str | None = None,
    read_health: Callable[[str], Mapping[str, object]] | None = None,
    locked_version: Callable[[str, Path], str] | None = None,
) -> str:
    """Stop before any deploy unit when the runner task SDK is older than ``after`` locks.

    An old runner compiles the x-infra2 composes of ``after`` with its image SDK. An older
    SDK rejects keys that a newer one added, so the deploy fails midway (#1822). A runner
    that reports ``task_sdk=ref_lock`` runs each task under ``<after>:uv.lock`` and passes.
    Otherwise the check compares ``sdk_version`` (the image SDK). A runner without
    ``sdk_version`` gives a warning and passes: its ``git_sha`` is the workspace HEAD, not
    the image build commit, so it cannot give the SDK. Returns the verdict detail.
    """
    url = (runner_url or os.environ.get("IAC_RUNNER_URL", "")).strip()
    if not url:
        raise SystemExit(
            "::error::IAC_RUNNER_URL is not set: the reconcile cannot read the "
            "infra2-sdk version of the IaC runner"
        )
    try:
        ref_version = (locked_version or locked_sdk_version_at_ref)(after, repo_root)
        health = (read_health or _read_runner_health)(url)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"::error::runner SDK check failed: {exc}") from exc
    if health.get("task_sdk") == RUNNER_TASK_SDK_REF_LOCK:
        # The runner builds a venv from <after>:uv.lock for each deploy and fails the
        # deploy when that sync fails, so the task imports ref_version (#1822).
        return f"runner task SDK = {after} uv.lock (infra2-sdk {ref_version})"
    raise SystemExit(
        f"::error::runner SDK check failed: {url}/health reports "
        f"task_sdk={health.get('task_sdk')!r} (expected {RUNNER_TASK_SDK_REF_LOCK!r}; "
        f"sdk_version={health.get('sdk_version', 'unknown')!r}, "
        f"{after} locks infra2-sdk {ref_version}). "
        "The runner must run tasks under <after>:uv.lock before deploying."
    )


@functools.lru_cache(maxsize=8)
def _release_canary_lines(after: str, repo_root: Path) -> tuple[CanaryLine, ...]:
    return canary_lines(repo_root, ref=after)


def deployed_canary_lines(after: str, repo_root: Path) -> tuple[CanaryLine, ...]:
    """The Canary lines of the release ``after`` that this run deploys (#2239).

    A production run checks out ``main`` and deploys an older tag, so the lines of the
    checkout can differ from the lines that run. Raise when ``after`` has no slot manifest.
    With no ``after`` (a local run), read the checkout.

    A process reads the release ``after`` one time. ``run_operation`` reads it before the
    first deploy unit of each run that applies a deploy, so a read after the deploy gives the
    same lines and does not fail.
    """
    if not after:
        return canary_lines(repo_root)
    return _release_canary_lines(after, Path(repo_root))


def _manual_canary_line_env(
    app_url: str, target_env: str, version_ref: str, repo_root: Path
) -> dict[str, str]:
    """``CANARY_LINE_VERSION`` of the Canary line that a manual hook run targets (#2239).

    The line is the one whose host is the host of ``app_url`` at ``version_ref``.
    A ``CANARY_LINE_VERSION`` already set wins. With no match the env stays empty, and the
    gate stops with its usage error.
    """
    if os.environ.get("CANARY_LINE_VERSION", "").strip():
        return {}
    host = urllib.parse.urlsplit(app_url).hostname or ""
    env_name = _env_name(target_env)
    try:
        lines = deployed_canary_lines(version_ref, repo_root)
    except ValueError:
        return {}
    for line in lines:
        if host == line.host(env_name):
            return {"CANARY_LINE_VERSION": line.version}
    return {}


def _env_name(target_env: str) -> str:
    return "production" if target_env in ("prod", "production") else "staging"


def _canary_line_in_production(line: CanaryLine) -> bool:
    try:
        return not service_spec(line.service).not_yet_in_production
    except (KeyError, ValueError):
        return True


def check_public_edge(
    target_env: str, repo_root: Path = REPO_ROOT, *, after: str = ""
) -> str:
    """Raise when the Cloudflare edge gives no answer for the host of a Canary line of ``after``."""
    from common.observability.canary_verify import probe_public_edge

    env_name = _env_name(target_env)
    details = []
    for line in deployed_canary_lines(after, repo_root):
        if env_name == "production" and not _canary_line_in_production(line):
            continue
        ok, detail = probe_public_edge(line.host(env_name))
        if not ok:
            raise SystemExit(f"::error::public edge check failed: {detail}")
        details.append(detail)
    return "; ".join(details)


def check_origin_reachable(
    target_env: str, repo_root: Path = REPO_ROOT, *, after: str = ""
) -> str:
    """Raise when the edge cannot reach the host of a Canary line of ``after`` (521, 522, 523).

    The message names the host, not the release: re-run the run when the host answers. Returns
    what was read, for the record of the check: one answer per host, or the reason that no host
    was probed."""
    from common.deploy.origin_ready import probe_origin

    env_name = _env_name(target_env)
    details = []
    for line in deployed_canary_lines(after, repo_root):
        if env_name == "production" and not _canary_line_in_production(line):
            continue
        ok, detail = probe_origin(line.host(env_name))
        if not ok:
            raise SystemExit(
                f"::error::environment not ready, not a fault of this release: {detail}. "
                "Fix the host, then re-run the failed jobs of this run: the tag is kept."
            )
        details.append(detail)
    if not details:
        return "no host probed: no Canary line is in production yet"
    return "; ".join(details)


def check_apps_provisioned(target_env: str, commands, *, client=None) -> str:
    """Raise when an App of ``commands`` has no compose, or no AppRole credentials, in the environment.

    The rollout of an App only finds a compose that exists, and the runner has no right to make an
    AppRole; a new App row therefore stops its first train per environment after the units before
    it were deployed (2026-12-18, ``todo_v4_17``). Read before the first unit, the stop names the
    command and keeps the tag. A Dokploy read that fails is no proof: the record says so, and the
    rollout stops on the same fact if it holds. Returns what was read, for the record."""
    from common.deploy.compose_compile import ComposeSourceError
    from common.deploy.compose_id_drift import check_target
    from common.deploy.env_config import app_compose_target
    from common.deploy.steps.app_rollout import assert_approle_creds_present

    env_name = _env_name(target_env)
    targets = []
    for service in sorted(
        {s.strip() for cmd in commands for s in cmd.service.split(",") if s.strip()}
    ):
        try:
            targets.append(app_compose_target(service, env_name))
        except ValueError:
            continue  # not the App service of a row
    if not targets:
        return "no App unit in this deploy"
    try:
        if client is None:
            from common.deploy.dokploy_client import get_dokploy

            client = get_dokploy()
        projects = list(client.list_projects())
    except Exception as exc:  # noqa: BLE001 — a failed read is not proof of a missing compose
        return f"not read: Dokploy lookup failed ({type(exc).__name__}); the rollout decides"
    stops, read = [], []
    for target in targets:
        row = check_target(client, target, projects)
        command = (
            f"`DEPLOY_ENV={env_name} invoke vault.setup-approle "
            f"--project={target.project_name} --service=app`"
        )
        if row.verdict == "missing":
            stops.append(
                f"{target.service} has no compose in {env_name}: run {command}"
            )
        elif row.verdict == "DRIFT":
            stops.append(f"{target.service}: {row.note}")
        elif row.verdict == "ok":
            try:
                assert_approle_creds_present(
                    target.service, client, row.live_compose_id or ""
                )
            except ComposeSourceError as exc:
                read.append(
                    f"{target.service}: credentials not read ({type(exc).__name__})"
                )
            except ValueError:
                stops.append(
                    f"{target.service} has no Vault AppRole credentials in {env_name}: run {command}"
                )
            except Exception as exc:  # noqa: BLE001 — an unread env is no proof of a missing key
                read.append(
                    f"{target.service}: credentials not read ({type(exc).__name__})"
                )
            else:
                read.append(f"{target.service}: compose and AppRole credentials")
        else:
            read.append(f"{target.service}: not read ({row.note[:80]})")
    if stops:
        raise SystemExit(
            "::error::environment not ready, not a fault of this release: "
            + "; ".join(stops)
            + ". Fix it, then re-run the failed jobs of this run: the tag is kept."
        )
    return "; ".join(read)


def check_public_ingress(
    target_env: str, repo_root: Path = REPO_ROOT, *, after: str = ""
) -> str:
    """Raise when the public SSO path of a Canary line is red (`probe_public_ingress`)."""
    from common.observability.canary_verify import probe_public_ingress

    env_name = _env_name(target_env)
    details = []
    all_lines = deployed_canary_lines(after, repo_root)
    hosts = [
        line.host(env_name)
        for line in all_lines
        if not (env_name == "production" and not _canary_line_in_production(line))
    ]
    if not hosts:
        if env_name == "production" and any(
            not _canary_line_in_production(line) for line in all_lines
        ):
            return "public ingress skipped: SSO Canary not yet in production"
        raise SystemExit("::error::public ingress check failed: no Canary line")
    for host in hosts:
        ok, detail = probe_public_ingress(host)
        if not ok:
            raise SystemExit(f"::error::public ingress check failed: {detail}")
        details.append(detail)
    return "; ".join(details)


def run_canary_reality_gate(
    *,
    target_env: str,
    after: str,
    repo_root: Path,
    line: CanaryLine,
    sleep_fn=time.sleep,
) -> tuple[bool, str]:
    """Run ``tools.canary_verify`` reality checks on the Canary of one line after its deploy."""
    from common.observability.canary_verify import (
        llm_call_awaiting_evidence,
        verify_canary,
    )

    env_name = _env_name(target_env)

    expected_digest = ""
    from common.deploy.steps.app_rollout import (
        resolve_service_image_digest,
        service_exposes_health_digest,
    )

    if service_exposes_health_digest(line.service):
        # The digest that the health body must report is the evidence that this deploy runs
        # this release. A lookup that fails or answers nothing leaves it unproven: the line
        # is not evaluated, never verified without the check (#2519 R3).
        try:
            expected_digest = resolve_service_image_digest(
                line.service, f"v{line.version}"
            )
            why = "" if expected_digest else "the registry gave no digest"
        except Exception as exc:  # noqa: BLE001
            why = f"{type(exc).__name__}: {str(exc)[:120]}"
        if why:
            return (
                False,
                f"canary_verify not evaluated ({env_name}, line {line.line}): the image "
                f"digest of {line.service} v{line.version} is unread ({why})",
            )

    max_attempts = 4
    report = None
    red_llm_attempts = 0
    llm_passed = env_name != "staging"
    llm_summary = ""
    # A passed LLM call whose spans or metrics were not in yet (run 50265268485).
    llm_call: dict[str, object] | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            verify_kwargs: dict[str, object] = {
                "environment": env_name,
                "expected_sdk": line.version,
                "repo_root": repo_root,
                # Staging proves the line with a real LLM call once; once it passes,
                # retries wait for the remaining red pillars without re-spending LLM (#2181, #2239).
                "require_llm": not llm_passed,
                "require_platform_deps": True,
                "expected_version": f"v{line.version}",
                "slot": line.instance,
                "release_ref": after,
            }
            if expected_digest:
                verify_kwargs["expected_digest"] = expected_digest
            if llm_call is not None:
                # Read the evidence of that call again; make no new LLM call.
                verify_kwargs["llm_call"] = llm_call
            report = verify_canary(**verify_kwargs)
        except Exception as exc:  # noqa: BLE001
            return (
                False,
                f"canary_verify failed closed ({env_name}, line {line.line}): {exc}",
            )
        if not llm_passed and report.llm.ok:
            llm_passed = True
            llm_summary = report.llm.summary
        if report.all_ok:
            summary = llm_summary or report.llm.summary
            return (
                True,
                f"canary_verify passed ({env_name}, line {line.line}, "
                f"sdk={report.installed_sdk}, attempt {attempt} of {max_attempts}); "
                f"{summary}",
            )
        # A provider error can pass: a red LLM result gets one more try, not each one.
        # Zero-token SSO pre-probe failures (`sso_ok=False`) did not spend an LLM call (#2428).
        sso_ok = bool(report.llm.details.get("sso_ok", True))
        # Run 50265268485: the call of attempt 2 passed, but its cost spans were not in
        # ClickHouse yet, and that try ended the gate red. A passed call whose evidence
        # is not in yet is not a red LLM try; the next try reads that evidence again.
        llm_call = None if llm_passed else llm_call_awaiting_evidence(report.llm)
        if not report.llm.ok and sso_ok and llm_call is None:
            red_llm_attempts += 1
        hard_fail = red_llm_attempts > 1 or not report.sdk.ok
        if hard_fail or attempt == max_attempts:
            break
        # Name the red pillars of each try: one pass takes about 30 s, and the time of
        # the tries after a deploy is the wait for the evidence that is red (#2194).
        print(
            f"canary_verify attempt {attempt} of {max_attempts} ({env_name}, line "
            f"{line.line}): red {', '.join(sorted(report.red_pillars()))}; next try in 20 s",
            file=sys.stderr,
            flush=True,
        )
        sleep_fn(20)

    assert report is not None
    failures = [f"{name}: {text}" for name, text in report.red_pillars().items()]
    return False, f"canary_verify failed ({env_name}, line {line.line}): " + "; ".join(
        failures
    )


DEFAULT_OPERATION_STATE_FILE = "reconcile-operation-state.json"


def _serialize_check(check: CheckVerdict) -> dict[str, object]:
    return {
        "name": check.name,
        "ok": check.ok,
        "detail": check.detail,
        "severity": check.severity,
        "failure_domain": check.failure_domain,
        "seconds": check.seconds,
        "skipped": check.skipped,
    }


def _deserialize_check(data: Mapping[str, object]) -> CheckVerdict:
    return CheckVerdict(
        str(data["name"]),
        bool(data["ok"]),
        str(data.get("detail") or ""),
        str(data.get("severity") or ""),
        str(data.get("failure_domain") or ""),
        seconds=float(data.get("seconds") or 0.0),
        skipped=bool(data.get("skipped") or False),
    )


def _rev_exists(repo_root: Path, rev: str) -> bool:
    if not rev or is_zero_sha(rev):
        return False
    res = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def _service_hash_skip_allowed(
    service: str,
    *,
    outcomes: Mapping[str, str],
    train: TrainPlan,
    after: str,
    repo_root: Path,
) -> bool:
    """True when ``service`` was hash-skipped in ``operation`` and its pin did not advance since ``train.before``."""
    if outcomes.get(service) != "skipped":
        return False
    if not train.before or is_zero_sha(train.before):
        return False
    if not _rev_exists(repo_root, train.before) or not _rev_exists(repo_root, after):
        return False
    if service in _canary_app_services(repo_root):
        # Canary lines must write their Staging proof on every tag (#2262, #2265).
        return False
    app_key = service if service in APP_SOURCES else f"{service.split('/', 1)[0]}/app"
    if app_key in APP_SOURCES:
        before_tags = load_app_release_tags(repo_root, rev=train.before)
        after_tag = train.plan.app_release_tags.get(app_key, "")
        if not before_tags or not after_tag or before_tags.get(app_key) != after_tag:
            return False
    return True


def _load_operation_stage_record(stage: StageRun) -> StageRecord | None:
    """Return the ``operation`` StageRecord of ``stage`` from memory or ``STAGE_RECORD_DIR``."""
    for rec in reversed(stage.records):
        if (
            rec.phase == "operation"
            and rec.env == stage.env
            and rec.subject == stage.subject
        ):
            return rec
    target_dir = Path(os.environ.get("STAGE_RECORD_DIR", RECORD_DIR))
    path = target_dir / f"{artifact_name(stage.env, 'operation', stage.subject)}.json"
    if not path.is_file():
        return None
    try:
        loaded = StageRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if (
        loaded.env != stage.env
        or loaded.subject != stage.subject
        or loaded.phase != "operation"
    ):
        return None
    return loaded


def _finalize_production_operation(
    args: argparse.Namespace,
    repo_root: Path,
    stage: StageRun,
    *,
    started: str,
    hooks_started: str,
    checks: Sequence[CheckVerdict],
    results: Sequence[dict],
    hook_results: Sequence[dict[str, object]],
    facts: dict[str, object],
    promote_prod: bool,
    deploy_failed: bool,
    hooks_failed: bool,
    canary_verify_checks: Sequence[CheckVerdict] = (),
    observability_failed: bool = False,
    deploy_outcomes: Mapping[str, str] | None = None,
) -> tuple[bool, list[CheckVerdict]]:
    """Record the production marker (unless observability failed) and emit operation/post records."""
    production_marker = ""
    marker_pending = ""
    marker_error: BaseException | None = None
    extra_checks: list[CheckVerdict] = []
    if observability_failed:
        extra_checks.append(
            CheckVerdict(
                "signoz_observability",
                False,
                "SigNoz observability apply failed",
            )
        )
    elif promote_prod and not args.dry_run and not deploy_failed and not hooks_failed:
        marker_began = time.monotonic()
        try:
            production_marker = record_production_marker(args.after, repo_root)
            detail = production_marker
        except ProductionMarkerRejected as exc:
            marker_pending = production_marker_tag(args.after)
            marker_error = exc
            detail = f"pending: {exc}"
            print(
                f"::error::production marker {marker_pending} was rejected: {exc}. "
                "Record it by hand: see docs/ssot/ops.pipeline.md, "
                "section on the production marker."
            )
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - record_production_marker fails with SystemExit; the record is written first, then it re-raises
            marker_error = exc
            detail = f"{type(exc).__name__}: {exc}"
        extra_checks.append(
            CheckVerdict(
                "production_marker",
                bool(production_marker),
                detail[:300],
                seconds=round(time.monotonic() - marker_began, 3),
            )
        )
    # The check of a Canary line comes from ``canary_verify_checks``; its red hook result
    # is in ``hook_results`` only for the alert text, so it adds no second check (#2239).
    own_names = {check.name for check in canary_verify_checks}
    all_checks = [
        *checks,
        *operation_checks(results, dry_run=args.dry_run),
        *component_digest_checks(results, dry_run=args.dry_run),
        *(
            check
            for check in (post_checks(hook_results) if hook_results else [])
            if check.name not in own_names
        ),
        *canary_verify_checks,
        *extra_checks,
    ]
    effective_outcomes = (
        dict(deploy_outcomes)
        if deploy_outcomes is not None
        else deploy_outcomes_from_results(results)
    )
    op_failed = (
        deploy_failed
        or hooks_failed
        or observability_failed
        or marker_error is not None
    )
    op_alert = (
        (
            failure_alert_text(
                after=args.after,
                results=results,
                hook_results=hook_results,
                run_url=stage.run_url,
                promote_prod=promote_prod,
                failed_job="operation",
                failed_checks=[*checks, *canary_verify_checks, *extra_checks],
            )
            or ""
        )
        if op_failed
        else ""
    )
    stage.emit(
        "operation",
        started,
        all_checks,
        deploy_outcomes=effective_outcomes,
        alert_text=op_alert,
    )
    # A production run has no `post` job: its `post` record holds the verdict of `prod_gate`
    # (or a passing hooks check when no service has a gate hook), so the stage card ends
    # Passed or Failed instead of staying at "operation done".
    if (
        promote_prod
        and not args.dry_run
        and not deploy_failed
        and not observability_failed
        and marker_error is None
    ):
        gate_results = [item for item in hook_results if item.get("slot") != "smoke"]
        if gate_results or not hooks_failed:
            emit_post_record(stage, hooks_started, gate_results)
    facts["production_marker"] = production_marker
    facts["marker_pending"] = marker_pending
    if marker_error is not None:
        _write_payload(
            args,
            _alert_payload(
                args,
                "operation",
                promote_prod=promote_prod,
                failed_checks=[*checks, *canary_verify_checks, *extra_checks],
                results=results,
                hook_results=hook_results,
            )
            | facts,
            stage,
        )
        raise marker_error
    return not (deploy_failed or hooks_failed or observability_failed), extra_checks


def record_deferred_production_marker(args: argparse.Namespace, repo_root: Path) -> int:
    """Finalize a deferred production operation after SigNoz observability apply."""
    state_path = Path(
        getattr(args, "operation_state_file", "") or DEFAULT_OPERATION_STATE_FILE
    )
    if not state_path.is_file():
        raise SystemExit(
            f"::error::deferred operation state file not found: {state_path}"
        )
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(
            f"::error::unreadable deferred operation state file {state_path}: {exc}"
        ) from exc
    stage = StageRun(
        env=str(state["env"]),
        subject=str(state["subject"]),
        dry_run=False,
        units=list(state.get("units") or ()),
    )
    checks = [_deserialize_check(item) for item in state.get("checks") or ()]
    canary_verify_checks = [
        _deserialize_check(item) for item in state.get("canary_verify_checks") or ()
    ]
    results = list(state.get("results") or ())
    hook_results = list(state.get("hook_results") or ())
    facts = dict(state.get("facts") or {})
    raw_outcomes = state.get("deploy_outcomes")
    saved_outcomes = dict(raw_outcomes) if isinstance(raw_outcomes, Mapping) else None
    observability_failed = bool(getattr(args, "observability_failed", False))
    ok, extra_checks = _finalize_production_operation(
        args,
        repo_root,
        stage,
        started=str(state["started"]),
        hooks_started=str(state["hooks_started"]),
        checks=checks,
        results=results,
        hook_results=hook_results,
        facts=facts,
        promote_prod=True,
        deploy_failed=False,
        hooks_failed=False,
        canary_verify_checks=canary_verify_checks,
        observability_failed=observability_failed,
        deploy_outcomes=saved_outcomes,
    )
    payload = _alert_payload(
        args,
        "operation",
        promote_prod=True,
        failed_checks=extra_checks if not ok else (),
        results=results,
        hook_results=hook_results + list(state.get("green_results") or ()),
    )
    if ok:
        payload["alert_text"] = None
    _write_payload(args, payload | facts, stage)
    return 0 if ok else 1


def _wave2_app_services(repo_root: Path = REPO_ROOT) -> frozenset[str]:
    """Non-Canary App services and their registry companions: Wave 2, deployed after Wave 1.

    Wave 2 waits for the end of Wave 1, not for its result: a unit waits only for the units
    of ``unit_dependencies`` (#2520)."""
    canary_svcs = _canary_app_services(repo_root)
    wave2: set[str] = set()
    for app_svc in APP_SOURCES:
        if app_svc in canary_svcs:
            continue
        wave2.add(app_svc)
        try:
            wave2.update(service_spec(app_svc).companions)
        except Exception:  # noqa: BLE001 - unmodeled service defaults to single unit
            pass
    return frozenset(wave2)


def _partition_staging_wave_commands(
    commands: Sequence[DeployCommand], repo_root: Path = REPO_ROOT
) -> tuple[list[DeployCommand], list[DeployCommand]]:
    """Split Staging deploy commands into Wave 1 (platform + Canary) and Wave 2 (non-Canary Apps)."""
    wave2_services = _wave2_app_services(repo_root)
    wave1: list[DeployCommand] = []
    wave2: list[DeployCommand] = []
    for cmd in commands:
        names = [s.strip() for s in cmd.service.split(",") if s.strip()]
        if names and all(svc in wave2_services for svc in names):
            wave2.append(cmd)
        else:
            wave1.append(cmd)
    return wave1, wave2


def _skipped_services_for_commands(
    commands: Sequence[DeployCommand],
    *,
    outcomes: Mapping[str, str],
    train: TrainPlan,
    after: str,
    repo_root: Path,
    promote_prod: bool,
) -> tuple[set[str], set[str], set[str]]:
    all_svcs = applied_services(commands)
    if promote_prod:
        return all_svcs, set(), all_svcs
    skipped = {
        svc
        for svc in all_svcs
        if _service_hash_skip_allowed(
            svc,
            outcomes=outcomes,
            train=train,
            after=after,
            repo_root=repo_root,
        )
    }
    return all_svcs, skipped, all_svcs - skipped


def _run_operation_slots(
    train: TrainPlan,
    commands: Sequence[DeployCommand],
    *,
    skipped_services: set[str],
    active_services: set[str],
    force_explicit_services: bool = False,
    repo_root: Path,
    after: str,
    target_env: str,
    domain: str,
    operation_slots: str,
    canary_deployed: bool,
    results: Sequence[Mapping[str, object]] = (),
) -> list[dict[str, object]]:
    if not (commands and operation_slots):
        return []
    canary_kw = {"canary_deployed": False} if not canary_deployed else {}
    service_digests = _service_digests_from_results(results)
    digest_kw = {"service_digests": service_digests} if service_digests else {}
    if not skipped_services and not force_explicit_services:
        return run_post_deploy_app_hooks(
            train.plan,
            commands,
            repo_root=repo_root,
            after=after,
            target_env=target_env,
            domain=domain,
            slot=operation_slots,
            **digest_kw,
            **canary_kw,
        )
    if not active_services:
        return []
    return run_post_deploy_app_hooks(
        train.plan,
        commands,
        services=active_services,
        repo_root=repo_root,
        after=after,
        target_env=target_env,
        domain=domain,
        slot=operation_slots,
        **digest_kw,
        **canary_kw,
    )


def _run_canary_verify_lines(
    *,
    args: argparse.Namespace,
    repo_root: Path,
    promote_prod: bool,
    target_env: str,
    hook_results: list[dict[str, object]],
    green_results: list[dict[str, object]],
    canary_verify_checks: list[CheckVerdict],
    red_services: Collection[str] = (),
) -> bool:
    """Run ``canary_verify`` for active Canary lines and return True when all pass.

    A line whose unit is in ``red_services`` (its deploy or smoke is red) is not verified:
    its own red check names it (#2520)."""
    all_ok = True
    # Each Canary line gets its own check: a red line revokes only its own proof (#2239).
    for line in deployed_canary_lines(args.after, repo_root):
        if promote_prod and not _canary_line_in_production(line):
            continue
        if line.service in red_services:
            continue
        cv_began = time.monotonic()
        cv_ok, cv_detail = run_canary_reality_gate(
            target_env=target_env,
            after=args.after,
            repo_root=repo_root,
            line=line,
        )
        cv_duration = round(time.monotonic() - cv_began, 3)
        canary_verify_checks.append(
            CheckVerdict(
                line.check("canary_verify"),
                cv_ok,
                cv_detail[:300],
                seconds=cv_duration,
            )
        )
        all_ok = all_ok and cv_ok
        canary_result: dict[str, object] = {
            "service": line.service,
            "slot": "canary_verify",
            "line": line.version,
            "environment": "production" if promote_prod else "staging",
            "version_ref": args.after,
            "status": "pass" if cv_ok else "fail",
            "ok": cv_ok,
            "duration_seconds": cv_duration,
            "summary": cv_detail,
        }
        (green_results if cv_ok else hook_results).append(canary_result)
    return all_ok


def _public_ingress_service(after: str, repo_root: Path, *, promote_prod: bool) -> str:
    """The Canary service that the ``public_ingress`` check of ``operation`` names: the
    newest active Canary line, else the first Canary App."""
    fallback = next(iter(sorted(_canary_app_services(repo_root))), NO_CANARY_SERVICE)
    try:
        active_lines = [
            line
            for line in deployed_canary_lines(after, repo_root)
            if not (promote_prod and not _canary_line_in_production(line))
        ]
    except ValueError:
        return fallback
    return active_lines[0].service if active_lines else fallback


def run_operation(
    args: argparse.Namespace,
    repo_root: Path,
    stage: StageRun,
    train: TrainPlan,
    *,
    promote_prod: bool,
    target_env: str,
) -> PhaseOutcome:
    """Phase ``operation``: the deploy, its hooks and the production marker.

    A production run executes ``smoke`` and ``prod_gate`` here and writes the marker only
    after both passed: a failed gate leaves the marker behind, so the next promotion still
    scans the staging gates of this release (#1563). A ``post`` job that pushed the marker
    would hold ``contents: write`` and need a second owner approval.

    A Staging run judges each unit apart (#2520): a red unit stops only the units that wait
    for it, a unit that did not deploy gets a not-evaluated deploy check, and the phase is
    red when any unit is red. A production run stops at its first red step, as before.
    """
    checks: list[CheckVerdict] = []
    started = utc_now()
    results: list[dict] = []
    hook_results: list[dict[str, object]] = []
    operation_slots, post_slots = split_hook_slots(train.slots, target_env)
    admission = host_admission(os.environ)
    if admission is not None:
        checks.append(admission)
        if not admission.ok:
            payload = _alert_payload(
                args, "operation", promote_prod=promote_prod, failed_checks=checks
            )
            stage.emit(
                "operation",
                started,
                checks,
                alert_text=str(payload.get("alert_text") or ""),
            )
            _write_payload(args, payload, stage)
            raise SystemExit(
                f"::error::no deploy: the shared host is not free ({admission.detail})"
            )
    if (train.applied or not promote_prod) and not args.dry_run:
        try:
            if train.applied:
                with timed_check(checks, "hook_env"):
                    hook_services = sorted(
                        {
                            svc
                            for cmd in train.applied
                            for svc in (s.strip() for s in cmd.service.split(","))
                            if svc in APP_SOURCES
                        }
                    )
                    errors: list[object] = []
                    for slots in (operation_slots, post_slots):
                        if hook_services and slots:
                            errors += audit_app_hooks(
                                repo_root,
                                services=hook_services,
                                ambient_env=os.environ,
                                pinned_tags=train.plan.app_release_tags,
                                slots=_parse_hook_slots(slots),
                                target_env=target_env,
                            )["errors"]  # type: ignore[call-overload]
                    if errors:
                        raise SystemExit(
                            "::error::app hook env check failed: "
                            + "; ".join(map(str, errors))
                        )
                # Before any deploy unit: the runner SDK must compile the composes of the ref.
                # The green verdict keeps its detail, so a "runner SDK unknown" warning shows.
                sdk_began = time.monotonic()
                sdk_ok, sdk_detail = False, ""
                try:
                    sdk_detail = assert_runner_sdk_covers_ref(args.after, repo_root)
                    sdk_ok = True
                except BaseException as exc:
                    sdk_detail = str(exc) or type(exc).__name__
                    raise
                finally:
                    checks.append(
                        CheckVerdict(
                            "runner_sdk",
                            sdk_ok,
                            sdk_detail[:300],
                            seconds=round(time.monotonic() - sdk_began, 3),
                        )
                    )
            # Before any deploy unit: the Canary lines of the release are readable. The
            # hooks, canary_verify and public_ingress (which runs after each deploy) read
            # them; a failed read there would leave a deploy with no operation record (#2239, #2265).
            with timed_check(checks, "canary_lines"):
                try:
                    deployed_canary_lines(args.after, repo_root)
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    raise SystemExit(
                        f"::error::cannot read the Canary lines of {args.after}: {exc}"
                    ) from exc
            # Before any deploy unit: each App of the deploy has its compose and its AppRole
            # credentials. A new App row has neither until `invoke vault.setup-approle` ran once
            # (#2517 G14); the stop names that command and keeps the tag.
            if train.applied:
                with timed_check(checks, "app_provisioned") as note:
                    note["detail"] = check_apps_provisioned(target_env, train.applied)
        except BaseException:
            op_pre_payload = _alert_payload(
                args, "operation", promote_prod=promote_prod, failed_checks=checks
            )
            stage.emit(
                "operation",
                started,
                checks,
                alert_text=str(op_pre_payload.get("alert_text") or ""),
            )
            _write_payload(args, op_pre_payload, stage)
            raise
    staging_by_unit = not promote_prod and not args.dry_run
    canary_verify_checks: list[CheckVerdict] = []
    green_results: list[dict[str, object]] = []
    canary_services = _canary_app_services(repo_root)
    hooks_started = utc_now()
    #: Staging: each red unit, with why (#2520).
    red_units: dict[str, str] = {}
    if staging_by_unit:
        # Verdicts by unit (#2520). Wave 1 (platform and Canary) deploys and is verified
        # before Wave 2 (the other Apps). A red unit stops only the units that wait for it:
        # an App waits for its stores, a companion for its App (``unit_dependencies``). A red
        # Canary line, a red smoke or another red unit stops no other unit.
        edges = unit_dependencies()
        blocked: list[CheckVerdict] = []
        for wave, wave_cmds in enumerate(
            _partition_staging_wave_commands(train.applied, repo_root)
        ):
            runnable = [
                cmd for cmd in wave_cmds if not red_dependencies(cmd, red_units, edges)
            ]
            wave_results = run_deploy_commands(runnable) if runnable else []
            results.extend(wave_results)
            for item in wave_results:
                if item.get("returncode") != 0:
                    for svc in str(item.get("service") or "").split(","):
                        red_units[svc.strip()] = "its deploy failed"
            ran = {str(item.get("service")) for item in wave_results}
            for cmd in wave_cmds:
                if cmd.service in ran:
                    continue
                waits = red_dependencies(cmd, red_units, edges)
                why = f"not deployed: it waits for red {', '.join(waits) or 'units'}"
                blocked.append(
                    CheckVerdict(
                        f"{cmd.deploy_type}:{cmd.service}",
                        False,
                        f"not evaluated: {why}"[:300],
                        skipped=True,
                    )
                )
                red_units.update(dict.fromkeys(applied_services([cmd]), why))
            deploy_outcomes = deploy_outcomes_from_results(results)
            _, wave_skipped, wave_active = _skipped_services_for_commands(
                wave_cmds,
                outcomes=deploy_outcomes,
                train=train,
                after=args.after,
                repo_root=repo_root,
                promote_prod=False,
            )
            if operation_slots:
                hook_results.extend(
                    _run_operation_slots(
                        train,
                        wave_cmds,
                        skipped_services=wave_skipped,
                        active_services=wave_active - set(red_units),
                        force_explicit_services=bool(red_units),
                        repo_root=repo_root,
                        after=args.after,
                        target_env=target_env,
                        domain=args.domain,
                        operation_slots=operation_slots,
                        canary_deployed=True,
                        results=results,
                    )
                )
            if wave == 0:
                _run_canary_verify_lines(
                    args=args,
                    repo_root=repo_root,
                    promote_prod=False,
                    target_env=target_env,
                    hook_results=hook_results,
                    green_results=green_results,
                    canary_verify_checks=canary_verify_checks,
                    red_services={
                        *red_units,
                        *(
                            str(item["service"])
                            for item in hook_results
                            if item.get("status") != "pass"
                        ),
                    },
                )
            for item in hook_results:
                if item.get("status") != "pass":
                    red_units.setdefault(
                        str(item["service"]), f"its {item.get('slot')} is red"
                    )
        checks.extend(blocked)
        deploy_outcomes = deploy_outcomes_from_results(results)
        deploy_failed = bool(blocked) or any(
            item.get("returncode") != 0 for item in results
        )
        hooks_failed = any(item.get("status") != "pass" for item in hook_results)
    else:
        if train.applied:
            results = run_deploy_commands(train.applied)
        deploy_outcomes = deploy_outcomes_from_results(results)
        deploy_failed = any(result.get("returncode") != 0 for result in results)
        _, skipped_op_services, active_op_services = _skipped_services_for_commands(
            train.applied,
            outcomes=deploy_outcomes,
            train=train,
            after=args.after,
            repo_root=repo_root,
            promote_prod=promote_prod,
        )
        if train.applied and not args.dry_run and not deploy_failed and operation_slots:
            hook_results = _run_operation_slots(
                train,
                train.applied,
                skipped_services=skipped_op_services,
                active_services=active_op_services,
                repo_root=repo_root,
                after=args.after,
                target_env=target_env,
                domain=args.domain,
                operation_slots=operation_slots,
                canary_deployed=True,
                results=results,
            )
        hooks_failed = any(item.get("status") != "pass" for item in hook_results)
        run_staging_canary = not promote_prod
        if (
            (train.applied or run_staging_canary)
            and not args.dry_run
            and not deploy_failed
            and not hooks_failed
            and (
                run_staging_canary
                or any(svc in active_op_services for svc in canary_services)
            )
        ):
            cv_all_ok = _run_canary_verify_lines(
                args=args,
                repo_root=repo_root,
                promote_prod=promote_prod,
                target_env=target_env,
                hook_results=hook_results,
                green_results=green_results,
                canary_verify_checks=canary_verify_checks,
            )
            hooks_failed = hooks_failed or not cv_all_ok
    # The result of each deploy on the public path, through Cloudflare: the Canary health
    # answers 200 and its summary needs a login. Red keeps the production marker (#2194).
    # Staging: the check judges the Canary line that it names, so it runs unless that line
    # is red (#2520).
    ingress_due = not deploy_failed and not hooks_failed
    if staging_by_unit and train.applied:
        ingress_due = (
            _public_ingress_service(args.after, repo_root, promote_prod=promote_prod)
            not in red_units
        )
    if train.applied and not args.dry_run and ingress_due:
        ingress_began = time.monotonic()
        try:
            ingress_detail, ingress_ok = (
                check_public_ingress(target_env, repo_root, after=args.after),
                True,
            )
        except SystemExit as exc:
            ingress_detail, ingress_ok = str(exc), False
        ingress_seconds = round(time.monotonic() - ingress_began, 3)
        # As a hook result, the alert names it, and a green run clears its page key.
        ingress_service = _public_ingress_service(
            args.after, repo_root, promote_prod=promote_prod
        )
        canary_verify_checks.append(
            CheckVerdict(
                f"{ingress_service}:public_ingress",
                ingress_ok,
                ingress_detail[:300],
                seconds=ingress_seconds,
            )
        )
        hooks_failed = hooks_failed or not ingress_ok
        (green_results if ingress_ok else hook_results).append(
            {
                "service": ingress_service,
                "slot": "public_ingress",
                "environment": "production" if promote_prod else "staging",
                "version_ref": args.after,
                "status": "pass" if ingress_ok else "fail",
                "ok": ingress_ok,
                "duration_seconds": ingress_seconds,
                "summary": ingress_detail,
            }
        )
    facts: dict[str, object] = {
        "plan": train.plan.to_dict(),
        "commands": [command.to_dict() for command in train.commands],
        # what actually ran this invocation vs what is left for a deliberate next step
        # (prod promotion, or — in dry-run — everything is just a plan).
        "applied": [command.to_dict() for command in train.applied],
        "deferred": [
            command.to_dict()
            for command in train.commands
            if command not in train.applied
        ],
        "target_env": target_env,
        "production_marker": "",
        "marker_pending": "",
    }
    if (
        getattr(args, "defer_production_marker", False)
        and promote_prod
        and not args.dry_run
        and not deploy_failed
        and not hooks_failed
    ):
        state_path = Path(
            getattr(args, "operation_state_file", "") or DEFAULT_OPERATION_STATE_FILE
        )
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "started": started,
                    "hooks_started": hooks_started,
                    "env": stage.env,
                    "subject": stage.subject,
                    "units": list(stage.units),
                    "checks": [_serialize_check(c) for c in checks],
                    "canary_verify_checks": [
                        _serialize_check(c) for c in canary_verify_checks
                    ],
                    "results": results,
                    "deploy_outcomes": deploy_outcomes,
                    "hook_results": hook_results,
                    "green_results": green_results,
                    "facts": facts,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return PhaseOutcome(True, results, hook_results + green_results, facts)
    _finalize_production_operation(
        args,
        repo_root,
        stage,
        started=started,
        hooks_started=hooks_started,
        checks=checks,
        results=results,
        hook_results=hook_results,
        facts=facts,
        promote_prod=promote_prod,
        deploy_failed=deploy_failed,
        hooks_failed=hooks_failed,
        canary_verify_checks=canary_verify_checks,
        deploy_outcomes=deploy_outcomes,
    )
    return PhaseOutcome(
        not (deploy_failed or hooks_failed),
        results,
        hook_results + green_results,
        facts,
    )


def _skipped_services_for_post(
    args: argparse.Namespace,
    repo_root: Path,
    stage: StageRun,
    train: TrainPlan,
    *,
    promote_prod: bool,
) -> list[str]:
    """Services whose Staging deploy was hash-skipped and whose pins stayed unchanged."""
    if promote_prod:
        return []
    op_record = _load_operation_stage_record(stage)
    op_outcomes = op_record.deploy_outcomes if op_record is not None else {}
    return sorted(
        svc
        for svc in applied_services(train.applied)
        if _service_hash_skip_allowed(
            svc,
            outcomes=op_outcomes,
            train=train,
            after=args.after,
            repo_root=repo_root,
        )
    )


def _post_needs_app_caches(
    args: argparse.Namespace,
    repo_root: Path,
    *,
    promote_prod: bool,
    target_env: str,
) -> bool:
    """Return True when ``post`` will run at least one App hook requiring Bun/Playwright."""
    if promote_prod:
        return False
    assert_release_ref(args, repo_root, target_env)
    before = plan_base(
        args.after,
        args.before,
        promote_prod=promote_prod,
        repo_root=repo_root,
        previous_tag=not args.changed_file,
    )
    train = plan_train(
        args, repo_root, before=before, promote_prod=promote_prod, target_env=target_env
    )
    _, post_slots = split_hook_slots(train.slots, target_env)
    if promote_prod and args.phase == "post" and not post_slots:
        post_slots = stage_hook_plan(target_env).post_slot or ""
    if not train.applied or not post_slots:
        return False
    stage = StageRun(
        env=stage_hook_plan(target_env).stage_id,
        subject=f"tag:{args.after}",
        dry_run=args.dry_run,
    )
    # A hash-skipped App runs its gate when it has no green gate to carry (``run_post``),
    # so only a skipped unit that is not an App is left out.
    skipped = {
        svc
        for svc in _skipped_services_for_post(
            args, repo_root, stage, train, promote_prod=promote_prod
        )
        if svc not in APP_SOURCES
    }
    active = applied_services(train.applied) - skipped
    return any(
        svc.startswith(("finance_report/", "truealpha/"))
        or hook_prover(svc).startswith(("finance_report/", "truealpha/"))
        for svc in active
    )


def check_env_shared_staging_parity(
    services: Sequence[str],
    repo_root: Path,
    *,
    domain: str = "zitian.party",
    http_get: Callable[[str], tuple[int, str]] | None = None,
) -> list[dict[str, object]]:
    """Exercise ``env_shared=True`` Prod-exclusive runtime surfaces read-only in Staging (#2373 Slice 2).

    Validates compose compile/resource-limit/isolation parity locally and probes shared
    public ``/api/health`` endpoints read-only without deploying Prod-only stacks to Staging.
    """
    from common.deploy.compose_compile import load_stack
    from common.deploy.compose_rules import (
        find_bare_latest_violations,
        inspect_compose,
    )
    from common.deploy.contract import (
        make_deploy_target,
        service_spec,
        validate_deploy_target,
    )
    from common.deploy.evidence import default_http_get

    attrs = service_attrs()
    getter = http_get or default_http_get(timeout=10.0)
    results: list[dict[str, object]] = []
    for svc in sorted(set(services)):
        meta = attrs.get(svc)
        if meta is None or not meta.env_shared:
            continue
        problems: list[str] = []
        compose_file = repo_root / meta.compose_path if meta.compose_path else None
        if compose_file is not None and compose_file.is_file():
            compiled = load_stack(compose_file).compiled
            inspected = inspect_compose(compose_file)
            if inspected.unlimited_services:
                problems.append(
                    f"unlimited services {list(inspected.unlimited_services)}"
                )
            bare_latest = find_bare_latest_violations(compiled)
            if bare_latest:
                problems.append(f"bare latest images {bare_latest}")
        try:
            spec = service_spec(svc)
            try:
                validate_deploy_target(
                    make_deploy_target(
                        service=svc,
                        env="staging",
                        code_version="0" * 40,
                        iac_ref="0" * 40,
                    ),
                    spec,
                )
                problems.append(
                    "validate_deploy_target accepted staging for env_shared"
                )
            except ValueError:
                pass
        except KeyError:
            pass
        if meta.subdomain:
            health_path = (
                "/api/v1/health" if svc == "platform/signoz" else "/api/health"
            )
            url = f"https://{meta.subdomain}.{domain}{health_path}"
            try:
                status, _ = getter(url)
                if status != 200:
                    problems.append(f"{url} returned HTTP {status}")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{url} failed ({exc})")
        ok = not problems
        results.append(
            {
                "service": svc,
                "slot": "env_shared_parity",
                "environment": "staging",
                "version_ref": "",
                "status": "pass" if ok else "fail",
                "ok": ok,
                "duration_seconds": 0.0,
                "summary": "env_shared parity ok" if ok else "; ".join(problems),
            }
        )
    return results


def run_post(
    args: argparse.Namespace,
    repo_root: Path,
    stage: StageRun,
    train: TrainPlan,
    *,
    promote_prod: bool,
    target_env: str,
    operation_failed: bool = False,
) -> PhaseOutcome:
    """Phase ``post``: the gate hooks (``staging_gate`` or ``prod_gate``). It never deploys,
    so it can run again alone on a tag. It writes only its record.

    For a deployed service with no hooks, the ``smoke`` hook of its prover runs: a deploy
    with no check is not a pass (#2181). A Staging unit whose ``operation`` deploy was
    hash-skipped is evaluated, else carried (#2193, #2519): an App that ``hash_skip_checks``
    finds a green gate of its release for skips its hook and records the carried
    ``<service>:hash_skip``; an App with nothing to carry runs its gate like any active
    unit. A unit with no gate (not an App) gets no check and stays in ``uncovered``.

    After a red Staging ``operation`` (``operation_failed``, #2520) it gates only the units
    whose operation passed (``operation_unit_verdicts``). Each other unit, and a unit whose
    prover is red, gets the not-evaluated check ``<service>:post``, stays in ``uncovered``
    and makes the phase red: the record of a red tag is never all green.
    """
    started = utc_now()
    _, post_slots = split_hook_slots(train.slots, target_env)
    if promote_prod and args.phase == "post" and not post_slots:
        post_slots = stage_hook_plan(target_env).post_slot or ""
    hook_results: list[dict[str, object]] = []
    all_applied = applied_services(train.applied)
    canary_services = _canary_app_services(repo_root)
    red_units: dict[str, str] = {}
    if operation_failed and not promote_prod:
        op_record = _load_operation_stage_record(stage)
        if op_record is None:
            red_units = dict.fromkeys(
                all_applied | canary_services,
                "the operation job failed and its record was not read",
            )
        else:
            verdicts = operation_unit_verdicts(op_record, all_applied, canary_services)
            red_units = {svc: why for svc, why in verdicts.items() if why}
    skipped_services = [
        svc
        for svc in _skipped_services_for_post(
            args, repo_root, stage, train, promote_prod=promote_prod
        )
        if svc not in red_units
    ]
    # Only an App has a gate in post (hooks run for APP_SOURCES only).
    skipped_apps = {
        svc: _service_post_version_ref(svc, plan=train.plan, after=args.after)
        for svc in skipped_services
        if svc in APP_SOURCES
    }
    skip_checks: list[CheckVerdict] = []
    if skipped_apps and not args.dry_run:
        walked = hash_skip_checks(
            skipped_apps,
            tags=prior_release_tags(args.after, repo_root),
            env=stage.env,
            gate_slot=stage_hook_plan(target_env).post_slot or "",
        )
        skip_checks = [check for check in walked if check.ok]
        gated_again = set()
        for check in walked:
            if not check.ok:
                svc = check.name.removesuffix(":hash_skip")
                gated_again.add(svc)
                print(
                    f"post: {svc} has no green gate to carry; its gate runs ({check.detail})"
                )
        skipped_services = [svc for svc in skipped_services if svc not in gated_again]
    active_services = all_applied - set(skipped_services) - set(red_units)
    op_record = _load_operation_stage_record(stage)
    service_digests = _service_digests_from_stage_record(op_record)
    canary_post = (not promote_prod) or args.phase == "post"
    if (train.applied or canary_post) and not args.dry_run and post_slots:
        run_hooks = functools.partial(
            run_post_deploy_app_hooks,
            train.plan,
            train.applied,
            repo_root=repo_root,
            after=args.after,
            target_env=target_env,
            domain=args.domain,
            **({"service_digests": service_digests} if service_digests else {}),
            **({"max_workers": 1} if not promote_prod else {}),
        )
        if not skipped_services and not red_units:
            if train.applied:
                hook_results = run_hooks(slot=post_slots)
        elif active_services:
            hook_results = run_hooks(slot=post_slots, services=active_services)
        hooked = {str(item["service"]) for item in hook_results}
        unhooked = active_services - hooked
        for service in sorted(unhooked):
            prover = hook_prover(service, target_env=target_env)
            if prover in red_units:
                red_units[service] = f"its prover {prover} is red in operation"
        provers = {
            hook_prover(service, target_env=target_env)
            for service in unhooked
            if service not in red_units
        } - hooked
        if provers:
            smoke = stage_hook_plan(target_env).operation_slot
            reason = f"no {smoke} hook"
            try:
                proofs = run_hooks(slot=smoke, services=provers)
            except Exception as exc:  # noqa: BLE001 - the gate results must reach the record
                proofs, reason = [], f"{type(exc).__name__}: {exc}"
            hook_results += proofs + [
                {
                    "service": prover,
                    "slot": smoke,
                    "environment": "production" if target_env == "prod" else "staging",
                    "version_ref": args.after,
                    "status": "fail",
                    "ok": False,
                    "duration_seconds": 0.0,
                    "summary": f"{prover} gave no {smoke} result: {reason}"[:300],
                }
                for prover in sorted(
                    provers - {str(item["service"]) for item in proofs}
                )
            ]
        # #2265: every Staging tag (and Prod --phase post replay) gates live Canary lines.
        if canary_post:
            try:
                post_canary_services = sorted(
                    {
                        line.service
                        for line in deployed_canary_lines(args.after, repo_root)
                        if not promote_prod or _canary_line_in_production(line)
                    }
                )
            except ValueError:
                post_canary_services = sorted(
                    svc
                    for svc in canary_services
                    if not promote_prod
                    or not getattr(service_spec(svc), "not_yet_in_production", False)
                )
            missing_canary_post = {
                svc
                for svc in post_canary_services
                if svc not in hooked and svc not in red_units
            }
            if missing_canary_post:
                hook_results += run_hooks(
                    slot=post_slots,
                    services=missing_canary_post,
                )
        if not promote_prod:
            attrs = service_attrs()
            selected_shared = [
                svc
                for svc in train.plan.selected
                if attrs.get(svc) and attrs[svc].env_shared
            ]
            if selected_shared:
                hook_results += check_env_shared_staging_parity(
                    selected_shared,
                    repo_root,
                    domain=args.domain,
                )
    # A unit red in operation is not evaluated, never green (#2520).
    not_evaluated = [
        CheckVerdict(f"{svc}:post", False, f"not evaluated: {why}"[:300], skipped=True)
        for svc, why in sorted(red_units.items())
    ]
    if operation_failed and not promote_prod and not not_evaluated:
        # The operation job is red and no unit is named: nothing here judged the train, so the
        # record must not read as a whole-green post (review of #2586).
        not_evaluated.append(
            CheckVerdict(
                "operation:post",
                False,
                "not evaluated: the operation job failed and no unit of it is red",
                skipped=True,
            )
        )
    post_ok = not not_evaluated and not any(
        item.get("status") != "pass" for item in hook_results
    )
    if not args.dry_run:
        post_alert = (
            (
                failure_alert_text(
                    after=args.after,
                    results=(),
                    hook_results=hook_results,
                    run_url=stage.run_url,
                    promote_prod=promote_prod,
                    failed_job="post",
                    failed_checks=not_evaluated,
                )
                or ""
            )
            if not post_ok
            else ""
        )
        # A skipped unit with no gate gets no check and stays in `uncovered`.
        emit_post_record(
            stage,
            started,
            hook_results,
            skip_checks=[*skip_checks, *not_evaluated],
            alert_text=post_alert,
        )
    return PhaseOutcome(
        post_ok,
        hook_results=hook_results,
    )


def run_train(
    args: argparse.Namespace,
    repo_root: Path,
    *,
    promote_prod: bool,
    target_env: str,
) -> int:
    """Run the phases of ``--phase`` for ``args.after``; the exit code is 1 when one fails."""
    phases = PHASES if args.phase == "all" else (args.phase,)
    stage = StageRun(
        env=stage_hook_plan(target_env).stage_id,
        subject=f"tag:{args.after}",
        dry_run=args.dry_run,
    )
    kwargs = {"promote_prod": promote_prod, "target_env": target_env}
    if "pre" in phases:
        train = run_pre(args, repo_root, stage, **kwargs)
    else:
        # operation and post start from the same two guards that ``pre`` ran.
        assert_release_ref(args, repo_root, target_env)
        before = plan_base(
            args.after,
            args.before,
            promote_prod=promote_prod,
            repo_root=repo_root,
            previous_tag=not args.changed_file,
        )
        train = plan_train(args, repo_root, before=before, **kwargs)
        stage.units = plan_units(train.plan)
    results: list[dict] = []
    hook_results: list[dict[str, object]] = []
    facts: dict[str, object] = {"plan": train.plan.to_dict(), "target_env": target_env}
    failed_job = ""
    for name, run in (("operation", run_operation), ("post", run_post)):
        # a full production train executes its gate inside `operation`, while explicit
        # `--phase post --promote-prod` runs read-only `prod_gate` replay cleanly. A red
        # Staging `operation` still runs `post` for the units that passed (#2520).
        if (
            name not in phases
            or (failed_job and (promote_prod or name != "post"))
            or (name == "post" and promote_prod and args.phase != "post")
        ):
            continue
        extra = (
            {"operation_failed": True}
            if name == "post"
            and (failed_job or getattr(args, "operation_failed", False))
            else {}
        )
        outcome = run(args, repo_root, stage, train, **kwargs, **extra)
        results += outcome.results
        hook_results += outcome.hook_results
        facts |= outcome.facts
        failed_job = failed_job or ("" if outcome.ok else name)
    payload = _alert_payload(
        args,
        failed_job or phases[-1],
        promote_prod=promote_prod,
        results=results,
        hook_results=hook_results,
    )
    if not failed_job:
        payload["alert_text"] = None
    _write_payload(args, payload | facts, stage)
    return 1 if failed_job else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="reconcile changed IaC service inputs")
    parser.add_argument("--repo-root", default=".", help="git repository root")
    parser.add_argument(
        "--before",
        default="",
        help="previous release tag (base for changed-file detection)",
    )
    parser.add_argument("--after", default="", help="release tag to promote (iac_ref)")
    parser.add_argument(
        "--domain", default=os.environ.get("INTERNAL_DOMAIN", "zitian.party")
    )
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument(
        "--dry-run", action="store_true", help="plan only; do not deploy"
    )
    parser.add_argument(
        "--env",
        dest="target_env",
        choices=("staging", "prod", "production", "preview"),
        default=None,
        help="target environment to reconcile ('staging' or 'prod', or 'preview' for --run-hook-slot); default is staging (#940)",
    )
    parser.add_argument(
        "--promote-prod",
        action="store_true",
        help=(
            "explicitly promote prod (production deploys). Default applies STAGING "
            "only; prod is a separate, deliberate promotion — a tag push never "
            "auto-deploys prod."
        ),
    )
    parser.add_argument(
        "--changed-file",
        action="append",
        default=[],
        help="explicit changed file; bypasses git diff when provided",
    )
    parser.add_argument(
        "--app-release-tag",
        action="append",
        default=[],
        metavar="SERVICE=TAG",
        help="override App release_tag for planning (repeatable, e.g. finance_report/app=v0.2.46)",
    )
    parser.add_argument(
        "--run-hook-slot",
        default="",
        help="optional verification hook slot to execute via infra2_sdk.delivery",
    )
    parser.add_argument(
        "--hooks-manifest",
        default="",
        help="path to runtime-hooks.manifest.json when --run-hook-slot is set",
    )
    parser.add_argument(
        "--hook-service",
        default="",
        help="App service key to fetch runtime-hooks.manifest.json for when --hooks-manifest is omitted",
    )
    parser.add_argument(
        "--hook-source-sha",
        default="",
        help="40-hex commit sha for fetching runtime-hooks.manifest.json",
    )
    parser.add_argument(
        "--post-deploy-hook-slot",
        default="",
        help=(
            "comma-separated hook slot(s) from HOOK_SLOTS to run when "
            "post-deploy hooks run (defaults to 'smoke,staging_gate' "
            "for staging and 'smoke,prod_gate' for prod via STAGE_HOOK_PLANS; #1608)"
        ),
    )
    parser.add_argument(
        "--print-changed-files",
        action="store_true",
        help=(
            "print the files that changed between the base release and --after, one per "
            "line; the base is the production marker for --promote-prod (#1646)"
        ),
    )
    parser.add_argument(
        "--print-runner-input-hash",
        action="store_true",
        help=(
            "print the deterministic sha256 input hash for iac-runner at --after "
            "(Wave 0 bootstrap comparison)"
        ),
    )
    parser.add_argument(
        "--check-post-caches",
        action="store_true",
        help=(
            "print true when post will run App hooks requiring Bun/Playwright caches, "
            "or false when every App unit was hash-skipped"
        ),
    )
    parser.add_argument(
        "--phase",
        choices=("all", *PHASES),
        default="all",
        help=(
            "run one phase of the release train: pre (guards and the upstream record), "
            "operation (deploy, smoke, marker) or post (the gate hooks, no deploy). "
            "The default runs the three in order (#1646)"
        ),
    )
    parser.add_argument(
        "--operation-failed",
        action="store_true",
        help=(
            "with --phase post on Staging: the operation job of this run failed, so post "
            "gates only the units whose operation passed (#2520)"
        ),
    )
    parser.add_argument(
        "--run-scheduled-audit",
        action="store_true",
        help=(
            "execute the scheduled_audit runtime hook slot across registered Apps (#1493)"
        ),
    )
    parser.add_argument(
        "--target-url",
        default="",
        help="explicit target URL override when running --run-hook-slot (e.g. preview_gate)",
    )
    parser.add_argument(
        "--version-ref",
        default="",
        help="explicit version ref override when running --run-hook-slot",
    )
    parser.add_argument(
        "--sync-service",
        action="append",
        default=[],
        help="limit --run-scheduled-audit or --audit-app-hooks to specific App service(s) (repeatable)",
    )
    parser.add_argument(
        "--audit-check",
        action="append",
        default=[],
        metavar="CHECK_ID",
        help=(
            "with --run-scheduled-audit and one --sync-service, run only this check of the "
            "scheduled_audit cell: one audit segment (repeatable, #2545)"
        ),
    )
    parser.add_argument(
        "--audit-version-ref",
        default="",
        help=(
            "with --audit-source-sha: the release tag of the one --sync-service that the "
            "plan read; the audit reads no pin again (#2545)"
        ),
    )
    parser.add_argument(
        "--audit-source-sha",
        default="",
        help="the 40-hex commit of --audit-version-ref (#2545)",
    )
    parser.add_argument(
        "--plan-audit-segments",
        action="store_true",
        help=(
            "print the segments of the scheduled audit as JSON and write segments=<json> "
            "to $GITHUB_OUTPUT (#2545)"
        ),
    )
    parser.add_argument(
        "--audit-app-hooks",
        action="store_true",
        help="validate 5-slot schema v3 runtime-hooks.manifest.json contracts for registered Apps (#1608)",
    )
    parser.add_argument("--output-json", default="", help="optional output JSON path")
    parser.add_argument(
        "--defer-production-marker",
        action="store_true",
        help="defer production marker and operation stage record until after SigNoz apply",
    )
    parser.add_argument(
        "--record-production-marker",
        action="store_true",
        help="record deferred production marker and emit operation/post stage records",
    )
    parser.add_argument(
        "--observability-failed",
        action="store_true",
        help="used with --record-production-marker when SigNoz observability apply failed",
    )
    parser.add_argument(
        "--operation-state-file",
        default=DEFAULT_OPERATION_STATE_FILE,
        help="state JSON path shared between --defer-production-marker and --record-production-marker",
    )
    parser.add_argument(
        "--artifacts-dir",
        default="",
        help="optional persistent directory for --run-scheduled-audit hook artifacts",
    )
    args = parser.parse_args(argv)
    if args.target_env == "preview" and not args.run_hook_slot:
        raise SystemExit("::error::--env preview requires --run-hook-slot")
    if (args.audit_check or args.audit_source_sha or args.audit_version_ref) and (
        not args.run_scheduled_audit or len(args.sync_service) != 1
    ):
        parser.error(
            "--audit-check, --audit-version-ref and --audit-source-sha need "
            "--run-scheduled-audit and exactly one --sync-service"
        )
    if bool(args.audit_version_ref) != bool(args.audit_source_sha):
        parser.error("--audit-version-ref and --audit-source-sha go together")
    # A bad plan fails at once, before the turn wait.
    if args.audit_source_sha and not re.fullmatch(
        r"[0-9a-f]{40}", args.audit_source_sha
    ):
        parser.error(f"--audit-source-sha {args.audit_source_sha!r} is not 40-hex")
    promote_prod = bool(args.promote_prod or args.target_env in ("prod", "production"))
    target_env = "prod" if promote_prod else "staging"

    repo_root = Path(args.repo_root).resolve()
    if args.plan_audit_segments:
        segments = plan_scheduled_audit_segments(
            repo_root,
            target_env=target_env,
            domain=args.domain,
            services=args.sync_service or None,
        )
        text = json.dumps(segments, separators=(",", ":"))
        print(text)
        if github_output := os.environ.get("GITHUB_OUTPUT"):
            with open(github_output, "a", encoding="utf-8") as handle:
                handle.write(f"segments={text}\n")
        if not segments:
            print("::error::the scheduled audit has no service to run", file=sys.stderr)
            return 1
        return 0
    if args.run_scheduled_audit:
        started_at = utc_now()
        hook_results = run_scheduled_app_audits(
            repo_root,
            target_env=target_env,
            slot="scheduled_audit",
            base_domain=args.domain,
            services=args.sync_service or None,
            artifacts_dir=Path(args.artifacts_dir) if args.artifacts_dir else None,
            checks=args.audit_check,
            pinned_ref=args.audit_version_ref,
            pinned_sha=args.audit_source_sha,
        )
        out_payload = {"scheduled_audit_results": hook_results}
        print(json.dumps(out_payload, sort_keys=True))
        if args.artifacts_dir:
            artifacts_root = Path(args.artifacts_dir)
            artifacts_root.mkdir(parents=True, exist_ok=True)
            (artifacts_root / "scheduled-audit-result.json").write_text(
                json.dumps(out_payload, indent=2), encoding="utf-8"
            )
        if args.output_json:
            Path(args.output_json).write_text(
                json.dumps(out_payload, indent=2), encoding="utf-8"
            )
        # A result whose release moved, or that had no served release, proves nothing: it
        # is not in the stage record, and its service stays unevaluated in the report of
        # this segment (#2545).
        moved = [r for r in hook_results if r.get("status") == AUDIT_UNEVALUATED]
        if moved:
            from common.deploy.deploy_guard_audit import REPORT_ENV, record_unevaluated

            if os.environ.get(REPORT_ENV):
                record_unevaluated(
                    {str(r["service"]): str(r.get("summary") or "") for r in moved}
                )
        evaluated = [r for r in hook_results if r not in moved]
        if evaluated or not moved:
            _emit_scheduled_audit_stage_record(
                evaluated, repo_root=repo_root, started_at=started_at
            )
        return 1 if any(item.get("status") != "pass" for item in evaluated) else 0
    if args.audit_app_hooks:
        audit_res = audit_app_hooks(
            repo_root,
            services=args.sync_service,
        )
        print(json.dumps(audit_res, sort_keys=True))
        if args.output_json:
            Path(args.output_json).write_text(
                json.dumps(audit_res, indent=2), encoding="utf-8"
            )
        return 0 if audit_res.get("ok") else 1
    if args.run_hook_slot:
        if args.run_hook_slot not in HOOK_SLOTS:
            raise SystemExit(
                f"::error::unknown hook slot {args.run_hook_slot!r}; allowed: {list(HOOK_SLOTS)}"
            )
        admission = host_admission(os.environ)
        if admission is not None and not admission.ok:
            raise SystemExit(
                f"::error::no hook run: the shared host is not free ({admission.detail})"
            )
        version_ref = args.version_ref or args.after or "main"
        explicit_url = args.target_url
        app_url = explicit_url or f"https://{args.domain}"
        hook_cwd = repo_root
        tmp_checkout = None
        commit_sha = args.hook_source_sha or ""
        local_manifests = _discover_local_service_hook_manifests(repo_root)
        rel_local = (
            (
                local_manifests.get(args.hook_service)
                or LOCAL_SERVICE_HOOK_MANIFESTS.get(args.hook_service)
            )
            if args.hook_service
            else None
        )
        if args.hooks_manifest:
            manifest_or_path = Path(args.hooks_manifest)
            if args.hook_service and not explicit_url:
                if args.hook_service not in APP_SOURCES and rel_local:
                    app_url = _local_service_app_url(
                        args.hook_service,
                        "prod" if promote_prod else target_env,
                        args.domain,
                    )
                else:
                    resolved_ver, _, app_url = resolve_app_hook_coordinates(
                        args.hook_service,
                        repo_root=repo_root,
                        after=args.version_ref or args.after,
                        target_env=target_env,
                        domain=args.domain,
                        source_sha=args.hook_source_sha or ("a" * 40),
                    )
                    version_ref = args.version_ref or resolved_ver
        elif args.hook_service and args.hook_service not in APP_SOURCES and rel_local:
            local_path = Path(repo_root) / rel_local
            if not local_path.is_file():
                local_path = REPO_ROOT / rel_local
            manifest_or_path = load_hooks_manifest(local_path)
            version_ref = args.version_ref or args.after or "main"
            app_url = explicit_url or _local_service_app_url(
                args.hook_service,
                "prod" if promote_prod else target_env,
                args.domain,
            )
            hook_cwd = local_path.parent
        elif args.hook_service and args.hook_source_sha:
            if not explicit_url:
                resolved_ver, _, app_url = resolve_app_hook_coordinates(
                    args.hook_service,
                    repo_root=repo_root,
                    after=args.version_ref or args.after,
                    target_env=target_env,
                    domain=args.domain,
                    source_sha=args.hook_source_sha,
                )
                version_ref = args.version_ref or resolved_ver
            manifest_or_path = fetch_hooks_manifest(
                args.hook_service, args.hook_source_sha
            )
            hook_cwd, tmp_checkout = resolve_app_hook_cwd(
                args.hook_service,
                args.hook_source_sha,
                release_ref=_slot_release_ref(
                    manifest_or_path, (args.run_hook_slot,), version_ref
                ),
                repo_root=repo_root,
            )
        elif args.hook_service:
            resolved_ver, resolved_sha, resolved_url = resolve_app_hook_coordinates(
                args.hook_service,
                repo_root=repo_root,
                after=args.version_ref or args.after,
                target_env=target_env,
                domain=args.domain,
                app_url=explicit_url,
            )
            version_ref = args.version_ref or resolved_ver
            app_url = explicit_url or resolved_url
            commit_sha = resolved_sha
            manifest_or_path = fetch_hooks_manifest(args.hook_service, resolved_sha)
            hook_cwd, tmp_checkout = resolve_app_hook_cwd(
                args.hook_service,
                resolved_sha,
                release_ref=_slot_release_ref(
                    manifest_or_path, (args.run_hook_slot,), version_ref
                ),
                repo_root=repo_root,
            )
        else:
            raise SystemExit(
                "::error::--run-hook-slot requires either --hooks-manifest or both "
                "--hook-service and --hook-source-sha"
            )
        line_env = (
            _manual_canary_line_env(
                app_url,
                "prod" if promote_prod else target_env,
                version_ref,
                repo_root,
            )
            if args.hook_service in _canary_app_services(repo_root)
            else {}
        )
        hook_env = (
            "production"
            if promote_prod
            else (
                "preview"
                if args.target_env == "preview" or args.run_hook_slot == "preview_gate"
                else "staging"
            )
        )
        manual_commit_sha = (
            commit_sha if re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha) else ""
        )
        try:
            hook_res = execute_app_hook_slot(
                manifest_or_path,
                args.run_hook_slot,
                app_url=app_url,
                environment=hook_env,
                version_ref=version_ref,
                cwd=hook_cwd,
                service_id=args.hook_service,
                commit_sha=manual_commit_sha,
                **({"ambient_env": {**os.environ, **line_env}} if line_env else {}),
            )
        finally:
            if tmp_checkout is not None:
                tmp_checkout.cleanup()
        print(json.dumps(hook_res.to_dict(), sort_keys=True))
        return 0 if hook_res.status == "pass" else 1

    if not args.after:
        raise SystemExit("::error::--after is required for IaC input reconcile")
    if args.record_production_marker:
        if not promote_prod:
            raise SystemExit(
                "::error::--record-production-marker requires --promote-prod"
            )
        return record_deferred_production_marker(args, repo_root)
    if args.print_runner_input_hash:
        from common.deploy.config_hash import iac_runner_input_hash

        print(iac_runner_input_hash(repo_root, ref=args.after or None))
        return 0
    if args.check_post_caches:
        print(
            "true"
            if _post_needs_app_caches(
                args, repo_root, promote_prod=promote_prod, target_env=target_env
            )
            else "false"
        )
        return 0
    if args.print_changed_files:
        base = plan_base(
            args.after,
            args.before,
            promote_prod=promote_prod,
            repo_root=repo_root,
            previous_tag=not args.changed_file,
        )
        print("\n".join(changed_files_from_git(repo_root, base or None, args.after)))
        return 0
    return run_train(args, repo_root, promote_prod=promote_prod, target_env=target_env)
