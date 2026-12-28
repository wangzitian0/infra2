"""#1646: the release train has three jobs: `pre`, `operation`, `post`.

The owner is asked to approve once, on `operation`, and only after `pre` passed. `pre` holds no
secret and no environment. `post` runs the gate hooks, makes no deploy call and cannot push the
production marker, so a production promotion needs one approval. An `alert` job reports the
state of the three. The rules below run on the real workflow and on mutated copies of it.
"""

from __future__ import annotations

import copy
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from common.gate import production_contract as contract

ROOT = Path(__file__).resolve().parents[2]
NAME = "reconcile-iac-inputs.yml"
WORKFLOW = ROOT / ".github" / "workflows" / NAME
ENVIRONMENT = "${{ inputs.promote_prod && 'production' || 'staging' }}"
SETUP = "./.github/actions/train-setup"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _text(node: object) -> str:
    return yaml.safe_dump(node)


def _secrets(node: object) -> set[str]:
    return set(re.findall(r"secrets\.([A-Za-z0-9_]+)", _text(node)))


def _writes_contents(workflow: dict, job: dict) -> bool:
    permissions = job.get("permissions", workflow.get("permissions"))
    return permissions == "write-all" or (
        isinstance(permissions, dict) and permissions.get("contents") == "write"
    )


def violations(workflow: dict) -> list[str]:
    """Every way the three-job layout can be broken. Empty means the layout holds."""
    found: list[str] = []
    jobs = workflow["jobs"]
    for name in ("pre", "operation", "post"):
        if name not in jobs:
            return [f"job {name} is missing"]
    pre, operation, post = jobs["pre"], jobs["operation"], jobs["post"]
    if "environment" in pre:
        found.append("pre declares an environment")
    if _secrets(pre):
        found.append(f"pre reads secrets {sorted(_secrets(pre))}")
    if operation.get("needs") != "pre":
        found.append(f"operation needs {operation.get('needs')!r}, not 'pre'")
    if post.get("needs") != "operation":
        found.append(f"post needs {post.get('needs')!r}, not 'operation'")
    if operation.get("environment") != ENVIRONMENT:
        found.append("the environment expression is not on operation")
    for name, job in jobs.items():
        if name != "operation" and "environment" in job:
            found.append(f"{name} declares an environment: a second owner approval")
        if name != "operation" and _writes_contents(workflow, job):
            found.append(f"{name} holds contents: write")
    if workflow.get("permissions") != {"contents": "read"}:
        found.append("the workflow default is not read-only: holds contents: write")
    if not _writes_contents(workflow, operation):
        found.append("operation cannot push the production marker")
    for name in ("pre", "operation", "post", "sync-inputs"):
        if jobs[name].get("permissions") is None:
            found.append(f"{name} sets no permissions of its own")
    allowed = contract.UNGATED_SECRET_LIMITS[(NAME, "post")]
    if _secrets(post) - allowed:
        found.append(f"post reads secrets {sorted(_secrets(post) - allowed)}")
    for name in ("pre", "operation", "post", "alert", "sync-inputs"):
        uses = [s.get("uses") for s in jobs[name]["steps"]]
        if SETUP not in uses:
            found.append(f"{name} does not use the train-setup action")
    return found


def test_the_workflow_has_three_train_jobs_and_one_gated_environment() -> None:
    """AC1 (#1646): jobs `pre`, `operation`, `post`; `pre` has no `environment` key;
    `operation.needs == "pre"`; `post.needs == "operation"`; the `environment` expression
    sits on `operation`."""
    workflow = _load()
    assert violations(workflow) == []
    jobs = workflow["jobs"]
    assert {"pre", "operation", "post"} <= set(jobs)
    assert "environment" not in jobs["pre"]
    assert jobs["operation"]["needs"] == "pre"
    assert jobs["post"]["needs"] == "operation"
    assert jobs["operation"]["environment"] == ENVIRONMENT
    assert [name for name, job in jobs.items() if "environment" in job] == ["operation"]


def _mutate(path: list[str | int], value: object = None) -> dict:
    """The real workflow with one edit: set `path` to `value`, or delete it when None."""
    workflow = copy.deepcopy(_load())
    node = workflow
    for key in path[:-1]:
        node = node[key]
    if value is None:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return workflow


@pytest.mark.parametrize(
    ("mutation", "needle"),
    [
        # `environment` on `pre`: the owner would be asked before the guards ran
        (
            _mutate(["jobs", "pre", "environment"], ENVIRONMENT),
            "pre declares an environment",
        ),
        # a secret read in `pre`
        (
            _mutate(["jobs", "pre", "env", "X"], "${{ secrets.DOKPLOY_API_KEY }}"),
            "pre reads secrets ['DOKPLOY_API_KEY']",
        ),
        # the environment expression moves from `operation` to `post`
        (
            _mutate(["jobs", "post", "environment"], ENVIRONMENT),
            "second owner approval",
        ),
        (_mutate(["jobs", "operation", "environment"]), "not on operation"),
        # the chain
        (_mutate(["jobs", "operation", "needs"], []), "operation needs []"),
        (_mutate(["jobs", "post", "needs"], ["pre", "operation"]), "post needs"),
        # `post` pushes the marker: a production job with its own approval
        (
            _mutate(["jobs", "post", "permissions"], {"contents": "write"}),
            "post holds contents: write",
        ),
        (_mutate(["permissions"], {"contents": "write"}), "not read-only"),
        # `post` reads a deploy secret
        (
            _mutate(["jobs", "post", "env", "X"], "${{ secrets.IAC_WEBHOOK_SECRET }}"),
            "post reads secrets ['IAC_WEBHOOK_SECRET']",
        ),
        # a job that stops using the shared setup
        (
            _mutate(["jobs", "post", "steps", 1, "uses"], "actions/setup-python@v6"),
            "post does not use the train-setup action",
        ),
    ],
    ids=[
        "environment-on-pre",
        "secret-in-pre",
        "environment-on-post",
        "environment-off-operation",
        "operation-needs",
        "post-needs",
        "post-pushes",
        "workflow-pushes",
        "post-deploy-secret",
        "no-shared-setup",
    ],
)
def test_the_layout_rules_fail_under_each_mutation(mutation, needle) -> None:
    assert any(needle in item for item in violations(mutation)), violations(mutation)


# -- when each job runs -----------------------------------------------------------------


def _runs(expression: str, **context: object) -> bool:
    """Would GitHub run a job with this `if:`? Evaluates the forms that the train uses."""
    expr = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    expr = re.sub(r"needs\.([\w-]+)\.result", r'_needs.get("\1", "")', expr)
    expr = re.sub(r"inputs\.(\w+)", r'_inputs.get("\1", "")', expr)
    expr = expr.replace("github.event_name", "_event").replace("!cancelled()", "True")
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = re.sub(r"!(?!=)", " not ", expr)
    return bool(
        eval(  # noqa: S307 - a checked-in workflow condition
            expr,
            {"__builtins__": {}},
            {
                "_needs": context.get("needs", {}),
                "_inputs": context.get("inputs", {}),
                "_event": context.get("event", "push"),
            },
        )
    )


def _if(job: str) -> str:
    return _load()["jobs"][job]["if"]


DEPLOY_RUNS = [
    ("a tag push", "push", {}),
    ("a dispatch of all phases", "workflow_dispatch", {"phase": "all"}),
]


@pytest.mark.parametrize(("label", "event", "inputs"), DEPLOY_RUNS)
def test_a_deploy_run_asks_the_owner_only_after_pre_passed(
    label, event, inputs
) -> None:
    """`operation` is the job with the environment gate. It never starts after a failed,
    cancelled or skipped `pre` in a deploy run, so no approval is asked of a refused run."""
    run = _if("operation")
    ctx = {"event": event, "inputs": inputs}
    assert _runs(_if("pre"), **ctx)
    assert _runs(run, needs={"pre": "success"}, **ctx)
    for result in ("failure", "cancelled", "skipped"):
        assert not _runs(run, needs={"pre": result}, **ctx), (label, result)


def test_a_run_that_is_not_a_deploy_run_skips_pre_and_still_runs_the_target_job() -> (
    None
):
    for event, inputs in (
        ("schedule", {}),
        ("workflow_dispatch", {"sync_app_releases": True}),
    ):
        ctx = {"event": event, "inputs": inputs}
        assert not _runs(_if("pre"), **ctx), (event, inputs)
        assert _runs(_if("sync-inputs"), **ctx), (event, inputs)
        assert not _runs(_if("operation"), needs={"pre": "skipped"}, **ctx)
        assert not _runs(_if("post"), needs={"operation": "skipped"}, **ctx)

    hook_ctx = {"event": "workflow_dispatch", "inputs": {"run_hook_slot": "smoke"}}
    assert not _runs(_if("pre"), **hook_ctx)
    assert not _runs(_if("sync-inputs"), **hook_ctx)
    assert _runs(_if("operation"), needs={"pre": "skipped"}, **hook_ctx)
    assert not _runs(_if("operation"), needs={"pre": "failure"}, **hook_ctx)
    assert not _runs(_if("post"), needs={"operation": "success"}, **hook_ctx), (
        "a hook slot run has no post phase"
    )


def test_post_follows_a_passed_operation_and_can_run_alone_on_a_dispatch() -> None:
    run = _if("post")
    push = {"event": "push", "inputs": {}}
    assert _runs(run, needs={"operation": "success"}, **push)
    # A red Staging operation still runs post for the units that passed (#2520); a
    # cancelled operation, or one that a red `pre` skipped, gets none.
    assert _runs(run, needs={"operation": "failure"}, **push)
    for result in ("cancelled", "skipped"):
        assert not _runs(run, needs={"operation": result}, **push), result
    alone = {"event": "workflow_dispatch", "inputs": {"phase": "post"}}
    assert not _runs(_if("pre"), **alone)
    assert not _runs(_if("operation"), needs={"pre": "skipped"}, **alone)
    assert _runs(run, needs={"operation": "skipped"}, **alone)
    # a skipped operation is not an excuse in any other run
    assert not _runs(
        run,
        needs={"operation": "skipped"},
        event="workflow_dispatch",
        inputs={"phase": "all"},
    )
    assert _runs(
        run,
        needs={"operation": "failure"},
        event="workflow_dispatch",
        inputs={"phase": "all"},
    )


def test_a_production_promotion_runs_no_post_job_after_any_operation_result() -> None:
    """#2520 changes Staging only: a production promotion runs `prod_gate` inside the
    owner-approved `operation`, so its `post` job stays skipped, red operation or green."""
    run = _if("post")
    prod = {"event": "workflow_dispatch", "inputs": {"promote_prod": True}}
    for result in ("success", "failure", "cancelled", "skipped"):
        assert not _runs(run, needs={"operation": result}, **prod), result


def test_post_passes_a_red_operation_to_the_tool() -> None:
    step = next(
        s for s in _load()["jobs"]["post"]["steps"] if s.get("name") == "Post phase"
    )
    assert step["env"]["OPERATION_RESULT"] == "${{ needs.operation.result }}"
    assert (
        '[[ "$OPERATION_RESULT" == "failure" ]] && args+=(--operation-failed)'
        in step["run"]
    )


def test_phase_pre_runs_the_guards_and_nothing_else() -> None:
    only_pre = {"event": "workflow_dispatch", "inputs": {"phase": "pre"}}
    assert _runs(_if("pre"), **only_pre)
    assert not _runs(_if("operation"), needs={"pre": "success"}, **only_pre)
    assert not _runs(_if("post"), needs={"operation": "success"}, **only_pre)


def test_alert_runs_for_a_green_sync_tick_only_to_resolve_the_sync_page() -> None:
    """#2613: a green schedule or sync run starts the alert job so that its one resolve step
    can close the sync page; nothing else of the job acts (its other steps need a failure)."""
    alert_if = _if("alert")
    for event, inputs in (
        ("schedule", {}),
        ("workflow_dispatch", {"sync_app_releases": True}),
    ):
        assert _runs(
            alert_if,
            needs={"operation": "skipped", "sync-inputs": "success"},
            event=event,
            inputs=inputs,
        )
        assert not _runs(
            alert_if,
            needs={"operation": "skipped", "sync-inputs": "skipped"},
            event=event,
            inputs=inputs,
        )
        assert _runs(
            alert_if,
            needs={"operation": "skipped", "sync-inputs": "failure"},
            event=event,
            inputs=inputs,
        )
    assert _runs(
        alert_if,
        needs={"operation": "success", "sync-inputs": "skipped"},
        event="push",
        inputs={},
    )
    assert not _runs(
        alert_if,
        needs={"operation": "failure", "sync-inputs": "skipped"},
        event="workflow_dispatch",
        inputs={"dry_run": True},
    )


def test_the_phase_input_offers_all_pre_and_post() -> None:
    phase = _load()["on"]["workflow_dispatch"]["inputs"]["phase"]
    assert phase["type"] == "choice" and phase["default"] == "all"
    assert phase["options"] == [
        "all",
        "pre",
        "post",
    ]  # no `operation` alone: it skips `pre`


# -- the production contract ------------------------------------------------------------

# The `reconcile` job of the workflow on main before #1646 (fabf7232): one job, gated by the
# environment, held every secret below and `contents: write`.
BEFORE_SECRETS = frozenset(
    {
        "IAC_WEBHOOK_SECRET",
        "DOKPLOY_API_KEY",
        "INFRA2_WATCHDOG_SSH_HOST",
        "INFRA2_WATCHDOG_SSH_USER",
        "INFRA2_WATCHDOG_SSH_PRIVATE_KEY",
        "SIGNOZ_API_KEY",
        "TA_EMAIL",
        "TA_MEMBER_EMAIL",
        "TA_PASSWORD",
        "INFRA2_OUT_OF_BAND_ALERT_DELIVERY_MODE",
        "INFRA2_OUT_OF_BAND_FEISHU_WEBHOOK_URL",
        "INFRA2_OUT_OF_BAND_FEISHU_APP_ID",
        "INFRA2_OUT_OF_BAND_FEISHU_APP_SECRET",
        "INFRA2_OUT_OF_BAND_FEISHU_CHAT_ID",
        "INFRA2_OUT_OF_BAND_FEISHU_API_BASE",
        "INFRA2_REPORTS_FEISHU_APP_ID",
        "INFRA2_REPORTS_FEISHU_APP_SECRET",
        "INFRA2_REPORTS_FEISHU_CHAT_ID",
    }
)
DEPLOY_SECRETS = frozenset(
    {
        "IAC_WEBHOOK_SECRET",
        "DOKPLOY_API_KEY",
        "INFRA2_WATCHDOG_SSH_HOST",
        "INFRA2_WATCHDOG_SSH_USER",
        "INFRA2_WATCHDOG_SSH_PRIVATE_KEY",
        "SIGNOZ_API_KEY",
    }
)
ALLOWED_POST_SPLIT_OPERATION_SECRETS = frozenset({"INFRA2_RELEASE_BOT_PRIVATE_KEY"})
ALLOWED_POST_SPLIT_OPERATION_ONLY_SECRETS = frozenset(
    {"PROD_SMOKE_EMAIL", "PROD_SMOKE_PASSWORD"}
)
#: The Staging account of the deploy gate, read by `post` and by a single Staging gate.
ALLOWED_STAGING_SMOKE_SECRETS = frozenset(
    {"STAGING_SMOKE_EMAIL", "STAGING_SMOKE_PASSWORD"}
)


def test_the_contract_gates_a_production_run_through_the_same_single_job() -> None:
    """Before #1646 the contract gated the production run through one job, `reconcile`, which
    held every secret and `contents: write`. After it, the contract gates the run through one
    job, `operation`, with the same condition. No deploy secret moves into an ungated job: the
    two ungated jobs read only the named secrets of the alert and of the staging gate."""
    workflow = _load()
    jobs = workflow["jobs"]
    # BEFORE: one gated job (the table of the old tree), and its condition was the same
    assert contract.GATED_JOBS[(NAME, "operation")] == "inputs.promote_prod"
    assert (NAME, "reconcile") not in contract.GATED_JOBS
    assert [k for k in contract.GATED_JOBS if k[0] == NAME] == [(NAME, "operation")]
    # AFTER: the secrets of the old job are partitioned by role (`operation`, `post`, `alert`, `sync-inputs`)
    reads = {name: contract._secrets_read(job) for name, job in jobs.items()}
    assert reads["pre"] == set()
    assert (
        set().union(*reads.values())
        == set(BEFORE_SECRETS)
        | ALLOWED_POST_SPLIT_OPERATION_SECRETS
        | ALLOWED_POST_SPLIT_OPERATION_ONLY_SECRETS
        | ALLOWED_STAGING_SMOKE_SECRETS
    )
    assert reads["sync-inputs"] == ALLOWED_POST_SPLIT_OPERATION_SECRETS
    # every deploy secret and `contents: write` stay in the gated job
    assert DEPLOY_SECRETS <= reads["operation"]
    for name in ("pre", "post", "alert", "sync-inputs"):
        assert not DEPLOY_SECRETS & reads[name], name
        assert not ALLOWED_POST_SPLIT_OPERATION_ONLY_SECRETS & reads[name], name
        assert not contract._writes_contents(workflow, jobs[name]), name
    assert contract._writes_contents(workflow, jobs["operation"])
    assert ALLOWED_POST_SPLIT_OPERATION_SECRETS <= reads["operation"]
    assert ALLOWED_POST_SPLIT_OPERATION_ONLY_SECRETS <= reads["operation"]
    # every ungated job reads only what its limit names, and nothing is unclassified
    for name in ("post", "alert", "sync-inputs"):
        assert reads[name] <= contract.UNGATED_SECRET_LIMITS[(NAME, name)], name
        assert (NAME, name) in contract.UNGATED_JOBS
    assert (NAME, "pre") not in contract.UNGATED_JOBS
    assert contract.contract_errors(
        {NAME: workflow}, contract.GATED_JOBS, contract.UNGATED_JOBS
    ) == [
        f"{k[0]}:{k[1]} is named in the contract and does not exist"
        for k in sorted(
            (set(contract.GATED_JOBS) | set(contract.UNGATED_JOBS))
            - {(NAME, j) for j in jobs}
        )
    ]
    assert (
        contract.workflow_contract_failures(
            {NAME: WORKFLOW.read_text(encoding="utf-8")}
        )
        != []
    )  # a lone file lacks the other jobs
    texts = {
        p.name: p.read_text(encoding="utf-8")
        for p in (ROOT / ".github/workflows").glob("*.y*ml")
    }
    assert contract.workflow_contract_failures(texts) == []


def test_a_deploy_secret_added_to_post_or_alert_fails_the_contract() -> None:
    for job in ("post", "alert"):
        mutated = _mutate(["jobs", job, "env", "X"], "${{ secrets.DOKPLOY_API_KEY }}")
        errors = contract.contract_errors({NAME: mutated}, {}, contract.UNGATED_JOBS)
        assert (
            f"{NAME}:{job} is ungated and reads ['DOKPLOY_API_KEY'] outside its secret limit"
            in errors
        )


def test_an_edit_that_gives_post_contents_write_fails_the_contract() -> None:
    mutated = _mutate(["jobs", "post", "permissions"], {"contents": "write"})
    errors = contract.contract_errors({NAME: mutated}, {}, contract.UNGATED_JOBS)
    assert f"{NAME}:post is ungated and holds permission contents: write" in errors


def test_a_pre_that_reads_a_secret_is_unclassified_and_fails_the_contract() -> None:
    """`pre` is in neither table: it must read no secret and hold no `contents: write`."""
    mutated = _mutate(["jobs", "pre", "env", "X"], "${{ secrets.DOKPLOY_API_KEY }}")
    errors = contract.contract_errors(
        {NAME: mutated}, contract.GATED_JOBS, contract.UNGATED_JOBS
    )
    assert any(
        e.startswith(f"{NAME}:pre holds production credentials ['DOKPLOY_API_KEY']")
        for e in errors
    )
    pushing = _mutate(["jobs", "pre", "permissions"], {"contents": "write"})
    errors = contract.contract_errors(
        {NAME: pushing}, contract.GATED_JOBS, contract.UNGATED_JOBS
    )
    assert any(
        "pre holds production credentials ['permission contents: write']" in e
        for e in errors
    )


def test_a_production_run_passes_post_no_hook_secret() -> None:
    """The owner approved `operation` alone, so `post` of a production run reads no secret:
    each hook secret of `post` is the empty string when `promote_prod` is true."""
    env = _load()["jobs"]["post"]["env"]
    hook = {k: v for k, v in env.items() if "secrets." in str(v)}
    secret_of = {name: name for name in ("TA_EMAIL", "TA_MEMBER_EMAIL", "TA_PASSWORD")}
    secret_of["PROD_SMOKE_EMAIL"] = "STAGING_SMOKE_EMAIL"
    secret_of["PROD_SMOKE_PASSWORD"] = "STAGING_SMOKE_PASSWORD"
    assert set(hook) == set(secret_of)
    for name, value in hook.items():
        assert (
            value == "${{ !inputs.promote_prod && secrets.%s || '' }}" % secret_of[name]
        )


def test_post_gates_bun_and_app_caches_on_post_plan_after_downloading_operation_record() -> (
    None
):
    """#2193: post downloads the operation StageRecord before deciding whether Bun and
    App tool caches need restoring (so hash-skip trains skip ~400MB cache work)."""
    post_steps = _load()["jobs"]["post"]["steps"]
    names = [s.get("name") for s in post_steps]
    dl_idx = names.index("Download operation stage record")
    plan_idx = names.index("Check whether post needs App tool caches")
    bun_idx = names.index("Install bun")
    cache_idx = names.index("Restore App tool caches")
    assert dl_idx < plan_idx < bun_idx < cache_idx
    cond = "${{ steps.post-plan.outputs.needs_app_caches != 'false' }}"
    assert post_steps[bun_idx]["if"] == cond
    assert post_steps[cache_idx]["if"] == cond


def test_every_job_has_its_own_permissions_and_the_workflow_default_is_read_only() -> (
    None
):
    workflow = _load()
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert isinstance(job.get("permissions"), dict), name
    assert workflow["jobs"]["pre"]["permissions"] == {
        "contents": "read",
        "actions": "read",
    }
    assert workflow["jobs"]["post"]["permissions"] == {
        "contents": "read",
        "actions": "read",
    }


def test_the_alert_job_reads_stage_records_only_without_reconcile_result() -> None:
    """`StageRecord` is the sole cross-stage bus; `reconcile-result.json` is retired (#2193)."""
    raw = (ROOT / ".github/workflows/reconcile-iac-inputs.yml").read_text(
        encoding="utf-8"
    )
    assert "reconcile-result.json" not in raw
    assert "iac-input-reconcile-result" not in raw

    workflow = _load()
    post_steps = {s.get("name"): s for s in workflow["jobs"]["post"]["steps"]}
    dl_op = post_steps["Download operation stage record"]
    assert dl_op["with"]["pattern"] == "stage-*-operation-*"
    assert dl_op["with"]["path"] == "stage-records"

    alert_steps = {s.get("name"): s for s in workflow["jobs"]["alert"]["steps"]}
    assert "Merge the results of the train jobs" not in alert_steps
    assert "Download the results of the train jobs" not in alert_steps
    dl_stage = alert_steps["Download the stage records of the train jobs"]
    assert dl_stage["with"]["pattern"] == "stage-*"
    assert dl_stage["with"]["path"] == "stage-records"
    assert (
        alert_steps["Alert on failure"]["run"].strip()
        == "python -m common.observability.page_dedup stage-alert --records-dir stage-records"
    )
    assert (
        alert_steps["Resolve the reconcile failure alert"]["run"].strip()
        == "python -m common.observability.page_dedup stage-resolve --records-dir stage-records"
    )


def test_show_stage_card_receives_reports_feishu_env() -> None:
    """Show the stage card needs INFRA2_REPORTS_FEISHU_* in alert job/step env for staging cards."""
    alert_job = _load()["jobs"]["alert"]
    step = next(s for s in alert_job["steps"] if s.get("name") == "Show the stage card")
    effective_env = {**(alert_job.get("env") or {}), **(step.get("env") or {})}
    for key in (
        "INFRA2_REPORTS_FEISHU_APP_ID",
        "INFRA2_REPORTS_FEISHU_APP_SECRET",
        "INFRA2_REPORTS_FEISHU_CHAT_ID",
    ):
        assert effective_env.get(key) == f"${{{{ secrets.{key} }}}}"


_EXPECTED_SYNC_PR_TOKEN_EXPR = "${{ steps.bot.outputs.token }}"


def _sync_token_violations(workflow: dict) -> list[str]:
    """Verify sync-inputs uses the release bot App token for push & PR (#1791)."""
    found: list[str] = []
    sync_job = workflow["jobs"]["sync-inputs"]
    checkout = next(s for s in sync_job["steps"] if s.get("name") == "Checkout")
    if (checkout.get("with") or {}).get("token") != _EXPECTED_SYNC_PR_TOKEN_EXPR:
        found.append("sync-inputs Checkout token must be the release bot App token")

    sync_step = next(
        s
        for s in sync_job["steps"]
        if s.get("name") == "Sync App releases and SDK pins"
    )
    if (sync_step.get("env") or {}).get(
        "SYNC_PR_TOKEN"
    ) != _EXPECTED_SYNC_PR_TOKEN_EXPR:
        found.append(
            "Sync App releases and SDK pins env SYNC_PR_TOKEN must be the release bot App token"
        )
    run_script = str(sync_step.get("run") or "")
    if '[[ -n "$SYNC_PR_TOKEN" ]]' not in run_script:
        found.append(
            "Sync App releases and SDK pins must fail closed when the release bot App token is empty"
        )
    expected_call = (
        'GITHUB_TOKEN="$SYNC_PR_TOKEN" '
        'GH_TOKEN="$SYNC_PR_TOKEN" '
        'python -m common.deploy.pin_sync_bot "${sync_args[@]}"'
    )
    if expected_call not in run_script:
        found.append(
            "sync_args invocation must override GITHUB_TOKEN and GH_TOKEN with SYNC_PR_TOKEN"
        )
    op = workflow["jobs"]["operation"]
    step_names = [str(s.get("name") or "") for s in op["steps"]]
    allowed_bot_token_steps = {
        "Verify production marker push permission": "bot-push-check",
        "Record production marker and stage records": "bot-marker",
    }
    for step_name, mint_id in allowed_bot_token_steps.items():
        step = next((s for s in op["steps"] if s.get("name") == step_name), None)
        if (
            step is None
            or (step.get("env") or {}).get("INFRA2_RELEASE_BOT_APP_TOKEN")
            != f"${{{{ steps.{mint_id}.outputs.token }}}}"
        ):
            found.append(
                f"operation step {step_name!r} must read the release bot App token (#2294, #2464)"
            )
    if (
        "Verify production marker push permission" in step_names
        and "Operation phase" in step_names
        and step_names.index("Verify production marker push permission")
        >= step_names.index("Operation phase")
    ):
        found.append(
            "Verify production marker push permission must precede Operation phase"
        )
    other_op_steps = [
        s for s in op["steps"] if s.get("name") not in allowed_bot_token_steps
    ]
    if "INFRA2_RELEASE_BOT_APP_TOKEN" in yaml.safe_dump(other_op_steps):
        found.append(
            "operation steps other than marker steps must not read the release bot App token"
        )
    return found


def test_sync_app_releases_uses_bot_token_for_checkout_and_pr_creation() -> None:
    """#1791: checkout push credentials and gh PR calls use the release bot App token."""
    assert _sync_token_violations(_load()) == []

    checkout_idx = next(
        i
        for i, s in enumerate(_load()["jobs"]["sync-inputs"]["steps"])
        if s.get("name") == "Checkout"
    )
    no_checkout_token = _mutate(
        ["jobs", "sync-inputs", "steps", checkout_idx, "with", "token"],
        "${{ github.token }}",
    )
    assert _sync_token_violations(no_checkout_token)

    sync_idx = next(
        i
        for i, s in enumerate(_load()["jobs"]["sync-inputs"]["steps"])
        if s.get("name") == "Sync App releases and SDK pins"
    )
    no_sync_env = _mutate(
        ["jobs", "sync-inputs", "steps", sync_idx, "env", "SYNC_PR_TOKEN"], None
    )
    assert _sync_token_violations(no_sync_env)

    sync_run = str(_load()["jobs"]["sync-inputs"]["steps"][sync_idx]["run"])
    unwrapped_sync_run = _mutate(
        ["jobs", "sync-inputs", "steps", sync_idx, "run"],
        sync_run.replace(
            'GITHUB_TOKEN="$SYNC_PR_TOKEN" GH_TOKEN="$SYNC_PR_TOKEN" ', ""
        ),
    )
    assert _sync_token_violations(unwrapped_sync_run)


def test_concurrency_routing_and_hook_slot_before_wave0() -> None:
    """#2428: sync/schedule & preview hooks use isolated groups; hook_slot runs before Wave 0."""
    workflow = _load()
    group_expr = workflow["concurrency"]["group"]
    assert "iac-sync-inputs-main" in group_expr
    assert "iac-hook-slot-preview" in group_expr
    assert "iac-input-reconcile-prod" in group_expr
    assert "iac-input-reconcile-main" in group_expr

    # Evaluate the concurrency expression with Python equivalents of GitHub Actions context.
    inner = group_expr.strip().removeprefix("${{").removesuffix("}}").strip()
    py_expr = (
        inner.replace("&&", " and ")
        .replace("||", " or ")
        .replace("github.event_name", "_event")
    )
    py_expr = re.sub(r"inputs\.(\w+)", r'_inputs.get("\1", "")', py_expr)

    def eval_group(event: str, **inputs: object) -> str:
        return str(
            eval(  # noqa: S307 - checked-in workflow expression
                py_expr,
                {"__builtins__": {}},
                {"_event": event, "_inputs": inputs},
            )
        )

    assert eval_group("push") == "iac-input-reconcile-main"
    assert eval_group("schedule") == "iac-sync-inputs-main"
    assert (
        eval_group("workflow_dispatch", sync_app_releases=True)
        == "iac-sync-inputs-main"
    )
    assert (
        eval_group("workflow_dispatch", run_hook_slot="preview_gate")
        == "iac-hook-slot-preview"
    )
    assert (
        eval_group(
            "workflow_dispatch",
            run_hook_slot="smoke",
            target_url="https://preview.example.test",
        )
        == "iac-hook-slot-preview"
    )
    assert (
        eval_group("workflow_dispatch", run_hook_slot="staging_gate", target_url="")
        == "iac-input-reconcile-main"
    )
    assert (
        eval_group(
            "workflow_dispatch",
            promote_prod=True,
            sync_app_releases=True,
            run_hook_slot="preview_gate",
        )
        == "iac-input-reconcile-prod"
    )

    op_step = next(
        s
        for s in workflow["jobs"]["operation"]["steps"]
        if s.get("name") == "Operation phase"
    )
    script = str(op_step["run"])
    assert script.index("--run-hook-slot") < script.index(
        "# IaC Runner Bootstrap Update"
    )


def test_sync_inputs_merges_its_pull_request_only_through_the_merge_gate() -> None:
    """#2613 slice S3: one merge step, the gate decides, with the release bot App token."""
    job = _load()["jobs"]["sync-inputs"]
    steps = [
        s for s in job["steps"] if "Merge the sync pull request" in s.get("name", "")
    ]
    assert len(steps) == 1
    run = steps[0]["run"]
    assert "python -m tools.pr_merge_gate" in run
    assert "--policy either --merge" in run
    assert "--head chore/sync-app-releases" in run
    assert (
        "isCrossRepository" in run
    )  # a fork PR of the same branch name is not picked up
    assert "--json" in run and ".outcome" in run  # a crash is not read as a wait
    assert "gh pr merge" not in _text(job)
    assert _secrets(steps[0]) == set()
    assert steps[0]["env"] == {"SYNC_PR_TOKEN": "${{ steps.bot.outputs.token }}"}
    # No checkout (a rejected token) skips the step; the file it names must exist.
    assert "hashFiles('tools/pr_merge_gate.py')" in steps[0]["if"]
    assert (ROOT / "tools" / "pr_merge_gate.py").is_file()


def _run_merge_step(
    tmp_path: Path, gate_answers: list[tuple[int, str]], wait_seconds: int = 60
) -> tuple[subprocess.CompletedProcess[str], int]:
    """Run the merge step of the workflow with a stub `gh`, gate and `sleep`. The gate gives
    ``gate_answers`` in turn and repeats the last one. Returns the process and the gate calls."""
    step = next(
        s
        for s in _load()["jobs"]["sync-inputs"]["steps"]
        if "Merge the sync pull request" in s.get("name", "")
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    answers = tmp_path / "answers"
    answers.write_text("".join(f"{rc} {out}\n" for rc, out in gate_answers))
    calls = tmp_path / "calls"
    stubs = {
        "gh": "echo 42\n",
        "sleep": "exit 0\n",
        "python": (
            f'echo x >> "{calls}"\n'
            f'n=$(wc -l < "{calls}")\n'
            f'line=$(sed -n "${{n}}p" "{answers}"); [ -n "$line" ] || line=$(tail -n 1 "{answers}")\n'
            'echo "{\\"outcome\\": \\"${line#* }\\"}"\n'
            "exit ${line%% *}\n"
        ),
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}")
        path.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "SYNC_PR_TOKEN": "t",
        "MERGE_WAIT_SECONDS": str(wait_seconds),
    }
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    made = len(calls.read_text().splitlines()) if calls.exists() else 0
    return result, made


def test_the_merge_step_waits_for_the_checks_in_the_run_that_opened_the_pull_request(
    tmp_path,
) -> None:
    """Measured 2026-12-27: a green pin pull request waited 12 min at the median for the next
    tick. A plain wait is asked again in the same run until the gate merges."""
    result, calls = _run_merge_step(tmp_path, [(1, "wait"), (1, "wait"), (0, "merged")])
    assert result.returncode == 0, result.stderr
    assert calls == 3
    assert "exit 0, outcome merged" in result.stdout
    assert "::warning::" not in result.stdout


@pytest.mark.parametrize(
    "answer",
    [(2, "needs_owner"), (3, "action_required"), (4, "unevaluable"), (1, "none")],
)
def test_the_merge_step_does_not_wait_for_what_time_cannot_fix(
    tmp_path, answer
) -> None:
    result, calls = _run_merge_step(tmp_path, [answer, (0, "merged")])
    assert result.returncode == 0, result.stderr
    assert calls == 1
    assert "::warning::the merge gate does not pass" in result.stdout


def test_the_merge_step_leaves_a_long_wait_to_the_next_tick(tmp_path) -> None:
    result, calls = _run_merge_step(tmp_path, [(1, "wait")], wait_seconds=0)
    assert result.returncode == 0, result.stderr
    assert calls == 1
    assert "exit 1, outcome wait" in result.stdout
    assert "::warning::" not in result.stdout


def test_sync_inputs_cuts_the_tag_after_the_merge_step_in_the_same_tick() -> None:
    """#2613: a sync pull request that the gate merges in a tick rides that tick's Staging tag
    (2026-12-21: merge 08:41:20Z, tag 08:56:37Z, one tick later). `release_tag.py` reads
    `origin/main` by `git ls-remote`, not the checkout, so it sees the merge. The order is
    sync, merge, tag, revert; the tag step stays gated by the production queue."""
    job = _load()["jobs"]["sync-inputs"]
    names = [s.get("name", "") for s in job["steps"]]
    sync = names.index("Sync App releases and SDK pins")
    merge = names.index("Merge the sync pull request when the merge gate passes")
    tag = names.index("Cut the Staging release tag at a D3 trigger")
    revert = names.index("Revert a red App release to its last Staging-green release")
    assert sync < merge < tag < revert
    assert "--skip-if-prod-active" in job["steps"][tag]["run"]
    assert "ls-remote" in (ROOT / "common/deploy/release_tag.py").read_text(
        encoding="utf-8"
    )
