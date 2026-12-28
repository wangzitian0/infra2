# Workspace Harness

`harness/` describes how this checkout coordinates repositories without merging
their ownership models.

## Scope

- `infra2` is the infrastructure implementation and deployment control plane.
- `infra2-sdk` owns versioned contracts and explicitly invoked protocol adapters;
  importing it remains free of network and global-provider side effects.
- Workspace rules, collaboration procedures, and flow skills live in `cornerstone` (not duplicated in `infra2`).
- `finance_report` and `truealpha` are autonomous application repositories (`checkout: remote`). Their
  local agent, architecture, CI, and release rules remain authoritative.

The machine-readable inventories are [`repos.yaml`](./repos.yaml) and [`apps.yaml`](./apps.yaml). Validate with:

```bash
uv run python -m tools.harness check
uv run python -m tools.harness status --fetch --online
uv run python -m tools.harness prod-queue
uv run python -m tools.harness board
```

The command is read-only. It validates inventory structure and does not clone
external repositories, copy policy, publish packages, or deploy services.
`status` reports remote heads, contract locks, `train_gate` readiness, and live
staging/production release identity. Its optional `--fetch` refreshes origin metadata only;
it never checks out or pulls a repository. Add `--require-current` when drift should make
CI/scripting fail. `prod-queue` reports active `reconcile-iac-inputs.yml` production
promotion runs before a dispatch.
`board` prints the delivery numbers of each stage, unit and check from the branch
`delivery-ledger`; `board --help` defines each number.

## Repository entry points

The shared structure is an explicit owner, local proof command, and independent release.
Each repository keeps the file layout that expresses its own architecture. These are
navigation pointers to local authority, not a second copy of its policy.

| Repository | Architecture and work entry | Local verification entry |
|---|---|---|
| infra2 | `init.md`, `AGENTS.md`, `docs/ssot/` | `uv run python -m tools.harness check`; `pytest -n0 --no-cov -o addopts= <file>::<test> -x`; relevant SSOT's The Proof |
| infra2-sdk | `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `pyproject.toml`, module contracts | The command line of its `CONTRIBUTING.md` (ruff check, ruff format check, one pytest file) |
| Finance Report (`finance-report` in `repos.yaml`) | `vision.md`, `common/<pkg>/readme.md`, `docs/agents/orchestration.md` | `python -m common.testing.preflight --tier=static` through its documented Python environment |
| TrueAlpha | `init.md`, `AGENTS.md`, issue-owned acceptance checks | `make check FILES=<test paths>`; `make test-python FILES=<test paths>` |

Finance Report's `docs/ssot/` is retired. Its package roadmap owns new ACs; EPIC files
contain shrink-only residue. TrueAlpha's issue and capability model remains independent.
SDK pins may differ between consumers: compatibility, not equal version strings, is
the requirement. Neither App imports SDK source from the workspace checkout.

## Reuse when starting an app

| Need | Owner and reuse path |
|---|---|
| Environment tiers, runtime identity, dependency validation, HTTP/S3/Postgres/OTel adapters | Install a released `infra2-sdk` artifact; start from its standalone readiness example |
| Business dependency names, required tiers, domain rules, routes and models | Define them in the app's own contracts and tests |
| Infrastructure provisioning, secret delivery, deployment and promotion | Use infra2's published deployment interfaces and onboarding paths |
| Coding-agent rules and Skills | Edit shared rules and common skills in `cornerstone` (machine rules stay on the machine); edit repository `AGENTS.md` and `.agents/skills/` (mirrored to `.claude/skills/`) directly in each repository |

Reuse a released contract where it removes duplicate semantics. Keep compatibility
wrappers when an app's public API differs, and prove their behavior before replacement.
Do not move app policy into a common package merely to make directory trees look alike.
The SDK's installed-wheel smoke is an executable consumer example. Installation proof
must run outside the build checkout, including after that checkout is removed.

Reviewed snapshot and acceptance evidence live in
[Infra-019 (Archived)](../docs/project/archive/README.md#infra-019).

## Repository Skills (`.agents/skills/` & `.claude/skills/`)

Repo-owned operational skills live in `.agents/skills/<name>/SKILL.md` with byte-identical copies in `.claude/skills/<name>/SKILL.md` (enforced by `common/tests/test_skills_mirror_parity.py`) so both Codex/Antigravity and Claude Code load them identically. Cross-repo shared rules, collaboration procedures, and flow skills live in `cornerstone` (`docs/ssot/core.harness.md` §5.1).

## Ownership Boundary

The harness owns coordination metadata, not cross-repository source coupling. Production
identities remain independent: infra2 release tag, infra2-sdk SemVer, and application
image ref or digest. See
[Harness Control Plane SSOT](../docs/ssot/core.harness.md).
