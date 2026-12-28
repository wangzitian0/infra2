"""Host and container pressure facts as OTLP metrics (#2545)."""

from __future__ import annotations

import re
from pathlib import Path

from common.observability import host_pressure as hp

PG = hp.MEASURED_CONTAINERS


def _scope(
    root: Path, container_id: str, *, io: bool = True, memory: bool = True
) -> Path:
    scope = root / f"docker-{container_id}.scope"
    scope.mkdir(parents=True)
    (scope / "cpu.stat").write_text("usage_usec 5000\nuser_usec 3000\n")
    for resource, avg, total in (
        ("cpu", 1.0, 11),
        ("io", 2.0, 22),
        ("memory", 3.0, 33),
    ):
        (scope / f"{resource}.pressure").write_text(
            f"some avg10=9.00 avg60={avg} avg300={avg + 0.5} total={total}\n"
            f"full avg10=9.00 avg60=0.25 avg300=0.50 total={total - 1}\n"
        )
    if io:
        (scope / "io.stat").write_text(
            "8:0 rbytes=100 wbytes=200 rios=1 wios=2\n8:16 rbytes=1 wbytes=2 rios=0 wios=0\n"
        )
    if memory:
        (scope / "memory.current").write_text("123456\n")
    return scope


HOST_FACTS = {
    "cpu_psi_some_avg60": 4.5,
    "cpu_psi_some_avg300": 5.5,
    "cpu_psi_some_total": 1000,
    "io_psi_full_avg60": 0.5,
    "io_psi_full_total": 77,
    "zombie_count": 3,
}


def _series(payload: dict, env: str, metric: str) -> list[dict]:
    rows = []
    for resource in payload["resourceMetrics"]:
        attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in resource["resource"]["attributes"]
        }
        if attrs["deployment.environment.name"] != env:
            continue
        for item in resource["scopeMetrics"][0]["metrics"]:
            if item["name"] != metric:
                continue
            body = item.get("sum") or item["gauge"]
            for point in body["dataPoints"]:
                row = {a["key"]: a["value"]["stringValue"] for a in point["attributes"]}
                row["_value"] = point.get("asDouble", point.get("asInt"))
                rows.append(row)
    return rows


def test_parse_psi_keeps_avg60_avg300_and_total() -> None:
    parsed = hp.parse_psi(
        "some avg10=1.00 avg60=2.50 avg300=3.50 total=9\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    )
    assert parsed["some"] == {"avg60": 2.5, "avg300": 3.5, "total": 9}
    assert parsed["full"]["total"] == 0
    assert hp.parse_psi("garbage\nsome avg10=1 avg60=x avg300=1 total=1\n") == {}


def test_host_facts_become_host_series_without_a_container_label_and_zombies_are_not_metrics() -> (
    None
):
    payload = hp.build_payload(HOST_FACTS, {}, now_ns=10, start_ns=3)
    envs = {
        {a["key"]: a["value"]["stringValue"] for a in r["resource"]["attributes"]}[
            "deployment.environment.name"
        ]
        for r in payload["resourceMetrics"]
    }
    assert envs == {"host"}
    total = _series(payload, "host", "pressure.stall.total")
    assert {
        (r["pressure.resource"], r["pressure.kind"], r["_value"]) for r in total
    } == {
        ("cpu", "some", "1000"),
        ("io", "full", "77"),
    }
    assert all(
        r["pressure.scope"] == "host" and "container.name" not in r for r in total
    )
    avg60 = _series(payload, "host", "pressure.stall.avg60")
    assert {(r["pressure.resource"], r["_value"]) for r in avg60} == {
        ("cpu", 4.5),
        ("io", 0.5),
    }
    assert [r["_value"] for r in _series(payload, "host", "pressure.stall.avg300")] == [
        5.5
    ]
    assert "zombie" not in str(payload)


def test_sums_are_cumulative_monotonic_with_a_start_time() -> None:
    payload = hp.build_payload(HOST_FACTS, {}, now_ns=10, start_ns=3)
    sums = [
        m["sum"]
        for r in payload["resourceMetrics"]
        for m in r["scopeMetrics"][0]["metrics"]
        if "sum" in m
    ]
    assert sums and all(
        s["aggregationTemporality"] == 2 and s["isMonotonic"] is True for s in sums
    )
    assert all(p["startTimeUnixNano"] == "3" for s in sums for p in s["dataPoints"])


def test_the_measured_containers_are_read_and_split_by_environment(
    tmp_path: Path,
) -> None:
    ids = {name: f"id{n}" for n, name in enumerate(PG)}
    for container_id in ids.values():
        _scope(tmp_path, container_id)

    facts, unreadable = hp.read_container_facts(tmp_path, ids)

    assert unreadable == [] and sorted(facts) == sorted(PG)
    payload = hp.build_payload({}, facts, now_ns=10, start_ns=3)
    prod = _series(payload, "production", "pressure.stall.avg60")
    stag = _series(payload, "staging", "pressure.stall.avg60")
    assert {r["container.name"] for r in prod} == {
        n for n in PG if not n.endswith("-staging")
    }
    assert {r["container.name"] for r in stag} == {
        n for n in PG if n.endswith("-staging")
    }
    io_some = [
        r
        for r in stag
        if r["container.name"] == "truealpha-postgres-staging"
        and r["pressure.resource"] == "io"
        and r["pressure.kind"] == "some"
    ]
    assert [r["_value"] for r in io_some] == [2.0]
    assert [
        r["_value"]
        for r in _series(payload, "staging", "container.io.read_bytes")
        if r["container.name"] == "platform-postgres-staging"
    ] == ["101"]
    assert [
        r["_value"]
        for r in _series(payload, "staging", "container.io.write_bytes")
        if r["container.name"] == "platform-postgres-staging"
    ] == ["202"]
    assert {
        r["_value"] for r in _series(payload, "production", "container.memory.current")
    } == {"123456"}
    assert {
        r["_value"] for r in _series(payload, "production", "container.cpu.usage")
    } == {"5000"}


def test_unreadable_containers_and_files_are_named(tmp_path: Path) -> None:
    ids = {PG[0]: "a", PG[2]: "c", PG[3]: "d"}  # every other container is not running
    _scope(tmp_path, "a")
    _scope(tmp_path, "c", io=False, memory=False)
    # "d" has no cgroup directory at all (the mount is wrong).

    facts, unreadable = hp.read_container_facts(tmp_path, ids)

    assert sorted(facts) == sorted([PG[0], PG[2]])
    assert unreadable == [
        f"{PG[1]}:not-running",
        f"{PG[2]}:io.stat",
        f"{PG[2]}:memory.current",
        f"{PG[3]}:cgroup",
        *(f"{name}:not-running" for name in PG[4:]),
    ]


def test_push_pressure_sends_once_and_reports_what_it_sent(tmp_path: Path) -> None:
    ids = {name: f"id{n}" for n, name in enumerate(PG)}
    for container_id in ids.values():
        _scope(tmp_path, container_id)
    sent: list[tuple[str, dict]] = []

    note = hp.push_pressure(
        HOST_FACTS,
        env={
            "INFRA_HOST_CGROUP_ROOT": str(tmp_path),
            "SIGNOZ_OTLP_METRICS_URL": "http://collector/v1/metrics",
        },
        ids_fn=lambda: ids,
        post_fn=lambda url, body: sent.append((url, body)),
        now_fn=lambda: 100.0,
    )

    assert [url for url, _ in sent] == ["http://collector/v1/metrics"]
    assert (
        note.startswith("pressure sent, ")
        and f"containers {len(PG)}/{len(PG)}" in note
        and "unreadable" not in note
    )


def test_push_pressure_never_raises_and_says_when_nothing_was_read_or_sent(
    tmp_path: Path,
) -> None:
    def broken_ids() -> dict[str, str]:
        raise OSError("no docker socket")

    def broken_post(url: str, body: dict) -> None:
        raise OSError("collector down")

    note = hp.push_pressure(
        HOST_FACTS,
        env={"INFRA_HOST_CGROUP_ROOT": str(tmp_path)},
        ids_fn=broken_ids,
        post_fn=broken_post,
    )

    assert (
        "NOT sent (OSError)" in note
        and f"containers 0/{len(PG)}" in note
        and "containers:OSError" in note
    )


def test_the_alerting_compose_mounts_the_host_cgroup_read_only_for_the_probe_runner() -> (
    None
):
    text = (
        Path(__file__).resolve().parents[2] / "platform/12.alerting/compose.yaml"
    ).read_text()
    assert "/sys/fs/cgroup/system.slice:/host-cgroup:ro" in text


def test_container_ids_matches_docker_names_with_the_leading_slash() -> None:
    rows = [
        {"Id": "aaa", "Names": ["/platform-postgres"]},
        {"Id": "bbb", "Names": ["/truealpha-postgres-staging"]},
        {"Id": "ccc", "Names": ["/signoz-clickhouse"]},
    ]
    assert hp.ids_from_rows(rows) == {
        "platform-postgres": "aaa",
        "truealpha-postgres-staging": "bbb",
    }


def test_the_metrics_url_gets_its_path_when_the_variable_holds_a_base_url() -> None:
    assert (
        hp._metrics_url({"SIGNOZ_OTLP_METRICS_URL": "http://c:4318/"})
        == "http://c:4318/v1/metrics"
    )
    assert (
        hp._metrics_url({"SIGNOZ_OTLP_METRICS_URL": "http://c:4318/v1/metrics"})
        == "http://c:4318/v1/metrics"
    )
    assert hp._metrics_url({}) == hp.DEFAULT_OTLP_METRICS_URL


def test_every_app_container_is_measured_and_every_measured_one_exists() -> None:
    root = Path(__file__).resolve().parents[2]

    def declared(pattern: str) -> set[str]:
        return {
            name
            for path in root.glob(pattern)
            for name in re.findall(
                r"container_name:\s*(\S+?)\$\{ENV_SUFFIX\}", path.read_text()
            )
        }

    measured = {name.removesuffix("-staging") for name in PG}
    apps = declared("finance_report/*/*/compose.yaml") | declared(
        "truealpha/*/*/compose.yaml"
    )
    assert apps and apps <= measured <= apps | declared("platform/*/compose.yaml")
