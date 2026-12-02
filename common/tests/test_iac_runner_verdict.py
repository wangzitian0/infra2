"""The runner surfaces the deployer's verdict lines on a green sync (#702 review)."""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest
from rich.console import Console

import common.console as cons

ROOT = Path(__file__).resolve().parents[2]


def _sync_runner(monkeypatch):
    """Load the runner module in isolation: importing it inserts /workspace/<repo> into
    sys.path, which must not leak into the rest of the suite (review on #707)."""
    monkeypatch.setenv("GIT_REPO_URL", "https://github.com/wangzitian0/infra2")
    monkeypatch.setattr(sys, "path", list(sys.path))
    name = "sync_runner_for_verdict"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "bootstrap/06.iac_runner/sync_runner.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


STDOUT = """
╭──────────────────────╮
│ postgres sync        │
╰──────────────────────╯
ℹ️  Local config hash: 1a2b3c
✅ postgres: secret supply ok (2 keys)
Deploying compose abc...
✅ Deployed postgres (composeId: abc)
✅ postgres: in service — 2 service(s) running and healthy
✅ postgres: deployed with hash 1a2b3c
"""


def test_verdict_lines_are_the_console_verdicts_only(monkeypatch):
    runner = _sync_runner(monkeypatch)
    assert runner.verdict_lines(STDOUT) == [
        "✅ postgres: secret supply ok (2 keys)",
        "✅ Deployed postgres (composeId: abc)",
        "✅ postgres: in service — 2 service(s) running and healthy",
        "✅ postgres: deployed with hash 1a2b3c",
    ]
    assert runner.verdict_lines("no markers\nat all\n") == []
    many = "\n".join(f"✅ line {i}" for i in range(30))
    assert len(runner.verdict_lines(many)) == runner.MAX_VERDICT_LINES
    assert runner.verdict_lines(many)[-1] == "✅ line 29"


def test_a_green_result_carries_its_verdict_in_both_dict_shapes(monkeypatch):
    runner = _sync_runner(monkeypatch)
    result = runner.ServiceSyncResult(
        service="platform/postgres", task="postgres.sync", success=True, stdout=STDOUT
    )
    public = result.to_public_dict()
    assert public["success"] and "diagnostic" not in public
    assert public["verdict"][-2] == (
        "✅ postgres: in service — 2 service(s) running and healthy"
    )
    assert result.to_dict()["verdict"] == public["verdict"]
    failed = runner.ServiceSyncResult(
        service="platform/postgres",
        task="postgres.sync",
        success=False,
        stdout="❌ postgres: not in service after deploy: no container for postgres",
        stderr="",
    )
    assert failed.to_public_dict()["verdict"] == [
        "❌ postgres: not in service after deploy: no container for postgres"
    ]
    assert "diagnostic" in failed.to_public_dict()


# Staging v3.2.98 showed "todo: step seconds ... verify.identity=0.7s" and no
# verify.in_service: rich wrapped the line, and the tail had no marker (#2194).
LONG = "todo: step seconds " + " ".join(f"verify.part{i}=1.0s" for i in range(25))


@pytest.mark.parametrize(
    ("printer", "marker"),
    [(cons.success, "✅"), (cons.error, "❌"), (cons.warning, "⚠️")],
)
def test_a_long_verdict_line_reaches_the_runner_whole(monkeypatch, printer, marker):
    """### Mutation evidence
    - `console.print(...)` without `soft_wrap=True` splits the line at 80 columns and
      fails this test.
    """
    out = io.StringIO()
    monkeypatch.setattr(cons, "console", Console(file=out, width=80))
    printer(LONG)
    kept = _sync_runner(monkeypatch).verdict_lines(out.getvalue())
    assert len(kept) == 1, out.getvalue()
    assert kept[0].startswith(marker) and kept[0].endswith(LONG), kept[0]


def test_an_error_detail_stays_one_line(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(cons, "console", Console(file=out, width=80))
    cons.error("short", detail=LONG)
    assert out.getvalue().splitlines()[1].strip() == LONG
