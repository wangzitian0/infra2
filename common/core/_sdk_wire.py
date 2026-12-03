"""Strict primitives shared by versioned wire contracts (absorbed from infra2-sdk)."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

APP_HOOK_KEY_PREFIX = "app-hook:"
_SUBJECT_KINDS = ("sha", "tag", "pr", "service")
_UNIT_KINDS = ("app", "sdk", "infra", "harness")
_STAGE_RECORD_META_KEYS = {"schema", "verdict"}
_DEPLOY_OUTCOMES = ("deployed", "skipped", "failed")


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload into canonical UTF-8 JSON bytes."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def canonical_sha256(payload: Any) -> str:
    """Return lowercase hex SHA-256 of canonical UTF-8 JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def require_contract_version(value: Any, expected: int, *, description: str) -> int:
    if type(value) is not int:
        raise ValueError("contract_version must be an integer")
    if value != expected:
        raise ValueError(f"unsupported {description} {value}")
    return value


def parse_contract_version(
    raw: Mapping[str, Any], expected: int, *, description: str
) -> int:
    return require_contract_version(
        raw.get("contract_version", 0), expected, description=description
    )


def parse_string(
    raw: Mapping[str, Any], key: str, *, required: bool = True, default: str = ""
) -> str:
    value = raw.get(key)
    if value is None:
        if required:
            raise ValueError(f"{key} is required")
        return default
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{key} is required")
    return value


def reject_unknown(data: Mapping[str, Any], allowed: Iterable[str], label: str) -> None:
    if unknown := sorted(set(data) - set(allowed)):
        raise ValueError(f"unknown {label} field(s): {unknown}")


def parse_iso_utc(value: object, *, allow_naive: bool = False) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected non-empty ISO 8601 string")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        if not allow_naive:
            raise ValueError("timestamp must have a time zone")
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def redact_text(text: str, env: Mapping[str, str], env_re: re.Pattern[str]) -> str:
    vals = {
        v.strip()
        for k, v in env.items()
        if env_re.search(k) and isinstance(v, str) and len(v.strip()) >= 4
    }
    for val in sorted(vals, key=len, reverse=True):
        text = text.replace(val, "***")
    return text


#: The failed task names of one alert line take at most this many characters, so the
#: error line stays in the 200-character line (#2180).
_FAILED_TASK_NAMES_BUDGET = 90


def failed_hook_detail(item: Mapping[str, Any]) -> str:
    """The failed tasks of one hook result and one error line (#2180).

    A task is a failed, not skipped check whose name is not the slot. Its form is
    ``failed=[a, b, +2 more]; <error line>``; the error line is the first failed check
    detail. A check with the slot name is a step before each task (``env`` or
    ``bootstrap``): then the hook summary names the step, and the check detail follows it.
    The runner redacts the summary and each check detail; it does not redact
    ``stderr_tail``, so this text never reads it.
    """
    slot = str(item.get("slot") or "")
    raw = str(item.get("summary") or "").strip() or "hook failed"
    summary = raw.splitlines()[0]
    failed = [
        c
        for c in (item.get("checks") or ())
        if isinstance(c, Mapping)
        and c.get("name")
        and not c.get("skipped")
        and not c.get("ok")
    ]
    tasks = [str(c["name"]) for c in failed if str(c["name"]) != slot]
    details = (str(c.get("detail") or "").strip() for c in failed)
    error = next((d.splitlines()[0] for d in details if d), "")
    if not tasks:
        return summary if not error or error in summary else f"{summary}; {error}"
    shown: list[str] = []
    for i, name in enumerate(tasks):
        rest = len(tasks) - i - 1
        more = f", +{rest} more" if rest else ""
        if shown and len(", ".join([*shown, name]) + more) > _FAILED_TASK_NAMES_BUDGET:
            shown.append(f"+{len(tasks) - i} more")
            break
        shown.append(name)
    return f"failed=[{', '.join(shown)}]; {error or summary}"


def failed_hook_line(
    item: Mapping[str, Any], *, default_slot: str = "?", default_vref: str = "?"
) -> str:
    """One alert line of a failed hook result, at most 200 characters (#2180)."""
    svc = str(item.get("service") or "?")
    slot = str(item.get("slot") or default_slot)
    vref = str(item.get("version_ref") or default_vref)
    return f"- {svc} [{slot} @ {vref}]: {failed_hook_detail(item)}"[:200]


def _yaml() -> Any:
    import yaml

    return yaml


def parse_env_manifest_dict(
    raw: Any, *, binding: Mapping[str, Mapping[str, Any]] | None = None
) -> Any:
    """Parse an environment manifest dict into the infra2 model.

    Contract version 2 (SDK 4.14 line) holds the supply facts itself. Contract version 3
    (SDK 4.15 line) holds the application facts only: ``binding`` gives the supply facts
    of the stack (``env.binding.json``), and a version 3 manifest without it is an error.
    """
    from common.security.manifest_model import (
        APPLICATION_CONTRACT_VERSION,
        EnvironmentManifest,
        bind_application_manifest,
    )

    if not isinstance(raw, Mapping):
        raise ValueError("environment manifest must be a JSON object")
    if "contract_version" not in raw:
        raise ValueError("environment manifest requires 'contract_version'")
    if raw["contract_version"] == APPLICATION_CONTRACT_VERSION and (
        type(raw["contract_version"]) is int
    ):
        if binding is None:
            raise ValueError(
                "a version 3 environment manifest needs the infra2 binding of its stack"
            )
        return bind_application_manifest(raw, binding)
    parse_contract_version(raw, 2, description="environment manifest version")
    return EnvironmentManifest.from_dict(dict(raw))


@dataclass(frozen=True)
class CheckVerdict:
    name: str
    ok: bool
    detail: str = ""
    severity: str = ""
    failure_domain: str = ""
    seconds: float = field(default=0.0, kw_only=True)
    skipped: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.skipped) is not bool:
            raise ValueError("skipped must be a bool")
        if self.skipped and self.ok:
            raise ValueError("a skipped check cannot have ok=True")

    @property
    def status(self) -> str:
        return "skipped" if self.skipped else ("pass" if self.ok else "fail")


def _kinded(items: Any, kinds: tuple[str, ...], name: str) -> tuple[str, ...]:
    for item in items:
        kind, _, ident = item.partition(":") if isinstance(item, str) else ("", "", "")
        if kind not in kinds or not ident:
            raise ValueError(f"{name} {item!r} must be <kind>:<id>, kind in {kinds}")
    return tuple(items)


@dataclass(frozen=True, kw_only=True)
class StageRecord:
    env: str
    phase: str
    subject: str
    ref: str
    event: str
    run_url: str
    started_at: str
    finished_at: str
    checks: tuple[CheckVerdict, ...]
    units: tuple[str, ...] = ()
    uncovered: tuple[str, ...] = ()
    deploy_outcomes: Mapping[str, str] = field(default_factory=dict)
    alert_text: str = ""

    def __post_init__(self) -> None:
        from common.core.ci_contract import load_delivery_stages

        if self.env not in load_delivery_stages():
            raise ValueError(f"unknown env {self.env!r}")
        _kinded([self.subject], _SUBJECT_KINDS, "subject")
        if self.phase not in ("pre", "operation", "post"):
            raise ValueError(f"unknown phase {self.phase!r}")
        if self.event not in ("push", "tag", "dispatch", "schedule", "pull_request"):
            raise ValueError(f"unknown event {self.event!r}")
        if not (self.ref and self.run_url and self.checks):
            raise ValueError("ref, run_url and checks must not be empty")
        if parse_iso_utc(self.finished_at) < parse_iso_utc(self.started_at):
            raise ValueError("finished_at is before started_at")
        if not all(
            isinstance(c.name, str)
            and c.name
            and type(c.ok) is bool
            and type(c.skipped) is bool
            and not (c.skipped and c.ok)
            and type(c.seconds) in (int, float)
            and c.seconds >= 0
            for c in self.checks
        ):
            raise ValueError("a check needs a name, a bool ok and seconds >= 0")
        if len({c.name for c in self.checks}) != len(self.checks):
            raise ValueError("check ids must be unique")
        if not isinstance(self.deploy_outcomes, Mapping):
            raise ValueError("deploy_outcomes must be a mapping")
        normalized_outcomes: dict[str, str] = {}
        for svc, outcome in sorted(self.deploy_outcomes.items()):
            if (
                not isinstance(svc, str)
                or not svc.strip()
                or outcome not in _DEPLOY_OUTCOMES
            ):
                raise ValueError(
                    f"deploy_outcomes[{svc!r}]={outcome!r} must map non-empty service -> {_DEPLOY_OUTCOMES}"
                )
            normalized_outcomes[svc.strip()] = outcome
        if not isinstance(self.alert_text, str):
            raise ValueError("alert_text must be a string")
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "units", _kinded(self.units, _UNIT_KINDS, "units"))
        object.__setattr__(
            self, "uncovered", _kinded(self.uncovered, _UNIT_KINDS, "uncovered")
        )
        object.__setattr__(self, "deploy_outcomes", normalized_outcomes)

    @property
    def verdict(self) -> str:
        active = [c for c in self.checks if not c.skipped]
        return "pass" if active and all(c.ok is True for c in active) else "fail"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"schema": 1, "verdict": self.verdict, **asdict(self)}
        if not self.deploy_outcomes:
            data.pop("deploy_outcomes", None)
        if not self.alert_text:
            data.pop("alert_text", None)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageRecord:
        if not isinstance(data, Mapping):
            raise ValueError("stage record must be a JSON object")
        reject_unknown(
            data,
            {f.name for f in fields(cls)} | _STAGE_RECORD_META_KEYS,
            "stage record",
        )
        if data.get("schema", 1) != 1:
            raise ValueError("unsupported stage record schema")
        raw = data.get("checks")
        if not isinstance(raw, (list, tuple)) or not all(
            isinstance(c, Mapping) for c in raw
        ):
            raise ValueError("checks must be a list of objects")
        body = {k: v for k, v in data.items() if k not in _STAGE_RECORD_META_KEYS}
        try:
            rec = cls(**{**body, "checks": tuple(CheckVerdict(**c) for c in raw)})
        except TypeError as err:
            raise ValueError(str(err)) from err
        if data.get("verdict", rec.verdict) != rec.verdict:
            raise ValueError(f"verdict does not match checks: {rec.verdict}")
        return rec


def record_verdicts(
    path: str | Path,
    *,
    source: str,
    checks: Iterable[CheckVerdict],
    complete: bool = True,
) -> None:
    line = json.dumps(
        {"source": source, "checks": [asdict(c) for c in checks], "complete": complete},
        sort_keys=True,
    )
    target = Path(path)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def field_store_key(field: Any) -> str:
    """Return the Vault key name for an ``EnvironmentField``."""
    return field.store_key or field.env


def field_rendered(field: Any) -> bool:
    """Return True when an ``EnvironmentField`` is rendered into the Vault template."""
    return field.store_backed or bool(field.provided_by) or bool(field.composed_from)


def _locked_sdk_package(text: str, *, label: str = "uv.lock") -> dict[str, Any]:
    packages = [
        pkg
        for pkg in tomllib.loads(text).get("package", [])
        if isinstance(pkg, Mapping) and pkg.get("name") == "infra2-sdk"
    ]
    if len(packages) != 1:
        raise ValueError(
            f"{label}: expected one infra2-sdk package, found {len(packages)}"
        )
    return dict(packages[0])


def sdk_version_from_lock_text(text: str, *, label: str = "uv.lock") -> str:
    """Extract the pinned ``infra2-sdk`` version string from ``uv.lock`` content."""
    ver = str(_locked_sdk_package(text, label=label).get("version") or "").strip()
    if not ver:
        raise ValueError(f"{label}: infra2-sdk has no version")
    return ver


def sdk_requirement_from_lock_text(text: str, *, label: str = "uv.lock") -> str:
    """Extract ``infra2-sdk @ <url>#sha256=<digest>`` from ``uv.lock`` content."""
    pkg = _locked_sdk_package(text, label=label)
    url = str((pkg.get("source") or {}).get("url") or "")
    wheels = pkg.get("wheels") or []
    wheel_hash = str(wheels[0].get("hash") or "") if len(wheels) == 1 else ""
    if not url or not wheel_hash.startswith("sha256:"):
        raise ValueError(f"{label}: infra2-sdk wheel entry in uv.lock is malformed")
    return f"infra2-sdk @ {url}#{wheel_hash.replace(':', '=', 1)}"


def read_locked_sdk_version(lock: Path) -> str:
    """Read the pinned ``infra2-sdk`` version from a ``uv.lock`` file path."""
    return sdk_version_from_lock_text(lock.read_text(encoding="utf-8"), label=str(lock))


__all__ = [
    "APP_HOOK_KEY_PREFIX",
    "CheckVerdict",
    "StageRecord",
    "_yaml",
    "canonical_json_bytes",
    "canonical_sha256",
    "failed_hook_detail",
    "failed_hook_line",
    "field_rendered",
    "field_store_key",
    "parse_contract_version",
    "parse_env_manifest_dict",
    "parse_iso_utc",
    "parse_string",
    "read_locked_sdk_version",
    "record_verdicts",
    "redact_text",
    "reject_unknown",
    "require_contract_version",
    "sdk_requirement_from_lock_text",
    "sdk_version_from_lock_text",
]
