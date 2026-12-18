"""Guard that every CI job without infra2-sdk runs only SDK-free modules (#1270).

All current `ops-checks.yml` and `watchdog.yml` Python jobs (`audit`, `watchdog`, `digest`,
`preview-leak-check`, `host-hygiene-schedule`, `facet-reconcile`,
`vault-self-refresh-audit`, `secrets-reconcile`, and `e2e-regressions-smoke`)
install `infra2-sdk` via `uv sync`.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from common.tests.test_sdk_contract_adoption import _embedded_python

ROOT = Path(__file__).resolve().parent.parent.parent
OPS_CHECKS = ROOT / ".github/workflows/ops-checks.yml"
WATCHDOG_WORKFLOW = ROOT / ".github/workflows/watchdog.yml"

MUST_IMPORT_WITHOUT_SDK = [
    "tools.harness",
    "common.security",
    "common.security.registry",
    "common.security.manifest_model",
    "common.security.backends",
    "common.security.supply",
    "common.observability",
]

_BLOCKER = """
import sys
sys.path.insert(0, {root!r})
from importlib.abc import MetaPathFinder


class _Block(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "infra2_sdk" or name.startswith("infra2_sdk."):
            raise ImportError("No module named %r" % name)
        return None


sys.meta_path.insert(0, _Block())
__import__({module!r})
"""


@pytest.mark.parametrize("module", MUST_IMPORT_WITHOUT_SDK)
def test_module_imports_without_infra2_sdk(module: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _BLOCKER.format(module=module, root=str(ROOT))],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, (
        f"{module} failed to import without infra2-sdk.\n{proc.stderr[-800:]}"
    )


def test_the_list_is_not_empty() -> None:
    assert len(MUST_IMPORT_WITHOUT_SDK) >= 2


_INSTALLS_THE_SDK = re.compile(
    r"sdk_requirement|infra2[-_]sdk|\buv\s+(?:sync|pip\s+install)\b"
    r"|\bpip3?\s+install\b[^\n]*\s(?:-e\s+)?\.(?:\[[^\]]*\])?(?:\s|$)"
)
_PYTHON = r"\bpython3?(?:\s+-[A-Za-z]+)*"
_RUNS_MODULE = re.compile(_PYTHON + r"\s+-m\s+(?P<module>[A-Za-z_][\w.]*)")
_RUNS_SCRIPT = re.compile(_PYTHON + r"\s+(?P<path>(?:common|tools)/[\w/]+)\.py\b")
_IMPORTS_MODULE = re.compile(
    r"^[ \t]*(?:from|import)[ \t]+(?P<module>(?:common|tools)(?:\.\w+)*)", re.MULTILINE
)


_ONLY_DISPATCHES_A_WORKFLOW = re.compile(
    r"\s*gh workflow run (?:(?!\$\()[^\n;&|`<>\\])*\n?"
)


def _sdk_free_job_modules(workflow: dict) -> dict[str, set[str]]:
    jobs: dict[str, set[str]] = {}
    for name, job in (workflow.get("jobs") or {}).items():
        runs = [
            step["run"]
            for step in job.get("steps") or []
            if isinstance(step, dict) and step.get("run")
        ]
        if any(_INSTALLS_THE_SDK.search(run) for run in runs):
            continue
        modules: set[str] = set()
        for run in runs:
            for match in _RUNS_MODULE.finditer(run):
                module = match["module"]
                if module == "invoke":
                    modules.add("tasks")
                elif module.split(".")[0] in ("common", "tools"):
                    modules.add(module)
            for match in _RUNS_SCRIPT.finditer(run):
                modules.add(match["path"].replace("/", "."))
            for snippet in _embedded_python(run):
                modules.update(m["module"] for m in _IMPORTS_MODULE.finditer(snippet))
        if job.get("if") is False and not modules:
            continue
        # The `ledger` job of a workflow only dispatches another workflow with `gh`: it runs
        # no Python and has no import to cover. Any other job without an SDK install is kept.
        steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
        if (
            runs
            and len(runs) == len(steps)
            and all(_ONLY_DISPATCHES_A_WORKFLOW.fullmatch(run) for run in runs)
        ):
            continue
        jobs[name] = modules
    return jobs


def test_the_job_to_module_derivation_follows_the_install_step() -> None:
    workflow = yaml.safe_load(
        """
jobs:
  bare:
    steps:
      - run: python -m pip install httpx rich
      - run: |
          python -m tools.alpha --flag
          python3 tools/beta.py
          python -m invoke deploy.audit
          python -m pytest
      - run: |
          python - <<'PY'
          from common.gamma.delta import thing
          import tools.epsilon
          import json
          PY
  disabled_noop:
    if: false
    steps:
      - run: "true"
  disabled_with_python:
    if: false
    steps:
      - run: python -m tools.theta
  no_python:
    steps:
      - run: gh workflow run delivery-ledger.yml --ref main
  script_without_python_text:
    steps:
      - run: bash scripts/ci/something.sh
  with_the_sdk:
    steps:
      - run: |
          requirement="$(python tools/sdk_requirement.py)"
          python -m pip install "$requirement"
      - run: python -m tools.zeta
  project_install:
    steps:
      - run: python -m pip install -e .[dev]
      - run: python -m tools.eta
"""
    )
    assert _sdk_free_job_modules(workflow) == {
        "bare": {
            "tools.alpha",
            "tools.beta",
            "tasks",
            "common.gamma.delta",
            "tools.epsilon",
        },
        "disabled_with_python": {"tools.theta"},
        # A job without an SDK install stays in the list when it is not a dispatch only.
        "script_without_python_text": set(),
    }


def test_only_a_job_that_just_dispatches_a_workflow_is_left_out_of_the_list() -> None:
    dispatch = (
        'gh workflow run delivery-ledger.yml --repo "$GITHUB_REPOSITORY" --ref main'
    )
    assert _ONLY_DISPATCHES_A_WORKFLOW.fullmatch(
        dispatch + ' -f run_id="$GITHUB_RUN_ID"'
    )
    for tail in (
        "; python -m tools.y",
        " && python -m tools.y",
        " | python -m tools.y",
        " `python -m tools.y`",
        " -f a=$(python -m tools.y)",
        " <(python -m tools.y)",
        " >(python -m tools.y)",
        " > out.txt",
        " \\\npython -m tools.y",
        "\npython -m tools.y",
    ):
        assert not _ONLY_DISPATCHES_A_WORKFLOW.fullmatch(dispatch + tail), tail
    # A job with a step that uses an action is kept, whatever its other step does.
    workflow = yaml.safe_load(
        f"""
jobs:
  with_an_action:
    steps:
      - uses: ./.github/actions/something
      - run: {dispatch}
  just_dispatches:
    steps:
      - run: {dispatch}
"""
    )
    assert _sdk_free_job_modules(workflow) == {"with_an_action": set()}


def test_the_list_covers_every_module_the_sdk_free_ops_checks_jobs_run() -> None:
    for workflow_path in (OPS_CHECKS, WATCHDOG_WORKFLOW):
        jobs = _sdk_free_job_modules(
            yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        )
        assert set(jobs) == set(), (
            f"unexpected SDK-free jobs in {workflow_path.name}: {jobs}"
        )
        missing = {
            job: sorted(modules - set(MUST_IMPORT_WITHOUT_SDK))
            for job, modules in jobs.items()
            if modules - set(MUST_IMPORT_WITHOUT_SDK)
        }
        assert missing == {}, (
            f"add these to MUST_IMPORT_WITHOUT_SDK ({workflow_path.name}): {missing}"
        )


def test_a_module_that_genuinely_needs_the_sdk_still_fails() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _BLOCKER.format(module="common.deploy.stage_hooks", root=str(ROOT)),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode != 0, (
        "common.deploy.stage_hooks imported with SDK blocked — blocker is broken"
    )
