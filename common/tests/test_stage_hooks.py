"""Unit tests for streaming stall timeout and output handling in stage_hooks (#2193)."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import pytest

from common.deploy.stage_hooks import (
    DEFAULT_STALL_TIMEOUT_SECONDS,
    parse_hooks_manifest,
    run_cell,
)


def _manifest_for_argv(
    argv: list[str],
    *,
    timeout_seconds: int = 10,
    bootstrap: str = "",
):
    return parse_hooks_manifest(
        {
            "schema_version": 3,
            "service": "todo_v4_16/app",
            "checks": [
                {
                    "id": "probe",
                    "argv": argv,
                    "needs": ["running_service"],
                    "writes": False,
                    "accepts_scale": False,
                    "timeout_seconds": timeout_seconds,
                    **({"bootstrap": bootstrap} if bootstrap else {}),
                }
            ],
        }
    )


def test_default_stall_timeout_is_ninety_seconds() -> None:
    """Default stall timeout matches the 90s policy."""
    assert DEFAULT_STALL_TIMEOUT_SECONDS == 90.0


def test_silent_hung_subprocess_is_killed_at_stall_timeout(tmp_path: Path) -> None:
    """Kill a silent subprocess at stall_timeout_seconds and terminate its process group."""
    pid_file = tmp_path / "child.pid"
    script = (
        "import os, pathlib, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    manifest = _manifest_for_argv([sys.executable, "-c", script], timeout_seconds=15)
    t0 = time.monotonic()
    res = run_cell(
        manifest,
        "staging_gate",
        app_url="https://todo-staging.zitian.party",
        environment="staging",
        version_ref="v3.2.100",
        cwd=tmp_path,
        stall_timeout_seconds=0.35,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert res.status == "fail"
    assert res.exit_code == 124
    assert res.failed_step == "timeout"
    assert "stalled with no output for 0.35s" in res.summary
    assert len(res.checks) == 1
    assert res.checks[0].ok is False
    assert "stalled with no output for 0.35s" in res.checks[0].detail

    if pid_file.is_file():
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 1.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        if alive:
            os.kill(child_pid, signal.SIGKILL)
        assert not alive, "grandchild in process group must be terminated on stall"


def test_active_chatty_subprocess_runs_past_stall_window_to_completion(
    tmp_path: Path,
) -> None:
    """Keep a subprocess alive when stdout or stderr emits output within stall_timeout_seconds."""
    script = (
        "import sys, time\n"
        "for idx in range(6):\n"
        "    sys.stdout.write(f'tick {idx}\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.08)\n"
    )
    manifest = _manifest_for_argv([sys.executable, "-c", script], timeout_seconds=10)
    res = run_cell(
        manifest,
        "staging_gate",
        app_url="https://todo-staging.zitian.party",
        environment="staging",
        version_ref="v3.2.100",
        cwd=tmp_path,
        stall_timeout_seconds=0.3,
    )
    assert res.status == "pass"
    assert res.exit_code == 0
    assert res.failed_step == ""
    assert len(res.checks) == 1 and res.checks[0].ok is True


def test_chatty_subprocess_still_stops_at_overall_timeout(tmp_path: Path) -> None:
    """Enforce overall timeout_seconds even when the subprocess prints output continuously."""
    script = (
        "import sys, time\n"
        "while True:\n"
        "    sys.stderr.write('still printing\\n')\n"
        "    sys.stderr.flush()\n"
        "    time.sleep(0.05)\n"
    )
    manifest = _manifest_for_argv([sys.executable, "-c", script], timeout_seconds=1)
    t0 = time.monotonic()
    res = run_cell(
        manifest,
        "staging_gate",
        app_url="https://todo-staging.zitian.party",
        environment="staging",
        version_ref="v3.2.100",
        cwd=tmp_path,
        stall_timeout_seconds=5.0,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 3.5
    assert res.status == "fail"
    assert res.exit_code == 124
    assert res.failed_step == "timeout"
    assert "timed out after 1s" in res.summary
    assert "still printing" in res.stderr_tail


@pytest.mark.parametrize("exit_code", [0, 2])
def test_large_simultaneous_stdout_and_stderr_do_not_deadlock(
    tmp_path: Path, exit_code: int
) -> None:
    """Drain >256 KiB from both stdout and stderr concurrently without pipe deadlock."""
    script = (
        "import sys\n"
        "block = 'x' * 8192 + '\\n'\n"
        "for _ in range(40):\n"
        "    sys.stdout.write(block)\n"
        "    sys.stderr.write(block)\n"
        "sys.stdout.write('FINAL_STDOUT_LINE\\n')\n"
        "sys.stderr.write('ERROR final stderr diagnostic\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.flush()\n"
        f"raise SystemExit({exit_code})\n"
    )
    manifest = _manifest_for_argv([sys.executable, "-c", script], timeout_seconds=10)
    res = run_cell(
        manifest,
        "staging_gate",
        app_url="https://todo-staging.zitian.party",
        environment="staging",
        version_ref="v3.2.100",
        cwd=tmp_path,
        stall_timeout_seconds=2.0,
    )
    if exit_code == 0:
        assert res.status == "pass"
        assert res.exit_code == 0
    else:
        assert res.status == "fail"
        assert res.exit_code == 2
        assert res.checks[0].detail == "ERROR final stderr diagnostic"


def test_excluded_override_handles_explicit_tuple_cells() -> None:
    """Explicit CheckRow.cells tuples have no .remove dict and return None (#2394)."""
    from types import SimpleNamespace

    from common.deploy.stage_hooks import _excluded_override

    check = SimpleNamespace(off=None, cells=("staging.post",))
    assert _excluded_override(check, "preview.post") is None


def _audit_manifest(tmp_path: Path):
    """Three scheduled_audit checks; each writes its id to ``ran.txt``."""
    ran = tmp_path / "ran.txt"
    script = "import pathlib, sys; pathlib.Path(sys.argv[1]).open('a').write(sys.argv[2] + '\\n')"
    return ran, parse_hooks_manifest(
        {
            "schema_version": 3,
            "service": "svc/app",
            "checks": [
                {
                    "id": check_id,
                    "argv": [sys.executable, "-c", script, str(ran), check_id],
                    "needs": ["running_service"],
                    "timeout_seconds": 10,
                    "cells": ["scheduled_audit"],
                }
                for check_id in ("first", "second", "third")
            ],
        }
    )


def test_run_cell_only_runs_the_chosen_checks_of_the_cell(tmp_path: Path) -> None:
    """#2545: one audit segment runs its own checks of the cell, in manifest order."""
    from common.deploy.stage_hooks import cell_checks

    ran, manifest = _audit_manifest(tmp_path)
    assert [c.id for c in cell_checks(manifest, "scheduled_audit")] == [
        "first",
        "second",
        "third",
    ]
    res = run_cell(
        manifest,
        "scheduled_audit",
        app_url="https://svc-staging.example.test",
        environment="staging",
        version_ref="v1.0.0",
        cwd=tmp_path,
        only=("third", "first"),
    )
    assert res.status == "pass", res.summary
    assert [c.name for c in res.checks] == ["first", "third"]
    assert ran.read_text(encoding="utf-8").split() == ["first", "third"]


def test_run_cell_only_refuses_a_name_that_is_not_a_check_of_the_cell(
    tmp_path: Path,
) -> None:
    """#2545: a segment planned from another manifest fails loudly and runs nothing."""
    ran, manifest = _audit_manifest(tmp_path)
    with pytest.raises(ValueError, match=r"\['gone'\] are not checks of cell"):
        run_cell(
            manifest,
            "scheduled_audit",
            app_url="https://svc-staging.example.test",
            environment="staging",
            cwd=tmp_path,
            only=("first", "gone"),
        )
    assert not ran.exists()


def _row(check_id: str, script: str, **extra: object) -> dict[str, object]:
    return {
        "id": check_id,
        "argv": [sys.executable, "-c", script],
        "needs": ["running_service"],
        "writes": False,
        "accepts_scale": False,
        "timeout_seconds": 10,
        **extra,
    }


def _run_rows(
    tmp_path: Path,
    *rows: dict[str, object],
    slot: str = "preview_gate",
    environment: str = "",
):
    manifest = parse_hooks_manifest(
        {"schema_version": 3, "service": "todo_v4_16/app", "checks": list(rows)}
    )
    return run_cell(
        manifest,
        slot,
        app_url="https://todo-preview.zitian.party",
        environment=environment or ("preview" if slot == "preview_gate" else "staging"),
        version_ref="v3.2.100",
        cwd=tmp_path,
    )


_REPORT = {"reason": "new real-model check"}
_FAIL = "import sys; print('model refused', file=sys.stderr); sys.exit(1)"
_PASS = "print('ok')"


def test_report_only_failure_is_recorded_and_does_not_block(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("model", _FAIL, report_only=_REPORT),
        _row("wiring", _PASS),
    )

    assert (res.status, res.exit_code, res.failed_step) == ("pass", 0, "")
    # The blocking checks run first, whatever the manifest order.
    assert [c.name for c in res.checks] == ["wiring", "model"]
    model = res.checks[1]
    assert (model.ok, model.severity) == (True, "report_only")
    assert model.detail.startswith("report only, failed (does not block): ")
    assert "model refused" in model.detail


def test_blocking_failure_stays_red_beside_a_report_only_check(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("wiring", _FAIL),
        _row("model", _PASS, report_only=_REPORT),
    )

    assert res.status == "fail"
    assert [(c.name, c.ok) for c in res.checks] == [("wiring", False), ("model", True)]


def test_expired_report_only_blocks_again(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("wiring", _PASS),
        _row(
            "model",
            _FAIL,
            report_only={**_REPORT, "expires_at": "2020-01-01T00:00:00Z"},
        ),
    )

    assert res.status == "fail"
    assert [(c.name, c.ok) for c in res.checks] == [("wiring", True), ("model", False)]


def test_cell_with_only_report_only_checks_is_red(tmp_path: Path) -> None:
    res = _run_rows(tmp_path, _row("model", _PASS, report_only=_REPORT))

    assert res.status == "fail"
    assert "every check of preview.post is report_only" in res.summary


def test_report_only_check_without_its_variable_is_not_run(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    res = _run_rows(
        tmp_path,
        _row("wiring", _PASS),
        _row(
            "model",
            f"open({str(marker)!r}, 'w').close()",
            report_only=_REPORT,
            required_env=["TODO_REPORT_ONLY_INPUT"],
        ),
    )

    assert res.status == "pass"
    assert not marker.exists()
    model = res.checks[-1]
    assert (model.name, model.severity) == ("model", "report_only")
    assert "not run: missing required hook env: TODO_REPORT_ONLY_INPUT" in model.detail


def test_report_only_timeout_does_not_block(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("wiring", _PASS),
        _row(
            "model",
            "import time; time.sleep(30)",
            report_only=_REPORT,
            timeout_seconds=1,
        ),
    )

    assert res.status == "pass"
    assert "timed out" in res.checks[-1].detail
    assert res.checks[-1].severity == "report_only"


def test_report_only_has_no_effect_on_a_cell_that_reports(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("model", _FAIL, report_only=_REPORT, cells=["scheduled_audit"]),
        slot="scheduled_audit",
    )

    assert res.status == "fail"
    assert res.checks[0].ok is False


def test_report_only_is_honoured_on_staging(tmp_path: Path) -> None:
    res = _run_rows(
        tmp_path,
        _row("wiring", _PASS, cells=["staging.post"]),
        _row("model", _FAIL, report_only=_REPORT, cells=["staging.post"]),
        slot="staging_gate",
    )

    assert res.status == "pass"
    assert (res.checks[1].ok, res.checks[1].severity) == (True, "report_only")


@pytest.mark.parametrize(
    ("slot", "environment"),
    [
        ("prod_gate", "production"),
        ("prod_gate", "staging"),
        # A dispatch with ``promote_prod`` runs every slot as production.
        ("staging_gate", "production"),
        ("preview_gate", "production"),
    ],
)
@pytest.mark.parametrize("lacks_variable", [False, True], ids=["exit-code", "variable"])
def test_report_only_never_passes_a_production_failure(
    tmp_path: Path, slot: str, environment: str, lacks_variable: bool
) -> None:
    cell = {"prod_gate": "prod.post", "staging_gate": "staging.post"}.get(
        slot, "preview.post"
    )
    extra: dict[str, object] = {"report_only": _REPORT, "cells": [cell]}
    if lacks_variable:
        extra["required_env"] = ["TODO_REPORT_ONLY_INPUT"]
    res = _run_rows(
        tmp_path,
        _row("wiring", _PASS, cells=[cell]),
        _row("model", _FAIL, **extra),
        slot=slot,
        environment=environment,
    )

    assert res.status == "fail"
    assert not [c for c in res.checks if c.severity == "report_only"]
    assert not [c for c in res.checks if c.name == "model" and c.ok]
    assert [c.ok for c in res.checks][-1] is False
