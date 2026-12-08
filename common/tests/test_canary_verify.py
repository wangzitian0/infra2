"""Unit tests for Canary Todo 4-pillar verification tool."""

from __future__ import annotations

import json
import shlex
import subprocess
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from common.observability import local_ledger, signoz_queries
from common.tests.ambient_env import clear_telemetry_env
from common.observability.canary_verify import (
    CanaryRealityReport,
    PillarResult,
    _evaluate_freshness,
    _probe_public_summary_sso as REAL_SSO_PROBE,
    _resolve_locked_sdk_version,
    _resolve_ssh_credentials,
    main,
    verify_canary,
)


FIXED_NOW = datetime(2026, 10, 12, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """These tests run on fakes; no test may reach a real host (#2194).

    `test_verify_canary_resolves_primary_slot_from_release_ref_not_ahead_checkout` sent the
    SSO probe to the production domain, and a hosted runner timed out after 5 s. The
    public-SSO probe answers 302 here; `test_the_sso_probe_*` test its own verdict. The
    real probe runs in `canary_verify` against the deployed environment.
    """
    import socket

    import common.observability.canary_verify as cv

    def refuse(address, *_args, **_kwargs):
        raise AssertionError(f"a unit test opened a network connection to {address}")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(
        cv, "_probe_public_summary_sso", lambda _domain, timeout=5.0: (True, 302)
    )
    # `git ls-remote` of the production markers ran 58 times per run of this file and
    # read the live marker on GitHub. None is the offline answer that the function
    # defines for unit tests: the callers then read the local tags. A test whose name
    # contains `remote_production_marker` builds a local origin and keeps the real read.
    if "remote_production_marker" in request.node.name:
        return
    from common.deploy import release_markers

    monkeypatch.setattr(release_markers, "remote_production_marker", lambda **_k: None)
    # Production then served the newest local `production/*` tag, which a shallow CI
    # checkout does not have: the expected SDK was empty on CI and set on a laptop.
    # Production of this repository serves HEAD here; a test that passes its own
    # `repo_root` of another repository, or patches this function, keeps its own answer.
    real_served = cv._resolve_served_release_ref
    this_repo = Path(cv.__file__).resolve().parents[2]

    def served(*, environment="production", repo_root=None, runner=subprocess.run):
        own = repo_root is None or Path(repo_root).resolve() == this_repo
        if own:
            return "HEAD"
        return real_served(environment=environment, repo_root=repo_root, runner=runner)

    monkeypatch.setattr(cv, "_resolve_served_release_ref", served)


#: The /health document of the bridge since #1209: the `infra2_sdk.fastapi.init_service`
#: report. `test_alert_bridge_accepts_the_health_body_the_alerting_app_serves` proves that
#: the real app serves this shape.
BRIDGE_HEALTHY = json.dumps(
    {
        "status": "healthy",
        "checks": {
            "database": {
                "status": "present",
                "detail": "delivery config valid",
                "duration_ms": 0.03,
                "required": True,
            }
        },
        "reasons": [],
        "service": "platform-alerting",
    }
)


def _relative_ts(offset_seconds: float, now: datetime) -> str:
    """Return a timestamp string `offset_seconds` before the injected `now`."""
    target = now - timedelta(seconds=offset_seconds)
    return target.strftime("%Y-%m-%d %H:%M:%S")


DEFAULT_LEDGER_LINE = (
    '{"day": "2026-10-12", "runs": 10, "signal": {"ok": 10, "fail": 0}}'
)
HEALTHY_STATUS_LINE = '{"ok": true, "failed": []}'


def _canned_stdout(
    *,
    traces: str,
    logs: str,
    bridge: str = BRIDGE_HEALTHY,
    feishu: str = '{"status": "ok", "reachable": true, "mode": "feishu_app"}',
    canary_metrics: str | None = None,
    ledger: str = DEFAULT_LEDGER_LINE,
    status: str = HEALTHY_STATUS_LINE,
    sdk: str | None = None,
    environment: str = "production",
    container_started_at: str | None = None,
) -> str:
    sdk_version = (
        sdk if sdk is not None else _resolve_locked_sdk_version(environment=environment)
    )
    metrics_line = canary_metrics or f"6\t6\t{_relative_ts(30, now=FIXED_NOW)}"
    started_section = (
        f"=== CONTAINER_STARTED_AT ===\n{container_started_at}\n"
        if container_started_at is not None
        else ""
    )
    return (
        "=== STATUS ===\n"
        f"{status}\n"
        "=== SDK ===\n"
        f"{sdk_version}\n"
        "=== TRACES ===\n"
        f"{traces}\n"
        "=== LOGS ===\n"
        f"{logs}\n"
        "=== LEDGER ===\n"
        f"{ledger}\n"
        "=== CANARY_METRICS ===\n"
        f"{metrics_line}\n"
        f"{started_section}"
        "=== ALERT_BRIDGE ===\n"
        f"{bridge}\n"
        "=== ALERT_BRIDGE_FEISHU ===\n"
        f"{feishu}\n"
        "=== LLM_SUMMARY ===\n"
        '{"status": "pass", "input_tokens": 120, "output_tokens": 35}\n'
        "=== LLM_SUMMARY_STREAM ===\n"
        'event: meta\ndata: {"model": "glm-5.3-flash"}\n'
        'event: delta\ndata: {"text": "Summary ok"}\n'
        'event: done\ndata: {"input_tokens": 120, "output_tokens": 35}\n'
        "=== GEN_AI_SPANS ===\n"
        "1\t1\t2\t0\t1\n"
        "=== GEN_AI_METRICS ===\n"
        "2\t2\n"
        "=== WORKER ===\n"
        '{"logger": "platform-todo-worker", "service.name": "platform-todo-worker"}\n'
        '{"ok": true, "status_code": 200, "service": "platform-todo"}\n'
        "__EXIT__=0\n"
        "=== SCHEMA_CHECK ===\n"
        "ROLLBACK_CLASS: A\n"
        "__EXIT__=0\n"
    )


def _verify_with_canned_ssh(
    environment: str,
    stdout: str,
    health_body: dict[str, object] | None = None,
    health_error: BaseException | None = None,
    **kwargs: object,
) -> tuple[CanaryRealityReport, list[str]]:
    """Run verify_canary with canned SSH output.

    `health_error` makes the public `/api/health` request raise. Return the report and
    every remote command passed to `_ssh_cmd`.
    """
    import contextlib
    from common.observability import canary_verify

    commands: list[str] = []

    def fake_ssh(command: str, *_args: object, **_kwargs: object):
        commands.append(command)
        return 0, stdout, ""

    with contextlib.ExitStack() as stack:
        mock_url = stack.enter_context(patch("urllib.request.urlopen"))
        stack.enter_context(
            patch("common.observability.canary_verify._ssh_cmd", side_effect=fake_ssh)
        )
        if not isinstance(canary_verify._probe_public_summary_sso, MagicMock):
            stack.enter_context(
                patch(
                    "common.observability.canary_verify._probe_public_summary_sso",
                    return_value=(True, 302),
                )
            )
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps(
            {"ok": True} if health_body is None else health_body
        ).encode()
        mock_resp.__enter__.return_value = mock_resp
        mock_url.return_value = mock_resp
        if health_error is not None:
            mock_url.side_effect = health_error
        report = verify_canary(environment, now=FIXED_NOW, **kwargs)  # type: ignore[arg-type]
    return report, commands


def _remote_query(command: str, marker: str, next_marker: str) -> str:
    """Return the ClickHouse SQL the remote shell would receive for one section."""
    start_token = f'echo "=== {marker} ===" && '
    start = command.index(start_token) + len(start_token)
    end = command.index(f'echo "=== {next_marker} ==="')
    words = shlex.split(command[start:end])
    return words[words.index("--query") + 1]


def test_resolve_ssh_credentials_custom(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read SSH credentials from custom environment variables."""
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_HOST", "1.2.3.4")
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_USER", "admin")
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_KEY_PATH", "/tmp/test_key")
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_PORT", "2222")

    host, user, key, port = _resolve_ssh_credentials()
    assert host == "1.2.3.4"
    assert user == "admin"
    assert key == "/tmp/test_key"
    assert port == 2222


def test_verify_canary_happy_path() -> None:
    """Verify happy path where all pillars return healthy status."""
    locked_version = _resolve_locked_sdk_version(environment="staging")
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        environment="staging",
    )
    report, _ = _verify_with_canned_ssh("staging", stdout)
    assert report.all_ok is True
    assert report.installed_sdk == locked_version
    assert report.sdk.ok is True
    assert report.tracking.ok is True
    assert "fresh:" in report.tracking.summary
    assert report.logs.ok is True
    assert "fresh:" in report.logs.summary
    assert report.monitoring.ok is True
    assert report.alerts.ok is True


@pytest.mark.parametrize(
    ("pillar", "stdout_kwargs", "expected_summary"),
    [
        (
            "logs",
            {"logs": f"9711\t{_relative_ts(3 * 86400, now=FIXED_NOW)}"},
            "Stale log entries",
        ),
        (
            "tracking",
            {"traces": f"500\t{_relative_ts(3 * 86400, now=FIXED_NOW)}"},
            "Stale spans",
        ),
        ("logs", {"logs": "0\t\n"}, "0 log entries recorded"),
        ("logs", {"logs": "100\tnot-a-valid-timestamp\n"}, "Malformed timestamp"),
        ("sdk", {"sdk": "0.0.1-mismatch"}, "0.0.1-mismatch"),
        (
            "monitoring",
            {
                "ledger": '{"day": "2026-10-12", "runs": 10, "signal": {"ok": 8, "fail": 2}}\n'
            },
            "fail",
        ),
    ],
)
def test_verify_canary_pillar_rejections(
    pillar: str, stdout_kwargs: dict, expected_summary: str
) -> None:
    traces = stdout_kwargs.get("traces", f"500\t{_relative_ts(60, now=FIXED_NOW)}")
    logs = stdout_kwargs.get("logs", f"100\t{_relative_ts(120, now=FIXED_NOW)}")
    kwargs = {k: v for k, v in stdout_kwargs.items() if k not in ("traces", "logs")}
    stdout = _canned_stdout(traces=traces, logs=logs, **kwargs)
    report, _ = _verify_with_canned_ssh("staging", stdout)
    assert report.all_ok is False
    result = getattr(report, pillar)
    assert result.ok is False
    assert expected_summary in result.summary


def test_verify_canary_ssh_failure() -> None:
    """Report failure when SSH execution returns non-zero code."""
    with (
        patch("urllib.request.urlopen") as mock_url,
        patch(
            "common.observability.canary_verify._ssh_cmd",
            return_value=(1, "", "Connection refused"),
        ),
    ):
        mock_resp = MagicMock(status=200)
        mock_resp.read.return_value = json.dumps({"ok": True}).encode()
        mock_resp.__enter__.return_value = mock_resp
        mock_url.return_value = mock_resp

        report = verify_canary("production")

        assert report.all_ok is False
        assert "Connection refused" in report.tracking.summary


@pytest.mark.parametrize(
    ("offset_seconds", "expected_ok", "expected_keyword"),
    [
        (3599, True, "fresh"),
        (3600, True, "fresh"),
        (3601, False, "Stale"),
        (-5, True, "fresh"),  # clock skew within 60s
        (-65, False, "Clock skew"),  # clock skew beyond 60s
    ],
)
def test_evaluate_freshness_boundaries(
    offset_seconds: float, expected_ok: bool, expected_keyword: str
) -> None:
    fixed_now = datetime(2026, 10, 12, 12, 0, 0, tzinfo=timezone.utc)
    ts_str = _relative_ts(offset_seconds, now=fixed_now)

    ok, summary, _details = _evaluate_freshness(
        count=10,
        latest_str=ts_str,
        pillar_name="spans",
        max_age_seconds=3600,
        now=fixed_now,
    )
    assert ok is expected_ok
    assert expected_keyword in summary


@pytest.mark.parametrize(
    ("count", "latest_str", "expected_summary"),
    [
        (0, "2026-10-12 11:59:00", "0 spans recorded"),
        (-1, "2026-10-12 11:59:00", "0 spans recorded"),
        (10, "", "Missing timestamp"),
        (10, None, "Missing timestamp"),
    ],
)
def test_evaluate_freshness_empty_and_zero_count(
    count: int, latest_str: str | None, expected_summary: str
) -> None:
    ok, summary, _ = _evaluate_freshness(
        count,
        latest_str,
        "spans",
        now=FIXED_NOW,  # type: ignore[arg-type]
    )
    assert ok is False
    assert expected_summary in summary


def _fake_report(ok: bool = True, sdk: str = "1.0.0") -> CanaryRealityReport:
    p = PillarResult(ok=ok, summary="ok" if ok else "Stale traces")
    return CanaryRealityReport(
        environment="staging",
        all_ok=ok,
        tracking=p,
        logs=p,
        monitoring=p,
        alerts=p,
        installed_sdk=sdk,
        expected_sdk=sdk,
        sdk=PillarResult(ok=True, summary=f"matches locked release {sdk}"),
    )


def test_main_cli_output(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify CLI exit code and output formatting."""
    locked_version = _resolve_locked_sdk_version()
    fake_report_pass = _fake_report(True, locked_version)
    fake_report_fail = _fake_report(False, locked_version)

    with patch(
        "common.observability.canary_verify.verify_canary",
        return_value=fake_report_pass,
    ):
        code = main(["--env", "staging"])
        assert code == 0
        captured = capsys.readouterr()
        assert "Overall Status: PASS" in captured.out
        assert f"Installed SDK:  {locked_version}" in captured.out
        assert "1. SDK:         [OK]" in captured.out

    with patch(
        "common.observability.canary_verify.verify_canary",
        return_value=fake_report_pass,
    ):
        code_json = main(["--env", "staging", "--json"])
        assert code_json == 0
        captured_json = capsys.readouterr()
        data = json.loads(captured_json.out)
        assert data["all_ok"] is True
        assert data["installed_sdk"] == locked_version
        assert data["sdk"]["ok"] is True

    with patch(
        "common.observability.canary_verify.verify_canary",
        return_value=fake_report_fail,
    ):
        code_fail = main(["--env", "staging"])
        assert code_fail == 1


# --- Environment scoping (issue #1205) -------------------------------------


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_remote_queries_filter_on_environment_and_window(environment: str) -> None:
    """Trace and log SQL must carry the environment predicate and the time window."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
    )
    _report, commands = _verify_with_canned_ssh(environment, stdout)
    assert len(commands) == 1

    traces_sql = _remote_query(commands[0], "TRACES", "LOGS")
    logs_sql = _remote_query(commands[0], "LOGS", "LEDGER")
    predicate = f"resources_string['deployment.environment.name'] = '{environment}'"

    assert predicate in traces_sql
    assert predicate in logs_sql
    assert "'platform-todo-v4-15'" in traces_sql
    assert "'platform-todo-v4-15'" in logs_sql
    assert "INTERVAL 3600 SECOND" in traces_sql
    assert "INTERVAL 3600 SECOND" in logs_sql
    assert traces_sql.startswith("SELECT count(), ")
    assert logs_sql.startswith("SELECT count(), ")


def test_remote_queries_differ_only_in_environment_value() -> None:
    """Staging and production must not share one query (the #1205 defect)."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
    )
    _r1, staging_cmds = _verify_with_canned_ssh("staging", stdout)
    _r2, production_cmds = _verify_with_canned_ssh("production", stdout)

    for marker, next_marker in (("TRACES", "LOGS"), ("LOGS", "LEDGER")):
        staging_sql = _remote_query(staging_cmds[0], marker, next_marker)
        production_sql = _remote_query(production_cmds[0], marker, next_marker)
        assert staging_sql != production_sql
        assert "'staging'" in staging_sql
        assert "'production'" not in staging_sql
        assert staging_sql.replace("'staging'", "'production'") == production_sql


def test_query_window_follows_max_age_seconds() -> None:
    """The SQL window and the freshness limit must use one value."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
    )
    _report, commands = _verify_with_canned_ssh(
        "production", stdout, max_age_seconds=7200
    )
    for marker, next_marker in (("TRACES", "LOGS"), ("LOGS", "LEDGER")):
        sql = _remote_query(commands[0], marker, next_marker)
        assert "INTERVAL 7200 SECOND" in sql
        assert "INTERVAL 3600 SECOND" not in sql


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_fresh_scoped_output_passes_and_prints_latest_timestamp(
    environment: str,
) -> None:
    fresh_traces = _relative_ts(60, now=FIXED_NOW)
    fresh_logs = _relative_ts(120, now=FIXED_NOW)
    stdout = _canned_stdout(
        traces=f"1238\t{fresh_traces}",
        logs=f"48\t{fresh_logs}",
        environment=environment,
    )

    report, _commands = _verify_with_canned_ssh(environment, stdout)

    assert report.all_ok is True
    assert report.tracking.ok is True
    assert report.logs.ok is True
    assert f"latest: {fresh_traces}" in report.tracking.summary
    assert f"latest: {fresh_logs}" in report.logs.summary
    assert report.tracking.details["count"] == 1238
    assert report.logs.details["count"] == 48


@pytest.mark.parametrize("pillar", ["tracking", "logs"])
def test_empty_window_rejected_with_epoch_timestamp(pillar: str) -> None:
    """ClickHouse returns epoch for max() over zero rows; zero count must fail."""
    fresh = _relative_ts(60, now=FIXED_NOW)
    empty = "0\t1970-01-01 00:00:00"
    stdout = _canned_stdout(
        traces=empty if pillar == "tracking" else f"500\t{fresh}",
        logs=empty if pillar == "logs" else f"100\t{fresh}",
    )

    report, _commands = _verify_with_canned_ssh("staging", stdout)

    assert report.all_ok is False
    result = getattr(report, pillar)
    assert result.ok is False
    assert " recorded in the last 3600s" in result.summary
    assert result.summary.startswith("0 ")


def test_alert_bridge_summary_reports_the_real_status() -> None:
    fresh_traces = _relative_ts(60, now=FIXED_NOW)
    fresh_logs = _relative_ts(120, now=FIXED_NOW)
    stdout = _canned_stdout(
        traces=f"500\t{fresh_traces}",
        logs=f"100\t{fresh_logs}",
    )

    report, _commands = _verify_with_canned_ssh("production", stdout)

    assert report.alerts.ok is True
    assert report.alerts.summary == "Bridge healthy: status=healthy"
    assert report.alerts.details["status"] == "healthy"
    assert "debounce" not in report.alerts.summary
    assert "firing" not in report.alerts.summary


@pytest.mark.parametrize(
    ("environment", "bridge", "todo"),
    [
        ("production", "platform-alerting", "platform-todo-v4-15"),
        ("staging", "platform-alerting-staging", "platform-todo-v4-15-staging"),
    ],
)
def test_the_ssh_command_asks_the_bridge_of_the_same_environment(
    environment: str, bridge: str, todo: str
) -> None:
    """The container suffix is `-staging` outside production (compose `container_name:
    platform-alerting${ENV_SUFFIX}`). A staging run once asked the production bridge."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
    )

    _report, commands = _verify_with_canned_ssh(environment, stdout)

    (command,) = commands
    bridge_part = command.split('echo "=== ALERT_BRIDGE ===" && ')[1]
    assert bridge_part.startswith(f"docker exec {bridge} python3 -c "), bridge_part
    status_part = command.split('echo "=== STATUS ===" && ')[1]
    assert status_part.startswith(f"docker exec {todo} python3 -c "), status_part


def test_alert_bridge_accepts_the_health_body_the_alerting_app_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read the status from the document the real app serves, not from a canned copy."""
    import importlib.util
    from pathlib import Path

    from starlette.testclient import TestClient

    clear_telemetry_env(monkeypatch)
    path = Path(__file__).resolve().parents[2] / "platform/12.alerting/app.py"
    spec = importlib.util.spec_from_file_location("alerting_for_canary_verify", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("ALERT_DELIVERY_MODE", "feishu_app")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "app-secret")
    monkeypatch.setenv("FEISHU_CHAT_ID", "oc_pager")
    served = TestClient(module.fastapi_app).get("/health")
    assert served.status_code == 200

    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        bridge=served.text,
    )
    report, _commands = _verify_with_canned_ssh("production", stdout)

    assert report.alerts.ok is True
    assert report.alerts.details["status"] == "healthy"


def test_alert_bridge_rejects_legacy_ok_status() -> None:
    """The bridge must report status=healthy; the legacy ok status is rejected."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        bridge='{"status": "ok", "mode": "feishu_app"}',
    )

    report, _commands = _verify_with_canned_ssh("production", stdout)

    assert report.alerts.ok is False
    assert report.alerts.summary == "Bridge unhealthy: status=ok"


@pytest.mark.parametrize(
    ("bridge", "expected"),
    [
        ('{"status": "unhealthy", "reasons": ["database: bad"]}', "status=unhealthy"),
        ('{"status": "degraded", "mode": "log_only"}', "status=degraded"),
        ('{"mode": "log_only"}', "status=missing"),
        ("not-json", "not valid JSON"),
    ],
)
def test_alert_bridge_unhealthy_reports_what_it_read(
    bridge: str, expected: str
) -> None:
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        bridge=bridge,
    )

    report, _commands = _verify_with_canned_ssh("production", stdout)

    assert report.alerts.ok is False
    assert report.all_ok is False
    assert expected in report.alerts.summary
    assert "Bridge healthy" not in report.alerts.summary


# --- Query builders (issue #1205) -------------------------------------------


def test_traces_query_exact_contract() -> None:
    assert signoz_queries.traces_query(
        service_name="platform-todo", environment="staging", window_seconds=3600
    ) == (
        "SELECT count(), toDateTime(max(timestamp), 'UTC') "
        "FROM signoz_traces.distributed_signoz_index_v3 "
        "WHERE serviceName = 'platform-todo' "
        "AND resources_string['deployment.environment.name'] = 'staging' "
        "AND timestamp >= now() - INTERVAL 3600 SECOND"
    )


def test_logs_query_exact_contract() -> None:
    assert signoz_queries.logs_query(
        service_name="platform-todo", environment="production", window_seconds=900
    ) == (
        "SELECT count(), toDateTime(intDiv(max(timestamp), 1000000000), 'UTC') "
        "FROM signoz_logs.distributed_logs_v2 "
        "WHERE resources_string['service.name'] = 'platform-todo' "
        "AND resources_string['deployment.environment.name'] = 'production' "
        "AND timestamp >= toUnixTimestamp64Nano(now64(3) - INTERVAL 900 SECOND)"
    )


@pytest.mark.parametrize(
    "builder",
    [
        "traces_query",
        "logs_query",
        "canary_metrics_query",
        "gen_ai_spans_query",
        "gen_ai_metrics_query",
    ],
)
@pytest.mark.parametrize(
    "bad_value", ["x' OR 1=1 --", "a b", "", "prod;DROP", "a\\b", "x'"]
)
def test_query_builders_reject_unsafe_values(builder: str, bad_value: str) -> None:
    build = getattr(signoz_queries, builder)
    with pytest.raises(ValueError):
        build(service_name="platform-todo", environment=bad_value, window_seconds=60)
    with pytest.raises(ValueError):
        build(service_name=bad_value, environment="staging", window_seconds=60)


@pytest.mark.parametrize(
    "builder",
    [
        "traces_query",
        "logs_query",
        "canary_metrics_query",
        "gen_ai_spans_query",
        "gen_ai_metrics_query",
    ],
)
@pytest.mark.parametrize("bad_window", [0, -1, True, 1.5, "60"])
def test_query_builders_reject_bad_window(builder: str, bad_window: object) -> None:
    build = getattr(signoz_queries, builder)
    with pytest.raises(ValueError):
        build(
            service_name="platform-todo",
            environment="staging",
            window_seconds=bad_window,
        )


def test_window_default_is_shared_by_function_and_cli() -> None:
    import inspect

    assert (
        inspect.signature(verify_canary).parameters["max_age_seconds"].default
        == signoz_queries.DEFAULT_WINDOW_SECONDS
    )
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        alerts=PillarResult(ok=True, summary="a"),
        installed_sdk="x",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging"]) == 0
    assert (
        mock_verify.call_args.kwargs["max_age_seconds"]
        == signoz_queries.DEFAULT_WINDOW_SECONDS
    )


@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
def test_cli_rejects_non_positive_window(bad: str) -> None:
    with patch("common.observability.canary_verify.verify_canary") as mock_verify:
        with pytest.raises(SystemExit) as excinfo:
            main(["--env", "staging", "--max-age-seconds", bad])
    assert excinfo.value.code == 2
    mock_verify.assert_not_called()


# --- Monitoring pillar judges recent failures (issue #1223) -----------------

NOW_TS = int(FIXED_NOW.timestamp())
WINDOW = signoz_queries.DEFAULT_WINDOW_SECONDS


def _monitoring_report(
    signal: dict[str, object] | None,
    *,
    environment: str = "staging",
    status: str = HEALTHY_STATUS_LINE,
    health_body: dict[str, object] | None = None,
    container_started_at: str | None = None,
    **kwargs: object,
) -> CanaryRealityReport:
    """Run the verifier on a ledger line that holds `signal`, with fresh telemetry."""
    ledger = json.dumps({"day": "2026-10-12", "runs": 700, "signal": signal})
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        ledger=ledger,
        status=status,
        environment=environment,
        container_started_at=container_started_at,
    )
    report, _commands = _verify_with_canned_ssh(
        environment, stdout, health_body=health_body, **kwargs
    )
    return report


def _signal(
    *,
    ok: int = 560,
    fail: int = 2,
    fail_age: object = None,
    ok_age: object = 60,
) -> dict[str, object]:
    """A ledger signal whose last failed / ok run is `*_age` seconds before now.

    `None` leaves the field out, as the writer did before #1223.
    """
    signal: dict[str, object] = {"ok": ok, "fail": fail}
    if isinstance(fail_age, int) and not isinstance(fail_age, bool):
        signal["lastFailAt"] = NOW_TS - fail_age
    elif fail_age is not None:
        signal["lastFailAt"] = fail_age
    if isinstance(ok_age, int) and not isinstance(ok_age, bool):
        signal["lastOkAt"] = NOW_TS - ok_age
    elif ok_age is not None:
        signal["lastOkAt"] = ok_age
    return signal


def test_failures_older_than_the_window_do_not_fail_the_pillar() -> None:
    """The #1223 case: a redeploy restart logged 2 failed runs hours ago."""
    report = _monitoring_report(_signal(fail=2, fail_age=2 * WINDOW, ok_age=60))

    assert report.monitoring.ok is True
    assert report.all_ok is True
    assert report.monitoring.summary.startswith("Ledger ok=560 fail=2")
    assert f"last fail {2 * WINDOW}s ago" in report.monitoring.summary
    assert "last ok 60s ago" in report.monitoring.summary
    assert report.monitoring.details["ledger"]["signal"]["fail"] == 2


@pytest.mark.parametrize(
    ("fail_age", "expected_ok"),
    [
        (0, False),
        (-30, False),  # a failure time in the future is never old
        (600, False),
        (WINDOW - 1, False),
        (WINDOW, False),  # the window is inclusive, as for traces and logs
        (WINDOW + 1, True),
        (86400, True),
    ],
)
def test_last_failure_is_compared_with_the_window(
    fail_age: int, expected_ok: bool
) -> None:
    report = _monitoring_report(_signal(fail_age=fail_age, ok_age=30))

    assert report.monitoring.ok is expected_ok
    assert report.all_ok is expected_ok


@pytest.mark.parametrize(
    ("ok_age", "expected_ok"),
    [
        (-60, True),  # clock skew within tolerance
        (-61, False),  # the last ok run is in the future
        (0, True),
        (WINDOW, True),
        (WINDOW + 1, False),  # no ok run for a window: the writer stopped
        (86400, False),
    ],
)
def test_last_ok_run_must_be_recent_when_failures_are_old(
    ok_age: int, expected_ok: bool
) -> None:
    report = _monitoring_report(_signal(fail_age=2 * WINDOW, ok_age=ok_age))

    assert report.monitoring.ok is expected_ok


@pytest.mark.parametrize(
    "signal",
    [
        pytest.param(_signal(fail=2, fail_age=None, ok_age=None), id="old-format"),
        pytest.param(
            _signal(fail=2, fail_age=None, ok_age=60), id="no-lastFailAt-with-lastOkAt"
        ),
        pytest.param(
            _signal(fail=2, fail_age=2 * WINDOW, ok_age=None), id="no-lastOkAt"
        ),
    ],
)
def test_missing_timestamps_with_failures_fail_closed(
    signal: dict[str, object],
) -> None:
    """A ledger written before #1223 has counters only: any failure stays red."""
    report = _monitoring_report(signal)

    assert report.monitoring.ok is False
    assert report.all_ok is False
    assert "fail=2" in report.monitoring.summary


@pytest.mark.parametrize(
    "bad",
    ["2026-10-12", True, False, -5, 1.5, None, [], {}],
    ids=["str", "true", "false", "negative", "float", "null", "list", "object"],
)
@pytest.mark.parametrize("field", ["lastFailAt", "lastOkAt"])
def test_malformed_timestamps_fail_closed(field: str, bad: object) -> None:
    signal = _signal(fail_age=2 * WINDOW, ok_age=60)
    signal[field] = bad

    report = _monitoring_report(signal)

    assert report.monitoring.ok is False


@pytest.mark.parametrize(
    "signal",
    [
        pytest.param({"ok": 10, "fail": 0}, id="no-timestamps"),
        pytest.param(
            {"ok": 10, "fail": 0, "lastOkAt": NOW_TS - 60}, id="with-lastOkAt"
        ),
        pytest.param(
            {"ok": 10, "fail": 0, "lastOkAt": NOW_TS - 5 * WINDOW}, id="stale-ok"
        ),
    ],
)
def test_no_failures_still_pass(signal: dict[str, object]) -> None:
    report = _monitoring_report(signal)

    assert report.monitoring.ok is True
    assert report.all_ok is True


@pytest.mark.parametrize(
    "signal",
    [
        pytest.param(None, id="signal-missing"),
        pytest.param({"ok": 0, "fail": 0}, id="no-runs"),
        pytest.param(
            {"ok": 0, "fail": 2, "lastFailAt": NOW_TS - 2 * WINDOW, "lastOkAt": NOW_TS},
            id="old-failures-but-no-ok-run",
        ),
        pytest.param({"ok": "10", "fail": 0}, id="counter-is-a-string"),
        pytest.param({"ok": True, "fail": 0}, id="counter-is-a-bool"),
    ],
)
def test_a_ledger_without_a_positive_signal_stays_red(
    signal: dict[str, object] | None,
) -> None:
    report = _monitoring_report(signal)

    assert report.monitoring.ok is False


def test_old_failures_do_not_hide_a_service_that_fails_now() -> None:
    """The ledger tolerates old failures only; the live checks keep their veto."""
    old_failures = _signal(fail_age=2 * WINDOW, ok_age=60)

    internal = _monitoring_report(
        old_failures, status='{"ok": false, "failed": ["s3"]}'
    )
    public = _monitoring_report(old_failures, health_body={"ok": False})

    assert internal.monitoring.ok is False
    assert "internal_status=fail" in internal.monitoring.summary
    assert public.monitoring.ok is False
    assert "public_health=fail" in public.monitoring.summary


def test_the_failure_window_follows_max_age_seconds() -> None:
    """One window scopes traces, logs and the ledger failure time."""
    signal = _signal(fail_age=5000, ok_age=60)

    assert _monitoring_report(signal).monitoring.ok is True
    assert _monitoring_report(signal, max_age_seconds=7200).monitoring.ok is False
    assert _monitoring_report(signal, max_age_seconds=4999).monitoring.ok is True


def test_the_pillar_reads_the_fields_the_writer_writes() -> None:
    """Drive the real writer, then the verifier: a renamed field on one side fails."""
    probe = {"g": [{"spec": {"name": "todo-canary-status"}, "ok": False}]}
    healthy = {"g": [{"spec": {"name": "todo-canary-status"}, "ok": True}]}

    def entry_after_restart_at(restart_age: int) -> dict[str, object]:
        ledger = local_ledger.new_ledger("staging")
        local_ledger.record_round(ledger, healthy, "staging", NOW_TS - 5 * WINDOW)
        local_ledger.record_round(ledger, probe, "staging", NOW_TS - restart_age)
        local_ledger.record_round(ledger, healthy, "staging", NOW_TS - restart_age + 60)
        local_ledger.record_round(ledger, healthy, "staging", NOW_TS - 30)
        day = ledger["days"][local_ledger.utc_day(NOW_TS)]
        return day["signals"]["staging:todo-canary-status"]

    old_restart = entry_after_restart_at(3 * WINDOW)
    recent_restart = entry_after_restart_at(WINDOW // 2)

    assert old_restart["fail"] == recent_restart["fail"] == 1
    assert _monitoring_report(old_restart).monitoring.ok is True
    assert _monitoring_report(recent_restart).monitoring.ok is False


# --- SDK version resolved from the release ref's Canary image pin (#1289, #247) -----


def _write_pin(repo, version: str) -> None:
    """Write one Canary slot of SDK ``version`` (``slots.yaml`` and its compose service)."""
    from common.deploy import canary_pin

    stack = repo / "platform/30.todo"
    stack.mkdir(parents=True, exist_ok=True)
    digest = "sha256:" + version.replace(".", "").ljust(64, "a")
    major, minor, _ = version.split(".")
    slot = f"v{major}-{minor}"
    command = (
        f'export SERVICE_VERSION="v{version}" && '
        f"{canary_pin.SCHEMA_MIGRATION_STEP} && {canary_pin.APP_START}"
    )
    (stack / "compose.yaml").write_text(
        f"services:\n  todo-{slot}:\n"
        f"    image: ghcr.io/wangzitian0/infra2-canary-todo:v{version}@{digest}\n"
        f"    command: {json.dumps(['sh', '-c', command])}\n",
        encoding="utf-8",
    )
    (stack / "slots.yaml").write_text(
        f"slots:\n- slot: {slot}\n  version: {version}\n  digest: {digest}\n"
        f"  compose_service: todo-{slot}\n  primary: true\n",
        encoding="utf-8",
    )


def test_canary_verify_reads_expected_sdk_from_release_ref_canary_pin(tmp_path) -> None:
    """#1289: production runs v1.2.41 with SDK 3.6.0 while main locks SDK 3.7.3.
    canary_verify --env production reads expected_sdk from the Canary image of release v1.2.41
    and exits 0; mutating the marker's locked SDK fails the SDK check."""
    import subprocess

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
    )

    # v1.2.41 (production marker): SDK 3.6.0
    _write_pin(repo, "3.6.0")
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v1.2.41"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.41"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "production/v1.2.41"], check=True)

    # v1.2.44 (newest release tag): SDK 3.7.1
    _write_pin(repo, "3.7.1")
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v1.2.44"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.44"], check=True)

    # main (unreleased HEAD): SDK 3.7.3
    _write_pin(repo, "3.7.3")
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "main"],
        check=True,
        capture_output=True,
    )

    assert (
        _resolve_locked_sdk_version(environment="production", repo_root=repo) == "3.6.0"
    )
    assert _resolve_locked_sdk_version(environment="staging", repo_root=repo) == "3.7.1"

    # Production container serves 3.6.0 -> passes even though the checkout pins 3.7.3
    prod_stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        sdk="3.6.0",
    )
    prod_report, _ = _verify_with_canned_ssh("production", prod_stdout, repo_root=repo)
    assert prod_report.sdk.ok is True
    assert prod_report.expected_sdk == "3.6.0"
    assert prod_report.all_ok is True

    # Mutation: move the production marker to v1.2.44 (3.7.1) -> SDK check fails
    subprocess.run(
        ["git", "-C", str(repo), "tag", "-f", "production/v1.2.44"],
        check=True,
    )
    mutated_report, _ = _verify_with_canned_ssh(
        "production", prod_stdout, repo_root=repo
    )
    assert mutated_report.sdk.ok is False
    assert mutated_report.expected_sdk == "3.7.1"
    assert mutated_report.all_ok is False


def test_canary_verify_resolves_remote_production_marker_when_local_stale(
    tmp_path,
) -> None:
    """#1559: canary_verify resolves newest refs/tags/production/* from origin and fetches it."""
    import subprocess

    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )

    author = tmp_path / "author"
    subprocess.run(
        ["git", "clone", str(origin), str(author)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(author), "checkout", "-B", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(author), "config", "user.email", "t@example.com"], check=True
    )
    subprocess.run(
        ["git", "-C", str(author), "config", "user.name", "Test"], check=True
    )
    _write_pin(author, "3.6.0")
    subprocess.run(["git", "-C", str(author), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(author), "commit", "-m", "v1.2.41"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(author), "tag", "v1.2.41"], check=True)
    subprocess.run(["git", "-C", str(author), "tag", "production/v1.2.41"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(author),
            "push",
            "origin",
            "HEAD:main",
            "v1.2.41",
            "production/v1.2.41",
        ],
        check=True,
        capture_output=True,
    )

    # Local stale checkout only knows production/v1.2.41.
    stale_local = tmp_path / "stale_local"
    subprocess.run(
        ["git", "clone", str(origin), str(stale_local)], check=True, capture_output=True
    )

    # Origin later advances to v1.2.44 + production/v1.2.44 (SDK 3.7.1) without local fetching.
    _write_pin(author, "3.7.1")
    subprocess.run(["git", "-C", str(author), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(author), "commit", "-m", "v1.2.44"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(author), "tag", "v1.2.44"], check=True)
    subprocess.run(["git", "-C", str(author), "tag", "production/v1.2.44"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(author),
            "push",
            "origin",
            "HEAD:main",
            "v1.2.44",
            "production/v1.2.44",
        ],
        check=True,
        capture_output=True,
    )

    assert (
        _resolve_locked_sdk_version(environment="production", repo_root=stale_local)
        == "3.7.1"
    )

    # If origin becomes unreachable, fallback to local production marker still works.
    subprocess.run(
        [
            "git",
            "-C",
            str(stale_local),
            "remote",
            "set-url",
            "origin",
            str(tmp_path / "missing.git"),
        ],
        check=True,
    )
    assert (
        _resolve_locked_sdk_version(environment="production", repo_root=stale_local)
        == "3.6.0"
    )


# --- Deploy-restart ledger grace rule (issue #1720) -------------------------


def test_deploy_restart_failure_clears_once_healthy_after_startup() -> None:
    """#1720: a transient probe failure at/before container startup passes once ok ticks land."""
    # Exact incident geometry: deploy restarted container 797s ago; last fail 797s ago, last ok 55s ago.
    started_iso = (FIXED_NOW - timedelta(seconds=797)).strftime(
        "%Y-%m-%dT%H:%M:%S.987654321Z"
    )
    signal = _signal(ok=364, fail=1, fail_age=797, ok_age=55)

    report = _monitoring_report(
        signal, environment="production", container_started_at=started_iso
    )
    assert report.monitoring.ok is True
    assert report.all_ok is True
    assert "ignored deploy-restart failure" in report.monitoring.summary
    assert (
        report.monitoring.details["ledger_check"]["ignored_pre_startup_failure"] is True
    )

    # Failure during the 10s start_period (e.g., 10s after StartedAt) also clears once recovered.
    startup_grace_signal = _signal(ok=10, fail=1, fail_age=787, ok_age=55)
    grace_report = _monitoring_report(
        startup_grace_signal,
        environment="production",
        container_started_at=started_iso,
    )
    assert grace_report.monitoring.ok is True


def test_post_startup_real_failure_still_fails_within_window() -> None:
    """#1720 falsifiability: a failure after steady-state startup must still fail."""
    started_iso = (FIXED_NOW - timedelta(seconds=1200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Failure occurred 600s after StartedAt (well past 15s startup grace).
    signal = _signal(ok=364, fail=1, fail_age=600, ok_age=55)

    report = _monitoring_report(
        signal, environment="production", container_started_at=started_iso
    )
    assert report.monitoring.ok is False
    assert report.all_ok is False
    assert "a run failed within the last 3600s" in report.monitoring.summary


def test_restart_failure_without_subsequent_ok_fails_closed() -> None:
    """#1720: if no healthy probe succeeded after the restart failure, stay red."""
    started_iso = (FIXED_NOW - timedelta(seconds=800)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # lastOkAt is older than lastFailAt -> latest probe failed.
    signal = _signal(ok=364, fail=1, fail_age=797, ok_age=850)

    report = _monitoring_report(
        signal, environment="production", container_started_at=started_iso
    )
    assert report.monitoring.ok is False
    assert report.all_ok is False


def test_missing_or_zero_container_started_at_fails_closed() -> None:
    """#1720: missing or placeholder Docker StartedAt never excuses a recent failure."""
    signal = _signal(ok=364, fail=1, fail_age=797, ok_age=55)
    for raw in ("", "0001-01-01T00:00:00Z", "not-a-timestamp"):
        report = _monitoring_report(
            signal, environment="production", container_started_at=raw
        )
        assert report.monitoring.ok is False
        assert report.all_ok is False


def test_gen_ai_queries_exact_contract() -> None:
    spans_sql = signoz_queries.gen_ai_spans_query(
        service_name="platform-todo", environment="staging", window_seconds=1800
    )
    assert "signoz_traces.distributed_signoz_index_v3" in spans_sql
    assert "serviceName = 'platform-todo'" in spans_sql
    assert "resources_string['deployment.environment.name'] = 'staging'" in spans_sql
    assert "INTERVAL 1800 SECOND" in spans_sql
    assert "attributes_string['infra.llm.call_site'] = 'todo.summary'" in spans_sql
    assert "attributes_number, 'operation.cost'" in spans_sql
    assert "stringTagMap" not in spans_sql

    metrics_sql = signoz_queries.gen_ai_metrics_query(
        service_name="platform-todo", environment="staging", window_seconds=1800
    )
    assert "signoz_metrics.distributed_samples_v4" in metrics_sql
    assert "signoz_metrics.distributed_time_series_v4" in metrics_sql
    assert "3600000" in metrics_sql
    assert "resource_attrs['service.name'] = 'platform-todo'" in metrics_sql
    assert "resource_attrs['deployment.environment.name'] = 'staging'" in metrics_sql
    assert "gen_ai.client.token.usage" in metrics_sql
    assert "gen_ai.client.operation.duration" in metrics_sql
    assert "INTERVAL 1800 SECOND" in metrics_sql


def _with_llm_sections(
    base_stdout: str,
    *,
    non_stream: dict[str, object],
    stream: dict[str, object] | None = None,
    spans_row: str = "1\t1\t2\t0\t1",
    metrics_row: str = "2\t2",
) -> str:
    stream_doc = stream if stream is not None else non_stream
    if stream_doc.get("status") == "unconfigured":
        stream_text = json.dumps(stream_doc)
    else:
        in_tok = int(stream_doc.get("input_tokens", 0) or 0)
        out_tok = int(stream_doc.get("output_tokens", 0) or 0)
        stream_text = "\n".join(
            [
                'event: meta\ndata: {"model": "glm-5.3-flash"}',
                'event: delta\ndata: {"text": "Summary ok"}',
                f'event: done\ndata: {{"input_tokens": {in_tok}, "output_tokens": {out_tok}}}',
            ]
        )
    return (
        base_stdout
        + "=== LLM_SUMMARY ===\n"
        + json.dumps(non_stream)
        + "\n"
        + "=== LLM_SUMMARY_STREAM ===\n"
        + stream_text
        + "\n"
        + "=== GEN_AI_SPANS ===\n"
        + f"{spans_row}\n"
        + "=== GEN_AI_METRICS ===\n"
        + f"{metrics_row}\n"
    )


def test_llm_pillar_unconfigured_and_require_llm_flag() -> None:
    base = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        environment="staging",
    )
    stdout = _with_llm_sections(
        base, non_stream={"status": "unconfigured", "detail": "Missing LLM_API_KEY"}
    )
    with patch(
        "common.observability.canary_verify._probe_public_summary_sso",
        return_value=(True, 302),
    ):
        report_soft, _ = _verify_with_canned_ssh(
            "staging",
            stdout,
            expected_sdk=_resolve_locked_sdk_version(environment="staging"),
            require_llm=False,
        )
        assert report_soft.llm.ok is True
        assert report_soft.all_ok is True
        assert "unconfigured" in report_soft.llm.summary

        report_strict, _ = _verify_with_canned_ssh(
            "staging",
            stdout,
            expected_sdk=_resolve_locked_sdk_version(environment="staging"),
            require_llm=True,
        )
        assert report_strict.llm.ok is False
        assert report_strict.all_ok is False
        assert "--require-llm" in report_strict.llm.summary


def test_llm_pillar_happy_path_and_failure_gates() -> None:
    base = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        environment="staging",
    )
    locked = _resolve_locked_sdk_version(environment="staging")
    pass_body = {"status": "pass", "input_tokens": 120, "output_tokens": 35}

    with patch(
        "common.observability.canary_verify._probe_public_summary_sso",
        return_value=(True, 302),
    ):
        report_ok, cmds = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(base, non_stream=pass_body),
            expected_sdk=locked,
            require_llm=True,
        )
        assert len(cmds) == 1
        assert report_ok.llm.ok is True
        assert report_ok.all_ok is True

        # Reject content leak on span.
        report_leak, _ = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(base, non_stream=pass_body, spans_row="1\t1\t2\t1\t1"),
            expected_sdk=locked,
            require_llm=True,
        )
        assert report_leak.llm.ok is False
        assert "privacy leak" in report_leak.llm.summary

        # Reject missing stream usage tokens (stream_options compatibility regression).
        report_stream, _ = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(
                base,
                non_stream=pass_body,
                stream={"status": "pass", "input_tokens": 0, "output_tokens": 0},
            ),
            expected_sdk=locked,
            require_llm=True,
        )
        assert report_stream.llm.ok is False
        assert "stream usage tokens" in report_stream.llm.summary

        # Reject missing GenAI metrics in SigNoz.
        report_metrics, _ = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(base, non_stream=pass_body, metrics_row="0\t0"),
            expected_sdk=locked,
            require_llm=True,
        )
        assert report_metrics.llm.ok is False
        assert "GenAI metrics missing" in report_metrics.llm.summary

    # Reject unprotected public POST /api/todos/summary (HTTP 200 without SSO).
    with patch(
        "common.observability.canary_verify._probe_public_summary_sso",
        return_value=(False, 200),
    ):
        report_sso, _ = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(base, non_stream=pass_body),
            expected_sdk=locked,
            require_llm=True,
        )
        assert report_sso.llm.ok is False
        assert "unprotected" in report_sso.llm.summary


def test_an_unknown_expected_sdk_fails_the_sdk_check() -> None:
    """#1908 review: no pin for the served release must not pass the SDK check."""
    stdout = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        sdk="9.9.9",
    )
    report, _ = _verify_with_canned_ssh("production", stdout, expected_sdk="")
    assert report.sdk.ok is False
    assert "Expected SDK unknown" in report.sdk.summary
    assert report.all_ok is False
    skipped, _ = _verify_with_canned_ssh(
        "production", stdout, expected_sdk="", check_sdk=False
    )
    assert skipped.sdk.ok is True


def _with_app_peer_sections(
    base_stdout: str,
    *,
    worker: str,
    schema_check: str,
) -> str:
    return (
        base_stdout
        + "=== WORKER ===\n"
        + f"{worker}\n"
        + "=== SCHEMA_CHECK ===\n"
        + f"{schema_check}\n"
    )


def test_app_peer_pillar_passes_on_460_and_enforces_fail_closed() -> None:
    base = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        environment="staging",
        sdk="4.6.0",
    )
    worker_ok = (
        '{"timestamp":"2026-11-24T00:00:00Z","level":"INFO","logger":"platform-todo-worker",'
        '"service.name":"platform-todo","message":"canary worker tick ok"}\n'
        '{"ok":true,"status_code":200,"service":"platform/todo"}\n'
        "__EXIT__=0"
    )
    schema_ok = "ROLLBACK_CLASS: A\n__EXIT__=0"
    report_ok, _ = _verify_with_canned_ssh(
        "staging",
        _with_app_peer_sections(base, worker=worker_ok, schema_check=schema_ok),
        expected_sdk="4.6.0",
        require_app_peer=True,
    )
    assert report_ok.app_peer.ok is True
    assert report_ok.all_ok is True

    # Missing ROLLBACK_CLASS or non-zero schema_check exit fails closed.
    bad_schema, _ = _verify_with_canned_ssh(
        "staging",
        _with_app_peer_sections(
            base, worker=worker_ok, schema_check="DRIFT\n__EXIT__=1"
        ),
        expected_sdk="4.6.0",
    )
    assert bad_schema.app_peer.ok is False
    assert bad_schema.all_ok is False
    assert "schema_check exited 1" in bad_schema.app_peer.summary

    # Missing init_worker log or non-zero worker exit fails closed.
    bad_worker, _ = _verify_with_canned_ssh(
        "staging",
        _with_app_peer_sections(
            base,
            worker='{"ok":true,"status_code":200,"service":"platform/todo"}\n__EXIT__=1',
            schema_check=schema_ok,
        ),
        expected_sdk="4.6.0",
    )
    assert bad_worker.app_peer.ok is False
    assert "worker exited 1" in bad_worker.app_peer.summary
    assert "log line missing" in bad_worker.app_peer.summary

    # Unsupported fails on >= 4.6.0.
    missing_460, _ = _verify_with_canned_ssh(
        "staging",
        _with_app_peer_sections(
            base,
            worker='{"status":"unsupported"}\n__EXIT__=0',
            schema_check="UNSUPPORTED\n__EXIT__=0",
        ),
        expected_sdk="4.6.0",
    )
    assert missing_460.app_peer.ok is False
    assert "unsupported" in missing_460.app_peer.summary


def test_schema_check_command_uses_storage_check_schema(tmp_path: Path) -> None:
    """Emitted SCHEMA_CHECK shell runs infra2_sdk.storage check-schema without passing --app-path."""
    import os
    import re
    import sys

    _, commands = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
            logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
            environment="staging",
            sdk="4.12.0",
        ),
    )
    assert len(commands) == 1
    match = re.search(
        r"schema_out=\$\(docker exec [^\s]+ sh -c ('.+?') 2>&1\)",
        commands[0],
    )
    assert match is not None, commands[0]
    (inner_sh,) = shlex.split(match.group(1))

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "canary_schema.py").write_text("METADATA = object()\n")
    secrets_env = tmp_path / "secrets.env"
    secrets_env.write_text("DATABASE_URL=postgresql://u:p@h:5432/db\n")
    rewritten_sh = inner_sh.replace("/app", str(app_dir)).replace(
        "/secrets/.env", str(secrets_env)
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py_shim = bin_dir / "python3"
    py_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    py_shim.chmod(0o755)

    sdk_stub = tmp_path / "sdk_stub"
    (sdk_stub / "infra2_sdk").mkdir(parents=True)
    (sdk_stub / "infra2_sdk" / "__init__.py").write_text("")
    (sdk_stub / "infra2_sdk" / "storage.py").write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[0] == 'check-schema', args\n"
        "assert '--app-path' not in args, args\n"
        "import canary_schema  # noqa: F401 - verifies PYTHONPATH includes app dir\n"
        "print(json.dumps(args))\n"
    )
    res = subprocess.run(
        ["sh", "-c", rewritten_sh],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PYTHONPATH": str(sdk_stub),
        },
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == [
        "check-schema",
        "--metadata",
        "canary_schema:METADATA",
        "--db-url",
        "postgresql://u:p@h:5432/db",
        "--label",
        "platform/todo",
    ]

    # v4.15+: infra2_sdk.delivery owns check-schema; storage exits 0 with no output.
    (sdk_stub / "infra2_sdk" / "storage.py").write_text("")
    (sdk_stub / "infra2_sdk" / "delivery.py").write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--help']:\n"
        "    print('usage: check-schema poll check-hooks')\n"
        "    raise SystemExit(0)\n"
        "assert args[0] == 'check-schema', args\n"
        "import canary_schema  # noqa: F401 - verifies PYTHONPATH includes app dir\n"
        "print(json.dumps({'entry': 'delivery', 'args': args}))\n"
    )
    res_v415 = subprocess.run(
        ["sh", "-c", rewritten_sh],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PYTHONPATH": str(sdk_stub),
        },
        timeout=30,
    )
    assert res_v415.returncode == 0, res_v415.stderr
    assert json.loads(res_v415.stdout) == {
        "entry": "delivery",
        "args": [
            "check-schema",
            "--metadata",
            "canary_schema:METADATA",
            "--db-url",
            "postgresql://u:p@h:5432/db",
            "--label",
            "platform/todo",
        ],
    }


def test_app_peer_pillar_rejects_unsupported_and_accepts_platform_todo_service() -> (
    None
):
    pre_base = _canned_stdout(
        traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
        environment="production",
        sdk="4.9.1",
    )
    stdout = _with_app_peer_sections(
        pre_base,
        worker='{"status":"unsupported"}\n__EXIT__=0',
        schema_check="UNSUPPORTED\n__EXIT__=0",
    )
    strict, _ = _verify_with_canned_ssh("production", stdout, expected_sdk="4.9.1")
    assert strict.app_peer.ok is False
    assert strict.all_ok is False
    assert "unsupported" in strict.app_peer.summary

    # /health returns service="platform-todo" while legacy /api/health returned "platform/todo".
    health_ok, _ = _verify_with_canned_ssh(
        "production",
        _with_app_peer_sections(
            pre_base,
            worker=(
                '{"logger":"platform-todo-worker","service.name":"platform-todo-worker"}\n'
                '{"ok":true,"status_code":200,"service":"platform-todo"}\n'
                "__EXIT__=0"
            ),
            schema_check="ROLLBACK_CLASS: A\n__EXIT__=0",
        ),
        expected_sdk="4.9.1",
    )
    assert health_ok.app_peer.ok is True
    assert health_ok.all_ok is True

    # Error prose containing "unsupported" must fail with non-zero exit.
    false_unsupported, _ = _verify_with_canned_ssh(
        "production",
        _with_app_peer_sections(
            pre_base,
            worker='{"level":"ERROR","message":"unsupported protocol"}\n__EXIT__=1',
            schema_check="ROLLBACK_CLASS: A\n__EXIT__=0",
        ),
        expected_sdk="4.9.1",
    )
    assert false_unsupported.app_peer.ok is False
    assert "worker exited 1" in false_unsupported.app_peer.summary


def test_app_peer_remote_script_uses_health_and_passes_valid_shell_syntax() -> None:
    captured: list[str] = []

    def fake_ssh(script, host, user, key_path, port):
        captured.append(script)
        return (
            0,
            _with_app_peer_sections(
                _canned_stdout(
                    traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
                    logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
                    environment="staging",
                    sdk="4.9.1",
                ),
                worker=(
                    '{"logger":"platform-todo-worker","service.name":"platform-todo-worker"}\n'
                    '{"ok":true,"status_code":200,"service":"platform-todo"}\n'
                    "__EXIT__=0"
                ),
                schema_check="ROLLBACK_CLASS: A\n__EXIT__=0",
            ),
            "",
        )

    with (
        patch(
            "common.observability.canary_verify._resolve_ssh_credentials",
            return_value=("h", "u", "/tmp/k", 22),
        ),
        patch("common.observability.canary_verify._ssh_cmd", side_effect=fake_ssh),
        patch(
            "common.observability.canary_verify._probe_public_summary_sso",
            return_value=(True, 302),
        ),
        patch("common.observability.canary_verify.urllib.request.urlopen") as mock_open,
    ):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = json.dumps({"ok": True, "version": "abc1234"}).encode()
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        mock_open.return_value = resp
        report = verify_canary(
            "staging",
            expected_sdk="4.9.1",
            now=FIXED_NOW,
            require_app_peer=True,
        )

    assert report.all_ok is True
    assert len(captured) == 1
    script = captured[0]
    assert "http://127.0.0.1:8000/health" in script
    assert (
        "python3 /app/worker.py --once --health-url http://127.0.0.1:8000/health"
        in script
    )
    assert "--service-name" not in script
    assert "infra2_sdk.storage check-schema" in script
    assert "--metadata canary_schema:METADATA" in script
    assert '--db-url "$DATABASE_URL"' in script
    assert "--label platform/todo" in script
    assert "service.version" in script and "'abc1234'" in script
    for shell in ("sh", "bash"):
        res = subprocess.run(
            [shell, "-n", "-c", script], capture_output=True, text=True
        )
        assert res.returncode == 0, f"{shell} syntax error: {res.stderr}"


def test_canary_verify_hardening_gates_feishu_metrics_ledger_day_and_platform_deps() -> (
    None
):
    """Verify hardened Phase 2 gates fail closed under single mutations."""
    fresh = _relative_ts(60, now=FIXED_NOW)
    # 1. Feishu bridge degraded fails alerts pillar.
    bad_feishu, _ = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{fresh}",
            logs=f"100\t{fresh}",
            environment="staging",
            feishu='{"status": "unreachable", "detail": "feishu host TCP 443"}',
        ),
    )
    assert bad_feishu.alerts.ok is False
    assert bad_feishu.all_ok is False
    assert "Feishu unhealthy" in bad_feishu.alerts.summary

    # 2. Missing canary metrics fails monitoring pillar.
    bad_metrics, _ = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{fresh}",
            logs=f"100\t{fresh}",
            environment="staging",
            canary_metrics="0\t0\t1970-01-01 00:00:00",
        ),
    )
    assert bad_metrics.monitoring.ok is False
    assert "canary metrics" in bad_metrics.monitoring.summary

    # 3. Yesterday's ledger day fails at 12:00Z.
    stale_day, _ = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{fresh}",
            logs=f"100\t{fresh}",
            environment="staging",
            ledger='{"day": "2026-10-11", "runs": 10, "signal": {"ok": 10, "fail": 0}}',
        ),
    )
    assert stale_day.monitoring.ok is False
    assert "stale ledger day" in stale_day.monitoring.summary

    # 4. --require-platform-deps fails when any dep is unconfigured.
    unconfigured_dep, _ = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{fresh}",
            logs=f"100\t{fresh}",
            environment="staging",
            status=json.dumps(
                {
                    "ok": True,
                    "failed": [],
                    "unconfigured": ["s3"],
                    "gating": ["postgres", "redis", "s3"],
                    "informational": ["signoz"],
                    "checks": {
                        "postgres": {"status": "pass"},
                        "redis": {"status": "pass"},
                        "s3": {"status": "unconfigured"},
                    },
                }
            ),
        ),
        require_platform_deps=True,
    )
    assert unconfigured_dep.monitoring.ok is False
    assert "unconfigured=['s3']" in unconfigured_dep.monitoring.summary

    # 5. canary_metrics_query contract includes both custom canary metrics and optional version.
    cm_sql = signoz_queries.canary_metrics_query(
        service_name="platform-todo",
        environment="staging",
        window_seconds=1800,
        version="v3.2.10",
    )
    assert "canary.probe.duration_ms" in cm_sql
    assert "canary.probe.outcomes" in cm_sql
    assert "resource_attrs['service.version'] = 'v3.2.10'" in cm_sql

    # 6. expected_version requires /api/health to report matching non-null version.
    base_ok = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    missing_ver, _ = _verify_with_canned_ssh(
        "staging", base_ok, health_body={"ok": True}, expected_version="abc1234"
    )
    assert missing_ver.monitoring.ok is False
    assert "public_health=fail" in missing_ver.monitoring.summary
    mismatch_ver, _ = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body={"ok": True, "version": "oldsha99"},
        expected_version="abc1234",
    )
    assert mismatch_ver.monitoring.ok is False
    match_ver, _ = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body={"ok": True, "version": "abc1234"},
        expected_version="abc1234",
    )
    assert match_ver.monitoring.ok is True
    assert match_ver.all_ok is True


def test_require_app_peer_cli_flag_forwards_to_verify_canary() -> None:
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        alerts=PillarResult(ok=True, summary="a"),
        installed_sdk="4.6.0",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging", "--require-app-peer"]) == 0
    assert mock_verify.call_args.kwargs["require_app_peer"] is True


def _with_llm_stream_section(stream_body: str) -> str:
    fresh = _relative_ts(30, now=FIXED_NOW)
    base = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    start_marker = "=== LLM_SUMMARY_STREAM ===\n"
    end_marker = "\n=== GEN_AI_SPANS ==="
    start = base.index(start_marker) + len(start_marker)
    end = base.index(end_marker, start)
    return base[:start] + stream_body + base[end:]


def test_llm_pillar_accepts_v4_13_sse_stream_and_rejects_legacy_json() -> None:
    sse_payload = "\n".join(
        [
            'event: meta\ndata: {"model": "glm-5.3-flash", "todo_count": 0}',
            'event: delta\ndata: {"text": "No recent todos."}',
            'event: done\ndata: {"input_tokens": 30, "output_tokens": 47}',
        ]
    )
    sse_report, _ = _verify_with_canned_ssh(
        "staging", _with_llm_stream_section(sse_payload)
    )
    assert sse_report.llm is not None
    assert sse_report.llm.ok is True
    assert sse_report.llm.details["stream"]["format"] == "sse"
    assert sse_report.llm.details["stream"]["input_tokens"] == 30
    assert sse_report.llm.details["stream"]["output_tokens"] == 47

    legacy_payload = '{"status": "pass", "input_tokens": 120, "output_tokens": 35}'
    legacy_report, _ = _verify_with_canned_ssh(
        "staging", _with_llm_stream_section(legacy_payload)
    )
    assert legacy_report.llm is not None
    assert legacy_report.llm.ok is False


def test_llm_pillar_rejects_broken_or_incomplete_sse_stream() -> None:
    err_payload = "\n".join(
        [
            'event: meta\ndata: {"model": "glm-5.3-flash"}',
            'event: error\ndata: {"detail": "upstream timeout"}',
        ]
    )
    err_report, _ = _verify_with_canned_ssh(
        "staging", _with_llm_stream_section(err_payload)
    )
    assert err_report.llm is not None
    assert err_report.llm.ok is False
    assert "stream status='error'" in err_report.llm.summary

    missing_done_payload = "\n".join(
        [
            'event: meta\ndata: {"model": "glm-5.3-flash"}',
            'event: delta\ndata: {"text": "Partial"}',
        ]
    )
    incomplete_report, _ = _verify_with_canned_ssh(
        "staging", _with_llm_stream_section(missing_done_payload)
    )
    assert incomplete_report.llm is not None
    assert incomplete_report.llm.ok is False
    assert "stream status='incomplete'" in incomplete_report.llm.summary

    zero_tokens_payload = "\n".join(
        [
            'event: meta\ndata: {"model": "glm-5.3-flash"}',
            'event: delta\ndata: {"text": ""}',
            'event: done\ndata: {"input_tokens": 0, "output_tokens": 0}',
        ]
    )
    zero_report, _ = _verify_with_canned_ssh(
        "staging", _with_llm_stream_section(zero_tokens_payload)
    )
    assert zero_report.llm is not None
    assert zero_report.llm.ok is False
    assert "stream usage tokens missing/zero" in zero_report.llm.summary


def test_fast_gate_default_omits_llm_queries_and_deep_enables_them() -> None:
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        alerts=PillarResult(ok=True, summary="a"),
        installed_sdk="4.13.0",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging"]) == 0
        assert mock_verify.call_args.kwargs["require_llm"] is False
        assert main(["--env", "staging", "--deep"]) == 0
        assert mock_verify.call_args.kwargs["require_llm"] is True

    fresh = _relative_ts(30, now=FIXED_NOW)
    base_stdout = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    fast_stdout = (
        base_stdout.split("=== LLM_SUMMARY ===")[0]
        + "=== WORKER ==="
        + base_stdout.split("=== WORKER ===")[1]
    )
    fast_report, fast_commands = _verify_with_canned_ssh(
        "staging", fast_stdout, require_llm=False
    )
    assert fast_report.all_ok is True
    assert fast_report.llm is not None
    assert fast_report.llm.ok is True
    assert fast_report.llm.summary == "LLM summary not sampled"
    assert "=== LLM_SUMMARY ===" not in fast_commands[0]
    assert "=== GEN_AI_METRICS ===" not in fast_commands[0]


def test_findings_name_the_slot_and_each_red_pillar(monkeypatch, tmp_path) -> None:
    """#2181: the recorded check gets one finding for each red pillar of each slot."""
    from common.deploy import canary_pin, deploy_guard_audit

    ok = PillarResult(ok=True, summary="ok")

    def report(**red: str) -> CanaryRealityReport:
        pillars = {
            name: PillarResult(ok=False, summary=red[name]) if name in red else ok
            for name in ("tracking", "logs", "monitoring", "alerts", "llm")
        }
        return CanaryRealityReport(
            environment="staging", all_ok=not red, installed_sdk="4.14.3", **pillars
        )

    reports = [report(llm="no provider", alerts="bridge down"), report(logs="stale")]
    monkeypatch.setattr(
        "common.observability.canary_verify.verify_canary",
        lambda *_a, **_k: reports.pop(0),
    )
    monkeypatch.setattr(
        canary_pin, "load_canary_slots", lambda *_a: _synthetic_two_slots()
    )
    path = tmp_path / "findings.json"
    monkeypatch.setenv(deploy_guard_audit.FINDINGS_ENV, str(path))
    assert main(["--env", "staging", "--all-slots"]) == 1
    assert json.loads(path.read_text()) == {
        "v4-14:alerts": "bridge down",
        "v4-14:llm": "no provider",
        "v4-13:logs": "stale",
    }


@pytest.mark.parametrize(
    ("answer", "finding"),
    [
        (
            (1, "=== STATUS ===\n{}\n=== SDK ===\n", "Traceback:\nNo module\n"),
            {"remote:SDK": "No module"},
        ),
        (
            (255, "", "Connection refused"),
            {"remote:SSH": "SSH execution failed: Connection refused"},
        ),
    ],
)
def test_a_stopped_remote_script_is_one_finding(answer, finding) -> None:
    """#2181: all pillars are red, but only one part failed: the section that stopped."""
    with (
        patch(
            "common.observability.canary_verify._ssh_cmd",
            return_value=answer,
        ),
        patch(
            "common.observability.canary_verify._resolve_ssh_credentials",
            return_value=("host", "user", "", 22),
        ),
        patch(
            "common.observability.canary_verify.urllib.request.urlopen",
            side_effect=OSError("offline"),
        ),
    ):
        report = verify_canary("staging", expected_sdk="4.15.1")
    assert report.red_pillars() == finding


def test_a_red_dependency_has_its_own_finding() -> None:
    """#2181: a red Redis and a red S3 are different causes. HTTP 503 has the status."""
    import base64
    import contextlib
    import io
    import urllib.error

    from common.observability.canary_verify import _status_probe_command

    ok = PillarResult(ok=True, summary="ok")

    def red(**status: list[str]) -> list[str]:
        monitoring = PillarResult(
            ok=False, summary="red", details={"canary_status": status}
        )
        return list(
            CanaryRealityReport(
                environment="staging",
                all_ok=False,
                tracking=ok,
                logs=ok,
                monitoring=monitoring,
                alerts=ok,
                installed_sdk="4.15.1",
            ).red_pillars()
        )

    assert red(failed=["redis"]) == ["monitoring:redis"]
    assert red(failed=["s3"], unconfigured=["postgres"]) == [
        "monitoring:postgres",
        "monitoring:s3",
    ]
    assert red() == ["monitoring"]

    command = _status_probe_command("platform-todo")
    assert command.startswith("docker exec platform-todo python3 -c ")
    encoded = command.split("b64decode('", 1)[1].split("')", 1)[0]
    body = b'{"ok": false, "failed": ["redis"]}'
    error = urllib.error.HTTPError("url", 503, "red", {}, io.BytesIO(body))
    output = io.StringIO()
    with (
        patch("urllib.request.urlopen", side_effect=error),
        contextlib.redirect_stdout(output),
    ):
        exec(base64.b64decode(encoded).decode(), {})  # noqa: S102
    assert json.loads(output.getvalue()) == json.loads(body)


def test_the_span_wait_equals_the_metric_wait() -> None:
    """#2181: both waits cover one export cycle; a short span wait was a false red."""
    _, commands = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{_relative_ts(30, now=FIXED_NOW)}",
            logs=f"100\t{_relative_ts(30, now=FIXED_NOW)}",
            environment="staging",
        ),
        require_llm=True,
    )
    tries = " ".join(str(number) for number in range(1, 14))
    for name in ("gen_ai_spans_out", "gen_ai_metrics_out"):
        assert f"for _i in {tries}; do set -- ${name};" in commands[0]
        assert f"break; sleep 5; {name}=" in commands[0]


def _synthetic_two_slots():
    from common.deploy.canary_pin import CanarySlot

    return (
        CanarySlot(
            slot="v4-13",
            version="4.13.2",
            digest="sha256:" + "a" * 64,
            compose_service="todo-v4-13",
            container_prefix="platform-todo-v4-13",
            otel_service_name="platform-todo-v4-13",
            database="todo_v4_13",
            pg_role="todo_v4_13_app",
            redis_key_prefix="canary:v4-13:probe:",
            s3_key_prefix="canary/v4-13/",
            primary=False,
        ),
        CanarySlot(
            slot="v4-14",
            version="4.14.3",
            digest="sha256:" + "b" * 64,
            compose_service="todo-v4-14",
            container_prefix="platform-todo-v4-14",
            otel_service_name="platform-todo-v4-14",
            database="todo_4_14",
            pg_role="todo_4_14_app",
            redis_key_prefix="canary:v4-14:probe:",
            s3_key_prefix="canary/v4-14/",
            primary=True,
        ),
    )


def test_slot_v4_13_targets_isolated_service_db_and_probe(monkeypatch) -> None:
    monkeypatch.setattr(
        "common.deploy.canary_pin.load_canary_slots",
        lambda root=None: _synthetic_two_slots(),
    )
    fresh = _relative_ts(30, now=FIXED_NOW)
    stdout = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
        sdk="4.13.2",
    )

    report, commands = _verify_with_canned_ssh(
        "staging", stdout, slot="v4-13", require_llm=False
    )

    assert len(commands) == 1
    cmd = commands[0]
    assert report.all_ok is True, report
    assert "platform-todo-v4-13-staging" in cmd
    assert "'platform-todo-v4-13'" in cmd
    assert "todo_v4_13_app" in cmd
    assert "todo_v4_13" in cmd
    assert "todo-v4-13-canary-status" in cmd


def test_restart_grace_seconds_covers_start_period_and_probe_interval() -> None:
    from common.observability.canary_verify import RESTART_GRACE_SECONDS

    assert RESTART_GRACE_SECONDS == 105
    started_iso = (FIXED_NOW - timedelta(seconds=800)).strftime("%Y-%m-%dT%H:%M:%SZ")
    within_grace = _signal(ok=10, fail=1, fail_age=800 - 105, ok_age=30)
    ok_report = _monitoring_report(
        within_grace, environment="production", container_started_at=started_iso
    )
    assert ok_report.monitoring.ok is True

    beyond_grace = _signal(ok=10, fail=1, fail_age=800 - 106, ok_age=30)
    fail_report = _monitoring_report(
        beyond_grace, environment="production", container_started_at=started_iso
    )
    assert fail_report.monitoring.ok is False


def test_all_slots_cli_verifies_primary_and_secondary_slots(monkeypatch) -> None:
    monkeypatch.setattr(
        "common.deploy.canary_pin.load_canary_slots",
        lambda root=None: _synthetic_two_slots(),
    )
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        alerts=PillarResult(ok=True, summary="a"),
        installed_sdk="4.13.0",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging", "--deep", "--all-slots"]) == 0
    assert len(mock_verify.call_args_list) == 2
    assert mock_verify.call_args_list[0].kwargs["slot"] is None
    assert mock_verify.call_args_list[0].kwargs["require_llm"] is True
    assert mock_verify.call_args_list[1].kwargs["slot"] == "v4-13"
    assert mock_verify.call_args_list[1].kwargs["require_llm"] is False


def test_app_peer_pillar_accepts_versioned_slot_service_name_and_rejects_other_slot() -> (
    None
):
    """_evaluate_app_peer_pillar accepts the target slot's service name and rejects a mismatched slot."""
    from common.observability.canary_verify import _evaluate_app_peer_pillar

    worker_v413 = (
        '{"logger":"platform-todo-worker","service.name":"platform-todo-v4-13"}\n'
        '{"ok":true,"status_code":200,"service":"platform-todo-v4-13"}\n'
        "__EXIT__=0"
    )
    ok_res = _evaluate_app_peer_pillar(
        sections={
            "WORKER": worker_v413,
            "SCHEMA_CHECK": "ROLLBACK_CLASS: A\n__EXIT__=0",
        },
        installed_sdk="4.13.0",
        require_app_peer=True,
        expected_service_name="platform-todo-v4-13",
    )
    assert ok_res.ok is True, ok_res.summary

    worker_v411 = (
        '{"logger":"platform-todo-worker","service.name":"platform-todo-v4-11"}\n'
        '{"ok":true,"status_code":200,"service":"platform-todo-v4-11"}\n'
        "__EXIT__=0"
    )
    bad_res = _evaluate_app_peer_pillar(
        sections={
            "WORKER": worker_v411,
            "SCHEMA_CHECK": "ROLLBACK_CLASS: A\n__EXIT__=0",
        },
        installed_sdk="4.13.0",
        require_app_peer=True,
        expected_service_name="platform-todo-v4-13",
    )
    assert bad_res.ok is False
    assert "worker health result missing or failed" in bad_res.summary


def test_verify_canary_matches_expected_version_against_git_sha_and_queries_observed_service_version() -> (
    None
):
    """verify_canary accepts expected_version matching health git_sha and scopes ClickHouse to observed version."""
    fresh = FIXED_NOW.strftime("%Y-%m-%d %H:%M:%S")
    base_ok = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    matched, commands = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body={"ok": True, "version": "v4.13.0", "git_sha": "397af77f"},
        expected_version="397af77f",
    )
    assert matched.monitoring.ok is True, matched.monitoring.summary
    assert matched.all_ok is True, matched
    assert "'v4.13.0'" in commands[0]

    stale, _ = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body={"ok": True, "version": "v4.13.0", "git_sha": "oldsha99"},
        expected_version="397af77f",
    )
    assert stale.monitoring.ok is False
    assert "public_health=fail" in stale.monitoring.summary


def test_fallback_of_a_red_health_check_is_the_slot_version_not_the_commit_sha() -> (
    None
):
    """A red health check gives no observed version. The telemetry queries read the
    `service.version` that the slot writes, not the commit SHA of the release (#2218)."""
    fresh = FIXED_NOW.strftime("%Y-%m-%d %H:%M:%S")
    base_ok = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    sha = "3c8c801f1713609c17bb37e765376f4e2740ba4d"
    report, commands = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body={"ok": False},
        expected_version=sha,
        expected_sdk="9.8.7",
        require_llm=True,
    )
    assert report.monitoring.ok is False
    assert "public_health=fail (ok=False)" in report.monitoring.summary
    metrics_sql = _remote_query(commands[0], "CANARY_METRICS", "CONTAINER_STARTED_AT")
    assert "resource_attrs['service.version'] = 'v9.8.7'" in metrics_sql, metrics_sql
    assert sha not in commands[0]
    assert (
        commands[0].count("'v9.8.7'") >= 5
    )  # traces, logs, metrics, GenAI spans and metrics


@pytest.mark.parametrize(
    ("health_body", "kwargs", "version"),
    [
        # A green check without a reported version: the version that the slot writes.
        ({"ok": True}, {"expected_sdk": "9.8.7"}, "v9.8.7"),
        # No safe slot version: the expected version is the last fallback.
        (
            {"ok": False},
            {"expected_sdk": "not a version", "expected_version": "v1.2.3"},
            "v1.2.3",
        ),
        ({"ok": False}, {"expected_sdk": "", "expected_version": "v1.2.3"}, "v1.2.3"),
    ],
)
def test_fallback_order_when_no_version_is_observed(
    health_body: dict[str, object], kwargs: dict[str, str], version: str
) -> None:
    fresh = FIXED_NOW.strftime("%Y-%m-%d %H:%M:%S")
    base_ok = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    _, commands = _verify_with_canned_ssh(
        "staging", base_ok, health_body=health_body, **kwargs
    )
    metrics_sql = _remote_query(commands[0], "CANARY_METRICS", "CONTAINER_STARTED_AT")
    assert f"resource_attrs['service.version'] = '{version}'" in metrics_sql, (
        metrics_sql
    )


@pytest.mark.parametrize(
    ("health_body", "health_error", "reason"),
    [
        (
            None,
            urllib.error.HTTPError("u", 404, "Not Found", Message(), None),
            "HTTP 404",
        ),
        (
            None,
            urllib.error.URLError(TimeoutError("timed out")),
            "URLError: <urlopen error timed out>",
        ),
        ({"ok": "yes"}, None, "ok='yes'"),
        (
            {"ok": True, "version": "v1.2.3", "git_sha": "oldsha99"},
            None,
            "version 'v1.2.3' and git_sha 'oldsha99' are not 'abc1234'",
        ),
    ],
)
def test_health_reason_names_why_public_health_is_red(
    health_body: dict[str, object] | None,
    health_error: BaseException | None,
    reason: str,
) -> None:
    """The train records only the summary, so the summary names the cause (#2218)."""
    fresh = FIXED_NOW.strftime("%Y-%m-%d %H:%M:%S")
    base_ok = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    report, _ = _verify_with_canned_ssh(
        "staging",
        base_ok,
        health_body=health_body,
        health_error=health_error,
        expected_version="abc1234",
    )
    assert report.monitoring.ok is False
    assert f"public_health=fail ({reason})," in report.monitoring.summary
    assert report.monitoring.details["health_reason"] == reason


def test_ssh_cmd_retries_transient_255_transport_drop_only(monkeypatch) -> None:
    """ssh_cmd retries exit 255 transport drops up to 3 attempts and does not retry remote exits."""
    import subprocess
    from common.deploy.vps_ssh import ssh_cmd

    sleeps: list[float] = []
    outcomes = [
        subprocess.CompletedProcess(["ssh"], 255, "", "kex_exchange_identification"),
        subprocess.CompletedProcess(["ssh"], 255, "", "connection reset"),
        subprocess.CompletedProcess(["ssh"], 0, "ok\n", ""),
    ]
    calls = 0

    def _fake_run(args, **_kwargs):
        nonlocal calls
        seen_args.append(list(args))
        res = outcomes[calls]
        calls += 1
        return res

    seen_args: list[list[str]] = []
    monkeypatch.setattr("common.deploy.vps_ssh.subprocess.run", _fake_run)
    rc, out, _err = ssh_cmd("echo hi", "1.2.3.4", "root", "", sleep=sleeps.append)
    assert (rc, out, calls, sleeps) == (0, "ok\n", 3, [2.0, 4.0])
    assert "StrictHostKeyChecking=no" in seen_args[0]
    assert "LogLevel=ERROR" in seen_args[0]

    # Non-255 remote command failures must return immediately without retrying.
    non_255_calls = 0
    non_255_sleeps: list[float] = []

    def _fail_remote(*_args, **_kwargs):
        nonlocal non_255_calls
        non_255_calls += 1
        return subprocess.CompletedProcess(["ssh"], 1, "", "remote error")

    monkeypatch.setattr("common.deploy.vps_ssh.subprocess.run", _fail_remote)
    rc2, _out2, err2 = ssh_cmd(
        "false", "1.2.3.4", "root", "", sleep=non_255_sleeps.append
    )
    assert (rc2, err2, non_255_calls, non_255_sleeps) == (1, "remote error", 1, [])


def test_verify_canary_resolves_primary_slot_from_release_ref_not_ahead_checkout(
    tmp_path,
) -> None:
    """verify_canary inspects slots.yaml from the served/promoted release ref, not ahead HEAD."""
    import subprocess

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
    )

    stack = repo / "platform/30.todo"
    stack.mkdir(parents=True, exist_ok=True)
    digest_14 = "sha256:" + "1".ljust(64, "a")
    digest_15 = "sha256:" + "2".ljust(64, "b")

    (stack / "slots.yaml").write_text(
        "slots:\n"
        "- slot: v4-14\n"
        "  version: 4.14.4\n"
        f"  digest: {digest_14}\n"
        "  database: todo_4_14\n"
        "  pg_role: todo_4_14_app\n"
        "  primary: true\n",
        encoding="utf-8",
    )
    (stack / "compose.yaml").write_text(
        "services:\n  todo-v4-14:\n"
        f"    image: ghcr.io/wangzitian0/infra2-canary-todo:v4.14.4@{digest_14}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v3.2.81"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.81"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "production/v3.2.81"], check=True)

    # Ahead checkout (`main`) moves primary slot to v4-15 (4.15.0).
    (stack / "slots.yaml").write_text(
        "slots:\n"
        "- slot: v4-14\n"
        "  version: 4.14.4\n"
        f"  digest: {digest_14}\n"
        "  database: todo_4_14\n"
        "  pg_role: todo_4_14_app\n"
        "  primary: false\n"
        "- slot: v4-15\n"
        "  version: 4.15.0\n"
        f"  digest: {digest_15}\n"
        "  database: todo_v4_15\n"
        "  pg_role: todo_v4_15_app\n"
        "  primary: true\n",
        encoding="utf-8",
    )
    (stack / "compose.yaml").write_text(
        "services:\n"
        "  todo-v4-14:\n"
        f"    image: ghcr.io/wangzitian0/infra2-canary-todo:v4.14.4@{digest_14}\n"
        "  todo-v4-15:\n"
        f"    image: ghcr.io/wangzitian0/infra2-canary-todo:v4.15.0@{digest_15}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v3.2.82"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.82"], check=True)

    from common.deploy.canary_pin import CanaryPinError

    captured: list[str] = []

    def fake_ssh(script, host, user, key_path, port):
        captured.append(script)
        return (
            0,
            _with_app_peer_sections(
                _canned_stdout(
                    traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
                    logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
                    environment="production",
                    sdk="4.14.4",
                ),
                worker=(
                    '{"logger":"platform-todo-worker","service.name":"platform-todo-v4-14"}\n'
                    '{"ok":true,"status_code":200,"service":"platform-todo-v4-14"}\n'
                    "__EXIT__=0"
                ),
                schema_check="ROLLBACK_CLASS: A\n__EXIT__=0",
            ),
            "",
        )

    with (
        patch(
            "common.observability.canary_verify._resolve_ssh_credentials",
            return_value=("h", "u", "/tmp/k", 22),
        ),
        patch("common.observability.canary_verify._ssh_cmd", side_effect=fake_ssh),
        patch("common.observability.canary_verify.urllib.request.urlopen") as mock_open,
    ):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = json.dumps({"ok": True}).encode()
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        mock_open.return_value = resp
        report = verify_canary(
            "production",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="v3.2.81",
        )

    assert report.expected_sdk == "4.14.4"
    assert report.all_ok is True
    assert "platform-todo-v4-14" in captured[0]
    assert "platform-todo-v4-15" not in captured[0]

    # CLI `--env production` resolves served release ref even when `--expected-sdk` is passed,
    # and fails closed when no served production marker can be resolved.
    pass_report = CanaryRealityReport(
        environment="production",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        alerts=PillarResult(ok=True, summary="a"),
        installed_sdk="4.14.4",
    )
    with (
        patch(
            "common.observability.canary_verify._resolve_served_release_ref",
            return_value="production/v3.2.81",
        ),
        patch(
            "common.observability.canary_verify.verify_canary",
            return_value=pass_report,
        ) as mock_cli_verify,
    ):
        assert main(["--env", "production", "--expected-sdk", "4.14.4"]) == 0
    assert mock_cli_verify.call_args.kwargs["release_ref"] == "production/v3.2.81"

    with patch(
        "common.observability.canary_verify._resolve_served_release_ref",
        return_value="",
    ):
        assert main(["--env", "production", "--expected-sdk", "4.14.4"]) == 1

    # Invalid explicit release_ref fails closed in both verify_canary and CLI `--all-slots`.
    with pytest.raises(ValueError, match="nonexistent-ref"):
        verify_canary(
            "staging",
            expected_sdk="4.15.0",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="nonexistent-ref",
        )
    with patch(
        "common.deploy.canary_pin.load_canary_slots",
        side_effect=AssertionError("must not fall back to checkout load_canary_slots"),
    ):
        assert (
            main(
                ["--env", "staging", "--release-ref", "nonexistent-ref", "--all-slots"]
            )
            == 1
        )

    # Malformed slots.yaml or compose image mismatch at a tag raises CanaryPinError instead
    # of falling back to legacy platform-todo.
    (stack / "slots.yaml").write_text("slots: [\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "bad yaml"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.83"], check=True)
    with pytest.raises(CanaryPinError):
        verify_canary(
            "staging",
            expected_sdk="4.15.0",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="v3.2.83",
        )

    (stack / "slots.yaml").write_text(
        "slots:\n"
        "- slot: v4-15\n"
        "  version: 4.15.0\n"
        f"  digest: {digest_15}\n"
        "  database: todo_v4_15\n"
        "  pg_role: todo_v4_15_app\n"
        "  primary: true\n",
        encoding="utf-8",
    )
    (stack / "compose.yaml").write_text(
        "services:\n  todo-v4-15:\n"
        f"    image: ghcr.io/wangzitian0/infra2-canary-todo:v4.14.4@{digest_14}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "platform"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "mismatched compose"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.84"], check=True)
    with pytest.raises(CanaryPinError, match="image"):
        verify_canary(
            "staging",
            expected_sdk="4.15.0",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="v3.2.84",
        )


class _FakeOpener:
    """Answers the SSO probe with one status or one error, with no network."""

    def __init__(self, outcome):
        self.outcome = outcome

    def open(self, _req, timeout):
        assert timeout == 5.0
        if isinstance(self.outcome, Exception):
            raise self.outcome
        resp = MagicMock()
        resp.status = self.outcome
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (302, (True, 302)),
        (401, (True, 401)),
        (403, (True, 403)),
        (200, (False, 200)),
        (500, (False, 500)),
        (TimeoutError("timed out"), (False, "timed out")),
    ],
)
def test_the_sso_probe_passes_only_a_protected_answer(
    monkeypatch, outcome, expected
) -> None:
    """A redirect or a refusal proves SSO; a 200, a 5xx or a timeout does not (#2194)."""
    import urllib.error

    import common.observability.canary_verify as cv

    if isinstance(outcome, int) and outcome != 200:
        outcome = urllib.error.HTTPError(
            "https://todo.example/api/todos/summary", outcome, "x", None, None
        )
    monkeypatch.setattr(
        cv.urllib.request, "build_opener", lambda *_h: _FakeOpener(outcome)
    )
    assert REAL_SSO_PROBE("todo.example") == expected


def test_the_guard_refuses_a_socket_and_the_remote_marker_read() -> None:
    """`_no_network` refuses a Python socket and answers the remote marker read
    offline (#2194). A `git` subprocess of another kind is not covered."""
    from common.deploy import release_markers

    assert release_markers.remote_production_marker(repo_root=".") is None
    import socket

    with pytest.raises(AssertionError, match="network connection"):
        socket.create_connection(("todo.zitian.party", 443), timeout=1)


@pytest.mark.parametrize(
    ("answers", "expected_ok", "tries"),
    [
        ([(200, (True, 302))], True, 1),
        ([("timed out", (False, "timed out")), (200, (True, 302))], True, 2),
        ([(200, (False, 200))] * 4, False, 4),
        ([(502, (True, 302))] * 4, False, 4),
    ],
)
def test_public_ingress_needs_health_200_and_a_protected_summary(
    monkeypatch, answers, expected_ok, tries
) -> None:
    """#2194: a blip gets another try; an open summary or a dead health route stays red."""
    import common.observability.canary_verify as cv

    queue = list(answers)
    current: list[tuple] = []

    def health(_domain, timeout=5.0):
        current[:] = [queue.pop(0)]
        return current[0][0]

    monkeypatch.setattr(cv, "_public_health_status", health)
    monkeypatch.setattr(
        cv, "_probe_public_summary_sso", lambda _d, timeout=5.0: current[0][1]
    )
    pauses: list[float] = []
    ok, detail = cv.probe_public_ingress("todo.zitian.party", sleep=pauses.append)
    assert ok is expected_ok, detail
    assert len(answers) - len(queue) == tries
    assert pauses == [cv.PUBLIC_PROBE_PAUSE_SECONDS] * (tries - 1)
    assert detail.startswith("todo.zitian.party: GET /api/health ")


@pytest.mark.parametrize(
    ("answers", "expected_ok", "tries"),
    [
        ([200], True, 1),
        ([502], True, 1),
        (["timed out", 302], True, 2),
        (
            ["timed out", "Name or service not known", "timed out", "timed out"],
            False,
            4,
        ),
    ],
)
def test_public_edge_passes_any_http_answer_and_fails_none(
    monkeypatch, answers, expected_ok, tries
) -> None:
    """#2194: a 5xx of a broken Canary passes, so a repair deploy is not stopped; no
    answer at all is a fault outside infra2."""
    import common.observability.canary_verify as cv

    queue = list(answers)
    monkeypatch.setattr(cv, "_public_edge_status", lambda _d, timeout=5.0: queue.pop(0))
    # The edge check must not read `/api/health`: a hung Canary would make it red.
    monkeypatch.setattr(
        cv, "_public_health_status", lambda *_a, **_k: pytest.fail("health is the app")
    )
    pauses: list[float] = []
    ok, detail = cv.probe_public_edge("todo-staging.zitian.party", sleep=pauses.append)
    assert ok is expected_ok, detail
    assert len(answers) - len(queue) == tries
    assert pauses == [cv.PUBLIC_PROBE_PAUSE_SECONDS] * (tries - 1)
    if not ok:
        assert detail.startswith(
            "external: no HTTP answer from the edge of todo-staging"
        )


def test_canary_verify_openpanel_pillar_staging_pass_and_failures() -> None:
    """Pillar 8 fails closed on missing setGlobalProperties/legacy init/0 events and skips 4.14."""
    ts_tr = f"500\t{_relative_ts(60, now=FIXED_NOW)}"
    ts_lg = f"100\t{_relative_ts(120, now=FIXED_NOW)}"
    base = _canned_stdout(
        traces=ts_tr,
        logs=ts_lg,
        environment="staging",
        sdk="4.15.7",
    )

    good_op = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": true, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": false, '
        '"todo_post_status": 201, "todo_delete_status": 200, "error": ""}\n'
        "CH_EVENT_COUNT=1\n"
    )
    ok_report, cmds = _verify_with_canned_ssh(
        "staging", base + good_op, expected_sdk="4.15.7"
    )
    assert ok_report.all_ok is True
    assert ok_report.openpanel.ok is True
    assert "canary_todo_created=1" in ok_report.openpanel.summary
    assert "=== OPENPANEL ===" in cmds[0]

    bad_legacy = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": false, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": true, "has_legacy_args_push": true, '
        '"todo_post_status": null, "todo_delete_status": null, "error": ""}\n'
        "CH_EVENT_COUNT=0\n"
    )
    fail_legacy, _ = _verify_with_canned_ssh(
        "staging", base + bad_legacy, expected_sdk="4.15.7"
    )
    assert fail_legacy.all_ok is False
    assert fail_legacy.openpanel.ok is False
    assert "openpanel" in fail_legacy.red_pillars()
    assert "setGlobalProperties" in fail_legacy.openpanel.summary
    assert "legacy globalProperties" in fail_legacy.openpanel.summary
    assert "push(arguments)" in fail_legacy.openpanel.summary

    bad_ch = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": true, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": false, '
        '"todo_post_status": 201, "todo_delete_status": 200, "error": ""}\n'
        "CH_EVENT_COUNT=0\n"
    )
    fail_ch, _ = _verify_with_canned_ssh(
        "staging", base + bad_ch, expected_sdk="4.15.7"
    )
    assert fail_ch.all_ok is False
    assert fail_ch.openpanel.ok is False
    assert "0 canary_todo_created events" in fail_ch.openpanel.summary

    legacy_base = _canned_stdout(
        traces=ts_tr,
        logs=ts_lg,
        environment="staging",
        sdk="4.14.4",
    )
    legacy_report, _ = _verify_with_canned_ssh(
        "staging", legacy_base + bad_legacy, expected_sdk="4.14.4"
    )
    assert legacy_report.all_ok is True
    assert legacy_report.openpanel.ok is True
    assert "skipped for legacy SDK 4.14.4" in legacy_report.openpanel.summary


def test_canary_verify_openpanel_pillar_production_read_only() -> None:
    """Production verifies HTML + existing round-trip events without creating test todos."""
    ts_tr = f"500\t{_relative_ts(60, now=FIXED_NOW)}"
    ts_lg = f"100\t{_relative_ts(120, now=FIXED_NOW)}"
    base = _canned_stdout(
        traces=ts_tr,
        logs=ts_lg,
        environment="production",
        sdk="4.15.7",
    )
    prod_ok_sec = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": true, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": false, '
        '"todo_post_status": null, "todo_delete_status": null, "error": ""}\n'
        "CH_ROUNDTRIP_COUNT=2\n"
    )
    prod_ok, cmds = _verify_with_canned_ssh(
        "production", base + prod_ok_sec, expected_sdk="4.15.7"
    )
    assert prod_ok.all_ok is True
    assert prod_ok.openpanel.ok is True
    assert "roundtrip_events=2" in prod_ok.openpanel.summary
    assert "infra_observability_roundtrip_canary" in cmds[0]

    prod_fail_sec = prod_ok_sec.replace("CH_ROUNDTRIP_COUNT=2", "CH_ROUNDTRIP_COUNT=0")
    prod_fail, _ = _verify_with_canned_ssh(
        "production", base + prod_fail_sec, expected_sdk="4.15.7"
    )
    assert prod_fail.all_ok is False
    assert prod_fail.openpanel.ok is False
    assert "infra_observability_roundtrip_canary" in prod_fail.openpanel.summary
