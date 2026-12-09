"""Tests ensuring onboarding SOP commands and parameters conform to infra2_sdk and infra2 CLI contracts."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys


def _get_sop_text() -> str:
    sop_path = (
        Path(__file__).resolve().parent.parent.parent
        / "docs"
        / "onboarding"
        / "07.new-service-sop.md"
    )
    assert sop_path.is_file(), f"SOP file missing: {sop_path}"
    return sop_path.read_text(encoding="utf-8")


def test_onboarding_sop_starter_commands_and_clis_exist() -> None:
    """Verify Starter SOP commands match real CLI entrypoints in infra2-sdk and infra2."""
    text = _get_sop_text()

    doctor_match = re.search(
        r"```bash\s*\n\s*python -m infra2_sdk\.delivery\s+(.*?)\n\s*```",
        text,
        re.DOTALL,
    )
    assert doctor_match is not None, (
        "Could not locate infra2_sdk.delivery doctor block in 07.new-service-sop.md"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "infra2_sdk.delivery", "doctor", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    for required_cmd in (
        "uv run python -m tools.app_manifest_sync --write",
        "uv run python -m tools.app_manifest_verify",
        "uv run python -m tools.compose_compile validate",
    ):
        assert required_cmd in text, required_cmd

    root = Path(__file__).resolve().parents[2]
    assert (root / "tools" / "app_manifest_sync.py").is_file()
    assert (root / "tools" / "app_manifest_verify.py").is_file()
    assert (root / "tools" / "compose_compile.py").is_file()
