# Infra2 Harness and Infrastructure AI Agent Rules

> **Authority boundary:** This repository owns its own `AGENTS.md` directly. The agent may merge a PR when every merge gate passes (standing authority is a Workspace-tier fact; this repository's criteria are in [`docs/ssot/ops.merge-gate.md`](docs/ssot/ops.merge-gate.md)). If any required state fails, is missing, or cannot be verified, fail closed and do not merge.

> **Keep only decision invariants here.** Load procedures on demand through the links below. Long always-loaded instructions dilute hard boundaries.

## Production reservation

The single definition of the production reservation. Other tiers, skills and gates point here.

- **Only a production change returns to the owner.** A production change alters what production runs or stores (deploy, promote or apply to production; production secret write; manual production data write or deletion; production DNS, route or host change; unrecallable release; or scheduled unapproved production code). Each Repo tier names its production paths. A path can be a merge or a release-checkout pull.
- **Approval:** the owner approves the exact commit SHA or release tag of each production change, and is present when it runs. A "deploy" reply covers only the release that it names. Immediately before a production dispatch, get a live reply from the owner.
- **Self-guard:** an edit that removes, narrows or redefines the production reservation needs the owner's approval of its head SHA. This includes an edit that makes fewer production runs wait for the owner (deploy-path approval check, production job classification, or production environment settings). It also covers removing or weakening a pin of this section, its pin test, or the required check that runs the test.
- **Everything else is the agent's:** in any repository the owner owns, every non-production change (including `dev_env` outside the self-guard), staging and canary deploy, release tag, rule text, skill, gate/release code, and required-check edit. Before merging gate or release code, an independent read-only reviewer inspects the head SHA and states whether the gate gets stricter, equal or looser. A looser edit in the self-guard follows the self-guard.
- **Every other hold is a defect:** a rule, skill, label or gate holding non-production work for the owner is a defect. Do the work, then fix the hold. `ws_owner_scope` fails on it.

## Harness scope and precedence

This repository is both the infrastructure implementation/deployment control plane for `infra2` and the release-train harness inventory. The machine inventory is [`harness/repos.yaml`](harness/repos.yaml) and [`harness/apps.yaml`](harness/apps.yaml); architecture boundaries are in [`docs/ssot/core.harness.md`](docs/ssot/core.harness.md).

1. **Harness focus:** This file directly governs `infra2` work at the root. Cross-repo rules, collaboration procedures, and flow skills live in `cornerstone`.
2. **App autonomy:** `finance_report` and `truealpha` are independent remote App repositories (`checkout: remote` in [`harness/repos.yaml`](harness/repos.yaml)). On entering an App, read its own `AGENTS.md` and architecture documents; the App's local rules take precedence. Each App owns its own `AGENTS.md`; the harness does not define or overwrite App policy. **Merge authority is not App policy:** it is a standing owner grant across their repositories and does not need to be requested again on changing repositories.
3. **Preferences live in `cornerstone`:** Shared cross-repository workflow rules and collaboration preferences are managed in `cornerstone`, not in `infra2`.
4. **Dependency boundary:** External Apps are never nested submodules or local source dependencies. Stable cross-repository code contracts travel only through a published `infra2-sdk` version.
5. **Independent checkouts:** Develop changes for `infra2-sdk` and external Apps in independent checkouts or worktrees per repository (`cornerstone` shared rules, section `Agent collaboration system`), never via nested checkouts inside `infra2`.
6. **Canary role:** This repository deploys the Canary Todo App as the proving ground for released `infra2-sdk` versions before downstream adoption. Its code and image belong to infra2-sdk (`canary/todo` there); this repository holds its App rows and deploy layers. Canary Todo runs on the standard App path, one App row per supported `infra2-sdk` `X.Y` minor line (`harness/apps.yaml` `release_line`; SSOT [`docs/ssot/platform.canary_todo.md`](docs/ssot/platform.canary_todo.md)): each `X.Y` line runs only its latest patch version, and at most 3 `X.Y` lines coexist (adding a 4th requires offboarding the oldest line). Its probes prove Redis writes, Postgres logins, and S3 writes for each line.

## Core mandatory principles (one upstream per fact)

1. **One upstream:** Each fact has one upstream. Code holds behavior, a skill or tool `--help` holds a procedure, the live system holds state, and git and issues hold history.
2. **SSOT holds the rest:** [`docs/ssot/`](docs/ssot/README.md) holds only the facts that no other place holds. Of the owner's standing decisions D1-D7, D2 and D7 are in the shared rules, section `Standing decisions`; the others are in the Workspace tier, section `Authority & Standing decisions (D1–D7)`.
3. **Name, do not copy:** A doc names the upstream key or file and does not repeat its value. Delete each copy that you find in the same change.
4. **Key List Protocol:** Check `docs/ssot/MANIFEST.yaml` first; reuse existing components or register new keys in the same PR (`init` skill §1).

## Merge gate (minimum decision criteria)

Full procedures are in [`docs/ssot/ops.merge-gate.md`](docs/ssot/ops.merge-gate.md). **Any unmet criterion below fails closed and prohibits merge:**

1. **Same head:** Checks, review, and merge must refer to the same `head SHA`. Old local results or stale reviews are not substitutes.
2. **Merge Authority green:** Every applicable check marked `blocks_merge: true` in [`docs/ssot/ci-gate-inventory.yaml`](docs/ssot/ci-gate-inventory.yaml) must conclude success. Pending, failed, cancelled, unexpectedly skipped, or unreadable counts as unmet.
3. **Review closure:** Unresolved review findings are weighted by literal `severity: <level>` tags per `SEVERITY_WEIGHTS` in `common/gate/types.py` (`>= 1.0` blocks merge; let `tools.pr_merge_gate` compute it).
4. **Green must be current and actually reported:** Use `python -m tools.pr_merge_gate <n> --policy either --merge` rather than reading checks visually (Copilot review is optional and non-blocking). Exit codes: 0 ready (`--merge` runs); 1 wait; 2 production path (owner approval required); 3 review set (`review_required`) or action required; 4 could not evaluate (pull main or retry). When `review_required` is the only exit-3 reason, record an independent review of the head SHA and re-run `tools.pr_merge_gate`. A production path of rule 6 stops the merge whatever the exit code. Exit 2 or 3 for a non-main base means retarget the PR. Release code here is `tools/reconcile_iac_inputs.py`, `tools/deploy_v2.py`, and their imports.
5. **Production reservation:** the Root section of that name is the only definition of what the owner decides. This repository also names as production: L1 bootstrap self-update, a runner rebuild (the `bootstrap` job of `deploy.yml`, whatever its `type` input), and the observability apply. `tools/pr_merge_gate.self_governing_files()` computes the gate's closure (`ops.merge-gate.md`).

   **Release train skill:** `release-train` owns Staging batching and the open production decision scan.

   **Lifecycle:** a merge deploys nothing. The stages: [`docs/ssot/ops.pipeline.md`](docs/ssot/ops.pipeline.md) section 2.0. What the rule tiers number "Stage 1" to "Stage 3": the Vocabulary of that section. Cadence: Standing decisions D3 (Workspace tier). The production question: Workspace tier, section `Environment & Release train`. Production promotion is the dispatch `reconcile-iac-inputs.yml promote_prod=true`, after the [`deploy-evidence`](.agents/skills/deploy-evidence/SKILL.md) skill and the `close` skill.
6. **Review set and production paths** (owner instructions, 2026-09-22, 2026-10-06, 2026-10-08 and 2026-10-20). The gate verifies the GitHub `production` environment lock and `common/gate/production_contract.py` on every open PR, printing `production lock verified` (`lock_state=verified`) when satisfied (`ops.merge-gate.md`). The review set is the closure of rule 5 and the contract tables; edits in the review set are the agent's after an independent review of the head SHA (clearing exit 3 `review_required`) and a clean main gate checkout. Three kinds of edit are production changes in this repository, whatever the exit code. First, an edit to the settings of the `production` environment. Second, an edit to the job `host-hygiene-schedule` of `ops-checks.yml`, or to `tools/host_hygiene_schedule.py`. Third, an edit to a workflow or to the release code when the verdict does not print `production lock verified`. Without the lock, such an edit can reach production with no reviewer. An edit that makes the contract or the lock facts gate fewer production jobs follows the Root self-guard. `common/gate/self_governance.py` owns `_direction_proof_for()`; do not copy its list.

## Security and hard boundaries

- Never commit sensitive files (`*.pem`, `.env`, `*.tfvars`).
- On an infrastructure Apply conflict, follow the [State Discrepancy Protocol](docs/ssot/ops.standards.md#rule-4-状态不一致协议-state-discrepancy-protocol).
- 1Password is the only authority for static secrets.
- Surface any downtime risk. If downtime is unavoidable, provide a plan to shorten it.

## Load on demand

[`docs/README.md`](docs/README.md) is the single navigation index; do not copy its directory tree here.

| Task | Read |
|---|---|
| Read architectural charter, Canary SDK role, and IaC layer boundaries | [`init.md`](init.md) |
| Overall engineering overview and quick start | [`README.md`](README.md) |
| Open a PR, decide merge readiness, or merge | [`docs/ssot/ops.merge-gate.md`](docs/ssot/ops.merge-gate.md) |
| Read layer boundaries, Facet/watcher extension rules, or doc-generator contracts | [`docs/ssot/core.md`](docs/ssot/core.md) |
| Find technical truth, architecture, or SOPs | [`docs/ssot/README.md`](docs/ssot/README.md), generated from `MANIFEST.yaml` |
| Read what each stage accepts, checks and mints, the rules R1 to R7, or the gaps between the model and the code | [`docs/ssot/ops.pipeline.md`](docs/ssot/ops.pipeline.md) section 2.0 |
| Read the delivery numbers of a stage, or compare what each environment serves with its newest deploy | `python -m tools.harness board`, `python -m tools.harness reality` |
| Batch the Staging train, or read open production decisions | [`release-train`](.agents/skills/release-train/SKILL.md) |
| Find the current task | The GitHub issues of this repository |
| Integrate an App or onboard | [`docs/onboarding/README.md`](docs/onboarding/README.md) |
| Change an infrastructure layer | Its README: [bootstrap](bootstrap/README.md), [platform](platform/README.md), [tools](tools/README.md), or [common](common/README.md) |
