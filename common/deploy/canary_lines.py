"""The Canary of each supported infra2-sdk line, and the proof rule of an SDK pin (#2239).

``canary_lines()`` is the one reader of the Canary lines. The proof rule, the post hooks,
``canary_verify``, the public edge and ingress checks and the production promotion check
read it (#2239 slice 4). Each line is an App-path Canary row in ``harness/apps.yaml``
with a pinned release tag in ``harness/repos.yaml``.

Proof rule (``sdk_pin_verdicts``): the Staging records of Canary line ``X.Y`` are read newest
first. The newest proof of the line decides: a record with each check of the line green and a
``staging_gate`` at version ``P``. A pin passes when it is ``<= P`` and no newer record has a
red check of the line at a version ``<= P``. A red check at version ``V`` refuses each pin
``>= V`` at once. An all-green record with no ``staging_gate`` decides nothing. The scan of a
line ends at its newest proof. A red check of one line does not touch the proof of another
line.

A record holds a ``staging_gate`` of a line only when its tag deploys the Canary and the
deploy is not hash-skipped. The smoke prover writes ``smoke`` of each line on a tag that
deploys a service with no hooks: a red one is a red check of the line, and a green one is
no proof. The scan reads a window of release tags (``canary_proof_records``), so a line
has no proof when no tag of that window deployed its Canary (#2265).
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.core.constants import APP_HEALTHY_STATUS

REPO_ROOT = Path(__file__).resolve().parents[2]

# Lower bound: the oldest SDK an app runs in staging or production (4.9.0).
# Upper bound: the next major after 4.x.
APP_SDK_RANGE: tuple[str, str] = ("4.9.0", "5.0.0")
_VERSION = re.compile(r"\d+\.\d+\.\d+\Z")


def canary_health_problem(body: object) -> str:
    """Why a Canary's ``/api/health`` body is not healthy, or ``""`` when it is.

    The body ``status`` is the verdict (infra2-sdk#413). A todo from before the SDK
    health route (the 4.16 line) also reports ``ok`` and ``canary.ok``: when
    the body has them they must be true. A body with neither is the SDK health body,
    whose ``checks`` must name at least one check and each must be ok. The 4.16 line
    left the App table, but ``check_prod_canary_health`` reads the lines of the release
    that production serves: drop the legacy branch only after that release has no
    4.16 line.
    """
    if not isinstance(body, dict):
        return "body is not a JSON object"
    legacy = "ok" in body or "canary" in body
    if "ok" in body and body.get("ok") is not True:
        return f"ok={body.get('ok')!r}"
    if "canary" in body:
        canary = body.get("canary")
        if not isinstance(canary, dict) or canary.get("ok") is not True:
            return f"canary={canary!r}"
    if body.get("status") != APP_HEALTHY_STATUS:
        return f"status={body.get('status')!r}"
    if not legacy:
        checks = body.get("checks")
        if not isinstance(checks, dict) or not checks:
            return "no checks"
        bad = sorted(
            str(name)
            for name, check in checks.items()
            if not (isinstance(check, dict) and check.get("ok") is True)
        )
        if bad:
            return f"checks not ok: {', '.join(bad)}"
    return ""


def version_key(version: str) -> tuple[int, int, int]:
    """``X.Y.Z`` as three ints. Raise on any other text."""
    if not _VERSION.fullmatch(version):
        raise ValueError(f"infra2-sdk version {version!r} is not X.Y.Z")
    major, minor, patch = (int(part) for part in version.split("."))
    return major, minor, patch


def line_of(version: str) -> str:
    """The SDK line ``X.Y`` of release ``X.Y.Z``."""
    major, minor, _ = version_key(version)
    return f"{major}.{minor}"


def major_of(version: str) -> str:
    """The major SDK line ``X`` of release ``X.Y.Z``."""
    major, _, _ = version_key(version)
    return str(major)


def _is_major_line(line: str) -> bool:
    return "." not in line and line.isdigit()


def _line_matches(version: str, line: str) -> bool:
    """True when ``version`` belongs to Canary line ``line`` (``X`` or ``X.Y``)."""
    return (
        major_of(version) == line if _is_major_line(line) else line_of(version) == line
    )


def canary_line_for_version(
    version: str, lines: Iterable[CanaryLine]
) -> CanaryLine | None:
    """Return the Canary line governing ``version``: exact ``X.Y`` first, else major ``X``."""
    by_line = {item.line: item for item in lines}
    minor = line_of(version)
    if minor in by_line:
        return by_line[minor]
    major = major_of(version)
    if major in by_line:
        return by_line[major]
    return None


def in_app_sdk_range(version: str) -> bool:
    """True when ``version`` is inside ``APP_SDK_RANGE``."""
    low, high = APP_SDK_RANGE
    try:
        value = version_key(version)
    except ValueError:
        return False
    return version_key(low) <= value < version_key(high)


#: Hook checks that belong to a Canary line. A proof needs ``staging_gate``.
LINE_CHECKS = frozenset({"smoke", "staging_gate", "prod_gate", "canary_verify"})
_LINE_CHECK = re.compile(
    r"(?P<service>[a-z0-9_/-]+):(?P<check>[a-z_]+)#(?P<version>\d+\.\d+\.\d+)\Z"
)


@dataclass(frozen=True)
class CanaryLine:
    """The Canary App of one SDK line: what it deploys, where it answers, how its checks are named."""

    line: str
    version: str
    service: str
    instance: str
    container_prefix: str
    signal: str
    telemetry_service: str
    domain: str
    public_host_label: str = ""

    def host(self, environment: str) -> str:
        """The public SSO host of the line in ``staging`` or ``production``."""
        label = self.public_host_label or self.instance.replace("_", "-")
        return f"{label}{_env_suffix(environment)}.{self.domain}"

    def container(self, environment: str) -> str:
        return f"{self.container_prefix}{_env_suffix(environment)}"

    def check(self, hook: str) -> str:
        """The stage record check name of ``hook`` for this line."""
        if hook not in LINE_CHECKS:
            raise ValueError(f"{hook!r} is not a Canary line check")
        return f"{self.service}:{hook}#{self.version}"


def _env_suffix(environment: str) -> str:
    if environment in ("production", "prod"):
        return ""
    if environment == "staging":
        return "-staging"
    raise ValueError(f"unknown Canary environment: {environment!r}")


def line_for_app(
    row: Any,
    tag: str,
    *,
    platform_domain: str = "zitian.party",
) -> CanaryLine:
    """Build a CanaryLine for an App-path Canary row in ``harness/apps.yaml``."""
    from common.deploy.instance_names import instance_names

    version = tag.strip().removeprefix("v")
    expected_line = str(row.release_line or "").strip().removeprefix("v")
    if not expected_line or not _line_matches(version, expected_line):
        raise ValueError(
            f"Canary App {row.id!r} pins version {version!r} outside release_line {row.release_line!r}"
        )
    names = instance_names(row, "production", platform_domain=platform_domain)
    return CanaryLine(
        line=expected_line,
        version=version,
        service=names.service_key("app"),
        instance=row.id,
        container_prefix=f"{row.id}-app",
        signal=names.probe("app", "http"),
        telemetry_service=names.telemetry_name("app"),
        domain=row.domain or platform_domain,
        public_host_label=row.label,
    )


def _git_show_optional(repo_root: Path, ref: str, rel_path: str) -> str | None:
    shown = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref}:{rel_path}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if shown.returncode != 0:
        return None
    return shown.stdout


def _app_canary_lines(repo_root: Path, *, ref: str = "") -> list[CanaryLine]:
    import yaml

    from common.core.constants import parse_repos_yaml_release_tags
    from common.deploy.instance_names import _row
    from common.deploy.yaml_text import safe_load_text

    apps_rel = "harness/apps.yaml"
    repos_rel = "harness/repos.yaml"
    if ref:
        apps_text = _git_show_optional(repo_root, ref, apps_rel)
        repos_text = _git_show_optional(repo_root, ref, repos_rel)
        if apps_text is None or repos_text is None:
            return []
    else:
        apps_file = repo_root / apps_rel
        repos_file = repo_root / repos_rel
        if not apps_file.is_file() or not repos_file.is_file():
            return []
        apps_text = apps_file.read_text(encoding="utf-8")
        repos_text = repos_file.read_text(encoding="utf-8")

    try:
        apps_doc = safe_load_text(yaml, apps_text) or {}
        repos_doc = safe_load_text(yaml, repos_text) or {}
    except yaml.YAMLError as err:
        raise ValueError(f"invalid Canary manifest YAML: {err}") from err
    raw_rows = apps_doc.get("apps") or ()
    tags = parse_repos_yaml_release_tags(repos_doc)
    out: list[CanaryLine] = []
    for raw in raw_rows:
        row = _row(raw)
        if row.release_line is None:
            continue
        service_key = f"{row.id}/app"
        tag = tags.get(service_key, "")
        if not tag:
            raise ValueError(
                f"Canary App {service_key!r} has release_line {row.release_line!r} "
                f"but no release_tag in {repos_rel}"
            )
        out.append(line_for_app(row, tag))
    return out


MAX_CANARY_LINES = 3


def canary_lines(
    repo_root: Path = REPO_ROOT, *, ref: str = ""
) -> tuple[CanaryLine, ...]:
    """The Canary of each supported line, newest line first.

    Reads App-path Canary rows from ``harness/apps.yaml`` and ``harness/repos.yaml``.
    With ``ref``, reads that git ref of ``repo_root``. Enforces at most
    ``MAX_CANARY_LINES`` active lines and one Canary per line.
    """
    lines = _app_canary_lines(repo_root, ref=ref)
    if not lines:
        where = f"{ref}:harness/apps.yaml" if ref else str(repo_root)
        raise ValueError(f"cannot read {where}")
    if len({item.line for item in lines}) != len(lines):
        raise ValueError("Canary configuration holds two Canaries of one SDK line")
    if len(lines) > MAX_CANARY_LINES:
        raise ValueError(
            f"Canary configuration holds {len(lines)} lines, exceeding "
            f"MAX_CANARY_LINES={MAX_CANARY_LINES}"
        )
    return tuple(
        sorted(lines, key=lambda item: version_key(item.version), reverse=True)
    )


def record_line_checks(record: Mapping) -> dict[str, list[tuple[str, str, bool]]]:
    """``line -> [(check, version, ok)]`` for each Canary line check of one stage record."""
    found: dict[str, list[tuple[str, str, bool]]] = {}
    for chk in record.get("checks") or ():
        if not isinstance(chk, Mapping):
            continue
        name = str(chk.get("name") or "")
        ok = chk.get("ok") is True
        if match := _LINE_CHECK.fullmatch(name):
            if match["check"] in LINE_CHECKS:
                version = match["version"]
                found.setdefault(line_of(version), []).append(
                    (match["check"], version, ok)
                )
    return found


def _line_decision(
    line: str, checks: list[tuple[str, str, bool]], subject: str
) -> tuple[bool, str, str] | None:
    """``(ok, reason, version)`` when this record decides pins of ``line``, else ``None``.

    A red check gives ``ok`` false; ``version`` is the oldest red version. Each check green
    with a ``staging_gate`` gives ``ok`` true; ``version`` is the proved version. Each check
    green with no ``staging_gate`` (an ``operation`` record) does not decide.
    """
    red = sorted(
        ((check, ver) for check, ver, ok in checks if not ok),
        key=lambda item: (version_key(item[1]), item[0]),
    )
    if red:
        names = ", ".join(sorted(f"{check}#{ver}" for check, ver in red))
        return (
            False,
            f"a Staging record of Canary line {line} ({subject}) has red checks {names}",
            red[0][1],
        )
    gated = [ver for check, ver, _ in checks if check == "staging_gate"]
    if not gated:
        return None
    proved = max(gated, key=version_key)
    return True, f"Canary line {line} proved {proved} in {subject}", proved


def _wanted_lines(
    versions: Iterable[str], lines: Iterable[CanaryLine]
) -> tuple[dict[str, CanaryLine], dict[str, str]]:
    """Map each requested SDK version to its governing Canary line id (or ``""`` if out of range)."""
    by_line = {item.line: item for item in lines}
    wanted: dict[str, str] = {}
    for version in dict.fromkeys(versions):
        minor = line_of(version)
        if minor in by_line:
            wanted[version] = minor
        elif (major := major_of(version)) in by_line:
            wanted[version] = major if in_app_sdk_range(version) else ""
        else:
            wanted[version] = minor
    return by_line, wanted


def _record_checks_for_lines(
    record: Mapping, by_line: Mapping[str, CanaryLine]
) -> dict[str, list[tuple[str, str, bool]]]:
    """Group a stage record's Canary line checks by the governing ``CanaryLine.line``."""
    found: dict[str, list[tuple[str, str, bool]]] = {}
    for chk in record.get("checks") or ():
        if not isinstance(chk, Mapping):
            continue
        name = str(chk.get("name") or "")
        ok = chk.get("ok") is True
        if match := _LINE_CHECK.fullmatch(name):
            if match["check"] in LINE_CHECKS:
                version = match["version"]
                minor = line_of(version)
                if minor in by_line:
                    target_line = minor
                elif (major := major_of(version)) in by_line and by_line[
                    major
                ].service == match["service"]:
                    target_line = major
                else:
                    target_line = minor
                found.setdefault(target_line, []).append((match["check"], version, ok))
    return found


def sdk_pin_verdicts(
    versions: Iterable[str],
    records: Iterable[Mapping],
    lines: Iterable[CanaryLine],
) -> dict[str, tuple[bool, str]]:
    """``version -> (ok, reason)`` for each pinned SDK version (the proof rule).

    A version needs a supported Canary line (``lines``). ``records`` are Staging records,
    newest first; they are read once and only until each wanted version is decided.

    - A red check at version ``V`` refuses each open pin ``>= V``. This refusal does not wait
      for the proof of the line: each proof gives such a pin the same verdict.
    - The newest proof of the line, of version ``P``, decides each open pin of the line. When
      a newer record has a red check at a version ``<= P``, each open pin is refused: the
      proof is not true now. If not, each pin ``<= P`` passes and each pin ``> P`` is refused.

    Thus a red Canary release does not stop an App that pins an older patch that the newest
    proof covers (#2239), no pin passes on a proof that a newer record made red, and the scan
    of a line ends at its newest proof.
    """
    by_line, wanted = _wanted_lines(versions, lines)
    supported = set(by_line)
    open_pins = {v for v, line in wanted.items() if line in supported}
    verdicts: dict[str, tuple[bool, str]] = {}
    #: line -> (the oldest red version of the records read, the reason of that record).
    red_seen: dict[str, tuple[str, str]] = {}
    for record in records if open_pins else ():
        subject = str(record.get("subject") or "?")
        for line, checks in _record_checks_for_lines(record, by_line).items():
            pins = sorted(v for v in open_pins if wanted[v] == line)
            decision = _line_decision(line, checks, subject) if pins else None
            if not decision:
                continue
            ok, reason, version = decision
            if not ok:
                decided = [p for p in pins if version_key(p) >= version_key(version)]
                verdicts.update(dict.fromkeys(decided, (False, reason)))
                if line not in red_seen or version_key(version) < version_key(
                    red_seen[line][0]
                ):
                    red_seen[line] = (version, reason)
            else:
                decided = pins
                red_version, red_reason = red_seen.get(line, ("", ""))
                for pin in pins:
                    if red_version and version_key(red_version) <= version_key(version):
                        verdicts[pin] = (
                            False,
                            f"{red_reason}; that record is newer than the proof of "
                            f"{version} in {subject}",
                        )
                    elif version_key(version) < version_key(pin):
                        verdicts[pin] = (False, f"{reason}, older than {pin}")
                    else:
                        verdicts[pin] = (True, reason)
            open_pins.difference_update(decided)
        if not open_pins:
            break
    for version, line in wanted.items():
        if not line:
            low, high = APP_SDK_RANGE
            verdicts[version] = (
                False,
                f"SDK version {version} is outside APP_SDK_RANGE [{low}, {high})",
            )
        elif line not in supported:
            verdicts[version] = (
                False,
                f"no Canary serves SDK line {line} (lines: {', '.join(sorted(supported))})",
            )
        elif version in open_pins and line in red_seen:
            verdicts[version] = (
                False,
                f"{red_seen[line][1]}, and no older Staging record that was read proves "
                f"Canary line {line}",
            )
        elif version in open_pins:
            verdicts[version] = (
                False,
                f"no Staging record holds a staging_gate of Canary line {line}",
            )
    return {version: verdicts[version] for version in wanted}


class NoReleaseTagError(RuntimeError):
    """The checkout holds no infra2 release tag, so the proof scan can read no record."""


def _read_sdk_pin_analysis(
    versions: Iterable[str],
    evaluator: Callable[
        [Iterable[str], Iterable[Mapping], Iterable[CanaryLine]],
        dict[str, tuple[bool, str]],
    ],
    *,
    caller: str,
    repo: str = "",
    token: str = "",
    opener: Callable | None = None,
    lines: Iterable[CanaryLine] | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, tuple[bool, str]]:
    """Run ``evaluator`` over Staging records of GitHub repository ``repo``."""
    from common.deploy.stage_record_reader import canary_proof_records, open_url

    resolved_repo = repo or os.environ.get("GITHUB_REPOSITORY", "")
    resolved_token = (
        token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", "")
    )
    if not (resolved_repo and resolved_token):
        raise ValueError(f"{caller} requires repo and token")

    def records() -> Iterable[Mapping]:
        # Read only when a pin needs the scan. A checkout with no release tag (a shallow
        # clone) cannot read a proof: that is not a missing proof (#2276).
        tags = release_tags_newest_first(repo_root)
        if not tags:
            raise NoReleaseTagError(
                "this checkout holds no infra2 release tag, so the proof scan can read no "
                "Staging record; fetch the tags (actions/checkout fetch-depth: 0)"
            )
        yield from canary_proof_records(
            resolved_repo, resolved_token, tags, opener or open_url
        )

    return evaluator(
        versions,
        records(),
        canary_lines(repo_root) if lines is None else lines,
    )


def read_sdk_pin_verdicts(
    versions: Iterable[str],
    *,
    repo: str = "",
    token: str = "",
    opener: Callable | None = None,
    lines: Iterable[CanaryLine] | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, tuple[bool, str]]:
    """``sdk_pin_verdicts`` over the Staging records of the GitHub repository ``repo``."""
    return _read_sdk_pin_analysis(
        versions,
        sdk_pin_verdicts,
        caller="read_sdk_pin_verdicts",
        repo=repo,
        token=token,
        opener=opener,
        lines=lines,
        repo_root=repo_root,
    )


def sdk_pin_prior_proofs(
    versions: Iterable[str],
    records: Iterable[Mapping],
    lines: Iterable[CanaryLine],
) -> dict[str, tuple[bool, str]]:
    """Return whether each SDK version previously passed ``staging_gate`` on its line.

    Unlike ``sdk_pin_verdicts``, newer red checks do not mask an older green proof: this
    answers whether a pin was previously proved before a red Canary check revoked it.
    """
    by_line, wanted = _wanted_lines(versions, lines)
    supported = set(by_line)
    open_pins = {v for v, line in wanted.items() if line in supported}
    verdicts: dict[str, tuple[bool, str]] = {}
    best_proof: dict[str, tuple[str, str]] = {}
    for record in records if open_pins else ():
        subject = str(record.get("subject") or "?")
        for line, checks in _record_checks_for_lines(record, by_line).items():
            pins = [v for v in open_pins if wanted[v] == line]
            if not pins:
                continue
            gated_ok = [
                ver for check, ver, ok in checks if check == "staging_gate" and ok
            ]
            if not gated_ok:
                continue
            proved = max(gated_ok, key=version_key)
            if line not in best_proof or version_key(proved) > version_key(
                best_proof[line][0]
            ):
                best_proof[line] = (
                    proved,
                    f"Canary line {line} previously proved {proved} in {subject}",
                )
            for pin in list(pins):
                if version_key(proved) >= version_key(pin):
                    verdicts[pin] = (True, best_proof[line][1])
                    open_pins.discard(pin)
        if not open_pins:
            break
    for version, line in wanted.items():
        if not line:
            low, high = APP_SDK_RANGE
            verdicts[version] = (
                False,
                f"SDK version {version} is outside APP_SDK_RANGE [{low}, {high})",
            )
        elif line not in supported:
            verdicts[version] = (
                False,
                f"no Canary serves SDK line {line} (lines: {', '.join(sorted(supported))})",
            )
        elif version in open_pins:
            if line in best_proof:
                verdicts[version] = (
                    False,
                    f"{best_proof[line][1]}, older than {version}",
                )
            else:
                verdicts[version] = (
                    False,
                    f"no Staging record holds a passing staging_gate of Canary line {line}",
                )
    return {version: verdicts[version] for version in wanted}


def read_sdk_pin_prior_proofs(
    versions: Iterable[str],
    *,
    repo: str = "",
    token: str = "",
    opener: Callable | None = None,
    lines: Iterable[CanaryLine] | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, tuple[bool, str]]:
    """``sdk_pin_prior_proofs`` over the Staging records of GitHub repository ``repo``."""
    return _read_sdk_pin_analysis(
        versions,
        sdk_pin_prior_proofs,
        caller="read_sdk_pin_prior_proofs",
        repo=repo,
        token=token,
        opener=opener,
        lines=lines,
        repo_root=repo_root,
    )


def release_tags_newest_first(repo_root: Path = REPO_ROOT) -> list[str]:
    """The infra2 release tags merged into HEAD of ``repo_root``, newest first."""
    from common.deploy.release_markers import RELEASE_TAG_RE, _merged_release_tags

    return [
        tag
        for tag in _merged_release_tags("v*.*.*", repo_root=repo_root)
        if RELEASE_TAG_RE.fullmatch(tag)
    ]
