"""The Canary of each supported infra2-sdk line, and the proof rule of an SDK pin (#2239).

``canary_lines()`` is the one reader of the Canary lines. The proof rule, the post hooks,
``canary_verify``, the public edge and ingress checks and the production promotion check
read it (#2239 slice 4). Today each line is one slot of ``platform/todo``
(``platform/30.todo/slots.yaml``).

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

# Lower bound: the oldest SDK an app runs in staging or production (4.9.0).
# Upper bound: the next major after 4.x.
APP_SDK_RANGE: tuple[str, str] = ("4.9.0", "5.0.0")
_VERSION = re.compile(r"\d+\.\d+\.\d+\Z")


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


def in_app_sdk_range(version: str) -> bool:
    """True when ``version`` is inside ``APP_SDK_RANGE``."""
    low, high = APP_SDK_RANGE
    try:
        value = version_key(version)
    except ValueError:
        return False
    return version_key(low) <= value < version_key(high)


from common.deploy import canary_pin  # noqa: E402
from common.deploy.canary_pin import (  # noqa: E402
    CANARY_SLOTS_REL,
    REPO_ROOT,
    CanaryPinError,
    CanarySlot,
    slots_from_yaml_text,
)

#: The service key of the slots of today. #2239 slice 5 gives line 4.15 its own App row.
CANARY_SLOT_SERVICE = "platform/todo"
#: Hook checks that belong to a Canary line. A proof needs ``staging_gate``.
LINE_CHECKS = frozenset({"smoke", "staging_gate", "prod_gate", "canary_verify"})
_LINE_CHECK = re.compile(
    r"(?P<service>[a-z0-9_/-]+):(?P<check>[a-z_]+)#(?P<version>\d+\.\d+\.\d+)\Z"
)
#: Records written before #2239 slice 4 name no line in a check. Their ``sdk:`` unit names
#: the one line that their Canary checks proved. #2239 slice 5 deletes this reading.
_UNLINED_CANARY_CHECKS = {
    "canary_verify": "canary_verify",
    f"{CANARY_SLOT_SERVICE}:staging_gate": "staging_gate",
    f"{CANARY_SLOT_SERVICE}:canary_verify": "canary_verify",
}


@dataclass(frozen=True)
class CanaryLine:
    """The Canary of one SDK line: what it deploys, where it answers, how its checks are named."""

    line: str
    version: str
    service: str
    instance: str
    container_prefix: str
    signal: str
    alias: str = ""
    telemetry_service: str = ""
    is_app_path: bool = False
    domain: str = ""
    public_host_label: str = ""

    @property
    def effective_telemetry_service(self) -> str:
        """Return telemetry service.name for ClickHouse queries."""
        return self.telemetry_service or f"platform-todo-{self.instance}"

    def host(self, environment: str) -> str:
        """The public host of the line in ``staging`` or ``production``."""
        if self.is_app_path:
            label = self.public_host_label or self.instance.replace("_", "-")
            dom = self.domain or "zitian.party"
            return f"{label}{_env_suffix(environment)}.{dom}"
        return f"todo-{self.instance}{_env_suffix(environment)}.zitian.party"

    def sso_host(self, environment: str) -> str:
        """The host where the routes of the line need a login, or ``""``.

        Measured 2026-12-07: the slot hosts answer 404 to a request with no login; only the
        alias ``todo`` (or an App-path Canary on its own host) serves SSO routes (#2239).
        """
        if self.is_app_path:
            return self.host(environment)
        if not self.alias:
            return ""
        return f"{self.alias}{_env_suffix(environment)}.zitian.party"

    def public_host(self, environment: str) -> str:
        """The host that people and the public probes use: the SSO host, else the line host."""
        return self.sso_host(environment) or self.host(environment)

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


def line_for_slot(slot: CanarySlot) -> CanaryLine:
    """The Canary line that one slot of ``platform/todo`` serves."""
    return CanaryLine(
        line=line_of(slot.version),
        version=slot.version,
        service=CANARY_SLOT_SERVICE,
        instance=slot.slot,
        container_prefix=slot.container_prefix,
        # TodoDeployer names the probe of the primary slot without the slot (#2239 slice 5
        # deletes the primary slot).
        signal="todo-canary-status"
        if slot.primary
        else f"todo-{slot.slot}-canary-status",
        alias="todo" if slot.primary else "",
    )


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
    if line_of(version) != expected_line:
        raise ValueError(
            f"Canary App {row.id!r} pins version {version!r} outside release_line {row.release_line!r}"
        )
    names = instance_names(row, "production", platform_domain=platform_domain)
    return CanaryLine(
        line=line_of(version),
        version=version,
        service=names.service_key("app"),
        instance=row.id,
        container_prefix=f"{row.id}-app",
        signal=names.probe("app", "http"),
        alias="",
        telemetry_service=names.telemetry_name("app"),
        is_app_path=True,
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

    apps_doc = safe_load_text(yaml, apps_text) or {}
    raw_rows = apps_doc.get("apps") or ()
    repos_doc = safe_load_text(yaml, repos_text) or {}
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


def canary_lines(
    repo_root: Path = REPO_ROOT, *, ref: str = ""
) -> tuple[CanaryLine, ...]:
    """The Canary of each supported line, newest line first.

    Combines App-path Canary rows from ``harness/apps.yaml`` and remaining slot rows
    from ``platform/30.todo/slots.yaml``. With ``ref``, reads that git ref of ``repo_root``.
    """
    lines = _app_canary_lines(repo_root, ref=ref)
    if ref:
        slots_text = _git_show_optional(repo_root, ref, CANARY_SLOTS_REL)
        slots = slots_from_yaml_text(slots_text) if slots_text is not None else ()
    else:
        slots_path = repo_root / CANARY_SLOTS_REL
        slots = canary_pin.load_canary_slots(repo_root) if slots_path.is_file() else ()
    lines.extend(line_for_slot(slot) for slot in slots)
    if not lines:
        where = f"{ref}:{CANARY_SLOTS_REL}" if ref else str(repo_root)
        raise CanaryPinError(f"cannot read {where}")
    if len({item.line for item in lines}) != len(lines):
        raise ValueError("Canary configuration holds two Canaries of one SDK line")
    return tuple(
        sorted(lines, key=lambda item: version_key(item.version), reverse=True)
    )


def record_line_checks(record: Mapping) -> dict[str, list[tuple[str, str, bool]]]:
    """``line -> [(check, version, ok)]`` for each Canary line check of one stage record."""
    found: dict[str, list[tuple[str, str, bool]]] = {}
    unlined: list[tuple[str, bool]] = []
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
        elif name in _UNLINED_CANARY_CHECKS:
            unlined.append((_UNLINED_CANARY_CHECKS[name], ok))
    if unlined and not found:
        for unit in record.get("units") or ():
            version = (
                str(unit).removeprefix("sdk:") if str(unit).startswith("sdk:") else ""
            )
            if _VERSION.fullmatch(version):
                found.setdefault(line_of(version), []).extend(
                    (check, version, ok) for check, ok in unlined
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
    supported = {item.line for item in lines}
    wanted = {v: line_of(v) for v in dict.fromkeys(versions)}
    open_pins = {v for v, line in wanted.items() if line in supported}
    verdicts: dict[str, tuple[bool, str]] = {}
    #: line -> (the oldest red version of the records read, the reason of that record).
    red_seen: dict[str, tuple[str, str]] = {}
    for record in records if open_pins else ():
        subject = str(record.get("subject") or "?")
        for line, checks in record_line_checks(record).items():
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
        if line not in supported:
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
    supported = {item.line for item in lines}
    wanted = {v: line_of(v) for v in dict.fromkeys(versions)}
    open_pins = {v for v, line in wanted.items() if line in supported}
    verdicts: dict[str, tuple[bool, str]] = {}
    best_proof: dict[str, tuple[str, str]] = {}
    for record in records if open_pins else ():
        subject = str(record.get("subject") or "?")
        for line, checks in record_line_checks(record).items():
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
        if line not in supported:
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
