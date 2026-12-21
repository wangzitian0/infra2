"""The host pressure reader turns kernel pressure files into OTLP metrics (fake /proc and cgroup tree)."""

from __future__ import annotations

import json
from pathlib import Path

from tools import host_pressure_metrics as hpm

PSI = "some avg10={a:.2f} avg60=0.10 avg300=0.05 total={t}\nfull avg10=0.00 avg60=0.00 avg300=0.00 total={f}\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _fake_host(tmp_path: Path, containers: dict[str, str]) -> tuple[Path, Path]:
    proc = tmp_path / "proc_pressure"
    for index, resource in enumerate(("cpu", "io", "memory")):
        _write(
            proc / resource,
            PSI.format(a=index + 1.5, t=1000 * (index + 1), f=10 * index),
        )
    cgroup = tmp_path / "cgroup"
    for name, container_id in containers.items():
        scope = cgroup / "system.slice" / f"docker-{container_id}.scope"
        _write(scope / "cpu.stat", "usage_usec 4242\nuser_usec 1\n")
        for resource in ("cpu", "io", "memory"):
            _write(scope / f"{resource}.pressure", PSI.format(a=7.25, t=555, f=5))
        _write(
            scope / "io.stat",
            "253:0 rbytes=100 wbytes=200 rios=1 wios=2\n8:0 rbytes=1 wbytes=2\n",
        )
        _write(scope / "memory.current", "123456\n")
    return proc, cgroup


def _points(payload: dict, env: str, metric: str) -> list[dict]:
    for resource in payload["resourceMetrics"]:
        attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in resource["resource"]["attributes"]
        }
        if attrs["deployment.environment.name"] != env:
            continue
        for item in resource["scopeMetrics"][0]["metrics"]:
            if item["name"] == metric:
                body = item.get("sum") or item["gauge"]
                return [
                    {
                        **{
                            a["key"]: a["value"]["stringValue"] for a in p["attributes"]
                        },
                        "_value": p.get("asInt", p.get("asDouble")),
                    }
                    for p in body["dataPoints"]
                ]
    return []


def test_parse_pressure_reads_some_and_full() -> None:
    parsed = hpm.parse_pressure(PSI.format(a=1.25, t=99, f=7))
    assert parsed == {"some": (1.25, 99), "full": (0.0, 7)}
    assert hpm.parse_pressure("garbage\nsome avg10=x total=1\n") == {}


def test_parse_io_bytes_sums_all_devices() -> None:
    assert hpm.parse_io_bytes(
        "253:0 rbytes=100 wbytes=200 rios=1\n8:0 rbytes=1 wbytes=2\n"
    ) == (101, 202)


def test_cycle_answers_host_and_postgres_pressure_by_name(tmp_path: Path) -> None:
    containers = {
        name: f"id{n}"
        for n, name in enumerate(
            (
                *hpm.POSTGRES_CONTAINERS,
                "finance_report-backend-staging",
                "platform-signoz",
            )
        )
    }
    proc, cgroup = _fake_host(tmp_path, containers)
    sent: list[tuple[str, dict]] = []

    payload, missing = hpm.run_cycle(
        url="http://127.0.0.1:14318/v1/metrics",
        proc_pressure=proc,
        cgroup_root=cgroup,
        start_ns=1,
        list_fn=lambda: containers,
        now_fn=lambda: 1_700_000_000.0,
        post_fn=lambda url, body: sent.append((url, body)),
    )

    assert missing == []
    assert sent == [("http://127.0.0.1:14318/v1/metrics", payload)]
    json.dumps(payload)  # serializable

    host = _points(payload, "host", "pressure.stall.total")
    assert {(p["pressure.resource"], p["pressure.kind"]) for p in host} == {
        (r, k) for r in ("cpu", "io", "memory") for k in ("some", "full")
    }
    assert all(
        p["pressure.scope"] == "host" and "container.name" not in p for p in host
    )

    pg_staging = [
        p
        for p in _points(payload, "staging", "pressure.stall.total")
        if p.get("container.name") == "finance_report-postgres-staging"
    ]
    assert {p["pressure.resource"] for p in pg_staging} == {"cpu", "io", "memory"}
    pg_prod = _points(payload, "production", "pressure.stall.avg10")
    assert any(
        p.get("container.name") == "truealpha-postgres"
        and p["pressure.resource"] == "io"
        for p in pg_prod
    )

    # An app container gets cpu pressure and cpu usage only.
    app = [
        p
        for p in _points(payload, "staging", "pressure.stall.total")
        if p.get("container.name") == "finance_report-backend-staging"
    ]
    assert {p["pressure.resource"] for p in app} == {"cpu"}
    assert any(
        p.get("container.name") == "finance_report-backend-staging"
        for p in _points(payload, "staging", "container.cpu.usage")
    )
    # An unsuffixed name belongs to the production resource, which includes shared platform services.
    assert any(
        p.get("container.name") == "platform-signoz"
        for p in _points(payload, "production", "container.cpu.usage")
    )

    reads = _points(payload, "production", "container.io.read_bytes")
    assert {p["_value"] for p in reads} == {"101"}
    assert {
        p["_value"] for p in _points(payload, "staging", "container.memory.current")
    } == {"123456"}


def test_cycle_names_a_postgres_container_that_does_not_run(tmp_path: Path) -> None:
    containers = {
        name: f"id{n}"
        for n, name in enumerate(hpm.POSTGRES_CONTAINERS)
        if name != "platform-postgres"
    }
    proc, cgroup = _fake_host(tmp_path, containers)

    _, missing = hpm.run_cycle(
        url=None,
        proc_pressure=proc,
        cgroup_root=cgroup,
        start_ns=1,
        list_fn=lambda: containers,
        now_fn=lambda: 1.0,
    )

    assert missing == ["platform-postgres:not-running"]


def test_cycle_skips_a_container_without_a_cgroup(tmp_path: Path) -> None:
    proc, cgroup = _fake_host(tmp_path, {})
    _, missing = hpm.run_cycle(
        url=None,
        proc_pressure=proc,
        cgroup_root=cgroup,
        start_ns=1,
        list_fn=lambda: {"gone-app": "nope"},
        now_fn=lambda: 1.0,
    )
    assert "gone-app:cgroup" in missing


def test_sum_metrics_are_cumulative_monotonic_with_a_start_time_and_keep_avg10_and_total_apart(
    tmp_path: Path,
) -> None:
    containers = {"finance_report-postgres-staging": "idpg"}
    proc, cgroup = _fake_host(tmp_path, containers)
    payload, _ = hpm.run_cycle(
        url=None,
        proc_pressure=proc,
        cgroup_root=cgroup,
        start_ns=77,
        list_fn=lambda: containers,
        now_fn=lambda: 5.0,
    )
    sums = [
        metric["sum"]
        for resource in payload["resourceMetrics"]
        for metric in resource["scopeMetrics"][0]["metrics"]
        if "sum" in metric
    ]
    assert sums
    for body in sums:
        assert body["aggregationTemporality"] == 2 and body["isMonotonic"] is True
        assert all(point["startTimeUnixNano"] == "77" for point in body["dataPoints"])
    host_cpu_total = [
        p
        for p in _points(payload, "host", "pressure.stall.total")
        if p["pressure.resource"] == "cpu"
    ]
    host_cpu_avg = [
        p
        for p in _points(payload, "host", "pressure.stall.avg10")
        if p["pressure.resource"] == "cpu"
    ]
    # The fake host file has cpu: some avg10=1.50 total=1000, full total=0.
    assert {(p["pressure.kind"], p["_value"]) for p in host_cpu_total} == {
        ("some", "1000"),
        ("full", "0"),
    }
    assert {(p["pressure.kind"], p["_value"]) for p in host_cpu_avg} == {
        ("some", 1.5),
        ("full", 0.0),
    }
    attrs = {
        a["key"]: a["value"]["stringValue"]
        for a in payload["resourceMetrics"][0]["resource"]["attributes"]
    }
    assert attrs["service.name"] == hpm.SERVICE_NAME and "host.name" in attrs


def test_a_postgres_container_without_io_stat_or_memory_current_is_named(
    tmp_path: Path,
) -> None:
    containers = {name: f"id{n}" for n, name in enumerate(hpm.POSTGRES_CONTAINERS)}
    proc, cgroup = _fake_host(tmp_path, containers)
    scope = cgroup / "system.slice" / "docker-id2.scope"
    (scope / "io.stat").unlink()
    (scope / "memory.current").unlink()

    _, missing = hpm.run_cycle(
        url=None,
        proc_pressure=proc,
        cgroup_root=cgroup,
        start_ns=1,
        list_fn=lambda: containers,
        now_fn=lambda: 1.0,
    )

    assert missing == [
        "truealpha-postgres:io.stat",
        "truealpha-postgres:memory.current",
    ]
    assert hpm.postgres_problems(missing + ["gone-app:cgroup", "host:io"]) == missing


def test_unreadable_names_are_reported_before_the_send_even_when_the_send_fails(
    tmp_path: Path,
) -> None:
    containers = {"gone-app": "nope"}
    proc, cgroup = _fake_host(tmp_path, {})
    warned: list[list[str]] = []

    def failing_post(url: str, body: dict) -> None:
        raise OSError("collector down")

    try:
        hpm.run_cycle(
            url="http://127.0.0.1:14318/v1/metrics",
            proc_pressure=proc,
            cgroup_root=cgroup,
            start_ns=1,
            list_fn=lambda: containers,
            now_fn=lambda: 1.0,
            post_fn=failing_post,
            warn_fn=warned.append,
        )
    except OSError:
        pass

    assert warned and "gone-app:cgroup" in warned[0]
