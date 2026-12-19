# Infra2 merge gate

**Scope**: the steps that take an infra2 PR to `main`. [`AGENTS.md`](../../AGENTS.md) section "Merge gate" holds the decision criteria. Code: `common/gate/` and `tools/pr_merge_gate.py`.

- Who decides what: Root section `Production reservation`, and `AGENTS.md` rules 5 and 6. Standing merge authority: Workspace tier.
- When a PR is done: Standing decisions D4 (Workspace tier). `infra2` itself has no Preview; external App Previews run post-merge on App `main`, not before PR merge.
- The PR description names the issue that it advances or closes, or writes "None".

## Run the gate

Run `python -m tools.pr_merge_gate <n> --policy either --merge`. Act on the exit code only:

| Exit | Meaning | Next step |
|---|---|---|
| 0 | Ready (merged with `--merge`). | Continue from the latest main. |
| 1 | Wait. Time alone fixes it: a check is pending, no check has reported yet, the head is settling, or a production promotion run holds a workflow or release-code edit (see "Production run hold"). | Wait and re-run, or add `--wait`. |
| 2 | Production path (`outcome="owner"`). | Ask the owner about this head SHA. |
| 3 | Review set (`outcome="review_required"`) or action required (`outcome="action"`). | For `review_required`, record an independent review of the head (or retarget the PR when base is not `main`). For `action`, fix the cause (red or cancelled check, open review thread, conflict, draft, PR not open, or base changed under green checks), push, and re-run. |
| 4 | Could not evaluate. This is not a verdict on the PR. The gate checkout's rules differ from main's, or `gh` failed or returned unreadable data. | Pull main in the gate checkout, or retry after the `gh` failure. For a workflow or release-code edit this includes an unreadable production queue. |

Settle and quiet times: `SETTLE_SECONDS` in `common/gate/types.py` and the `--quiet-minutes` option of the tool. Review weights: `SEVERITY_WEIGHTS` in `common/gate/types.py`. Behind-main window: `common.gate.evaluator.PR_BEHIND_MAX_AGE_SECONDS`.

## Production run hold

A PR that edits a workflow (`.github/workflows/**`) or release code gets exit 1 while a production promotion run of `reconcile-iac-inputs.yml` is active or waits for approval (#2566). The verdict names each run id. A merge during a run can make GitHub refuse the release marker push (#2294).

- Release code: `release_code_files()` in `common/gate/self_governance.py`: the entrypoints in `RELEASE_CODE_FILES` and the Python modules they import. Data and Markdown are not in it.
- Queue reader: `read_production_queue` in `common/core/harness/prod_queue.py`, the reader of `tools.harness prod-queue`. Only `PROD` runs count; a Staging train never holds a PR.
- The queue is read only for a PR of this repository that touches those files. An unreadable queue is exit 4.
- `--wait` re-reads the PR every 60 s while a run holds it.

## Independent verification comment

Any pull request may use an independent verification comment to settle and to clear the review set.
Its heading is `### Independent verification of head <sha7>`, where `<sha7>` is the first 7 characters of the current head SHA.
A later line of the comment names at least one test, as `test_...` or `path::name`.
The settle time starts at the creation of the comment, or at its last edit if it has one. The newest matching comment counts.
Parser: `VERIFICATION_HEADING` in `common/gate/evaluator.py`.

## Review set

- `tools/pr_merge_gate.self_governing_files()` computes the review set. `common/gate/evaluator.py` decides the outcome.
- A review-set file clears when the production lock holds (`lock_state=verified`) and the current head has an independent verification comment or a recorded automated review.
- A rule-text file (`RULE_TEXT_FILES` in `common/gate/types.py`: `AGENTS.md` and this file) does not clear with an automated review. It clears with an independent verification comment on the current head when the lock holds.
- current: the gate also clears a rule-text file with a quoted owner instruction in the PR body; target: non-Self-Guard rule text needs no owner quote (Root section `Production reservation`, "Everything else is the agent's").
- A change to `ci-gate-inventory.yaml` clears when the direction proof shows that it is tighter (`common/gate/self_governance.py`).
- A mechanical rebase that keeps `HEAD^{tree}` keeps the approval when the PR body cites `approved: <sha>`.

## Production lock

The lock is the GitHub environment `production`. The reader is `common/gate/production_lock.py`; the contract tables are in `common/gate/production_contract.py`. The verdict prints one lock line that ends with `| lock_state=<state>`.

Threat model:

- The gate defends against mistakes and process shortcuts of an honest agent and its tools.
- It is not a sandbox against a PR that is built to run code on the gate host. That boundary is the GitHub ruleset and the reviewer of the `production` environment.

Residual risks:

- The lock reader counts reviewers; it does not check who they are.
- The lock does not cover the production credentials that ungated jobs read.
- The bodies of ungated jobs remain outside the gate.
- The gate checks that a gated job declares the right environment. It does not check that the job body keeps using the input that selects the environment. Example: a body edit hard-codes `--type prod`, and the environment condition still reads `inputs.type`.

## After the merge

- `infra-ci.yml` has `concurrency: cancel-in-progress: true`. A later push to `main` cancels the run of an earlier merge. Read the `concurrency` key of the workflow before you call a `cancelled` post-merge run a failure.
- A red post-merge run does not stop the next Staging tag: `decide` in `common/deploy/release_tag.py` reads no workflow run. A production promotion needs the green `main` CI record of the tagged commit (`require_upstream_post` in `common/deploy/promotion_guard.py`). Release and promotion: the `release-train` skill.
