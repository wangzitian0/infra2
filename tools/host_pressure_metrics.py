#!/usr/bin/env python3
"""Send host and container CPU, IO and memory pressure to SigNoz as OTLP metrics, every 15 s.

The host keeps no CPU history, so a red gate could not say whether the host or the Postgres
container was starved in its window. This reader answers that from the kernel's pressure stall
files (PSI): ``/proc/pressure/{cpu,io,memory}`` for the host and ``cpu.pressure``,
``io.pressure``, ``memory.pressure``, ``cpu.stat``, ``io.stat``, ``memory.current`` in the cgroup
of each container. It sends OTLP/HTTP JSON to the loopback port of the shared SigNoz collector,
the way ``auth_log_alert.sh`` sends its logs. Python standard library only; it prints no
environment value and no process command line.

Series per cycle (``--print`` shows one cycle without sending):

- ``pressure.stall.total`` (cumulative, microseconds) and ``pressure.stall.avg10`` (gauge, percent),
  attributes ``pressure.scope`` (host or container), ``pressure.resource`` (cpu, io, memory),
  ``pressure.kind`` (some, full) and, for a container, ``container.name``.
- ``container.cpu.usage`` (cumulative, microseconds) of every container.
- For the Postgres containers only: ``io`` and ``memory`` pressure, ``container.io.read_bytes``,
  ``container.io.write_bytes`` and ``container.memory.current``.

The resource attribute ``deployment.environment.name`` is ``staging`` for a container whose name
ends in ``-staging``, ``production`` for every other container (the shared platform services are
among them) and ``host`` for the host.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path

DEFAULT_OTLP_URL = "http://127.0.0.1:14318/v1/metrics"
DEFAULT_INTERVAL_SECONDS = 15.0
SERVICE_NAME = "infra2-host-pressure"
SCOPE_NAME = "infra2.host_pressure"

# The Postgres containers that also get io and memory pressure and io bytes.
POSTGRES_CONTAINERS: tuple[str, ...] = (
    "finance_report-postgres",
    "finance_report-postgres-staging",
    "truealpha-postgres",
    "truealpha-postgres-staging",
    "platform-postgres",
    "platform-postgres-staging",
)
ALL_RESOURCES = ("cpu", "io", "memory")
CPU_ONLY = ("cpu",)


def parse_pressure(text: str) -> dict[str, tuple[float, int]]:
    """Return ``{"some": (avg10, total_us), "full": (...)}`` from the text of a PSI file."""
    result: dict[str, tuple[float, int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in ("some", "full"):
            continue
        fields = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
        try:
            result[parts[0]] = (float(fields["avg10"]), int(fields["total"]))
        except (KeyError, ValueError):
            continue
    return result


def parse_cpu_usage_us(text: str) -> int | None:
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "usage_usec" and value.strip().isdigit():
            return int(value)
    return None


def parse_io_bytes(text: str) -> tuple[int, int]:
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


def environment_of(container_name: str) -> str:
    return "staging" if container_name.endswith("-staging") else "production"


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def list_containers(
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, str]:
    """Return ``{container name: full container id}`` of the running containers."""
    result = run(
        ["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker ps exited {result.returncode}")
    containers: dict[str, str] = {}
    for line in result.stdout.splitlines():
        container_id, _, name = line.strip().partition(" ")
        if container_id and name:
            containers[name.strip()] = container_id
    return containers


def container_cgroup(cgroup_root: Path, container_id: str) -> Path:
    return cgroup_root / "system.slice" / f"docker-{container_id}.scope"


def _attrs(**values: str) -> list[dict]:
    return [
        {"key": key.replace("_", "."), "value": {"stringValue": value}}
        for key, value in values.items()
    ]


def _stall_points(
    pressure: dict[str, tuple[float, int]],
    resource: str,
    scope: str,
    container: str | None,
    now_ns: int,
) -> tuple[list[dict], list[dict]]:
    totals: list[dict] = []
    gauges: list[dict] = []
    for kind, (avg10, total_us) in pressure.items():
        attributes = _attrs(
            pressure_scope=scope, pressure_resource=resource, pressure_kind=kind
        )
        if container:
            attributes += _attrs(container_name=container)
        totals.append(
            {
                "attributes": attributes,
                "timeUnixNano": str(now_ns),
                "asInt": str(total_us),
            }
        )
        gauges.append(
            {"attributes": attributes, "timeUnixNano": str(now_ns), "asDouble": avg10}
        )
    return totals, gauges


class _Collected:
    """Data points of one environment, grouped by metric name."""

    def __init__(self) -> None:
        self.sums: dict[str, tuple[str, list[dict]]] = {}
        self.gauges: dict[str, tuple[str, list[dict]]] = {}

    def add_sum(self, name: str, unit: str, points: Iterable[dict]) -> None:
        self.sums.setdefault(name, (unit, []))[1].extend(points)

    def add_gauge(self, name: str, unit: str, points: Iterable[dict]) -> None:
        self.gauges.setdefault(name, (unit, []))[1].extend(points)


def collect(
    *,
    proc_pressure: Path,
    cgroup_root: Path,
    containers: dict[str, str],
    now_ns: int,
) -> tuple[dict[str, _Collected], list[str]]:
    """Read every source once. Returns the data by environment and the names that could not be read."""
    by_env: dict[str, _Collected] = {}
    missing: list[str] = []

    host = by_env.setdefault("host", _Collected())
    for resource in ALL_RESOURCES:
        text = _read(proc_pressure / resource)
        if text is None:
            missing.append(f"host:{resource}")
            continue
        totals, gauges = _stall_points(
            parse_pressure(text), resource, "host", None, now_ns
        )
        host.add_sum("pressure.stall.total", "us", totals)
        host.add_gauge("pressure.stall.avg10", "%", gauges)

    for name, container_id in sorted(containers.items()):
        scope = container_cgroup(cgroup_root, container_id)
        env = by_env.setdefault(environment_of(name), _Collected())
        is_postgres = name in POSTGRES_CONTAINERS
        usage = parse_cpu_usage_us(_read(scope / "cpu.stat") or "")
        if usage is None:
            missing.append(f"{name}:cgroup")
            continue
        env.add_sum(
            "container.cpu.usage",
            "us",
            [
                {
                    "attributes": _attrs(container_name=name),
                    "timeUnixNano": str(now_ns),
                    "asInt": str(usage),
                }
            ],
        )
        for resource in ALL_RESOURCES if is_postgres else CPU_ONLY:
            text = _read(scope / f"{resource}.pressure")
            if text is None:
                missing.append(f"{name}:{resource}")
                continue
            totals, gauges = _stall_points(
                parse_pressure(text), resource, "container", name, now_ns
            )
            env.add_sum("pressure.stall.total", "us", totals)
            env.add_gauge("pressure.stall.avg10", "%", gauges)
        if is_postgres:
            io_text = _read(scope / "io.stat")
            if io_text is not None:
                read_bytes, write_bytes = parse_io_bytes(io_text)
                for metric, value in (
                    ("container.io.read_bytes", read_bytes),
                    ("container.io.write_bytes", write_bytes),
                ):
                    env.add_sum(
                        metric,
                        "By",
                        [
                            {
                                "attributes": _attrs(container_name=name),
                                "timeUnixNano": str(now_ns),
                                "asInt": str(value),
                            }
                        ],
                    )
            else:
                missing.append(f"{name}:io.stat")
            memory = _read(scope / "memory.current")
            if memory is None or not memory.strip().isdigit():
                missing.append(f"{name}:memory.current")
            else:
                env.add_gauge(
                    "container.memory.current",
                    "By",
                    [
                        {
                            "attributes": _attrs(container_name=name),
                            "timeUnixNano": str(now_ns),
                            "asInt": memory.strip(),
                        }
                    ],
                )
    return by_env, missing


def build_payload(
    by_env: dict[str, _Collected], *, host_name: str, start_ns: int
) -> dict:
    resource_metrics = []
    for env, data in sorted(by_env.items()):
        metrics = []
        for name, (unit, points) in sorted(data.sums.items()):
            metrics.append(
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
            )
        for name, (unit, points) in sorted(data.gauges.items()):
            metrics.append(
                {"name": name, "unit": unit, "gauge": {"dataPoints": points}}
            )
        if not metrics:
            continue
        resource_metrics.append(
            {
                "resource": {
                    "attributes": _attrs(
                        service_name=SERVICE_NAME,
                        host_name=host_name,
                        deployment_environment_name=env,
                    )
                },
                "scopeMetrics": [{"scope": {"name": SCOPE_NAME}, "metrics": metrics}],
            }
        )
    return {"resourceMetrics": resource_metrics}


def post(url: str, payload: dict, timeout: float = 5.0) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - loopback URL from the environment
        response.read()


def run_cycle(
    *,
    url: str | None,
    proc_pressure: Path,
    cgroup_root: Path,
    start_ns: int,
    list_fn: Callable[[], dict[str, str]] = list_containers,
    now_fn: Callable[[], float] = time.time,
    post_fn: Callable[[str, dict], None] = post,
    warn_fn: Callable[[list[str]], None] | None = None,
) -> tuple[dict, list[str]]:
    """Collect once and send when ``url`` is set. Returns the payload and the unreadable names.

    ``warn_fn`` gets the unreadable names before the send, so a failed send does not hide them.
    """
    containers = list_fn()
    by_env, missing = collect(
        proc_pressure=proc_pressure,
        cgroup_root=cgroup_root,
        containers=containers,
        now_ns=int(now_fn() * 1_000_000_000),
    )
    for name in POSTGRES_CONTAINERS:
        if name not in containers:
            missing.append(f"{name}:not-running")
    payload = build_payload(by_env, host_name=socket.gethostname(), start_ns=start_ns)
    if missing and warn_fn:
        warn_fn(missing)
    if url:
        post_fn(url, payload)
    return payload, missing


def postgres_problems(missing: list[str]) -> list[str]:
    """The unreadable entries that belong to one of the named Postgres containers."""
    return [item for item in missing if item.partition(":")[0] in POSTGRES_CONTAINERS]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--once", action="store_true", help="send one cycle and exit")
    parser.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="print one cycle as JSON, send nothing",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="read every source once, send nothing, exit 1 when a named Postgres container is not fully readable",
    )
    args = parser.parse_args(argv)

    url = os.environ.get("INFRA2_OTEL_METRICS_URL", DEFAULT_OTLP_URL)
    interval = float(
        os.environ.get("INFRA2_PRESSURE_INTERVAL", DEFAULT_INTERVAL_SECONDS)
    )
    proc_pressure = Path(os.environ.get("INFRA2_PROC_PRESSURE", "/proc/pressure"))
    cgroup_root = Path(os.environ.get("INFRA2_CGROUP_ROOT", "/sys/fs/cgroup"))
    start_ns = int(time.time() * 1_000_000_000)

    if args.check:
        _, missing = run_cycle(
            url=None,
            proc_pressure=proc_pressure,
            cgroup_root=cgroup_root,
            start_ns=start_ns,
        )
        host_missing = [item for item in missing if item.startswith("host:")]
        problems = postgres_problems(missing) + host_missing
        if problems:
            print("unreadable: " + ", ".join(problems), file=sys.stderr)
            return 1
        print("host pressure reader can read the host and the Postgres containers")
        return 0

    if args.print_only:
        payload, missing = run_cycle(
            url=None,
            proc_pressure=proc_pressure,
            cgroup_root=cgroup_root,
            start_ns=start_ns,
        )
        print(json.dumps(payload))
        if missing:
            print("unreadable: " + ", ".join(missing), file=sys.stderr)
        return 0

    failures = 0
    while True:
        started = time.monotonic()
        try:
            run_cycle(
                url=url,
                proc_pressure=proc_pressure,
                cgroup_root=cgroup_root,
                start_ns=start_ns,
                warn_fn=lambda names: print(
                    "host_pressure: unreadable: " + ", ".join(names),
                    file=sys.stderr,
                    flush=True,
                ),
            )
            failures = 0
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.TimeoutExpired,
        ) as exc:
            failures += 1
            print(
                f"host_pressure: cycle failed ({type(exc).__name__}), failures in a row: {failures}",
                file=sys.stderr,
                flush=True,
            )
        if args.once:
            return 1 if failures else 0
        time.sleep(max(1.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
