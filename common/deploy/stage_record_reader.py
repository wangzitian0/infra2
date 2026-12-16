#!/usr/bin/env python3
"""Read the stage records of this repository that the Actions artifacts hold (#1645, #1646).

A stage task uploads each record (``common/deploy/stage_record.py``) as the artifact
``stage-<env>-<phase>-<subject>``. ``list`` prints the records that pass the same provenance
checks as ``tools/ci_tree_reuse.py``. A record counts only when all of these are true:

1. The artifact is not expired.
2. The run that uploaded it is in this repository (not a fork).
3. The run is a run of the workflow that owns the env, with an event that the env allows.
4. The record names the same env and the same artifact name, and its ``run_url`` is that run.
5. The run built the commit of the subject (see ``_run_is_the_subject``).

``read`` judges the newest record of one env, phase and subject. It adds two checks: the run
event is the required one (``push`` for a tag soak: a dispatch run does not count) and the
commit of the subject is on ``main``. It judges the checks of the record, not its ``verdict``
field. The exit code is 0 for a pass, 1 for a refusal and 4 when it cannot decide.

The command lines are ``python -m common.deploy.stage_record_reader list`` and ``... read``.

Fail safe: ``list`` skips an artifact it doubts and writes the reason to stderr. A read that
GitHub did not answer (HTTP 403, 429 or 5xx, or a network error) is not a doubt about one
artifact: it stops ``list`` and the Canary proof scan with ``RuntimeError``. ``read`` never passes on a doubt. Standard library only: a step may run it before any dependency is installed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from common.deploy.github_api import (
    Opener,
    get_json,
    github_headers,
    is_transient,
    with_retry,
)

AGENT = "infra2-stage-records/1.0"
PREFIX = "stage-"
MAX_PAGES = 100
MAX_PROOF_TAGS = 60
PHASES = ("pre", "operation", "post")
EXIT_PASS, EXIT_REFUSED, EXIT_UNREADABLE = 0, 1, 4
#: ``compare/main...<sha>`` says ``behind`` or ``identical`` when ``sha`` is on main.
ON_MAIN = ("behind", "identical")
_RECONCILE = ".github/workflows/reconcile-iac-inputs.yml"
# The stage ids in this module are keys of `stages` in the SDK `stages.yaml`. The writer
# reads them from `infra2_sdk.delivery.CELL_POLICIES`. This module uses only the standard
# library, so it keeps them as literals.
_STAGING_ENV = "staging.release_validation"
#: env -> (workflow path, events that may write its records)
WRITERS: dict[str, tuple[str, frozenset[str]]] = {
    _STAGING_ENV: (
        _RECONCILE,
        frozenset({"push", "workflow_dispatch"}),
    ),
    "staging.provider_regression": (
        ".github/workflows/ops-checks.yml",
        frozenset({"schedule", "workflow_dispatch"}),
    ),
    "prod.release_integrity": (_RECONCILE, frozenset({"push", "workflow_dispatch"})),
    "github_ci.merge_authority": (
        ".github/workflows/infra-ci.yml",
        frozenset({"push"}),
    ),
    "preview.runtime": (
        ".github/workflows/deploy.yml",
        frozenset({"workflow_dispatch"}),
    ),
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def open_url(request: urllib.request.Request, timeout: float = 30) -> Any:
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def _download(url: str, token: str, opener: Opener) -> bytes:
    """The zip bytes. GitHub answers 302; the signed target takes no Authorization header."""

    def call() -> bytes:
        try:
            request = urllib.request.Request(url, headers=github_headers(token, AGENT))
            with opener(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as err:
            if err.code != 302 or not err.headers.get("Location"):
                raise
            with opener(
                urllib.request.Request(err.headers["Location"]), timeout=60
            ) as response:
                return response.read()

    return with_retry(call)


#: The tag in a stage record name such as `...-post-tag-v3.2.102`.
_TAG_SUBJECT_IN_NAME = re.compile(r"-tag-(v\d+\.\d+\.\d+)$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


def _check_artifact(
    artifact: dict, repo: str, token: str, opener: Opener
) -> tuple[dict, dict] | str:
    """``(record, run)`` of one artifact, or the reason that a provenance check fails."""
    origin = artifact.get("workflow_run")
    if artifact.get("expired") is not False:
        return "the artifact is expired"
    if not isinstance(origin, dict):
        return "the artifact names no run"
    run_id, repo_id = origin.get("id"), origin.get("repository_id")
    if (
        not isinstance(run_id, int)
        or repo_id is None
        or repo_id != origin.get("head_repository_id")
    ):
        return "the run is not in this repository (fork)"
    # The run, the archive and, for a tag record, the commit of the tag are independent
    # reads: make them at the same time. The reads and their number stay the same; the
    # App pins scan of `pre` spent 68.1 s on them one after the other (#2194).
    tag = _TAG_SUBJECT_IN_NAME.search(str(artifact.get("name") or ""))
    ident = tag.group(1) if tag else ""
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        run_read = pool.submit(
            get_json, f"/repos/{repo}/actions/runs/{run_id}", token, opener, AGENT
        )
        zip_read = pool.submit(
            _download, str(artifact["archive_download_url"]), token, opener
        )
        commit_read = (
            pool.submit(
                get_json, f"/repos/{repo}/commits/{ident}", token, opener, AGENT
            )
            if ident
            else None
        )
        run = run_read.result()
        archive = zipfile.ZipFile(io.BytesIO(zip_read.result()))
        commits = {ident: commit_read} if commit_read else {}
        files = [n for n in archive.namelist() if n.endswith(".json")]
        if len(files) != 1:
            return "the artifact does not hold one JSON file"
        record = json.loads(archive.read(files[0]).decode("utf-8"))
        if not isinstance(record, dict) or record.get("schema") != 1:
            return "the file is not a stage record"
        env, phase, subject = (
            record.get("env"),
            record.get("phase"),
            str(record.get("subject")),
        )
        writer = WRITERS.get(str(env))
        if writer is None or run.get("path") != writer[0]:
            return "the run is not a run of the workflow that owns the env"
        if run.get("event") not in writer[1]:
            return f"the run event {run.get('event')!r} is not allowed for the env"
        if (
            phase not in PHASES
            or artifact.get("name")
            != f"{PREFIX}{env}-{phase}-{subject.replace(':', '-')}"
            or not str(record.get("run_url", "")).endswith(f"/actions/runs/{run_id}")
            or not isinstance(record.get("checks"), list)
        ):
            return "the record does not match its artifact name or its run"
        if not _run_is_the_subject(
            run, subject, repo, token, opener, commits, env=str(env), record=record
        ):
            return "the run did not build the commit of the subject"
    return record, run


def _run_is_the_subject(
    run: dict,
    subject: str,
    repo: str,
    token: str,
    opener: Opener,
    commits: Mapping[str, concurrent.futures.Future] | None = None,
    *,
    env: str = "",
    record: Mapping[str, Any] | None = None,
) -> bool:
    """The run built the commit that the subject names, on main or on that tag.

    ``sha:<commit>``: for ``preview.runtime``, a run on main whose ``record["units"]``
    records ``@{ident}`` for a 40-hex commit; otherwise a run on main whose ``head_sha``
    is the commit. ``tag:<tag>`` from a tag push: a run on that tag whose ``head_sha``
    is the commit of the tag. ``tag:<tag>`` from a dispatch: a run on main. A run of any
    other branch never counts, whatever it uploaded.
    """
    kind, _, ident = subject.partition(":")
    branch, head = run.get("head_branch"), run.get("head_sha")
    if kind == "sha":
        if env == "preview.runtime":
            if branch != "main" or not _HEX40_RE.fullmatch(ident):
                return False
            units = (record or {}).get("units")
            return isinstance(units, list) and any(
                isinstance(unit, str) and unit.endswith(f"@{ident}") for unit in units
            )
        return branch == "main" and head == ident
    if kind != "tag":
        return False
    if run.get("event") == "push":
        read = (commits or {}).get(ident)
        commit = (
            read.result()
            if read is not None
            else get_json(f"/repos/{repo}/commits/{ident}", token, opener, AGENT)
        )
        return branch == ident and head == commit.get("sha")
    return branch == "main"


def _artifacts(
    repo: str,
    token: str,
    opener: Opener,
    name: str = "",
    *,
    max_pages: int = MAX_PAGES,
) -> Iterator[dict]:
    """Artifacts of the repository (only those with ``name`` when it is given), newest first."""
    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode(
            {"per_page": 100, "page": page, **({"name": name} if name else {})}
        )
        data = get_json(
            f"/repos/{repo}/actions/artifacts?{query}", token, opener, AGENT
        )
        items = [a for a in data.get("artifacts", []) if isinstance(a, dict)]
        yield from items
        if len(items) < 100:
            return


def _unread(exc: BaseException) -> bool:
    """True when GitHub did not answer the read: HTTP 403 or 429 (a refusal or a rate limit),
    HTTP 5xx or a network error after the bounded repeats. Such a record is unread, not absent."""
    refused = isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429)
    return refused or is_transient(exc)


def _listed(repo: str, token: str, opener: Opener, max_pages: int) -> Iterator[dict]:
    """The artifacts of ``_artifacts``. A listing page that GitHub did not answer is ``RuntimeError``."""
    try:
        yield from _artifacts(repo, token, opener, max_pages=max_pages)
    except Exception as exc:
        if not _unread(exc):
            raise
        raise RuntimeError(
            f"stage_records: the artifact listing is unread ({type(exc).__name__}: {exc})"
        ) from exc


def _created(artifact: dict) -> datetime:
    return datetime.fromisoformat(str(artifact["created_at"]).replace("Z", "+00:00"))


def _checked_records(
    repo: str,
    token: str,
    opener: Opener,
    *,
    prefix: str,
    subject: str,
    phase: str,
    since: datetime | None,
    phases: Collection[str] | None = None,
    max_pages: int = MAX_PAGES,
) -> Iterator[tuple[datetime, dict]]:
    """``(created, record)`` of each record that passes the provenance checks, newest first."""
    allowed_phases = (
        set(phases) if phases is not None else ({phase} if phase else set())
    )
    for artifact in _listed(repo, token, opener, max_pages):
        name = str(artifact.get("name") or "")
        if since and _created(artifact) < since:
            return
        if not name.startswith(prefix):
            continue
        if allowed_phases and not any(f"-{p}-" in name for p in allowed_phases):
            continue
        if subject and not name.endswith("-" + subject.replace(":", "-")):
            continue
        try:
            checked = _check_artifact(artifact, repo, token, opener)
        except Exception as exc:  # noqa: BLE001 - one bad artifact never hides the others
            if _unread(exc):
                # An unread record is not an absent record. A skipped newer red Canary
                # record lets an older pass count; a skipped pass refuses a good pin (#1644).
                raise RuntimeError(
                    f"stage_records: {name} is unread ({type(exc).__name__}: {exc})"
                ) from exc
            print(
                f"stage_records: skip {name} ({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            continue
        record = checked[0] if isinstance(checked, tuple) else None
        if (
            record
            and (not allowed_phases or record["phase"] in allowed_phases)
            and record["subject"] == (subject or record["subject"])
        ):
            yield _created(artifact), record


def _env_prefix(env: str) -> str:
    return PREFIX + env + ("-" if "." in env else ".") if env else PREFIX


def list_records(
    repo: str,
    token: str,
    *,
    env: str = "",
    subject: str = "",
    phase: str = "",
    last: int = 0,
    since: datetime | None = None,
    opener: Opener = open_url,
) -> list[dict]:
    """The records that pass the provenance checks, newest first.

    ``env`` is a stage id (``staging.release_validation``) or its first part (``staging``).
    ``last`` keeps the newest N subjects (0 keeps all). ``since`` ignores older artifacts.
    """
    found: list[tuple[datetime, dict]] = []
    for item in _checked_records(
        repo,
        token,
        opener,
        prefix=_env_prefix(env),
        subject=subject,
        phase=phase,
        since=since,
    ):
        found.append(item)
        # Newest first: once N+1 subjects are seen, the N newest are complete.
        if last and len({(r["env"], r["subject"]) for _, r in found}) > last:
            break
    found.sort(key=lambda item: (item[0], PHASES.index(item[1]["phase"])), reverse=True)
    records = [record for _, record in found]
    if last:
        keep = list(dict.fromkeys((r["env"], r["subject"]) for r in records))[:last]
        records = [r for r in records if (r["env"], r["subject"]) in keep]
    return records


def _named_record(repo: str, token: str, opener: Opener, name: str) -> dict | None:
    """The record of the newest artifact called ``name`` that passes each provenance check.

    A read that GitHub does not answer is ``RuntimeError``: an unread record is not absent.
    """
    try:
        listed = list(_artifacts(repo, token, opener, name, max_pages=1))
    except Exception as exc:  # noqa: BLE001
        if _unread(exc):
            raise RuntimeError(
                f"stage_records: the listing of {name} is unread ({type(exc).__name__}: {exc})"
            ) from exc
        raise
    for artifact in listed:
        if artifact.get("name") != name:
            continue
        try:
            checked = _check_artifact(artifact, repo, token, opener)
        except Exception as exc:  # noqa: BLE001
            if _unread(exc):
                raise RuntimeError(
                    f"stage_records: {name} is unread ({type(exc).__name__}: {exc})"
                ) from exc
            print(
                f"stage_records: skip {name} ({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            continue
        record = checked[0] if isinstance(checked, tuple) else None
        if record and record.get("event") in ("tag", "push"):
            return record
    return None


def canary_proof_records(
    repo: str, token: str, tags: Iterable[str], opener: Opener = open_url
) -> Iterator[dict]:
    """The Staging soak record of each release tag in ``tags``, newest first (#2239).

    ``common/deploy/canary_lines.py`` applies the proof rule to them; the caller stops the
    scan when each line it needs is decided. The scan reads each record by its artifact name,
    so its depth does not depend on how many other artifacts the repository holds (a listing
    of all artifacts reached back 11 days in 20 pages on 2026-12-07). It reads at most
    ``MAX_PROOF_TAGS`` tags. An unread record stops the scan with ``RuntimeError``: an unread
    red record must not let an older pass count (#1644). The ``operation`` record of a tag is
    read only when the tag has no ``post`` record: a ``post`` record exists only after a green
    ``operation``.
    """
    began, read = time.monotonic(), 0
    prefix = _env_prefix(_STAGING_ENV)
    try:
        for tag in list(tags)[:MAX_PROOF_TAGS]:
            for phase in ("post", "operation"):
                record = _named_record(
                    repo, token, opener, f"{prefix}{phase}-tag-{tag}"
                )
                if record:
                    read += 1
                    yield record
                    break
    finally:
        print(
            f"stage_records: the Canary proof scan read {read} records in "
            f"{time.monotonic() - began:.1f} s",
            file=sys.stderr,
        )


@dataclass(frozen=True)
class Reading:
    """What ``read_record`` decided: an exit code, one line for the log, the record if any."""

    exit_code: int
    detail: str
    record: dict | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_PASS


def read_record(
    repo: str,
    token: str,
    *,
    env: str,
    subject: str,
    phase: str = "post",
    event: str = "",
    on_main: bool = True,
    opener: Opener = open_url,
) -> Reading:
    """Judge the newest record of ``env``, ``phase`` and ``subject`` that passes every check.

    ``event`` is the event that the run must have (``push`` for a tag soak). ``on_main``
    requires the commit that the run built to be reachable from ``main``. A record that
    fails a check is skipped, so a newer dispatch run never hides an older push run. The
    record passes when every check in it is ``ok``; its ``verdict`` field is not read. An API
    error or an unreadable artifact gives ``EXIT_UNREADABLE``, never a pass.
    """
    label = f"{env} {subject} {phase}"
    name = f"{PREFIX}{env}-{phase}-{subject.replace(':', '-')}"
    skipped: list[str] = []
    try:
        for artifact in _artifacts(repo, token, opener, name):
            if artifact.get("name") != name:
                continue
            checked = _check_artifact(artifact, repo, token, opener)
            if isinstance(checked, str):
                skipped.append(checked)
                continue
            record, run = checked
            if event and run.get("event") != event:
                skipped.append(f"the run event is {run.get('event')!r}, not {event!r}")
                continue
            if on_main:
                sha = str(run.get("head_sha"))
                status = get_json(
                    f"/repos/{repo}/compare/main...{sha}", token, opener, AGENT
                ).get("status")
                if status not in ON_MAIN:
                    return Reading(
                        EXIT_REFUSED,
                        f"{label}: commit {sha[:12]} is not on main (compare status {status!r})",
                    )
            failed = [
                str(c.get("name"))
                for c in record["checks"]
                if not isinstance(c, dict) or c.get("ok") is not True
            ]
            if failed or not record["checks"]:
                return Reading(
                    EXIT_REFUSED,
                    f"{label}: failed check {', '.join(failed) or '(no check in the record)'}"
                    f" ({record.get('run_url')})",
                    record,
                )
            return Reading(
                EXIT_PASS, f"{label}: pass ({record.get('run_url')})", record
            )
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        return Reading(
            EXIT_UNREADABLE, f"{label}: cannot read ({type(exc).__name__}: {exc})"
        )
    reasons = "; ".join(sorted(set(skipped))) or "no artifact of that name"
    return Reading(EXIT_REFUSED, f"{label}: no record that counts ({reasons})")


def read_preview_ancestor_record(
    infra_repo: str,
    app_repo: str,
    target_sha: str,
    token: str,
    *,
    env: str = "preview.runtime",
    phase: str = "post",
    event: str = "workflow_dispatch",
    on_main: bool = True,
    artifacts_cache: list[dict[str, Any]] | None = None,
    opener: Opener = open_url,
) -> Reading:
    """Verify ``preview.runtime`` on ``target_sha`` or its earliest tested descendant on ``app_repo`` main."""
    label = f"{env} sha:{target_sha} {phase}"
    skipped: list[str] = []
    try:
        compare = get_json(
            f"/repos/{app_repo}/compare/{target_sha}...main", token, opener, AGENT
        )
        status = str(compare.get("status") or "")
        merge_base = str((compare.get("merge_base_commit") or {}).get("sha") or "")
        if status == "identical":
            chain = [target_sha]
        elif status == "ahead" and merge_base == target_sha:
            commits = [
                str(c.get("sha") or "")
                for c in (compare.get("commits") or ())
                if isinstance(c, Mapping) and c.get("sha")
            ]
            chain = list(dict.fromkeys([target_sha, *commits]))
        else:
            return Reading(
                EXIT_REFUSED,
                f"{label}: commit {target_sha[:12]} is not an ancestor of {app_repo} "
                f"main (compare status {status!r})",
            )

        wanted_names = {f"{PREFIX}{env}-{phase}-sha-{s}" for s in chain}
        pool: list[dict[str, Any]]
        if artifacts_cache:
            pool = artifacts_cache
            if (
                not any(a.get("name") in wanted_names for a in pool)
                and len(pool) == 100
            ):
                page2 = get_json(
                    f"/repos/{infra_repo}/actions/artifacts?per_page=100&page=2",
                    token,
                    opener,
                    AGENT,
                )
                seen_ids = {a.get("id") for a in pool if a.get("id") is not None}
                for art in page2.get("artifacts", ()):
                    if isinstance(art, dict) and art.get("id") not in seen_ids:
                        seen_ids.add(art.get("id"))
                        pool.append(art)
        else:
            page1 = get_json(
                f"/repos/{infra_repo}/actions/artifacts?per_page=100",
                token,
                opener,
                AGENT,
            )
            pool = [a for a in page1.get("artifacts", ()) if isinstance(a, dict)]
            if not any(a.get("name") in wanted_names for a in pool) and int(
                page1.get("total_count") or 0
            ) > len(pool):
                page2 = get_json(
                    f"/repos/{infra_repo}/actions/artifacts?per_page=100&page=2",
                    token,
                    opener,
                    AGENT,
                )
                pool.extend(
                    a for a in page2.get("artifacts", ()) if isinstance(a, dict)
                )
            if artifacts_cache is not None:
                artifacts_cache.extend(pool)

        extras: list[dict[str, Any]] = []
        if not any(a.get("name") in wanted_names for a in pool):
            extras = list(
                _artifacts(
                    infra_repo,
                    token,
                    opener,
                    f"{PREFIX}{env}-{phase}-sha-{target_sha}",
                    max_pages=1,
                )
            )

        by_name: dict[str, list[dict[str, Any]]] = {}
        for art in [*pool, *extras]:
            art_name = str(art.get("name") or "")
            if art_name in wanted_names:
                by_name.setdefault(art_name, []).append(art)

        for cand_sha in chain:
            art_name = f"{PREFIX}{env}-{phase}-sha-{cand_sha}"
            matching = sorted(
                by_name.get(art_name, ()),
                key=lambda a: str(a.get("created_at") or ""),
                reverse=True,
            )
            valid: list[dict[str, Any]] = []
            for artifact in matching:
                checked = _check_artifact(artifact, infra_repo, token, opener)
                if isinstance(checked, str):
                    skipped.append(checked)
                    continue
                record, run = checked
                if event and run.get("event") != event:
                    skipped.append(
                        f"the run event is {run.get('event')!r}, not {event!r}"
                    )
                    continue
                if on_main:
                    sha = str(run.get("head_sha"))
                    comp_status = get_json(
                        f"/repos/{infra_repo}/compare/main...{sha}",
                        token,
                        opener,
                        AGENT,
                    ).get("status")
                    if comp_status not in ON_MAIN:
                        return Reading(
                            EXIT_REFUSED,
                            f"{label}: commit {sha[:12]} is not on main (compare status {comp_status!r})",
                        )
                valid.append(record)
            if valid:
                via = (
                    f" via descendant {cand_sha[:12]}" if cand_sha != target_sha else ""
                )
                first = valid[0]
                checks = first.get("checks") or ()
                if checks and all(
                    isinstance(c, dict) and c.get("ok") is True for c in checks
                ):
                    return Reading(
                        EXIT_PASS,
                        f"{label}: pass{via} ({first.get('run_url')})",
                        first,
                    )
                failed = [
                    str(c.get("name"))
                    for c in (first.get("checks") or ())
                    if not isinstance(c, dict) or c.get("ok") is not True
                ]
                return Reading(
                    EXIT_REFUSED,
                    f"{label}: failed check {', '.join(failed) or '(no check in the record)'}"
                    f"{via} ({first.get('run_url')})",
                    first,
                )
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        return Reading(
            EXIT_UNREADABLE, f"{label}: cannot read ({type(exc).__name__}: {exc})"
        )
    reasons = "; ".join(sorted(set(skipped))) or "no artifact of that name"
    return Reading(EXIT_REFUSED, f"{label}: no record that counts ({reasons})")


def _has_line_checks(record: Mapping[str, Any], service: str) -> bool:
    """The record names a check of ``service`` with a Canary line (``<service>:<hook>#<ver>``)."""
    return any(
        name.startswith(f"{service}:") and "#" in name
        for check in record.get("checks", ())
        if isinstance(check, Mapping)
        for name in (str(check.get("name") or ""),)
    )


def staging_gates_verdict(
    records: Sequence[Mapping[str, Any]],
    required: Mapping[str, str],
    *,
    changed_gates: Collection[str] | None = None,
) -> tuple[bool, str]:
    """Every required ``(gate, version_ref)`` has a green ``staging_gate`` or ``hash_skip`` check (#1563, #2193).

    A ``gate`` is a service, whose check is ``<service>:staging_gate``, or a full check name
    (``<service>:staging_gate#<sdk version>`` of a Canary line, #2239). ``records`` are the
    green post records of the staging soaks since the last production marker. The post writer
    starts the ``detail`` of a hook check with ``[<version_ref>]`` or emits
    ``<service>:hash_skip`` when an unchanged unit skipped deploy and gate in Staging.
    When ``gate`` is in ``changed_gates``, a ``hash_skip`` check does not satisfy it: at
    least one passing ``staging_gate`` check with ``[<version_ref>]`` is required.
    """
    changed = set(changed_gates or ())
    missing: list[str] = []
    failed: list[str] = []
    for gate, version in sorted(required.items()):
        name = str(gate).strip()
        name = name if ":" in name else f"{name}:staging_gate"
        svc, ver = name.split(":", 1)[0], str(version).strip()
        label = name.replace(":staging_gate", "", 1)
        found = [
            check
            for record in records
            for check in record.get("checks", ())
            if check.get("name") == name
            and str(check.get("detail", "")).startswith(f"[{ver}]")
        ]
        if not found and "#" in name:
            # A record written before #2239 slice 4 gates only the primary slot, under the
            # unlined name, and the old rule required only that check. A record with a line
            # check of the service never takes this path. #2239 slice 5 deletes it.
            unlined = name.split("#", 1)[0]
            found = [
                check
                for record in records
                if not _has_line_checks(record, svc)
                for check in record.get("checks", ())
                if check.get("name") == unlined
                and str(check.get("detail", "")).startswith(f"[{ver}]")
            ]
        if found:
            if not all(check.get("ok") is True for check in found):
                failed.append(f"{label}@{ver}")
            continue
        if gate in changed or name in changed:
            missing.append(f"{label}@{ver}")
            continue
        skip_found = [
            check
            for record in records
            for check in record.get("checks", ())
            if check.get("name") == f"{svc}:hash_skip"
            and str(check.get("detail") or "").startswith(f"[{ver}]")
        ]
        if not skip_found:
            missing.append(f"{label}@{ver}")
        elif not all(check.get("ok") is True for check in skip_found):
            failed.append(f"{label}@{ver}")
    if missing or failed:
        parts = [
            f"{kind} staging_gate for {', '.join(items)}"
            for kind, items in (("missing", missing), ("failed", failed))
            if items
        ]
        return False, "; ".join(parts)
    return True, "staging_gate passed for " + (
        ", ".join(f"{s}@{v}" for s, v in sorted(required.items())) or "no app release"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser(
        "list", help="print the records that pass the provenance checks"
    )
    cmd.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    cmd.add_argument(
        "--env", default="", help="stage id or its first part, e.g. staging"
    )
    cmd.add_argument("--subject", default="", help="e.g. tag:v1.2.3")
    cmd.add_argument("--phase", choices=PHASES, default="")
    cmd.add_argument("--last", type=int, default=0, help="newest N subjects")
    cmd.add_argument("--since-days", type=float, default=30.0)
    cmd.add_argument(
        "--json", action="store_true", help="accepted; the output is always JSON"
    )
    one = sub.add_parser(
        "read", help="judge the newest record of one env, phase and subject"
    )
    one.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    one.add_argument("--env", required=True, help="full stage id")
    one.add_argument("--subject", required=True, help="e.g. tag:v1.2.3")
    one.add_argument("--phase", choices=PHASES, default="post")
    one.add_argument("--event", default="", help="the run event that counts, e.g. push")
    one.add_argument(
        "--any-commit",
        action="store_true",
        help="do not require the commit to be on main",
    )
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", "")
    if not (args.repo and token):
        print("stage_records: --repo and GITHUB_TOKEN are required", file=sys.stderr)
        return 2
    if args.command == "read":
        reading = read_record(
            args.repo,
            token,
            env=args.env,
            subject=args.subject,
            phase=args.phase,
            event=args.event,
            on_main=not args.any_commit,
        )
        print(reading.detail)
        return reading.exit_code
    since = (
        datetime.now(timezone.utc) - timedelta(days=args.since_days)
        if args.since_days > 0
        else None
    )
    records = list_records(
        args.repo,
        token,
        env=args.env,
        subject=args.subject,
        phase=args.phase,
        last=args.last,
        since=since,
    )
    print(json.dumps(records, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
