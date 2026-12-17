"""Infra service probe helpers for code-owned alert checks.

SSOT for ``common.observability``'s in-band health probes.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from infra2_sdk.storage import Postgres, Redis, S3

from common.core.constants import APP_HEALTHY_STATUS
from common.observability.probe_environment import resolve_probe_environment

DEFAULT_TIMEOUT_SECONDS = 5.0
# How much of the body of an HTTP answer a probe reports as observed.
HTTP_BODY_PREVIEW = 128
# The largest App health body measured on 2026-12-17 is 6367 bytes.
HEALTH_BODY_LIMIT_BYTES = 65536
# What a health probe reports as observed when the body gives no verdict.
HEALTH_BODY_NOT_JSON = "body is not JSON"
HEALTH_BODY_NO_STATUS = "body has no status"
HTTP_PROBE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; infra2-probe/1.0; +https://zitian.party)",
    "Accept": "text/html,application/json,text/plain,*/*",
}
PROBE_CLIENT_BLOCKED_MARKERS = ("error code: 1010",)
# A `command` probe exits EX_CONFIG when it could not run because its OWN configuration
# is missing (common/observability/observability_roundtrip_probe.py): the result says nothing about the
# target, and the probe runner keeps it out of the failing stream (#726).
MISCONFIGURED_EXIT_CODE = os.EX_CONFIG


class ProbeMisconfigured(RuntimeError):
    """A command probe reported that its own configuration is missing or invalid."""


@dataclass(frozen=True)
class ProbeSpec:
    name: str
    kind: str
    target: str
    expected: str = ""
    severity: str = "critical"
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    # Optional name of another probe this one depends on. If BOTH fail in the same cycle,
    # this probe's failure is a cascade symptom of that root, so its alert is suppressed
    # (page the root, not the dependents). Empty = independent.
    depends_on: str = ""
    service_id: str = ""


@dataclass(frozen=True)
class ProbeResult:
    spec: ProbeSpec
    ok: bool
    summary: str
    observed: str
    elapsed_ms: int

    def to_dict(self) -> dict:
        data = asdict(self)
        data["spec"] = asdict(self.spec)
        return data


def parse_probe_specs(raw: str) -> list[ProbeSpec]:
    """Parse newline-separated probe specs into ProbeSpec instances."""
    from common.observability.probe_specs import normalize_specs_text

    specs: list[ProbeSpec] = []
    for raw_line in normalize_specs_text(raw).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 3:
            raise ValueError(f"Invalid probe spec: {line}")
        timeout = (
            float(parts[5]) if len(parts) > 5 and parts[5] else DEFAULT_TIMEOUT_SECONDS
        )
        specs.append(
            ProbeSpec(
                name=parts[0],
                kind=parts[1],
                target=parts[2],
                expected=parts[3] if len(parts) > 3 else "",
                severity=parts[4] if len(parts) > 4 and parts[4] else "critical",
                timeout_seconds=timeout,
                depends_on=parts[6] if len(parts) > 6 and parts[6] else "",
                service_id=parts[7] if len(parts) > 7 and parts[7] else "",
            )
        )
    return specs


def run_probe(
    spec: ProbeSpec,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
    tcp_connect: Callable[[str, int, float], None] | None = None,
    command_runner: Callable[[str, float], subprocess.CompletedProcess[str]]
    | None = None,
    postgres_prober: Callable[[Postgres], object] | None = None,
    s3_prober: Callable[[S3], object] | None = None,
    redis_prober: Callable[[Redis], object] | None = None,
) -> ProbeResult:
    started = time.monotonic()
    try:
        if spec.kind == "http":
            observed = _run_http(spec, http_get=http_get)
        elif spec.kind == "health":
            observed = _run_health(spec, http_get=http_get)
        elif spec.kind == "tcp":
            observed = _run_tcp(spec, tcp_connect=tcp_connect)
        elif spec.kind == "command":
            observed = _run_command(spec, command_runner=command_runner)
        elif spec.kind == "resource":
            observed = _run_resource(spec)
        elif spec.kind == "postgres":
            observed = _run_postgres(spec, prober=postgres_prober)
        elif spec.kind == "s3":
            observed = _run_s3(spec, prober=s3_prober)
        elif spec.kind == "redis":
            observed = _run_redis(spec, prober=redis_prober)
        else:
            raise ValueError(f"Unsupported probe kind: {spec.kind}")
        ok = _matches_expected(spec, observed)
        summary = (
            "probe passed"
            if ok
            else f"expected {expected_observation(spec)!r}, observed {observed!r}"
        )
    except Exception as exc:  # noqa: BLE001 - probes must classify all failures.
        observed = exc.__class__.__name__
        ok = False
        summary = str(exc) or observed
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return ProbeResult(
        spec=spec, ok=ok, summary=summary, observed=observed, elapsed_ms=elapsed_ms
    )


def run_probes(specs: list[ProbeSpec]) -> list[ProbeResult]:
    return [run_probe(spec) for spec in specs]


def failed_results(results: list[ProbeResult]) -> list[ProbeResult]:
    return [result for result in results if not result.ok]


# ops.observability §3: critical = P0, error = P1, warning = P2.
_SEVERITY_RANK = {"critical": 0, "error": 1, "warning": 2, "info": 3}


def group_severity(failures: list[ProbeResult]) -> str:
    """Return the most severe level among probe failures."""
    if not failures:
        return "info"
    declared = (result.spec.severity.strip().lower() for result in failures)
    return min(
        (
            severity if severity in _SEVERITY_RANK else "critical"
            for severity in declared
        ),
        key=_SEVERITY_RANK.__getitem__,
    )


def is_misconfigured(result: ProbeResult) -> bool:
    """True for a failure the probe attributed to its own missing configuration."""
    return not result.ok and result.observed == ProbeMisconfigured.__name__


def build_probe_alert_payload(
    results: list[ProbeResult],
    *,
    alert_name: str = "InfraServiceProbeFailed",
    external_url: str = "infra2://platform/12.alerting/infra-probes",
    severity_override: str | None = None,
    started_at: Mapping[str, float] | None = None,
    recovered: Mapping[str, float | None] | None = None,
    now: float | None = None,
) -> dict:
    """Build Alertmanager payload for failing probe results."""
    failures = failed_results(results)
    status = "firing" if failures else "resolved"
    environment = resolve_probe_environment()
    started_at = started_at or {}

    def labels_for(result: ProbeResult) -> dict[str, str]:
        from common.core.service_identity import ServiceIdentity

        fallback_service = result.spec.name.split("-", 1)[0].replace("_", "-").lower()
        identity = ServiceIdentity.build(
            result.spec.service_id or f"infra/{fallback_service}",
            environment,
            component=result.spec.name.replace("_", "-"),
        )
        return {
            "alertname": alert_name,
            **identity.alert_labels(
                severity=severity_override or result.spec.severity,
                failure_domain=failure_domain(result),
            ),
            "probe_kind": result.spec.kind,
        }

    def annotations_for(result: ProbeResult, summary: str) -> dict[str, str]:
        return {
            "summary": summary,
            "description": result.summary,
            "observed": result.observed,
            "target": result.spec.target,
            "expected": expected_observation(result.spec),
        }

    alerts = [
        {
            "status": status,
            "labels": labels_for(result),
            "annotations": annotations_for(result, f"{result.spec.name} probe failed"),
            **_starts_at(started_at.get(result.spec.name)),
        }
        for result in failures
    ]
    if not failures and recovered:
        now = time.time() if now is None else now
        by_name = {result.spec.name: result for result in results}
        for name, since in sorted((recovered or {}).items()):
            result = by_name.get(name)
            alerts.append(
                {
                    "status": status,
                    # a probe no longer run in this stream still says what it was
                    "labels": labels_for(result)
                    if result is not None
                    else {
                        "alertname": alert_name,
                        "component": name,
                        "environment": environment,
                    },
                    "annotations": annotations_for(result, f"{name} recovered")
                    if result is not None
                    else {
                        "summary": f"{name} recovered",
                        "description": "本流已不再探测它",
                    },
                    **_starts_at(since),
                    "endsAt": _rfc3339(now),
                }
            )
    severity = severity_override or group_severity(failures)
    return {
        "status": status,
        "commonLabels": {
            "alertname": alert_name,
            "severity": severity,
            "team": "infra",
            "identity_schema": "v1",
            "managed_by": "infra2",
            "environment": environment,
        },
        "commonAnnotations": {
            "summary": f"{len(failures)} infra service probe(s) failed"
            if failures
            else "All infra service probes recovered",
        },
        "groupLabels": {"alertname": alert_name},
        "alerts": alerts,
        "externalURL": external_url,
    }


def _rfc3339(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _starts_at(epoch: float | None) -> dict[str, str]:
    return {"startsAt": _rfc3339(epoch)} if epoch else {}


def post_alert_bridge_payload(
    bridge_url: str,
    payload: dict,
    *,
    username: str = "",
    password: str = "",
    timeout: float = 10.0,
) -> dict:
    body = json.dumps(payload).encode("utf-8")
    # Same identity as the GET probes: Cloudflare answers a UA-less client (urllib's
    # default ``Python-urllib``) with error 1010, which would drop the alert itself.
    headers = {
        "Content-Type": "application/json",
        "User-Agent": HTTP_PROBE_HEADERS["User-Agent"],
    }
    if username or password:
        import base64

        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode(
            "ascii"
        )
        headers["Authorization"] = f"Basic {token}"
    request = Request(bridge_url, data=body, headers=headers, method="POST")
    with urlopen(request, timeout=timeout) as response:  # noqa: S310
        response_body = response.read().decode("utf-8")
    return json.loads(response_body) if response_body else {}


def post_env_alert(payload: dict, watcher_logger) -> None:
    """Deliver a best-effort watcher alert using ALERT_BRIDGE_URL env config."""
    bridge_url = os.environ.get("ALERT_BRIDGE_URL", "").strip()
    if not bridge_url:
        watcher_logger.warning(
            "ALERT_BRIDGE_URL unset; alert not delivered: %s", payload
        )
        return
    try:
        post_alert_bridge_payload(
            bridge_url,
            payload,
            username=os.environ.get("BRIDGE_BASIC_AUTH_USERNAME", ""),
            password=os.environ.get("BRIDGE_BASIC_AUTH_PASSWORD", ""),
        )
    except Exception as exc:  # alerting is best-effort; never crash the loop
        watcher_logger.error("alert bridge delivery failed: %s", exc)


def _fetch_http(
    spec: ProbeSpec,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None,
    body_limit: int,
) -> tuple[int, str]:
    """The HTTP status and at most `body_limit` bytes of the body."""
    if http_get:
        return http_get(spec.target, spec.timeout_seconds)
    request = Request(spec.target, headers=HTTP_PROBE_HEADERS, method="GET")
    try:
        with urlopen(request, timeout=spec.timeout_seconds) as response:  # noqa: S310
            return response.status, response.read(body_limit).decode(
                "utf-8", errors="replace"
            )
    except HTTPError as exc:
        return exc.code, exc.read(body_limit).decode("utf-8", errors="replace")
    except URLError as exc:
        raise RuntimeError(str(exc.reason)) from exc


def _run_http(
    spec: ProbeSpec,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None,
) -> str:
    status, body = _fetch_http(spec, http_get=http_get, body_limit=HTTP_BODY_PREVIEW)
    return f"{status}:{body.strip()}"


def _run_health(
    spec: ProbeSpec,
    *,
    http_get: Callable[[str, float], tuple[int, str]] | None,
) -> str:
    """An App health answer as `<HTTP status>:<body status>`.

    HTTP 200 says only that the process answers. The verdict is the `status` of the JSON
    body. A body that is cut at the limit is not JSON, so the probe fails. The start of a
    body that gives no verdict stays in the observed text, as the HTTP probe reports it:
    `failure_domain` reads it to tell a blocked probe client from a failing route.
    """
    status, body = _fetch_http(
        spec, http_get=http_get, body_limit=HEALTH_BODY_LIMIT_BYTES
    )
    preview = body.strip()[:HTTP_BODY_PREVIEW]
    try:
        payload = json.loads(body)
    except ValueError:
        return f"{status}:{HEALTH_BODY_NOT_JSON}" + (f": {preview}" if preview else "")
    body_status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(body_status, str) or not body_status:
        return f"{status}:{HEALTH_BODY_NO_STATUS}" + (f": {preview}" if preview else "")
    # The observed text goes into the alert: it stays as short as that of an HTTP probe.
    # A status that is cut is longer than the healthy status, so it cannot pass.
    return f"{status}:{body_status[:HTTP_BODY_PREVIEW]}"


def _run_tcp(
    spec: ProbeSpec,
    *,
    tcp_connect: Callable[[str, int, float], None] | None,
) -> str:
    host, port_text = spec.target.rsplit(":", 1)
    port = int(port_text)
    if tcp_connect:
        tcp_connect(host, port, spec.timeout_seconds)
    else:
        with socket.create_connection((host, port), timeout=spec.timeout_seconds):
            pass
    return "connected"


def _in_process_roundtrip_argv(target: str) -> list[str] | None:
    parts = shlex.split(target)
    if (
        len(parts) >= 3
        and Path(parts[0]).name.startswith("python")
        and parts[1].endswith("/observability_roundtrip_probe.py")
    ):
        return parts[2:]
    return None


def _run_command(
    spec: ProbeSpec,
    *,
    command_runner: Callable[[str, float], subprocess.CompletedProcess[str]] | None,
) -> str:
    if command_runner:
        result = command_runner(spec.target, spec.timeout_seconds)
    elif (roundtrip_argv := _in_process_roundtrip_argv(spec.target)) is not None:
        from common.observability.observability_roundtrip_probe import run_in_process

        result = run_in_process(roundtrip_argv)
    else:
        result = subprocess.run(
            shlex.split(spec.target),
            text=True,
            capture_output=True,
            timeout=spec.timeout_seconds,
            check=False,
        )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "command failed"
        if result.returncode == MISCONFIGURED_EXIT_CODE:
            raise ProbeMisconfigured(detail)
        raise RuntimeError(detail)
    return result.stdout.strip()


def _check_dep(prober, adapter) -> str:
    result = prober(adapter)
    if not result.ok:
        raise RuntimeError(result.detail)
    return result.detail


def _run_postgres(
    spec: ProbeSpec,
    *,
    prober: Callable[..., object] | None,
) -> str:
    """Real ``SELECT 1`` reachability, not just a TCP handshake."""
    password = os.environ.get("PROBE_POSTGRES_PASSWORD", "").strip()
    if not password:
        raise RuntimeError("PROBE_POSTGRES_PASSWORD is not set")
    user = os.environ.get("PROBE_POSTGRES_USER", "probe_monitor").strip()
    adapter = Postgres(
        url=f"postgresql://{user}:{password}@{spec.target}",
        connect_timeout=float(max(1, min(60, int(spec.timeout_seconds)))),
    )
    return _check_dep(prober or (lambda cfg: cfg.probe()), adapter)


def _run_redis(
    spec: ProbeSpec,
    *,
    prober: Callable[[Redis], object] | None,
) -> str:
    """Authenticated read/write Redis probe via ``infra2_sdk.storage.Redis``."""
    password = os.environ.get("PROBE_REDIS_PASSWORD", "").strip()
    if not password:
        raise RuntimeError("PROBE_REDIS_PASSWORD is not set")
    timeout = float(max(1, min(60, int(spec.timeout_seconds))))
    encoded_password = quote(password, safe="")
    url = f"redis://:{encoded_password}@{spec.target}/0"
    adapter = Redis(
        url=url,
        connect_timeout=timeout,
        socket_timeout=timeout,
    )
    try:
        return _check_dep(
            prober
            or (lambda cfg: cfg.probe(write=True, key_prefix="infra2:probe:redis")),
            adapter,
        )
    except Exception as exc:
        detail = str(exc).replace(encoded_password, "***").replace(password, "***")
        if detail != str(exc):
            raise RuntimeError(detail) from None
        raise


def _run_s3(
    spec: ProbeSpec,
    *,
    prober: Callable[[S3], object] | None,
) -> str:
    """Real ``head_bucket`` reachability, not just an HTTP 200 on a liveness path."""
    bucket = os.environ.get("PROBE_S3_BUCKET", "").strip()
    access_key = os.environ.get("PROBE_S3_ACCESS_KEY", "").strip()
    secret_key = os.environ.get("PROBE_S3_SECRET_KEY", "").strip()
    if not (bucket and access_key and secret_key):
        raise RuntimeError(
            "PROBE_S3_BUCKET / PROBE_S3_ACCESS_KEY / PROBE_S3_SECRET_KEY are not set"
        )
    return _check_dep(
        prober or (lambda cfg: cfg.probe()),
        S3(
            bucket=bucket,
            endpoint_url=spec.target,
            access_key_id=access_key,
            secret_access_key=secret_key,
            use_path_style=True,
            connect_timeout=max(1.0, min(60.0, spec.timeout_seconds)),
            read_timeout=max(1.0, min(60.0, spec.timeout_seconds)),
        ),
    )


def _run_resource(spec: ProbeSpec, *, sample_seconds: float | None = None) -> str:
    """Return host resource usage as a percentage string for cpu | mem | disk:<path>."""
    target = spec.target.strip()
    if target == "cpu":
        if sample_seconds is None:
            raw = os.getenv("INFRA_PROBE_CPU_SAMPLE_SECONDS", "3.0").strip()
            try:
                sample_seconds = float(raw)
            except ValueError:
                sample_seconds = 3.0
        return f"{_cpu_percent(max(0.05, min(30.0, sample_seconds))):.1f}"
    if target == "mem":
        return f"{_mem_percent():.1f}"
    if target.startswith("disk:"):
        return f"{_disk_percent(target.split(':', 1)[1] or '/'):.1f}"
    raise ValueError(f"Unsupported resource target: {target!r}")


def _cpu_percent(sample_seconds: float) -> float:
    def snapshot() -> tuple[int, int]:
        with open("/proc/stat", encoding="utf-8") as handle:
            fields = handle.readline().split()
        values = [int(x) for x in fields[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
        return sum(values), idle

    total0, idle0 = snapshot()
    time.sleep(max(0.05, sample_seconds))
    total1, idle1 = snapshot()
    total_delta = total1 - total0
    if total_delta <= 0:
        return 0.0
    busy = (1.0 - (idle1 - idle0) / total_delta) * 100.0
    return max(0.0, min(100.0, busy))


def _mem_percent() -> float:
    info: dict[str, int] = {}
    with open("/proc/meminfo", encoding="utf-8") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts:
                info[key.strip()] = int(parts[0])  # kB
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable", info.get("MemFree", 0))
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, (total - available) / total * 100.0))


def _disk_percent(path: str) -> float:
    stat = os.statvfs(path)
    total = stat.f_blocks * stat.f_frsize
    available = stat.f_bavail * stat.f_frsize
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, (total - available) / total * 100.0))


def collect_host_facts(proc_root: str | Path = "/proc") -> dict[str, float | int]:
    """Read zero-cost host Facts (CPU PSI avg60/avg300 and zombie process count)."""
    root = Path(proc_root)
    facts: dict[str, float | int] = {}
    psi_path = root / "pressure" / "cpu"
    try:
        for line in psi_path.read_text(encoding="utf-8").splitlines():
            if not line.startswith("some "):
                continue
            for token in line.split()[1:]:
                key, _, raw_val = token.partition("=")
                if key in {"avg60", "avg300"} and raw_val:
                    with_key = f"cpu_psi_{key}"
                    facts[with_key] = float(raw_val)
    except (OSError, ValueError):
        pass

    try:
        zombies = 0
        for entry in root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_text = (entry / "stat").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            rparen = stat_text.rfind(")")
            if rparen != -1:
                after = stat_text[rparen + 2 :].lstrip()
                if after.startswith("Z"):
                    zombies += 1
        facts["zombie_count"] = zombies
    except OSError:
        pass
    return facts


def _health_statuses(spec: ProbeSpec) -> set[str]:
    """The HTTP statuses a health probe accepts. An empty `expected` means 200."""
    return {
        item.strip() for item in (spec.expected or "200").split(",") if item.strip()
    }


def expected_observation(spec: ProbeSpec) -> str:
    """What a passing probe observes, in the shape of `observed`. The failure summary and
    the alert card print it next to the observed text."""
    if spec.kind == "health":
        return f"{','.join(sorted(_health_statuses(spec)))}:{APP_HEALTHY_STATUS}"
    return spec.expected


def _matches_expected(spec: ProbeSpec, observed: str) -> bool:
    if spec.kind == "health":
        # Checked before the empty-`expected` shortcut: a health probe never passes
        # without a healthy body.
        code, _, body_status = observed.partition(":")
        return code in _health_statuses(spec) and body_status == APP_HEALTHY_STATUS
    if not spec.expected:
        return True
    if spec.kind == "http":
        status = observed.split(":", 1)[0]
        return status in {item.strip() for item in spec.expected.split(",")}
    if spec.kind == "resource":
        # expected is a percentage ceiling; pass while usage stays at or below it.
        try:
            return float(observed) <= float(spec.expected)
        except ValueError:
            return False
    return spec.expected in observed


def failure_domain(result: ProbeResult) -> str:
    """Where a failure sits. Part of a failure's identity (#903)."""
    if result.spec.kind == "resource":
        target = result.spec.target.strip()
        if target.startswith("disk:"):
            return "host-disk"
        return {"cpu": "host-cpu", "mem": "host-mem"}.get(target, "host-resource")
    lowered = f"{result.observed.lower()} {result.summary.lower()}"
    if any(marker in lowered for marker in PROBE_CLIENT_BLOCKED_MARKERS):
        return "probe-client-blocked"
    return "service-or-route"


# O-03 Canonical alias
execute_probe = run_probe


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "HTTP_PROBE_HEADERS",
    "MISCONFIGURED_EXIT_CODE",
    "PROBE_CLIENT_BLOCKED_MARKERS",
    "ProbeMisconfigured",
    "ProbeResult",
    "ProbeSpec",
    "build_probe_alert_payload",
    "collect_host_facts",
    "execute_probe",
    "failed_results",
    "failure_domain",
    "group_severity",
    "is_misconfigured",
    "parse_probe_specs",
    "post_alert_bridge_payload",
    "run_probe",
    "run_probes",
]
