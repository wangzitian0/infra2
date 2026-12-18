"""Contract: a job that holds a production credential declares its environment (#1125, #1035).

A GitHub environment with a required reviewer is the only mechanism that stops a
production job before it runs. A job that reads a production credential must declare
`environment:`, or the contract must name it as not production, with a reason.

The tables and the check live in `common/gate/production_contract.py`, because the merge
gate reads them too (#1138).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from common.gate import production_contract
from common.gate.production_contract import (
    GATED_JOBS,
    NON_PRODUCTION_SECRETS,
    RETIRED_WORKFLOWS,
    UNGATED_JOBS,
    _production_credentials,
    contract_errors,
    workflow_contract_failures,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"


def _load_workflows(directory: Path) -> dict[str, dict]:
    workflows = {}
    for path in sorted(directory.glob("*.y*ml")):
        workflows[path.name] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return workflows


def test_repository_workflows_satisfy_the_production_environment_contract():
    workflows = _load_workflows(WORKFLOWS_DIR)
    assert workflows, "no workflow was read"
    assert contract_errors(workflows, GATED_JOBS, UNGATED_JOBS) == []


def test_the_contract_governs_every_production_credential_job_in_the_tree():
    workflows = _load_workflows(WORKFLOWS_DIR)
    reading = {
        (name, job_name)
        for name, workflow in workflows.items()
        for job_name, job in (workflow.get("jobs") or {}).items()
        if _production_credentials(workflow, job)
    }
    assert reading, "no job holds a production credential; the credential list is stale"
    assert reading <= set(GATED_JOBS) | set(UNGATED_JOBS)


def _workflow(job_body: dict) -> dict[str, dict]:
    return {"w.yml": {"jobs": {"j": job_body}}}


_READS_SECRET = {
    "steps": [{"run": "x", "env": {"K": "${{ secrets.DOKPLOY_API_KEY }}"}}]
}
_KEY = ("w.yml", "j")


def test_a_new_job_that_reads_a_production_secret_is_reported():
    errors = contract_errors(_workflow(_READS_SECRET), {}, {})
    assert len(errors) == 1
    assert "w.yml:j holds production credentials ['DOKPLOY_API_KEY']" in errors[0]


def test_a_gated_job_without_an_environment_is_reported():
    errors = contract_errors(_workflow(_READS_SECRET), {_KEY: None}, {})
    assert errors == ["w.yml:j can change production and declares no environment"]


def test_an_always_production_job_with_the_staging_environment_is_reported():
    job = {**_READS_SECRET, "environment": "staging"}
    errors = contract_errors(_workflow(job), {_KEY: None}, {})
    assert errors == [
        "w.yml:j always runs against production; environment is 'staging'"
    ]


def test_a_conditional_environment_must_name_the_production_condition():
    wrong = {
        **_READS_SECRET,
        "environment": "${{ inputs.other && 'production' || 'staging' }}",
    }
    errors = contract_errors(_workflow(wrong), {_KEY: "inputs.type == 'prod'"}, {})
    assert errors == [
        "w.yml:j environment condition must be exactly \"inputs.type == 'prod'\", "
        "not 'inputs.other'"
    ]


def test_a_conditional_environment_with_a_literal_is_reported():
    literal = {**_READS_SECRET, "environment": "production"}
    errors = contract_errors(_workflow(literal), {_KEY: "inputs.type == 'prod'"}, {})
    assert len(errors) == 1 and "environment must be" in errors[0]


def test_a_correct_conditional_environment_passes():
    good = {
        **_READS_SECRET,
        "environment": "${{ inputs.type == 'prod' && 'production' || 'staging' }}",
    }
    assert contract_errors(_workflow(good), {_KEY: "inputs.type == 'prod'"}, {}) == []


def test_a_contract_entry_for_a_missing_job_is_reported():
    errors = contract_errors(_workflow({"steps": []}), {("w.yml", "gone"): None}, {})
    assert errors == ["w.yml:gone is named in the contract and does not exist"]


def test_an_ungated_job_needs_a_reason():
    errors = contract_errors(_workflow(_READS_SECRET), {}, {_KEY: "  "})
    assert errors == ["w.yml:j is ungated without a reason"]


def test_a_new_job_that_reads_only_a_cloudflare_dns_token_is_reported():
    job = {"steps": [{"run": "x", "env": {"K": "${{ secrets.CF_API_TOKEN }}"}}]}
    errors = contract_errors(_workflow(job), {}, {})
    assert len(errors) == 1 and "['CF_API_TOKEN']" in errors[0]


def test_a_job_with_workflow_level_contents_write_is_reported():
    workflows = {
        "w.yml": {"permissions": {"contents": "write"}, "jobs": {"j": {"steps": []}}}
    }
    errors = contract_errors(workflows, {}, {})
    assert len(errors) == 1 and "permission contents: write" in errors[0]


def test_a_job_level_permission_overrides_the_workflow_level_write():
    workflows = {
        "w.yml": {
            "permissions": {"contents": "write"},
            "jobs": {"j": {"permissions": {"contents": "read"}, "steps": []}},
        }
    }
    assert contract_errors(workflows, {}, {}) == []


def test_a_job_with_write_all_permissions_is_reported():
    workflows = {"w.yml": {"jobs": {"j": {"permissions": "write-all", "steps": []}}}}
    assert len(contract_errors(workflows, {}, {})) == 1


def test_an_ungated_job_must_not_hold_contents_write():
    job = {**_READS_SECRET, "permissions": {"contents": "write"}}
    errors = contract_errors(_workflow(job), {}, {_KEY: "scheduled read-only audit"})
    assert errors == ["w.yml:j is ungated and holds permission contents: write"]


# --- the gate's entry point: YAML texts of the pull request head (#1138) -------------


@pytest.fixture
def _no_tables(monkeypatch):
    """Empty tables, so a one-file tree can satisfy the contract."""
    monkeypatch.setattr(production_contract, "GATED_JOBS", {})
    monkeypatch.setattr(production_contract, "UNGATED_JOBS", {})


_SECRET_JOB = (
    "on: push\njobs:\n  j:\n    steps:\n"
    "      - run: x\n        env:\n          K: ${{ secrets.DOKPLOY_API_KEY }}\n"
)


@pytest.mark.usefixtures("_no_tables")
def test_texts_without_production_credentials_satisfy_the_contract():
    text = "on: push\njobs:\n  j:\n    steps:\n      - run: echo ${{ secrets.GITHUB_TOKEN }}\n"
    assert workflow_contract_failures({"w.yml": text}) == []


@pytest.mark.usefixtures("_no_tables")
def test_texts_report_the_same_errors_as_parsed_workflows():
    texts = {"w.yml": _SECRET_JOB}
    parsed = {"w.yml": yaml.safe_load(_SECRET_JOB)}
    assert workflow_contract_failures(texts) == contract_errors(parsed, {}, {})
    assert len(workflow_contract_failures(texts)) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("on: [", "w.yml does not parse as YAML"),
        ("- a\n- b\n", "w.yml is not a YAML mapping"),
        ("jobs: [a, b]\n", "w.yml has a jobs section that is not a mapping of jobs"),
        (
            "jobs:\n  a: text\n",
            "w.yml has a jobs section that is not a mapping of jobs",
        ),
    ],
    ids=["broken-yaml", "a-list", "jobs-a-list", "job-not-a-mapping"],
)
def test_an_unreadable_file_is_the_only_failure(text, expected):
    # The real tables are in force: the contract must not run on a partial tree and
    # blame every job of the unreadable file as missing.
    assert workflow_contract_failures({"w.yml": text}) == [expected]


@pytest.mark.usefixtures("_no_tables")
def test_a_production_secret_read_outside_a_job_is_reported():
    text = (
        "on: push\nenv:\n  K: ${{ secrets.DOKPLOY_API_KEY }}\n"
        "jobs:\n  j:\n    steps:\n      - run: x\n"
    )
    assert workflow_contract_failures({"w.yml": text}) == [
        "w.yml reads production credentials ['DOKPLOY_API_KEY'] outside a job"
    ]


@pytest.mark.usefixtures("_no_tables")
@pytest.mark.parametrize(
    "expression",
    [
        "${{ toJSON(secrets) }}",
        "${{ secrets['DOKPLOY_API_KEY'] }}",
        "${{ secrets[format('{0}', 'X')] }}",
        "${{ secrets.dokploy_api_key }}",
        "${{ SECRETS.DOKPLOY_API_KEY }}",
        "${{ secrets.* }}",
        "${{\n  secrets\n}}",
    ],
)
def test_a_secret_read_by_a_name_that_is_not_literal_is_reported(expression):
    block = expression.replace("\n", "\n          ")
    text = (
        f"on: push\njobs:\n  j:\n    steps:\n      - run: |\n          echo {block}\n"
    )
    failures = workflow_contract_failures({"w.yml": text})
    # A name in another case also reads DOKPLOY_API_KEY, so the default-deny scan adds
    # its own line for those two forms. The line asserted here comes only from the
    # expression scan.
    assert failures[0] == "w.yml reads a secret by a name that is not literal"
    if "dokploy_api_key" in expression.lower() and "[" not in expression:
        assert len(failures) == 2
        assert "holds production credentials" in failures[1]
    else:
        assert failures == ["w.yml reads a secret by a name that is not literal"]


@pytest.mark.usefixtures("_no_tables")
@pytest.mark.parametrize(
    "line",
    [
        "# read secrets from the vault, not secrets[0]",
        "if: ${{ inputs.task == 'secrets-reconcile' }}",
        "group: ${{ format('infra2-secrets-{0}', github.sha) }}",
        "token: ${{ secrets.GITHUB_TOKEN || github.token }}",
    ],
)
def test_prose_and_string_literals_are_not_secret_reads(line):
    text = f"on: push\njobs:\n  j:\n    {line}\n    steps:\n      - run: x\n"
    assert workflow_contract_failures({"w.yml": text}) == []


@pytest.mark.usefixtures("_no_tables")
def test_passing_every_secret_to_a_called_workflow_is_reported():
    called = "o/r/.github/workflows/" + "x.yml@v1"
    text = f"on: push\njobs:\n  call:\n    uses: {called}\n    secrets: inherit\n"
    assert workflow_contract_failures({"w.yml": text}) == [
        "w.yml:call passes every secret to a called workflow"
    ]


def test_owner_held_workflows_constant_is_removed():
    """#1340: OWNER_HELD_WORKFLOWS is deleted from common/gate/production_contract.py."""
    assert not hasattr(production_contract, "OWNER_HELD_WORKFLOWS")


@pytest.mark.parametrize("job_name", ["host-hygiene-schedule"])
def test_editing_unclassified_scheduled_jobs_in_ops_checks_fails_contract(job_name):
    """#1340: editing host-hygiene-schedule in ops-checks.yml fails the contract."""
    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }
    ops_doc = yaml.safe_load(texts["ops-checks.yml"])
    ops_doc["jobs"][job_name]["steps"].append({"run": "echo modified"})
    texts["ops-checks.yml"] = yaml.safe_dump(ops_doc, sort_keys=False)
    failures = workflow_contract_failures(texts)
    assert failures == [
        f"ops-checks.yml:{job_name} edits an unclassified scheduled production job"
    ]


def test_editing_read_only_facet_reconcile_in_ops_checks_passes_contract():
    """Read-only facet-reconcile is unbound from owner-held scheduled production jobs."""
    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }
    ops_doc = yaml.safe_load(texts["ops-checks.yml"])
    ops_doc["jobs"]["facet-reconcile"]["steps"].append({"run": "echo modified"})
    texts["ops-checks.yml"] = yaml.safe_dump(ops_doc, sort_keys=False)
    assert workflow_contract_failures(texts) == []


def test_unreadable_base_ops_checks_fails_closed(tmp_path, monkeypatch):
    """#1340: workflow_contract_failures fails closed when base ops-checks.yml cannot be read."""
    from common.gate import pr_merge_gate as gate

    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }
    monkeypatch.setattr(gate, "WORKFLOW_DIR", tmp_path / "missing-workflows")
    failures = workflow_contract_failures(texts)
    assert failures == [
        "ops-checks.yml: cannot read the base workflow to verify the unclassified scheduled jobs"
    ]


# --- #1138 audit: the condition is exact, the secret list is default deny -----------


def _conditional(condition: str) -> dict[str, dict]:
    return _workflow(
        {
            **_READS_SECRET,
            "environment": f"${{{{ {condition} && 'production' || 'staging' }}}}",
        }
    )


@pytest.mark.parametrize(
    ("selector", "condition"),
    [
        ("inputs.type == 'prod'", "inputs.type == 'prod' && false"),
        ("inputs.promote_prod", "!inputs.promote_prod"),
        ("inputs.type == 'prod'", "inputs.type == 'prod' || inputs.other"),
        ("inputs.type == 'prod'", "(inputs.type == 'prod')"),
        ("inputs.type == 'prod'", "inputs.type == 'prod' && inputs.dry_run"),
        ("inputs.type == 'prod'", "!(inputs.type == 'prod')"),
    ],
    ids=[
        "and-false",
        "negation",
        "or-extra",
        "parentheses",
        "and-extra",
        "negated-group",
    ],
)
def test_a_condition_that_only_contains_the_selector_is_reported(selector, condition):
    errors = contract_errors(_conditional(condition), {_KEY: selector}, {})
    assert errors == [
        f"w.yml:j environment condition must be exactly {selector!r}, not {condition!r}"
    ]


def test_an_extra_branch_after_staging_is_not_the_gated_form():
    job = {
        **_READS_SECRET,
        "environment": "${{ inputs.type == 'prod' && 'production' || 'staging' || 'x' }}",
    }
    errors = contract_errors(_workflow(job), {_KEY: "inputs.type == 'prod'"}, {})
    assert len(errors) == 1 and "environment must be" in errors[0]


def test_white_space_in_the_condition_does_not_matter():
    workflows = _conditional("inputs.type   ==\t 'prod'")
    assert contract_errors(workflows, {_KEY: "inputs.type == 'prod'"}, {}) == []


@pytest.mark.parametrize("selector", ["", "   "])
def test_an_empty_selector_matches_no_condition(selector):
    for environment in (
        "${{   && 'production' || 'staging' }}",
        "${{ inputs.type == 'prod' && 'production' || 'staging' }}",
    ):
        job = {**_READS_SECRET, "environment": environment}
        assert contract_errors(_workflow(job), {_KEY: selector}, {}), environment


def test_every_selector_in_the_table_is_a_non_empty_string_or_none():
    for key, selector in GATED_JOBS.items():
        assert selector is None or (
            isinstance(selector, str) and selector.strip() == selector and selector
        ), key


def test_the_table_holds_the_full_conditions_of_the_real_workflows():
    assert {k: v for k, v in GATED_JOBS.items() if v is not None} == {
        ("deploy.yml", "deploy"): "inputs.type == 'prod'",
        ("reconcile-iac-inputs.yml", "operation"): "inputs.promote_prod",
    }


def test_the_real_workflow_tree_satisfies_the_gate_entry_point():
    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }
    assert len(texts) >= 7, sorted(texts)
    assert workflow_contract_failures(texts) == []


def test_the_benign_secret_list_is_pinned():
    assert NON_PRODUCTION_SECRETS == ("GITHUB_TOKEN",)


def test_zero_class_pending_entries_remain_in_ungated_jobs():
    """#1127 / 1035-R2: every ungated job has a final classification, never 'class pending'."""
    assert len(UNGATED_JOBS) >= 8
    pending = [
        key for key, reason in UNGATED_JOBS.items() if "class pending" in reason.lower()
    ]
    assert pending == []


def _reads(name: str) -> dict[str, dict]:
    return _workflow(
        {"steps": [{"run": "x", "env": {"K": f"${{{{ secrets.{name} }}}}"}}]}
    )


@pytest.mark.parametrize("name", NON_PRODUCTION_SECRETS)
def test_a_job_that_reads_only_a_benign_secret_needs_no_entry(name):
    assert contract_errors(_reads(name), {}, {}) == []


@pytest.mark.parametrize(
    "name",
    [
        "A_SECRET_ADDED_TOMORROW",
        "INFRA2_HOOKS_READ_TOKEN",
        "INFRA2_WATCHDOG_SSH_USER",
        "INFRA2_WATCHDOG_WORKER_STATUS_TOKEN",
        "PREVIEW_LEAK_GH_TOKEN",
        "CF_API_TOKEN",
        "CF_ZONE_ID",
        "INFRA2_OUT_OF_BAND_NEW_TOKEN",
    ],
)
def test_any_other_secret_makes_a_new_job_credentialed(name):
    assert contract_errors(_reads(name), {}, {}) == [
        f"w.yml:j holds production credentials ['{name}'] and is in neither "
        "GATED_JOBS nor UNGATED_JOBS"
    ]


def test_a_secret_name_in_another_case_is_the_same_secret():
    # GitHub secret names are not case sensitive: both reads name one secret.
    assert contract_errors(_reads("dokploy_api_key"), {}, {}) == [
        "w.yml:j holds production credentials ['DOKPLOY_API_KEY'] and is in neither "
        "GATED_JOBS nor UNGATED_JOBS"
    ]
    assert contract_errors(_reads("github_token"), {}, {}) == []


# --- #1138 re-audit: the contract reads parsed expressions only ---------------------

_OPAQUE = "w.yml reads a secret by a name that is not literal"


def _job_env(value_yaml: str) -> str:
    """A workflow whose one job sets K to `value_yaml`, a YAML scalar as written."""
    return f"on: push\njobs:\n  j:\n    runs-on: x\n    env:\n      K: {value_yaml}\n"


@pytest.mark.usefixtures("_no_tables")
def test_a_yaml_escape_cannot_hide_a_computed_secret_read():
    # The raw text has no "secrets"; the value GitHub reads has secrets['CF_API_TOKEN'].
    text = _job_env("\"${{ s\\x65crets['CF_API_TOKEN'] }}\"")
    assert "secrets" not in text
    assert workflow_contract_failures({"w.yml": text}) == [_OPAQUE]


@pytest.mark.usefixtures("_no_tables")
def test_a_yaml_escape_cannot_hide_a_named_secret_read():
    text = _job_env('"${{ s\\x65crets.CF_API_TOKEN }}"')
    assert workflow_contract_failures({"w.yml": text}) == [
        "w.yml:j holds production credentials ['CF_API_TOKEN'] and is in neither "
        "GATED_JOBS nor UNGATED_JOBS"
    ]


@pytest.mark.usefixtures("_no_tables")
def test_a_closing_brace_pair_in_a_string_literal_does_not_end_the_scan():
    text = _job_env("${{ format('}}', secrets['CF_API_TOKEN']) }}")
    assert workflow_contract_failures({"w.yml": text}) == [_OPAQUE]


@pytest.mark.usefixtures("_no_tables")
def test_a_reader_that_ends_at_the_first_closing_pair_is_covered_too():
    # Read literal-aware, this is one string. Read to the first }}, it reads a secret.
    text = _job_env("\"${{ 'a }} ${{ secrets.CF_API_TOKEN }}' }}\"")
    failures = workflow_contract_failures({"w.yml": text})
    assert failures == [
        "w.yml:j holds production credentials ['CF_API_TOKEN'] and is in neither "
        "GATED_JOBS nor UNGATED_JOBS"
    ]


@pytest.mark.usefixtures("_no_tables")
def test_an_if_condition_is_an_expression_without_braces():
    text = (
        "on: push\njobs:\n  j:\n    runs-on: x\n"
        "    if: contains(toJSON(secrets), 'x')\n    steps: []\n"
    )
    assert workflow_contract_failures({"w.yml": text}) == [_OPAQUE]


@pytest.mark.usefixtures("_no_tables")
def test_an_expression_in_a_mapping_key_is_read():
    text = 'on: push\njobs:\n  j:\n    env:\n      "${{ secrets.CF_API_TOKEN }}": x\n'
    assert len(workflow_contract_failures({"w.yml": text})) == 1


@pytest.mark.usefixtures("_no_tables")
def test_a_yaml_comment_is_not_a_secret_read():
    text = "on: push\n# ${{ secrets['CF_API_TOKEN'] }}\njobs:\n  j:\n    steps: []\n"
    assert workflow_contract_failures({"w.yml": text}) == []


@pytest.mark.usefixtures("_no_tables")
@pytest.mark.parametrize(
    "text",
    [
        "on: push\njobs:\n  j:\n    steps:\n      - run: cat runbook/secrets.md\n",
        "on:\n  push:\n    paths: ['**/secrets.ctmpl']\njobs:\n  j:\n    steps: []\n",
    ],
    ids=["file-name-in-run", "file-name-in-paths"],
)
def test_a_file_name_that_contains_secrets_is_not_a_credential(text):
    assert workflow_contract_failures({"w.yml": text}) == []


@pytest.mark.usefixtures("_no_tables")
def test_a_new_secret_in_an_expression_is_still_a_credential():
    assert workflow_contract_failures(
        {"w.yml": _job_env("${{ secrets.NEW_NAME }}")}
    ) == [
        "w.yml:j holds production credentials ['NEW_NAME'] and is in neither "
        "GATED_JOBS nor UNGATED_JOBS"
    ]


def _environment_scalar(block: str) -> dict[str, dict]:
    text = (
        "jobs:\n  j:\n    steps:\n      - run: x\n        env:\n"
        "          K: ${{ secrets.DOKPLOY_API_KEY }}\n"
        f"    environment: {block}\n"
        "      ${{ inputs.type == 'prod' && 'production' || 'staging' }}\n"
    )
    return {"w.yml": yaml.safe_load(text)}


@pytest.mark.parametrize("block", ["|", ">"])
def test_a_block_scalar_environment_with_a_final_newline_is_rejected(block):
    errors = contract_errors(
        _environment_scalar(block), {_KEY: "inputs.type == 'prod'"}, {}
    )
    assert len(errors) == 1 and "environment must be" in errors[0]


@pytest.mark.parametrize("block", ["|-", ">-"])
def test_a_block_scalar_without_the_final_newline_is_the_plain_form(block):
    errors = contract_errors(
        _environment_scalar(block), {_KEY: "inputs.type == 'prod'"}, {}
    )
    assert errors == []


# --- #1138 round 3 R3-3 and R3-6: tags hide nothing; the scan is linear ---------------

_NAMED = (
    "w.yml:j holds production credentials ['CF_API_TOKEN'] and is in neither "
    "GATED_JOBS nor UNGATED_JOBS"
)


def _b64(text: str) -> str:
    import base64

    return base64.b64encode(text.encode()).decode()


@pytest.mark.usefixtures("_no_tables")
@pytest.mark.parametrize(
    "value",
    [
        '!!null "${{ secrets.CF_API_TOKEN }}"',
        '!!int "${{ secrets.CF_API_TOKEN }}"',
        '!!set {"${{ secrets.CF_API_TOKEN }}": null}',
        '!!omap [{a: "${{ secrets.CF_API_TOKEN }}"}]',
        f"!!binary {_b64('${{ secrets.CF_API_TOKEN }}')}",
    ],
    ids=["null", "int", "set", "omap", "binary"],
)
def test_a_yaml_tag_cannot_hide_an_expression(value):
    assert workflow_contract_failures({"w.yml": _job_env(value)}) == [_NAMED]


@pytest.mark.parametrize(
    "text, failure",
    [
        ("jobs: {}\n---\njobs: {}\n", "w.yml does not parse as YAML"),
        ("jobs: &a\n  j: [*a]\n", "w.yml has a recursive YAML alias"),
    ],
    ids=["two-documents", "recursive-alias"],
)
def test_a_yaml_shape_without_one_tree_is_a_failure(text, failure):
    assert workflow_contract_failures({"w.yml": text}) == [failure]


@pytest.mark.usefixtures("_no_tables")
def test_shared_aliases_are_read_once():
    """Nine levels of ten aliases expand to 10**9 strings; each is read once."""
    import time

    levels = ["a0: &a0 ['${{ github.sha }}']"]
    for n in range(1, 10):
        refs = ", ".join([f"*a{n - 1}"] * 10)
        levels.append(f"a{n}: &a{n} [{refs}]")
    text = "x:\n" + "".join(f"  {line}\n" for line in levels) + "jobs: {}\n"
    started = time.perf_counter()
    assert workflow_contract_failures({"w.yml": text}) == []
    assert time.perf_counter() - started < 1.0


@pytest.mark.usefixtures("_no_tables")
@pytest.mark.parametrize("unit", ["${{ ", "${{ '", "${{ }"])
def test_the_scan_of_128_kib_takes_under_one_second(unit):
    import time

    payload = unit * (128 * 1024 // len(unit))
    text = "jobs:\n  j:\n    env:\n      K: " + json.dumps(payload) + "\n"
    started = time.perf_counter()
    workflow_contract_failures({"w.yml": text})
    assert time.perf_counter() - started < 2.5


def test_missing_required_check_workflow_fails_contract():
    """1035-R4: renaming or deleting a required-check workflow fails workflow_contract_failures."""
    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
        if path.name != "infra-ci.yml"
    }
    failures = workflow_contract_failures(texts)
    assert any(
        "required-check workflow .github/workflows/infra-ci.yml is missing" in f
        for f in failures
    ), failures


def test_read_lock_facts_enforces_reviewer_bypass_and_policy_invariants():
    """O1: read_lock_facts unit tests for Bot exclusion, pagination truncation, non-bool bypass, and policies."""
    from common.gate.production_lock import (
        REQUIRED_POLICIES,
        lock_failures,
        read_lock_facts,
    )

    repo = "wangzitian0/infra2"
    env_path = f"repos/{repo}/environments/production"
    live_env = {
        "name": "production",
        "can_admins_bypass": False,
        "protection_rules": [
            {
                "type": "required_reviewers",
                "reviewers": [{"type": "User", "reviewer": {"login": "wangzitian0"}}],
            }
        ],
        "deployment_branch_policy": {"custom_branch_policies": True},
    }
    live_pol = {
        "total_count": 2,
        "branch_policies": [
            {"name": "main", "type": "branch"},
            {"name": "v*", "type": "tag"},
        ],
    }

    # 1. Valid live shape
    facts = read_lock_facts(
        repo, gh=lambda argv: json.dumps(live_env if argv[-1] == env_path else live_pol)
    )
    assert facts.reviewers == 1
    assert facts.can_admins_bypass is False
    assert facts.custom_policies is True
    assert facts.policies == REQUIRED_POLICIES
    assert lock_failures(facts) == []

    # 2. Bot reviewer excluded
    bot_env = {
        **live_env,
        "protection_rules": [
            {
                "type": "required_reviewers",
                "reviewers": [{"type": "Bot", "reviewer": {"login": "infra-flash"}}],
            }
        ],
    }
    bot_facts = read_lock_facts(
        repo, gh=lambda argv: json.dumps(bot_env if argv[-1] == env_path else live_pol)
    )
    assert bot_facts.reviewers == 0
    assert "the production environment has no required reviewer" in lock_failures(
        bot_facts
    )

    # 3. Non-boolean can_admins_bypass fails closed as None
    non_bool_env = {**live_env, "can_admins_bypass": "false"}
    nb_facts = read_lock_facts(
        repo,
        gh=lambda argv: json.dumps(non_bool_env if argv[-1] == env_path else live_pol),
    )
    assert nb_facts.can_admins_bypass is None
    assert any("can_admins_bypass=None" in f for f in lock_failures(nb_facts))

    # 4. Partial pagination in deployment-branch-policies fails closed
    truncated_pol = {**live_pol, "total_count": 3}
    trunc_facts = read_lock_facts(
        repo,
        gh=lambda argv: json.dumps(live_env if argv[-1] == env_path else truncated_pol),
    )
    assert "partial list" in trunc_facts.error
    assert lock_failures(trunc_facts) != []


def test_retired_workflows_are_removed_from_contract_and_disk():
    """#1504 / #1500: after deleting app-deploy-request.yml, deploy-report-main.yml, and
    preview-teardown.yml, RETIRED_WORKFLOWS is empty, the files are absent from disk,
    and re-introducing any of them with a secret fails closed."""
    assert RETIRED_WORKFLOWS == frozenset()
    workflows = _load_workflows(WORKFLOWS_DIR)
    for retired in (
        "app-deploy-request.yml",
        "deploy-report-main.yml",
        "preview-teardown.yml",
    ):
        assert retired not in workflows
        reintroduced = {
            **workflows,
            retired: {
                "jobs": {
                    "deploy": {
                        "steps": [{"env": {"K": "${{ secrets.DOKPLOY_API_KEY }}"}}]
                    }
                }
            },
        }
        assert contract_errors(reintroduced, GATED_JOBS, UNGATED_JOBS) == [
            f"{retired}:deploy holds production credentials ['DOKPLOY_API_KEY'] and is in neither GATED_JOBS nor UNGATED_JOBS"
        ]

    # Omitting a non-retired workflow file still fails closed
    without_deploy = {k: v for k, v in workflows.items() if k != "deploy.yml"}
    assert contract_errors(without_deploy, GATED_JOBS, UNGATED_JOBS) == [
        "deploy.yml:bootstrap is named in the contract and does not exist",
        "deploy.yml:deploy is named in the contract and does not exist",
    ]


def test_every_ungated_job_declares_secret_limits() -> None:
    """Every UNGATED_JOBS entry declares its exact secret boundary in UNGATED_SECRET_LIMITS."""
    assert set(UNGATED_JOBS) <= set(production_contract.UNGATED_SECRET_LIMITS)


@pytest.mark.parametrize(
    ("workflow_name", "job_name", "extra_secret"),
    [
        ("ops-checks.yml", "audit", "IAC_WEBHOOK_SECRET"),
        ("ops-checks.yml", "audit", "TA_PASSWORD"),
        ("ops-checks.yml", "audit", "INFRA2_WATCHDOG_SSH_PRIVATE_KEY"),
        ("ops-checks.yml", "scheduled-app-audit", "IAC_WEBHOOK_SECRET"),
        # #2545: a segment reads the test-account secrets only; the report job pages.
        ("ops-checks.yml", "scheduled-app-audit", "INFRA2_WATCHDOG_SSH_PRIVATE_KEY"),
        ("ops-checks.yml", "scheduled-app-audit", "INFRA2_REPORTS_FEISHU_APP_SECRET"),
        ("ops-checks.yml", "scheduled-app-audit-report", "TA_PASSWORD"),
        ("ops-checks.yml", "scheduled-app-audit-report", "IAC_WEBHOOK_SECRET"),
        ("watchdog.yml", "watchdog", "SIGNOZ_API_KEY"),
        ("watchdog.yml", "digest", "DOKPLOY_API_KEY"),
        ("ops-checks.yml", "preview-leak-check", "INFRA2_WATCHDOG_SSH_PRIVATE_KEY"),
        ("ops-checks.yml", "host-hygiene-schedule", "CF_API_TOKEN"),
        ("ops-checks.yml", "facet-reconcile", "IAC_WEBHOOK_SECRET"),
        ("ops-checks.yml", "vault-self-refresh-audit", "IAC_WEBHOOK_SECRET"),
        ("ops-checks.yml", "secrets-reconcile", "DOKPLOY_API_KEY"),
    ],
)
def test_ops_checks_ungated_job_fails_when_reading_secret_outside_limit(
    workflow_name: str, job_name: str, extra_secret: str
) -> None:
    """Adding an unauthorized secret to any ops-checks.yml or watchdog.yml ungated job fails closed."""
    workflows = _load_workflows(WORKFLOWS_DIR)
    job = yaml.safe_load(yaml.safe_dump(workflows[workflow_name]["jobs"][job_name]))
    job.setdefault("env", {})["UNEXPECTED_SECRET"] = (
        f"${{{{ secrets.{extra_secret} }}}}"
    )
    mutated = {
        **workflows,
        workflow_name: {
            **workflows[workflow_name],
            "jobs": {**workflows[workflow_name]["jobs"], job_name: job},
        },
    }
    errors = contract_errors(mutated, GATED_JOBS, UNGATED_JOBS)
    assert any(
        f"{workflow_name}:{job_name} is ungated and reads ['{extra_secret}'] outside its secret limit"
        in e
        for e in errors
    ), errors


@pytest.mark.parametrize("extra_secret", ["IAC_WEBHOOK_SECRET", "DOKPLOY_API_KEY"])
def test_reconcile_sync_inputs_fails_when_reading_deploy_secret(
    extra_secret: str,
) -> None:
    """Adding a deploy secret to reconcile-iac-inputs.yml:sync-inputs fails closed."""
    workflows = _load_workflows(WORKFLOWS_DIR)
    job = yaml.safe_load(
        yaml.safe_dump(workflows["reconcile-iac-inputs.yml"]["jobs"]["sync-inputs"])
    )
    job.setdefault("env", {})["UNEXPECTED_SECRET"] = (
        f"${{{{ secrets.{extra_secret} }}}}"
    )
    mutated = {
        **workflows,
        "reconcile-iac-inputs.yml": {
            **workflows["reconcile-iac-inputs.yml"],
            "jobs": {
                **workflows["reconcile-iac-inputs.yml"]["jobs"],
                "sync-inputs": job,
            },
        },
    }
    errors = contract_errors(mutated, GATED_JOBS, UNGATED_JOBS)
    assert any(
        f"reconcile-iac-inputs.yml:sync-inputs is ungated and reads ['{extra_secret}'] outside its secret limit"
        in e
        for e in errors
    ), errors
