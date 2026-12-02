"""A long verdict line reaches the IaC runner result whole (#2194).

The runner keeps only the output lines that start with a marker (`verdict_lines`). Rich
wrapped a long line at the console width, so its tail went to a line with no marker and
was lost: Staging v3.2.98 showed `todo: step seconds ... verify.identity=0.7s` and no
`verify.in_service`.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest
from rich.console import Console

import common.console as cons

ROOT = Path(__file__).resolve().parents[2]
LONG = "todo: step seconds " + " ".join(f"verify.part{i}=1.0s" for i in range(25))


def _verdict_lines(monkeypatch):
    monkeypatch.setenv("GIT_REPO_URL", "https://github.com/wangzitian0/infra2")
    path = ROOT / "bootstrap/06.iac_runner/sync_runner.py"
    spec = importlib.util.spec_from_file_location("sync_runner_console_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_runner_console_test"] = module
    spec.loader.exec_module(module)
    return module.verdict_lines


@pytest.mark.parametrize(
    ("printer", "marker"),
    [
        (cons.success, "✅"),
        (lambda m: cons.error(m), "❌"),
        (cons.warning, "⚠️"),
    ],
)
def test_a_long_verdict_line_stays_one_line_for_the_runner(
    monkeypatch, printer, marker
) -> None:
    """### Mutation evidence
    - `console.print(...)` without `soft_wrap=True` splits the line at 80 columns and
      fails this test.
    """
    out = io.StringIO()
    monkeypatch.setattr(cons, "console", Console(file=out, width=80))
    printer(LONG)
    kept = _verdict_lines(monkeypatch)(out.getvalue())
    assert len(kept) == 1, out.getvalue()
    assert kept[0].startswith(marker) and kept[0].endswith(LONG), kept[0]


def test_an_error_detail_stays_one_line(monkeypatch) -> None:
    out = io.StringIO()
    monkeypatch.setattr(cons, "console", Console(file=out, width=80))
    cons.error("short", detail=LONG)
    assert out.getvalue().splitlines()[1].strip() == LONG
