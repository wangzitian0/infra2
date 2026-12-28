"""A job that hand-writes `pip install` must install what its entry module needs.

#783 wired the pre-deploy schema gate into `deploy_v2`, which made
`tools/preview_leak_check.py` -- importing `deploy_v2` for a single integer --
transitively import `yaml`. The nightly preview-leak job installs
`httpx python-dotenv rich`, so it died at `ModuleNotFoundError: No module named
'yaml'` every hour. Nothing noticed: `ops-checks.yml` runs that job only on a
schedule, so no pull request has ever exercised it.

The check asks the closed question -- *does the import succeed with exactly the
declared distributions* -- by importing the module for real with everything else
blocked, and it raises the same `ModuleNotFoundError` the runner would.

It is deliberately not a static model. An AST walk disagreed with the CI failure
it was meant to explain three times running (`from common.deploy import schema_gate`
resolving to a package `__init__` rather than the submodule; `if TYPE_CHECKING:`
counted as a runtime import; imports inside functions counted too). Nor is it
"what does `sys.modules` hold after importing with everything installed": that
over-reports every optional import behind a `try/except ImportError`, which is
exactly how it wrongly accused a job that is green in production.

Scope: jobs that run `python -m <module>` or `python <path>.py` directly. A step
under `uv run` takes its dependencies from `pyproject.toml`, which is not a
hand-written list and does not go stale the same way.

#2165 added the path form. A scheduled workflow (since deleted) ran a tool by its path
with `pip install httpx`; the tool gained an `infra2_sdk` import, and each scheduled
run failed at import for four days while this file stayed green.

#2166 added the local composite actions. A job that takes its install from
`./.github/actions/train-setup` is read with the steps of that action.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import re
from importlib.metadata import PackageNotFoundError, packages_distributions, requires
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
# Provided by the checkout, not by pip.
REPO_PACKAGES = ("common", "tools", "finance_report", "truealpha")
# The module `python -m invoke` imports from the repo root (see `_entry_modules`).
INVOKE_ENTRY = "tasks"

# Run in the subprocess: block every top-level module the job does not install, then
# import. `find_spec` raising ModuleNotFoundError is what a genuinely absent module
# does, so a `try/except ImportError` fallback still takes its fallback -- which is
# the behaviour being checked, not a case to special-case.
_PROBE = """
import json, os, sys, sysconfig

# The jobs run `python -m tools.X` from the repo root, where the root is on
# sys.path. This probe can itself run under PYTHONSAFEPATH=1 (infra-ci sets it),
# which drops the implicit cwd entry -- so put it back explicitly. Without this
# the probe reports the repo's own packages as missing, which is a fact about
# the probe and not about the job it is meant to be judging.
sys.path.insert(0, os.getcwd())

ALLOWED = (
    set(json.loads(sys.argv[1]))
    | set(sys.stdlib_module_names)
    | {sysconfig._get_sysconfigdata_name()}
)


class Blocker:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".")[0]
        if top in ALLOWED or top in sys.modules:
            return None
        raise ModuleNotFoundError(f"No module named {top!r}", name=top)


sys.meta_path.insert(0, Blocker())
try:
    __import__(sys.argv[2])
except ModuleNotFoundError as exc:
    print(json.dumps({"missing": exc.name}))
else:
    print(json.dumps({"missing": None}))
"""


def _install_lines(job: dict) -> list[str]:
    out = []
    for step in job.get("steps") or []:
        run = str(step.get("run") or "").replace("\\\n", " ")
        # `--python <path>` installs into another interpreter (the App e2e venv of
        # `app-caches`): that list is not the environment of the job's own modules.
        out += [
            line
            for line in run.splitlines()
            if "pip install" in line and "--python " not in line
        ]
    return out


# `name @ url` inside a shell substitution or assignment.
_PINNED_IN_SHELL = re.compile(r"([A-Za-z][A-Za-z0-9._-]*)\s+@\s")
# `sdk="$(python tools/sdk_requirement.py)"` prints the infra2-sdk requirement that
# uv.lock pins (#1115).
_SDK_REQUIREMENT = "tools/sdk_requirement.py"


def _named_in_shell(text: str) -> set[str]:
    found = set(_PINNED_IN_SHELL.findall(text))
    if _SDK_REQUIREMENT in text:
        found.add("infra2-sdk")
    return found


# `$( ... )`, with one level of nested parentheses -- enough for the shapes here.
_CMD_SUBST = re.compile(r"\$\((?:[^()]|\([^()]*\))*\)")


def _declared_distributions(job: dict) -> set[str] | None:
    """Distributions a job's `pip install` names, or None when it is not a list.

    None for `pip install .` / `-e .` / `-r requirements.txt`: those take the
    dependency set from a file that moves with the code, which is the thing a
    hand-written list fails to do. Checking them would assert nothing.
    """
    lines = _install_lines(job)
    if not lines:
        return None
    run_text = "\n".join(
        str(step.get("run") or "") for step in (job.get("steps") or [])
    )
    found: set[str] = set()
    for line in lines:
        tail = line.split("pip install", 1)[1]
        # `"$(python tools/sdk_requirement.py)"` names a distribution only a shell
        # can resolve. Read the name out of it and take the substitution off the
        # line: splitting on whitespace first turned a substitution's own
        # arguments into package names (`https://`, `pyproject.toml)`).
        for subst in _CMD_SUBST.findall(tail):
            found |= _named_in_shell(subst)
            tail = tail.replace(subst, " ")
        for token in tail.split():
            token = token.strip("\"'")
            if token in ("\\", ""):
                continue
            if token in (".", "-e") or token.startswith(("-r", "--requirement")):
                return None
            if token.startswith("-"):
                continue
            if token.startswith("$"):
                # A shell variable: resolve it from its assignment in the same
                # step rather than dropping it, which used to read as "this job
                # installs nothing called that" and accuse it of the gap.
                name = token.lstrip("${").rstrip("}")
                for assignment in run_text.splitlines():
                    if assignment.strip().startswith(f"{name}="):
                        found |= _named_in_shell(assignment)
                continue
            spec = token.split("@")[0].split("==")[0].split(">")[0].split("[")[0]
            if spec.strip():
                found.add(spec.strip())
    return found or None


def _is_repo_module(name: str) -> bool:
    return name in REPO_PACKAGES or name.startswith(
        tuple(f"{pkg}." for pkg in REPO_PACKAGES)
    )


def _parse_module(module: str) -> ast.Module | None:
    rel_path = ROOT / (module.replace(".", "/") + ".py")
    if not rel_path.is_file():
        return None
    try:
        return ast.parse(rel_path.read_text(encoding="utf-8"))
    except SyntaxError:
        return None


def _subprocess_modules(module: str) -> set[str]:
    """Find secondary repo modules spawned via `python -m` inside a module.

    A thin `tools/` entry (core.harness.md §5.3) holds no logic: its `main` is in
    a `common/` module that it imports at top level. The scan also reads each repo
    module that the entry imports at top level (one hop), so the commands that the
    logic module spawns stay in scope.
    """
    tree = _parse_module(module)
    if tree is None:
        return set()
    trees = [tree]
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if _is_repo_module(node.module) and (sub := _parse_module(node.module)):
                trees.append(sub)
    found: set[str] = set()
    for node in (n for t in trees for n in ast.walk(t)):
        if isinstance(node, (ast.List, ast.Tuple)):
            elements = [
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            for i, val in enumerate(elements):
                if val == "-m" and i + 1 < len(elements):
                    target = elements[i + 1]
                    if target in REPO_PACKAGES or target.startswith(
                        tuple(f"{pkg}." for pkg in REPO_PACKAGES)
                    ):
                        found.add(target)
    return found


# `python tools/x.py`: a repo file that runs by path. The probe imports it as `tools.x`.
_SCRIPT_BY_PATH = re.compile(
    r"\bpython[0-9.]*(?:\s+-[A-Za-z]+)*\s+[\"']?(?:\./)?((?:"
    + "|".join(REPO_PACKAGES)
    + r")(?:/\w+)+)\.py\b"
)


def _entry_modules(job: dict) -> set[str]:
    """Repo modules run as `python -m` or by file path, excluding anything under `uv run`."""
    found: set[str] = set()
    for step in job.get("steps") or []:
        run = str(step.get("run") or "").replace("\\\n", " ")
        for line in run.splitlines():
            if "uv run" in line:
                continue
            for script in _SCRIPT_BY_PATH.findall(line):
                found.add(script.replace("/", "."))
            tokens = line.split()
            for index, token in enumerate(tokens):
                if token == "-m" and index + 1 < len(tokens):
                    candidate = tokens[index + 1]
                    if candidate == "invoke":
                        # invoke imports the root `tasks.py`, and through
                        # `tools.loader` every task module, before it runs one
                        # task. #1016: a task module gained an SDK import and the
                        # job that only runs `python -m invoke` died at import.
                        found.add(INVOKE_ENTRY)
                    elif candidate in REPO_PACKAGES or candidate.startswith(
                        tuple(f"{pkg}." for pkg in REPO_PACKAGES)
                    ):
                        found.add(candidate)
    expanded = set(found)
    for mod in list(found):
        expanded |= _subprocess_modules(mod)
    return expanded


def _dependency_closure(distributions: set[str]) -> set[str]:
    """`pip install httpx` also installs idna, certifi, httpcore, anyio, sniffio.

    Read from installed metadata rather than listed here, for the same reason the
    workflows' own lists are the thing under test. Requirements carrying an
    `extra ==` marker are skipped by evaluating with `extra: ""`: an optional extra
    is not installed by a bare `pip install <dist>`, whereas unconditional platform
    or python_version markers that evaluate true in the active interpreter are included.
    """
    from packaging.requirements import Requirement

    seen: set[str] = set()
    frontier = {d.lower().replace("_", "-") for d in distributions}
    while frontier:
        dist = frontier.pop()
        if dist in seen:
            continue
        seen.add(dist)
        try:
            reqs = requires(dist) or []
        except PackageNotFoundError:
            continue
        for req in reqs:
            parsed = Requirement(req)
            if parsed.marker is not None and not parsed.marker.evaluate({"extra": ""}):
                continue
            frontier.add(parsed.name.lower().replace("_", "-"))
    return seen


def _import_names(distributions: set[str]) -> set[str]:
    """Import names the declared distributions -- and their dependencies -- provide."""
    by_dist: dict[str, set[str]] = {}
    for import_name, dists in packages_distributions().items():
        for dist in dists:
            by_dist.setdefault(dist.lower().replace("_", "-"), set()).add(import_name)
    names = set(REPO_PACKAGES) | {INVOKE_ENTRY}
    for dist in _dependency_closure(distributions):
        names.add(dist.replace("-", "_"))
        names |= by_dist.get(dist, set())
    return names


_LOCAL_ACTION = "./.github/actions/"


def _with_local_actions(job: dict) -> dict:
    """Return `job` with each local composite action replaced by the steps of that action.

    `train-setup` installs a hand-written list for the jobs of the release train. A job
    that takes its install from an action has no `pip install` line of its own.
    """
    steps: list[dict] = []
    for step in job.get("steps") or []:
        uses = str(step.get("uses") or "")
        if not uses.startswith(_LOCAL_ACTION):
            steps.append(step)
            continue
        action = ROOT / uses.removeprefix("./") / "action.yml"
        document = yaml.safe_load(action.read_text(encoding="utf-8")) or {}
        steps += (document.get("runs") or {}).get("steps") or []
    return {**job, "steps": steps}


def _cases():
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            job = _with_local_actions(job)
            declared = _declared_distributions(job)
            if declared is None:
                continue
            for module in sorted(_entry_modules(job)):
                yield pytest.param(
                    path.name, job_id, module, declared, id=f"{job_id}:{module}"
                )


CASES = list(_cases())


def test_the_case_list_is_not_empty():
    """A collection bug yielding nothing would make every case below vacuous --
    green because it checked nothing, the failure shape this file is about."""
    assert len(CASES) >= 20, [case.id for case in CASES]


def _missing_import(declared: set[str], module: str) -> str | None:
    """Return the first module that `module` cannot import with `declared` installed."""
    allowed = json.dumps(sorted(_import_names(declared)))
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, allowed, module],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"probe crashed for {module}:\n{result.stderr[-2000:]}"
    )
    return json.loads(result.stdout.splitlines()[-1])["missing"]


def test_a_script_run_by_path_is_an_entry_module() -> None:
    """#2165: the job shape that failed in a scheduled run must fail this check."""
    job = {
        "steps": [
            {"run": "python -m pip install --quiet httpx"},
            {"run": "python tools/preview_leak_check.py --apply || exit 1"},
        ]
    }
    declared = _declared_distributions(job)

    assert declared == {"httpx"}
    assert "tools.preview_leak_check" in _entry_modules(job)
    assert _missing_import(declared, "tools.preview_leak_check") == "infra2_sdk"


@pytest.mark.parametrize(
    "line",
    [
        "python tools/preview_leak_check.py",
        "python3 tools/preview_leak_check.py --apply || exit 1",
        "python -u tools/preview_leak_check.py",
        "python ./tools/preview_leak_check.py",
        'python "tools/preview_leak_check.py"',
    ],
)
def test_each_form_of_a_script_path_is_an_entry_module(line: str) -> None:
    assert _entry_modules({"steps": [{"run": line}]}) == {"tools.preview_leak_check"}


def test_a_job_is_read_with_the_steps_of_its_local_action() -> None:
    """The release-train jobs take their install from `train-setup`: they must be cases."""
    job = _with_local_actions(
        {
            "steps": [
                {"uses": "./.github/actions/train-setup"},
                {"run": "python -m tools.x"},
            ]
        }
    )

    assert "infra2-sdk" in (_declared_distributions(job) or set())
    assert {
        case.values[1] for case in CASES if case.values[0] == "reconcile-iac-inputs.yml"
    } >= {
        "pre",
        "operation",
    }


@pytest.mark.parametrize(("workflow", "job_id", "module", "declared"), CASES)
def test_a_job_can_import_what_it_runs(workflow, job_id, module, declared) -> None:
    missing = _missing_import(declared, module)
    assert missing is None, (
        f"{workflow}:{job_id} runs `{module}`, which needs {missing!r} — "
        f"its `pip install {' '.join(sorted(declared))}` does not install it, so the "
        f"job dies at ModuleNotFoundError. A module gained a transitive import and "
        f"the hand-written list did not move with it (#783)."
    )


def test_the_ledger_harvest_imports_the_standard_library_only() -> None:
    """`delivery-ledger.yml` installs no dependency before `python -m tools.delivery_ledger`.

    No job in that file has a `pip install` line, so `test_a_job_can_import_what_it_runs`
    has no case for it. A third-party or `infra2_sdk` import in the closure of the harvest
    would fail each harvest at import (the #2165 failure) with no test red.
    """
    assert _missing_import(set(), "tools.delivery_ledger") is None


def test_ops_checks_jobs_do_not_hand_maintain_pip_install_lists() -> None:
    """#800: `ops-checks.yml` jobs must install from `pyproject.toml` (`pip install -e .`
    or `uv sync --locked`), never a hand-maintained `pip install <pkg1> <pkg2>` list."""
    workflow = (
        yaml.safe_load((WORKFLOWS / "ops-checks.yml").read_text(encoding="utf-8")) or {}
    )
    offenders: list[str] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        declared = _declared_distributions(job)
        if declared is not None:
            offenders.append(
                f"ops-checks.yml:{job_id} declares hand-written list {sorted(declared)}"
            )
    assert offenders == [], "\n".join(offenders)


def _unlocked_uv_invocations(workflows_dir: Path) -> list[str]:
    """Return `workflow:job:step:line` for any `uv run` or `uv sync` missing `--locked`/`--frozen`."""
    violations: list[str] = []
    for path in sorted(workflows_dir.glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_id, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                run = str(step.get("run") or "").replace("\\\n", " ")
                for raw_line in run.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if re.search(r"\buv\s+(?:run|sync)\b", line):
                        if "--locked" not in line and "--frozen" not in line:
                            violations.append(f"{path.name}:{job_id}:{line}")
    return violations


def test_workflows_use_locked_or_frozen_on_uv_run_and_sync(
    tmp_path: Path,
) -> None:
    """#1145: `uv run` and `uv sync` across all workflows must carry `--locked` or `--frozen`
    so a stale `uv.lock` fails loudly instead of silently re-resolving."""
    violations = _unlocked_uv_invocations(WORKFLOWS)
    assert violations == [], "Unlocked uv invocations:\n" + "\n".join(violations)

    # Mutation proof: an unlocked `uv run` in a synthetic workflow is caught.
    (tmp_path / "bad.yml").write_text(
        "jobs:\n  apply:\n    steps:\n      - run: uv run python tools/probe.py\n",
        encoding="utf-8",
    )
    assert _unlocked_uv_invocations(tmp_path) == [
        "bad.yml:apply:uv run python tools/probe.py"
    ]
