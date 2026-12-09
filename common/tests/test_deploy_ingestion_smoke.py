"""Tests for the deployed-version SigNoz ingestion smoke (infra2-side #621 home)."""

from __future__ import annotations

import pytest

from common.deploy import ingestion_verify as smoke


def _counter(counts: dict[tuple[str, str | None], int]):
    """Fake count callable keyed by (data_source, version) inferred from the SQL."""

    def counter(query: str) -> int:
        kind = "logs" if "distributed_logs_v2" in query else "traces"
        version = None
        if "service.version" in query:
            # the version literal is the last quoted token in the WHERE clause
            version = query.split("service.version'] = '")[1].split("'")[0]
        return counts[(kind, version)]

    return counter


def test_passes_when_deployed_version_logs_and_traces_are_queryable() -> None:
    counter = _counter(
        {
            ("logs", None): 173,
            ("logs", "v0.1.20"): 173,
            ("traces", None): 1050,
            ("traces", "v0.1.20"): 1050,
        }
    )
    passed = smoke.verify_deploy_ingestion(
        clickhouse_url="http://clickhouse:8123",
        service_name="finance-report-backend",
        environment="production",
        expected_version="v0.1.20",
        counter=counter,
        sleeper=lambda _s: None,
    )
    assert any("logs ingested" in p and "v0.1.20" in p for p in passed)
    assert any("traces ingested" in p and "v0.1.20" in p for p in passed)


def test_fails_distinctly_on_zero_ingestion() -> None:
    counter = _counter(
        {
            ("logs", None): 0,
            ("logs", "v0.1.20"): 0,
            ("traces", None): 0,
            ("traces", "v0.1.20"): 0,
        }
    )
    with pytest.raises(smoke.IngestionSmokeError, match="zero logs"):
        smoke.verify_deploy_ingestion(
            clickhouse_url="http://clickhouse:8123",
            service_name="finance-report-backend",
            environment="production",
            expected_version="v0.1.20",
            counter=counter,
            poll_attempts=2,
            sleeper=lambda _s: None,
        )


def test_fails_distinctly_on_stale_image() -> None:
    counter = _counter(
        {
            ("logs", None): 200,
            ("logs", "v0.1.20"): 0,
            ("traces", None): 200,
            ("traces", "v0.1.20"): 200,
        }
    )
    with pytest.raises(smoke.IngestionSmokeError, match="stale image"):
        smoke.verify_deploy_ingestion(
            clickhouse_url="http://clickhouse:8123",
            service_name="finance-report-backend",
            environment="production",
            expected_version="v0.1.20",
            counter=counter,
            poll_attempts=2,
            sleeper=lambda _s: None,
        )


def test_fails_distinctly_on_absent_traces() -> None:
    counter = _counter(
        {
            ("logs", None): 200,
            ("logs", "v0.1.20"): 200,
            ("traces", None): 0,
            ("traces", "v0.1.20"): 0,
        }
    )
    with pytest.raises(smoke.IngestionSmokeError, match="zero traces"):
        smoke.verify_deploy_ingestion(
            clickhouse_url="http://clickhouse:8123",
            service_name="finance-report-backend",
            environment="production",
            expected_version="v0.1.20",
            counter=counter,
            poll_attempts=2,
            sleeper=lambda _s: None,
        )


def test_logs_query_uses_nanosecond_bound_and_resource_filters() -> None:
    q = smoke.logs_query(
        service_name="finance-report-backend",
        environment="staging",
        version="v0.1.20",
        window_seconds=900,
    )
    assert "distributed_logs_v2" in q
    assert "toUnixTimestamp64Nano(" in q  # avoids the DateTime64 overflow
    assert "resources_string['service.name'] = 'finance-report-backend'" in q
    assert "resources_string['deployment.environment.name'] = 'staging'" in q
    assert "resources_string['service.version'] = 'v0.1.20'" in q


def test_resolve_trace_seed_url_targets_app_backend_openapi() -> None:
    from common.deploy.steps.app_rollout import _resolve_trace_seed_url

    assert (
        _resolve_trace_seed_url("truealpha/app", "-staging")
        == "http://truealpha-llm-staging:8000/openapi.json"
    )
    assert (
        _resolve_trace_seed_url("finance_report/app", "-staging")
        == "http://finance_report-backend-staging:8000/openapi.json"
    )
    assert (
        _resolve_trace_seed_url("todo_v4_15/app", "-staging")
        == "http://todo_v4_15-app-staging:8000/openapi.json"
    )
    assert _resolve_trace_seed_url("missing/service", "-staging") is None


def test_handle_post_deploy_failure_restores_otel_service_version() -> None:
    from unittest.mock import MagicMock

    from common.core.service_identity import ServiceIdentity
    from common.deploy.steps.app_rollout import _handle_post_deploy_failure

    client = MagicMock()
    identity = ServiceIdentity.build(
        "truealpha/app",
        "staging",
        component="app",
        service_name="truealpha-llm-service",
        version="v0.3.52",
        iac_ref="7" * 40,
    )
    env_vars = {
        "IMAGE_TAG": "v0.3.52",
        "GIT_COMMIT_SHA": "v0.3.52",
        **identity.deploy_env(),
        "OTEL_RESOURCE_ATTRIBUTES": identity.otel_resource_attributes(),
    }
    _handle_post_deploy_failure(
        exc=RuntimeError("boom"),
        client=client,
        compose_id="comp-1",
        service="truealpha/app",
        deploy_environment="staging",
        image_tag="v0.3.52",
        previous_image_tag="v0.3.51",
        previous_config_hash="abc",
        previous_rollback_attempts=0,
        env_vars=env_vars,
        rollback_class="A",
        pause_rollback=False,
        max_rollback_attempts=2,
        rollback_notifier=lambda _ev: None,
        identity=identity,
    )
    rolled = client.update_compose_env.call_args.kwargs["env_vars"]
    assert rolled["IMAGE_TAG"] == "v0.3.51"
    assert rolled["INFRA_SERVICE_VERSION"] == "v0.3.51"
    assert "service.version=v0.3.51" in rolled["OTEL_RESOURCE_ATTRIBUTES"]
    assert "service.version=v0.3.52" not in rolled["OTEL_RESOURCE_ATTRIBUTES"]
