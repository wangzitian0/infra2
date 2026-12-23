"""Strict primitives shared by versioned wire contracts (absorbed from infra2-sdk)."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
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
    The runner redacts each check detail; it does not redact ``stderr_tail``, so this
    text never reads it.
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
        from infra2_sdk.delivery import STAGE_METADATA
        from common.core.ci_contract import load_delivery_stages

        valid_envs = set(load_delivery_stages()) | set(
            STAGE_METADATA.get("operational_flows") or {}
        )
        if self.env not in valid_envs:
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


def sdk_lock_info_from_text(
    text: str, *, label: str = "uv.lock"
) -> tuple[str, str, str]:
    """Return ``(version, wheel_url, sha256)`` for ``infra2-sdk`` in ``uv.lock`` text."""
    pkg = _locked_sdk_package(text, label=label)
    ver = str(pkg.get("version") or "").strip()
    if not ver:
        raise ValueError(f"{label}: infra2-sdk has no version")
    url = str((pkg.get("source") or {}).get("url") or "")
    wheels = pkg.get("wheels") or []
    if not url or len(wheels) != 1 or wheels[0].get("url") != url:
        raise ValueError(f"{label}: infra2-sdk is not locked to one direct wheel URL")
    algorithm, _, digest = str(wheels[0].get("hash") or "").partition(":")
    if algorithm != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"{label}: the infra2-sdk wheel has no sha256 hash")
    return ver, url, digest


def sdk_requirement_from_lock_text(text: str, *, label: str = "uv.lock") -> str:
    """Extract ``infra2-sdk @ <url>#sha256=<digest>`` from ``uv.lock`` content."""
    _, url, digest = sdk_lock_info_from_text(text, label=label)
    return f"infra2-sdk @ {url}#sha256={digest}"


_WARNING_MARKERS = (
    "DeprecationWarning:",
    "PytestDeprecationWarning:",
    "PendingDeprecationWarning:",
    "UserWarning:",
    "FutureWarning:",
    "warnings.warn(",
)
# `FAIL ` starts a failed item of a smoke walk or a failed file of jest; `FAILED ` a test of pytest.
_DIAG_PREFIXES = (
    "FAILED ",
    "FAIL ",
    "ERROR ",
    "E   ",
    "AssertionError",
    "RuntimeError",
)
_ERR_RE = re.compile(r"^(?:E {3,}\S|[✗×] |(?:error|fatal)(?:\[\w+\])?:\s*\S)")
_EXC_RE = re.compile(r"^[\w.]*(?:Error|Exception)(?:\s*\[[^\]]*\])?:\s*\S")
_LOC_RE = re.compile(
    r"^(?!https?://)(?:(?:(?:file://|node:)\S+|\S*/\S*|\S+\.[A-Za-z]\w*):\d+(?::\d+)?|\S+\.[A-Za-z]\w*:\d+: in \S+)$"
)
_NOISE_RE = re.compile(
    r"^(?:[=\-_*#~^+|. ]{3,}|\^+|at (?:async )?(?:[\w.$<>\[\] ]+ )?\(?(?:\S+:\d+(?::\d+)?|<anonymous>|native)\)?)$"
)


def _strip_stream(v: str | bytes | None) -> str:
    return (
        ""
        if v is None
        else (v.decode("utf-8", "replace") if isinstance(v, bytes) else v).strip()
    )


def _first_diagnostic_line(
    stderr: str | bytes | None, stdout: str | bytes | None, fallback: str
) -> str:
    """Return the highest-signal diagnostic line across stderr and stdout."""
    ranked: list[list[str]] = [[], [], [], []]
    all_lines: list[str] = []
    for stream in (stderr, stdout):
        in_warning = skip_src = False
        for raw in _strip_stream(stream).splitlines():
            if not (line := raw.strip()):
                continue
            all_lines.append(line)
            rank = (
                0
                if _ERR_RE.match(line)
                else (
                    1
                    if _EXC_RE.match(line)
                    else (2 if line.startswith(_DIAG_PREFIXES) else 3)
                )
            )
            if skip_src:
                skip_src = False
                if rank == 3:
                    continue
            if any(m in line for m in _WARNING_MARKERS):
                in_warning = "warnings.warn(" not in line
                continue
            if in_warning and rank == 3 and not line.startswith("Traceback"):
                continue
            in_warning = False
            if _LOC_RE.match(line):
                skip_src = True
            elif not _NOISE_RE.match(line):
                ranked[rank].append(line)
    return next(
        (lines[0] for lines in ranked if lines), all_lines[0] if all_lines else fallback
    )


def read_locked_sdk_version(lock: Path) -> str:
    """Read the pinned ``infra2-sdk`` version from a ``uv.lock`` file path."""
    return sdk_version_from_lock_text(lock.read_text(encoding="utf-8"), label=str(lock))


FORBIDDEN_HOOK_ENV_NAMES: frozenset[str] = frozenset(
    "AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY DATABASE_URL GITHUB_TOKEN GH_TOKEN "
    "LLM_API_KEY OP_SERVICE_ACCOUNT_TOKEN REDIS_URL S3_ACCESS_KEY S3_SECRET_KEY".split()
)
FORBIDDEN_HOOK_ENV_PREFIXES: tuple[str, ...] = tuple(
    "AWS_ CLOUDFLARE_ DOKPLOY_ INFRA2_SECRET_ OP_ PRIVATE_ SECRET_ SSH_ VAULT_".split()
)
_HOOK_PASSTHROUGH_KEYS = frozenset(
    "PATH HOME LANG LC_ALL TERM TMPDIR USER VIRTUAL_ENV UV_CACHE_DIR "
    "PLAYWRIGHT_BROWSERS_PATH".split()
)
_SECRET_ENV_NAME = re.compile(
    r"(?:^|_)(?:SECRET|TOKEN|PASSWORD|PASSWD|KEY|AUTH|CREDENTIAL|WEBHOOK|DSN|EMAIL)(?:_URL)?$"
    r"|^(?:DATABASE|REDIS)_URL$",
    re.I,
)
_HOOK_FAILED_STEPS = frozenset({"", "env", "bootstrap", "run", "timeout"})
_HOOK_STDERR_TAIL_LIMIT = 2000
HOOK_VENV_STAMP = ".infra2-sdk-stamp"


@dataclass(frozen=True)
class HookRunResult:
    """Result payload emitted by a stage hook cell run."""

    service: str
    slot: str
    environment: str
    app_url: str
    version_ref: str
    status: str
    exit_code: int
    duration_seconds: float
    failed_step: str = ""
    summary: str = ""
    stderr_tail: str = ""
    checks: tuple[CheckVerdict, ...] = field(default=(), kw_only=True)
    bootstrap_seconds: float = field(default=0.0, kw_only=True)
    cell: str = field(default="", kw_only=True)
    policy_version: int = field(default=2, kw_only=True)

    def __post_init__(self) -> None:
        if self.status not in ("pass", "fail"):
            raise ValueError(f"status must be 'pass' or 'fail', got {self.status!r}")
        if self.failed_step not in _HOOK_FAILED_STEPS:
            raise ValueError(
                f"failed_step must be one of {sorted(_HOOK_FAILED_STEPS)}, got {self.failed_step!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "duration_seconds": round(self.duration_seconds, 3),
            "bootstrap_seconds": round(self.bootstrap_seconds, 3),
        }


def build_hook_env(
    *,
    required_env: tuple[str, ...] = (),
    optional_env: tuple[str, ...] = (),
    slot: str,
    app_url: str,
    environment: str,
    version_ref: str,
    artifacts_dir: str,
    ambient_env: Mapping[str, str],
    extra_env: Mapping[str, str] = MappingProxyType({}),
    service_id: str = "",
    commit_sha: str = "",
) -> dict[str, str]:
    """Assemble isolated environment dict for one hook check."""
    clean = {
        k: ambient_env[k]
        for k in ambient_env
        if k in _HOOK_PASSTHROUGH_KEYS and ambient_env[k]
    }
    clean["PYTHONPATH"] = "."
    if missing := [k for k in required_env if not ambient_env.get(k, "").strip()]:
        raise ValueError(f"missing required hook env: {', '.join(missing)}")
    for k in required_env:
        clean[k] = ambient_env[k]
    for k in optional_env:
        if (v := ambient_env.get(k, "")).strip():
            clean[k] = v
    for k, v in (
        *((("APP_URL", app_url),) if app_url else ()),
        *((("INFRA_SERVICE_ID", service_id),) if service_id else ()),
        ("ENVIRONMENT", environment),
        ("APP_VERSION_REF", version_ref),
        ("APP_COMMIT_SHA", commit_sha or version_ref),
        ("HOOK_SLOT", slot),
        ("HOOK_ARTIFACTS_DIR", artifacts_dir),
    ):
        clean[k] = v
    return {**clean, **extra_env}


def _format_tail(
    stdout: str | bytes | None, stderr: str | bytes | None, fallback: str
) -> str:
    out, err = _strip_stream(stdout), _strip_stream(stderr)
    if out and err:
        lim = (_HOOK_STDERR_TAIL_LIMIT - 34) // 2
        return f"--- stdout ---\n{out[-lim:]}\n--- stderr ---\n{err[-lim:]}"
    return (err or out)[-_HOOK_STDERR_TAIL_LIMIT:] if (err or out) else fallback


def _prepare_hook_venv(
    venv_dir: Path, clean_env: dict[str, str], sdk_requirement: str
) -> tuple[list[list[str]], str, dict[str, str]]:
    base_py = (
        shutil.which("python3", path=clean_env.get("PATH"))
        or sys.executable
        or "python3"
    )
    venv_stamp, stamp_file = (
        f"{sdk_requirement}\n{base_py}\n",
        venv_dir / HOOK_VENV_STAMP,
    )
    steps: list[list[str]] = []
    if not (
        (venv_dir / "bin" / "python").is_file()
        and stamp_file.is_file()
        and stamp_file.read_text(encoding="utf-8") == venv_stamp
    ):
        shutil.rmtree(venv_dir, ignore_errors=True)
        pth = (
            f"base_py={shlex.quote(base_py)}; "
            'parent_site=$("$base_py" -c "import sys, sysconfig; '
            "print(sysconfig.get_path('purelib') if sys.prefix != sys.base_prefix else '')\" "
            "2>/dev/null || true); "
            'if [ -n "$parent_site" ]; then "$1" -c "import pathlib, sys, sysconfig; '
            "pathlib.Path(sysconfig.get_path('purelib')).joinpath('_runner_venv.pth')"
            '.write_text(sys.argv[1] + chr(10), encoding=\'utf-8\')" "$parent_site"; fi'
        )
        steps = [
            [
                "uv",
                "venv",
                "--quiet",
                "--system-site-packages",
                "--python",
                base_py,
                str(venv_dir),
            ],
            [
                "sh",
                "-c",
                'for i in 1 2 3; do uv pip install --quiet --python "$1" "$0" && break; '
                '[ "$i" = 3 ] && exit 1; sleep 3; done; ' + pth,
                sdk_requirement,
                str(venv_dir / "bin" / "python"),
            ],
        ]
    return (
        steps,
        venv_stamp,
        {
            **clean_env,
            "PATH": f"{venv_dir / 'bin'}{os.pathsep}{clean_env.get('PATH', '')}",
            "VIRTUAL_ENV": str(venv_dir),
        },
    )


def _run_hook_step(
    argv: Sequence[str],
    sname: str,
    check_id: str,
    timeout: float,
    stall_timeout_seconds: float,
    clean_env: Mapping[str, str],
    cwd: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    hook_process_fn: Callable[..., tuple[int, str, str, str]],
    slot: str,
    done: list[CheckVerdict],
    checks_file: Path,
    lbl: str,
) -> tuple[bool, int, str, str, float, str]:
    t0, tkind = time.monotonic(), ""
    try:
        if runner is subprocess.run:
            code, out, err, tkind = hook_process_fn(
                list(argv),
                timeout_seconds=timeout,
                env=clean_env,
                cwd=cwd or Path(),
                stall_seconds=stall_timeout_seconds,
            )
        else:
            proc = runner(
                list(argv),
                env=clean_env,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            code, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        code, out, err, tkind = 124, exc.stdout, exc.stderr, "overall"
    except BaseException as exc:
        done.append(
            CheckVerdict(
                check_id or slot,
                False,
                redact_text(str(exc), clean_env, _SECRET_ENV_NAME),
                seconds=time.monotonic() - t0,
            )
        )
        checks_file.parent.mkdir(parents=True, exist_ok=True)
        record_verdicts(checks_file, source=slot, checks=done)
        raise
    dur = time.monotonic() - t0
    if tkind:
        msg = (
            f"{sname} stalled with no output for {stall_timeout_seconds:g}s"
            if tkind == "stall"
            else f"{sname} timed out {lbl}"
        )
        done.append(CheckVerdict(check_id or slot, False, msg, seconds=dur))
        return False, 124, "timeout", _format_tail(out, err, msg), dur, msg
    if code != 0:
        msg = f"{sname} exited with code {code}"
        diag = redact_text(
            _first_diagnostic_line(err, out, msg), clean_env, _SECRET_ENV_NAME
        )
        done.append(CheckVerdict(check_id or slot, False, diag, seconds=dur))
        return False, code, sname, _format_tail(out, err, msg), dur, msg
    return True, 0, "", "", dur, ""


def _finish_hook_run(
    res: HookRunResult,
    checks_file: Path,
    result_path: Path | None,
) -> HookRunResult:
    checks_file.parent.mkdir(parents=True, exist_ok=True)
    record_verdicts(checks_file, source=res.slot, checks=res.checks)
    if result_path is not None:
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(res.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return res


#: The ``severity`` of the verdict of a report-only check. It does not fail the cell, so
#: its ``ok`` is True; ``detail`` says what it found.
REPORT_ONLY_SEVERITY = "report_only"


def _report_only_verdict(check_id: str, finding: str, seconds: float) -> CheckVerdict:
    text = f"report only, failed (does not block): {finding}"
    print(f"::warning::{check_id}: {text}", file=sys.stderr, flush=True)
    return CheckVerdict(
        check_id, True, text[:300], REPORT_ONLY_SEVERITY, seconds=seconds
    )


def _execute_cell_steps(
    *,
    service: str,
    slot: str,
    cid: str,
    environment: str,
    url: str,
    version_ref: str,
    active: Sequence[Any],
    clean_env: dict[str, str],
    cwd: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    hook_process_fn: Callable[..., tuple[int, str, str, str]],
    sdk_requirement: str,
    hook_venv_dir: str,
    checks_file: Path,
    result_path: Path | None,
    bootstrap_cap: int,
    budget: int,
    stop_on_fail: bool,
    stall_timeout_seconds: float,
    policy_version: int,
    start: float,
    report_ids: Collection[str] = (),
    not_run: Mapping[str, str] = MappingProxyType({}),
) -> HookRunResult:
    done: list[CheckVerdict] = []
    boot_s = 0.0

    def done_res(
        st: str, code: int, fstep: str, summary: str, tail: str = ""
    ) -> HookRunResult:
        if st == "fail" and not done:
            done.append(
                CheckVerdict(slot, False, summary, seconds=time.monotonic() - start)
            )
        res = HookRunResult(
            service,
            slot,
            environment,
            url,
            version_ref,
            st,
            code,
            time.monotonic() - start,
            fstep,
            summary,
            tail,
            checks=tuple(done),
            bootstrap_seconds=boot_s,
            cell=cid,
            policy_version=policy_version,
        )
        return _finish_hook_run(res, checks_file, result_path)

    if report_ids and all(r.id in report_ids for r in active):
        msg = f"every check of {cid} is report_only: none blocks"
        return done_res("fail", 1, "run", msg)

    venv_dir = (cwd or Path()) / hook_venv_dir if sdk_requirement else None
    steps, stamp, clean_env = (
        _prepare_hook_venv(venv_dir, clean_env, sdk_requirement)
        if venv_dir is not None
        else ([], "", clean_env)
    )
    boot_start, boot_lbl = (
        time.monotonic(),
        f"after {bootstrap_cap}s (bootstrap cap {bootstrap_cap}s)",
    )
    boot_cmds = list(
        dict.fromkeys(r.bootstrap.strip() for r in active if r.bootstrap.strip())
    )
    for idx, argv in enumerate([*steps, *(["sh", "-lc", cmd] for cmd in boot_cmds)]):
        rem_boot = max(boot_start + bootstrap_cap - time.monotonic(), 0.001)
        ok, code, fstep, tail, _, msg = _run_hook_step(
            argv,
            "bootstrap",
            "",
            rem_boot,
            stall_timeout_seconds,
            clean_env,
            cwd,
            runner,
            hook_process_fn,
            slot,
            done,
            checks_file,
            boot_lbl,
        )
        boot_s = time.monotonic() - boot_start
        if not ok:
            return done_res("fail", code, fstep, msg, tail)
        if (
            venv_dir is not None
            and idx + 1 == len(steps)
            and (venv_dir / "bin" / "python").is_file()
        ):
            (venv_dir / HOOK_VENV_STAMP).write_text(stamp, encoding="utf-8")
    end, first_fail = time.monotonic() + budget, None
    # The report-only checks run last: they take no time from a check that blocks.
    for r in sorted(active, key=lambda row: row.id in report_ids):
        reports = r.id in report_ids
        if r.id in not_run:
            done.append(_report_only_verdict(r.id, not_run[r.id], 0.0))
            continue
        rem = max(end - time.monotonic(), 0.001)
        t_lbl = (
            f"after {r.timeout_seconds}s (check timeout {r.timeout_seconds}s)"
            if r.timeout_seconds < budget and r.timeout_seconds <= rem
            else f"after {budget}s (cell budget {budget}s)"
        )
        began = time.monotonic()
        try:
            ok, code, fstep, tail, dur, msg = _run_hook_step(
                r.argv,
                "run",
                r.id,
                min(r.timeout_seconds, rem),
                stall_timeout_seconds,
                clean_env,
                cwd,
                runner,
                hook_process_fn,
                slot,
                done,
                checks_file,
                t_lbl,
            )
        except Exception:
            # ``_run_hook_step`` recorded the red verdict before it raised.
            if not reports:
                raise
            ok, dur = False, time.monotonic() - began
        if not ok and reports:
            done[-1] = _report_only_verdict(r.id, done[-1].detail, dur)
        elif not ok:
            if first_fail is None:
                first_fail = (code, fstep, msg, tail)
            if stop_on_fail or (fstep == "timeout" and end - time.monotonic() <= 0):
                return done_res("fail", *first_fail)
        else:
            done.append(CheckVerdict(r.id, True, seconds=dur))
    return (
        done_res("fail", *first_fail)
        if first_fail is not None
        else done_res("pass", 0, "", f"{slot} passed")
    )


__all__ = [
    "APP_HOOK_KEY_PREFIX",
    "CheckVerdict",
    "FORBIDDEN_HOOK_ENV_NAMES",
    "FORBIDDEN_HOOK_ENV_PREFIXES",
    "HOOK_VENV_STAMP",
    "HookRunResult",
    "StageRecord",
    "_yaml",
    "build_hook_env",
    "canonical_json_bytes",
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
