#!/usr/bin/env python3
"""Synthetic write-then-query probes for observability backends."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, MutableMapping, Sequence
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from common.core.service_identity import ServiceIdentity
from common.deploy.ingestion_verify import _clickhouse_query
from common.observability.openpanel import openpanel_env
from common.observability.probe_environment import (
    DEFAULT_ALERTING_ENV_FILE,
    resolve_probe_environment,
)


DEFAULT_INTERVAL_SECONDS = 5 * 60
# Local/dev fallback only; the deployed runner sets OBS_ROUNDTRIP_STATE_FILE onto the
# `probe-state` volume (platform/12.alerting/compose.yaml, #960).
DEFAULT_STATE_FILE = "/tmp/observability_roundtrip_probe_state.json"
DEFAULT_QUERY_WAIT_SECONDS = 30
DEFAULT_QUERY_POLL_SECONDS = 2

SIGNOZ_SERVICE_NAME = "infra-observability-canary"
# The probe that writes the canary log, and the registry service that declares it
# (`ProbeFacet` in platform/11.signoz/deploy.py). The alert of that probe carries the
# same `service_id` and component, so its alert and its log share one identity (#1452).
# The probe image holds no `platform/` tree, so the registry cannot be read at run
# time; `test_probe_identity_names_the_service_that_declares_the_probe` pins the pair.
SIGNOZ_PROBE_NAME = "signoz-roundtrip"
SIGNOZ_PROBE_SERVICE_ID = "platform/signoz"
# `service.version` when the deploy issued no release ref (local run).
UNKNOWN_VERSION = "unknown"
SIGNOZ_LOG_MESSAGE = "infra-signoz-roundtrip-canary"
SIGNOZ_SPAN_NAME = "infra.signoz.roundtrip.canary"
SIGNOZ_METRIC_NAME = "infra_signoz_roundtrip_canary"
OPENPANEL_EVENT_NAME = "infra_observability_roundtrip_canary"
AUTHENTIK_SSO_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


# Exit status of a round-trip that could not run because its OWN configuration is
# missing or invalid (sysexits EX_CONFIG). The probe runner keeps such a failure in its
# `<group>:misconfigured` lane for good: nothing about the backend was tested. Any
# other failure is a statement about the backend and escalates (#726).
MISCONFIGURED_EXIT_CODE = os.EX_CONFIG


class ProbeConfigError(RuntimeError):
    """The round-trip cannot run: its own configuration is missing or invalid."""


@dataclass(frozen=True)
class ProbeResult:
    backend: str
    nonce: str
    count: int
    mode: str = "sent"
    details: dict[str, int] | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_SCOPED_ENV: ContextVar[Mapping[str, str] | None] = ContextVar(
    "_obs_roundtrip_scoped_env", default=None
)


def _getenv(key: str, default: str | None = None) -> str | None:
    scoped = _SCOPED_ENV.get()
    if scoped is not None:
        return scoped.get(key, default)
    return os.getenv(key, default)


def main(
    argv: Sequence[str] | None = None, *, env: MutableMapping[str, str] | None = None
) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "backend", choices=("signoz", "openpanel", "authentik", "prefect")
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--nonce", default="")
    parser.add_argument("--url", default="")
    parser.add_argument("--probe-host", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    env_path = Path(
        (env.get("ALERTING_ENV_FILE") if env is not None else None)
        or _getenv("ALERTING_ENV_FILE")
        or DEFAULT_ALERTING_ENV_FILE
    )
    if env is None:
        _load_env_file(env_path)
    else:
        _load_env_file(env_path, target=env, overwrite=True)

    token = _SCOPED_ENV.set(env) if env is not None else None
    try:
        stateful = args.backend in {"signoz", "openpanel"}
        state_path = Path(
            _getenv("OBS_ROUNDTRIP_STATE_FILE", DEFAULT_STATE_FILE)
            or DEFAULT_STATE_FILE
        )
        now = time.time()
        state = _load_state(state_path) if stateful else {}

        if stateful:
            interval_seconds = int(
                _getenv("OBS_ROUNDTRIP_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS))
                or str(DEFAULT_INTERVAL_SECONDS)
            )
            if not args.force and not _due(state, args.backend, now, interval_seconds):
                result = {
                    "status": "roundtrip-ok",
                    "backend": args.backend,
                    "mode": "suppressed",
                    "last_success_at": state.get(args.backend, {}).get(
                        "last_success_at"
                    ),
                }
                _print_result(result, as_json=args.json)
                return 0

        nonce = args.nonce.strip() or uuid.uuid4().hex
        try:
            result = _run_backend_probe(args, nonce)
        except ProbeConfigError as exc:
            print(
                f"roundtrip-misconfigured backend={args.backend} error={exc}",
                file=sys.stderr,
            )
            return MISCONFIGURED_EXIT_CODE
        except Exception as exc:  # noqa: BLE001 - command probe should emit one clear error.
            print(
                f"roundtrip-failed backend={args.backend} error={exc}", file=sys.stderr
            )
            return 1

        if stateful:
            state[args.backend] = {"last_success_at": now, "last_nonce": nonce}
            _save_state(state_path, state)
        payload: dict[str, Any] = {
            "status": "roundtrip-ok",
            "backend": result.backend,
            "mode": result.mode,
            "nonce": result.nonce,
            "count": result.count,
        }
        if result.details is not None:
            payload["details"] = result.details
        _print_result(payload, as_json=args.json)
        return 0
    finally:
        if token is not None:
            _SCOPED_ENV.reset(token)


def run_in_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the round-trip CLI in-process with an isolated env snapshot."""
    isolated_env = dict(os.environ if env is None else env)
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        code = main(argv=list(argv), env=isolated_env)
    return subprocess.CompletedProcess(
        args=["observability_roundtrip_probe.py", *argv],
        returncode=code,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )


def _run_backend_probe(args: argparse.Namespace, nonce: str) -> ProbeResult:
    if args.backend == "signoz":
        return run_signoz_roundtrip(nonce)
    if args.backend == "openpanel":
        return run_openpanel_roundtrip(nonce)
    if args.backend == "authentik":
        return run_authentik_binding_probe(args.url, probe_host=args.probe_host)
    return run_prefect_work_pools_probe(args.url)


def _derive_otlp_signal_url(logs_url: str, suffix: str) -> str:
    stripped = logs_url.rstrip("/")
    if stripped.endswith("/v1/logs"):
        return f"{stripped[: -len('/v1/logs')]}{suffix}"
    return f"{stripped}{suffix}"


SIGNOZ_CODE_241 = 241


def _clickhouse_error_count(clickhouse_url: str, *, code: int = SIGNOZ_CODE_241) -> int:
    body = _clickhouse_query(
        _normalize_url(clickhouse_url),
        f"SELECT coalesce(sum(value), 0) FROM system.errors WHERE code = {int(code)}",
    ).strip()
    if not body:
        return 0
    return int(body.splitlines()[0].strip())


def run_signoz_roundtrip(nonce: str) -> ProbeResult:
    logs_url = _normalize_url(
        _getenv(
            "SIGNOZ_OTLP_LOGS_URL",
            "http://platform-signoz-otel-collector:4318/v1/logs",
        )
    )
    traces_url = _normalize_url(
        _getenv("SIGNOZ_OTLP_TRACES_URL")
        or _derive_otlp_signal_url(logs_url, "/v1/traces")
    )
    metrics_url = _normalize_url(
        _getenv("SIGNOZ_OTLP_METRICS_URL")
        or _derive_otlp_signal_url(logs_url, "/v1/metrics")
    )
    clickhouse_url = _normalize_url(
        _getenv(
            "SIGNOZ_CLICKHOUSE_URL",
            "http://platform-clickhouse:8123",
        )
    )
    deploy_env = _deploy_env()
    log_payload = _signoz_log_payload(nonce, deploy_env)
    trace_payload = _signoz_trace_payload(nonce, deploy_env)
    metric_payload = _signoz_metric_payload(nonce, deploy_env)
    before_code_241 = _clickhouse_error_count(clickhouse_url, code=SIGNOZ_CODE_241)
    _post_json(logs_url, log_payload, timeout=5.0)
    _post_json(traces_url, trace_payload, timeout=5.0)
    _post_json(metrics_url, metric_payload, timeout=5.0)

    log_query = (
        "SELECT count() FROM signoz_logs.distributed_logs_v2 "
        f"WHERE resources_string['service.name'] = {_ch_string(SIGNOZ_SERVICE_NAME)} "
        f"AND body LIKE {_ch_string('%' + nonce + '%')} "
        # distributed_logs_v2.timestamp is UInt64 nanoseconds, not DateTime64.
        # Comparing it against a DateTime64 bound makes ClickHouse coerce the
        # nanosecond integer into a decimal and overflow (Code 407,
        # DECIMAL_OVERFLOW) -> HTTP 500 -> the probe fails on every cycle.
        # Convert the bound to nanoseconds so both sides are UInt64.
        "AND timestamp >= toUnixTimestamp64Nano(now64(3) - INTERVAL 10 MINUTE)"
    )
    trace_query = (
        "SELECT count() FROM signoz_traces.distributed_signoz_index_v3 "
        f"WHERE resources_string['service.name'] = {_ch_string(SIGNOZ_SERVICE_NAME)} "
        f"AND attributes_string['infra_nonce'] = {_ch_string(nonce)} "
        "AND timestamp >= now() - INTERVAL 10 MINUTE"
    )
    # distributed_time_series_v4.unix_milli floors timestamps to the 1-hour bucket.
    metric_query = (
        "SELECT count() FROM signoz_metrics.distributed_time_series_v4 "
        f"WHERE metric_name = {_ch_string(SIGNOZ_METRIC_NAME)} "
        f"AND resource_attrs['service.name'] = {_ch_string(SIGNOZ_SERVICE_NAME)} "
        f"AND attrs['infra_nonce'] = {_ch_string(nonce)} "
        "AND unix_milli >= toUnixTimestamp64Milli(now64(3) - INTERVAL 2 HOUR)"
    )
    counts = _wait_for_counts(
        clickhouse_url,
        (("logs", log_query), ("traces", trace_query), ("metrics", metric_query)),
    )
    after_code_241 = _clickhouse_error_count(clickhouse_url, code=SIGNOZ_CODE_241)
    if after_code_241 > before_code_241:
        raise RuntimeError(
            "clickhouse memory limit errors (Code: 241) increased during roundtrip: "
            f"{before_code_241} -> {after_code_241}"
        )
    return ProbeResult(
        backend="signoz",
        nonce=nonce,
        count=min(counts.values()),
        details=counts,
    )


def _default_authentik_probe_host(deploy_env: str) -> str:
    """The public host of the oldest Canary row of ``harness/apps.yaml``.

    The oldest line runs wherever a newer one does, so its Authentik binding exists in
    both environments. A retirement of a line moves the probe to the next one."""
    from common.deploy.instance_names import instance_names, load_app_rows

    rows = [row for row in load_app_rows() if row.release_line is not None]
    if not rows:
        raise ProbeConfigError("harness/apps.yaml holds no Canary row to probe")
    oldest = min(
        rows,
        key=lambda row: tuple(
            int(part) for part in str(row.release_line).removeprefix("v").split(".")
        ),
    )
    return instance_names(oldest, deploy_env).host


def run_authentik_binding_probe(
    base_url: str = "", *, probe_host: str = ""
) -> ProbeResult:
    root = _normalize_url(
        (
            base_url
            or _getenv("AUTHENTIK_PROBE_URL")
            or "http://platform-authentik-server:9000"
        ).rstrip("/")
    )
    host = probe_host.strip() or (_getenv("AUTHENTIK_PROBE_HOST", "") or "").strip()
    if not host:
        host = _default_authentik_probe_host(_deploy_env())

    ready_status, _, _ = _http_get_no_redirect(f"{root}/-/health/ready/", timeout=4.0)
    if ready_status != 200:
        raise RuntimeError(f"authentik readiness failed: HTTP {ready_status}")

    ping_status, _, _ = _http_get_no_redirect(
        f"{root}/outpost.goauthentik.io/ping", timeout=4.0
    )
    if ping_status not in {200, 204}:
        raise RuntimeError(
            f"authentik embedded outpost ping failed: HTTP {ping_status}"
        )

    auth_status, headers, _ = _http_get_no_redirect(
        f"{root}/outpost.goauthentik.io/auth/traefik",
        headers={
            "X-Forwarded-Host": host,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Uri": "/api/todos/summary",
        },
        timeout=4.0,
    )
    location = {k.lower(): v for k, v in headers.items()}.get("location", "")
    if auth_status not in AUTHENTIK_SSO_REDIRECT_CODES or not (
        "/application/o/authorize" in location
        or "/outpost.goauthentik.io/start" in location
    ):
        raise RuntimeError(
            f"authentik proxy binding check failed for host={host}: "
            f"HTTP {auth_status} location={location!r}"
        )
    return ProbeResult(backend="authentik", nonce=host, count=1, mode="verified")


def run_prefect_work_pools_probe(base_url: str = "") -> ProbeResult:
    root = _normalize_url(
        (
            base_url
            or _getenv("PREFECT_PROBE_URL")
            or "http://platform-prefect-server:4200"
        ).rstrip("/")
    )
    pools = _post_json(f"{root}/api/work_pools/filter", {}, timeout=5.0)
    if (
        not isinstance(pools, list)
        or not pools
        or not all(
            isinstance(pool, dict)
            and isinstance(pool.get("name"), str)
            and pool["name"]
            for pool in pools
        )
    ):
        raise RuntimeError(
            f"prefect work_pools/filter returned invalid pools: {pools!r}"
        )
    return ProbeResult(
        backend="prefect", nonce="work_pools", count=len(pools), mode="verified"
    )


def run_openpanel_roundtrip(nonce: str) -> ProbeResult:
    api_url = (
        _getenv(
            "OPENPANEL_ROUNDTRIP_API_URL",
            "http://platform-openpanel-api:3000",
        )
        or "http://platform-openpanel-api:3000"
    ).rstrip("/")
    clickhouse_url = _getenv(
        "OPENPANEL_CLICKHOUSE_URL",
        "http://platform-openpanel-ch:8123",
    )
    deploy_env = _deploy_env()
    client_id = _openpanel_client_id(deploy_env)
    headers = {"openpanel-client-id": client_id}
    client_secret = (_getenv("OPENPANEL_CLIENT_SECRET", "") or "").strip()
    if client_secret:
        headers["openpanel-client-secret"] = client_secret
    event_name = OPENPANEL_EVENT_NAME
    _post_json(
        f"{api_url}/track",
        {
            "type": "track",
            "payload": {
                "name": event_name,
                "properties": {
                    "source": "infra-canary",
                    "deployment_environment": deploy_env,
                    "infra_nonce": nonce,
                },
            },
        },
        headers=headers,
    )
    query = (
        "SELECT count() FROM openpanel.events "
        f"WHERE name = {_ch_string(event_name)} "
        f"AND properties['infra_nonce'] = {_ch_string(nonce)} "
        "AND created_at >= now64(3) - INTERVAL 10 MINUTE"
    )
    count = _wait_for_count(clickhouse_url, query)
    return ProbeResult(backend="openpanel", nonce=nonce, count=count)


def _canary_identity(deploy_env: str) -> ServiceIdentity:
    """The identity of the canary signals, from the one identity builder (#1452).

    The release ref is `INFRA_IAC_REF`: the deploy issues it and the alerting compose
    hands it to the probe runner. A local run has none, so `service.version` is
    `unknown` and `infra.iac.ref` is absent. A malformed ref is a configuration error:
    the round-trip tested nothing, so it exits EX_CONFIG."""
    iac_ref = (_getenv("INFRA_IAC_REF") or "").strip().lower()
    try:
        return ServiceIdentity.build(
            SIGNOZ_PROBE_SERVICE_ID,
            deploy_env,
            component=SIGNOZ_PROBE_NAME,
            service_name=SIGNOZ_SERVICE_NAME,
            version=iac_ref or UNKNOWN_VERSION,
            iac_ref=iac_ref,
        )
    except ValueError as exc:
        raise ProbeConfigError(f"invalid canary identity: {exc}") from exc


def _canary_resource(nonce: str, deploy_env: str) -> dict:
    """The OTLP `resource` of every canary signal: identity attributes plus the nonce.

    Every OTLP payload of this probe must take its resource from here."""
    rendered = _canary_identity(deploy_env).otel_resource_attributes()
    attributes = [
        _string_attr(key, value)
        for key, _, value in (pair.partition("=") for pair in rendered.split(","))
    ]
    attributes.append(_string_attr("infra.canary.nonce", nonce))
    return {"attributes": attributes}


def _signal_attrs(nonce: str) -> list[dict]:
    return [
        _string_attr("infra_nonce", nonce),
        _string_attr("probe", "signoz-roundtrip"),
    ]


def _signoz_log_payload(nonce: str, deploy_env: str) -> dict:
    now_nanos = int(time.time() * 1_000_000_000)
    body = f"{SIGNOZ_LOG_MESSAGE} nonce={nonce}"
    return {
        "resourceLogs": [
            {
                "resource": _canary_resource(nonce, deploy_env),
                "scopeLogs": [
                    {
                        "scope": {"name": "infra2.observability_roundtrip_probe"},
                        "logRecords": [
                            {
                                "timeUnixNano": str(now_nanos),
                                "severityNumber": 9,
                                "severityText": "INFO",
                                "body": {"stringValue": body},
                                "attributes": _signal_attrs(nonce),
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _signoz_trace_payload(nonce: str, deploy_env: str) -> dict:
    now_nanos = int(time.time() * 1_000_000_000)
    return {
        "resourceSpans": [
            {
                "resource": _canary_resource(nonce, deploy_env),
                "scopeSpans": [
                    {
                        "scope": {"name": "infra2.observability_roundtrip_probe"},
                        "spans": [
                            {
                                "traceId": uuid.uuid4().hex,
                                "spanId": uuid.uuid4().hex[:16],
                                "name": SIGNOZ_SPAN_NAME,
                                "kind": 1,
                                "startTimeUnixNano": str(now_nanos),
                                "endTimeUnixNano": str(now_nanos + 1_000_000),
                                "attributes": _signal_attrs(nonce),
                                "status": {"code": 1},
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _signoz_metric_payload(nonce: str, deploy_env: str) -> dict:
    now_nanos = int(time.time() * 1_000_000_000)
    return {
        "resourceMetrics": [
            {
                "resource": _canary_resource(nonce, deploy_env),
                "scopeMetrics": [
                    {
                        "scope": {"name": "infra2.observability_roundtrip_probe"},
                        "metrics": [
                            {
                                "name": SIGNOZ_METRIC_NAME,
                                "unit": "1",
                                "gauge": {
                                    "dataPoints": [
                                        {
                                            "attributes": _signal_attrs(nonce),
                                            "timeUnixNano": str(now_nanos),
                                            "asInt": "1",
                                        }
                                    ]
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _string_attr(key: str, value: str) -> dict:
    return {"key": key, "value": {"stringValue": value}}


def _openpanel_client_id(deploy_env: str) -> str:
    configured = (_getenv("OPENPANEL_CLIENT_ID", "") or "").strip()
    if configured:
        return configured
    client_id = openpanel_env(deploy_env).get("OPENPANEL_CLIENT_ID", "")
    if not client_id:
        raise ProbeConfigError(f"no OpenPanel client id for environment {deploy_env!r}")
    return client_id


def _wait_for_counts(
    clickhouse_url: str, named_queries: tuple[tuple[str, str], ...]
) -> dict[str, int]:
    """Wait concurrently within one deadline across one or more ClickHouse queries."""
    deadline = time.monotonic() + float(
        _getenv("OBS_ROUNDTRIP_QUERY_WAIT_SECONDS", str(DEFAULT_QUERY_WAIT_SECONDS))
        or str(DEFAULT_QUERY_WAIT_SECONDS)
    )
    poll_seconds = float(DEFAULT_QUERY_POLL_SECONDS)
    counts = {name: 0 for name, _ in named_queries}
    while True:
        pending: list[str] = []
        for name, query in named_queries:
            if counts[name] <= 0:
                counts[name] = _clickhouse_count(clickhouse_url, query)
                if counts[name] <= 0:
                    pending.append(name)
        if not pending:
            return counts
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"round-trip nonce not observed for {', '.join(pending)}; counts={counts}"
            )
        remaining = max(0.0, deadline - time.monotonic())
        time.sleep(max(0.1, min(poll_seconds, remaining)))


def _wait_for_count(clickhouse_url: str, query: str) -> int:
    return _wait_for_counts(clickhouse_url, (("signal", query),))["signal"]


def _clickhouse_count(base_url: str, query: str) -> int:
    body = _clickhouse_query(_normalize_url(base_url), query).strip()
    if not body:
        return 0
    first = body.splitlines()[0].strip()
    try:
        return int(first)
    except ValueError as exc:
        raise RuntimeError(
            f"unexpected ClickHouse count response: {body[:200]!r}"
        ) from exc


def _post_json(
    url: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> Any:
    body = json.dumps(payload).encode("utf-8")
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    request = urllib.request.Request(
        _normalize_url(url),
        data=body,
        headers=request_headers,
        method="POST",
    )
    with urllib.request.urlopen(  # noqa: S310 - internal Docker-network probe URL.
        request,
        timeout=timeout,
    ) as response:
        response_body = response.read().decode("utf-8", errors="replace")
    if not response_body:
        return {}
    try:
        return json.loads(response_body)
    except json.JSONDecodeError:
        return {"raw": response_body}


def _http_get_no_redirect(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    opener = urllib.request.build_opener(_NoRedirect())
    request = urllib.request.Request(
        _normalize_url(url),
        headers=headers or {},
        method="GET",
    )
    try:
        with opener.open(request, timeout=timeout) as response:  # noqa: S310
            return (
                int(response.status),
                dict(response.headers.items()),
                response.read().decode("utf-8", errors="replace"),
            )
    except urllib.error.HTTPError as err:
        return (
            int(err.code),
            dict(err.headers.items()) if err.headers else {},
            err.read().decode("utf-8", errors="replace") if err.fp else "",
        )


def _normalize_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if not parsed.scheme or not parsed.netloc:
        raise ProbeConfigError(f"invalid URL: {base_url!r}")
    return base_url


def _ch_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _deploy_env() -> str:
    """The environment this round-trip writes to, from the one resolver (#1208).

    A missing or unknown environment is a configuration error. The round-trip tested
    nothing, so it exits EX_CONFIG and the runner keeps it out of the failing stream."""
    try:
        return resolve_probe_environment("OBS_ROUNDTRIP_ENV", environ=_SCOPED_ENV.get())
    except ValueError as exc:
        raise ProbeConfigError(str(exc)) from exc


def _due(state: dict, backend: str, now: float, interval_seconds: int) -> bool:
    last_success = float(state.get(backend, {}).get("last_success_at") or 0)
    return last_success <= 0 or now - last_success >= max(1, interval_seconds)


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")


def _load_env_file(
    path: Path,
    *,
    target: MutableMapping[str, str] | None = None,
    overwrite: bool = False,
) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    dest: MutableMapping[str, str] = os.environ if target is None else target
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        clean_key = key.strip()
        clean_val = _unquote(value.strip())
        if overwrite:
            if clean_val:
                dest[clean_key] = clean_val
        else:
            dest.setdefault(clean_key, clean_val)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _print_result(result: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, sort_keys=True))
        return
    detail = " ".join(f"{key}={value}" for key, value in result.items())
    print(detail)


if __name__ == "__main__":
    raise SystemExit(main())
