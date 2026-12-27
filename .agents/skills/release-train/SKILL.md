---
name: release-train
description: Infra2 Staging release train and open production decisions. Use after a merge to main, at a loop exit, and when a session starts.
---

# release-train: Staging train and production decisions (infra2 only)

Only the infra2 repository has a release train. Other repositories skip this skill.
The common skills `init`, `smoke`, `z` and `close` point here.

## 1. Read the state

Run this command in an infra2 checkout. It is read-only.

```bash
uv run python -m tools.harness status --fetch --online
```

- A Staging-verified release tag that the production marker has not reached waits for a production decision (`staging_verified_tags` of the `train_gate:` summary). A red release tag does not: it is one failed attempt.
- A `hold` in the handover notes (`recall` skill) answers that decision.
- The `train_gate:` summary names `total_unpromoted_prs`, `oldest_unpromoted_age`, `staging_verified_tags` and `prod_gatekeeper`.

## 2. Staging train

- Cadence: Standing decisions D3 (Workspace tier). The `sync-inputs` job of `reconcile-iac-inputs.yml` runs `tools/release_tag.py --push` on its schedule. A session may run `uv run python tools/release_tag.py --push -m "<message>"`.
- The tool tags the head of `origin/main` only at a D3 Staging trigger or when a Canary pin changed since the newest release tag. It prints `wait` while the newest release tag is younger than `MIN_INTERVAL`, and `hold` while no D3 Staging trigger holds and no Canary pin changed (`decide` in `common/deploy/release_tag.py`).
- Push a tag by hand only for a hotfix of a production outage (`docs/ssot/ops.pipeline.md` section 7).
- On `wait` or `hold`, do other work. The pull requests that merge in that time ride the next tag.
- A dispatch with `after=vX.Y.Z` only replays the same tag.
- After a red train, read its log before the next tag. Name each cause with its evidence (Standing decisions D2), and fix each one in the same tag.
- Verify Staging logs, `output_invariants`, alert and report completeness, and VPS resource health.

## 3. Failure

- Name the cause of a failed Preview or Staging train with its evidence (Standing decisions D2).
- Then fix the cause through `init`, and the fix rides the next tag. Or revert the poison-pill PR on `main` and reopen its issue.
- A train red at `origin_reachable` or `app_provisioned` names the environment, not the release: no unit deployed and the tag is whole (`app_provisioned`: a new App row has no compose or AppRole credentials in the environment yet; the message gives the `invoke vault.setup-approle` command). Fix it, then re-run the failed jobs of the same run (`gh run rerun <run> --failed`) and cut no new tag for it. A re-run of a production promotion is a production dispatch: it needs the owner's live reply that names the release (Root section `Production reservation`).

## 4. Preview lifecycle

External App Previews run serially on App `main` commits in the `branch-main` slot (`preview-train.yml`, torn down automatically by `common/deploy/preview_train.py`). For leaked preview stacks, run `docs/ssot/ops.pipeline.md` §10 (`preview_leak_check --remediate`).

## 5. Production decision

- When to ask the owner for production: Standing decisions D3 (Workspace tier). The question: the `[PROD GATEKEEPER]` template of the Workspace tier.
- The `deploy-evidence` skill owns the evidence chain and the production dispatch.
- Never dispatch production without the owner's live reply in the session (Root section `Production reservation`).
