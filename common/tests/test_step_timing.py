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
