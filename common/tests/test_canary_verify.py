"""Unit tests for Canary Todo 4-pillar verification tool."""

from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import sys
import threading
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from common.core.registry import service_attrs
from common.deploy.canary_lines import canary_lines, version_key
from common.observability import local_ledger, signoz_queries
from common.observability.canary_verify import (
    CanaryRealityReport,
    PillarResult,
    _evaluate_freshness,
    _probe_public_summary_sso as REAL_SSO_PROBE,
    _resolve_locked_sdk_version,
    _resolve_ssh_credentials,
    main,
    verify_canary,
    _openpanel_probe_command,
    _summary_probe_command,
    _parse_stream_summary,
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
    canary_metrics: str | None = None,
    ledger: str = DEFAULT_LEDGER_LINE,
    status: str = HEALTHY_STATUS_LINE,
    environment: str = "production",
    container_started_at: str | None = None,
    openpanel: str | None = None,
    **_ignored: object,
) -> str:
    metrics_line = canary_metrics or f"6\t6\t{_relative_ts(30, now=FIXED_NOW)}"
    started_section = (
        f"=== CONTAINER_STARTED_AT ===\n{container_started_at}\n"
        if container_started_at is not None
        else ""
    )
    if openpanel is None:
        if environment == "staging":
            op_body = (
                '{"html_ok": true, "has_set_global": true, "has_op1": true, '
                '"has_client_id": true, "has_legacy_init_global": false, '
                '"todo_post_status": 201, "todo_delete_status": 200, "error": ""}\n'
                "CH_EVENT_COUNT=1"
            )
        else:
            op_body = (
                '{"html_ok": true, "has_set_global": true, "has_op1": true, '
                '"has_client_id": true, "has_legacy_init_global": false, '
                '"todo_post_status": null, "todo_delete_status": null, "error": ""}\n'
                "CH_ROUNDTRIP_COUNT=1"
            )
    else:
        op_body = openpanel
    openpanel_section = (
        f"=== OPENPANEL ===\n{op_body}\n" if op_body else "=== OPENPANEL ===\n"
    )
    return (
        "=== STATUS ===\n"
        f"{status}\n"
        "=== TRACES ===\n"
        f"{traces}\n"
        "=== LOGS ===\n"
        f"{logs}\n"
        "=== LEDGER ===\n"
        f"{ledger}\n"
        "=== CANARY_METRICS ===\n"
        f"{metrics_line}\n"
        f"{started_section}"
        f"{openpanel_section}"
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
    )


def _verify_with_canned_ssh(
    environment: str,
    stdout: str,
    health_body: object = None,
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

    default_sdk = (
        kwargs.get("expected_sdk")
        if kwargs.get("expected_sdk") is not None
        else _resolve_locked_sdk_version(
            environment=environment,
            repo_root=kwargs.get("repo_root"),  # type: ignore[arg-type]
            slot=kwargs.get("slot"),  # type: ignore[arg-type]
        )
    )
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
        body: object = health_body
        if not isinstance(health_body, (dict, type(None))):
            pass  # served as given: JSON that is not an object
        else:
            body = dict(
                {"ok": True, "sdk_version": default_sdk}
                if health_body is None
                else health_body
            )
            # As the Canary route answers: `status` follows the verdict that `ok` gives.
            body.setdefault(
                "status", "healthy" if body.get("ok") is True else "unhealthy"
            )
        mock_resp.read.return_value = json.dumps(body).encode()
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
        ("sdk", {"health_sdk": "0.0.1-mismatch"}, "0.0.1-mismatch"),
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
    health_body = (
        {"ok": True, "sdk_version": stdout_kwargs["health_sdk"]}
        if "health_sdk" in stdout_kwargs
        else None
    )
    kwargs = {
        k: v
        for k, v in stdout_kwargs.items()
        if k not in ("traces", "logs", "health_sdk")
    }
    stdout = _canned_stdout(traces=traces, logs=logs, **kwargs)
    report, _ = _verify_with_canned_ssh("staging", stdout, health_body=health_body)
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
    # With no slot, the queries name the Canary of the newest SDK line that the
    # environment runs (`harness/apps.yaml` and `harness/repos.yaml`). A line that its
    # Deployer keeps out of production does not run there.
    attrs = service_attrs()
    lines = [
        line
        for line in canary_lines()
        if environment != "production" or not attrs[line.service].not_yet_in_production
    ]
    newest = max(lines, key=lambda line: version_key(line.version))
    expected_service = f"{newest.instance.replace('_', '-')}-app"
    assert f"'{expected_service}'" in traces_sql
    assert f"'{expected_service}'" in logs_sql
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
    _r1, staging_cmds = _verify_with_canned_ssh("staging", stdout, slot="todo_v4_18")
    _r2, production_cmds = _verify_with_canned_ssh(
        "production", stdout, slot="todo_v4_18"
    )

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
    report = _monitoring_report(
        _signal(fail_age=fail_age, ok_age=30), environment="production"
    )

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

    assert _monitoring_report(signal, environment="production").monitoring.ok is True
    assert (
        _monitoring_report(
            signal, environment="production", max_age_seconds=7200
        ).monitoring.ok
        is False
    )
    assert (
        _monitoring_report(
            signal, environment="production", max_age_seconds=4999
        ).monitoring.ok
        is True
    )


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
    assert (
        _monitoring_report(old_restart, environment="production").monitoring.ok is True
    )
    assert (
        _monitoring_report(recent_restart, environment="production").monitoring.ok
        is False
    )
    assert (
        _monitoring_report(recent_restart, environment="staging").monitoring.ok is True
    )


def test_staging_steady_recovery_requires_clean_soak_and_fresh_ok_and_never_relaxes_prod() -> (
    None
):
    from common.observability.canary_verify import (
        STAGING_RECOVERY_MAX_OK_AGE_SECONDS,
        STAGING_RECOVERY_SOAK_SECONDS,
    )

    assert STAGING_RECOVERY_SOAK_SECONDS == 300
    assert STAGING_RECOVERY_MAX_OK_AGE_SECONDS == 180

    # 300s clean soak with fresh ok <= 180s recovers on Staging, never on Production.
    recovered = _signal(ok=371, fail=16, fail_age=330, ok_age=30)
    st_report = _monitoring_report(recovered, environment="staging")
    assert st_report.monitoring.ok is True
    assert "recovered after 300s clean probes" in st_report.monitoring.summary
    assert (
        st_report.monitoring.details["ledger_check"]["recovered_steady_state"] is True
    )
    assert (
        _monitoring_report(recovered, environment="production").monitoring.ok is False
    )

    # Flapping / recent failure (< 300s clean soak) stays red on Staging.
    flapping = _signal(ok=371, fail=16, fail_age=329, ok_age=30)
    assert _monitoring_report(flapping, environment="staging").monitoring.ok is False

    # Dead probe runner (ok_age > 180s) stays red even when clean soak >= 300s.
    stale_ok = _signal(ok=371, fail=16, fail_age=600, ok_age=181)
    assert _monitoring_report(stale_ok, environment="staging").monitoring.ok is False

    # Active outage (last_ok <= last_fail) stays red.
    active = _signal(ok=371, fail=16, fail_age=200, ok_age=250)
    assert _monitoring_report(active, environment="staging").monitoring.ok is False


# --- SDK version resolved from the release ref's Canary image pin (#1289, #247) -----


def _write_pin(repo, version: str) -> None:
    """Write one App-path Canary row of SDK ``version`` in ``harness/apps.yaml`` and ``harness/repos.yaml``."""
    harness = repo / "harness"
    harness.mkdir(parents=True, exist_ok=True)
    major, minor, _ = version.split(".")
    app_id = f"todo_v{major}_{minor}"
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        f"  - id: {app_id}\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        f"    release_line: v{major}.{minor}\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        f"      {app_id}/app:\n"
        f"        release_tag: v{version}\n",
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
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v1.2.41"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.41"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "production/v1.2.41"], check=True)

    # v1.2.44 (newest release tag): SDK 3.7.1
    _write_pin(repo, "3.7.1")
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v1.2.44"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.44"], check=True)

    # main (unreleased HEAD): SDK 3.7.3
    _write_pin(repo, "3.7.3")
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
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
    prod_report, _ = _verify_with_canned_ssh(
        "production",
        prod_stdout,
        health_body={"ok": True, "sdk_version": "3.6.0"},
        repo_root=repo,
    )
    assert prod_report.sdk.ok is True
    assert prod_report.expected_sdk == "3.6.0"
    assert prod_report.all_ok is True

    # Mutation: move the production marker to v1.2.44 (3.7.1) -> SDK check fails
    subprocess.run(
        ["git", "-C", str(repo), "tag", "-f", "production/v1.2.44"],
        check=True,
    )
    mutated_report, _ = _verify_with_canned_ssh(
        "production",
        prod_stdout,
        health_body={"ok": True, "sdk_version": "3.6.0"},
        repo_root=repo,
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
    subprocess.run(["git", "-C", str(author), "add", "harness"], check=True)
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
    subprocess.run(["git", "-C", str(author), "add", "harness"], check=True)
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
        report_sso, sso_cmds = _verify_with_canned_ssh(
            "staging",
            _with_llm_sections(base, non_stream=pass_body),
            expected_sdk=locked,
            require_llm=True,
        )
        assert report_sso.llm.ok is False
        assert report_sso.llm.details.get("sso_ok") is False
        assert "unprotected" in report_sso.llm.summary
        # Zero-token SSO-first pre-probe skips paid in-container LLM commands (#2428).
        assert len(sso_cmds) == 1
        assert "=== LLM_SUMMARY ===" not in sso_cmds[0]
        assert "=== LLM_SUMMARY_STREAM ===" not in sso_cmds[0]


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


def test_canary_verify_hardening_gates_metrics_ledger_day_and_platform_deps() -> None:
    """Verify hardened Phase 2 gates fail closed under single mutations."""
    fresh = _relative_ts(60, now=FIXED_NOW)

    # 1. Missing canary metrics fails monitoring pillar.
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
        health_body={
            "ok": True,
            "version": "abc1234",
            "sdk_version": _resolve_locked_sdk_version(environment="staging"),
        },
        expected_version="abc1234",
    )
    assert match_ver.monitoring.ok is True
    assert match_ver.all_ok is True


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
    fast_stdout = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    ).split("=== LLM_SUMMARY ===")[0]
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
    from common.deploy import deploy_guard_audit

    ok = PillarResult(ok=True, summary="ok")

    def report(**red: str) -> CanaryRealityReport:
        pillars = {
            name: PillarResult(ok=False, summary=red[name]) if name in red else ok
            for name in ("tracking", "logs", "monitoring", "sdk", "llm")
        }
        return CanaryRealityReport(
            environment="staging", all_ok=not red, installed_sdk="4.14.3", **pillars
        )

    reports = [report(llm="no provider", sdk="wrong sdk"), report(logs="stale")]
    monkeypatch.setattr(
        "common.observability.canary_verify.verify_canary",
        lambda *_a, **_k: reports.pop(0),
    )
    monkeypatch.setattr(
        "common.deploy.canary_lines.canary_lines",
        lambda *_a, **_k: _synthetic_two_lines(),
    )
    path = tmp_path / "findings.json"
    monkeypatch.setenv(deploy_guard_audit.FINDINGS_ENV, str(path))
    assert main(["--env", "staging", "--all-slots"]) == 1
    assert json.loads(path.read_text()) == {
        "todo_v4_14:sdk": "wrong sdk",
        "todo_v4_14:llm": "no provider",
        "todo_v4_13:logs": "stale",
    }


@pytest.mark.parametrize(
    ("answer", "finding"),
    [
        (
            (1, "=== STATUS ===\n{}\n=== TRACES ===\n", "Traceback:\nNo module\n"),
            {"remote:TRACES": "No module"},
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
        report = verify_canary("staging", expected_sdk="4.19.1")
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
                installed_sdk="4.19.1",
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


# A fake `docker` for the LLM block of the remote script. The summary probes pass. The
# span table holds the two error spans of an earlier call (second 100) and the spans of
# this call (second 201), which reach ClickHouse at the third read. A query parameter
# bound by `timestamp >= toDateTime({<name>:UInt32})` filters on the start second.
_FAKE_DOCKER = """
import os, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] != ["exec", "platform-clickhouse"]:
    print('{"status": "pass", "input_tokens": 120, "output_tokens": 35}')
    raise SystemExit(0)
query = args[args.index("--query") + 1]
if "gen_ai.client" in query:
    print("2\\t2")
    raise SystemExit(0)
state = Path(os.environ["FAKE_SPAN_READS"])
reads = len(state.read_text().splitlines()) + 1 if state.exists() else 1
since = 0
for arg in args:
    if arg.startswith("--param_"):
        name, value = arg[len("--param_"):].split("=", 1)
        if "timestamp >= toDateTime({" + name + ":UInt32})" in query:
            since = int(value)
with state.open("a") as fh:
    fh.write(f"{since}\\n")
# (start second, invoke, chat, aligned, cost, first read that sees the span)
spans = [
    (100, 1, 0, 1, 0, 1),
    (100, 0, 1, 0, 0, 1),
    (201, 1, 0, 1, 0, 3),
    (201, 0, 1, 0, 1, 3),
]
seen = [s for s in spans if s[0] >= since and s[5] <= reads]
invoke, chat, aligned, cost = (sum(s[i] for s in seen) for i in (1, 2, 3, 4))
print(f"{invoke}\\t{chat}\\t{aligned}\\t0\\t{cost}")
"""


def _run_llm_block(command: str, tmp_path: Path) -> tuple[dict[str, str], list[str]]:
    """Run the LLM block of a remote script with fake `docker`, `date` and `sleep`.

    Return the printed sections and the `since` bound of each span read.
    """
    block = command[
        command.index('echo "=== LLM_') : command.index('echo "=== OPENPANEL ===')
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f"#!{sys.executable}\n{_FAKE_DOCKER}")
    (bin_dir / "date").write_text("#!/bin/sh\necho 200\n")
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    reads = tmp_path / "span-reads"
    run = subprocess.run(
        ["sh", "-c", block + "true"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_SPAN_READS": str(reads)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    sections: dict[str, str] = {}
    current = ""
    for line in run.stdout.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            current = line.strip("= ")
            sections[current] = ""
        elif current:
            sections[current] = (sections[current] + "\n" + line).strip()
    return sections, reads.read_text().splitlines() if reads.exists() else []


def test_the_span_poll_waits_for_the_spans_of_this_call(tmp_path) -> None:
    """Run 50265268485 (v4.10.46 replay): the LLM call of attempt 1 met a provider 429
    and left two error GenAI spans with no cost. The call of attempt 2 passed, but its
    cost spans were not in ClickHouse yet. The poll stopped at the first read, because
    the error spans already held invoke and chat, and the pillar was red: cost_spans=0.

    The span counts and the cost count come from one set: the spans that start at or
    after the host second before this call. The poll waits until that set holds
    invoke, chat and cost spans.
    """
    _, commands = _verify_with_canned_ssh(
        "staging",
        _canned_stdout(
            traces=f"500\t{_relative_ts(30, now=FIXED_NOW)}",
            logs=f"100\t{_relative_ts(30, now=FIXED_NOW)}",
            environment="staging",
        ),
        require_llm=True,
    )
    sections, span_reads = _run_llm_block(commands[0], tmp_path)
    assert sections["GEN_AI_SPANS"] == "1\t1\t1\t0\t1"
    assert span_reads == ["200", "200", "200"]
    assert sections["LLM_SINCE"] == "200"


def test_a_reread_judges_the_earlier_call_and_makes_no_new_call(tmp_path) -> None:
    """Run 50265268485: a try after a passed call whose evidence was not in yet reads the
    spans and metrics of that call again. It makes no LLM call; the earlier answers of
    the call are judged with the evidence that this read finds."""
    from common.observability.canary_verify import llm_call_awaiting_evidence

    call = {
        "since": 200,
        "non_stream": {"status": "pass", "input_tokens": 120, "output_tokens": 35},
        "stream": {
            "status": "pass",
            "format": "sse",
            "input_tokens": 120,
            "output_tokens": 35,
        },
    }
    base = _canned_stdout(
        traces=f"500\t{_relative_ts(30, now=FIXED_NOW)}",
        logs=f"100\t{_relative_ts(30, now=FIXED_NOW)}",
        environment="staging",
    ).split("=== LLM_SUMMARY ===")[0]

    def reread(spans_row: str) -> tuple[CanaryRealityReport, list[str]]:
        stdout = (
            f"{base}=== LLM_SINCE ===\n200\n=== GEN_AI_SPANS ===\n{spans_row}\n"
            "=== GEN_AI_METRICS ===\n2\t2\n"
        )
        return _verify_with_canned_ssh(
            "staging", stdout, require_llm=True, llm_call=call
        )

    green, commands = reread("1\t1\t1\t0\t1")
    assert green.llm.ok is True, green.llm.summary
    assert green.all_ok is True
    assert "=== LLM_SUMMARY" not in commands[0]
    assert "llm_since=200 " in commands[0]
    assert llm_call_awaiting_evidence(green.llm) is None

    late, _ = reread("1\t1\t1\t0\t0")
    assert late.llm.ok is False
    assert llm_call_awaiting_evidence(late.llm) == call

    # Run as a shell script, the re-read polls the spans of the earlier call.
    sections, span_reads = _run_llm_block(commands[0], tmp_path)
    assert sections["GEN_AI_SPANS"] == "1\t1\t1\t0\t1"
    assert span_reads == ["200", "200", "200"]


def _synthetic_two_lines():
    from common.deploy.canary_lines import CanaryLine

    return (
        CanaryLine(
            line="4.14",
            version="4.14.3",
            service="todo_v4_14/app",
            instance="todo_v4_14",
            container_prefix="todo_v4_14-app",
            signal="todo-v4-14-app-http",
            telemetry_service="todo-v4-14-app",
            domain="zitian.party",
        ),
        CanaryLine(
            line="4.13",
            version="4.13.2",
            service="todo_v4_13/app",
            instance="todo_v4_13",
            container_prefix="todo_v4_13-app",
            signal="todo-v4-13-app-http",
            telemetry_service="todo-v4-13-app",
            domain="zitian.party",
        ),
    )


def test_slot_v4_13_targets_isolated_service_db_and_probe(monkeypatch) -> None:
    monkeypatch.setattr(
        "common.deploy.canary_lines.canary_lines",
        lambda *_a, **_k: _synthetic_two_lines(),
    )
    fresh = _relative_ts(30, now=FIXED_NOW)
    stdout = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
        sdk="4.13.2",
    )

    report, commands = _verify_with_canned_ssh(
        "staging", stdout, slot="todo_v4_13", require_llm=False
    )

    assert len(commands) == 1
    cmd = commands[0]
    assert report.all_ok is True, report
    assert "todo_v4_13-app-staging" in cmd
    assert "'todo-v4-13-app'" in cmd
    assert "todo-v4-13-app-http" in cmd


def test_restart_grace_seconds_covers_start_period_and_probe_interval() -> None:
    from common.observability.canary_verify import RESTART_GRACE_SECONDS

    assert RESTART_GRACE_SECONDS == 150
    started_iso = (FIXED_NOW - timedelta(seconds=800)).strftime("%Y-%m-%dT%H:%M:%SZ")
    within_grace = _signal(ok=10, fail=1, fail_age=800 - 150, ok_age=30)
    ok_report = _monitoring_report(
        within_grace, environment="production", container_started_at=started_iso
    )
    assert ok_report.monitoring.ok is True

    beyond_grace = _signal(ok=10, fail=1, fail_age=800 - 151, ok_age=30)
    fail_report = _monitoring_report(
        beyond_grace, environment="production", container_started_at=started_iso
    )
    assert fail_report.monitoring.ok is False


def test_all_slots_cli_verifies_primary_and_secondary_slots(monkeypatch) -> None:
    monkeypatch.setattr(
        "common.deploy.canary_lines.canary_lines",
        lambda *_a, **_k: _synthetic_two_lines(),
    )
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        installed_sdk="4.13.0",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging", "--deep", "--all-slots"]) == 0
    assert len(mock_verify.call_args_list) == 2
    assert mock_verify.call_args_list[0].kwargs["slot"] is None
    assert mock_verify.call_args_list[0].kwargs["require_llm"] is True
    assert mock_verify.call_args_list[1].kwargs["slot"] == "todo_v4_13"
    assert mock_verify.call_args_list[1].kwargs["require_llm"] is False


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
        health_body={
            "ok": True,
            "version": "v4.13.0",
            "git_sha": "397af77f",
            "sdk_version": _resolve_locked_sdk_version(environment="staging"),
        },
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
        ({"ok": True, "status": "degraded"}, None, "status='degraded'"),
        # The SDK health body (a todo after infra2-sdk#413 S5) has no `ok`.
        (
            {"status": "degraded", "checks": {"redis": {"ok": False}}},
            None,
            "status='degraded'",
        ),
        (
            {"status": "healthy", "checks": {"redis": {"ok": False}}},
            None,
            "checks not ok: redis",
        ),
        # JSON that is not an object stays a red reason, not a crash.
        ([{"status": "healthy"}], None, "body is not a JSON object"),
        ("healthy", None, "body is not a JSON object"),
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
    """verify_canary inspects Canary App manifests from the served/promoted release ref, not ahead HEAD."""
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

    harness = repo / "harness"
    harness.mkdir(parents=True, exist_ok=True)
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_18\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.18\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_18/app:\n"
        "        release_tag: v4.18.4\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v3.2.81"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.81"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "production/v3.2.81"], check=True)

    # Ahead checkout (`main`) adds todo_v4_19 (4.19.0).
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_18\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.18\n"
        "  - id: todo_v4_19\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.19\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_18/app:\n"
        "        release_tag: v4.18.4\n"
        "      todo_v4_19/app:\n"
        "        release_tag: v4.19.0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "v3.2.82"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.82"], check=True)

    captured: list[str] = []

    def fake_ssh(script, host, user, key_path, port):
        captured.append(script)
        return (
            0,
            _canned_stdout(
                traces=f"500\t{_relative_ts(60, now=FIXED_NOW)}",
                logs=f"100\t{_relative_ts(120, now=FIXED_NOW)}",
                environment="production",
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
        resp.read.return_value = json.dumps(
            {"status": "healthy", "ok": True, "sdk_version": "4.18.4"}
        ).encode()
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        mock_open.return_value = resp
        report = verify_canary(
            "production",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="v3.2.81",
        )

    assert report.expected_sdk == "4.18.4"
    assert report.all_ok is True
    assert "todo_v4_18-app" in captured[0]
    assert "todo_v4_19-app" not in captured[0]

    # CLI `--env production` resolves served release ref even when `--expected-sdk` is passed,
    # and fails closed when no served production marker can be resolved.
    pass_report = CanaryRealityReport(
        environment="production",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        installed_sdk="4.18.4",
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
        assert main(["--env", "production", "--expected-sdk", "4.18.4"]) == 0
    assert mock_cli_verify.call_args.kwargs["release_ref"] == "production/v3.2.81"

    with patch(
        "common.observability.canary_verify._resolve_served_release_ref",
        return_value="",
    ):
        assert main(["--env", "production", "--expected-sdk", "4.18.4"]) == 1

    # Invalid explicit release_ref fails closed in both verify_canary and CLI `--all-slots`.
    with pytest.raises(ValueError, match="nonexistent-ref"):
        verify_canary(
            "staging",
            expected_sdk="4.19.0",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="nonexistent-ref",
        )
    assert (
        main(["--env", "staging", "--release-ref", "nonexistent-ref", "--all-slots"])
        == 1
    )

    # Malformed apps.yaml or release_line mismatch at a tag raises ValueError.
    (harness / "apps.yaml").write_text("apps: [\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "bad yaml"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.83"], check=True)
    with pytest.raises(ValueError):
        verify_canary(
            "staging",
            expected_sdk="4.19.0",
            repo_root=repo,
            now=FIXED_NOW,
            release_ref="v3.2.83",
        )

    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_19\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.19\n",
        encoding="utf-8",
    )
    (harness / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: sdk-repo\n"
        "    path: repos/sdk\n"
        "    checkout: submodule\n"
        "    role: cross-repository-contract\n"
        "    governance: coordinated\n"
        "    source: https://github.com/example/sdk\n"
        "    release_identity: sdk-semver\n"
        "    app_releases:\n"
        "      todo_v4_19/app:\n"
        "        release_tag: v4.18.4\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "harness"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "mismatched release_line"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "tag", "v3.2.84"], check=True)
    with pytest.raises(ValueError, match="release_line"):
        verify_canary(
            "staging",
            expected_sdk="4.19.0",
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


def test_the_apps_own_refusal_is_no_proof_of_sso(monkeypatch) -> None:
    """A release with accounts answers 401 itself: without SSO it must still be red."""
    import io

    import common.observability.canary_verify as cv

    def refuse(body: bytes):
        error = urllib.error.HTTPError(
            "https://todo.example/api/todos/summary", 401, "x", None, io.BytesIO(body)
        )
        monkeypatch.setattr(
            cv.urllib.request, "build_opener", lambda *_h: _FakeOpener(error)
        )
        return REAL_SSO_PROBE("todo.example")

    assert refuse(b'{"detail":"Unauthorized"}') == (
        False,
        "401 from the app itself, not from SSO",
    )
    assert refuse(b"<html>sign in</html>") == (True, 401)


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
        ([("200 with status 'degraded'", (True, 302))] * 4, False, 4),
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
    ("http_status", "raw", "verdict"),
    [
        (200, b'{"status": "healthy"}', 200),
        (200, b'{"status": "degraded", "ok": true}', "200 with status 'degraded'"),
        (200, b'{"ok": true}', "200 with status None"),
        (200, b"<html>", "200 with a body that is not JSON"),
        (204, b"", 204),
    ],
)
def test_public_health_is_the_body_status_and_not_the_http_status(
    monkeypatch, http_status, raw, verdict
) -> None:
    """HTTP 200 says that the process answers; the body `status` says that it is healthy."""
    import common.observability.canary_verify as cv

    resp = MagicMock(status=http_status)
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    opener = MagicMock()
    opener.open.return_value = resp
    monkeypatch.setattr(cv.urllib.request, "build_opener", lambda *_h: opener)
    assert cv._public_health_status("todo.zitian.party") == verdict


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
        sdk="4.19.7",
    )

    good_op = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": true, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": false, '
        '"todo_post_status": 201, "todo_delete_status": 200, "error": ""}\n'
        "CH_EVENT_COUNT=1\n"
    )
    ok_report, cmds = _verify_with_canned_ssh(
        "staging", base + good_op, expected_sdk="4.19.7"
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
        "staging", base + bad_legacy, expected_sdk="4.19.7"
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
        "staging", base + bad_ch, expected_sdk="4.19.7"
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
    assert legacy_report.all_ok is False
    assert legacy_report.openpanel.ok is False

    empty_op_base = _canned_stdout(
        traces=ts_tr,
        logs=ts_lg,
        environment="staging",
        openpanel="",
    )
    empty_report, _ = _verify_with_canned_ssh(
        "staging", empty_op_base, expected_sdk="4.19.7"
    )
    assert empty_report.all_ok is False
    assert empty_report.openpanel.ok is False
    assert "missing" in empty_report.openpanel.summary


def test_canary_verify_openpanel_pillar_production_read_only() -> None:
    """Production verifies HTML + existing round-trip events without creating test todos."""
    ts_tr = f"500\t{_relative_ts(60, now=FIXED_NOW)}"
    ts_lg = f"100\t{_relative_ts(120, now=FIXED_NOW)}"
    base = _canned_stdout(
        traces=ts_tr,
        logs=ts_lg,
        environment="production",
        sdk="4.19.7",
    )
    prod_ok_sec = (
        "=== OPENPANEL ===\n"
        '{"html_ok": true, "has_set_global": true, "has_op1": true, '
        '"has_client_id": true, "has_legacy_init_global": false, '
        '"todo_post_status": null, "todo_delete_status": null, "error": ""}\n'
        "CH_ROUNDTRIP_COUNT=2\n"
    )
    prod_ok, cmds = _verify_with_canned_ssh(
        "production", base + prod_ok_sec, expected_sdk="4.19.7"
    )
    assert prod_ok.all_ok is True
    assert prod_ok.openpanel.ok is True
    assert "roundtrip_events=2" in prod_ok.openpanel.summary
    assert "infra_observability_roundtrip_canary" in cmds[0]
    assert "finance-production" not in cmds[0]

    prod_fail_sec = prod_ok_sec.replace("CH_ROUNDTRIP_COUNT=2", "CH_ROUNDTRIP_COUNT=0")
    prod_fail, _ = _verify_with_canned_ssh(
        "production", base + prod_fail_sec, expected_sdk="4.19.7"
    )
    assert prod_fail.all_ok is False
    assert prod_fail.openpanel.ok is False
    assert "infra_observability_roundtrip_canary" in prod_fail.openpanel.summary


def test_evaluate_platform_deps_rejects_failed_informational_dep() -> None:
    """#2280: informational deps must report pass (not just non-unconfigured) when required."""
    from common.observability.canary_verify import _evaluate_platform_deps

    status = {
        "ok": True,
        "failed": [],
        "unconfigured": [],
        "gating": ["postgres", "redis", "s3"],
        "informational": ["signoz"],
        "checks": {
            "postgres": {"status": "pass"},
            "redis": {"status": "pass"},
            "s3": {"status": "pass"},
            "signoz": {"status": "fail"},
        },
    }
    ok, detail = _evaluate_platform_deps(status, require_platform_deps=True)
    assert ok is False
    assert "informational signoz fail" in detail


def test_sdk_reads_health_payload_and_omits_legacy_ssh_sections() -> None:
    """#2280 + #2173: installed_sdk comes from /api/health sdk_version with no ALERT_BRIDGE/WORKER/SCHEMA_CHECK/SDK SSH sections."""
    fresh = _relative_ts(30, now=FIXED_NOW)
    stdout = _canned_stdout(
        traces=f"500\t{fresh}",
        logs=f"100\t{fresh}",
        environment="staging",
    )
    ok_report, commands = _verify_with_canned_ssh(
        "staging",
        stdout,
        health_body={"ok": True, "sdk_version": "4.19.8"},
        expected_sdk="4.19.8",
    )
    assert ok_report.sdk.ok is True
    assert ok_report.installed_sdk == "4.19.8"
    for marker in (
        "=== SDK ===",
        "=== ALERT_BRIDGE ===",
        "=== ALERT_BRIDGE_FEISHU ===",
        "=== WORKER ===",
        "=== SCHEMA_CHECK ===",
    ):
        assert marker not in commands[0]

    missing_sdk, _ = _verify_with_canned_ssh(
        "staging", stdout, health_body={"ok": True}, expected_sdk="4.19.8"
    )
    assert missing_sdk.installed_sdk == "unknown"
    assert missing_sdk.sdk.ok is False

    err_sdk, _ = _verify_with_canned_ssh(
        "staging",
        stdout,
        health_error=OSError("connection refused"),
        expected_sdk="4.19.8",
    )
    assert err_sdk.installed_sdk == "unknown"
    assert err_sdk.sdk.ok is False


def test_all_slots_rejects_single_expected_sdk_and_resolves_per_slot(
    monkeypatch,
) -> None:
    """#2280: --all-slots cannot share one --expected-sdk and passes expected_sdk=None per slot."""

    with pytest.raises(SystemExit) as excinfo:
        main(["--env", "staging", "--all-slots", "--expected-sdk", "4.19.8"])
    assert excinfo.value.code != 0

    monkeypatch.setattr(
        "common.deploy.canary_lines.canary_lines",
        lambda *_a, **_k: _synthetic_two_lines(),
    )
    pass_report = CanaryRealityReport(
        environment="staging",
        all_ok=True,
        tracking=PillarResult(ok=True, summary="t"),
        logs=PillarResult(ok=True, summary="l"),
        monitoring=PillarResult(ok=True, summary="m"),
        installed_sdk="4.14.0",
    )
    with patch(
        "common.observability.canary_verify.verify_canary", return_value=pass_report
    ) as mock_verify:
        assert main(["--env", "staging", "--all-slots"]) == 0
    assert [c.kwargs["expected_sdk"] for c in mock_verify.call_args_list] == [
        None,
        None,
    ]


def test_canary_verify_openpanel_disabled_returns_ok_and_preserves_enabled_checks() -> (
    None
):
    """#2394: empty OPENPANEL_CLIENT_ID / openpanel_disabled=true passes cleanly."""
    from common.observability.canary_verify import (
        _evaluate_openpanel_pillar,
        _openpanel_probe_command,
    )
    from common.observability.openpanel import openpanel_env

    assert openpanel_env("staging", app="todo_v4_18")["OPENPANEL_CLIENT_ID"] == ""

    cmd = _openpanel_probe_command(
        "todo_v4_18-app-staging",
        environment="production",
        service_name="todo-v4-18-app",
    )
    assert "openpanel_disabled" in cmd

    disabled_report = _evaluate_openpanel_pillar(
        sections={
            "OPENPANEL": json.dumps({"openpanel_disabled": True, "error": ""})
            + "\nCH_EVENT_COUNT=0\n"
        },
        environment="staging",
        client_id="",
    )
    assert disabled_report.ok is True
    assert disabled_report.summary == "OpenPanel disabled (empty client_id)"

    # When a real client_id is configured, openpanel_disabled=true fails closed.
    enabled_fail = _evaluate_openpanel_pillar(
        sections={
            "OPENPANEL": json.dumps(
                {
                    "openpanel_disabled": True,
                    "html_ok": False,
                    "has_client_id": False,
                    "has_op1": False,
                    "has_set_global": False,
                    "error": "",
                }
            )
            + "\nCH_EVENT_COUNT=0\n"
        },
        environment="staging",
        client_id="real-client-id",
    )
    assert enabled_fail.ok is False
    assert "OPENPANEL_CLIENT_ID missing" in enabled_fail.summary


class _CanaryStub:
    """A Canary on a real port: it records each request and answers as a release would."""

    def __init__(self, accounts: bool, delete_status: int = 204) -> None:
        stub = self
        self.requests: list[tuple[str, str, bool]] = []
        self.password = ""

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body=b"", headers=()):
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def serve(self):
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                signed_in = "todo_login=t0k" in (self.headers.get("Cookie") or "")
                path = self.path
                stub.requests.append((self.command, path, signed_in))
                if path == "/":
                    return self.answer(
                        200, b"window.op('setGlobalProperties' /op1.js cid"
                    )
                if accounts and path == "/api/users/register":
                    stub.password = json.loads(sent)["password"]
                    return self.answer(201, b"{}")
                if accounts and path == "/api/users/login":
                    cookie = "todo_login=t0k; HttpOnly; Secure"
                    return self.answer(204, headers=[("Set-Cookie", cookie)])
                if accounts and not signed_in:
                    return self.answer(401, b'{"detail":"Unauthorized"}')
                if path == "/api/users/me":
                    return self.answer(delete_status)
                if path == "/api/todos" and self.command == "POST":
                    return self.answer(201, b'{"id": 7}')
                return self.answer(200, b'{"status": "pass"}')

            do_GET = do_POST = do_DELETE = serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def run(self, command: str, *, env=None, secrets_file: str = "") -> str:
        """The probe script of `command`, run as the container runs it, against this stub."""
        encoded = re.search(r"b64decode\('([A-Za-z0-9+/=]+)'\)", command).group(1)
        address = f"127.0.0.1:{self.server.server_address[1]}"
        script = base64.b64decode(encoded).decode()
        script = script.replace("localhost:8000", address)
        script = script.replace("127.0.0.1:8000", address)
        if secrets_file:
            script = script.replace("/secrets/.env", secrets_file)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        try:
            return subprocess.run(
                [sys.executable, "-I", "-c", script],
                capture_output=True,
                text=True,
                timeout=30,
                env={"OPENPANEL_CLIENT_ID": "cid"} if env is None else env,
                check=True,
            ).stdout.strip()
        finally:
            self.server.shutdown()
            self.server.server_close()

    def paths(self) -> list[str]:
        return [f"{method} {path}" for method, path, _ in self.requests]


@pytest.mark.parametrize("stream", [False, True])
def test_the_summary_probe_signs_in_where_the_release_has_accounts(stream) -> None:
    stub = _CanaryStub(accounts=True)
    said = stub.run(_summary_probe_command("c", stream=stream, may_register=True))

    assert json.loads(said) == {"status": "pass"}
    assert stub.paths() == [
        "POST /api/todos/summary",
        "POST /api/users/register",
        "POST /api/users/login",
        "POST /api/todos/summary",
        "DELETE /api/users/me",
    ]
    assert stub.requests[-1][2] and stub.password not in said


def test_the_summary_probe_makes_no_account_where_it_may_not() -> None:
    """Production: the probe reports the 401 and writes nothing."""
    stub = _CanaryStub(accounts=True)
    said = stub.run(_summary_probe_command("c", stream=False, may_register=False))

    assert json.loads(said)["http_status"] == 401
    assert stub.paths() == ["POST /api/todos/summary"]


def test_the_summary_probe_asks_a_release_without_accounts_once() -> None:
    stub = _CanaryStub(accounts=False)
    said = stub.run(_summary_probe_command("c", stream=False, may_register=True))

    assert json.loads(said) == {"status": "pass"}
    assert stub.paths() == ["POST /api/todos/summary"]


def test_an_account_that_stays_behind_is_a_red_summary() -> None:
    stub = _CanaryStub(accounts=True, delete_status=500)
    said = json.loads(
        stub.run(_summary_probe_command("c", stream=False, may_register=True))
    )

    assert said["status"] == "error"
    assert "the probe account was not deleted" in said["detail"]


@pytest.mark.parametrize("accounts", [True, False])
def test_the_openpanel_probe_writes_one_todo_and_removes_what_it_made(accounts) -> None:
    stub = _CanaryStub(accounts=accounts)
    command = _openpanel_probe_command(
        "c", environment="staging", service_name="todo-app"
    )
    out = json.loads(stub.run(command))

    assert (out["todo_post_status"], out["todo_delete_status"]) == (201, 200)
    assert out["error"] == ""
    assert stub.paths()[-1] == (
        "DELETE /api/users/me" if accounts else "DELETE /api/todos/7"
    )
    assert ("POST /api/users/register" in stub.paths()) is accounts


@pytest.mark.parametrize(("stored", "ok"), [("cid", True), ("other", False)])
def test_a_client_id_from_vault_is_checked(tmp_path, stored, ok) -> None:
    """`docker exec` does not see it: the probe reads the file the entrypoint sources (#2783)."""
    from common.observability.canary_verify import _evaluate_openpanel_pillar

    secrets_file = tmp_path / ".env"
    secrets_file.write_text(f'LLM_API_KEY="k"\nOPENPANEL_CLIENT_ID="{stored}"\n')
    command = _openpanel_probe_command(
        "c", environment="staging", service_name="todo-app"
    )
    out = _CanaryStub(accounts=True).run(
        command,
        env={"OPENPANEL_CLIENT_ID": ""},
        secrets_file=str(secrets_file),
    )
    pillar = _evaluate_openpanel_pillar(
        sections={"OPENPANEL": out + "\nCH_EVENT_COUNT=1\n"},
        environment="staging",
        client_id="",
    )
    assert json.loads(out)["openpanel_disabled"] is False
    assert pillar.ok is ok


def test_the_openpanel_probe_writes_nothing_in_production() -> None:
    stub = _CanaryStub(accounts=True)
    command = _openpanel_probe_command(
        "c", environment="production", service_name="todo-app"
    )
    stub.run(command)

    assert stub.paths() == ["GET /"]


@pytest.mark.parametrize(
    ("environment", "may_register"), [("staging", True), ("production", False)]
)
def test_only_staging_asks_for_probes_that_may_register(
    monkeypatch, environment, may_register
) -> None:
    """The account is a write: the command of a production check must not make one."""
    import common.observability.canary_verify as cv

    asked: list[bool] = []
    real = cv._summary_probe_command

    def record(container, *, stream, may_register):
        asked.append(may_register)
        return real(container, stream=stream, may_register=may_register)

    monkeypatch.setattr(cv, "_summary_probe_command", record)
    monkeypatch.setattr(
        cv, "_resolve_ssh_credentials", lambda: ("h", "u", "/tmp/k", 22)
    )
    _verify_with_canned_ssh(environment, "", require_llm=True)

    assert asked == [may_register, may_register]


def test_a_stream_probe_that_fails_says_why() -> None:
    said = json.dumps(
        {"status": "error", "detail": "the probe account was not deleted: HTTP 500"}
    )

    assert _parse_stream_summary(said)["detail"].endswith("HTTP 500")
    assert _parse_stream_summary('{"status": "pass"}').get("status") is None
