"""`scripts/ci_retry.sh` makes at most 3 attempts for one install command (#2166).

The release-asset CDN sometimes answers a download of the infra2-sdk wheel with
status 618 and an error page. pip and uv stop only on a status from 400 to 599, so
uv stops with "Encountered an unexpected header" and pip with a hash mismatch. The install lines of the workflows run
through this script, so one such answer does not fail the job.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ci_retry.sh"


def _run_flaky(tmp_path: Path, failures: int, exit_code: int) -> tuple[int, str]:
    """Run a command that fails `failures` times; return the exit code and the run count."""
    counter = tmp_path / "count"
    command = tmp_path / "flaky.sh"
    command.write_text(
        "#!/usr/bin/env bash\n"
        f'count=$(( $(cat "{counter}" 2>/dev/null || echo 0) + 1 ))\n'
        f'echo "$count" > "{counter}"\n'
        f'[ "$count" -gt {failures} ] || exit {exit_code}\n',
        encoding="utf-8",
    )
    command.chmod(0o755)
    result = subprocess.run(
        [str(SCRIPT), "--delay", "0", str(command)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, counter.read_text().strip()


def test_the_third_attempt_can_pass(tmp_path: Path) -> None:
    assert _run_flaky(tmp_path, failures=2, exit_code=1) == (0, "3")


def test_three_failed_attempts_keep_the_exit_code_of_the_command(
    tmp_path: Path,
) -> None:
    assert _run_flaky(tmp_path, failures=9, exit_code=7) == (7, "3")
