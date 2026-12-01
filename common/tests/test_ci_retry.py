"""Each CI install of the locked dependencies makes at most 3 attempts (#2166).

The release-asset CDN sometimes answers a download of the infra2-sdk wheel with an
error page and a success status. uv then stops with "Encountered an unexpected
header"; pip stops with a hash mismatch on a 430-byte file. With one attempt, that
answer fails the job; a red job on `main` then stops a promotion.
`scripts/ci_retry.sh` runs the install again.

Scope, for each workflow and each composite action:
- each `uv sync` and `uv pip install` line;
- each `pip install` line of a step that reads `tools/sdk_requirement.py`.

Out of scope: a `uv run` line with no `--no-sync`, which installs implicitly.
#2166 lists these lines.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
SCRIPT = ROOT / "scripts/ci_retry.sh"
RETRIED = "scripts/ci_retry.sh "
SDK_REQUIREMENT = "tools/sdk_requirement.py"
_UV_INSTALL = re.compile(r"\buv\s+(?:sync|pip\s+install)\b")
_PIP_INSTALL = re.compile(r"\bpip\s+install\b")


def _steps(document: dict) -> list[dict]:
    """Return the steps of each job of a workflow, or the steps of a composite action."""
    steps = list((document.get("runs") or {}).get("steps") or [])
    for job in (document.get("jobs") or {}).values():
        if isinstance(job, dict):
            steps += job.get("steps") or []
    return steps


def _install_lines(github_dir: Path) -> list[tuple[str, str]]:
    """Return `(file, line)` for each install command line in scope (see the module text)."""
    files = sorted(github_dir.glob("workflows/*.y*ml")) + sorted(
        github_dir.glob("actions/*/action.y*ml")
    )
    found = []
    for path in files:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for step in _steps(document):
            run = str(step.get("run") or "").replace("\\\n", " ")
            reads_sdk_pin = SDK_REQUIREMENT in run
            for raw in run.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if _UV_INSTALL.search(line) or (
                    reads_sdk_pin and _PIP_INSTALL.search(line)
                ):
                    found.append((path.relative_to(github_dir).as_posix(), line))
    return found


def _single_attempt_installs(github_dir: Path) -> list[str]:
    return [
        f"{name}: {line}"
        for name, line in _install_lines(github_dir)
        if not line.startswith(RETRIED)
    ]


def test_each_install_line_runs_through_the_retry_script(tmp_path: Path) -> None:
    lines = _install_lines(GITHUB)

    # A collection defect that finds no line makes the check below pass on nothing.
    assert len([line for _, line in lines if _UV_INSTALL.search(line)]) >= 17, lines
    assert len([line for _, line in lines if not _UV_INSTALL.search(line)]) >= 10, lines
    assert _single_attempt_installs(GITHUB) == []

    # Mutation proof: one attempt in a workflow and in a composite action is found.
    (tmp_path / "workflows").mkdir()
    (tmp_path / "actions/setup").mkdir(parents=True)
    (tmp_path / "workflows/bad.yml").write_text(
        "jobs:\n"
        "  test:\n"
        "    steps:\n"
        "      - run: |\n"
        "          cd repo\n"
        "          uv sync --locked\n"
        "      - run: |\n"
        '          sdk="$(python tools/sdk_requirement.py)"\n'
        '          python -m pip install --no-deps "$sdk"\n'
        "      - run: pip install ruff\n",
        encoding="utf-8",
    )
    (tmp_path / "actions/setup/action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - run: uv pip install --system httpx\n",
        encoding="utf-8",
    )
    assert _single_attempt_installs(tmp_path) == [
        "workflows/bad.yml: uv sync --locked",
        'workflows/bad.yml: python -m pip install --no-deps "$sdk"',
        "actions/setup/action.yml: uv pip install --system httpx",
    ]


def _flaky_command(
    tmp_path: Path, failures: int, exit_code: int
) -> tuple[list[str], Path]:
    """Return a command that fails `failures` times, and the file that counts its runs."""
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
    return [str(SCRIPT), "--delay", "0", str(command)], counter


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=30)


def test_the_third_attempt_can_pass(tmp_path: Path) -> None:
    argv, counter = _flaky_command(tmp_path, failures=2, exit_code=1)

    result = _run(argv)

    assert result.returncode == 0
    assert counter.read_text().strip() == "3"
    assert result.stderr.count("::warning::attempt") == 2


def test_three_failed_attempts_keep_the_exit_code_of_the_command(
    tmp_path: Path,
) -> None:
    argv, counter = _flaky_command(tmp_path, failures=9, exit_code=7)

    result = _run(argv)

    assert result.returncode == 7
    assert counter.read_text().strip() == "3"
    assert "::error::attempt 3 of 3 failed with exit 7" in result.stderr


def test_a_first_pass_runs_the_command_one_time(tmp_path: Path) -> None:
    argv, counter = _flaky_command(tmp_path, failures=0, exit_code=1)

    result = _run(argv)

    assert result.returncode == 0
    assert counter.read_text().strip() == "1"
    assert result.stderr == ""


def test_no_command_is_a_usage_error() -> None:
    assert _run([str(SCRIPT)]).returncode == 2
