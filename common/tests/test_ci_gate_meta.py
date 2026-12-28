"""CI gate meta tests: ruleset audit, schema and defanging."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from common.core import ci_contract as ci_spec
from common.core.ci_contract import load_delivery_stages

from common.core import ci_gate_ruleset_audit as cgra

ROOT = Path(__file__).resolve().parents[2]
INFRA_CI = ".github/workflows/infra-ci.yml"
INFRA_CI_PATH = ROOT / INFRA_CI
STAGES = set(load_delivery_stages())


def _gate(**over):
    base = dict(
        id="infra_ci.compose_validate",
        stage="github_ci.merge_authority",
        task_category="compose_validate",
        workflow=INFRA_CI,
        job="validate-compose",
    )
    base.update(over)
    return base


def test_reconcile_plan_gate_fetches_pr_base_sha_and_fails_on_diff_error(
    tmp_path: Path,
) -> None:
    """#1622:shallow PR checkouts must fetch the PR base SHA explicitly and fail closed."""
    wf_path = Path(__file__).resolve().parents[2] / ".github/workflows/infra-ci.yml"
    workflow = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["test-deployer-logic"]["steps"]
    step = next(
        item
        for item in steps
        if item.get("name") == "Gate reconcile plan builds for changed files"
    )
    script_template = step["run"]
    assert "origin/main...HEAD" not in script_template
    assert "mapfile" not in script_template
    assert "github.event.pull_request.base.sha" in script_template

    bare_repo = tmp_path / "remote.git"
    work_repo = tmp_path / "work"
    shallow_repo = tmp_path / "shallow"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare_repo)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(bare_repo),
            "config",
            "uploadpack.allowAnySHA1InWant",
            "true",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "clone", str(bare_repo), str(work_repo)],
        check=True,
        capture_output=True,
    )
    for cfg_key, cfg_val in (
        ("user.email", "ci@example.test"),
        ("user.name", "CI Test"),
    ):
        subprocess.run(
            ["git", "-C", str(work_repo), "config", cfg_key, cfg_val],
            check=True,
            capture_output=True,
        )
    (work_repo / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(work_repo), "add", "base.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "commit", "-m", "base commit"],
        check=True,
        capture_output=True,
    )
    base_sha = subprocess.check_output(
        ["git", "-C", str(work_repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    subprocess.run(
        ["git", "-C", str(work_repo), "push", "-u", "origin", "main"],
        check=True,
        capture_output=True,
    )

    subprocess.run(
        ["git", "-C", str(work_repo), "checkout", "-b", "feature/test"],
        check=True,
        capture_output=True,
    )
    (work_repo / "changed.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(work_repo), "add", "changed.py"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "commit", "-m", "pr commit"],
        check=True,
        capture_output=True,
    )
    pr_sha = subprocess.check_output(
        ["git", "-C", str(work_repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    subprocess.run(
        ["git", "-C", str(work_repo), "push", "-u", "origin", "feature/test"],
        check=True,
        capture_output=True,
    )

    subprocess.run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            "feature/test",
            f"file://{bare_repo}",
            str(shallow_repo),
        ],
        check=True,
        capture_output=True,
    )

    def _run_step(
        target_base: str, has_non_doc: str = "true"
    ) -> subprocess.CompletedProcess[str]:
        rendered = (
            script_template.replace("${{ github.workspace }}", str(shallow_repo))
            .replace("${{ github.event.pull_request.base.sha }}", target_base)
            .replace("${{ needs.detect-changes.outputs.has_non_doc }}", has_non_doc)
            .replace(
                "uv run --locked --no-sync python -m tools.reconcile_iac_inputs",
                "printf 'RECONCILE:%s\\n'",
            )
        )
        return subprocess.run(
            ["bash", "-c", rendered],
            capture_output=True,
            text=True,
            check=False,
        )

    ok_res = _run_step(base_sha, has_non_doc="true")
    assert ok_res.returncode == 0, ok_res.stderr
    assert "changed.py" in ok_res.stdout

    empty_res = _run_step(pr_sha, has_non_doc="true")
    assert empty_res.returncode != 0
    assert "zero changed files" in empty_res.stdout + empty_res.stderr

    bad_sha_res = _run_step("deadbeef" * 5, has_non_doc="true")
    assert bad_sha_res.returncode != 0

    sub_src = tmp_path / "sub_src"
    subprocess.run(
        ["git", "init", "-b", "main", str(sub_src)], check=True, capture_output=True
    )
    for cfg_key, cfg_val in (
        ("user.email", "ci@example.test"),
        ("user.name", "CI Test"),
    ):
        subprocess.run(
            ["git", "-C", str(sub_src), "config", cfg_key, cfg_val],
            check=True,
            capture_output=True,
        )
    (sub_src / "README.md").write_text("sub\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(sub_src), "add", "README.md"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(sub_src), "commit", "-m", "sub init"],
        check=True,
        capture_output=True,
    )

    sub_clone = tmp_path / "sub_shallow"
    subprocess.run(
        ["git", "-C", str(work_repo), "checkout", "main"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "checkout", "-b", "feature/submodule"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(work_repo),
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(sub_src),
            "ext-tool",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "commit", "-m", "add submodule"],
        check=True,
        capture_output=True,
    )
    sub_base = subprocess.check_output(
        ["git", "-C", str(work_repo), "rev-parse", "HEAD"], text=True
    ).strip()
    (sub_src / "README.md").write_text("sub v2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(sub_src), "commit", "-am", "sub v2"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(work_repo),
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "update",
            "--remote",
            "ext-tool",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "commit", "-am", "bump submodule"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(work_repo), "push", "-u", "origin", "feature/submodule"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            "feature/submodule",
            f"file://{bare_repo}",
            str(sub_clone),
        ],
        check=True,
        capture_output=True,
    )
    sub_res = subprocess.run(
        [
            "bash",
            "-c",
            script_template.replace("${{ github.workspace }}", str(sub_clone))
            .replace("${{ github.event.pull_request.base.sha }}", sub_base)
            .replace("${{ needs.detect-changes.outputs.has_non_doc }}", "true")
            .replace(
                "uv run --locked --no-sync python -m tools.reconcile_iac_inputs",
                "printf 'RECONCILE:%s\\n'",
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sub_res.returncode == 0, sub_res.stderr
    assert "RECONCILE:--changed-file\nRECONCILE:ext-tool" in sub_res.stdout


# ========== ruleset audit ==========

# Every audit() now also asks whether the rulesets carrying those checks are
# enforcing and un-bypassable. These tests are about the check list, so they
# state a healthy posture explicitly rather than reaching the network.
_HEALTHY_POSTURE = {"rulesets": [], "inactive": [], "bypassable": []}


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _opener_returning(rules: list[dict]):
    def opener(request, timeout=0):
        return _Resp(json.dumps(rules).encode())

    return opener


def _raising_opener(request, timeout=0):
    raise OSError("github unreachable")


def _required_status_checks_rule(contexts: list[str]) -> dict:
    return {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": c} for c in contexts]},
    }


def test_live_required_contexts_extracts_from_required_status_checks_rule() -> None:
    rules = [
        {"type": "deletion"},
        _required_status_checks_rule(["Lint Python Code", "Validate Compose Files"]),
    ]
    result = cgra._live_required_contexts(
        "wangzitian0/infra2", "main", "tok", opener=_opener_returning(rules)
    )
    # The reader now also returns the ruleset ids those rules came from, so the
    # audit can ask whether those rulesets are enforcing at all.
    contexts, ruleset_ids = result
    assert contexts == {"Lint Python Code", "Validate Compose Files"}
    assert isinstance(ruleset_ids, set)


def test_live_required_contexts_is_failsafe_none_on_network_error() -> None:
    result = cgra._live_required_contexts(
        "wangzitian0/infra2", "main", "tok", opener=_raising_opener
    )
    assert result is None


def test_audit_reports_in_sync_when_declared_matches_live(monkeypatch) -> None:
    monkeypatch.setattr(
        cgra,
        "_blocking_gates",
        lambda: [
            {"id": "infra_ci.lint_python", "workflow": "wf.yml", "job": "lint-python"}
        ],
    )
    monkeypatch.setattr(cgra, "_job_display_name", lambda *_a: "Lint Python Code")
    monkeypatch.setattr(cgra, "_defanged", lambda *_a: [])
    monkeypatch.setattr(
        cgra,
        "_live_required_contexts",
        lambda *_a, **_kw: ({"Lint Python Code"}, {1}),
    )

    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: _HEALTHY_POSTURE)
    result = cgra.audit(token="tok")
    assert result["status"] == "in_sync"
    assert result["missing_from_ruleset"] == []
    assert result["extra_in_ruleset"] == []


def test_audit_flags_gate_missing_from_ruleset(monkeypatch) -> None:
    monkeypatch.setattr(
        cgra,
        "_blocking_gates",
        lambda: [
            {"id": "infra_ci.lint_python", "workflow": "wf.yml", "job": "lint-python"}
        ],
    )
    monkeypatch.setattr(cgra, "_job_display_name", lambda *_a: "Lint Python Code")
    monkeypatch.setattr(cgra, "_defanged", lambda *_a: [])
    monkeypatch.setattr(
        cgra, "_live_required_contexts", lambda *_a, **_kw: (set(), {1})
    )

    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: _HEALTHY_POSTURE)
    result = cgra.audit(token="tok")
    assert result["status"] == "drift"
    assert result["missing_from_ruleset"] == ["Lint Python Code"]


def test_audit_flags_extra_check_in_ruleset_not_declared(monkeypatch) -> None:
    monkeypatch.setattr(cgra, "_blocking_gates", lambda: [])
    monkeypatch.setattr(
        cgra,
        "_live_required_contexts",
        lambda *_a, **_kw: ({"Some Unregistered Check"}, {1}),
    )

    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: _HEALTHY_POSTURE)
    result = cgra.audit(token="tok")
    assert result["status"] == "drift"
    assert result["extra_in_ruleset"] == ["Some Unregistered Check"]


def test_audit_flags_self_contradicting_gate(monkeypatch) -> None:
    """A blocks_merge: true gate whose job is continue-on-error can never actually
    block — even if the ruleset happens to list it, the declaration is dishonest."""
    monkeypatch.setattr(
        cgra,
        "_blocking_gates",
        lambda: [
            {
                "id": "infra_ci.lint_python",
                "workflow": "wf.yml",
                "job": "lint-python",
            }
        ],
    )
    monkeypatch.setattr(cgra, "_job_display_name", lambda *_a: "Lint Python Code")
    monkeypatch.setattr(cgra, "_defanged", lambda *_a: ["Run ruff check"])
    monkeypatch.setattr(
        cgra,
        "_live_required_contexts",
        lambda *_a, **_kw: ({"Lint Python Code"}, {1}),
    )

    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: _HEALTHY_POSTURE)
    result = cgra.audit(token="tok")
    assert result["status"] == "drift"
    # The report names which part was defanged, not just which gate: a
    # reader who has to open the workflow to find out is one step
    # further from fixing it.
    assert result["self_contradicting_gates"] == [
        "infra_ci.lint_python (Run ruff check)"
    ]


def test_audit_is_undetermined_when_live_state_unreachable(monkeypatch) -> None:
    monkeypatch.setattr(cgra, "_blocking_gates", lambda: [])
    monkeypatch.setattr(cgra, "_live_required_contexts", lambda *_a, **_kw: None)

    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: _HEALTHY_POSTURE)
    result = cgra.audit(token="tok")
    assert result["live_required_checks"] is None
    assert result["status"].startswith("undetermined")


def test_current_inventory_matches_the_real_infra_ci_workflow() -> None:
    """Every declared blocking gate must resolve to a real job `name:` in its
    workflow file — catches a gate pointing at a renamed/removed job."""
    gates = list(cgra._blocking_gates())
    assert len(gates) > 0, (
        "No blocking gates found in inventory (GREEN-WHILE-EMPTY risk)"
    )
    for gate in gates:
        name = cgra._job_display_name(gate["workflow"], gate["job"])
        assert name is not None, (
            f"{gate['id']} -> {gate['workflow']}:{gate['job']} has no job name"
        )


def test_current_inventory_has_no_self_contradicting_gates() -> None:
    """Regression guard for #504: a blocks_merge: true gate must not be
    continue-on-error (it could never actually block).

    Now reads step level too. A `continue-on-error` on the step that runs the
    check defangs the gate exactly as thoroughly as one on the job, and was
    invisible here until it was measured. A deliberate exemption declares
    itself with `# gate-exempt: <reason>` beside the step.
    """
    gates = list(cgra._blocking_gates())
    assert len(gates) > 0, (
        "No blocking gates found in inventory (GREEN-WHILE-EMPTY risk)"
    )
    contradicting = [
        f"{gate['id']} ({', '.join(found)})"
        for gate in gates
        if (found := cgra._defanged(gate["workflow"], gate["job"]))
    ]
    assert contradicting == []


def test_a_ruleset_that_is_not_enforcing_is_drift(monkeypatch) -> None:
    """A ruleset set to `disabled` or `evaluate` keeps every rule listed and
    stops applying them — the check list above becomes decorative.

    Editable from the GitHub UI, which leaves no commit, no diff, nothing in
    this repository for a reviewer to see. This audit is the only thing
    positioned to notice.
    """
    monkeypatch.setattr(cgra, "_blocking_gates", lambda: [])
    monkeypatch.setattr(
        cgra, "_live_required_contexts", lambda *_a, **_kw: (set(), {1})
    )
    monkeypatch.setattr(
        cgra,
        "_ruleset_posture",
        lambda *_a, **_kw: {
            "rulesets": [{"id": 1, "name": "main", "enforcement": "evaluate"}],
            "inactive": ["main: enforcement=evaluate"],
            "bypassable": [],
        },
    )

    result = cgra.audit(token="tok")
    assert result["status"] == "drift"
    assert result["inactive_rulesets"] == ["main: enforcement=evaluate"]


def test_a_bypassable_ruleset_is_drift(monkeypatch) -> None:
    """Anyone in `bypass_actors` merges past every required check.

    Nothing else in this repository can see that list — it is not a file.
    """
    monkeypatch.setattr(cgra, "_blocking_gates", lambda: [])
    monkeypatch.setattr(
        cgra, "_live_required_contexts", lambda *_a, **_kw: (set(), {1})
    )
    monkeypatch.setattr(
        cgra,
        "_ruleset_posture",
        lambda *_a, **_kw: {
            "rulesets": [{"id": 1, "name": "main", "enforcement": "active"}],
            "inactive": [],
            "bypassable": ["main: 1 bypass actor(s)"],
        },
    )

    result = cgra.audit(token="tok")
    assert result["status"] == "drift"
    assert result["bypassable_rulesets"] == ["main: 1 bypass actor(s)"]


def test_an_unreadable_posture_is_undetermined_not_in_sync(monkeypatch) -> None:
    """Fail-safe, matching how an unreachable rules API is already handled: a
    posture nobody could read is not a healthy one."""
    monkeypatch.setattr(cgra, "_blocking_gates", lambda: [])
    monkeypatch.setattr(
        cgra, "_live_required_contexts", lambda *_a, **_kw: (set(), {1})
    )
    monkeypatch.setattr(cgra, "_ruleset_posture", lambda *_a, **_kw: None)

    result = cgra.audit(token="tok")
    assert result["status"].startswith("undetermined")
    assert "in_sync" not in result["status"]


def test_live_required_contexts_returns_contexts_and_their_ruleset_ids() -> None:
    """The shape the annotation promises (#789 review found them disagreeing).

    The ids ride along with the contexts because `_ruleset_posture` needs them
    and this is the call that already knows them -- asking twice would let the
    two answers describe different rulesets.
    """
    import json
    from contextlib import contextmanager

    from common.core.ci_gate_ruleset_audit import _live_required_contexts

    payload = [
        {
            "ruleset_id": 42,
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "Lint Python Code"}]},
        },
        {"ruleset_id": 7, "type": "deletion"},
    ]

    @contextmanager
    def opener(request, timeout=None):
        assert request.headers["Authorization"] == "Bearer t0ken", (
            "the caller's token must reach the request"
        )

        class _R:
            def read(self):
                return json.dumps(payload).encode()

        yield _R()

    result = _live_required_contexts("o/r", "main", "t0ken", opener=opener)
    assert isinstance(result, tuple) and len(result) == 2, result
    contexts, ruleset_ids = result
    assert contexts == {"Lint Python Code"}
    assert ruleset_ids == {42, 7}, "every ruleset seen, not only the ones with checks"


def test_an_unreachable_rules_api_is_undetermined_not_empty() -> None:
    """None, not ([], []): a caller reading "no requirements" from a failed call
    is the same hole as an empty protected set."""
    from common.core.ci_gate_ruleset_audit import _live_required_contexts

    def opener(request, timeout=None):
        raise OSError("network down")

    assert _live_required_contexts("o/r", "main", "t", opener=opener) is None


_DECLARED = sorted(
    cgra._job_display_name(g["workflow"], g["job"]) for g in cgra._blocking_gates()
)


@pytest.mark.parametrize(
    ("live", "expected"),
    [
        (
            ({*_DECLARED[1:], "Ghost check"}, {1}),
            f"drift: not required by the ruleset: {_DECLARED[0]}; "
            "required but not declared: Ghost check",
        ),
        (
            None,
            "not read, drift unknown: undetermined (could not reach GitHub rules API)",
        ),
    ],
)
def test_the_ruleset_drift_page_names_what_drifted(
    monkeypatch, tmp_path, capsys, live, expected
) -> None:
    """The recorder keeps the last output line of the audit: it must say what is wrong, and
    a ruleset that could not be read is not a drift."""
    from common.deploy import deploy_guard_audit as dga
    from common.observability import ops_report_readers as readers

    monkeypatch.setattr(cgra, "_live_required_contexts", lambda *_a: live)
    monkeypatch.setattr(
        cgra,
        "_ruleset_posture",
        lambda *_a: {"rulesets": [], "inactive": [], "bypassable": []},
    )

    def run_audit(argv, **_kw):
        capsys.readouterr()
        code = cgra.main(["--enforce", "--token", "t"])
        out, err = capsys.readouterr()
        return subprocess.CompletedProcess(argv, code, out, err)

    env = {readers.DEPLOY_GUARD_REPORT_ENV: str(tmp_path / "report.json")}
    key = "guard:ruleset-drift"
    dga.run_recorded_check(key, "branch ruleset", ["audit"], env=env, runner=run_audit)
    pairs = readers.deploy_guard_confirmed_finding_pairs(
        env, keys=(key,), include_hooks=False
    )
    assert pairs == [(key, f"- {key}: branch ruleset: {expected}")]


# ========== defanging ==========


def _wf(text: str) -> dict:
    return yaml.safe_load(text)


STEP_LEVEL = """
jobs:
  gate:
    steps:
      - name: Run ruff check
        continue-on-error: true
        run: ruff check .
"""

JOB_LEVEL = """
jobs:
  gate:
    continue-on-error: true
    steps:
      - name: Run ruff check
        run: ruff check .
"""

EXEMPTED = """
jobs:
  gate:
    steps:
      - name: Upload coverage
        # gate-exempt: reports a number, does not check one
        continue-on-error: true
        uses: third-party/coverage-report@v1
"""


def test_a_step_level_continue_on_error_is_found() -> None:
    """The case that was invisible, and the reason this file exists."""
    assert ci_spec.defanged_steps(_wf(STEP_LEVEL), "gate", STEP_LEVEL) == [
        "Run ruff check"
    ]


def test_job_level_is_still_found() -> None:
    """Deepening the check must not lose the level it already had."""
    assert ci_spec.defanged_steps(_wf(JOB_LEVEL), "gate", JOB_LEVEL) == ["<job>"]


def test_a_declared_exemption_is_not_a_finding() -> None:
    """Otherwise the check is noise, and a noisy gate gets switched off."""
    assert ci_spec.defanged_steps(_wf(EXEMPTED), "gate", EXEMPTED) == []


def test_an_undeclared_exemption_is_a_finding() -> None:
    """The control for the test above: the comment is doing the work, not the
    step's name or what it uses."""
    without = EXEMPTED.replace(
        "        # gate-exempt: reports a number, does not check one\n", ""
    )
    assert ci_spec.defanged_steps(_wf(without), "gate", without) == ["Upload coverage"]


def test_without_the_source_every_one_is_reported() -> None:
    """Exemptions live in comments, which YAML parsing discards.

    A caller that cannot supply the text gets the unfiltered list rather than a
    quietly shorter one — wrong in the direction that shows up.
    """
    assert ci_spec.defanged_steps(_wf(EXEMPTED), "gate") == ["Upload coverage"]


@pytest.mark.parametrize(
    "job", ("lint-python", "test-deployer-logic", "validate-compose")
)
def test_the_real_required_jobs_carry_no_undeclared_exemption(job: str) -> None:
    """The live assertion. A new `continue-on-error` on a required job has to
    explain itself before this goes green again."""
    source = INFRA_CI_PATH.read_text(encoding="utf-8")
    found = ci_spec.defanged_steps(ci_spec.load_workflow(INFRA_CI_PATH), job, source)
    assert not found, (
        f"{job} has step(s) whose failure cannot fail it and which give no reason: "
        f"{found}. Add `# gate-exempt: <reason>` if that is deliberate."
    )


def test_a_missing_workflow_reports_nothing_rather_than_raising() -> None:
    """An auditor's job is to report; a deleted workflow is a finding for the
    caller to phrase, not a traceback."""
    # Built from segments: spelling it whole would make
    # test_workflow_reference_contract read it as a reference to a
    # workflow that ought to exist.
    absent = ROOT / ".github" / "workflows" / "does-not-exist.yml"
    assert ci_spec.load_workflow(absent) == {}


# -- An exemption exempts one thing (#788 review) ------------------------------------

JOB_LEVEL_PLUS_EXEMPTED_STEP = """
jobs:
  gate:
    continue-on-error: true
    runs-on: ubuntu-latest
    steps:
      - name: Run ruff check
        run: ruff check .
      - name: Upload coverage
        # gate-exempt: reports a number, does not check one
        continue-on-error: true
        uses: third-party/coverage-report@v1
"""

EXEMPTED_JOB = """
jobs:
  gate:
    # gate-exempt: advisory only, declared blocks_merge:false
    continue-on-error: true
    runs-on: ubuntu-latest
    steps:
      - name: Run ruff check
        run: ruff check .
"""


def test_an_exempted_step_does_not_silence_its_job() -> None:
    """The bypass this audit would otherwise have rebuilt inside itself.

    The job is `continue-on-error: true` AND an unrelated coverage step carries a
    `# gate-exempt:`. Reading the exemptions as one workflow-wide flag (`not exempt`)
    made the second fact hide the first: add one exempted step anywhere in the file
    and a required job could be defanged silently -- exactly the drift this audit
    exists to detect.
    """
    found = ci_spec.defanged_steps(
        _wf(JOB_LEVEL_PLUS_EXEMPTED_STEP), "gate", JOB_LEVEL_PLUS_EXEMPTED_STEP
    )
    assert found == ["<job>"], found


def test_a_job_can_be_exempted_by_its_own_comment() -> None:
    """The counterpart: the exemption keyed to the job itself does apply to it,
    so the mechanism still has a legitimate job-level use."""
    assert ci_spec.defanged_steps(_wf(EXEMPTED_JOB), "gate", EXEMPTED_JOB) == []


def test_one_jobs_exemption_does_not_carry_to_another() -> None:
    """Keying is per declaration, not 'the last comment seen wins the file'."""
    two_jobs = (
        EXEMPTED_JOB
        + """  other:
    continue-on-error: true
    runs-on: ubuntu-latest
    steps:
      - name: Run tests
        run: pytest
"""
    )
    assert ci_spec.defanged_steps(_wf(two_jobs), "gate", two_jobs) == []
    assert ci_spec.defanged_steps(_wf(two_jobs), "other", two_jobs) == ["<job>"]


# -- load_workflow's docstring promise (#788 review) ----------------------------------


@pytest.mark.parametrize("body", ["", "null\n", "- a\n- b\n", "just a string\n"])
def test_valid_yaml_that_is_not_a_mapping_reads_as_empty(tmp_path, body) -> None:
    """`yaml.safe_load` happily returns None/list/str, which sails past the
    YAMLError handler and breaks every `.get()` downstream."""
    p = tmp_path / "wf.yml"
    p.write_text(body, encoding="utf-8")
    assert ci_spec.load_workflow(p) == {}


def test_an_unreadable_file_reads_as_empty(tmp_path) -> None:
    """The docstring promised {} for 'absent or unreadable', but only malformed
    YAML was caught -- a permission error or invalid UTF-8 raised through it."""
    bad_utf8 = tmp_path / "bad.yml"
    bad_utf8.write_bytes(b"jobs:\n  gate:\n    name: \xff\xfe\n")
    assert ci_spec.load_workflow(bad_utf8) == {}

    no_read = tmp_path / "locked.yml"
    no_read.write_text("jobs: {}\n", encoding="utf-8")
    no_read.chmod(0o000)
    try:
        # chmod does not stop root, and permission semantics differ by platform
        # (#788 review). Assert the OSError path only where the chmod actually
        # took effect; otherwise this fails for a reason that is not the code's.
        try:
            no_read.read_bytes()
        except OSError:
            assert ci_spec.load_workflow(no_read) == {}
        else:
            pytest.skip("this environment can read a 0o000 file")
    finally:
        no_read.chmod(0o644)


# -- One read, and an exemption that stays where it was written (#788 review 2) ------


def test_read_workflow_returns_parse_and_source_together(tmp_path) -> None:
    """Two reads meant two failure paths and one handler; callers take both here."""
    wf = tmp_path / "wf.yml"
    wf.write_text(JOB_LEVEL, encoding="utf-8")
    parsed, source = ci_spec.read_workflow(wf)
    assert parsed["jobs"]["gate"]["continue-on-error"] is True
    assert source == JOB_LEVEL


def test_read_workflow_of_an_unreadable_file_yields_no_source(tmp_path) -> None:
    """The second read was the unhandled one: a caller that got {} from
    load_workflow still crashed fetching the comments."""
    bad = tmp_path / "bad.yml"
    bad.write_bytes(b"jobs:\n  gate:\n    name: \xff\xfe\n")
    assert ci_spec.read_workflow(bad) == ({}, "")
    assert ci_spec.read_workflow(tmp_path / "absent.yml") == ({}, "")


def test_read_workflow_keeps_the_text_when_only_the_yaml_is_broken(tmp_path) -> None:
    wf = tmp_path / "wf.yml"
    wf.write_text("jobs: [\n", encoding="utf-8")
    parsed, source = ci_spec.read_workflow(wf)
    assert parsed == {} and source == "jobs: [\n"


UNNAMED_EXEMPT_STEP = """
jobs:
  gate:
    continue-on-error: true
    runs-on: ubuntu-latest
    steps:
      - # gate-exempt: nothing should be exempted by this
        run: ./flaky.sh
        continue-on-error: true
"""


def test_a_comment_on_an_unnamed_step_exempts_nothing() -> None:
    """The bypass one level down from the last one.

    `current` used to survive into the next declaration, so a bare
    `- # gate-exempt:` still pointed at the enclosing job and silenced the job's
    own `continue-on-error`. The docstring already promised it exempted nothing.
    """
    found = ci_spec.defanged_steps(
        _wf(UNNAMED_EXEMPT_STEP), "gate", UNNAMED_EXEMPT_STEP
    )
    assert "<job>" in found, found
    assert any(f.startswith("step #") for f in found), found


def test_an_exemption_can_be_keyed_to_a_step_named_only_by_uses() -> None:
    """`defanged_steps` reports such a step by its `uses`, so that is the name an
    exemption has to be written against for a reader to match them up."""
    wf = """
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: third-party/coverage-report@v1
        # gate-exempt: reports a number, does not check one
        continue-on-error: true
"""
    assert ci_spec.defanged_steps(_wf(wf), "gate", wf) == []


@pytest.mark.parametrize(
    "node", ["jobs:\n  gate: notamapping\n", "jobs:\n  gate:\n    - a\n"]
)
def test_a_job_node_that_is_not_a_mapping_is_not_a_crash(node) -> None:
    assert ci_spec.defanged_steps(_wf(node), "gate", node) == []


def test_steps_that_are_not_a_list_of_mappings_are_not_a_crash() -> None:
    wf = "jobs:\n  gate:\n    continue-on-error: true\n    steps: oops\n"
    assert ci_spec.defanged_steps(_wf(wf), "gate", wf) == ["<job>"]
    wf2 = "jobs:\n  gate:\n    steps:\n      - just a string\n"
    assert ci_spec.defanged_steps(_wf(wf2), "gate", wf2) == []


# -- 一条豁免只豁免它写在谁头上的那一个（审计 2026-09-22 第三层）-----------------

SAME_NAME_ACROSS_JOBS = """
jobs:
  advisory_job:
    steps:
      - name: Lint
        # gate-exempt: advisory job, flakiness tolerated
        continue-on-error: true
        run: ruff check .
  required_job:
    steps:
      - name: Lint
        continue-on-error: true
        run: ruff check .
"""


def test_an_exemption_does_not_cross_into_another_job_with_the_same_step_name() -> None:
    """同一个绕过的第三层。

    前两层：workflow 级开关（任一豁免静默所有 job 级 defang）、`current` 跨声明残留
    （无名 step 上的注释豁免了外层 job）。这一层是**文件级扁平集合**：只按名字记，
    于是 advisory job 里合法豁免的 `Lint`，让 required job 里同名、**毫无豁免声明**的
    `continue-on-error` 被静默放过。

    `Lint` / `Test` / `Build` 跨 job 重名在真实 workflow 里极其常见，不需要恶意构造。
    审计实测发现（2026-09-22），此前没有任何测试覆盖 —— 已有的那条只测了不同 job id
    下**不同名**的 step，恰好绕开了会撞车的场景。
    """
    parsed = _wf(SAME_NAME_ACROSS_JOBS)
    assert ci_spec.defanged_steps(parsed, "advisory_job", SAME_NAME_ACROSS_JOBS) == []
    assert ci_spec.defanged_steps(parsed, "required_job", SAME_NAME_ACROSS_JOBS) == [
        "Lint"
    ], "required job 的 Lint 没有任何豁免声明，必须报出来"


BLOCK_SCALAR_LOOKALIKE = """
jobs:
  gate:
    steps:
      - name: Print an example
        run: |
          cat <<'YAML'
          - name: Run something risky
            # gate-exempt: 这只是 heredoc 里的示例文本
          YAML
      - name: Run something risky
        continue-on-error: true
        run: ./flaky.sh
"""


def test_text_inside_a_block_scalar_is_not_a_declaration() -> None:
    """`run: |` 的正文是字符串，不是声明。把它当声明会凭空造出一条谁都没写过的豁免，
    而写它的人根本不知道自己豁免了什么。"""
    found = ci_spec.defanged_steps(
        _wf(BLOCK_SCALAR_LOOKALIKE), "gate", BLOCK_SCALAR_LOOKALIKE
    )
    assert found == ["Run something risky"], found


def test_production_lock_holding_workflows_declare_bounded_timeouts() -> None:
    """Every job in deploy.yml and apply-observability.yml sets timeout-minutes <= 60."""
    expected_jobs = {
        ".github/workflows/deploy.yml": {"deploy", "bootstrap"},
        ".github/workflows/apply-observability.yml": {"apply"},
    }
    for rel, required in expected_jobs.items():
        doc = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
        jobs = doc["jobs"]
        assert required <= set(jobs), f"{rel} missing expected jobs {required}"
        for job_id, job in jobs.items():
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and 1 <= timeout <= 60, (
                f"{rel}:{job_id} timeout-minutes={timeout!r} must be in [1, 60]"
            )


@pytest.mark.parametrize(
    ("event", "has_non_doc"), [("push", "true"), ("pull_request", "false")]
)
def test_a_main_push_evaluates_every_commit_and_a_pull_request_skips_docs_only(
    tmp_path: Path, event: str, has_non_doc: str
) -> None:
    """#2519 (R2): a push to main writes the CI stage record of its commit, and any main
    commit can become a release tag. A docs-only skip there leaves a record in which no job
    ran, which the production guard refuses. Pull requests keep the docs-only skip."""
    workflow = yaml.safe_load(INFRA_CI_PATH.read_text(encoding="utf-8"))
    step = next(
        s for s in workflow["jobs"]["detect-changes"]["steps"] if s.get("id") == "check"
    )
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "docs" / "a.md").write_text("b\n", encoding="utf-8")
    git("commit", "-qam", "docs only")
    head = git("rev-parse", "HEAD")
    rendered = (
        step["run"]
        .replace("${{ github.event_name }}", event)
        .replace("${{ github.event.pull_request.base.sha }}", base)
        .replace("${{ github.event.pull_request.head.sha }}", head)
        .replace("${{ github.event.before }}", base)
        .replace("${{ github.sha }}", head)
    )
    assert "${{" not in rendered
    output = tmp_path / "github_output"
    subprocess.run(
        ["bash", "-c", rendered],
        cwd=repo,
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(output)},
        check=True,
        capture_output=True,
        text=True,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text().splitlines() if "=" in line
    )
    assert outputs["has_non_doc"] == has_non_doc
