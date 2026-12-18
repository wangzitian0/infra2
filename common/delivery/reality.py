"""Print what each environment serves for each App, next to its newest deploy in the ledger.

The probe reports and gates nothing (#2518 slice 1.3, check D of #2517). For each
environment and each App of ``harness/apps.yaml`` it reads the health route that
``harness/repos.yaml`` names, and prints one row:

- ``status``, ``version`` and ``image_digest`` of the body;
- the release and the image digests of the newest deploy of the App in that environment,
  from the operation records of the delivery ledger (``digest:<unit>:<image>`` checks);
- ``version`` and ``digest``: ``ok`` when the body matches that deploy, ``DIFF`` when not,
  ``-`` when one side is missing;
- ``critical red``: each red entry of ``checks``, and each red entry of a list of the body
  that marks itself ``"kind": "critical"``.

Below the rows it lists each deploy record of the window whose image digest is empty: a
unit that a record names as deployed with no digest check, or a digest check that is not
green (no value, red, or not evaluated). A record of a run whose commit does not contain
``DIGEST_RECORDS_COMMIT`` is counted apart: that code wrote no digest check.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import subprocess
import sys
import urllib.error
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from common.core.harness.manifest import load_manifest
from common.core.harness.status import HEALTH_TIMEOUT_SECONDS, fetch_json
from common.delivery.board import STALE_HOURS
from common.delivery.ledger import (
    _QUIET,
    WINDOW_DAYS,
    _git,
    newest_attempts,
    read_window,
)
from common.deploy.instance_names import load_app_rows

ROOT = Path(__file__).resolve().parents[2]
#: The environment of a health route, and the ``env`` of its records in the ledger.
ENVIRONMENTS = {
    "staging": "staging.release_validation",
    "production": "prod.release_integrity",
}
_DIGEST = re.compile(r"^digest:(?P<unit>[a-z0-9_]+/[a-z0-9_]+):(?P<image>.+)$")
#: The merge of #2508, the first commit whose train writes a ``digest:`` check for each
#: deployed image. A run of a commit without it wrote none: its empty digest is history.
DIGEST_RECORDS_COMMIT = "da321a0feef1505a219b7c5f51913f503e20c847"
#: When ``DIGEST_RECORDS_COMMIT`` reached ``main`` (its commit time).
DIGEST_RECORDS_MERGED_AT = "2026-12-17T03:46:52Z"
BEFORE_DIGEST_RECORDS = "before digest records (#2508)"
_SHA = re.compile(r"^[0-9a-f]{40}$")
#: ``reconcile_iac_inputs`` starts the detail of an App check with the release of the App.
_RELEASE = re.compile(r"^\[(?P<release>[^\]\s]+)\]")
Fetcher = Callable[[str, float], Any]


@dataclass(frozen=True)
class Deploy:
    """The newest deploy of one unit in one environment, from the ledger."""

    run_id: int
    attempt: int
    at: str
    release: str
    #: Image to digest; an empty digest is ``""``.
    digests: dict[str, str]


@dataclass(frozen=True)
class Row:
    environment: str
    app: str
    url: str
    status: str
    version: str
    digest: str
    deploy: Deploy | None
    version_match: bool | None
    digest_match: bool | None
    critical: tuple[str, ...]


@dataclass(frozen=True)
class EmptyDigest:
    environment: str
    unit: str
    run_id: int
    attempt: int
    at: str
    image: str
    #: Why there is no digest: no check, an empty value, a red check, or not evaluated.
    detail: str
    #: True for a record of a run whose commit wrote no digest check (not a defect).
    before_digest_records: bool


def health_urls(
    manifest: Mapping[str, Any], apps: Iterable[str]
) -> dict[str, dict[str, str]]:
    """App id to environment to health URL.

    ``repos.yaml`` names the route of an App row in ``app_releases.<id>/app.health`` of the
    repository that holds it, or in ``health`` of the repository of the row.
    """
    by_unit: dict[str, Mapping[str, Any]] = {}
    by_repository: dict[str, Mapping[str, Any]] = {}
    for entry in manifest.get("repositories") or ():
        if not isinstance(entry, Mapping):
            continue
        if isinstance(entry.get("health"), Mapping):
            by_repository[str(entry.get("id"))] = entry["health"]
        for unit, spec in (entry.get("app_releases") or {}).items():
            if isinstance(spec, Mapping) and isinstance(spec.get("health"), Mapping):
                by_unit[str(unit)] = spec["health"]
    urls: dict[str, dict[str, str]] = {}
    for app, repository in apps:
        health = by_unit.get(f"{app}/app") or by_repository.get(repository) or {}
        urls[app] = {env: str(health[env]) for env in ENVIRONMENTS if env in health}
    return urls


def _records(entry: Mapping[str, Any], env: str) -> list[Mapping[str, Any]]:
    return [
        item["record"]
        for item in entry.get("records") or ()
        if item["record"].get("env") == env
    ]


def _deployed_units(record: Mapping[str, Any]) -> set[str]:
    return {
        str(unit)
        for unit, outcome in (record.get("deploy_outcomes") or {}).items()
        if outcome == "deployed"
    }


def _digest_checks(record: Mapping[str, Any]) -> dict[str, dict[str, tuple[str, str]]]:
    """Unit to image to (digest, why there is none). Only a green check gives a digest."""
    found: dict[str, dict[str, tuple[str, str]]] = {}
    for check in record.get("checks") or ():
        if match := _DIGEST.match(str(check.get("name") or "")):
            detail = str(check.get("detail") or "").strip()
            if check.get("skipped"):
                value = ("", detail or "not evaluated")
            elif check.get("ok") is not True:
                value = ("", f"red: {detail or 'no value'}")
            else:
                value = (detail, "" if detail else "empty digest")
            found.setdefault(match["unit"], {})[match["image"]] = value
    return found


def created_after_digest_records(entry: Mapping[str, Any]) -> bool:
    """Whether the run of ``entry`` was created after ``DIGEST_RECORDS_COMMIT`` merged.

    A run created before cannot contain it. A run created after can still run an older
    commit (a release tag cut before the merge); its empty digest then shows as a defect.
    """
    created = str(entry.get("run_created_at") or entry["finished_at"])
    return _when(created) >= _when(DIGEST_RECORDS_MERGED_AT)


def digest_code_test(
    root: Path,
) -> tuple[Callable[[Mapping[str, Any]], bool], set[int]]:
    """Whether the run of a ledger entry ran a commit that contains ``DIGEST_RECORDS_COMMIT``.

    It asks git about the ``head_sha`` of the entry. When this checkout lacks that commit
    or the merge commit, it falls back to ``created_after_digest_records``; the second
    value collects the runs that it judged that way.
    """
    by_time: set[int] = set()
    # In a shallow clone `--is-ancestor` answers 1 ("not an ancestor") past the graft, which
    # would list a defect as history: there every run is judged by its creation time.
    try:
        shallow = _git(root, "rev-parse", "--is-shallow-repository").strip() != "false"
    except (OSError, subprocess.SubprocessError):
        shallow = True

    @functools.cache
    def contains(sha: str) -> bool | None:
        if shallow:
            return None
        try:
            _git(
                root, "merge-base", "--is-ancestor", DIGEST_RECORDS_COMMIT, sha,
                env={**_QUIET, "GIT_NO_LAZY_FETCH": "1"},
            )  # fmt: skip
        except subprocess.CalledProcessError as exc:
            # 1 is "not an ancestor"; anything else is a commit that this clone lacks.
            return False if exc.returncode == 1 else None
        except (OSError, subprocess.SubprocessError):
            return None
        return True

    def test(entry: Mapping[str, Any]) -> bool:
        sha = str(entry.get("head_sha") or "")
        known = contains(sha) if _SHA.match(sha) else None
        if known is None:
            by_time.add(int(entry["run_id"]))
            return created_after_digest_records(entry)
        return known

    return test, by_time


def _release(records: Sequence[Mapping[str, Any]], unit: str) -> str:
    for record in records:
        for check in record.get("checks") or ():
            if str(check.get("name") or "").startswith(f"{unit}:") and (
                match := _RELEASE.match(str(check.get("detail") or ""))
            ):
                return match["release"]
    return ""


def newest_deploys(
    entries: Iterable[Mapping[str, Any]],
    units: Collection[str],
    *,
    has_digest_code: Callable[[Mapping[str, Any]], bool] = created_after_digest_records,
) -> tuple[dict[tuple[str, str], Deploy], list[EmptyDigest]]:
    """(environment, unit) to the newest deploy of each of ``units``, and each deploy of
    them with an empty digest.

    A record with no digest check at all is ``before_digest_records`` when
    ``has_digest_code`` says that its run lacks ``DIGEST_RECORDS_COMMIT``. A record with a
    digest check was written by that code, so each empty digest in it is a defect.
    """
    newest: dict[tuple[str, str], Deploy] = {}
    empty: list[EmptyDigest] = []
    ordered = sorted(
        newest_attempts(list(entries)), key=lambda e: str(e["finished_at"])
    )
    for entry in ordered:
        for environment, env in ENVIRONMENTS.items():
            records = _records(entry, env)
            for record in records:
                if record.get("phase") != "operation":
                    continue
                digests = _digest_checks(record)
                deployed = (_deployed_units(record) | set(digests)) & set(units)
                before = bool(deployed) and not digests and not has_digest_code(entry)
                for unit in sorted(deployed):
                    images = digests.get(unit, {})
                    at = str(record.get("finished_at") or entry["finished_at"])
                    base = (
                        environment,
                        unit,
                        int(entry["run_id"]),
                        int(entry["run_attempt"]),
                        at,
                    )
                    if not images:
                        empty.append(
                            EmptyDigest(
                                *base,
                                image="-",
                                detail="no digest check",
                                before_digest_records=before,
                            )
                        )
                    empty += [
                        EmptyDigest(
                            *base, image=image, detail=why, before_digest_records=False
                        )
                        for image, (digest, why) in images.items()
                        if not digest
                    ]
                    newest[environment, unit] = Deploy(
                        run_id=int(entry["run_id"]),
                        attempt=int(entry["run_attempt"]),
                        at=at,
                        release=_release(records, unit),
                        digests={image: d for image, (d, _) in images.items()},
                    )
    return newest, empty


def critical_reds(body: Mapping[str, Any]) -> tuple[str, ...]:
    """Each red entry of ``checks``, and each red entry of a list that marks itself critical."""
    reds: list[str] = []
    checks = body.get("checks")
    if isinstance(checks, Mapping):
        reds += [
            f"checks.{name}"
            for name, value in checks.items()
            if isinstance(value, Mapping) and value.get("ok") is False
        ]
    for field, value in body.items():
        if not isinstance(value, list):
            continue
        for item in value:
            if (
                isinstance(item, Mapping)
                and item.get("kind") == "critical"
                and item.get("ok") is False
            ):
                reds.append(f"{field}.{item.get('check') or item.get('name') or '?'}")
    return tuple(reds)


def read_health(url: str, fetcher: Fetcher) -> tuple[Mapping[str, Any] | None, str]:
    """The JSON body of a health route, also of a non-2xx answer, or ``None`` and why not."""
    try:
        body = fetcher(url, HEALTH_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"null")
        except (ValueError, OSError):
            return None, f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return None, f"unreachable ({type(exc).__name__})"
    if not isinstance(body, Mapping):
        return None, "no JSON object"
    return body, ""


def _text(body: Mapping[str, Any] | None, field: str) -> str:
    value = body.get(field) if body is not None else None
    return value.strip() if isinstance(value, str) else ""


def probe(
    apps: Sequence[tuple[str, str]],
    urls: Mapping[str, Mapping[str, str]],
    deploys: Mapping[tuple[str, str], Deploy],
    fetcher: Fetcher,
) -> list[Row]:
    """One row for each environment and App that has a health route."""
    targets = [
        (environment, app, urls[app][environment])
        for environment in ENVIRONMENTS
        for app, _ in apps
        if environment in urls.get(app, {})
    ]
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        bodies = list(pool.map(lambda t: read_health(t[2], fetcher), targets))
    rows = []
    for (environment, app, url), (body, problem) in zip(targets, bodies):
        deploy = deploys.get((environment, f"{app}/app"))
        version, digest = _text(body, "version"), _text(body, "image_digest")
        rows.append(
            Row(
                environment=environment,
                app=app,
                url=url,
                status=_text(body, "status") or problem or "?",
                version=version,
                digest=digest,
                deploy=deploy,
                version_match=(
                    version == deploy.release
                    if deploy and deploy.release and version
                    else None
                ),
                digest_match=(
                    digest in deploy.digests.values()
                    if deploy and digest and any(deploy.digests.values())
                    else None
                ),
                critical=critical_reds(body) if body is not None else (),
            )
        )
    return rows


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _mark(match: bool | None) -> str:
    return "-" if match is None else ("ok" if match else "DIFF")


def render(
    rows: Sequence[Row], empty: Sequence[EmptyDigest], now: datetime
) -> list[str]:
    table = [
        ("environment", "app", "status", "served", "ledger", "version", "digest",
         "critical red", "newest deploy")
    ]  # fmt: skip
    for row in rows:
        deploy = row.deploy
        if deploy is None:
            ledger, newest = "-", "none in the window"
        else:
            digests = ",".join(d[-12:] for d in deploy.digests.values() if d) or "-"
            ledger = f"{deploy.release or '-'} {digests}"
            hours = (now - _when(deploy.at)).total_seconds() / 3600
            newest = f"run {deploy.run_id}/{deploy.attempt}, {hours:.0f} h ago"
        table.append(
            (
                row.environment,
                row.app,
                row.status,
                f"{row.version or '-'} {row.digest[-12:] or '-'}",
                ledger,
                _mark(row.version_match),
                _mark(row.digest_match),
                ", ".join(row.critical) or "-",
                newest,
            )
        )
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()
        for line in table
    ]
    if any(False in (row.version_match, row.digest_match) for row in rows):
        lines.append(
            "DIFF: the body differs from the newest deploy in the ledger; a deploy after "
            "the newest ledger entry (see the header) also shows as DIFF"
        )
    lines.append("")
    defects = [e for e in empty if not e.before_digest_records]
    runs: dict[tuple[str, int, int, str], list[str]] = {}
    for e in defects:
        image = "" if e.image == "-" else f" ({e.image})"
        runs.setdefault((e.environment, e.run_id, e.attempt, e.at), []).append(
            f"{e.unit}{image}: {e.detail}"
        )
    lines.append(
        f"deploy records with an empty digest: {len(defects)} units in {len(runs)} runs"
    )
    lines += [
        f"  {environment} run {run_id}/{attempt} {at}: {', '.join(units)}"
        for (environment, run_id, attempt, at), units in runs.items()
    ]
    if history := [e for e in empty if e.before_digest_records]:
        lines.append(
            f"{BEFORE_DIGEST_RECORDS}: {len(history)} units in "
            f"{len({(e.environment, e.run_id, e.attempt) for e in history})} runs "
            f"whose commit lacks {DIGEST_RECORDS_COMMIT[:8]}, not defects (--json lists them)"
        )
    return lines


def main(argv: list[str] | None = None, *, fetcher: Fetcher = fetch_json) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.harness reality",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="read the local copy of the ledger branch",
    )
    parser.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    now = datetime.now(timezone.utc)
    apps = [
        (row.id, row.repository) for row in load_app_rows(root / "harness/apps.yaml")
    ]
    urls = health_urls(load_manifest(root / "harness/repos.yaml"), apps)
    window = read_window(
        root,
        now - timedelta(days=args.window_days),
        fetch=not args.offline,
        lazy=not args.offline,
    )
    has_digest_code, by_time = digest_code_test(root)
    deploys, empty = newest_deploys(
        window.entries,
        [f"{app}/app" for app, _ in apps],
        has_digest_code=has_digest_code,
    )
    rows = probe(apps, urls, deploys, fetcher)
    notes = [
        *window.notes,
        *(
            f"{app}: no health route in harness/repos.yaml"
            for app, _ in apps
            if not urls.get(app)
        ),
        *(
            [
                f"{len(by_time)} runs with no digest check were judged by run_created_at "
                f"against {DIGEST_RECORDS_MERGED_AT}: this checkout lacks their commit"
            ]
            if by_time
            else []
        ),
    ]
    if args.json_output:
        print(
            json.dumps(
                {
                    "at": now.isoformat(),
                    "ledger": window.tip,
                    "rows": [asdict(row) for row in rows],
                    "empty_digests": [
                        asdict(e) for e in empty if not e.before_digest_records
                    ],
                    "empty_digests_before_digest_records": [
                        asdict(e) for e in empty if e.before_digest_records
                    ],
                    "notes": notes,
                },
                indent=2,
            )
        )
        return 0
    newest = max((str(e["finished_at"]) for e in window.entries), default="")
    age = (now - _when(newest)).total_seconds() / 3600 if newest else None
    print(
        f"reality probe at {now:%Y-%m-%dT%H:%M:%SZ}; it gates nothing. Ledger "
        f"{window.tip[:7] or '-'}, window {args.window_days} days, newest entry "
        + (
            f"{newest} ({age:.1f} h old)"
            + (" STALE: a deploy after it shows as DIFF" if age > STALE_HOURS else "")
            if age is not None
            else "none"
        )
    )
    print("\n".join([*render(rows, empty, now), *(f"note: {note}" for note in notes)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
