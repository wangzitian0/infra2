"""Data types, constants, and environment accessors for the merge gate."""

from __future__ import annotations

import posixpath
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from common.deploy.yaml_text import safe_load_text  # noqa: F401 - used by common.gate.inventory

ROOT = Path(__file__).resolve().parent.parent.parent
ABSENT = "ABSENT"
DEFAULT_REPO = "wangzitian0/infra2"

QUIET_MINUTES = 12
# Event policy: after the review of the head (or its independent verification comment),
# not after the push (#1075).
SETTLE_SECONDS = 60
COPILOT_BOT_ID = "BOT_kgDOCnlnWA"
AUTOMATED_REVIEWERS = frozenset({"copilot-pull-request-reviewer"})

RULE_TEXT_FILES = ("AGENTS.md", "docs/ssot/ops.merge-gate.md")

SEVERITY_WEIGHTS = {"high": 1.0, "middle": 0.5, "medium": 0.5, "low": 0.25}
UNLABELLED_SEVERITY_WEIGHT = SEVERITY_WEIGHTS["middle"]
BLOCKING_SEVERITY_TOTAL = 1.0

WORKFLOW_PREFIX = ".github/workflows/"
WORKFLOW_DIR = ROOT / ".github" / "workflows"

DEPLOY_TRIGGERING_GLOBS = (
    "bootstrap/06.iac_runner/*",
    "bootstrap/06.iac_runner/**/*",
    "scripts/deploy_iac_runner_bootstrap.sh",
    ".github/workflows/deploy.yml",
)

NON_PROD_DEPLOY_WORKFLOWS = frozenset({"ops-checks.yml", "watchdog.yml"})

DEPLOY_MARKERS = (
    "deploy_v2",
    "wrangler deploy",
    "iac_runner",
    "repository_dispatch",
    "invoke fr-observability",
    "terraform apply",
)

MERGE_STATES_OK = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE", "BEHIND"})
GREEN_BUCKETS = frozenset({"pass", "skipping"})
GREEN_STATES = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
MAX_REVIEW_THREADS = 100
MAX_THREAD_COMMENTS = 20
MAX_PR_COMMENTS = 100  # newest PR conversation comments read for verification
NO_CHECKS_REPORTED = "no checks reported"
GH_TIMEOUT_S = 200
BLOCKING_CLOSING_ISSUE_LABELS = frozenset({"needs-prod-proof", "prod-pending"})

Runner = Callable[[Sequence[str]], str]


# The module whose attributes tests monkeypatch; `tools/pr_merge_gate.py` is its CLI.
GATE_MODULE = "common.gate.pr_merge_gate"


def _gate_path(attr: str, default: Path) -> Path:
    """Resolve a path attribute on the gate module when monkeypatched in tests."""
    gate_mod = sys.modules.get(GATE_MODULE)
    if gate_mod and hasattr(gate_mod, attr):
        return Path(getattr(gate_mod, attr))
    return default


def _get_root() -> Path:
    """Dynamic resolver for repository root, honoring test monkeypatches on the gate module."""
    return _gate_path("ROOT", ROOT)


def _get_workflow_dir() -> Path:
    """Dynamic resolver for workflow directory, honoring test monkeypatches."""
    return _gate_path("WORKFLOW_DIR", WORKFLOW_DIR)


def _get_yaml():
    """Dynamic resolver for yaml parser, honoring test monkeypatches."""
    gate_mod = sys.modules.get(GATE_MODULE)
    if gate_mod and hasattr(gate_mod, "yaml"):
        return gate_mod.yaml
    import yaml

    return yaml


def _get_subprocess():
    """Dynamic resolver for subprocess module, honoring test monkeypatches."""
    gate_mod = sys.modules.get(GATE_MODULE)
    if gate_mod and hasattr(gate_mod, "subprocess"):
        return gate_mod.subprocess
    return subprocess


def _repo_slug(repo: str) -> str:
    """Normalize 'owner/name' or git remote URL into 'owner/name'."""
    repo = repo.removesuffix(".git").strip()
    if "/" in repo:
        parts = repo.split("/")
        return f"{parts[-2]}/{parts[-1]}"
    return repo


def _is_local_root_repo(repo: str) -> bool:
    """True when `repo` is the repository rooted at `ROOT` (infra2)."""
    return _repo_slug(repo).lower() == _repo_slug(DEFAULT_REPO).lower()


def _normalized_path(path: str) -> str:
    """A repository path in one comparable form (#1138): white space stripped, `/`
    separators, no `.`, `..` or empty parts, no leading `./` or `/`, and case folded.
    The gate host's disk does not tell `Tools/x.py` from `tools/x.py`."""
    text = path.strip().replace("\\", "/")
    if not text:
        return ""
    normal = posixpath.normpath(text).lstrip("/")
    return "" if normal == "." else normal.casefold()


def _as_list(value: object) -> list[str]:
    """A YAML field that accepts a string or a list, read as a list either way."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


@dataclass(frozen=True)
class HeadFacts:
    number: int
    state: str
    draft: bool
    base: str
    head_sha: str
    files: tuple[str, ...]
    last_push_at: float | None  # epoch seconds of the newest commit on the head
    checks: tuple[tuple[str, str], ...]  # (name, gh bucket or state)
    unresolved_threads: int
    unresolved_weight: float = 0.0
    review_threads_total: int = 0
    repo: str = DEFAULT_REPO
    node_id: str = ""
    mergeable: str = ""
    merge_state: str = ""
    base_changed_files: tuple[str, ...] = ()
    first_behind_at: float | None = None
    proven_tighter: tuple[str, ...] = ()
    rule_drift: tuple[str, ...] = ()
    changed_files: int = 0
    review_decision: str = ""
    absent_fields: tuple[str, ...] = ()
    reviews: tuple[tuple[str, str, float], ...] = ()
    body: str = ""
    author: tuple[str, str] = ("", "")  # (GraphQL __typename, login); empty if unread
    # PR conversation comments: (body, epoch of the current text, i.e. the last edit
    # or else the creation). Empty when the list is missing or unreadable.
    comments: tuple[tuple[str, float], ...] = ()
    # Production lock (#1138). None: not read. (): the lock holds and the head's
    # workflows satisfy the production contract. Otherwise one reason per failure.
    lock_failures: tuple[str, ...] | None = None
    # Tree SHA of the current head and tree SHAs approved before a mechanical rebase (#924).
    head_tree_sha: str = ""
    approved_tree_shas: tuple[str, ...] = ()
    # Closing-issue labels and read error (#1545): fail closed when labels are unread.
    closing_issue_labels: tuple[tuple[int, tuple[str, ...]], ...] = ()
    closing_issue_read_error: str = ""
    # Active production promotion runs (#2566): (run id, tag, status). Read only for an
    # open PR of this repository that edits a workflow or release code. None: not read.
    production_runs: tuple[tuple[int, str, str], ...] | None = None
    production_queue_error: str = ""

    def reviews_on_head(self) -> tuple[tuple[str, str, float], ...]:
        return tuple(r for r in self.reviews if r[1] == self.head_sha)


# Exit codes (#740, #1340). A caller acts on the code and outcome, never on the prose:
# 1 means waiting will fix it, 2 means owner approval is required (production paths only),
# 3 means independent review or action is required, 4 means this run could not judge the PR.
EXIT_READY, EXIT_WAIT, EXIT_OWNER, EXIT_REVIEW, EXIT_ACTION, EXIT_UNEVALUABLE = (
    0,
    1,
    2,
    3,
    3,
    4,
)
OUTCOMES = {
    EXIT_READY: "ready",
    EXIT_WAIT: "wait",
    EXIT_OWNER: "owner",
    EXIT_ACTION: "action",
    EXIT_UNEVALUABLE: "unevaluable",
}

# Reason kinds. "wait" is the default: time alone can clear it.
WAIT, REVIEW, OWNER, ACT, UNEVALUABLE = (
    "wait",
    "review_required",
    "owner",
    "act",
    "unevaluable",
)
REASON_KINDS = (WAIT, REVIEW, OWNER, ACT, UNEVALUABLE)


class Reasons(list):
    """The reason list, with the kind of each reason kept beside it."""

    def __init__(self) -> None:
        super().__init__()
        self.kinds: list[str] = []

    def append(self, text: str, kind: str = WAIT) -> None:  # type: ignore[override]
        super().append(text)
        self.kinds.append(kind)


@dataclass
class Verdict:
    ready: bool
    owner_required: bool
    reasons: list[str] = field(default_factory=list)
    quiet_remaining_seconds: int = 0
    action_required: bool = False
    unevaluable: bool = False
    review_required: bool = False
    # Runs that hold this PR (#2566); `--wait` polls them less often than a check.
    production_run_ids: tuple[int, ...] = ()

    @property
    def exit_code(self) -> int:
        """Return exit code in priority order: ready, unevaluable, owner, review, action, wait."""
        if self.ready:
            return EXIT_READY
        if self.unevaluable:
            return EXIT_UNEVALUABLE
        if self.owner_required:
            return EXIT_OWNER
        if self.review_required:
            return EXIT_REVIEW
        if self.action_required:
            return EXIT_ACTION
        return EXIT_WAIT

    @property
    def outcome(self) -> str:
        """Return outcome label for the verdict."""
        if self.ready:
            return "ready"
        if self.unevaluable:
            return "unevaluable"
        if self.owner_required:
            return "owner"
        if self.review_required:
            return "review_required"
        return OUTCOMES[self.exit_code]
