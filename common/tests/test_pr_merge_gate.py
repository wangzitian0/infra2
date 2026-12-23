"""tools/pr_merge_gate: the standing merge authority as a check."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.gate.evaluator import _opened_by_bot
from common.gate.inventory import _required_check_workflows
from common.gate.types import _normalized_path
from common.gate import pr_merge_gate as gate

ROOT = Path(__file__).resolve().parents[2]

NOW = 1_800_000_000.0


def _lru_cached_in_gate():
    """Every ``lru_cache``d function in the module, found rather than listed.

    The hand-written version named two and the module grew a third
    (``self_governing_files``, #787). Nothing noticed until an audit ran two
    tests in the order a developer would (`pytest <file>` alone): a test that
    monkeypatches ``gate.ROOT`` poisons that cache permanently, the protected
    set degrades to its fallback, and a later pull request that changes
    ``ci-gate-inventory.yaml`` -- a genuinely self-governing file -- comes back
    ``ready=True, owner_required=False``. The gate's own core invariant, gone,
    with every test still green in the default collection order.

    So the list is computed. A fourth cache cannot be missed.
    """
    return [
        value
        for value in vars(gate).values()
        if callable(value) and hasattr(value, "cache_clear")
    ]


@pytest.fixture(autouse=True)
def _clear_module_caches():
    """Every filesystem read in the gate is ``lru_cache``d and takes no
    arguments, so a test that monkeypatches ``yaml``, ``ROOT`` or
    ``WORKFLOW_DIR`` poisons them for the rest of the session.

    Per-test ``finally`` blocks were the first attempt and did not hold: a
    mutation audit found 2 of 120 shuffled orders failing with a 16-test blast
    radius because one test cleared one cache and not the other, and the fix
    for that immediately reintroduced it in a newly added test. Clearing all of
    them around every test removes the discipline requirement instead of
    restating it.
    """
    for cached in _lru_cached_in_gate():
        cached.cache_clear()
    yield
    for cached in _lru_cached_in_gate():
        cached.cache_clear()


def test_every_cached_read_is_cleared_between_tests():
    """The fixture above must find them, not have them listed. A third cache
    was added and the two-name list did not notice; this asserts the discovery
    works and that there is more than one to find."""
    found = {c.__name__ for c in _lru_cached_in_gate()}
    assert {
        "_declared_deploy_globs",
        "_required_checks",
        "self_governing_files",
    } <= found, found


def _facts(**overrides) -> gate.HeadFacts:
    base = dict(
        number=704,
        state="OPEN",
        draft=False,
        base="main",
        head_sha="abcdef0123456789",
        files=("common/probe_specs.py",),
        last_push_at=NOW - 13 * 60,
        checks=tuple((name, "pass") for name in sorted(gate._required_checks()[0]))
        + (("Docs", "skipping"),),
        unresolved_threads=0,
        # A hand-built fact carries the queue read that `collect` makes (#2566).
        production_runs=(),
    )
    base.update(overrides)
    return gate.HeadFacts(**base)


def test_a_settled_green_head_is_mergeable():
    verdict = gate.evaluate(_facts(), now=NOW)
    assert verdict.ready and verdict.exit_code == 0 and verdict.reasons == []


def test_the_quiet_period_is_counted_from_the_last_push():
    # Non-self-governing files merge without quiet wait; self-governing files still wait.
    fast = gate.evaluate(_facts(last_push_at=NOW - 11 * 60), now=NOW)
    assert fast.ready and fast.exit_code == 0 and fast.quiet_remaining_seconds == 0

    verdict = gate.evaluate(
        _facts(
            files=("common/gate/evaluator.py",),
            proven_tighter=("common/gate/evaluator.py",),
            last_push_at=NOW - 11 * 60,
        ),
        now=NOW,
    )
    assert not verdict.ready and verdict.exit_code == 1
    assert verdict.quiet_remaining_seconds == 60
    assert "quiet period has 60s to run" in verdict.reasons[0]


def test_pending_checks_and_open_threads_are_not_yet_not_owner():
    # unresolved_weight, not the thread count: AGENTS.md weighs findings and
    # blocks at 1.0. Two unlabelled threads are 0.5 each, which is what this
    # case was always describing -- enough to block.
    verdict = gate.evaluate(
        _facts(
            checks=(("Tests", "pending"),), unresolved_threads=2, unresolved_weight=1.0
        ),
        now=NOW,
    )
    # Open threads need someone to act (#740): exit 3, still not the owner.
    assert verdict.exit_code == 3 and not verdict.owner_required
    assert "check(s) not green: Tests" in verdict.reasons
    assert any("weigh 1" in r for r in verdict.reasons)


def test_one_unlabelled_finding_no_longer_blocks_on_its_own():
    """The behaviour change this implementation introduces, stated outright.

    AGENTS.md has always said high=1.0 / middle=0.5 / low=0.25, unlabelled as
    middle, blocking at 1.0. The gate counted threads instead, so a single
    wording nit from a reviewer that labels nothing -- no automated reviewer
    does -- stalled a merge exactly as hard as a correctness defect. This is
    the rule the document already carried; the code has caught up to it.
    """
    verdict = gate.evaluate(
        _green(unresolved_threads=1, unresolved_weight=0.5), now=NOW
    )
    assert not any("weigh" in r for r in verdict.reasons), verdict.reasons


def test_one_high_finding_still_blocks_alone():
    """The other half: weighting must not make a real finding cheaper."""
    verdict = gate.evaluate(
        _green(unresolved_threads=1, unresolved_weight=1.0), now=NOW
    )
    assert any("weigh 1" in r for r in verdict.reasons)


@pytest.mark.parametrize(
    ("bodies", "expected"),
    (
        (["no label here"], gate.UNLABELLED_SEVERITY_WEIGHT),
        (["severity: low"], 0.25),
        (["Severity: HIGH"], 1.0),
        (["**severity: middle**"], 0.5),
        # The highest label in the thread wins: a reply downgrading its own nit
        # must not lower a `high` raised above it.
        (["severity: low", "on reflection severity: high"], 1.0),
        # Prose is not a label. Inferring from wording would make the verdict
        # depend on phrasing.
        (["this is a high severity problem"], gate.UNLABELLED_SEVERITY_WEIGHT),
    ),
)
def test_thread_weight_reads_only_explicit_labels(bodies, expected):
    assert gate.thread_weight(bodies) == expected


def test_the_deploy_triggering_globs_cover_every_push_triggered_deploy_workflow():
    import yaml

    workflows = ROOT / ".github/workflows"
    for name in (
        "deploy.yml",
        "apply-observability.yml",
        "deploy-cloudflare-watchdog.yml",
    ):
        workflow = yaml.safe_load((workflows / name).read_text(encoding="utf-8"))
        on = workflow.get("on", workflow.get(True))
        if "push" not in on:
            assert "workflow_dispatch" in on
            continue
        for pattern in on["push"]["paths"]:
            sample = pattern.replace("**", "sub/file").replace("*", "file")
            assert gate._deploy_triggering(sample), (name, pattern)


def test_a_fractional_second_inside_the_window_is_inside_the_window():
    verdict = gate.evaluate(
        _facts(
            files=("common/gate/evaluator.py",),
            proven_tighter=("common/gate/evaluator.py",),
            last_push_at=NOW - 12 * 60 + 0.4,
        ),
        now=NOW,
    )
    assert not verdict.ready and verdict.quiet_remaining_seconds == 1


def test_more_threads_than_were_read_is_not_a_clean_verdict():
    verdict = gate.evaluate(_facts(review_threads_total=150), now=NOW)
    assert not verdict.ready and "only the first 100 were read" in verdict.reasons[0]


def test_state_is_the_fallback_when_gh_reports_no_bucket():
    required = sorted(gate._required_checks()[0])
    # Required checks reported by `state` rather than `bucket`; the point of the
    # test is the fallback, so they must still be present.
    assert gate.evaluate(
        _facts(checks=tuple((name, "SUCCESS") for name in required)), now=NOW
    ).ready
    assert not gate.evaluate(_facts(checks=(("Tests", "FAILURE"),)), now=NOW).ready


def test_event_policy_waits_for_a_review_of_the_head_then_settles_briefly():
    head = "abcdef0123456789"
    sg = dict(
        files=("common/gate/evaluator.py",),
        proven_tighter=("common/gate/evaluator.py",),
    )
    unreviewed = gate.evaluate(
        _facts(head_sha=head, last_push_at=NOW - 60, **sg), now=NOW, policy="event"
    )
    assert (
        not unreviewed.ready
        and "no automated review on head abcdef0" in unreviewed.reasons[0]
    )

    stale = _facts(
        head_sha=head,
        last_push_at=NOW - 60,
        reviews=(("copilot-pull-request-reviewer", "0000000", NOW - 600),),
        **sg,
    )
    assert not gate.evaluate(
        stale, now=NOW, policy="event"
    ).ready  # reviewed an older head

    fresh = _facts(
        head_sha=head,
        last_push_at=NOW - 60,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 40),),
        **sg,
    )
    settling = gate.evaluate(fresh, now=NOW, policy="event")
    assert not settling.ready and settling.quiet_remaining_seconds == 20
    assert gate.evaluate(fresh, now=NOW + 20, policy="event").ready
    # a human review alone does not count as the automated pass the rule waits for
    human = _facts(head_sha=head, reviews=(("wangzitian0", head, NOW - 600),), **sg)
    assert not gate.evaluate(human, now=NOW, policy="event").ready
    with pytest.raises(ValueError):
        gate.evaluate(_facts(**sg), now=NOW, policy="vibes")


def test_either_takes_the_review_early_and_keeps_the_clock_as_the_bound():
    head = "abcdef0123456789"
    sg = dict(
        files=("common/gate/evaluator.py",),
        proven_tighter=("common/gate/evaluator.py",),
    )
    reviewed = _facts(
        head_sha=head,
        last_push_at=NOW - 60,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 200),),
        **sg,
    )
    assert gate.evaluate(reviewed, now=NOW, policy="either").ready  # 200 s after review
    unreviewed = _facts(head_sha=head, last_push_at=NOW - 11 * 60, **sg)
    pending = gate.evaluate(unreviewed, now=NOW, policy="either")
    assert not pending.ready and pending.quiet_remaining_seconds == 60
    assert (
        "no automated review" in pending.reasons[0]
        and "quiet period" in pending.reasons[0]
    )
    assert gate.evaluate(
        unreviewed, now=NOW + 60, policy="either"
    ).ready  # the clock bound


@pytest.mark.parametrize(
    "files",
    [
        ("harness/repos.yaml",),  # the release sync pull request
        ("common/gate/evaluator.py",),  # a file that waits in the settling window
    ],
)
def test_either_merges_an_app_authored_pr_without_review_after_the_quiet_period(files):
    """The release bot is a GitHub App, so its sync pull request is bot-authored (#1075).
    Under `either` it must not need a review or a verification comment to merge."""
    facts = _facts(
        files=files,
        proven_tighter=files,
        author=("Bot", "infra-flash"),
        last_push_at=NOW - 13 * 60,
    )
    assert _opened_by_bot(facts)
    verdict = gate.evaluate(facts, now=NOW, policy="either")
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_a_review_without_a_submission_time_is_not_a_submitted_review():
    head = "abcdef0123456789"
    unsubmitted = _facts(
        files=("common/gate/evaluator.py",),
        proven_tighter=("common/gate/evaluator.py",),
        head_sha=head,
        last_push_at=NOW - 60,
        reviews=(("copilot-pull-request-reviewer", head, 0.0),),
    )
    verdict = gate.evaluate(unsubmitted, now=NOW, policy="event")
    assert not verdict.ready and "no automated review on head" in verdict.reasons[0]
    assert not gate.evaluate(unsubmitted, now=NOW, policy="either").ready


def test_the_clock_policy_ignores_reviews():
    facts = _facts(
        files=("common/gate/evaluator.py",),
        proven_tighter=("common/gate/evaluator.py",),
        last_push_at=NOW - 60,
        reviews=(("copilot-pull-request-reviewer", "abcdef0123456789", NOW - 30),),
    )
    assert not gate.evaluate(facts, now=NOW).ready


def test_no_checks_yet_is_not_green():
    verdict = gate.evaluate(_facts(checks=()), now=NOW)
    assert not verdict.ready and "no checks reported yet" in verdict.reasons


class _Gh:
    """Canned gh answers; records a merge if asked."""

    def __init__(
        self,
        *,
        unresolved=0,
        states=("pass",),
        pushed_iso="2026-09-15T06:55:22Z",
        body="",
        files=("common/probe_specs.py",),
        lock="holds",
        state="OPEN",
    ):
        self.calls: list[list[str]] = []
        self.unresolved = unresolved
        self.states = states
        self.pushed_iso = pushed_iso
        self.body = body
        self.files = files
        self.lock = lock  # "holds", or "unreadable" for every lock read
        self.state = state

    def __call__(self, argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["pr", "view"]:
            return json.dumps(
                {
                    "number": 704,
                    "id": "PR_node",
                    "state": self.state,
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "feedfacefeedface",
                    "reviews": [
                        {
                            "author": {"login": "copilot-pull-request-reviewer"},
                            "commit": {"oid": "feedfacefeedface"},
                            "state": "COMMENTED",
                            "submittedAt": "2026-09-15T06:58:00Z",
                        }
                    ],
                    "files": [{"path": f} for f in self.files],
                    "changedFiles": len(self.files),
                    "mergeable": getattr(self, "mergeable", "MERGEABLE"),
                    "mergeStateStatus": getattr(self, "merge_state", "CLEAN"),
                    "body": self.body,
                    "commits": [
                        {"oid": "0" * 40, "committedDate": "2026-09-15T06:40:00Z"},
                        {"oid": "feedfacefeedface", "committedDate": self.pushed_iso},
                    ],
                }
            )
        if argv[:2] == ["pr", "checks"]:
            # gh's real shape (read live 2026-09-15): `state` is SUCCESS/SKIPPED/…,
            # `bucket` is pass/fail/pending/skipping; there is no `conclusion` field,
            # and `pr view --json files,commits` returns flat arrays.
            # The required gates are emitted green as background, so a case can
            # vary `states` to exercise one condition without tripping the
            # separate "a required check never reported" rule.
            return json.dumps(
                [
                    {"name": name, "state": "COMPLETED", "bucket": "pass"}
                    for name in sorted(gate._required_checks()[0])
                ]
                + [
                    {"name": f"c{i}", "state": "COMPLETED", "bucket": s}
                    for i, s in enumerate(self.states)
                ]
            )
        if argv[:2] == ["api", "graphql"] and "requestReviews" in argv[3]:
            self.review_requests = getattr(self, "review_requests", 0) + 1
            return json.dumps(
                {"data": {"requestReviews": {"pullRequest": {"number": 704}}}}
            )
        if argv[:2] == ["api", "graphql"]:
            nodes = [{"isResolved": False}] * self.unresolved + [{"isResolved": True}]
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "totalCount": len(nodes),
                                    "nodes": nodes,
                                }
                            }
                        }
                    }
                }
            )
        if argv[:1] == ["api"] and "/compare/" in argv[1]:
            # Files the base has changed since the head diverged. Defaults to
            # none so existing cases keep their meaning; a case that wants the
            # stale-green path sets `base_changed`.
            return json.dumps({"files": list(getattr(self, "base_changed", ()))})
        if argv[:2] == ["pr", "merge"]:
            return ""
        if argv[:1] == ["api"] and "/actions/workflows/" in argv[1]:
            return self._queue_answer(argv[1])
        if argv[:1] == ["api"] and (
            "/environments/" in argv[-1] or "/contents/" in argv[-1]
        ):
            return self._lock_answer(argv[-1])
        raise AssertionError(argv)

    # The runs of reconcile-iac-inputs.yml (#2566). A case sets `prod_runs` to raw
    # GitHub run objects, or `queue = "unreadable"`; `queue_reads` counts the calls.
    prod_runs: tuple = ()
    queue = "readable"
    queue_reads = 0

    def _queue_answer(self, endpoint: str) -> str:
        assert "/reconcile-iac-inputs.yml/runs?status=" in endpoint, endpoint
        self.queue_reads += 1
        if self.queue == "unreadable":
            raise RuntimeError(f"gh api {endpoint}: HTTP 502")
        status = endpoint.split("status=")[1].split("&")[0]
        return json.dumps(
            {"workflow_runs": [r for r in self.prod_runs if r["status"] == status]}
        )

    def _lock_answer(self, path: str) -> str:
        """The production lock as GitHub showed it on 2026-10-08, and the head's
        workflows as this checkout has them (#1138)."""
        if self.lock == "unreadable":
            raise RuntimeError(f"gh api {path}: HTTP 502")
        if path.endswith("/deployment-branch-policies?per_page=100"):
            return json.dumps(
                {
                    "total_count": 2,
                    "branch_policies": [
                        {"name": "main", "type": "branch"},
                        {"name": "v*", "type": "tag"},
                    ],
                }
            )
        if path.endswith("/environments/production"):
            return json.dumps(
                {
                    "can_admins_bypass": False,
                    "protection_rules": [
                        {"type": "required_reviewers", "reviewers": [{"type": "User"}]}
                    ],
                    "deployment_branch_policy": {"custom_branch_policies": True},
                }
            )
        workflows = ROOT / ".github" / "workflows"
        if "/contents/.github/workflows?ref=" in path:
            return json.dumps(
                [{"name": f.name, "type": "file"} for f in workflows.glob("*.y*ml")]
            )
        # Any other contents read (a workflow file, or the base and head of a file
        # with a direction proof) answers with this checkout's copy.
        rel = path.split("/contents/", 1)[1].split("?", 1)[0]
        return (ROOT / rel).read_text(encoding="utf-8")


def test_collect_reads_the_newest_commit_as_the_last_push():
    facts = gate.collect(704, gh=_Gh())
    assert facts.head_sha == "feedfacefeedface"
    # A known epoch, not _epoch() on both sides -- that tautology survived
    # mutating _epoch to return a constant 42.0.
    assert facts.last_push_at == 1789455322.0
    assert ("c0", "pass") in facts.checks and facts.unresolved_threads == 0
    # Pinned literally, not compared against _required_checks(): the fixture
    # builds its checks FROM that call, so asserting equality made whatever it
    # returned definitionally correct. Mutating it to {"Totally Made Up Gate"}
    # killed no tests.
    assert sorted(gate._required_checks()[0]) == [
        "Lint Python Code",
        "Test 1Password Healthcheck",
        "Test Deployer Hash Logic",
        "Validate Compose Files",
        "Validate Deployer Classes",
        "Validate Vault Agent Config",
        "Validate Workspace Harness",
    ]


def test_collect_reads_the_pr_body_for_the_owner_instruction_citation():
    facts = gate.collect(704, gh=_Gh(body="## Owner instruction\n\n> 引用测试"))
    assert facts.body == "## Owner instruction\n\n> 引用测试"


def test_collect_defaults_a_missing_body_to_empty_not_none():
    # gh returns null, not an absent key, for an empty PR description. `HeadFacts.body`
    # is read by a regex, so it must be a str even when GitHub gave nothing back.
    facts = gate.collect(704, gh=_Gh(body=None))
    assert facts.body == ""
    assert facts.review_threads_total == 1
    assert facts.node_id == "PR_node"
    assert facts.reviews_on_head()[0][0] == "copilot-pull-request-reviewer"


def test_request_review_asks_copilot_only_when_the_head_is_unreviewed(capsys):
    class _Unreviewed(_Gh):
        def __call__(self, argv):
            if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
                # A clean checkout: every rule file matches the base branch.
                return _tree_payload()
            out = super().__call__(argv)
            if list(argv)[:2] == ["pr", "view"]:
                doc = json.loads(out)
                doc["reviews"] = []
                return json.dumps(doc)
            return out

    gh = _Unreviewed(files=("common/gate/evaluator.py",))
    assert (
        gate.main(
            [
                "704",
                "--repo",
                "wangzitian0/truealpha",
                "--policy",
                "event",
                "--request-review",
            ],
            gh=gh,
            now=lambda: NOW,
        )
        == 1
    )
    assert gh.review_requests == 1
    assert "no automated review on head" in capsys.readouterr().out
    reviewed = _Gh(files=("common/gate/evaluator.py",))
    gate.main(
        [
            "704",
            "--repo",
            "wangzitian0/truealpha",
            "--policy",
            "event",
            "--request-review",
        ],
        gh=reviewed,
        now=lambda: NOW,
    )
    assert getattr(reviewed, "review_requests", 0) == 0


def test_main_merges_only_a_ready_head_and_pins_the_head_commit(capsys):
    gh = _Gh(files=("common/gate/evaluator.py",))
    ready_at = gate._epoch("2026-09-15T06:55:22Z") + 12 * 60
    assert (
        gate.main(
            ["704", "--repo", "wangzitian0/truealpha", "--merge"],
            gh=gh,
            now=lambda: ready_at - 1,
        )
        == 1
    )
    assert not any(c[:2] == ["pr", "merge"] for c in gh.calls)
    assert "quiet period has 1s to run" in capsys.readouterr().out

    assert (
        gate.main(
            ["704", "--repo", "wangzitian0/truealpha", "--merge"],
            gh=gh,
            now=lambda: ready_at,
        )
        == 0
    )
    merge = next(c for c in gh.calls if c[:2] == ["pr", "merge"])
    assert merge[merge.index("--match-head-commit") + 1] == "feedfacefeedface"
    assert "merged #704 at feedfac" in capsys.readouterr().out


def test_main_json_reports_the_owner_gate(capsys):
    class _Protected(_Gh):
        def __call__(self, argv):
            if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
                # A clean checkout: every rule file matches the base branch.
                return _tree_payload()
            out = super().__call__(argv)
            if list(argv)[:2] == ["pr", "view"]:
                doc = json.loads(out)
                doc["files"].append({"path": "AGENTS.md"})
                return json.dumps(doc)
            return out

    assert gate.main(["704", "--json"], gh=_Protected(), now=lambda: NOW) == 3
    doc = json.loads(capsys.readouterr().out)
    assert (
        doc["review_required"] and not doc["owner_required"] and doc["ready"] is False
    )
    assert doc["outcome"] == "review_required" and doc["exit_code"] == 3

    assert (
        gate.main(
            ["704", "--json"],
            gh=_Gh(files=("tools/host_hygiene_schedule.py",)),
            now=lambda: NOW,
        )
        == 2
    )
    owner_doc = json.loads(capsys.readouterr().out)
    assert owner_doc["owner_required"] and not owner_doc["review_required"]
    assert owner_doc["outcome"] == "owner" and owner_doc["ready"] is False


def test_a_failing_gh_call_is_an_error_not_a_verdict():
    def boom(argv):
        raise RuntimeError("gh pr view: not found")

    with pytest.raises(RuntimeError, match="not found"):
        gate.collect(999, gh=boom)


class _NoChecksYet(_Gh):
    """gh before the first check registers: `pr checks` exits 1 with no JSON."""

    def __init__(self, error="no checks reported on the 'harness/x' branch", **kw):
        super().__init__(**kw)
        self.error = error

    def __call__(self, argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        if list(argv)[:2] == ["pr", "checks"]:
            self.calls.append(list(argv))
            raise RuntimeError(f"gh {' '.join(argv)}: {self.error}")
        return super().__call__(argv)


def test_no_checks_reported_by_gh_is_zero_checks_not_a_crash(capsys):
    facts = gate.collect(704, gh=_NoChecksYet())
    assert facts.checks == ()
    ready_at = gate._epoch("2026-09-15T06:55:22Z") + 12 * 60
    # Before the fix this raised (a traceback, also exit 1) and the reason never printed.
    assert gate.main(["704"], gh=_NoChecksYet(), now=lambda: ready_at) == 1
    assert "no checks reported yet" in capsys.readouterr().out


def test_any_other_checks_failure_still_raises():
    with pytest.raises(RuntimeError, match="HTTP 502"):
        gate.collect(704, gh=_NoChecksYet(error="HTTP 502: Bad Gateway"))


# --- GitHub's own merge computation ------------------------------------------
#
# These exist because a real CONFLICTING pull request (infra2#758) reached
# `evaluate` and came back reported only as "2 review thread(s) unresolved".
# The gate had never asked GitHub whether the branch merges, while its green
# verdict printed the word "mergeable" regardless. AGENTS.md's 合流真源唯一
# names three things -- right base, `mergeable`, no conflict -- and only the
# first was checked.


def test_a_conflicting_head_is_blocked_and_says_so():
    verdict = gate.evaluate(_facts(mergeable="CONFLICTING"), now=NOW)
    assert not verdict.ready
    assert any("CONFLICTING" in r for r in verdict.reasons)
    # It must not be reported as an owner decision: a rebase fixes it.
    assert not verdict.owner_required


def test_unknown_mergeable_asks_for_a_re_poll_rather_than_assuming_clean():
    verdict = gate.evaluate(_facts(mergeable="UNKNOWN"), now=NOW)
    assert not verdict.ready
    reason = next(r for r in verdict.reasons if "UNKNOWN" in r)
    assert "re-run" in reason


def test_a_dirty_merge_state_blocks_even_when_mergeable_is_unset():
    verdict = gate.evaluate(_facts(merge_state="DIRTY"), now=NOW)
    assert not verdict.ready
    assert any("mergeStateStatus is DIRTY" in r for r in verdict.reasons)


def test_a_hand_built_fact_without_merge_fields_is_not_invented_as_a_blocker():
    # "" is reserved for a HeadFacts constructed by hand, where the field was
    # never requested and so nothing was lost. collect() never produces it.
    assert gate.evaluate(_facts(mergeable="", merge_state=""), now=NOW).ready


def test_a_field_gh_was_asked_for_and_did_not_return_blocks():
    # This test replaces one that asserted the opposite and was wrong. The
    # earlier reasoning -- "absence of evidence is not a conflict" -- does not
    # hold for a field collect() always requests: losing it silently loses the
    # only check that catches a conflicting branch. Probed before fixing:
    # collect() with mergeable omitted from gh's output returned ready=True
    # with an empty reasons list.
    for field in ("mergeable", "merge_state"):
        verdict = gate.evaluate(_facts(**{field: gate.ABSENT}), now=NOW)
        assert not verdict.ready, field
        assert any("gh did not return" in r for r in verdict.reasons), field


def test_collect_marks_an_omitted_field_absent_rather_than_empty():
    def fake(argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        if argv[:2] == ["pr", "view"]:
            return json.dumps(
                {
                    "number": 1,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "f" * 40,
                    "files": [],
                    "commits": [],
                    "reviews": [],
                    "id": "X",
                }  # mergeable / mergeStateStatus deliberately omitted
            )
        if argv[:2] == ["pr", "checks"]:
            return "[]"
        if argv[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {"totalCount": 0, "nodes": []}
                            }
                        }
                    }
                }
            )
        if argv[:1] == ["api"]:
            return json.dumps({"files": []})
        raise AssertionError(argv)

    facts = gate.collect(1, gh=fake)
    assert facts.mergeable == gate.ABSENT
    assert facts.merge_state == gate.ABSENT


# --- stale green --------------------------------------------------------------
#
# A green check proves the tree it ran on. finance_report's AGENTS.md states the
# hazard for the adjacent field: mergeStateStatus "can flip from CLEAN to
# DIRTY/BEHIND the instant a sibling PR merges to main". The checks do not flip;
# they simply never re-run, and stay green about a tree that no longer exists.


def test_green_against_a_base_that_rewrote_this_prs_files_is_not_ready():
    verdict = gate.evaluate(
        _facts(base_changed_files=("common/probe_specs.py", "docs/unrelated.md")),
        now=NOW,
    )
    assert not verdict.ready
    reason = next(r for r in verdict.reasons if "green against a base" in r)
    assert "common/probe_specs.py" in reason
    assert "docs/unrelated.md" not in reason  # only the overlap is the problem
    assert "1 of" in reason


def test_a_base_that_changed_other_files_leaves_the_head_ready():
    assert gate.evaluate(
        _facts(base_changed_files=("docs/unrelated.md",)), now=NOW
    ).ready


def test_behind_within_24h_merges_without_rebase_and_over_24h_blocks():
    # Conflict-free BEHIND within 24h (even if base touched an overlapping file) is ready;
    # post-merge CI on main validates the integrated tree.
    fresh = gate.evaluate(
        _facts(
            merge_state="BEHIND",
            first_behind_at=NOW - 3600,
            base_changed_files=("common/probe_specs.py",),
        ),
        now=NOW,
    )
    assert fresh.ready, fresh.reasons

    # Over 24h behind fails closed unless MERGEABLE, full file list, and strictly disjoint.
    stale_behind = gate.evaluate(
        _facts(
            merge_state="BEHIND",
            first_behind_at=NOW - 86401,
        ),
        now=NOW,
    )
    assert not stale_behind.ready and stale_behind.exit_code == 3
    assert any("24h conflict-free window" in r for r in stale_behind.reasons)

    # Disjoint + MERGEABLE + complete file list passes even > 24h behind (#2187).
    disjoint_stale = gate.evaluate(
        _facts(
            mergeable="MERGEABLE",
            merge_state="BEHIND",
            first_behind_at=NOW - 86401,
            base_changed_files=("docs/unrelated.md",),
        ),
        now=NOW,
    )
    assert disjoint_stale.ready, disjoint_stale.reasons

    # Overlapping base edits over 24h still fail closed even when MERGEABLE.
    overlap_stale = gate.evaluate(
        _facts(
            mergeable="MERGEABLE",
            merge_state="BEHIND",
            first_behind_at=NOW - 86401,
            base_changed_files=("common/probe_specs.py",),
        ),
        now=NOW,
    )
    assert not overlap_stale.ready and overlap_stale.exit_code == 3
    assert any("24h conflict-free window" in r for r in overlap_stale.reasons)

    # BEHIND with unreadable divergence timestamp fails closed with ACT.
    unverified_behind = gate.evaluate(
        _facts(merge_state="BEHIND", first_behind_at=None),
        now=NOW,
    )
    assert not unverified_behind.ready and unverified_behind.exit_code == 3
    assert any(
        "divergence timestamp could not be verified" in r
        for r in unverified_behind.reasons
    )

    # CONFLICTING always blocks even when within 24h.
    conflicting = gate.evaluate(
        _facts(
            mergeable="CONFLICTING",
            merge_state="BEHIND",
            first_behind_at=NOW - 60,
        ),
        now=NOW,
    )
    assert not conflicting.ready and conflicting.exit_code == 3


def test_stale_green_is_not_reported_on_top_of_a_failing_check():
    # Naming both would send the caller to update a branch whose checks are red
    # anyway; the failure is the thing to fix first.
    verdict = gate.evaluate(
        _facts(
            checks=(("Lint", "fail"),),
            base_changed_files=("common/probe_specs.py",),
        ),
        now=NOW,
    )
    assert not verdict.ready
    assert not any("green against a base" in r for r in verdict.reasons)


def test_an_unreadable_comparison_raises_no_concern(monkeypatch):
    # Best-effort by construction: the compare call is an extra round trip that
    # must never be able to manufacture a blocker it cannot substantiate.
    def boom(argv):
        raise RuntimeError("gh: API rate limit exceeded")

    assert gate._base_changed_files("o/r", "deadbeef", "main", gh=boom) == ()
    assert gate._base_changed_files("o/r", "", "main") == ()


def test_a_merged_head_is_not_re_litigated_on_questions_that_have_no_answer():
    # GitHub stops computing a test merge once a PR closes, so every merged head
    # reports mergeable=UNKNOWN. Reporting that turned a one-line "not OPEN"
    # verdict into four lines about a question that no longer has an answer --
    # observed on infra2#763 minutes after it merged.
    verdict = gate.evaluate(
        _facts(
            state="MERGED",
            mergeable="UNKNOWN",
            merge_state="UNKNOWN",
            base_changed_files=("common/probe_specs.py",),
        ),
        now=NOW,
    )
    assert not verdict.ready
    assert verdict.reasons == ["pull request is MERGED, not OPEN"]


def test_an_unknown_merge_state_is_transient_not_a_conflict():
    # Same cause as mergeable=UNKNOWN: GitHub is still computing the test merge.
    # "not CLEAN" read like a settled conflict and sent the caller to rebase.
    verdict = gate.evaluate(_facts(merge_state="UNKNOWN"), now=NOW)
    assert not verdict.ready
    reason = next(r for r in verdict.reasons if "mergeStateStatus" in r)
    assert "re-run in a moment" in reason
    assert "not CLEAN" not in reason


def test_a_closed_pr_costs_no_comparison_round_trip():
    calls: list[list[str]] = []

    def fake(argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        calls.append(argv)
        if argv[:2] == ["pr", "view"]:
            return json.dumps(
                {
                    "number": 704,
                    "state": "MERGED",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "feedfacefeedface",
                    "files": [],
                    "commits": [],
                    "reviews": [],
                    "id": "PR_x",
                    "mergeable": "UNKNOWN",
                    "mergeStateStatus": "UNKNOWN",
                }
            )
        if argv[:2] == ["pr", "checks"]:
            return "[]"
        if argv[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {"totalCount": 0, "nodes": []}
                            }
                        }
                    }
                }
            )
        raise AssertionError(argv)

    facts = gate.collect(704, gh=fake)
    assert facts.base_changed_files == ()
    assert not any("/compare/" in a for call in calls for a in call)


# --- deploy-triggering paths, derived ----------------------------------------


def test_a_prod_reaching_deploy_needs_the_owner_and_a_canary_does_not():
    # Owner approval is scoped by environment (owner, 2026-09-21): staging, the
    # reserved pr-0 canary slot and the report-branch-main preview are the
    # agent's to merge; prod is not. apply-observability is folded into the tag
    # release train (#1416) with no on.push trigger, so merging observability
    # files does not trigger a deploy on merge.
    assert not gate._deploy_triggering("common/alerting/signoz.py")
    # deploy.yml is in the written list, which reports "on merge" -- it has no
    # workflow to cite because the merge itself is the trigger.
    assert gate._deploy_triggering(".github/workflows/deploy.yml") == "on merge"
    assert not gate._deploy_triggering("tools/deploy_v2.py")
    assert not gate._deploy_triggering(".github/workflows/ops-checks.yml")


def test_ordinary_paths_are_still_not_deploy_triggering():
    # Derivation must not swallow the repository whole: over-blocking would
    # send every PR to the owner and make the signal worthless.
    assert not gate._deploy_triggering("tools/harness.py")
    assert not gate._deploy_triggering("tools/README.md")
    assert not gate._deploy_triggering("common/tests/test_pr_merge_gate.py")


def test_the_written_globs_survive_derivation():
    # These have no workflow path filter to be derived from -- a runner rebuild
    # and a bootstrap self-update are in the written DEPLOY_TRIGGERING_GLOBS list.
    assert gate._deploy_triggering("bootstrap/06.iac_runner/main.tf")
    assert gate._deploy_triggering("scripts/deploy_iac_runner_bootstrap.sh")
    assert not gate._deploy_triggering("cloudflare/infra-watchdog/src/index.ts")


def test_a_deploy_triggering_path_routes_to_the_owner():
    # bootstrap/06.iac_runner/main.tf is in DEPLOY_TRIGGERING_GLOBS, whereas
    # tools/deploy_v2.py only starts the reserved-slot canary.
    verdict = gate.evaluate(_facts(files=("bootstrap/06.iac_runner/main.tf",)), now=NOW)
    assert not verdict.ready
    assert verdict.owner_required
    assert any("trigger a deploy" in r for r in verdict.reasons)


def test_a_missing_workflow_directory_is_a_broken_read_not_an_empty_repo(monkeypatch):
    # Replaces a test that asserted ((), True) here AND that tools/deploy_v2.py
    # was not deploy-triggering -- it ratified the silent loss of every derived
    # deploy path. Path.glob swallows scandir errors, so a missing directory is
    # indistinguishable from an empty one by its result and the OSError branch
    # never fires; existence has to be asked directly.
    gate._declared_deploy_globs.cache_clear()
    monkeypatch.setattr(gate, "WORKFLOW_DIR", gate.ROOT / "does-not-exist")
    try:
        assert gate._declared_deploy_globs() == ((), False)
        assert gate._deploy_triggering("bootstrap/06.iac_runner/main.tf")
        verdict = gate.evaluate(_facts(), now=NOW)
        assert not verdict.ready
        assert any("cannot read .github/workflows" in r for r in verdict.reasons)
    finally:
        gate._declared_deploy_globs.cache_clear()
        gate._required_checks.cache_clear()


def test_the_deploy_reason_names_the_workflow_that_fires(tmp_path, monkeypatch):
    # "tools/deploy_v2.py triggers a deploy" makes an owner go and find out
    # which one. Naming it makes the line a judgement they can act on.
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "apply-observability.yml").write_text(
        'on:\n  push:\n    branches: ["main"]\n    paths: ["common/alerting/**"]\n'
        "jobs:\n  apply:\n    steps:\n      - run: invoke fr-observability.shared.apply-alerts\n",
        encoding="utf-8",
    )
    gate._declared_deploy_globs.cache_clear()
    monkeypatch.setattr(gate, "WORKFLOW_DIR", wf_dir)
    try:
        verdict = gate.evaluate(_facts(files=("common/alerting/signoz.py",)), now=NOW)
        reason = next(r for r in verdict.reasons if "trigger a deploy" in r)
        assert "apply-observability.yml" in reason
        assert "common/alerting/signoz.py" in reason
    finally:
        gate._declared_deploy_globs.cache_clear()


def test_a_merge_triggered_path_needs_no_workflow_to_name():
    # bootstrap/06.iac_runner has no workflow path filter -- the merge itself
    # rebuilds the runner -- so there is nothing to cite and the reason says so
    # by omission rather than by inventing a source.
    verdict = gate.evaluate(_facts(files=("bootstrap/06.iac_runner/main.tf",)), now=NOW)
    reason = next(r for r in verdict.reasons if "trigger a deploy" in r)
    assert " via " not in reason


def test_the_observability_apply_is_deploy_triggering(tmp_path, monkeypatch):
    # apply-observability.yml in the live tree no longer has on.push (#1416), so
    # observability files do not trigger a deploy on merge; if a workflow does
    # declare on.push with an observability marker, _deploy_triggering derives it.
    gate._declared_deploy_globs.cache_clear()
    assert not gate._deploy_triggering(
        "finance_report/finance_report/observability/x.yaml"
    )
    assert not gate._deploy_triggering("common/alerting/signoz.py")

    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "apply-observability.yml").write_text(
        "on:\n  push:\n    branches: [main]\n    paths:\n"
        '      - "finance_report/finance_report/observability/**"\n'
        '      - "common/alerting/**"\n'
        "jobs:\n  apply:\n    steps:\n      - run: invoke fr-observability.shared.apply-alerts\n",
        encoding="utf-8",
    )
    gate._declared_deploy_globs.cache_clear()
    monkeypatch.setattr(gate, "WORKFLOW_DIR", wf_dir)
    try:
        assert (
            gate._deploy_triggering(
                "finance_report/finance_report/observability/x.yaml"
            )
            == "apply-observability.yml"
        )
        assert (
            gate._deploy_triggering("common/alerting/signoz.py")
            == "apply-observability.yml"
        )
    finally:
        gate._declared_deploy_globs.cache_clear()


def test_a_trigger_field_may_be_a_string_or_omitted():
    # Actions accepts a bare string wherever it accepts a list, and an omitted
    # `branches` means every branch -- main included. Reading only the list
    # form under-detected, which is the one direction that matters.
    assert gate._as_list("main") == ["main"]
    assert gate._as_list(["main", "release"]) == ["main", "release"]
    assert gate._as_list(None) == []
    assert gate._as_list(7) == []


def test_double_star_globs_match_without_translation():
    # fnmatch's "*" matches "/" too, so "a/**" already matches "a/b/c.py".
    # A helper that claimed to translate them was a no-op -- worse than
    # nothing, because it read as though the case were handled.
    assert gate._deploy_triggering("bootstrap/06.iac_runner/deep/nested/main.tf")
    assert gate._deploy_triggering("bootstrap/06.iac_runner/a/b/index.ts")


def test_an_unreadable_workflow_set_blocks_instead_of_quietly_under_detecting(
    monkeypatch,
):
    # Found by probing rather than by reading. With every workflow unparseable,
    # the first version returned zero derived globs and common/alerting.py -- a
    # production observability apply -- came back not deploy-triggering, with a
    # verdict that said nothing about why. Failure here removes a blocker, so
    # swallowing it is the opposite of safe; the docstring had borrowed that
    # reasoning from _base_changed_files, whose failure can only add one.
    class Boom:
        class YAMLError(Exception):
            pass

        @staticmethod
        def safe_load(_):
            raise Boom.YAMLError("unparseable")

    # _required_checks is cached and also parses YAML, so the fake propagates
    # into it and (frozenset(), False) sticks for the rest of the session --
    # 2 of 120 shuffled orders failed, taking 16 tests with them, because this
    # cleared only the other cache.
    gate._declared_deploy_globs.cache_clear()
    gate._required_checks.cache_clear()
    monkeypatch.setattr(gate, "yaml", Boom)
    try:
        _, healthy = gate._declared_deploy_globs()
        assert not healthy
        verdict = gate.evaluate(_facts(), now=NOW)
        assert not verdict.ready
        assert any("cannot read .github/workflows" in r for r in verdict.reasons)
    finally:
        gate._declared_deploy_globs.cache_clear()
        gate._required_checks.cache_clear()


def test_an_existing_but_empty_workflow_directory_is_healthy(tmp_path, monkeypatch):
    # A repository that genuinely has no workflows is a real state; blocking
    # every PR there would be its own bug. The distinction from the test above
    # is whether the directory exists -- the one thing Path.glob's result
    # cannot tell you.
    gate._declared_deploy_globs.cache_clear()
    monkeypatch.setattr(gate, "WORKFLOW_DIR", tmp_path)
    try:
        assert gate._declared_deploy_globs() == ((), True)
        assert gate.evaluate(_facts(), now=NOW).ready
    finally:
        gate._declared_deploy_globs.cache_clear()


# --- findings from the /audit scouts -----------------------------------------


def _green(**overrides) -> gate.HeadFacts:
    """A head that is ready but for whatever the caller overrides."""
    required = sorted(gate._required_checks()[0])
    base = dict(
        checks=tuple((name, "pass") for name in required),
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        changed_files=1,
    )
    base.update(overrides)
    return _facts(**base)


def test_a_docs_only_pr_whose_required_checks_skipped_is_still_mergeable():
    # This replaces a test asserting the opposite, which was wrong and broke a
    # designed path. infra-ci.yml:69-82 states that skipping a required job via
    # `if:` is a passing state: a PR whose whole diff is Markdown needs none of
    # those gates, and #709 and #673 merged in exactly that shape. Blocking it
    # made every docs-only PR unmergeable forever -- including the one carrying
    # this repository's own merge-authority rules.
    #
    # The case the old assertion meant to catch, `detect-changes` failing and
    # taking its dependents down as skipped, is covered by the next test: that
    # job is itself red, and `not_green` scans every check.
    required = sorted(gate._required_checks()[0])
    verdict = gate.evaluate(
        _green(
            files=("docs/ssot/ops.pipeline.md",),
            checks=tuple((name, "skipping") for name in required),
        ),
        now=NOW,
    )
    assert verdict.ready


def test_detect_changes_failing_still_blocks_even_though_its_dependents_skipped():
    required = sorted(gate._required_checks()[0])
    verdict = gate.evaluate(
        _green(
            checks=tuple((name, "skipping") for name in required)
            + (("Detect Non-Doc Changes", "fail"),)
        ),
        now=NOW,
    )
    assert not verdict.ready
    assert any("Detect Non-Doc Changes" in r for r in verdict.reasons)


def test_a_required_check_that_never_reported_is_not_absence_of_a_problem():
    verdict = gate.evaluate(_green(checks=(("Some Other Job", "pass"),)), now=NOW)
    assert not verdict.ready
    assert any("never reported" in r for r in verdict.reasons)


def test_a_truncated_file_list_cannot_be_trusted_for_the_owner_gates():
    # gh pr view --json files caps at 100. Both the protected-file and the
    # deploy-triggering checks read that list, so a larger PR would silently
    # drop the owner gate. Real shape: finance_report#2042, 163 changed, 100
    # returned, with every deploy-triggering path past the cut.
    # Under common/, not at the root: a root-level module shadows imports (#1138).
    verdict = gate.evaluate(
        _green(files=tuple(f"common/f{i}.py" for i in range(100)), changed_files=163),
        now=NOW,
    )
    assert not verdict.ready
    # It cannot be judged at all (#740): exit 4, not an owner verdict.
    assert verdict.unevaluable and not verdict.owner_required
    assert verdict.exit_code == 4
    assert any("100 of 163" in r for r in verdict.reasons)


def test_changing_what_decides_merges_needs_the_owner():
    # The gate decides from the working tree, which for an agent merging its
    # own PR is that PR's branch -- the change judges itself. #765 moved the
    # merge-authority rules into SSOT, out of the protected file, while a
    # .md-only PR also skips every required check. #1340 partitions review-set
    # closure files (review_required) from scheduled production automation (owner_required).
    for path in (
        "tools/pr_merge_gate.py",
        "common/tests/test_pr_merge_gate.py",
        "docs/ssot/ops.merge-gate.md",
        "docs/ssot/ci-gate-inventory.yaml",
        "AGENTS.md",
    ):
        verdict = gate.evaluate(_green(files=(path,)), now=NOW)
        assert not verdict.ready, path
        assert verdict.review_required and not verdict.owner_required, path
        assert verdict.outcome == "review_required", path
        assert any("what decides merges" in r for r in verdict.reasons), path
    for path in (
        "tools/host_hygiene_schedule.py",
        "common/deploy/host_hygiene_schedule.py",
    ):
        verdict = gate.evaluate(_green(files=(path,)), now=NOW)
        assert not verdict.ready, path
        assert verdict.owner_required and not verdict.review_required, path
        assert verdict.outcome == "owner", path
        assert any("what decides merges" in r for r in verdict.reasons), path
    for path in (
        "tools/facet_reconcile.py",
        "common/deploy/facet_reconcile.py",
    ):
        verdict = gate.evaluate(_green(files=(path,)), now=NOW)
        assert verdict.ready, path
        assert not verdict.owner_required, path


def test_an_ordinary_green_head_still_merges():
    # The guards above must not make every PR owner-required; that would make
    # the signal worthless and push everything back onto the owner.
    verdict = gate.evaluate(_green(files=("common/x.py",)), now=NOW)
    assert verdict.ready
    assert not verdict.owner_required


# -- #814: rule-text files get a second way to clear "what decides merges" --------
#
# AGENTS.md / ops.merge-gate.md have no direction-proof reading (prose, not a closed
# schema), so they always went to the owner even for a change that only tightens the
# gate. 2026-09-22 owner instruction ("授权给你 merge 权限啊。为什么卡我这？") added a
# second, non-directional way out for exactly these two files: cite the instruction
# in the PR body. `_owner_instruction_quoted` is the mechanical check for that
# citation; it must not read anything else in self_governing_files() as excused.


@pytest.mark.parametrize(
    "body",
    [
        "## Owner instruction\n\n> 授权给你 merge 权限啊。为什么卡我这？",
        "## owner 指示\n\n> 授权给你 merge 权限啊。为什么卡我这？",
        "Owner instruction:\n> quote right under it, no blank line",
        "## Owner Instruction\n\n「授权给你 merge 权限啊」",
        "## Owner instruction\n\n\n> quote after two blank lines",
        "intro text\n\n## Owner instruction\n> quote\n\nmore text after the quote",
        "## Owner instruction\n\n> 授权给你 merge 权限啊",
        # A 「...」 quote merely needs to appear on the line, not open it -- the
        # SSOT wording is "含「...」原话", not "line starts with 「".
        "## Owner instruction\n\n"
        "2026-09-22: 「加速收敛啊，包括 sub-agent」;「总裁要约定心跳机制的哇」",
        # Nested `>` markers are fine as long as a real word character follows
        # them somewhere on the line -- only the markers-with-no-text shape is
        # rejected (see the reject list below).
        "## Owner instruction\n\n>> x",
        "## Owner instruction\n\n> > 授权",
        # An empty nested quote next to a real one still has real content
        # somewhere on the line, so it counts.
        "## Owner instruction\n\n「」」「真内容」",
    ],
)
def test_owner_instruction_quoted_recognises_a_header_and_its_quote(body):
    assert gate._owner_instruction_quoted(body)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "no header at all, just prose that mentions the owner instruction",
        "## Owner instruction\n\nthis only claims one exists, no quote follows",
        "## Owner instruction",  # header with nothing after it
        "## Owner instruction\n\n\n",  # header, then only blank lines to EOF
        "## Something else\n\n> a quote, but under the wrong header",
        # A bare `>` (or `「」`) is a citation of nothing -- it must not count as
        # quoting the instruction just because it looks like markdown quote syntax.
        "## Owner instruction\n\n>",
        "## Owner instruction\n\n>   ",
        "## Owner instruction\n\n「」",
        # A stray `」` is not "content" either -- `\S` matches a closing bracket
        # just as readily as real text, so a naive fix for the empty-quote bug
        # above can still be fooled by an empty quote followed by loose `」`s.
        "## Owner instruction\n\n「」」",
        "## Owner instruction\n\n「」 」",
        # Nested `>` quote markers with no quoted text are still a citation of
        # nothing -- `>` itself must not count as the required word character.
        "## Owner instruction\n\n>>",
        "## Owner instruction\n\n> >",
        "## Owner instruction\n\n> > >",
        "## Owner instruction\n\n>>>",
        # Punctuation-only content (no word character) does not count either.
        "## Owner instruction\n\n> 。」",
    ],
)
def test_owner_instruction_quoted_rejects_a_header_without_a_quote_beneath_it(body):
    assert not gate._owner_instruction_quoted(body)


def test_owner_instruction_quoted_tries_a_later_header_after_an_empty_one():
    body = (
        "## Owner instruction\n\nfirst attempt claims one, quotes nothing\n\n"
        "## Owner instruction\n\n> second attempt actually quotes the words"
    )
    assert gate._owner_instruction_quoted(body)


def test_rule_text_files_clear_the_owner_gate_when_the_body_cites_the_instruction():
    verdict = gate.evaluate(
        _green(
            files=("AGENTS.md", "docs/ssot/ops.merge-gate.md"),
            body="## Owner instruction\n\n> 授权给你 merge 权限啊。为什么卡我这？",
        ),
        now=NOW,
    )
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_rule_text_files_still_need_the_owner_without_a_citation():
    """The control for the test above: an empty body is the pre-#814 status quo,
    and the reason must point the caller at the way out."""
    verdict = gate.evaluate(
        _green(files=("AGENTS.md", "docs/ssot/ops.merge-gate.md")), now=NOW
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert any("what decides merges" in r for r in verdict.reasons)
    assert any("citing the owner instruction" in r for r in verdict.reasons), (
        verdict.reasons
    )


def test_a_header_with_no_quote_beneath_it_still_needs_the_owner():
    verdict = gate.evaluate(
        _green(
            files=("AGENTS.md",),
            body="## Owner instruction\n\nthis merely asserts one exists",
        ),
        now=NOW,
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )


def test_a_citation_does_not_excuse_the_gates_own_code():
    """A quote in the body proves nothing about pr_merge_gate.py itself: the
    defendant-rewrites-the-law hazard self_governing_files() exists for is
    unaffected by what the PR body says about itself. Mirrors
    test_a_proven_file_does_not_excuse_an_unproven_one for the direction-proof
    carve-out."""
    verdict = gate.evaluate(
        _green(
            files=("AGENTS.md", "tools/pr_merge_gate.py"),
            body="## Owner instruction\n\n> 授权给你 merge 权限啊。为什么卡我这？",
        ),
        now=NOW,
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert "tools/pr_merge_gate.py" in verdict.reasons[0]
    assert "AGENTS.md" not in verdict.reasons[0], (
        "the cited rule-text file must not be named as a blocker"
    )


def test_a_head_missing_from_the_commit_page_cannot_be_judged_settled():
    # The commits connection is capped at 100 and returned oldest-first, so on a
    # long branch the newest commit -- the very one the quiet period measures
    # from -- is the one missing. And an empty list yields last_push_at = 0.0,
    # which reads as "pushed in 1970" and settles instantly. Measured before
    # this guard: last_push_at=0.0 gave ready=True with an empty reasons list.
    verdict = gate.evaluate(_facts(last_push_at=0.0), now=NOW)
    assert not verdict.ready
    assert any("settling window cannot be measured" in r for r in verdict.reasons)


def test_collect_refuses_a_commit_page_that_does_not_contain_the_head():
    def fake(argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        if argv[:2] == ["pr", "view"]:
            return json.dumps(
                {
                    "number": 1,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "f" * 40,
                    "files": [],
                    "changedFiles": 0,
                    # An old commit, and no sign of the head: exactly the shape
                    # a >100-commit branch returns.
                    "commits": [
                        {"oid": "0" * 40, "committedDate": "2020-01-01T00:00:00Z"}
                    ],
                    "reviews": [],
                    "id": "X",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                }
            )
        if argv[:2] == ["pr", "checks"]:
            return "[]"
        if argv[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {"totalCount": 0, "nodes": []}
                            }
                        }
                    }
                }
            )
        if argv[:1] == ["api"]:
            return json.dumps({"files": []})
        raise AssertionError(argv)

    assert gate.collect(1, gh=fake).last_push_at == 0.0


def test_gh_is_called_without_a_terminal_and_with_a_deadline(monkeypatch):
    # This runs unattended. A gh that decides to prompt would block on a
    # terminal that is not there, and the gate would hang rather than fail.
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)

        class R:
            returncode = 0
            stdout = "{}"
            stderr = ""

        return R()

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    gate._gh(["pr", "view", "1"])
    assert seen["stdin"] is gate.subprocess.DEVNULL
    # A literal, not gate.GH_TIMEOUT_S: comparing the observed value against
    # the constant it came from passes for any value, including 0.
    assert seen["timeout"] == 200


def test_gh_survives_a_slow_credential_mint_within_the_deadline(monkeypatch):
    # ws-gh-token's own worst-case single mint is ~120s, and its lock-wait
    # deadline is 180s (workspace-iac/bin/ws-gh-token:95) -- both were already
    # longer than the old GH_TIMEOUT_S=60, so a legitimately slow mint (cache
    # just expired, 1Password/GitHub both near their own 30s ceilings) got
    # killed mid-flight and reported as "gh unresponsive" (dev_env#138). This
    # simulates that mint taking 150s: it must fit under the current deadline.
    # Asserting against the mint duration, not gate.GH_TIMEOUT_S, is what
    # makes this fail on the old value instead of passing for any timeout.
    mint_duration_s = 150

    def fake_run(argv, *, timeout, **kwargs):
        if timeout < mint_duration_s:
            raise gate.subprocess.TimeoutExpired(cmd=["gh", *argv], timeout=timeout)

        class R:
            returncode = 0
            stdout = "{}"
            stderr = ""

        return R()

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate._gh(["pr", "view", "1"]) == "{}"


def test_a_required_check_skipped_on_a_code_pr_is_the_unexpected_kind():
    # Blocking every skip made docs-only PRs unmergeable; allowing every skip
    # lost the 意外 skipped clause entirely. The workflow's own answer cannot
    # decide it: infra-ci computes has_non_doc from `git diff` against the base,
    # so a rewritten base yields a wrong file list, emits has_non_doc=false, and
    # reports Detect Non-Doc Changes GREEN while every required gate skips.
    # GitHub's file list for the PR is independent of that computation.
    required = sorted(gate._required_checks()[0])
    verdict = gate.evaluate(
        _green(
            files=("common/deploy_contract.py",),
            checks=tuple((name, "skipping") for name in required)
            + (("Detect Non-Doc Changes", "pass"),),
        ),
        now=NOW,
    )
    assert not verdict.ready
    assert any("changes non-Markdown files" in r for r in verdict.reasons)


def test_a_requested_change_blocks_even_when_it_left_no_thread():
    # The gate counted unresolved threads only, so a reviewer clicking Request
    # changes without an inline thread was invisible -- and with
    # required_approving_review_count: 0 the ruleset does not withhold the merge
    # either, so mergeStateStatus stays CLEAN and nothing else notices.
    verdict = gate.evaluate(
        _green(review_decision="CHANGES_REQUESTED", unresolved_threads=0), now=NOW
    )
    assert not verdict.ready
    assert any("requested changes" in r for r in verdict.reasons)


def test_a_field_gh_omitted_blocks_even_when_its_own_guard_would_switch_off():
    # changedFiles was guarded one field at a time and kept the old `or 0`
    # treatment, so `if facts.changed_files` switched off the very check that
    # stops a truncated file list from dropping the owner gates. A blind audit
    # showed the gate issuing `gh pr merge` on a 163-file PR because of it.
    # The guard is now over the set of requested-but-missing fields, so the
    # next field added cannot repeat it.
    verdict = gate.evaluate(_green(absent_fields=("changedFiles",)), now=NOW)
    assert not verdict.ready
    assert any("gh did not return changedFiles" in r for r in verdict.reasons)


def test_collect_records_every_requested_field_gh_did_not_return():
    def fake(argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        if argv[:2] == ["pr", "view"]:
            # No files, changedFiles, commits, mergeable or mergeStateStatus.
            return json.dumps(
                {
                    "number": 1,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "f" * 40,
                    "reviews": [],
                    "id": "X",
                }
            )
        if argv[:2] == ["pr", "checks"]:
            return "[]"
        if argv[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {"totalCount": 0, "nodes": []}
                            }
                        }
                    }
                }
            )
        if argv[:1] == ["api"]:
            return json.dumps({"files": []})
        raise AssertionError(argv)

    facts = gate.collect(1, gh=fake)
    assert set(facts.absent_fields) == {
        "files",
        "changedFiles",
        "commits",
        "mergeable",
        "mergeStateStatus",
    }


def test_a_tags_only_workflow_cannot_be_started_by_a_merge():
    # `tags` without `branches` means tag pushes only. Reading an absent
    # `branches` as "every branch" is right in general and wrong here; it was
    # masked until the omitted-`paths` case stopped defaulting to nothing, at
    # which point reconcile-iac-inputs.yml made every file deploy-triggering.
    gate._declared_deploy_globs.cache_clear()
    try:
        workflows = {w for _, w in gate._declared_deploy_globs()[0]}
        assert "reconcile-iac-inputs.yml" not in workflows
        assert not gate._deploy_triggering("common/probe_specs.py")
    finally:
        gate._declared_deploy_globs.cache_clear()


def test_an_unreadable_workflow_read_escalates_rather_than_asking_for_patience(
    monkeypatch,
):
    # exit 1 means "not yet" and a poller retries it forever. Not knowing
    # whether a merge deploys is exactly the case that must escalate.
    class Boom:
        class YAMLError(Exception):
            pass

        @staticmethod
        def safe_load(_):
            raise Boom.YAMLError("unparseable")

    gate._declared_deploy_globs.cache_clear()
    monkeypatch.setattr(gate, "yaml", Boom)
    try:
        verdict = gate.evaluate(_green(), now=NOW)
        assert not verdict.ready
        assert verdict.unevaluable and not verdict.owner_required
        assert verdict.exit_code == 4
    finally:
        gate._declared_deploy_globs.cache_clear()


def test_a_draft_is_not_mergeable():
    # Zero coverage before this: `draft=` appeared once in the whole file, as
    # the fixture's own default. Mutating `if facts.draft:` to `if False:`
    # killed no tests, and "PR 非 Draft" is the first condition AGENTS.md names.
    verdict = gate.evaluate(_green(draft=True), now=NOW)
    assert not verdict.ready
    assert any("draft" in r for r in verdict.reasons)


def test_a_pr_targeting_something_other_than_main_needs_the_owner():
    # Same: `base=` appeared once, as base="main". Non-main base returns exit 3
    # with review_required=True and owner_required=False (#1340).
    verdict = gate.evaluate(_green(base="release/1.0"), now=NOW)
    assert not verdict.ready
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert any("not main" in r for r in verdict.reasons)


def test_the_written_globs_are_load_bearing_on_their_own():
    # The list named in the source and the list derived from the workflows
    # overlap completely, so a test asserting a written path matched proved
    # nothing -- dropping any written glob killed no tests. Isolate them.
    gate._declared_deploy_globs.cache_clear()
    try:
        derived = {glob for glob, _ in gate._declared_deploy_globs()[0]}
        for written in gate.DEPLOY_TRIGGERING_GLOBS:
            if written in derived:
                continue  # covered either way; not what this test is for
            assert gate._deploy_triggering(
                written.replace("**", "x").replace("*", "x")
            ), written
    finally:
        gate._declared_deploy_globs.cache_clear()


def test_an_unreadable_inventory_blocks_through_the_real_path(monkeypatch):
    # The "cannot read ci-gate-inventory.yaml" blocker was only ever reached by
    # forcing _required_checks to return False. Through the real code path --
    # the file simply not being there -- nothing exercised it.
    gate._required_checks.cache_clear()
    monkeypatch.setattr(gate, "ROOT", gate.ROOT / "does-not-exist")
    try:
        assert gate._required_checks() == (frozenset(), False)
        verdict = gate.evaluate(_green(), now=NOW)
        assert not verdict.ready
        assert any("ci-gate-inventory" in r for r in verdict.reasons)
    finally:
        gate._required_checks.cache_clear()


def test_a_null_valued_field_is_absent_too_not_merely_a_missing_key():
    # The class guard asked "was the key there?" while _field(), two lines
    # above it in the same commit, asked "did an answer arrive?". A blind audit
    # drove {"files": null, "changedFiles": null} end to end: empty file list,
    # truncation guard switched off by its own `if facts.changed_files`, every
    # owner gate iterating nothing -- exit 0, and the tool printed
    # "merged #704". None of these five is ever legitimately empty on a real PR.
    def fake(argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            # A clean checkout: every rule file matches the base branch.
            return _tree_payload()
        if argv[:2] == ["pr", "view"]:
            return json.dumps(
                {
                    "number": 1,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "main",
                    "headRefOid": "f" * 40,
                    "files": None,
                    "changedFiles": None,
                    "commits": None,
                    "reviews": [],
                    "id": "X",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                }
            )
        if argv[:2] == ["pr", "checks"]:
            return json.dumps(
                [
                    {"name": n, "state": "COMPLETED", "bucket": "pass"}
                    for n in sorted(gate._required_checks()[0])
                ]
            )
        if argv[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {"totalCount": 0, "nodes": []}
                            }
                        }
                    }
                }
            )
        if argv[:1] == ["api"]:
            return json.dumps({"files": []})
        raise AssertionError(argv)

    facts = gate.collect(1, gh=fake)
    assert set(facts.absent_fields) == {"files", "changedFiles", "commits"}
    verdict = gate.evaluate(facts, now=NOW)
    assert not verdict.ready
    assert any("gh did not return" in r for r in verdict.reasons)


def test_a_directory_that_exists_but_cannot_be_read_is_not_healthy(tmp_path):
    # is_dir() is True for a directory with no read permission, and Path.glob
    # swallows the PermissionError exactly as it swallows FileNotFoundError --
    # so the fix for the missing-directory case walked straight back into the
    # trap its own docstring describes: healthy=True, zero derived globs, and a
    # ready verdict with an empty reasons list while common/alerting.py (a live
    # SigNoz apply) came back not deploy-triggering.
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "x.yml").write_text(
        "on:\n  push:\n    branches: [main]\n    paths: ['common/**']\njobs: {}\n"
        "# terraform apply\n",
        encoding="utf-8",
    )
    import os as _os

    _os.chmod(workflows, 0o000)
    try:
        gate._declared_deploy_globs.cache_clear()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(gate, "WORKFLOW_DIR", workflows)
            globs, healthy = gate._declared_deploy_globs()
            assert globs == ()
            assert not healthy
    finally:
        _os.chmod(workflows, 0o755)
        gate._declared_deploy_globs.cache_clear()


# -- Direction of a change to the rules that judge merges ----------------------------
#
# Owner instruction 2026-09-22: "方向可机械证明为收紧则放行。放松需要给我审核."


def _inv(*gates: tuple[str, str, str, bool]) -> str:
    body = "".join(
        f"  - id: {i}\n"
        f"    stage: github_ci.merge_authority\n"
        f"    task_category: t\n"
        f"    workflow: {w}\n"
        f"    job: {j}\n"
        f"    blocks_merge: {str(b).lower()}\n"
        for i, w, j, b in gates
    )
    return f"version: 1\nrepo_prefix: infra_ci.\ngates:\n{body}"


BASE_INV = _inv(
    ("infra_ci.lint", ".github/workflows/infra-ci.yml", "lint-python", True),
    ("infra_ci.compose", ".github/workflows/infra-ci.yml", "validate-compose", True),
)


def test_an_unchanged_blocking_set_is_proven_tighter():
    """The backfill shape: rows added, authority untouched. Equal is non-loosening."""
    assert gate._inventory_only_gained_authority(BASE_INV, BASE_INV)


def test_registering_a_non_blocking_gate_is_proven_tighter():
    head = BASE_INV + (
        "  - id: infra_ci.smoke\n"
        "    stage: ops.scheduled_cleanup\n"
        "    task_category: t\n"
        "    workflow: .github/workflows/ops-checks.yml\n"
        "    job: e2e-regressions-smoke\n"
        "    blocks_merge: false\n"
    )
    assert gate._inventory_only_gained_authority(BASE_INV, head)


def test_promoting_a_gate_to_blocking_is_proven_tighter():
    head = _inv(
        ("infra_ci.lint", ".github/workflows/infra-ci.yml", "lint-python", True),
        (
            "infra_ci.compose",
            ".github/workflows/infra-ci.yml",
            "validate-compose",
            True,
        ),
        (
            "infra_ci.vault",
            ".github/workflows/infra-ci.yml",
            "validate-vault-agent",
            True,
        ),
    )
    assert gate._inventory_only_gained_authority(BASE_INV, head)


def test_removing_a_blocking_gate_is_not_proven():
    head = _inv(
        ("infra_ci.lint", ".github/workflows/infra-ci.yml", "lint-python", True)
    )
    assert not gate._inventory_only_gained_authority(BASE_INV, head)


def test_demoting_a_blocking_gate_is_not_proven():
    head = _inv(
        ("infra_ci.lint", ".github/workflows/infra-ci.yml", "lint-python", True),
        (
            "infra_ci.compose",
            ".github/workflows/infra-ci.yml",
            "validate-compose",
            False,
        ),
    )
    assert not gate._inventory_only_gained_authority(BASE_INV, head)


def test_repointing_a_blocking_gate_at_another_job_is_not_proven():
    """The id set is unchanged and the count is unchanged -- but the gate now
    watches a different job, which is how a blocking check becomes a passing one
    without anything looking removed."""
    head = _inv(
        ("infra_ci.lint", ".github/workflows/infra-ci.yml", "lint-python", True),
        ("infra_ci.compose", ".github/workflows/infra-ci.yml", "detect-changes", True),
    )
    assert not gate._inventory_only_gained_authority(BASE_INV, head)


def test_an_empty_base_blocking_set_proves_nothing():
    """Otherwise every head is a superset of nothing -- and the change that would
    benefit most from that is the one that empties the set."""
    assert not gate._inventory_only_gained_authority(_inv(), BASE_INV)
    assert not gate._inventory_only_gained_authority("gates: []\n", BASE_INV)


@pytest.mark.parametrize("bad", ["", "gates: [\n", "gates: notalist\n", "- a\n- b\n"])
def test_an_unreadable_version_proves_nothing(bad):
    assert not gate._inventory_only_gained_authority(bad, BASE_INV)
    assert not gate._inventory_only_gained_authority(BASE_INV, bad)


def test_only_files_with_a_stated_proof_can_be_proven():
    """Python in the closure has no mechanical reading of "stricter", so it must never
    be proven -- not even when the two versions are identical."""
    calls: list[list[str]] = []

    def fake_gh(argv):
        calls.append(list(argv))
        return "print('hello')\n"

    proven = gate._proven_tighter(
        "o/r",
        "main",
        "deadbeef",
        ("tools/pr_merge_gate.py", "AGENTS.md", "common/console.py"),
        gh=fake_gh,
    )
    assert proven == ()
    assert calls == [], "a file with no stated proof must not even be fetched"


def test_an_unreachable_version_is_not_proven():
    """Fail closed: if either side cannot be read, nothing is proven."""

    def fake_gh(argv):
        raise RuntimeError("404")

    assert (
        gate._proven_tighter(
            "o/r", "main", "deadbeef", ("docs/ssot/ci-gate-inventory.yaml",), gh=fake_gh
        )
        == ()
    )


def test_a_proven_inventory_change_does_not_need_the_owner():
    verdict = gate.evaluate(
        _facts(
            files=("docs/ssot/ci-gate-inventory.yaml", "tools/ci_gate_audit.py"),
            proven_tighter=("docs/ssot/ci-gate-inventory.yaml",),
        ),
        now=NOW,
    )
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_the_same_change_unproven_still_needs_the_owner():
    """The control for the test above: it is the proof doing the work, not the path."""
    verdict = gate.evaluate(
        _facts(files=("docs/ssot/ci-gate-inventory.yaml", "tools/ci_gate_audit.py")),
        now=NOW,
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert "ci-gate-inventory.yaml" in verdict.reasons[0]


def test_a_proven_file_does_not_excuse_an_unproven_one():
    """Tightening the inventory must not buy a free edit to the gate's own code."""
    verdict = gate.evaluate(
        _facts(
            files=("docs/ssot/ci-gate-inventory.yaml", "tools/pr_merge_gate.py"),
            proven_tighter=("docs/ssot/ci-gate-inventory.yaml",),
        ),
        now=NOW,
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert "tools/pr_merge_gate.py" in verdict.reasons[0]
    assert "ci-gate-inventory.yaml" not in verdict.reasons[0], (
        "the proven file must not be named as a blocker"
    )


def test_hand_built_facts_prove_nothing_by_default():
    """The field defaults to empty, so every code path that does not run the proof
    falls back to the owner rather than past them."""
    assert (
        gate.HeadFacts(
            number=1,
            state="OPEN",
            draft=False,
            base="main",
            head_sha="a" * 40,
            files=("docs/ssot/ci-gate-inventory.yaml",),
            last_push_at=NOW,
            checks=(),
            unresolved_threads=0,
        ).proven_tighter
        == ()
    )


# -- Are the rules doing the judging the merged ones? --------------------------------
#
# Measured 2026-09-22: a background poller merged #791 while the working tree sat on
# the branch of #792 -- the unreviewed PR that relaxes exactly the rule #791 needed
# relaxed. Nothing was lost (#791's content was non-loosening), but the verdict came
# from a law that had not been enacted.


def _tree_payload(overrides: dict[str, str] | None = None, *, truncated=False) -> str:
    tree = []
    for path in sorted(gate.self_governing_files()):
        if not (gate.ROOT / path).is_file():
            continue  # a package file the closure protects before it exists
        sha = gate._blob_sha((gate.ROOT / path).read_bytes())
        tree.append({"path": path, "sha": (overrides or {}).get(path, sha)})
    return json.dumps({"truncated": truncated, "tree": tree})


def test_blob_sha_is_the_one_git_computes():
    """The comparison is worthless if the two sides hash differently."""
    import subprocess

    for path in ("AGENTS.md", "tools/pr_merge_gate.py"):
        want = subprocess.run(
            ["git", "hash-object", path],
            cwd=gate.ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert gate._blob_sha((gate.ROOT / path).read_bytes()) == want


def test_a_matching_tree_is_no_drift():
    """The case that must stay quiet, or the gate blocks every merge forever."""
    assert (
        gate._working_tree_rule_drift("o/r", "main", gh=lambda a: _tree_payload()) == ()
    )


def test_a_differing_rule_file_is_drift():
    payload = _tree_payload({"AGENTS.md": "0" * 40})
    assert gate._working_tree_rule_drift("o/r", "main", gh=lambda a: payload) == (
        "AGENTS.md",
    )


def test_a_rule_file_missing_from_the_base_tree_is_drift():
    """A path the base does not have compares equal to nothing, so it must be named."""
    full = json.loads(_tree_payload())
    full["tree"] = [e for e in full["tree"] if e["path"] != "tools/pr_merge_gate.py"]
    payload = json.dumps(full)
    assert "tools/pr_merge_gate.py" in gate._working_tree_rule_drift(
        "o/r", "main", gh=lambda a: payload
    )


@pytest.mark.parametrize(
    "gh",
    [
        pytest.param(lambda a: _tree_payload(truncated=True), id="truncated"),
        pytest.param(lambda a: json.dumps({"tree": []}), id="empty"),
        pytest.param(lambda a: "not json", id="unparseable"),
        pytest.param(
            lambda a: (_ for _ in ()).throw(RuntimeError("404")), id="unreachable"
        ),
    ],
)
def test_a_base_tree_that_cannot_be_read_counts_as_drift(gh):
    """'I could not tell whether I am judging by the merged rules' must stop a
    merge, not wave it through."""
    drift = gate._working_tree_rule_drift("o/r", "main", gh=gh)
    assert drift and "could not be read" in drift[0]


def test_no_repo_or_base_counts_as_drift():
    assert gate._working_tree_rule_drift("", "main", gh=lambda a: _tree_payload())
    assert gate._working_tree_rule_drift("o/r", "", gh=lambda a: _tree_payload())


def test_rule_drift_stops_a_merge_that_is_otherwise_ready():
    """It is not about what the PR changes: an unrelated PR is judged by the same
    working-tree rules, so it is stopped by the same fact."""
    verdict = gate.evaluate(_facts(rule_drift=("tools/pr_merge_gate.py",)), now=NOW)
    # A stale gate checkout cannot judge (#873): exit 4, never an owner verdict.
    assert verdict.unevaluable and not verdict.owner_required
    assert verdict.exit_code == 4
    assert "not merged" in verdict.reasons[0]
    assert "tools/pr_merge_gate.py" in verdict.reasons[0]


def test_rule_drift_is_not_excused_by_a_direction_proof():
    """The proof says the PR's own change is safe; drift says the judge is not the
    merged one. Different facts, and the second one is not answered by the first."""
    verdict = gate.evaluate(
        _facts(
            files=("docs/ssot/ci-gate-inventory.yaml",),
            proven_tighter=("docs/ssot/ci-gate-inventory.yaml",),
            rule_drift=("tools/pr_merge_gate.py",),
        ),
        now=NOW,
    )
    assert verdict.unevaluable and verdict.exit_code == 4


# -- workflow 文件也决定这个门禁怎么判（审计 2026-09-22 HIGH）----------------------

WORKFLOW_BASE = """on:
  push:
    paths: ["common/alerting.py", ".github/workflows/apply-observability.yml"]
jobs:
  apply:
    name: Apply observability
"""


def test_workflow_files_are_self_governing():
    """闭包走不到它们 —— `WORKFLOW_DIR = ROOT / ".github" / "workflows"` 是路径拼接，
    `_repo_deps` 的字面量正则看不见 —— 但门禁每次判定都从工作树重读它们。

    实测到的绕过：一个 PR 同时改 `common/alerting.py` 和 `apply-observability.yml`，
    把前者从后者的 `on.push.paths` 删掉，于是「合流会触发 observability apply」
    这条升级不再成立，判定 ready=True / owner_required=False / exit=0 —— 而那正是
    AGENTS.md 明文必须回 owner 的一类。
    """
    closure = gate.self_governing_files()
    workflows = {f for f in closure if f.startswith(".github/workflows/")}
    assert workflows, f"没有任何 workflow 在闭包里：{sorted(closure)}"
    assert ".github/workflows/apply-observability.yml" in workflows


def test_dropping_a_deploy_path_is_not_proven_tighter():
    """那个绕过本身。删掉一条 path = 少一类改动要回 owner = 放松。"""
    head = WORKFLOW_BASE.replace('"common/alerting.py", ', "")
    assert not gate._workflow_only_gained_authority(WORKFLOW_BASE, head)


def test_adding_a_deploy_path_is_proven_tighter():
    """反向：多一条 path = 多一类改动要回 owner = 收紧，不该惊动 owner。"""
    head = WORKFLOW_BASE.replace("paths: [", 'paths: ["common/new.py", ')
    assert gate._workflow_only_gained_authority(WORKFLOW_BASE, head)
    assert gate._workflow_only_gained_authority(WORKFLOW_BASE, WORKFLOW_BASE)


def test_renaming_a_job_is_not_proven_tighter():
    """必需检查的显示名由 job 的 `name:` 解析而来。改名会让一条必需检查
    「从没报告过」，而那条路径拦不住。"""
    head = WORKFLOW_BASE.replace("name: Apply observability", "name: Renamed")
    assert not gate._workflow_only_gained_authority(WORKFLOW_BASE, head)


@pytest.mark.parametrize("bad", ["on: [", "", "- a\n- b\n", "just text\n"])
def test_an_unreadable_workflow_proves_nothing(bad):
    assert not gate._workflow_only_gained_authority(WORKFLOW_BASE, bad)
    assert not gate._workflow_only_gained_authority(bad, WORKFLOW_BASE)


def test_only_workflows_get_the_workflow_proof():
    """闭包里的 Python 和规则散文仍然一律回 owner。"""
    assert gate._direction_proof_for(".github/workflows/deploy.yml") is not None
    assert gate._direction_proof_for("docs/ssot/ci-gate-inventory.yaml") is not None
    for path in ("tools/pr_merge_gate.py", "AGENTS.md", "common/console.py"):
        assert gate._direction_proof_for(path) is None, path


# -- workflow 方向证明的三个误判形态（#809 review）---------------------------------

WF_NO_PATHS = "on:\n  push:\n    branches: [main]\njobs:\n  a:\n    name: A\n"
WF_WITH_PATHS = 'on:\n  push:\n    paths: ["x"]\njobs:\n  a:\n    name: A\n'


def test_a_missing_paths_key_means_all_paths_not_none():
    """Actions 把「没有 paths」当成「所有路径」。当成空集的话，给一个本来无 paths
    的 workflow 加上过滤 —— 一次**收窄**、一次放松 —— 会被证明成收紧。

    这正是 `_inventory_only_gained_authority` 里防过的空集陷阱换了个形状：那边是
    「base 为空则任何 head 都是超集」，这边是「base 缺 key 被读成空」。
    """
    assert not gate._workflow_only_gained_authority(WF_NO_PATHS, WF_WITH_PATHS)
    # 反向：去掉过滤 = 触发面变大 = 更多改动要回 owner = 收紧
    assert gate._workflow_only_gained_authority(WF_WITH_PATHS, WF_NO_PATHS)


def test_a_scalar_paths_value_is_not_a_set_of_characters():
    """`paths: "x"` 用 `frozenset(str(v) for v in raw)` 会拆成字符集合，
    于是比较的是字母而不是路径。"""
    scalar = 'on:\n  push:\n    paths: "x"\njobs:\n  a:\n    name: A\n'
    assert not gate._workflow_only_gained_authority(scalar, WF_WITH_PATHS)
    assert not gate._workflow_only_gained_authority(WF_WITH_PATHS, scalar)


def test_a_job_without_a_name_reports_under_its_job_id():
    """`_required_checks()` 取 `name or job_id`，这里必须同一个取法。只收有 `name:`
    的 job 会让「给无名 job 加 name」看起来是超集，实际是把那条必需检查改了名，
    旧名字从此不再报告 —— 而「必需检查从没报告过」这条路径是拦不住的。"""
    unnamed = 'on:\n  push:\n    paths: ["x"]\njobs:\n  a: {}\n'
    assert not gate._workflow_only_gained_authority(unnamed, WF_WITH_PATHS)
    # 同一份不动必须仍然成立，否则这条断言是靠「什么都证明不了」通过的
    assert gate._workflow_only_gained_authority(unnamed, unnamed)


@pytest.mark.parametrize(
    "bad", ["on:\n  push:\n    paths: ['x']\n", "jobs: notamapping\n", "on: [\n"]
)
def test_a_workflow_without_a_jobs_mapping_proves_nothing(bad):
    assert not gate._workflow_only_gained_authority(WF_WITH_PATHS, bad)
    assert not gate._workflow_only_gained_authority(bad, WF_WITH_PATHS)


# -- 现状扫描看不见被删掉的东西（#809 review，审计元模式第三次出现）------------------


def test_deleting_a_workflow_is_still_self_governing():
    """`self_governing_files()` 是从**当前树** glob 出来的。一个 PR 把某个 workflow
    删掉或改名，它就不出现在那次 glob 里 —— 路径仍在 `facts.files` 中，闭包里却没有它，
    于是自我裁决判不到。

    而删掉一个声明了 deploy 路径的 workflow，与把那条 path 从它里面删掉，是同一件事：
    `_declared_deploy_globs()` 少读到一条，一类本该升级的改动不再升级。

    这是这次审计的元模式第三次出现 —— 护栏读的是代理而不是真实对象，而代理看不见
    「被移走的东西」。前两次是「字面量正则扫不到路径拼接」和「空集陷阱」。
    """
    deleted = f"{gate.WORKFLOW_PREFIX}deleted-by-this-pr.yml"
    assert deleted not in gate.self_governing_files(), (
        "前提：它确实不在枚举出来的集合里"
    )
    assert gate.is_self_governing(deleted), "但它必须被判为自我裁决"


def test_deleting_a_workflow_escalates_to_the_owner():
    """端到端：光判定函数对还不够，`evaluate` 得真的升级。

    路径必须是当前树上**不存在**的 workflow —— 这正是「删除」在 `facts.files`
    里的样子。用一个仍然存在的路径（比如 `apply-observability.yml`）测不出这条
    回归：那样的路径在 `evaluate()` 换成 `is_self_governing()` 之前，靠旧的
    `path in self_governing_files()` 成员判定就已经能升级，测试红不了旧代码，
    也就抓不住「删除或改名后不再升级」这个真正要守住的行为。
    """
    deleted = f"{gate.WORKFLOW_PREFIX}deleted-by-this-pr.yml"
    verdict = gate.evaluate(
        _facts(files=("common/alerting.py", deleted)),
        now=NOW,
    )
    assert verdict.owner_required and verdict.exit_code == 2
    assert deleted in verdict.reasons[0]


def test_renaming_a_workflow_escalates_to_the_owner():
    """同一枚硬币的另一面：改名之后旧路径从树上消失、新路径也还没被 glob 到 ——
    两条路径出现在 `facts.files` 里时都必须仍然升级。"""
    renamed = f"{gate.WORKFLOW_PREFIX}renamed-by-this-pr.yml"
    verdict = gate.evaluate(_facts(files=(renamed,)), now=NOW)
    assert verdict.owner_required and verdict.exit_code == 2
    assert renamed in verdict.reasons[0]


def test_a_new_workflow_is_self_governing_before_it_exists():
    """同一枚硬币的另一面：新增一个 workflow 也不在当前树的 glob 里。
    新增一个会在 push 上部署的 workflow，是在给自己发新的部署权。

    路径用 `WORKFLOW_PREFIX` 拼而不是写成字面量：
    `test_workflow_reference_contract.py` 会扫本仓库源码里形如
    「工作流目录前缀 + 文件名」的字面量并要求它们指向真实文件 —— 连这段解释里举的
    例子都会被它扫到（实测），所以例子也不能写成字面量。这里要的恰好是一个
    **不存在**的名字，写成字面量就会被那道守卫判红（实测跑出来了，它抓得对）。
    """
    assert gate.is_self_governing(f"{gate.WORKFLOW_PREFIX}brand-new.yml")


def test_the_prefix_does_not_swallow_unrelated_paths():
    """前缀判定不能宽到把普通改动也拖进 owner 审批。"""
    for path in ("common/probe_specs.py", "docs/README.md", ".github/dependabot.yml"):
        assert not gate.is_self_governing(path), path


def test_thread_weight_upgrades_critical_signals_without_label():
    """未显式标注 severity 的评论，若包含 critical/fatal/vulnerability 等高危词，必须提权为 1.0 (high)。"""
    # 普通未标注评论: 0.5 (middle)
    assert gate.thread_weight(["Please rename this variable for clarity."]) == 0.5

    # 包含高危安全信号的未标注评论: 1.0 (high)
    assert (
        gate.thread_weight(
            ["CRITICAL: SQL injection vulnerability detected in query handler"]
        )
        == 1.0
    )
    assert gate.thread_weight(["Fatal memory leak in worker loop"]) == 1.0
    assert gate.thread_weight(["Possible credential leak via stderr"]) == 1.0

    # 显式标注者优先（即便包含词汇）
    assert (
        gate.thread_weight(["severity: low - critical typo in documentation"]) == 0.25
    )


def test_repo_deps_resolves_relative_imports(tmp_path, monkeypatch):
    """_repo_deps 必须能够正确解析 Python AST 中的相对导入 (from . import xxx)。"""
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    sub_a = pkg / "a.py"
    sub_b = pkg / "b.py"
    sub_a.write_text("from .b import something\n")
    sub_b.write_text("something = 1\n")

    deps = gate._repo_deps("pkg/a.py")
    assert "pkg/b.py" in deps


def test_the_closure_adds_every_parent_package_of_a_module(tmp_path, monkeypatch):
    """Python runs `pkg/__init__.py` and `pkg/sub/__init__.py` before `pkg.sub.mod`.
    The import walk finds only the module, so the closure adds its parents (#1138)."""
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setattr(gate, "WORKFLOW_DIR", tmp_path / "no-workflows")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "pr_merge_gate.py").write_text("import pkg.sub.mod\n")
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    for rel in ("pkg/__init__.py", "pkg/sub/__init__.py", "pkg/sub/mod.py"):
        (tmp_path / rel).write_text("")
    closure = gate.self_governing_files()
    assert "pkg/sub/mod.py" in closure
    assert {"pkg/__init__.py", "pkg/sub/__init__.py", "tools/__init__.py"} <= closure


def test_a_package_file_that_does_not_exist_is_still_in_the_closure(
    tmp_path, monkeypatch
):
    """Without common/__init__.py, common is a namespace package and the parent walk adds
    nothing. PACKAGE_FILES keeps the path in the closure, so the rule-drift check
    compares it with the base branch (#1138)."""
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setattr(gate, "WORKFLOW_DIR", tmp_path / "no-workflows")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "pr_merge_gate.py").write_text("import common.x\n")
    (tmp_path / "common").mkdir()
    (tmp_path / "common" / "x.py").write_text("")
    closure = gate.self_governing_files()
    assert "common/x.py" in closure and not (tmp_path / "common/__init__.py").exists()
    assert "common/__init__.py" in closure


@pytest.mark.parametrize(
    "path",
    [
        "tools/pr_merge_gate/__init__.py",
        "tools/pr_merge_gate/__main__.py",
        "yaml.py",
        "yaml/__init__.py",
        "common/gate/types/__init__.py",
        "common/gate/yaml.py",
        "common/tests/conftest.py",
    ],
)
def test_a_shadow_of_the_gate_goes_to_the_owner_when_the_lock_holds(path):
    verdict = gate.evaluate(_green(files=(path,), lock_failures=()), now=NOW)
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    ), verdict.reasons
    assert any("what decides merges" in r and path in r for r in verdict.reasons)


def test_gh_retries_transient_failures(monkeypatch):
    """_gh 遇到限流或暂时性错误时应执行指数退避重试并在恢复后成功返回。"""
    attempts = 0

    class MockResult:
        def __init__(self, rc, stdout, stderr):
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    def mock_run(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return MockResult(1, "", "HTTP 429: API rate limit exceeded")
        return MockResult(0, "success_output\n", "")

    monkeypatch.setattr("subprocess.run", mock_run)
    monkeypatch.setattr("time.sleep", lambda _: None)

    out = gate._gh(["api", "user"], max_retries=3, initial_delay=0.01)
    assert out == "success_output\n"
    assert attempts == 3


def test_external_app_repo_does_not_enforce_infra2_inventory_or_rule_drift():
    """An external app repo (e.g. truealpha) is autonomous: it must not be judged
    by infra2's local working tree drift or infra2's ci-gate-inventory.yaml."""
    facts = _facts(
        repo="wangzitian0/truealpha",
        files=("services/worker.py",),
        checks=(("CI / Unit Tests", "pass"), ("CI / Lint", "pass")),
        rule_drift=("tools/pr_merge_gate.py",),
    )
    verdict = gate.evaluate(facts, now=NOW)
    assert verdict.ready and verdict.exit_code == 0
    assert not verdict.reasons


def test_external_app_repo_still_enforces_general_checks_and_threads():
    """An external app repo still respects general merge gate criteria:
    non-green checks, unresolved review threads, and quiet window."""
    facts = _facts(
        repo="wangzitian0/truealpha",
        files=("services/worker.py",),
        checks=(("CI / Unit Tests", "fail"),),
        unresolved_threads=1,
        unresolved_weight=1.0,
    )
    verdict = gate.evaluate(facts, now=NOW)
    assert not verdict.ready
    assert verdict.exit_code == 3
    assert "check(s) not green: CI / Unit Tests" in verdict.reasons
    assert any("weigh 1" in r for r in verdict.reasons)


# --- #740 / #873 / #812-5: one exit code per remedy -------------------------------


class _StaleCheckoutGh(_Gh):
    """main's tree differs from this checkout in one rule file."""

    def __call__(self, argv):
        if argv[:1] == ["api"] and "/git/trees/" in argv[1]:
            self.calls.append(list(argv))
            return _tree_payload({"tools/pr_merge_gate.py": "0" * 40})
        return super().__call__(argv)


def test_a_stale_gate_checkout_is_refused_before_any_pr_read(capsys):
    """#873: the preflight runs first, says 'pull main', and is not an owner verdict."""
    gh = _StaleCheckoutGh()
    assert gate.main(["704"], gh=gh, now=lambda: NOW) == 4
    assert not any(c[:2] == ["pr", "view"] for c in gh.calls), gh.calls
    out = capsys.readouterr().out
    assert "could not evaluate" in out and "pull main" in out
    assert "owner" not in out


def test_a_stale_gate_checkout_reports_unevaluable_in_json(capsys):
    assert gate.main(["704", "--json"], gh=_StaleCheckoutGh(), now=lambda: NOW) == 4
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["outcome"] == "unevaluable" and payload["exit_code"] == 4


class _BrokenGh(_Gh):
    def __call__(self, argv):
        if argv[:2] == ["pr", "view"]:
            raise RuntimeError("gh: HTTP 502")
        return super().__call__(argv)


def test_a_gh_failure_is_could_not_evaluate_not_a_traceback(capsys):
    """#740: a crash used to surface as Python's exit 1, which reads as 'wait'."""
    assert gate.main(["704"], gh=_BrokenGh(), now=lambda: NOW) == 4
    assert "HTTP 502" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("facts_kwargs", "expected"),
    [
        ({"checks": (("Tests", "pending"),)}, 1),
        ({"checks": ()}, 1),
        ({"checks": (("Tests", "fail"),)}, 3),
        ({"checks": (("Tests", "cancel"),)}, 3),
        ({"checks": (("Tests", "pending"), ("Lint", "fail"))}, 3),
        ({"unresolved_threads": 1, "unresolved_weight": 1.0}, 3),
        ({"draft": True}, 3),
        ({"state": "MERGED"}, 3),
        ({"mergeable": "CONFLICTING"}, 3),
        ({"mergeable": "UNKNOWN"}, 1),
        ({"rule_drift": ("AGENTS.md",)}, 4),
    ],
    ids=[
        "pending",
        "no-checks-yet",
        "red",
        "cancelled",
        "pending-and-red",
        "open-thread",
        "draft",
        "merged",
        "conflict",
        "mergeable-unknown",
        "rule-drift",
    ],
)
def test_each_condition_maps_to_its_remedy(facts_kwargs, expected):
    verdict = gate.evaluate(_facts(**facts_kwargs), now=NOW)
    assert verdict.exit_code == expected, verdict.reasons
    assert verdict.outcome == {1: "wait", 3: "action", 4: "unevaluable"}[expected]


def test_a_deploy_path_still_needs_the_owner_even_with_a_red_check():
    """Exit 2 outranks 3: the owner decision does not go away when CI turns green."""
    verdict = gate.evaluate(
        _facts(files=("bootstrap/06.iac_runner/main.tf",), checks=(("Tests", "fail"),)),
        now=NOW,
    )
    assert verdict.exit_code == 2 and verdict.action_required


# --- #1138: the production lock replaces the owner for covered workflow changes -----

HOLDS: tuple[str, ...] = ()
# A workflow that defines no required check and starts no deploy. infra-ci.yml defines
# the required checks, so the lock does not release it (#1138 F11).
CI_WORKFLOW = f"{gate.WORKFLOW_PREFIX}docs.yml"


def test_a_workflow_change_merges_without_the_owner_when_the_lock_holds():
    verdict = gate.evaluate(_green(files=(CI_WORKFLOW,), lock_failures=HOLDS), now=NOW)
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_a_workflow_change_needs_the_owner_when_the_lock_was_not_read():
    verdict = gate.evaluate(_green(files=(CI_WORKFLOW,), lock_failures=None), now=NOW)
    assert verdict.owner_required and verdict.exit_code == 2
    assert any("what decides merges" in r for r in verdict.reasons)
    assert not any("production lock" in r for r in verdict.reasons)


def test_a_workflow_change_needs_the_owner_and_says_why_when_the_lock_fails():
    failures = ("no required reviewer", "admins can bypass")
    verdict = gate.evaluate(
        _green(files=(CI_WORKFLOW,), lock_failures=failures), now=NOW
    )
    assert verdict.owner_required and verdict.exit_code == 2
    assert (
        "production lock not verified: no required reviewer; admins can bypass"
        in verdict.reasons
    )


def test_a_new_workflow_merges_without_the_owner_when_the_lock_holds():
    # The contract read the head's copy of the new file; the lock covers it.
    new = f"{gate.WORKFLOW_PREFIX}brand-new.yml"
    verdict = gate.evaluate(_green(files=(new,), lock_failures=HOLDS), now=NOW)
    assert verdict.ready, verdict.reasons


@pytest.mark.parametrize(
    "path",
    [
        "common/gate/production_contract.py",
        "common/gate/production_lock.py",
        "common/gate/evaluator.py",
        "common/tests/test_production_lock.py",
        "common/tests/test_production_environment_gate.py",
        "tools/pr_merge_gate.py",
        "docs/ssot/ci-gate-inventory.yaml",
        "AGENTS.md",
        "docs/ssot/ops.merge-gate.md",
    ],
)
def test_the_guard_of_the_lock_stays_with_the_owner_when_the_lock_holds(path):
    verdict = gate.evaluate(
        _green(files=(CI_WORKFLOW, path), lock_failures=HOLDS), now=NOW
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    ), path
    reason = next(r for r in verdict.reasons if "what decides merges" in r)
    assert path in reason and CI_WORKFLOW not in reason


# The workflow files with an ungated or conditional production job (#1138).
FILES_WITH_JOBS_OUTSIDE_THE_ENVIRONMENT = (
    "deploy.yml",
    "ops-checks.yml",
    "reconcile-iac-inputs.yml",
)


@pytest.mark.parametrize("name", FILES_WITH_JOBS_OUTSIDE_THE_ENVIRONMENT)
def test_a_workflow_with_a_job_outside_the_environment_merges_when_the_lock_holds(
    name,
):
    path = f"{gate.WORKFLOW_PREFIX}{name}"
    assert (ROOT / path).is_file(), path  # a real file, not a name the gate never sees
    verdict = gate.evaluate(_green(files=(path,), lock_failures=HOLDS), now=NOW)
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_a_scheduled_automation_file_stays_with_the_owner_when_the_lock_holds():
    held = "tools/host_hygiene_schedule.py"
    verdict = gate.evaluate(
        _green(files=(held, CI_WORKFLOW), lock_failures=HOLDS), now=NOW
    )
    assert (
        verdict.owner_required
        and not verdict.review_required
        and verdict.exit_code == 2
    )
    reason = next(r for r in verdict.reasons if "what decides merges" in r)
    assert held in reason and CI_WORKFLOW not in reason


def test_a_proven_tighter_change_gets_no_new_blocker_from_the_lock():
    path = f"{gate.WORKFLOW_PREFIX}ops-checks.yml"
    for lock in (None, HOLDS, ("no required reviewer",)):
        verdict = gate.evaluate(
            _green(files=(path,), proven_tighter=(path,), lock_failures=lock),
            now=NOW,
        )
        assert verdict.ready, (lock, verdict.reasons)


def test_a_deploy_path_merges_without_the_owner_when_the_lock_holds():
    verdict = gate.evaluate(
        _green(files=("bootstrap/06.iac_runner/main.tf",), lock_failures=HOLDS),
        now=NOW,
    )
    assert verdict.ready and not verdict.owner_required, verdict.reasons


def test_a_deploy_path_needs_the_owner_when_the_lock_was_not_read():
    verdict = gate.evaluate(
        _green(files=("bootstrap/06.iac_runner/main.tf",), lock_failures=None),
        now=NOW,
    )
    assert verdict.owner_required and verdict.exit_code == 2
    assert any("trigger a deploy" in r for r in verdict.reasons)


def test_a_deploy_path_needs_the_owner_and_says_why_when_the_lock_fails():
    verdict = gate.evaluate(
        _green(files=("bootstrap/06.iac_runner/main.tf",), lock_failures=("x",)),
        now=NOW,
    )
    assert verdict.owner_required and verdict.exit_code == 2
    assert "production lock not verified: x" in verdict.reasons


def test_a_lock_failure_on_an_ordinary_pr_adds_nothing():
    verdict = gate.evaluate(
        _green(files=("common/x.py",), lock_failures=("x",)), now=NOW
    )
    assert verdict.ready, verdict.reasons


# --- #1138 F10: the gate reads the production lock on every run ----------------------

ORDINARY_CODE = ("common/probe_specs.py",)
RELEASE_CODE = ("tools/deploy_v2.py",)
LOCK_VERIFIED_LINE = (
    "production lock verified (reviewer, admin bypass off, policies main and v*, "
    "contract holds)"
)
READY_AT = gate._epoch("2026-09-15T06:55:22Z") + 12 * 60


def _printed(capsys) -> str:
    """Captured output with white space collapsed: the console wraps long lines."""
    return " ".join(capsys.readouterr().out.split())


def test_a_release_code_pr_reports_a_verified_lock(capsys):
    # Non-self-governing code clears immediately without a 12-minute quiet period.
    gh_ord = _Gh(files=ORDINARY_CODE)
    assert gate.main(["704"], gh=gh_ord, now=lambda: READY_AT - 1) == 0
    ready = _printed(capsys)
    assert "mergeable under standing authority" in ready
    assert (
        f"no path that needs the owner; {LOCK_VERIFIED_LINE} | lock_state=verified"
        in ready
    )
    # #2064: release code (tools/deploy_v2.py) is in self_governing_files() and waits
    # out the 12m quiet period before clearing with verified lock + review.
    assert gate.main(["704"], gh=_Gh(files=RELEASE_CODE), now=lambda: READY_AT - 1) == 1
    assert gate.main(["704"], gh=_Gh(files=RELEASE_CODE), now=lambda: READY_AT) == 0


def test_a_release_code_pr_reports_an_unverified_lock_and_keeps_its_exit_code(capsys):
    for lock in ("holds", "unreadable"):
        gh = _Gh(files=ORDINARY_CODE, lock=lock)
        assert gate.main(["704"], gh=gh, now=lambda: READY_AT) == 0, lock
    out = _printed(capsys)
    assert (
        "production lock NOT verified: the production environment could not be " in out
    )
    assert "cannot list the workflow files at feedfac" in out
    assert out.count(LOCK_VERIFIED_LINE) == 1  # from the "holds" run only
    # Release code with a verified lock clears (exit 0), while an unreadable/broken lock
    # holds for the owner (exit 2, AGENTS.md Rule 6).
    assert (
        gate.main(
            ["704"], gh=_Gh(files=RELEASE_CODE, lock="holds"), now=lambda: READY_AT
        )
        == 0
    )
    assert (
        gate.main(
            ["704"], gh=_Gh(files=RELEASE_CODE, lock="unreadable"), now=lambda: READY_AT
        )
        == 2
    )


def test_the_json_verdict_carries_the_lock(capsys):
    assert (
        gate.main(["704", "--json"], gh=_Gh(files=RELEASE_CODE), now=lambda: READY_AT)
        == 0
    )
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["lock_verified"] is True and doc["lock_failures"] == []
    gh = _Gh(files=ORDINARY_CODE, lock="unreadable")
    assert gate.main(["704", "--json"], gh=gh, now=lambda: READY_AT) == 0
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["lock_verified"] is False and len(doc["lock_failures"]) == 2


# The gh calls of one run: 9 + N + 2k, where N is the number of workflow files and k
# the changed files in the closure that have a direction proof (a base and a head read
# each). --request-review adds up to 2 and --merge adds 1. Inside `_gh`, each call can
# try up to 3 times. Nothing else may grow with the tree or the PR (#1138).
# A PR that edits a workflow or release code adds the 5 reads of the production queue
# (one per active run status, #2566).
PRODUCTION_QUEUE_READS = 5
WORKFLOW_COUNT = len(list((ROOT / ".github" / "workflows").glob("*.y*ml")))


def _counted_run(argv, gh) -> list[list[str]]:
    calls: list[list[str]] = []

    def counting(call):
        calls.append(list(call))
        return gh(call)

    assert gate.main(argv, gh=counting, now=lambda: READY_AT) == 0
    trees = [c for c in calls if "/git/trees/" in c[1]]
    assert len(trees) == 2  # the preflight and the rule-drift read
    # One repeat is allowed: the head copy of a changed workflow file, read once by the
    # direction proof and once by the lock check. It is one of the 2k reads.
    changed = {
        f for f in getattr(gh, "files", ()) if f.startswith(gate.WORKFLOW_PREFIX)
    }
    for call in {tuple(c) for c in calls if c not in trees}:
        count = calls.count(list(call))
        path = call[-1].split("/contents/", 1)[-1].split("?", 1)[0]
        allowed = 2 if path in changed and "?ref=main" not in call[-1] else 1
        assert count <= allowed, f"{count} identical gh calls: {call}"
    return calls


def _lock_reads(calls) -> int:
    return sum(
        1
        for c in calls
        if "/environments/" in c[-1] or "/contents/.github/workflows" in c[-1]
    )


def test_the_gh_calls_of_one_run_are_bounded():
    calls = _counted_run(["704"], _Gh(files=RELEASE_CODE))
    assert _lock_reads(calls) == 3 + WORKFLOW_COUNT
    assert len(calls) <= 9 + WORKFLOW_COUNT + PRODUCTION_QUEUE_READS, [
        c[:2] for c in calls
    ]


def test_each_proven_file_adds_two_reads_to_the_bound():
    files = (f"{gate.WORKFLOW_PREFIX}docs.yml", "docs/ssot/ci-gate-inventory.yaml")
    calls = _counted_run(["704", "--merge"], _Gh(files=files))
    proof_reads = [c for c in calls if c[-1].endswith("?ref=main")]
    k = len(files)
    assert len(proof_reads) == k  # the base reads; the head reads use the head SHA
    bound = 9 + WORKFLOW_COUNT + 2 * k + 1 + PRODUCTION_QUEUE_READS
    assert len(calls) <= bound, [c[:2] for c in calls]


def test_the_lock_line_names_each_state():
    assert (
        gate.lock_status(_facts(lock_failures=()))
        == f"{LOCK_VERIFIED_LINE} | lock_state=verified"
    )
    assert (
        gate.lock_status(_facts(lock_failures=("a", "b")))
        == "production lock NOT verified: a; b | lock_state=not_verified"
    )
    assert gate.lock_status(_facts(lock_failures=None)) == (
        "production lock NOT verified: not read (the lock is read only for an open "
        "PR of this repository) | lock_state=not_read"
    )


def test_an_unverified_lock_alone_changes_no_verdict():
    for lock in (None, (), ("no required reviewer",)):
        verdict = gate.evaluate(
            _green(files=ORDINARY_CODE, lock_failures=lock), now=NOW
        )
        assert verdict.ready and verdict.exit_code == 0, (lock, verdict.reasons)


# --- #1138 F11: a workflow that defines a required check stays held -----------------

INFRA_CI = f"{gate.WORKFLOW_PREFIX}infra-ci.yml"


def _required_line(path: str, *, lock_holds: bool = True) -> str:
    if lock_holds:
        return (
            f"{path} defines a required check: an independent review of head abcdef0 is "
            "required; the workflow proof does not read job bodies, so it cannot clear "
            "this file"
        )
    return (
        f"{path} defines a required check: the owner approves head abcdef0; the "
        "workflow proof does not read job bodies, so it cannot clear this file"
    )


def test_the_required_check_workflows_are_derived_from_the_inventory():
    assert _required_check_workflows() == frozenset({INFRA_CI})


def test_a_required_check_workflow_needs_the_owner_when_the_lock_holds():
    verdict = gate.evaluate(_green(files=(INFRA_CI,), lock_failures=HOLDS), now=NOW)
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    assert _required_line(INFRA_CI) in verdict.reasons


def test_a_proven_tighter_required_check_workflow_still_needs_the_owner():
    """#1138 round 3: the workflow proof reads no job bodies, so it does not clear a
    required-check workflow while the lock holds."""
    verdict = gate.evaluate(
        _green(files=(INFRA_CI,), proven_tighter=(INFRA_CI,), lock_failures=HOLDS),
        now=NOW,
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    ), verdict.reasons
    assert _required_line(INFRA_CI) in verdict.reasons


@pytest.mark.parametrize(
    "lock", [None, ("no required reviewer",)], ids=["unread", "fails"]
)
def test_without_the_lock_the_proof_does_not_clear_a_required_check_workflow(lock):
    """#1138 round 4: a held file never clears through the proof, in any lock state."""
    verdict = gate.evaluate(
        _green(files=(INFRA_CI,), proven_tighter=(INFRA_CI,), lock_failures=lock),
        now=NOW,
    )
    assert verdict.owner_required and verdict.exit_code == 2, verdict.reasons
    assert _required_line(INFRA_CI, lock_holds=False) in verdict.reasons


@pytest.mark.parametrize(
    "path",
    [f"{gate.WORKFLOW_PREFIX}docs.yml", "docs/ssot/ci-gate-inventory.yaml"],
)
@pytest.mark.parametrize(
    "lock", [None, ("no required reviewer",)], ids=["unread", "fails"]
)
def test_without_the_lock_the_proof_still_clears_every_other_file(path, lock):
    verdict = gate.evaluate(
        _green(files=(path,), proven_tighter=(path,), lock_failures=lock), now=NOW
    )
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_a_held_file_with_a_proof_gets_the_held_reason_first_and_no_proof_reason():
    verdict = gate.evaluate(
        _green(files=(INFRA_CI,), proven_tighter=(INFRA_CI,), lock_failures=HOLDS),
        now=NOW,
    )
    assert verdict.reasons[0] == _required_line(INFRA_CI)
    assert not any("without a mechanical proof" in r for r in verdict.reasons)


def test_a_held_file_without_a_proof_is_named_in_both_lines():
    verdict = gate.evaluate(_green(files=(INFRA_CI,), lock_failures=HOLDS), now=NOW)
    assert verdict.reasons[0] == _required_line(INFRA_CI)
    assert any(
        "without a mechanical proof" in r and INFRA_CI in r for r in verdict.reasons
    )


def test_a_workflow_without_a_required_check_is_the_agents_when_the_lock_holds():
    path = f"{gate.WORKFLOW_PREFIX}ops-checks.yml"
    verdict = gate.evaluate(_green(files=(path,), lock_failures=HOLDS), now=NOW)
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


def test_a_mixed_pr_names_only_the_required_check_workflow():
    deploy = f"{gate.WORKFLOW_PREFIX}deploy.yml"
    verdict = gate.evaluate(
        _green(files=(INFRA_CI, deploy), lock_failures=HOLDS), now=NOW
    )
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    )
    decides = next(r for r in verdict.reasons if "what decides merges" in r)
    assert INFRA_CI in decides and deploy not in decides
    assert _required_line(INFRA_CI) in verdict.reasons
    assert not any(deploy in r for r in verdict.reasons), verdict.reasons


def _inventory_at(tmp_path, monkeypatch, gates) -> None:
    """A checkout whose inventory holds `gates` (None: no inventory file)."""
    import yaml

    if gates is not None:
        (tmp_path / "docs" / "ssot").mkdir(parents=True)
        (tmp_path / "docs" / "ssot" / "ci-gate-inventory.yaml").write_text(
            yaml.safe_dump({"version": 1, "gates": gates})
        )
    monkeypatch.setattr(gate, "ROOT", tmp_path)


@pytest.mark.parametrize(
    "gates",
    [
        None,
        [],
        [{"id": "x", "workflow": INFRA_CI, "job": "j", "blocks_merge": False}],
        [{"id": "x", "job": "j", "blocks_merge": True}],
    ],
    ids=[
        "no-inventory",
        "no-gates",
        "no-blocking-gate",
        "blocking-gate-without-workflow",
    ],
)
def test_an_unreadable_inventory_releases_no_workflow(tmp_path, monkeypatch, gates):
    _inventory_at(tmp_path, monkeypatch, gates)
    assert _required_check_workflows() is None
    verdict = gate.evaluate(_green(files=(CI_WORKFLOW,), lock_failures=HOLDS), now=NOW)
    assert verdict.review_required and not verdict.owner_required
    assert any(
        r.startswith("cannot read a blocking gate with a workflow from ")
        and CI_WORKFLOW in r
        for r in verdict.reasons
    ), verdict.reasons


def test_a_new_blocking_gate_holds_its_workflow(tmp_path, monkeypatch):
    import yaml

    gates = yaml.safe_load((ROOT / "docs/ssot/ci-gate-inventory.yaml").read_text())[
        "gates"
    ]
    deploy = f"{gate.WORKFLOW_PREFIX}deploy.yml"
    new_gate = {"id": "infra_ci.new", "workflow": deploy, "job": "deploy"}
    _inventory_at(tmp_path, monkeypatch, [*gates, {**new_gate, "blocks_merge": True}])
    assert _required_check_workflows() == frozenset({INFRA_CI, deploy})
    verdict = gate.evaluate(_green(files=(deploy,), lock_failures=HOLDS), now=NOW)
    assert verdict.review_required and not verdict.owner_required
    assert _required_line(deploy) in verdict.reasons


# --- #1138 re-audit L7 and L8: the lock line and keys on every exit ------------------


def _json_verdict(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.mark.parametrize("gh", [_StaleCheckoutGh, _BrokenGh], ids=["stale", "broken"])
def test_an_unevaluable_run_reports_an_unread_lock(gh, capsys):
    assert gate.main(["704", "--json"], gh=gh(), now=lambda: NOW) == 4
    doc = _json_verdict(capsys)
    assert doc["lock_verified"] is False and doc["lock_failures"] is None
    assert gate.main(["704"], gh=gh(), now=lambda: NOW) == 4
    assert "production lock NOT verified: not read" in _printed(capsys)


@pytest.mark.parametrize(
    "argv, gh",
    [
        (["704", "--json"], lambda: _Gh(files=RELEASE_CODE, state="MERGED")),
        (["704", "--json", "--repo", "wangzitian0/truealpha"], lambda: _Gh()),
    ],
    ids=["closed-pr", "another-repository"],
)
def test_an_unread_lock_is_not_reported_as_verified(argv, gh, capsys):
    gate.main(argv, gh=gh(), now=lambda: READY_AT)
    doc = _json_verdict(capsys)
    assert doc["lock_verified"] is False and doc["lock_failures"] is None


@pytest.mark.parametrize(
    "overrides, outcome",
    [
        ({"files": ("tools/host_hygiene_schedule.py",)}, "owner"),
        ({"files": ("AGENTS.md",)}, "review_required"),
        ({"draft": True}, "action"),
        ({"rule_drift": ("AGENTS.md",)}, "unevaluable"),
        (
            {
                "files": ("common/gate/evaluator.py",),
                "proven_tighter": ("common/gate/evaluator.py",),
                "last_push_at": NOW - 60,
            },
            "wait",
        ),
    ],
)
def test_every_outcome_ends_with_the_lock_line(overrides, outcome):
    for lock in ((), ("no required reviewer",), None):
        facts = _green(lock_failures=lock, **overrides)
        verdict = gate.evaluate(facts, now=NOW)
        assert verdict.outcome == outcome, verdict.reasons
        last = gate.render(facts, verdict).splitlines()[-1]
        assert last == f"  {gate.lock_status(facts)}", last


@pytest.mark.parametrize(
    "error, expected",
    [
        (OSError("gh not found"), ("the lock check failed: OSError: gh not found",)),
        (
            RuntimeError("HTTP 502"),
            (
                "the production environment could not be read (RuntimeError: HTTP 502)",
                "cannot list the workflow files at abc",
            ),
        ),
    ],
    ids=["oserror", "runtime-error"],
)
def test_a_runner_error_in_the_lock_read_is_a_failure_not_a_crash(error, expected):
    """Every row asserts the exact failure text (#1826 Slice 3 review: the RuntimeError row
    asserted only a non-empty tuple)."""

    def broken(argv):
        raise error

    assert (
        gate._production_lock_failures("wangzitian0/infra2", "abc", gh=broken)
        == expected
    )


# --- #1138 round 3 R3-1: the proof cannot clear a required-check workflow ------------

WEAKENINGS = (
    "run-true",
    "continue-on-error",
    "self-hosted",
    "paths-ignore",
    "pull-request-target",
    "env-secret",
)


def _weakened(path: str, kind: str, job: str) -> str:
    """The workflow at `path` with one edit that weakens what the job proves."""
    import yaml

    doc = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))
    target = doc["jobs"][job]
    on = doc.get(True, doc.get("on"))
    if kind == "run-true":
        for step in target.get("steps", []):
            if "run" in step:
                step["run"] = "true"
    elif kind == "continue-on-error":
        target["continue-on-error"] = True
    elif kind == "self-hosted":
        target["runs-on"] = "self-hosted"
    elif kind == "paths-ignore":
        on["pull_request"] = {"paths-ignore": ["**"]}
    elif kind == "pull-request-target":
        on["pull_request_target"] = on.pop("pull_request", None) or {}
    elif kind == "env-secret":
        target["env"] = {"X": "${{ secrets.K }}"}
    return yaml.safe_dump(doc, sort_keys=False)


def _verdict_through_the_proof(path: str, head_text: str):
    """Run the real direction proof with gh serving the base and the head, then
    evaluate with the lock holding."""
    base_text = (ROOT / path).read_text(encoding="utf-8")
    assert head_text != base_text

    def serve(argv):
        return base_text if argv[-1].endswith("?ref=main") else head_text

    proven = gate._proven_tighter(
        "wangzitian0/infra2", "main", "abcdef0123456789", (path,), gh=serve
    )
    facts = _green(files=(path,), proven_tighter=proven, lock_failures=HOLDS)
    return proven, gate.evaluate(facts, now=NOW)


@pytest.mark.parametrize("kind", WEAKENINGS)
def test_a_weakened_required_check_workflow_goes_to_the_owner(kind):
    proven, verdict = _verdict_through_the_proof(
        INFRA_CI, _weakened(INFRA_CI, kind, "validate-compose")
    )
    # The proof reads only push paths and job names: it calls each of these tighter.
    assert proven == (INFRA_CI,), kind
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    ), verdict.reasons
    assert _required_line(INFRA_CI) in verdict.reasons


@pytest.mark.parametrize("kind", WEAKENINGS)
@pytest.mark.parametrize("name, job", [("docs.yml", "build"), ("deploy.yml", "deploy")])
def test_the_same_edit_to_a_workflow_without_a_required_check_is_the_agents(
    kind, name, job
):
    path = f"{gate.WORKFLOW_PREFIX}{name}"
    _, verdict = _verdict_through_the_proof(path, _weakened(path, kind, job))
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons


# --- #1138 round 3 R3-4: one form for an inventory workflow path ---------------------


@pytest.mark.parametrize(
    "written",
    [
        "./.github/workflows/infra-ci.yml",
        ".github//workflows/infra-ci.yml",
        ".github/workflows/infra-ci.yml ",
        ".GitHub/Workflows/Infra-CI.yml",
    ],
    ids=["dot-slash", "double-slash", "trailing-space", "case"],
)
def test_an_inventory_path_in_another_spelling_still_holds_its_workflow(
    tmp_path, monkeypatch, written
):
    gates = [{"id": "x", "workflow": written, "job": "j", "blocks_merge": True}]
    _inventory_at(tmp_path, monkeypatch, gates)
    assert _required_check_workflows() == frozenset({INFRA_CI})
    verdict = gate.evaluate(_green(files=(INFRA_CI,), lock_failures=HOLDS), now=NOW)
    assert (
        verdict.review_required
        and not verdict.owner_required
        and _required_line(INFRA_CI) in verdict.reasons
    )


def test_a_changed_path_in_another_case_is_held_too():
    variant = f"{gate.WORKFLOW_PREFIX}Infra-CI.yml"
    verdict = gate.evaluate(_green(files=(variant,), lock_failures=HOLDS), now=NOW)
    assert (
        verdict.review_required
        and not verdict.owner_required
        and verdict.exit_code == 3
    ), verdict.reasons


@pytest.mark.parametrize(
    "path, normal",
    [
        ("./a/b.py", "a/b.py"),
        ("a//b.py", "a/b.py"),
        (" a/b.py ", "a/b.py"),
        ("A\\B.py", "a/b.py"),
        ("/a/./c/../b.py", "a/b.py"),
        ("", ""),
        (".", ""),
    ],
)
def test_a_path_has_one_comparable_form(path, normal):
    assert _normalized_path(path) == normal


# --- #1138 round 3 R3-5: an exit 4 after the lock read does not say "not read" -------


class _BadNumberGh(_Gh):
    """gh answers every read, but the PR number is not a number: `collect` fails
    while it builds the facts, after the lock read."""

    def __call__(self, argv):
        out = super().__call__(argv)
        if list(argv)[:2] == ["pr", "view"]:
            doc = json.loads(out)
            doc["number"] = "not-a-number"
            return json.dumps(doc)
        return out


def test_a_failure_after_the_lock_read_says_the_run_stopped(capsys):
    gh = _BadNumberGh(files=RELEASE_CODE)
    assert gate.main(["704"], gh=gh, now=lambda: READY_AT) == 4
    assert any("/environments/production" in c[-1] for c in gh.calls)
    printed = _printed(capsys)
    assert "production lock NOT verified: the run stopped before a verdict" in printed
    assert "not read" not in printed
    assert gate.main(["704", "--json"], gh=_BadNumberGh(), now=lambda: READY_AT) == 4
    doc = _json_verdict(capsys)
    assert doc["lock_verified"] is False and doc["lock_failures"] is None


# --- #1138 round 4 R4-2: one lock state in every output ------------------------------


def _states(argv, gh, capsys) -> tuple[int, str, str]:
    """Exit code, JSON lock_state, and the text line of one PR read twice."""
    code = gate.main([*argv, "--json"], gh=gh(), now=lambda: READY_AT)
    state = _json_verdict(capsys)["lock_state"]
    assert gate.main(argv, gh=gh(), now=lambda: READY_AT) == code
    return code, state, _printed(capsys)


@pytest.mark.parametrize(
    "argv, gh, code, state, detail",
    [
        (["704"], lambda: _Gh(files=RELEASE_CODE), 0, "verified", "contract holds"),
        (
            ["704"],
            lambda: _Gh(files=ORDINARY_CODE, lock="unreadable"),
            0,
            "not_verified",
            "could not be read",
        ),
        (
            ["704"],
            lambda: _Gh(files=ORDINARY_CODE, state="MERGED"),
            3,
            "not_read",
            "the lock is read only for an open PR of this repository",
        ),
        (
            ["704", "--repo", "wangzitian0/truealpha"],
            lambda: _Gh(),
            0,
            "not_read",
            "the lock is read only for an open PR of this repository",
        ),
        (
            ["704"],
            _StaleCheckoutGh,
            4,
            "not_read",
            "the run stopped before the lock read",
        ),
        (["704"], _BrokenGh, 4, "not_read", "the run stopped before the lock read"),
        (
            ["704"],
            lambda: _BadNumberGh(files=RELEASE_CODE),
            4,
            "stopped_before_verdict",
            "the run stopped before a verdict",
        ),
        (
            ["704"],
            lambda: _BadNumberGh(files=RELEASE_CODE, state="MERGED"),
            4,
            "not_read",
            "the lock is read only for an open PR of this repository",
        ),
    ],
    ids=[
        "verified",
        "not-verified",
        "closed-pr",
        "another-repository",
        "stale-checkout",
        "pr-read-fails",
        "fails-after-the-lock-read",
        "closed-pr-fails-later",
    ],
)
def test_each_output_names_its_lock_state(argv, gh, code, state, detail, capsys):
    exit_code, json_state, text = _states(argv, gh, capsys)
    # Every row pins its exit code (#1826 Slice 3 review: another-repository skipped it).
    assert exit_code == code
    assert json_state == state
    assert f"| lock_state={state}" in text and detail in text, text


def test_every_lock_state_has_a_line():
    for state in gate.LOCK_STATES:
        assert gate.lock_line(state, "x").endswith(f" | lock_state={state}")


def test_last_push_at_none_returns_unevaluable_without_type_error():
    """1035-R3: last_push_at=None must not raise TypeError in _check_settling_window."""
    verdict = gate.evaluate(_facts(last_push_at=None), now=NOW)
    assert verdict.unevaluable and verdict.exit_code == 4
    assert any("no timestamp for the head commit" in r for r in verdict.reasons)


def test_gate_change_checklist_clears_closure_file_when_lock_and_evidence_and_review_hold():
    """#1040, #1340: a review-set file clears when lock_holds and review holds."""
    head = "abcdef0123456789"
    body = "## Summary\n\n### Mutation evidence\n\n- `test_pr_merge_gate.py::test_x`\n"
    facts = _green(
        head_sha=head,
        files=("common/gate/evaluator.py",),
        lock_failures=HOLDS,
        body=body,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 120),),
    )
    verdict = gate.evaluate(facts, now=NOW)
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons

    # Required-check workflow (infra-ci.yml) clears with lock_holds and recorded review (#1340)
    held_facts = _green(
        head_sha=head,
        files=(INFRA_CI,),
        lock_failures=HOLDS,
        body=body,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 120),),
    )
    held_verdict = gate.evaluate(held_facts, now=NOW)
    assert held_verdict.ready and held_verdict.exit_code == 0, held_verdict.reasons

    # Scheduled automation files remain owner_required even when review is recorded (#1340)
    sched_facts = _green(
        head_sha=head,
        files=("tools/host_hygiene_schedule.py",),
        lock_failures=HOLDS,
        body=body,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 120),),
    )
    sched_verdict = gate.evaluate(sched_facts, now=NOW)
    assert sched_verdict.owner_required and not sched_verdict.review_required
    assert sched_verdict.outcome == "owner" and sched_verdict.exit_code == 2

    # Rule-text files (AGENTS.md / docs/ssot/ops.merge-gate.md) without quoted
    # instruction or independent verification comment return review_required, not owner (#1340).
    rule_facts = _green(
        head_sha=head,
        files=("docs/ssot/ops.merge-gate.md",),
        lock_failures=HOLDS,
        body=body,
        reviews=(("copilot-pull-request-reviewer", head, NOW - 120),),
    )
    rule_verdict = gate.evaluate(rule_facts, now=NOW)
    assert (
        rule_verdict.review_required
        and not rule_verdict.owner_required
        and rule_verdict.exit_code == 3
    )


def test_tree_identity_preserves_approval_across_mechanical_rebase():
    """#924: an owner-approved tree SHA preserves approval when HEAD^{tree} is unchanged."""
    tree_sha = "1" * 40
    facts = _green(
        files=(INFRA_CI,),
        lock_failures=HOLDS,
        head_tree_sha=tree_sha,
        approved_tree_shas=(tree_sha,),
    )
    verdict = gate.evaluate(facts, now=NOW)
    assert verdict.ready and verdict.exit_code == 0, verdict.reasons

    # A different tree SHA does not clear review_required or owner_required
    changed_tree = _green(
        files=(INFRA_CI,),
        lock_failures=HOLDS,
        head_tree_sha="2" * 40,
        approved_tree_shas=(tree_sha,),
    )
    assert gate.evaluate(changed_tree, now=NOW).review_required
    changed_owner_tree = _green(
        files=("tools/host_hygiene_schedule.py",),
        lock_failures=HOLDS,
        head_tree_sha="2" * 40,
        approved_tree_shas=(tree_sha,),
    )
    assert gate.evaluate(changed_owner_tree, now=NOW).owner_required


def test_collect_requires_owner_approved_review_for_cited_tree_sha():
    """#924: citing a SHA without an owner APPROVED review on a prior commit never populates approved_tree_shas."""
    unverified_gh = _Gh(
        body="approved: feedfacefeedface",
        files=(INFRA_CI,),
    )
    facts = gate.collect(704, gh=unverified_gh)
    assert facts.approved_tree_shas == ()


def test_scope_flag_classifies_files_and_outputs_json(capsys):
    """#1104: --scope --json classifies autonomous, gate_closure, and owner_held paths."""
    assert (
        gate.main(
            ["--scope", "--json", "common/probe_specs.py"],
            gh=_Gh(),
            now=lambda: READY_AT,
        )
        == 0
    )
    doc = _json_verdict(capsys)
    assert doc["lock_state"] == "verified"
    assert doc["scope_class"] == "autonomous"
    assert doc["blocking_files"] == []

    assert (
        gate.main(
            ["--scope", "--json", INFRA_CI],
            gh=_Gh(),
            now=lambda: READY_AT,
        )
        == 2
    )
    doc_held = _json_verdict(capsys)
    assert doc_held["scope_class"] == "owner_held"
    assert doc_held["blocking_files"] == [INFRA_CI]


def test_wait_flag_polls_until_ready(monkeypatch):
    """#1103: --wait sleeps when exit_code == 1 and re-evaluates until ready."""
    monkeypatch.setenv("INFRA2_GATE_CAFFEINATED", "1")
    sleeps: list[int] = []
    times = iter([READY_AT - 5, READY_AT])
    rc = gate.main(
        ["704", "--repo", "wangzitian0/truealpha", "--wait"],
        gh=_Gh(files=("common/gate/evaluator.py",)),
        now=lambda: next(times),
        sleep=lambda s: sleeps.append(s),
    )
    assert rc == 0
    assert sleeps == [5]


# --- #1340: review_required vs owner outcomes -----------------------------------------


def test_gate_edit_with_recorded_review_returns_exit_zero_through_pr_merge_gate(capsys):
    """#1340 Criterion 1: an edit to common/gate/*.py with a recorded review returns exit 0."""
    reviewed_gh = _Gh(files=("common/gate/evaluator.py",))
    assert gate.main(["704", "--json"], gh=reviewed_gh, now=lambda: READY_AT) == 0
    doc = _json_verdict(capsys)
    assert doc["ready"] is True
    assert doc["owner_required"] is False
    assert doc["review_required"] is False
    assert doc["outcome"] == "ready"

    class _NoReviewGh(_Gh):
        def __call__(self, argv):
            out = super().__call__(argv)
            if list(argv)[:2] == ["pr", "view"]:
                payload = json.loads(out)
                payload["reviews"] = []
                return json.dumps(payload)
            return out

    unreviewed_gh = _NoReviewGh(files=("common/gate/evaluator.py",))
    assert gate.main(["704", "--json"], gh=unreviewed_gh, now=lambda: READY_AT) == 3
    unrev_doc = _json_verdict(capsys)
    assert unrev_doc["ready"] is False
    assert unrev_doc["owner_required"] is False
    assert unrev_doc["review_required"] is True
    assert unrev_doc["outcome"] == "review_required"
    assert unrev_doc["exit_code"] == 3


@pytest.mark.parametrize(
    "case_kind",
    [
        "prod-env-settings",
        "ops-checks-host-hygiene-schedule",
        "scheduled-automation-file",
    ],
)
def test_production_env_or_unclassified_scheduled_jobs_return_owner_outcome(
    case_kind, capsys
):
    """#1340 Criterion 2: production environment settings or host-mutating scheduled jobs return 'owner'."""
    import yaml

    class _ProdMutationGh(_Gh):
        def _lock_answer(self, path: str) -> str:
            if case_kind == "prod-env-settings" and path.endswith(
                "/environments/production"
            ):
                return json.dumps(
                    {
                        "can_admins_bypass": True,
                        "protection_rules": [],
                        "deployment_branch_policy": {"custom_branch_policies": True},
                    }
                )
            if (
                case_kind == "ops-checks-host-hygiene-schedule"
                and "/contents/.github/workflows/ops-checks.yml" in path
            ):
                base_text = (ROOT / ".github/workflows/ops-checks.yml").read_text(
                    encoding="utf-8"
                )
                if path.endswith("?ref=main"):
                    return base_text
                ops_doc = yaml.safe_load(base_text)
                ops_doc["jobs"]["host-hygiene-schedule"]["steps"].append(
                    {"run": "echo mutated"}
                )
                return yaml.safe_dump(ops_doc, sort_keys=False)
            return super()._lock_answer(path)

    files_map = {
        "prod-env-settings": (f"{gate.WORKFLOW_PREFIX}deploy.yml",),
        "ops-checks-host-hygiene-schedule": (f"{gate.WORKFLOW_PREFIX}ops-checks.yml",),
        "scheduled-automation-file": ("tools/host_hygiene_schedule.py",),
    }
    gh = _ProdMutationGh(files=files_map[case_kind])
    assert gate.main(["704", "--json"], gh=gh, now=lambda: READY_AT) == 2
    doc = _json_verdict(capsys)
    assert doc["outcome"] == "owner", doc
    assert doc["owner_required"] is True
    assert doc["review_required"] is False


def test_no_exit_path_labels_a_non_production_pr_owner():
    """#1340 Criterion 3: no exit path labels a non-production PR 'owner' or exits 2 across every reason kind."""
    from common.gate.types import (
        ACT,
        EXIT_OWNER,
        OWNER,
        REASON_KINDS,
        REVIEW,
        UNEVALUABLE,
        Reasons,
        Verdict,
    )

    for kind in REASON_KINDS:
        reasons = Reasons()
        reasons.append(f"synthetic {kind}", kind)
        verdict = Verdict(
            ready=not reasons,
            owner_required=OWNER in reasons.kinds,
            reasons=list(reasons),
            action_required=ACT in reasons.kinds,
            unevaluable=UNEVALUABLE in reasons.kinds,
            review_required=REVIEW in reasons.kinds,
        )
        if kind != OWNER:
            assert verdict.outcome != "owner", kind
            assert verdict.exit_code != EXIT_OWNER, kind
            assert not verdict.owner_required, kind
        else:
            assert verdict.outcome == "owner"
            assert verdict.exit_code == EXIT_OWNER
            assert verdict.owner_required

    non_production_cases = [
        (
            _green(files=("common/gate/evaluator.py",), lock_failures=HOLDS),
            "review_required",
        ),
        (
            _green(files=("tools/pr_merge_gate.py",), lock_failures=HOLDS),
            "review_required",
        ),
        (
            _green(files=("common/tests/test_pr_merge_gate.py",), lock_failures=HOLDS),
            "review_required",
        ),
        (
            _green(files=("docs/ssot/ci-gate-inventory.yaml",), lock_failures=HOLDS),
            "review_required",
        ),
        (_green(files=("AGENTS.md",), lock_failures=HOLDS), "review_required"),
        (
            _green(files=("docs/ssot/ops.merge-gate.md",), lock_failures=HOLDS),
            "review_required",
        ),
        (_green(files=("pyproject.toml",), lock_failures=HOLDS), "review_required"),
        (_green(files=("yaml.py",), lock_failures=HOLDS), "review_required"),
        (_green(files=(INFRA_CI,), lock_failures=HOLDS), "review_required"),
        (_green(base="feature/branch", lock_failures=HOLDS), "review_required"),
        (_green(draft=True, lock_failures=HOLDS), "action"),
        (
            _green(
                files=("common/gate/evaluator.py",),
                proven_tighter=("common/gate/evaluator.py",),
                last_push_at=NOW - 60,
                lock_failures=HOLDS,
            ),
            "wait",
        ),
        (_green(rule_drift=("AGENTS.md",), lock_failures=HOLDS), "unevaluable"),
    ]
    for facts, expected_outcome in non_production_cases:
        verdict = gate.evaluate(facts, now=NOW)
        assert verdict.outcome == expected_outcome, (facts, verdict.reasons)
        assert verdict.outcome != "owner", (facts, verdict.reasons)
        assert verdict.exit_code != EXIT_OWNER, (facts, verdict.reasons)
        assert not verdict.owner_required, (facts, verdict.reasons)
        assert "needs the owner" not in gate.render(facts, verdict)


# --- #1545: closing-issue label protection -----------------------------------


_UNSET_CLOSING_REFS = object()


class _ClosingIssueGh(_Gh):
    def __init__(
        self,
        *,
        closing_refs=None,
        closing_refs_block=_UNSET_CLOSING_REFS,
        graphql_errors=None,
        issue_labels=None,
        issue_error=None,
        **kw,
    ):
        super().__init__(**kw)
        self.closing_refs = closing_refs if closing_refs is not None else []
        self.closing_refs_block = closing_refs_block
        self.graphql_errors = graphql_errors
        self.issue_labels = issue_labels or {}
        self.issue_error = issue_error

    def __call__(self, argv):
        argv_list = list(argv)
        if (
            argv_list[:2] == ["api", "graphql"]
            and "closingIssuesReferences" in argv_list[3]
        ):
            self.calls.append(argv_list)
            block = (
                {"pageInfo": {"hasNextPage": False}, "nodes": self.closing_refs}
                if self.closing_refs_block is _UNSET_CLOSING_REFS
                else self.closing_refs_block
            )
            payload = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "closingIssuesReferences": block,
                            "reviewThreads": {"totalCount": 0, "nodes": []},
                        }
                    }
                }
            }
            if self.graphql_errors is not None:
                payload["errors"] = self.graphql_errors
            return json.dumps(payload)
        if argv_list[:1] == ["api"] and "/issues/" in argv_list[1]:
            self.calls.append(argv_list)
            if self.issue_error is not None:
                raise self.issue_error
            issue_num = int(argv_list[1].rsplit("/", 1)[-1])
            labels = self.issue_labels.get(issue_num, [])
            return json.dumps(
                {"number": issue_num, "labels": [{"name": name} for name in labels]}
            )
        return super().__call__(argv)


@pytest.mark.parametrize(
    "keyword_ref",
    [
        "Closes #1545",
        "Closes: #1545",
        "Fixes #1545",
        "Resolves #1545",
        "closes wangzitian0/infra2#1545",
        "Fixes https://github.com/wangzitian0/infra2/issues/1545",
        "fixed #1545",
    ],
)
@pytest.mark.parametrize("blocking_label", ["needs-prod-proof", "prod-pending"])
def test_closing_issue_with_blocking_label_blocks_merge(keyword_ref, blocking_label):
    """#1545: Closes|Fixes|Resolves #N blocks merge (ACT) when #N carries prod-pending or needs-prod-proof."""
    # Path 1: GraphQL closingIssuesReferences reports the issue and its labels.
    gh_graphql = _ClosingIssueGh(
        body=keyword_ref,
        closing_refs=[
            {"number": 1545, "labels": {"nodes": [{"name": blocking_label}]}}
        ],
    )
    facts_gql = gate.collect(704, gh=gh_graphql)
    verdict_gql = gate.evaluate(facts_gql, now=READY_AT)
    assert not verdict_gql.ready
    assert verdict_gql.exit_code == 3
    assert verdict_gql.outcome == "action"
    assert verdict_gql.action_required is True
    assert not verdict_gql.owner_required
    assert any("#1545" in r and blocking_label in r for r in verdict_gql.reasons), (
        verdict_gql.reasons
    )

    # Path 2: Body fallback via REST when GraphQL closingIssuesReferences omits the issue.
    gh_rest = _ClosingIssueGh(
        body=f"Summary\n\n{keyword_ref}",
        closing_refs=[],
        issue_labels={1545: [blocking_label]},
    )
    facts_rest = gate.collect(704, gh=gh_rest)
    assert any("/issues/1545" in c[1] for c in gh_rest.calls if len(c) > 1)
    verdict_rest = gate.evaluate(facts_rest, now=READY_AT)
    assert not verdict_rest.ready
    assert verdict_rest.exit_code == 3
    assert verdict_rest.outcome == "action"
    assert any("#1545" in r and blocking_label in r for r in verdict_rest.reasons), (
        verdict_rest.reasons
    )


def test_sidebar_or_commit_linked_closing_issue_without_body_keyword_blocks_merge():
    """#1545: GraphQL closingIssuesReferences blocks merge even with no closing keyword in body."""
    gh = _ClosingIssueGh(
        body="Commit message linked the issue, body mentions nothing.",
        closing_refs=[
            {"number": 1545, "labels": {"nodes": [{"name": "prod-pending"}]}}
        ],
    )
    facts = gate.collect(704, gh=gh)
    assert not any("/issues/" in c[1] for c in gh.calls if len(c) > 1)
    verdict = gate.evaluate(facts, now=READY_AT)
    assert not verdict.ready
    assert verdict.exit_code == 3
    assert verdict.outcome == "action"


@pytest.mark.parametrize(
    "body",
    [
        "Refs #1545",
        "Refs #1644\nCloses other/repo#1545",
        "Closes https://github.com/other/repo/issues/1545",
        "Example: `Closes #1545`",
        "```markdown\nFixes #1545\n```",
        "This PR closes\n#1545 in prose across lines",
    ],
)
def test_refs_keyword_passes_even_when_issue_has_blocking_label(body):
    """#1545: Refs #N, cross-repo refs, code spans, and newline prose must not block merge."""
    gh = _ClosingIssueGh(
        body=body,
        closing_refs=[],
        issue_labels={1545: ["prod-pending", "needs-prod-proof"]},
    )
    facts = gate.collect(704, gh=gh)
    assert facts.closing_issue_labels == ()
    assert facts.closing_issue_read_error == ""
    assert not any("/issues/" in c[1] for c in gh.calls if len(c) > 1)
    verdict = gate.evaluate(facts, now=READY_AT)
    assert verdict.ready
    assert verdict.exit_code == 0
    assert verdict.outcome == "ready"


def test_closing_issue_with_non_blocking_labels_passes():
    """#1545: Closing an issue without needs-prod-proof or prod-pending passes cleanly."""
    gh = _ClosingIssueGh(
        body="Closes #1545",
        closing_refs=[
            {"number": 1545, "labels": {"nodes": [{"name": "bug"}, {"name": "infra"}]}}
        ],
    )
    facts = gate.collect(704, gh=gh)
    verdict = gate.evaluate(facts, now=READY_AT)
    assert verdict.ready
    assert verdict.exit_code == 0


def test_unreadable_closing_issue_labels_fails_closed_as_unevaluable():
    """#1545: Unreadable or truncated closing-issue labels fail closed as UNEVALUABLE (exit 4)."""
    gh = _ClosingIssueGh(
        body="Fixes #1545",
        closing_refs=[],
        issue_error=RuntimeError(
            "gh api repos/wangzitian0/infra2/issues/1545: HTTP 502"
        ),
    )
    facts = gate.collect(704, gh=gh)
    assert "#1545" in facts.closing_issue_read_error
    verdict = gate.evaluate(facts, now=READY_AT)
    assert not verdict.ready
    assert verdict.exit_code == 4
    assert verdict.outcome == "unevaluable"
    assert verdict.unevaluable is True

    # Malformed GraphQL closingIssuesReferences node, explicit null, errors, and truncation fail closed.
    bad_gql_cases = [
        _ClosingIssueGh(
            body="Refs #1545", closing_refs=[{"number": 1545, "labels": None}]
        ),
        _ClosingIssueGh(
            body="Refs #1545",
            closing_refs=[{"number": 1545, "labels": {"nodes": ["bad-label"]}}],
        ),
        _ClosingIssueGh(body="Refs #1545", closing_refs_block=None),
        _ClosingIssueGh(
            body="Refs #1545",
            closing_refs_block={
                "pageInfo": {"hasNextPage": True},
                "nodes": [],
            },
        ),
        _ClosingIssueGh(
            body="Refs #1545",
            closing_refs=[
                {
                    "number": 1545,
                    "labels": {"pageInfo": {"hasNextPage": True}, "nodes": []},
                }
            ],
        ),
        _ClosingIssueGh(
            body="Refs #1545",
            graphql_errors=[{"message": "partial failure"}],
        ),
    ]
    for gh_bad in bad_gql_cases:
        facts_bad = gate.collect(704, gh=gh_bad)
        assert facts_bad.closing_issue_read_error, facts_bad
        verdict_bad = gate.evaluate(facts_bad, now=READY_AT)
        assert verdict_bad.exit_code == 4
        assert verdict_bad.outcome == "unevaluable"


# --- #2566: a workflow or release-code edit waits while a production run is in flight ---

WORKFLOW_EDIT = f"{gate.WORKFLOW_PREFIX}ops-checks.yml"
PROD_RUN = {
    "id": 50237683822,
    "display_title": "Reconcile IaC Inputs (PROD v4.10.44)",
    "status": "waiting",
    "created_at": "2026-12-18T06:10:00Z",
    "html_url": "https://github.com/wangzitian0/infra2/actions/runs/50237683822",
}
STAGING_RUN = {
    **PROD_RUN,
    "id": 50237683999,
    "display_title": "Reconcile IaC Inputs (staging v4.10.45)",
    "status": "in_progress",
}


def _gate_json(files, capsys, *, runs=(), queue="readable") -> tuple[int, dict, _Gh]:
    gh = _Gh(files=files)
    gh.prod_runs, gh.queue = tuple(runs), queue
    rc = gate.main(["704", "--json"], gh=gh, now=lambda: READY_AT)
    return rc, _json_verdict(capsys), gh


@pytest.mark.parametrize(
    "files",
    (
        (WORKFLOW_EDIT,),
        ("tools/reconcile_iac_inputs.py",),
        # A module that release code imports is release code (AGENTS.md rule 4).
        ("common/deploy/rollout.py",),
        ("docs/ssot/ops.pipeline.md", WORKFLOW_EDIT),
    ),
)
def test_a_workflow_or_release_code_edit_waits_for_an_active_production_run(
    files, capsys
):
    rc, doc, _ = _gate_json(files, capsys, runs=(PROD_RUN,))
    assert rc == 1 and doc["outcome"] == "wait" and not doc["ready"], doc
    assert doc["production_run_ids"] == [50237683822]
    held = [r for r in doc["reasons"] if "production" in r]
    assert len(held) == 1 and "50237683822" in held[0] and "v4.10.44" in held[0], held


def test_the_wait_is_in_the_text_verdict_with_the_run_id(capsys):
    gh = _Gh(files=(WORKFLOW_EDIT,))
    gh.prod_runs = (PROD_RUN,)
    assert gate.main(["704"], gh=gh, now=lambda: READY_AT) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "not yet" in out and "run 50237683822" in out and "waiting" in out, out


@pytest.mark.parametrize(
    "files",
    (
        ("docs/ssot/ops.pipeline.md",),
        ("common/probe_specs.py",),
        # The gate itself is not release code: its own review set stays as it was.
        ("common/gate/evaluator.py",),
        # Data that release code reads is not code: a train chore must not stall.
        ("harness/apps.yaml",),
    ),
)
def test_a_pr_without_workflow_or_release_code_is_not_held(files, capsys):
    rc, doc, gh = _gate_json(files, capsys, runs=(PROD_RUN,))
    assert rc == 0 and doc["ready"] and doc["production_run_ids"] == [], doc
    assert gh.queue_reads == 0  # the queue is read only for a PR that could be held


def test_a_release_code_edit_with_no_production_run_is_as_before(capsys):
    rc, doc, gh = _gate_json((WORKFLOW_EDIT,), capsys)
    assert rc == 0 and doc["ready"] and doc["production_run_ids"] == []
    assert gh.queue_reads == 5  # one read per active status


def test_a_staging_train_does_not_hold_a_pr(capsys):
    rc, doc, _ = _gate_json((WORKFLOW_EDIT,), capsys, runs=(STAGING_RUN,))
    assert rc == 0 and doc["ready"], doc


def test_an_unreadable_production_queue_is_exit_four_for_a_workflow_edit(capsys):
    rc, doc, _ = _gate_json((WORKFLOW_EDIT,), capsys, queue="unreadable")
    assert rc == 4 and doc["outcome"] == "unevaluable", doc
    assert any("production queue" in r and "HTTP 502" in r for r in doc["reasons"])


def test_an_unreadable_production_queue_does_not_touch_a_doc_only_pr(capsys):
    rc, doc, gh = _gate_json(("docs/ssot/ops.pipeline.md",), capsys, queue="unreadable")
    assert rc == 0 and doc["ready"], doc
    assert gh.queue_reads == 0


def test_the_hold_never_applies_to_another_repository():
    gh = _Gh(files=(WORKFLOW_EDIT,))
    gh.prod_runs = (PROD_RUN,)
    assert (
        gate.collect(704, repo="wangzitian0/truealpha", gh=gh).production_runs is None
    )
    assert gh.queue_reads == 0


def test_wait_re_evaluates_until_the_production_run_ends(monkeypatch, capsys):
    """--wait: the held PR is read again, not failed, and merges once the run is gone."""
    monkeypatch.setenv("INFRA2_GATE_CAFFEINATED", "1")

    class _RunEnds(_Gh):
        def _queue_answer(self, endpoint: str) -> str:
            # The run is there for the first full read (5 calls), gone for the next.
            self.prod_runs = (PROD_RUN,) if self.queue_reads < 5 else ()
            return super()._queue_answer(endpoint)

    gh = _RunEnds(files=(WORKFLOW_EDIT,))
    sleeps: list[int] = []
    rc = gate.main(
        ["704", "--wait", "--merge"],
        gh=gh,
        now=lambda: READY_AT,
        sleep=lambda s: sleeps.append(s),
    )
    assert rc == 0 and gh.queue_reads == 10
    assert sleeps == [60]  # a promotion lasts minutes: poll once a minute
    assert ["pr", "merge"] == gh.calls[-1][:2]


def test_the_production_hold_is_a_wait_kind_reason():
    facts = _facts(
        repo="wangzitian0/infra2",
        files=(WORKFLOW_EDIT,),
        proven_tighter=(WORKFLOW_EDIT,),
        lock_failures=(),
        production_runs=((50237683822, "v4.10.44", "waiting"),),
    )
    verdict = gate.evaluate(facts, now=NOW)
    assert verdict.exit_code == 1 and not verdict.owner_required
    assert verdict.production_run_ids == (50237683822,)
    unread = gate.evaluate(
        _facts(files=(WORKFLOW_EDIT,), production_queue_error="boom"), now=NOW
    )
    assert unread.exit_code == 4 and unread.unevaluable
    # Read-but-empty holds nothing.
    assert gate.evaluate(
        _facts(files=("docs/a.md",), production_runs=()), now=NOW
    ).ready


def test_a_workflow_or_release_code_fact_without_a_queue_read_is_exit_four():
    """The gate never passes on a fact it did not read (#2566)."""
    for files in ((WORKFLOW_EDIT,), ("tools/reconcile_iac_inputs.py",)):
        unread = gate.evaluate(_facts(files=files, production_runs=None), now=NOW)
        assert unread.exit_code == 4 and unread.unevaluable, files
        assert any("production queue not read" in r for r in unread.reasons)
    # A PR that touches neither, or another repository, is unaffected.
    assert gate.evaluate(_facts(files=("docs/a.md",)), now=NOW).ready
    assert not any(
        "production queue" in r
        for r in gate.evaluate(
            _facts(repo="wangzitian0/truealpha", files=(WORKFLOW_EDIT,)), now=NOW
        ).reasons
    )
