"""The step seconds of a sync are a report: they change no result and no exception."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from common.deploy.step_timing import format_steps, record_steps, timed_step
from common.deploy.sync_pipeline import (
    ConsoleLogger,
    SyncAction,
    SyncPipeline,
    SyncResult,
)

DONE = SyncResult(action=SyncAction.UPDATED, details="composeId: c1")
FAILED = SyncResult(action=SyncAction.FAILED, details="no")


def _run(monkeypatch, **steps):
    """Run the pipeline with fake steps. Return the result (or error) and the log lines."""
    lines: list[tuple[str, str]] = []
    deployer = SimpleNamespace(service="todo", _find_remote_compose=lambda _env: None)
    pipe = SyncPipeline(
        deployer=deployer,
        context=MagicMock(),
        logger=ConsoleLogger(
            success=lambda m: lines.append(("success", m)),
            info=lambda m: lines.append(("info", m)),
        ),
    )
    names = {
        "step_check_preflight": None,
        "step_vault_preflight": None,
        "step_identities_and_drift": None,
        "step_prepare_and_deploy": None,
        "step_verify_and_finalize": DONE,
        **steps,
    }
    for name, value in names.items():
        step = value if callable(value) else (lambda value=value: value)
        monkeypatch.setattr(pipe, name, step)
    try:
        return pipe.run(), lines
    except RuntimeError as exc:
        return exc, lines


def test_a_green_sync_reports_each_step_on_a_success_line(monkeypatch) -> None:
    def deploy():
        with timed_step("deploy.record_wait"):
            return None

    result, lines = _run(monkeypatch, step_prepare_and_deploy=deploy)

    assert result is DONE
    [(kind, line)] = lines
    assert kind == "success"
    assert line.startswith("todo: step seconds total=")
    names = [part.split("=")[0] for part in line.split("step seconds ")[1].split()]
    assert names == [
        "total",
        "check",
        "secrets",
        "compare",
        "find",
        "deploy.record_wait",
        "deploy",
        "verify",
    ]


def test_a_failed_or_raising_sync_keeps_its_outcome_and_prints_no_success(
    monkeypatch,
) -> None:
    result, lines = _run(monkeypatch, step_vault_preflight=FAILED)
    assert result is FAILED
    assert [kind for kind, _line in lines] == ["info"]

    boom = RuntimeError("boom")

    def verify():
        raise boom

    error, lines = _run(monkeypatch, step_verify_and_finalize=verify)
    assert error is boom
    assert [kind for kind, _line in lines] == ["info"]
    assert " verify=" in lines[0][1]


def test_a_broken_report_does_not_replace_the_result(monkeypatch) -> None:
    def broken(_steps, _total):
        raise ValueError("format")

    monkeypatch.setattr("common.deploy.sync_pipeline.format_steps", broken)

    assert _run(monkeypatch) == (DONE, [])


def test_steps_of_two_deploys_do_not_mix() -> None:
    with record_steps() as first:
        with timed_step("a"), pytest.raises(KeyError), record_steps() as second:
            with timed_step("b"):
                raise KeyError
    with timed_step("c"):
        pass

    assert (list(first), list(second)) == (["a"], ["b"])


def test_the_line_holds_no_three_digit_number() -> None:
    """A classifier reads "dokploy" and "401" anywhere in the output as an auth failure."""
    line = format_steps({"deploy": 401.3, "verify": 59.96, "check": 0.04}, 503.0)

    assert line == "total=8m23.0s deploy=6m41.3s verify=1m00.0s check=0.0s"
    assert not any(token in line for token in ("401", "503", "500"))


class _VerifyDeployer:
    """Each verify part answers as a healthy deploy does; `fail` names a part that fails."""

    service = "todo"

    def __init__(self, fail: str = "") -> None:
        self.fail = fail

    def _await_effective_config_hash(self, local_hash):
        return local_hash

    def get_remote_config_identity(self):
        return {
            "source_hash": "s1",
            "deploy_ref": "r1",
            "identity_schema": "v1",
            "managed_by": "infra2",
            "service_id": "todo_v4_15/app",
            "environment": "staging",
        }

    def verify_runtime_applied(self, c, env_vars):
        return None

    def verify_in_service(self, c, compose_id):
        return "slot is unhealthy" if self.fail == "in_service" else None

    def restart_dependents(self, c, e):
        return []


def _verify(fail: str = "") -> tuple[SyncResult, list[str]]:
    pipe = SyncPipeline(
        deployer=_VerifyDeployer(fail),
        context=MagicMock(),
        logger=ConsoleLogger(error=lambda _m: None, success=lambda _m: None),
    )
    ctx = pipe.ctx
    ctx.local_hash, ctx.source_hash, ctx.deploy_ref = "h1", "s1", "r1"
    ctx.compose_id, ctx.remote_hash = "c1", "h0"
    ctx.runtime_identity = SimpleNamespace(
        deploy_env=lambda: {
            "INFRA_IDENTITY_SCHEMA": "v1",
            "INFRA_MANAGED_BY": "infra2",
            "INFRA_SERVICE_ID": "todo_v4_15/app",
            "INFRA_ENVIRONMENT": "staging",
        }
    )
    with record_steps() as steps:
        result = pipe.step_verify_and_finalize()
    return result, list(steps)


def test_the_verify_step_reports_each_of_its_parts() -> None:
    """The verify step took 19.4 s and 28.2 s on Staging; its parts name the slow one (#2194).

    ### Mutation evidence
    - A part without its timer, or a timer around the wrong call, fails this test.
    """
    result, parts = _verify()
    assert result.action == SyncAction.UPDATED, result
    assert parts == [
        "verify.config_hash",
        "verify.identity",
        "verify.runtime",
        "verify.in_service",
        "verify.dependents",
    ]


def test_a_failed_verify_part_keeps_its_result_and_stops_the_parts() -> None:
    result, parts = _verify(fail="in_service")
    assert result.action == SyncAction.FAILED
    assert result.details == "Not in service after deploy: slot is unhealthy"
    assert parts[-1] == "verify.in_service"
    assert "verify.dependents" not in parts
