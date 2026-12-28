"""Host and container pressure facts, sent to SigNoz as OTLP metrics (#2545).

The production probe runner reads them once per round (60 s) on the path it already
has: the kernel pressure files (`/proc/pressure/*`, one set for the whole host),
the cgroup files of the containers in ``MEASURED_CONTAINERS``, and the OTLP/HTTP metrics port of
the shared collector. They are facts, not alerts (ops.observability.md section 4.5b):
a failed read or a failed send never fails a probe round and pages nobody.

Pure stdlib except the Docker socket call, which uses ``httpx`` as the breakdown
watcher does. The cgroup files are read from ``INFRA_HOST_CGROUP_ROOT``
(``system.slice`` of the host, mounted read-only by ``platform/12.alerting/compose.yaml``).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

DEFAULT_OTLP_METRICS_URL = "http://platform-signoz-otel-collector:4318/v1/metrics"
DEFAULT_CGROUP_ROOT = "/host-cgroup"
DEFAULT_DOCKER_SOCK = "/var/run/docker.sock"
SERVICE_NAME = "infra2-probe-runner"
SCOPE_NAME = "infra2.host_pressure"

PSI_RESOURCES = ("cpu", "io", "memory")
#: The containers that get a per-container series. Every other container stays unread.
#: The two App stacks and the shared Postgres, each with its ``-staging`` twin.
MEASURED_CONTAINERS: tuple[str, ...] = tuple(
    f"{name}{suffix}"
    for name in (
        "finance_report-backend",
        "finance_report-frontend",
        "finance_report-prefect-worker",
        "finance_report-postgres",
        "finance_report-redis",
        "truealpha-web",
        "truealpha-llm",
        "truealpha-dagster-code-server",
        "truealpha-dagster-daemon",
        "truealpha-postgres",
        "platform-postgres",
    )
    for suffix in ("", "-staging")
)

_PSI_KEY = re.compile(r"^(cpu|io|memory)_psi_(some|full)_(avg60|avg300|total)$")
_IO_METRICS = {
    "io_read_bytes": "container.io.read_bytes",
    "io_write_bytes": "container.io.write_bytes",
}
# The start time of every cumulative sum is the start of this process. A recreated container
# resets its own counters while this stays: a reader treats the decrease as a reset.
_START_NS = time.time_ns()


def parse_psi(text: str) -> dict[str, dict[str, float | int]]:
    """``{"some": {"avg60": .., "avg300": .., "total": ..}, "full": {...}}`` from a PSI file."""
    result: dict[str, dict[str, float | int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in ("some", "full"):
            continue
        fields = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
        try:
            result[parts[0]] = {
                "avg60": float(fields["avg60"]),
                "avg300": float(fields["avg300"]),
                "total": int(fields["total"]),
            }
        except (KeyError, ValueError):
            continue
    return result


def psi_facts(resource: str, text: str) -> dict[str, float | int]:
    """Flat facts ``<resource>_psi_<some|full>_<avg60|avg300|total>`` of one PSI file."""
    return {
        f"{resource}_psi_{kind}_{field}": value
        for kind, fields in parse_psi(text).items()
        for field, value in fields.items()
    }


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _stat_value(text: str, key: str) -> int | None:
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        if name == key and value.strip().isdigit():
            return int(value)
    return None


def _io_bytes(text: str) -> tuple[int, int]:
    """Sum ``rbytes`` and ``wbytes`` over the devices of a cgroup ``io.stat``."""
    read = write = 0
    for line in text.splitlines():
        for field in line.split()[1:]:
            key, _, value = field.partition("=")
            if key == "rbytes" and value.isdigit():
                read += int(value)
            elif key == "wbytes" and value.isdigit():
                write += int(value)
    return read, write


def container_ids(sock: str = DEFAULT_DOCKER_SOCK) -> dict[str, str]:
    """``{name: full id}`` of the running measured containers, from the read-only socket."""
    import httpx

    transport = httpx.HTTPTransport(uds=sock)
    with httpx.Client(transport=transport, base_url="http://docker", timeout=5.0) as c:
        response = c.get("/containers/json")
        response.raise_for_status()
        return ids_from_rows(response.json())


def ids_from_rows(rows: list[dict]) -> dict[str, str]:
    """``{name: id}`` of the measured containers in a Docker ``/containers/json`` reply."""
    ids: dict[str, str] = {}
    for row in rows:
        for name in row.get("Names", []):
            if name.lstrip("/") in MEASURED_CONTAINERS:
                ids[name.lstrip("/")] = row["Id"]
    return ids


def read_container_facts(
    cgroup_root: Path, ids: Mapping[str, str]
) -> tuple[dict[str, dict[str, float | int]], list[str]]:
    """Facts of each measured container, and the entries that could not be read.

    An entry is ``<name>:not-running``, ``<name>:cgroup`` (no ``cpu.stat``) or
    ``<name>:<file>`` for one missing file of a container that is otherwise readable."""
    facts: dict[str, dict[str, float | int]] = {}
    unreadable: list[str] = []
    for name in MEASURED_CONTAINERS:
        container_id = ids.get(name)
        if container_id is None:
            unreadable.append(f"{name}:not-running")
            continue
        scope = cgroup_root / f"docker-{container_id}.scope"
        usage = _stat_value(_read(scope / "cpu.stat") or "", "usage_usec")
        if usage is None:
            unreadable.append(f"{name}:cgroup")
            continue
        one: dict[str, float | int] = {"cpu_usage_us": usage}
        for resource in PSI_RESOURCES:
            text = _read(scope / f"{resource}.pressure")
            if text is None:
                unreadable.append(f"{name}:{resource}.pressure")
            else:
                one.update(psi_facts(resource, text))
        io_text = _read(scope / "io.stat")
        if io_text is None:
            unreadable.append(f"{name}:io.stat")
        else:
            one["io_read_bytes"], one["io_write_bytes"] = _io_bytes(io_text)
        memory = (_read(scope / "memory.current") or "").strip()
        if memory.isdigit():
            one["memory_current_bytes"] = int(memory)
        else:
            unreadable.append(f"{name}:memory.current")
        facts[name] = one
    return facts, unreadable


def _attrs(**values: str) -> list[dict]:
    return [
        {"key": key.replace("_", "."), "value": {"stringValue": value}}
        for key, value in values.items()
    ]


def _point(attributes: list[dict], now_ns: int, value: float | int) -> dict:
    point: dict = {"attributes": attributes, "timeUnixNano": str(now_ns)}
    if isinstance(value, float):
        point["asDouble"] = value
    else:
        point["asInt"] = str(value)
    return point


class _Env:
    """The data points of one ``deployment.environment.name``, grouped by metric."""

    def __init__(self) -> None:
        self.sums: dict[str, tuple[str, list[dict]]] = {}
        self.gauges: dict[str, tuple[str, list[dict]]] = {}

    def add(self, kind: str, name: str, unit: str, point: dict) -> None:
        target = self.sums if kind == "sum" else self.gauges
        target.setdefault(name, (unit, []))[1].append(point)


def _add_facts(
    env: _Env,
    facts: Mapping[str, float | int],
    *,
    now_ns: int,
    scope: str,
    container: str | None,
) -> None:
    extra = _attrs(container_name=container) if container else []
    for key, value in sorted(facts.items()):
        match = _PSI_KEY.match(key)
        if match:
            resource, kind, field = match.groups()
            attributes = (
                _attrs(
                    pressure_scope=scope, pressure_resource=resource, pressure_kind=kind
                )
                + extra
            )
            if field == "total":
                env.add(
                    "sum",
                    "pressure.stall.total",
                    "us",
                    _point(attributes, now_ns, int(value)),
                )
            else:
                env.add(
                    "gauge",
                    f"pressure.stall.{field}",
                    "%",
                    _point(attributes, now_ns, float(value)),
                )
        elif container and key == "cpu_usage_us":
            env.add("sum", "container.cpu.usage", "us", _point(extra, now_ns, value))
        elif container and key in _IO_METRICS:
            env.add("sum", _IO_METRICS[key], "By", _point(extra, now_ns, value))
        elif container and key == "memory_current_bytes":
            env.add(
                "gauge", "container.memory.current", "By", _point(extra, now_ns, value)
            )


def environment_of(container_name: str) -> str:
    return "staging" if container_name.endswith("-staging") else "production"


def build_payload(
    host_facts: Mapping[str, float | int],
    container_facts: Mapping[str, Mapping[str, float | int]],
    *,
    now_ns: int,
    start_ns: int = _START_NS,
) -> dict:
    by_env: dict[str, _Env] = {"host": _Env()}
    _add_facts(by_env["host"], host_facts, now_ns=now_ns, scope="host", container=None)
    for name, facts in sorted(container_facts.items()):
        env = by_env.setdefault(environment_of(name), _Env())
        _add_facts(env, facts, now_ns=now_ns, scope="container", container=name)
    resource_metrics = []
    for env_name, data in sorted(by_env.items()):
        metrics = [
            {
                "name": name,
                "unit": unit,
                "sum": {
                    "aggregationTemporality": 2,
                    "isMonotonic": True,
                    "dataPoints": [
                        {**point, "startTimeUnixNano": str(start_ns)}
                        for point in points
                    ],
                },
            }
            for name, (unit, points) in sorted(data.sums.items())
        ] + [
            {"name": name, "unit": unit, "gauge": {"dataPoints": points}}
            for name, (unit, points) in sorted(data.gauges.items())
        ]
        if metrics:
            resource_metrics.append(
                {
                    "resource": {
                        "attributes": _attrs(
                            service_name=SERVICE_NAME,
                            deployment_environment_name=env_name,
                        )
                    },
                    "scopeMetrics": [
                        {"scope": {"name": SCOPE_NAME}, "metrics": metrics}
                    ],
                }
            )
    return {"resourceMetrics": resource_metrics}


def _post(url: str, payload: dict) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5.0) as response:  # noqa: S310 - the collector URL comes from the compose environment
        response.read()


def push_pressure(
    host_facts: Mapping[str, float | int],
    *,
    env: Mapping[str, str] | None = None,
    ids_fn: Callable[[], dict[str, str]] | None = None,
    post_fn: Callable[[str, dict], None] = _post,
    now_fn: Callable[[], float] = time.time,
) -> str:
    """Read the measured containers, send host and container facts, return one log fragment.

    Never raises: a fact that cannot be read or sent is named in the fragment, not paged."""
    environ = os.environ if env is None else env
    try:
        return _push(host_facts, environ, ids_fn, post_fn, now_fn)
    except Exception as exc:  # noqa: BLE001 - facts must not sink the probe round.
        return f"pressure NOT sent ({type(exc).__name__})"


def _metrics_url(environ: Mapping[str, str]) -> str:
    url = (environ.get("SIGNOZ_OTLP_METRICS_URL") or DEFAULT_OTLP_METRICS_URL).rstrip(
        "/"
    )
    return url if url.endswith("/v1/metrics") else f"{url}/v1/metrics"


def _push(
    host_facts: Mapping[str, float | int],
    environ: Mapping[str, str],
    ids_fn: Callable[[], dict[str, str]] | None,
    post_fn: Callable[[str, dict], None],
    now_fn: Callable[[], float],
) -> str:
    cgroup_root = Path(environ.get("INFRA_HOST_CGROUP_ROOT", DEFAULT_CGROUP_ROOT))
    url = _metrics_url(environ)
    unreadable: list[str] = []
    containers: dict[str, dict[str, float | int]] = {}
    try:
        ids = (
            ids_fn()
            if ids_fn
            else container_ids(environ.get("DOCKER_SOCK", DEFAULT_DOCKER_SOCK))
        )
        containers, unreadable = read_container_facts(cgroup_root, ids)
    except Exception as exc:  # noqa: BLE001 - facts must not sink the probe round.
        unreadable = [f"containers:{type(exc).__name__}"]
    payload = build_payload(host_facts, containers, now_ns=int(now_fn() * 1e9))
    try:
        post_fn(url, payload)
        sent = "sent"
    except Exception as exc:  # noqa: BLE001 - same.
        sent = f"NOT sent ({type(exc).__name__})"
    points = sum(
        len(metric.get("sum", metric.get("gauge", {})).get("dataPoints", []))
        for resource in payload["resourceMetrics"]
        for metric in resource["scopeMetrics"][0]["metrics"]
    )
    note = f"pressure {sent}, {points} points, containers {len(containers)}/{len(MEASURED_CONTAINERS)}"
    if unreadable:
        note += " unreadable: " + ", ".join(unreadable)
    return note
