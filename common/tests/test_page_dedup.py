"""#962: a daily GitHub-plane job pages only when its conclusion's identity changes.

Measured 2026-09-26..10-05: 28 of ~40 pager messages were three conditions paged again
every day with the same conclusion. These tests pin the rule that replaces that:

- the identity is the job plus the stable key of each finding, never a reading;
- first appearance, an added finding, a removed finding with others left, and
  all-resolved page; the same identity on a later day is a report, not a page;
- state is one GitHub issue per job, written only after the page was delivered;
- nothing silences: unreadable state, an undeliverable report or a bug in the decision
  code all page exactly as the jobs did before;
- a dry run writes and delivers nothing; a drill / branch dispatch never closes state.

Falsifiability (outputs in the PR): making `decide` ignore identity (always page), and
making a state-read failure suppress the page, each turn these tests red.
"""

from __future__ import annotations

import io
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from common.observability.issue_trail import GitHubIssues, ListingFailed

from common.observability import page_dedup as pd
from common.observability.page_dedup import (
    ABSENT,
    CORRUPT,
    FOUND,
    FULL,
    NONE,
    OFF,
    OPEN_ONLY,
    PAGE,
    REPORT,
    RESOLVED,
    UNREADABLE,
    Finding,
    Lookup,
    State,
    dedup_page,
    resolve_page_state,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ops-checks.yml"
JOB = "facet-reconcile"
LABEL = "每日 facet 对账"
BOT = "github-actions[bot]"
DAY1 = datetime(2026, 10, 5, 7, 17, tzinfo=UTC).timestamp()

SCHEDULED = {
    "GITHUB_EVENT_NAME": "schedule",
    "GITHUB_REPOSITORY": "wangzitian0/infra2",
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_RUN_ID": "123",
    "GITHUB_TOKEN": "token-for-tests",
}
#: A drill or a dispatch from another branch: opens and comments, never closes.
BRANCH_DISPATCH = {
    **SCHEDULED,
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REF": "refs/heads/some-branch",
}


def day(n: int) -> float:
    """07:17 UTC of the n-th day, the cron's own time of day."""
    return DAY1 + (n - 1) * 86400


# --- fakes ------------------------------------------------------------------------------


class FakeIssues:
    """An in-memory GitHub issues API with a call log."""

    def __init__(self, *, author: str = BOT) -> None:
        self.author = author
        self.issues: dict[int, dict] = {}
        self.calls: list[tuple] = []
        self.listing_error: Exception | None = None
        self.write_error: Exception | None = None
        #: operations ("comment", "close", ...) that fail while the others work
        self.fail_ops: set[str] = set()
        self._next = 100

    @property
    def writes(self) -> list[tuple]:
        return [call for call in self.calls if call[0] != "list"]

    def open_titles(self) -> list[str]:
        return [i["title"] for i in self.issues.values() if i["state"] == "open"]

    def open_issues(self, *, with_body: bool = False) -> list[dict]:
        self.calls.append(("list",))
        if self.listing_error is not None:
            raise self.listing_error
        # As the real client: the body and the author come only when asked for.
        extra = ("body", "author") if with_body else ()
        return [
            {
                "number": number,
                "title": issue["title"],
                **{name: issue[name] for name in extra},
            }
            for number, issue in sorted(self.issues.items())
            if issue["state"] == "open"
        ]

    def _write(self, op: str, *args) -> None:
        self.calls.append((op, *args))
        if self.write_error is not None:
            raise self.write_error
        if op in self.fail_ops:
            raise RuntimeError(f"HTTP 500 on {op}")

    def create(self, title: str, body: str, labels) -> int:
        self._write("create", title)
        self._next += 1
        self.issues[self._next] = {
            "title": title,
            "body": body,
            "labels": list(labels),
            "state": "open",
            "author": self.author,
            "comments": [],
        }
        return self._next

    def comment(self, number: int, body: str) -> None:
        self._write("comment", number)
        self.issues[number]["comments"].append(body)

    def update_body(self, number: int, body: str) -> None:
        self._write("update_body", number)
        self.issues[number]["body"] = body

    def close(self, number: int) -> None:
        self._write("close", number)
        self.issues[number]["state"] = "closed"


def age_state(api, job: str, days: int) -> None:
    """Make the recorded page `days` older (tests do not wait a day)."""
    for issue in api.issues.values():
        state = pd.parse_marker(issue["body"], job)
        if state is None:
            raise AssertionError(f"missing marker for {job} in issue body")
        shifted = State(
            state.fingerprint,
            state.keys,
            state.since - days * 86400,
            state.incident_since - days * 86400,
        )
        issue["body"] = pd.encode_marker(job, shifted, len(state.keys))


class Channels:
    """The pager and the reports chat, as recorded deliveries."""

    def __init__(self) -> None:
        self.pages: list[str] = []
        self.reports: list[str] = []
        self.page_error: Exception | None = None
        self.report_result: bool | Exception = True

    def page(self, env, text: str) -> None:
        if self.page_error is not None:
            raise self.page_error
        self.pages.append(text)

    def report(self, text: str, env) -> bool:
        if isinstance(self.report_result, Exception):
            raise self.report_result
        if self.report_result:
            self.reports.append(text)
        return self.report_result


def run_day(
    api,
    channels,
    n,
    *,
    keys=(),
    env=SCHEDULED,
    clean=None,
    message="PAGE: details of today",
    **kwargs,
):
    """One scheduled run of the job on day `n` finding `keys`."""
    findings = [Finding(key, f"line for {key} on day {n}") for key in keys]
    return dedup_page(
        env,
        job=JOB,
        label=LABEL,
        findings=findings,
        page_message=message,
        deliver_page=channels.page,
        deliver_report=channels.report,
        observed_clean=(not keys) if clean is None else clean,
        now=day(n),
        api=api,
        **kwargs,
    )


# --- identity: pure -----------------------------------------------------------------------


def test_identity_ignores_order_duplicates_whitespace_and_display_text() -> None:
    a = pd.make_identity(JOB, [Finding("b", "reading 5"), Finding("a  x", "")])
    b = pd.make_identity(
        JOB, [Finding(" a x ", "reading 9"), Finding("b"), Finding("b", "again")]
    )

    assert a.keys == ("a x", "b")
    assert a.fingerprint == b.fingerprint


def test_identity_changes_with_a_key_or_with_the_job() -> None:
    base = pd.make_identity(JOB, [Finding("a"), Finding("b")])

    assert base.fingerprint != pd.make_identity(JOB, [Finding("a")]).fingerprint
    assert (
        base.fingerprint
        != pd.make_identity(JOB, [Finding("a"), Finding("c")]).fingerprint
    )
    assert (
        base.fingerprint
        != pd.make_identity(
            "vault-self-refresh-audit", [Finding("a"), Finding("b")]
        ).fingerprint
    )


def test_findings_that_exist_can_never_make_an_empty_identity() -> None:
    """An empty identity reads as "all resolved": a blank key must not produce one."""
    identity = pd.make_identity(JOB, [Finding(""), Finding("  ", "")])

    assert identity.keys == ("unkeyed finding",)
    assert pd.make_identity(JOB, [Finding("", "the line is the key")]).keys == (
        "the line is the key",
    )


def test_two_long_keys_with_the_same_prefix_are_different_findings() -> None:
    """The fingerprint covers the whole key; only what is shown is cut short."""
    prefix = "unit-" + "x" * 400
    a = pd.make_identity(JOB, [Finding(prefix + "-a")])
    b = pd.make_identity(JOB, [Finding(prefix + "-b")])

    assert a.fingerprint != b.fingerprint
    assert len(a.shown[0]) <= pd.MAX_SHOWN_KEY_CHARS


def test_public_issue_text_is_scrubbed_but_the_fingerprint_covers_the_raw_key() -> None:
    env = {"INFRA2_WATCHDOG_SSH_HOST": "vps.internal.example", "OTHER": "x"}
    identity = pd.make_identity(
        JOB, [Finding("host vps.internal.example 10.1.2.3 `x`")], env
    )

    assert "vps.internal.example" not in identity.shown[0]
    assert "10.1.2.3" not in identity.shown[0] and "`" not in identity.shown[0]
    assert identity.fingerprint == pd.fingerprint(
        JOB, ["host vps.internal.example 10.1.2.3 `x`"]
    )


def test_day_number_counts_calendar_days_in_the_owners_zone() -> None:
    first = day(1)

    assert pd.day_number(first, first) == 1
    assert pd.day_number(first, first + 86400) == 2
    # a cron that starts 20 minutes early the next day is still day 2, not day 1
    assert pd.day_number(first, first + 86400 - 20 * 60) == 2
    assert pd.day_number(first, first + 3 * 86400) == 4


def test_marker_round_trips_and_a_forged_or_torn_one_is_rejected() -> None:
    state = State(pd.fingerprint(JOB, ["k"]), ("k --> <b>",), 100, 50, 1)
    marker = pd.encode_marker(JOB, state, 1)

    assert "-->" not in marker[:-4] and "<b>" not in marker  # cannot end the comment
    assert pd.parse_marker(f"text\n{marker}\n", JOB) == state
    assert pd.parse_marker(marker, "vault-self-refresh-audit") is None
    assert pd.parse_marker(marker.replace(state.fingerprint, "abc"), JOB) is None
    assert pd.parse_marker(marker[: len(marker) // 2], JOB) is None
    assert pd.parse_marker("no marker at all", JOB) is None
    assert pd.parse_marker("", JOB) is None


# --- identity of each job's findings: no readings -----------------------------------------


def test_facet_keys_ignore_ids_hashes_and_notes(monkeypatch) -> None:
    """compose-id / config-hash / dns findings carry live ids and hashes: a key built
    from them would be a new identity every time the reading moved."""
    import common.deploy.compose_id_drift as compose
    import common.deploy.config_drift as config
    import common.deploy.dns_drift as dns
    import common.deploy.dokploy_client
    from common.deploy import facet_reconcile as fr

    def keys(live_id: str, deployed: str, note: str) -> list[str]:
        target = SimpleNamespace(service="finance_report/app", env="production")
        monkeypatch.setattr(
            common.deploy.dokploy_client, "get_dokploy", lambda: object()
        )
        monkeypatch.setattr(
            compose,
            "scan",
            lambda _client: [compose.Row(target, "DRIFT", live_id, note=note)],
        )
        monkeypatch.setattr(config, "_production_target_tag", lambda: "v1.2.3")
        monkeypatch.setattr(
            config,
            "scan",
            lambda _tag: [
                config.Row("platform/redis", "DRIFT", "exp-" + deployed, deployed)
            ],
        )
        monkeypatch.setenv("CF_API_TOKEN", "x")
        monkeypatch.setenv("CF_ZONE_ID", "x")
        monkeypatch.setenv("INTERNAL_DOMAIN", "example.test")
        monkeypatch.setattr(dns, "_dns_tasks", lambda: "t")
        monkeypatch.setattr(dns, "_expected_records", lambda _t: ["a.example.test"])
        monkeypatch.setattr(dns, "_actual_records", lambda _t: [])
        return [key for key, _line in fr.confirmed_finding_pairs(fr.run_all())]

    day_one = keys("live-aaa", "hash-111", "composeId='aaa'")
    day_two = keys("live-zzz", "hash-999", "composeId='zzz'")

    assert day_one == day_two
    assert sorted(day_one) == [
        "compose-id:finance_report/app:production:DRIFT",
        "config-hash:platform/redis:DRIFT",
        "dns:a.example.test",
    ]


def test_facet_pairs_without_section_keys_fall_back_to_the_line() -> None:
    """A section that gives no keys can only page more (the line moves), never less."""
    from common.deploy import facet_reconcile as fr

    section = fr.Section("dns", confirmed=["rec a missing", "rec b missing"])

    assert fr.confirmed_finding_pairs([section]) == [
        ("dns:rec a missing", "[dns] rec a missing"),
        ("dns:rec b missing", "[dns] rec b missing"),
    ]
    assert fr.confirmed_findings([section]) == [
        "[dns] rec a missing",
        "[dns] rec b missing",
    ]


def test_vault_keys_are_service_and_check_without_the_summary() -> None:
    from tools.vault_self_refresh_audit_check import confirmed_finding_pairs

    def report(summary: str) -> dict:
        return {
            "status": "fail",
            "results": [
                {
                    "service_id": "platform/redis",
                    "check_id": "vault-agent-container",
                    "status": "fail",
                    "severity": "critical",
                    "summary": summary,
                },
                {
                    "service_id": "platform/redis",
                    "check_id": "optional-field-inertness",
                    "status": "info",
                    "severity": "info",
                    "summary": "note",
                },
                {
                    "service_id": "platform/minio",
                    "check_id": "token",
                    "status": "pass",
                    "severity": "critical",
                    "summary": "ok",
                },
            ],
        }

    first = confirmed_finding_pairs(report("restarted 3 times, last 40 min ago"))
    second = confirmed_finding_pairs(report("restarted 9 times, last 2 h ago"))

    assert [key for key, _ in first] == ["platform/redis::vault-agent-container"]
    assert [key for key, _ in first] == [key for key, _ in second]
    assert first[0][1] != second[0][1]  # the display line still carries the reading


def test_secrets_keys_are_names_not_quota_readings() -> None:
    from tools import secrets_reconcile_check as check

    def report(used: int, missing: list[str]) -> dict:
        return {
            "ok": False,
            "stores": [
                {
                    "service": "platform/alerting",
                    "env": "staging",
                    "missing": missing,
                    "ok": False,
                },
                {
                    "service": "platform/prefect",
                    "env": "staging",
                    "unclassified": ["leftover"],
                    "ok": False,
                },
            ],
            "capacity": {
                "ok": False,
                "items": [
                    {
                        "name": "cloudflare.kv.write",
                        "used": used,
                        "limit": 1000,
                        "window": "day",
                        "level": "exceeded",
                    }
                ],
            },
        }

    today = check.page_worthy_keys(report(1198, ["B", "A"]))
    tomorrow = check.page_worthy_keys(report(1500, ["A", "B"]))

    assert today == tomorrow
    assert sorted(today) == [
        "quota:cloudflare.kv.write:day",
        "store:platform/alerting:staging:missing:A",
        "store:platform/alerting:staging:missing:B",
    ]
    # one more missing name is a different finding
    assert check.page_worthy_keys(report(1198, ["A", "B", "C"])) != today
    # the summary and the keys agree on what pages
    assert (
        check.page_worthy_keys({"stores": [], "capacity": {"items": []}}) == []
        and check.page_worthy_summary({"stores": [], "capacity": {"items": []}}) == ""
    )


def test_a_secrets_report_proves_only_what_it_observed() -> None:
    from tools import secrets_reconcile_check as check

    full = {"ok": True, "stores": [], "capacity": {"ok": True, "items": []}}

    assert check.unevaluated_prefixes(full) == []
    # an unread quota says nothing about quota findings, only about them
    assert check.unevaluated_prefixes({**full, "capacity": None}) == ["quota:"]
    # a store reconciled while 1Password was unavailable cannot prove its own findings
    noted = {
        **full,
        "stores": [
            {"service": "platform/alerting", "env": "staging", "ok": True},
            {
                "service": "truealpha/app",
                "env": "production",
                "ok": True,
                "note": "1Password unavailable: ssh timeout",
            },
        ],
    }
    assert check.unevaluated_prefixes(noted) == ["store:truealpha/app:production:"]
    # no report at all proves nothing
    assert check.unevaluated_prefixes({"ok": False, "transport_error": "ssh"}) == [""]
    assert check.unevaluated_prefixes({**full, "transport_error": "x"}) == [""]
    assert check.unevaluated_prefixes({"ok": True}) == [""]


def test_facet_and_vault_name_what_they_did_not_evaluate(tmp_path) -> None:
    from common.security.vault_audit import classify_deployed_template
    from common.deploy import facet_reconcile as fr
    from tools import vault_self_refresh_audit_check as vault

    sections = [
        fr.Section("compose-id", blockers=["live lookup failed"]),
        fr.Section("config-hash"),
        fr.Section("dns", skipped="Cloudflare credentials not configured"),
    ]
    assert fr.unevaluated_prefixes(sections) == ["compose-id:", "dns:"]
    observation = {fr.OBSERVATION_ENV: str(tmp_path / "observation.json")}
    assert fr.read_unevaluated(observation) == [""]  # nothing recorded: nothing proven
    fr.write_observation(sections, observation)
    assert fr.read_unevaluated(observation) == ["compose-id:", "dns:"]
    (tmp_path / "observation.json").write_text("{not json", encoding="utf-8")
    assert fr.read_unevaluated(observation) == [""]

    # the vault check that can also fail reports `info` when it could not look: the
    # id in `CAN_FAIL_BUT_REPORT_INFO` is the real classifier's, not a copy that drifts
    service = SimpleNamespace(
        id="platform/redis",
        secret_template_path="/t",
        compose_path="c",
    )
    unreadable = classify_deployed_template(service, "")
    assert unreadable.status == "info"
    assert unreadable.check_id in vault.CAN_FAIL_BUT_REPORT_INFO
    report = {
        "status": "pass",
        "results": [
            unreadable.to_dict(),
            {
                "service_id": "platform/redis",
                "check_id": "preview-stack",
                "status": "info",
            },
            {"service_id": "platform/redis", "check_id": "token", "status": "pass"},
        ],
    }
    assert vault.unevaluated_keys(report) == ["platform/redis::deployed-template"]
    # a missing or failing report proves nothing
    env = {vault.REPORT_ENV: str(tmp_path / "vault.json")}
    assert vault.read_unevaluated(env) == [""]
    (tmp_path / "vault.json").write_text(json.dumps(report), encoding="utf-8")
    assert vault.read_unevaluated(env) == ["platform/redis::deployed-template"]
    (tmp_path / "vault.json").write_text(
        json.dumps({**report, "status": "fail"}), encoding="utf-8"
    )
    assert vault.read_unevaluated(env) == [""]


# --- the decision table: pure ------------------------------------------------------------


def _state(keys=("a",), since=day(1), incident=day(1)) -> State:
    return State(pd.fingerprint(JOB, keys), tuple(keys), int(since), int(incident))


def _identity(*keys: str) -> pd.Identity:
    return pd.make_identity(JOB, [Finding(key) for key in keys])


def _found(*keys: str, since=day(1)) -> Lookup:
    return Lookup(FOUND, (7,), _state(keys or ("a",), since))


@pytest.mark.parametrize(
    ("label", "keys", "lookup", "mode", "clean", "expected"),
    [
        # a finding with no recorded state: first appearance
        ("first", ("a",), Lookup(ABSENT), FULL, False, PAGE),
        # the same identity later: a report, not a page
        ("same", ("a",), _found("a"), FULL, False, REPORT),
        ("same, reordered", ("b", "a"), _found("a", "b"), FULL, False, REPORT),
        # a finding added / removed while others remain: page the new set
        ("added", ("a", "b"), _found("a"), FULL, False, PAGE),
        ("removed, others remain", ("a",), _found("a", "b"), FULL, False, PAGE),
        ("replaced", ("c",), _found("a"), FULL, False, PAGE),
        # everything resolved
        ("resolved", (), _found("a"), FULL, True, RESOLVED),
        (
            "marker unreadable, nothing red stays open",
            (),
            Lookup(CORRUPT, (7,), detail="#7 has no readable marker"),
            FULL,
            True,
            NONE,
        ),
        ("nothing red, nothing recorded", (), Lookup(ABSENT), FULL, True, NONE),
        # a transient no-finding failure is not a recovery
        ("transient", (), _found("a"), FULL, False, NONE),
        # state unusable: fail loud
        (
            "state unreadable",
            ("a",),
            Lookup(UNREADABLE, detail="HTTP 500"),
            FULL,
            False,
            PAGE,
        ),
        ("marker unreadable", ("a",), Lookup(CORRUPT, (7,)), FULL, False, PAGE),
        ("state unreadable, nothing red", (), Lookup(UNREADABLE), FULL, True, NONE),
        # a drill or branch dispatch never closes: no RESOLVED either
        ("open-only never resolves", (), _found("a"), OPEN_ONLY, True, NONE),
        ("open-only still pages new", ("a",), Lookup(ABSENT), OPEN_ONLY, False, PAGE),
        ("open-only still reports same", ("a",), _found("a"), OPEN_ONLY, False, REPORT),
        # dedup off: exactly the behaviour before #962
        ("off pages", ("a",), _found("a"), OFF, False, PAGE),
        ("off, nothing red", (), _found("a"), OFF, True, NONE),
    ],
)
def test_decision_table(label, keys, lookup, mode, clean, expected) -> None:
    decision = pd.decide(
        _identity(*keys), lookup, mode=mode, now=day(2), observed_clean=clean
    )

    assert decision.action == expected, label


@pytest.mark.parametrize(
    ("label", "recorded", "unevaluated", "expected"),
    [
        ("a check that ran resolves", ("dns:a",), ["compose-id:"], RESOLVED),
        ("every check ran", ("dns:a",), [], RESOLVED),
        ("its own check did not run", ("dns:a",), ["dns:"], NONE),
        ("one of several did not run", ("dns:a", "compose-id:x"), ["dns:"], NONE),
        ("nothing was observed", ("dns:a",), list(pd.ALL_UNEVALUATED), NONE),
    ],
)
def test_a_finding_whose_check_did_not_run_is_not_resolved(
    label, recorded, unevaluated, expected
) -> None:
    decision = pd.decide(
        _identity(),
        _found(*recorded),
        mode=FULL,
        now=day(2),
        observed_clean=True,
        unevaluated=unevaluated,
    )

    assert decision.action == expected, label


@pytest.mark.parametrize(
    "lookup",
    [
        Lookup(FOUND, (7,), State(pd.fingerprint(JOB, ["a"]), ("a",), 1, 1, 250)),
        Lookup(CORRUPT, (7,)),
    ],
)
def test_cut_short_or_unreadable_state_is_never_resolved_past_an_unevaluated_check(
    lookup,
) -> None:
    assert (
        pd.decide(
            _identity(),
            lookup,
            mode=FULL,
            now=day(2),
            observed_clean=True,
            unevaluated=["dns:"],
        ).action
        == NONE
    )


def test_decision_details_name_what_changed_and_the_day() -> None:
    changed = pd.decide(_identity("a", "c"), _found("a", "b"), mode=FULL, now=day(2))
    same = pd.decide(_identity("a"), _found("a", since=day(1)), mode=FULL, now=day(3))

    assert (changed.added, changed.removed, changed.write) == (("c",), ("b",), True)
    assert (same.day, same.write) == (3, False)
    first = pd.decide(_identity("a"), Lookup(ABSENT), mode=FULL, now=day(1))
    assert first.write is True
    unreadable = pd.decide(
        _identity("a"), Lookup(UNREADABLE, detail="x"), mode=FULL, now=day(1)
    )
    assert unreadable.write is False and unreadable.note
    # a drill pages new findings but records nothing: what it writes would be what the
    # next scheduled run trusts
    drill = pd.decide(_identity("a"), Lookup(ABSENT), mode=OPEN_ONLY, now=day(1))
    assert (drill.action, drill.write) == (PAGE, False)
    drill_change = pd.decide(_identity("b"), _found("a"), mode=OPEN_ONLY, now=day(1))
    assert (drill_change.action, drill_change.write) == (PAGE, False)


# --- the daily sequence, end to end against a fake GitHub ----------------------------------


def test_a_condition_pages_once_then_reports_then_pages_on_change_then_resolves() -> (
    None
):
    """The acceptance sequence of #962, one run per day."""
    api, ch = FakeIssues(), Channels()

    # day 1: a new identity pages and is recorded
    out = run_day(api, ch, 1, keys=["A"])
    assert (out.action, out.exit_code) == (PAGE, 0)
    assert len(ch.pages) == 1 and ch.reports == []
    assert api.open_titles() == ["ops-checks paged: facet-reconcile"]
    (issue,) = api.issues.values()
    assert issue["labels"] == ["incident"] and issue["author"] == BOT

    # day 2: the same identity (the reading moved) is a compact report, not a page
    writes_before = list(api.writes)
    out = run_day(api, ch, 2, keys=["A"])
    assert out.action == REPORT and out.day == 2
    assert len(ch.pages) == 1
    assert ch.reports[-1].startswith("[报告] 仍未恢复 · 第 2 天 · facet-reconcile")
    assert "• A" in ch.reports[-1]
    assert api.writes == writes_before  # nothing written for an unchanged day

    # day 3: the same identity again is day 3 of the same condition
    run_day(api, ch, 3, keys=["A"])
    assert ch.reports[-1].startswith("[报告] 仍未恢复 · 第 3 天 · facet-reconcile")
    assert len(ch.pages) == 1

    # day 4: a finding is added -> page with the whole new set, state replaced
    out = run_day(api, ch, 4, keys=["A", "B"], message="PAGE: A and B")
    assert out.action == PAGE and len(ch.pages) == 2
    assert ch.pages[-1] == "PAGE: A and B"
    assert [c[0] for c in api.writes[len(writes_before) :]] == [
        "update_body",
        "comment",
    ]
    assert "`B`" in api.issues[101]["body"]
    assert "added: `B`" in api.issues[101]["comments"][-1]

    # day 5: the new identity is on its own day 2
    run_day(api, ch, 5, keys=["A", "B"])
    assert ch.reports[-1].startswith("[报告] 仍未恢复 · 第 2 天 · facet-reconcile")
    assert len(ch.pages) == 2

    # day 6: a finding removed while another remains -> page again with the new set
    out = run_day(api, ch, 6, keys=["B"], message="PAGE: B only")
    assert out.action == PAGE and ch.pages[-1] == "PAGE: B only"
    assert "removed: `A`" in api.issues[101]["comments"][-1]

    # day 7: everything resolved -> one RESOLVED page, state closed
    out = run_day(api, ch, 7, keys=[])
    assert out.action == RESOLVED and len(ch.pages) == 4
    resolved = ch.pages[-1]
    assert resolved.startswith("✅ [已恢复] 每日 facet 对账")
    assert "• B" in resolved and "共 6 天" in resolved  # since the incident began
    assert api.open_titles() == [] and api.issues[101]["state"] == "closed"

    # day 8: still clean -> silence
    pages, reports = len(ch.pages), len(ch.reports)
    out = run_day(api, ch, 8, keys=[])
    assert out.action == NONE
    assert (len(ch.pages), len(ch.reports)) == (pages, reports)

    # day 9: it breaks again -> a NEW condition pages and opens a new issue
    out = run_day(api, ch, 9, keys=["A"])
    assert out.action == PAGE and len(ch.pages) == 5
    assert api.open_titles() == ["ops-checks paged: facet-reconcile"]


def test_a_dispatch_from_main_resolves_like_a_schedule() -> None:
    api, ch = FakeIssues(), Channels()
    env = {
        **SCHEDULED,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
    }
    run_day(api, ch, 1, keys=["A"], env=env)

    out = run_day(api, ch, 2, keys=[], env=env)

    assert out.action == RESOLVED and api.open_titles() == []


def test_resolve_page_state_only_resolves_what_was_paged() -> None:
    api, ch = FakeIssues(), Channels()

    nothing = resolve_page_state(
        SCHEDULED, job=JOB, label=LABEL, deliver_page=ch.page, now=day(1), api=api
    )
    assert nothing.action == NONE and ch.pages == [] and api.writes == []

    run_day(api, ch, 1, keys=["A"])
    done = resolve_page_state(
        SCHEDULED, job=JOB, label=LABEL, deliver_page=ch.page, now=day(2), api=api
    )
    assert done.action == RESOLVED and api.open_titles() == []
    assert ch.pages[-1].startswith("✅ [已恢复]")


def test_a_failed_run_without_a_confirmed_finding_neither_pages_nor_resolves() -> None:
    """The alert step runs on failure: a transient lookup error leaves no finding, but
    it is no proof the earlier one is gone. State stays, nothing is sent."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    sent = (len(ch.pages), len(ch.reports), list(api.writes))

    out = run_day(api, ch, 2, keys=[], clean=False)

    assert out.action == NONE
    assert (len(ch.pages), len(ch.reports), api.writes) == sent
    assert api.open_titles() == ["ops-checks paged: facet-reconcile"]
    # ... and when A is still there the next day, it is still the same condition
    assert run_day(api, ch, 3, keys=["A"]).action == REPORT


# --- nothing silences ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ListingFailed("GET /issues: HTTP 502"),
        RuntimeError("something nobody planned for"),
        KeyError("body"),
    ],
)
def test_unreadable_state_pages_and_writes_nothing(error) -> None:
    """The issue's acceptance: a state read failure pages (more, never silent)."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.listing_error = error
    writes = list(api.writes)

    out = run_day(api, ch, 2, keys=["A"])

    assert out.action == PAGE and out.exit_code == 0
    assert len(ch.pages) == 2 and ch.reports == []
    assert "跨运行去重状态读取失败" in ch.pages[-1]
    assert ch.pages[-1].startswith("PAGE: details of today")
    assert api.writes == writes  # a failed listing never falls through to create


def test_no_token_pages_as_before() -> None:
    ch = Channels()
    env = {k: v for k, v in SCHEDULED.items() if k != "GITHUB_TOKEN"}

    out = run_day(None, ch, 1, keys=["A"], env=env)

    assert out.action == PAGE and len(ch.pages) == 1


def test_a_bug_in_the_decision_code_still_pages(monkeypatch) -> None:
    api, ch = FakeIssues(), Channels()

    def broken(*_args, **_kwargs):
        raise ZeroDivisionError("a bug in decide")

    monkeypatch.setattr(pd, "decide", broken)

    out = run_day(api, ch, 1, keys=["A"])

    assert out.action == PAGE and len(ch.pages) == 1
    assert api.writes == []
    # ... and with nothing red there is nothing to say
    assert run_day(api, ch, 2, keys=[]).action == NONE


def test_a_page_that_cannot_be_delivered_records_nothing_so_the_next_run_pages() -> (
    None
):
    """State is written only after the page went out: otherwise a lost page would be
    suppressed tomorrow as "already paged" (why the watchdog's own trail issues,
    opened by its last step regardless of delivery, are not reused as state)."""
    api, ch = FakeIssues(), Channels()
    ch.page_error = RuntimeError("Feishu is down")

    with pytest.raises(RuntimeError, match="Feishu is down"):
        run_day(api, ch, 1, keys=["A"])
    assert api.issues == {}

    ch.page_error = None
    assert run_day(api, ch, 2, keys=["A"]).action == PAGE
    assert len(ch.pages) == 1


def test_a_resolved_page_that_cannot_be_delivered_keeps_the_state_open() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    ch.page_error = RuntimeError("Feishu is down")

    with pytest.raises(RuntimeError):
        run_day(api, ch, 2, keys=[])
    assert api.open_titles() == ["ops-checks paged: facet-reconcile"]

    ch.page_error = None
    assert run_day(api, ch, 3, keys=[]).action == RESOLVED


@pytest.mark.parametrize("failure", [False, RuntimeError("Feishu report failed")])
def test_a_report_that_cannot_be_delivered_pages_instead(failure) -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    ch.report_result = failure
    writes = list(api.writes)

    out = run_day(api, ch, 2, keys=["A"])

    assert out.action == PAGE and ch.reports == []
    assert len(ch.pages) == 2
    assert ch.pages[-1].startswith("PAGE: details of today")
    assert "仍未恢复(第 2 天)" in ch.pages[-1] and "回落到告警群" in ch.pages[-1]
    assert api.writes == writes


def test_a_state_write_failure_after_a_good_page_is_loud_and_repeats_tomorrow() -> None:
    api, ch = FakeIssues(), Channels()
    api.write_error = RuntimeError("HTTP 403: Resource not accessible by integration")

    out = run_day(api, ch, 1, keys=["A"])

    assert len(ch.pages) == 1  # the page itself went out
    assert out.action == PAGE and out.exit_code == 1
    api.write_error = None
    assert run_day(api, ch, 2, keys=["A"]).action == PAGE  # nothing recorded -> pages


@pytest.mark.parametrize("failing", [{"comment", "close"}, {"close"}, {"comment"}])
def test_a_close_failure_after_a_resolved_page_is_loud_and_a_relapse_still_pages(
    failing,
) -> None:
    """RESOLVED went out but the issue stayed open with the old fingerprint: a relapse
    of the same identity must be a new page, not "still unresolved, day 5"."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.fail_ops = set(failing)

    out = run_day(api, ch, 2, keys=[])

    assert out.action == RESOLVED and out.exit_code == 1
    assert len(ch.pages) == 2  # the page, and RESOLVED
    # the old state may still be open on GitHub, but it no longer counts as state
    api.fail_ops = set()
    relapse = run_day(api, ch, 3, keys=["A"])
    assert relapse.action == PAGE and ch.reports == []
    assert len(ch.pages) == 3


def test_a_cleared_marker_that_cannot_be_written_resolves_again_next_run() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.fail_ops = {"update_body"}

    out = run_day(api, ch, 2, keys=[])

    assert out.action == RESOLVED and out.exit_code == 1
    api.fail_ops = set()
    # nothing was cleared, so a run that is still clean resolves it (and says so)
    assert run_day(api, ch, 3, keys=[]).action == RESOLVED
    assert api.open_titles() == []


def test_a_stranger_s_issue_with_the_same_title_cannot_silence_the_pager() -> None:
    """The repository is public: anyone can open an issue titled like the state and
    forge its marker. Only the Actions bot's (or the owner's) counts."""
    real, ch = FakeIssues(), Channels()
    run_day(real, ch, 1, keys=["A"])
    forged = real.issues[101]["body"]
    stranger = FakeIssues(author="someone-else")
    stranger.issues[500] = {
        **real.issues[101],
        "author": "someone-else",
        "body": forged,
    }
    ch2 = Channels()

    out = run_day(stranger, ch2, 2, keys=["A"])

    assert out.action == PAGE and len(ch2.pages) == 1
    # the owner's own issue is trusted
    owner = FakeIssues(author="wangzitian0")
    ch3 = Channels()
    run_day(owner, ch3, 1, keys=["A"])
    assert run_day(owner, ch3, 2, keys=["A"]).action == REPORT


def test_an_unreadable_marker_pages_and_is_rewritten() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.issues[101]["body"] = "someone edited this and removed the marker"

    out = run_day(api, ch, 2, keys=["A"])

    assert out.action == PAGE and "去重状态读取失败" in ch.pages[-1]
    assert pd.parse_marker(api.issues[101]["body"], JOB) is not None
    assert run_day(api, ch, 3, keys=["A"]).action == REPORT


def test_duplicate_state_issues_are_all_closed_on_resolution() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.issues[150] = {**api.issues[101], "comments": []}  # a stray duplicate

    out = run_day(api, ch, 2, keys=[])

    assert out.action == RESOLVED and api.open_titles() == []


def test_a_cleared_state_issue_keeps_the_findings_that_were_paged() -> None:
    """A closed page issue is the only record of what was paged (#2367): the clear
    notice keeps the finding names, the time of the page and the run that paged."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["vault:a", "vault:b"])
    clearing_run = {**SCHEDULED, "GITHUB_RUN_ID": "456"}

    out = run_day(api, ch, 2, keys=[], env=clearing_run)

    assert out.action == RESOLVED and api.issues[101]["state"] == "closed"
    body = api.issues[101]["body"]
    assert "gone in https://github.com/wangzitian0/infra2/actions/runs/456" in body
    assert "first paged 2026-10-05 15:17 (UTC+8)" in body
    assert "- `vault:a`\n- `vault:b`" in body
    assert "- Paged by: https://github.com/wangzitian0/infra2/actions/runs/123" in body
    # The record is text: the body is not state, so a relapse is a new incident.
    assert pd.is_cleared(body, JOB) and pd.parse_marker(body, JOB) is None


def test_a_cleared_state_issue_counts_the_findings_that_were_not_stored(
    monkeypatch,
) -> None:
    monkeypatch.setattr(pd, "MAX_STORED_KEYS", 2)
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A", "B", "C"])

    run_day(api, ch, 2, keys=[])

    assert "- `A`\n- `B`\n- ...and 1 more" in api.issues[101]["body"]


def test_a_marker_with_an_unreadable_time_still_clears() -> None:
    """The kept record is text only: a hand-edited `since` never stops the clear."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    state = pd.parse_marker(api.issues[101]["body"], JOB)
    odd = State(state.fingerprint, state.keys, 10**18, state.incident_since, 1)
    api.issues[101]["body"] = pd.encode_marker(JOB, odd, 1)

    out = run_day(api, ch, 2, keys=[])

    assert (out.action, out.exit_code) == (RESOLVED, 0)
    assert api.issues[101]["state"] == "closed"
    assert "- `A`" in api.issues[101]["body"]


def test_a_marker_from_before_the_paging_run_was_recorded_still_reads() -> None:
    """An open state issue written before #2367 has no `run`: it stays state."""
    old = State(pd.fingerprint(JOB, ["k"]), ("k",), 100, 50, 1)
    marker = pd.encode_marker(JOB, old, 1)

    assert '"run"' not in marker
    assert pd.parse_marker(marker, JOB) == old
    with_run = State(old.fingerprint, old.keys, 100, 50, 1, "https://ci.test/runs/1")
    assert pd.parse_marker(pd.encode_marker(JOB, with_run, 1), JOB) == with_run


# --- a failed run that confirmed nothing (#2367) --------------------------------------------

RECORD_TITLE = f"ops-checks failed without a finding: {JOB}"


def _record_run(api, n: int, *, env=SCHEDULED) -> bool:
    return pd.record_unconfirmed_failure(
        env,
        job=JOB,
        label=LABEL,
        run_url=f"https://github.com/wangzitian0/infra2/actions/runs/{n}",
        now=day(n),
        api=api,
    )


def test_a_failed_run_without_a_finding_is_on_one_open_issue_per_job() -> None:
    """#2367: the check did not finish. Each such run is one line; nothing pages."""
    api = FakeIssues()

    assert _record_run(api, 1) is True
    assert _record_run(api, 2) is True

    assert api.open_titles() == [RECORD_TITLE]
    issue = api.issues[101]
    assert (
        "2026-10-05 15:17 (UTC+8): https://github.com/wangzitian0/infra2/actions/runs/1"
        in issue["body"]
    )
    assert LABEL in issue["body"]
    assert issue["comments"] == [
        "- 2026-10-06 15:17 (UTC+8): https://github.com/wangzitian0/infra2/actions/runs/2"
    ]


def test_a_record_never_touches_the_page_state() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    paged = dict(api.issues[101])

    assert _record_run(api, 2) is True

    assert api.issues[101] == paged
    assert sorted(api.open_titles()) == sorted([pd.state_title(JOB), RECORD_TITLE])
    # the record is not page state: the next run still reads the paged set
    assert run_day(api, ch, 3, keys=["A"]).action == REPORT


@pytest.mark.parametrize(
    "env",
    [
        BRANCH_DISPATCH,
        {**SCHEDULED, "GITHUB_EVENT_NAME": "pull_request"},
        {**SCHEDULED, pd.DRY_RUN_ENV: "1"},
    ],
    ids=["branch-dispatch", "pull-request", "dry-run"],
)
def test_only_a_scheduled_or_main_run_is_recorded(env) -> None:
    api = FakeIssues()

    assert _record_run(api, 1, env=env) is False
    assert api.writes == []


def test_a_record_ignores_an_issue_that_the_bot_did_not_open() -> None:
    api = FakeIssues()
    api.issues[7] = {
        "title": RECORD_TITLE,
        "body": "",
        "labels": [],
        "state": "open",
        "author": "someone-else",
        "comments": [],
    }

    assert _record_run(api, 1) is True

    assert api.issues[7]["comments"] == []
    assert api.open_titles().count(RECORD_TITLE) == 2


def _clean_run(api, ch, n: int, *, env=SCHEDULED):
    return pd.resolve_page_state(
        env,
        job=JOB,
        label=LABEL,
        deliver_page=ch.page,
        run_url=f"https://github.com/wangzitian0/infra2/actions/runs/{n}",
        now=day(n),
        api=api,
    )


def test_a_clean_run_closes_the_record_of_failed_runs() -> None:
    """The unknown ends with a clean run: no open issue says the job is still red."""
    api, ch = FakeIssues(), Channels()
    _record_run(api, 1)

    out = _clean_run(api, ch, 2)

    assert out.exit_code == 0 and ch.pages == []
    assert api.open_titles() == []
    assert api.issues[101]["comments"] == [
        "The job ran clean in https://github.com/wangzitian0/infra2/actions/runs/2."
    ]
    # a later failed run without a finding opens a new record
    _record_run(api, 3)
    assert api.open_titles() == [RECORD_TITLE] and 102 in api.issues


def test_the_record_finds_its_issue_through_the_real_client() -> None:
    """The real listing gives the author only together with the body. A record that
    does not ask for it opens a new issue in each run, and no clean run closes one."""
    listed = [{"number": 7, "title": RECORD_TITLE, "body": "", "user": {"login": BOT}}]
    sent = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def opener(request, timeout):
        if request.get_method() == "GET":
            return Reply(json.dumps(listed).encode())
        sent.append((request.get_method(), request.full_url.rsplit("/infra2", 1)[1]))
        return Reply(b"{}")

    api = GitHubIssues("wangzitian0/infra2", "token-for-tests", opener=opener)

    assert _record_run(api, 1) is True
    _clean_run(api, Channels(), 2)

    assert sent == [
        ("POST", "/issues/7/comments"),
        ("POST", "/issues/7/comments"),
        ("PATCH", "/issues/7"),
    ]


def test_a_drill_never_closes_the_record() -> None:
    api, ch = FakeIssues(), Channels()
    _record_run(api, 1)

    _clean_run(api, ch, 2, env=BRANCH_DISPATCH)

    assert api.open_titles() == [RECORD_TITLE]


def test_a_record_that_cannot_be_closed_never_fails_the_clean_run(capsys) -> None:
    api, ch = FakeIssues(), Channels()
    _record_run(api, 1)
    api.fail_ops = {"close"}

    out = _clean_run(api, ch, 2)

    assert out.exit_code == 0
    assert "::warning::" in capsys.readouterr().out
    assert api.open_titles() == [RECORD_TITLE]


@pytest.mark.parametrize("failing", ["listing", "write"])
def test_a_record_that_cannot_be_written_never_raises(failing, capsys) -> None:
    api = FakeIssues()
    if failing == "listing":
        api.listing_error = ListingFailed("HTTP 502")
    else:
        api.write_error = RuntimeError("HTTP 500")

    assert _record_run(api, 1) is False
    assert "::warning::" in capsys.readouterr().out


def test_state_is_per_job() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])

    other = dedup_page(
        SCHEDULED,
        job="vault-self-refresh-audit",
        findings=[Finding("A")],
        page_message="PAGE: vault",
        deliver_page=ch.page,
        deliver_report=ch.report,
        now=day(2),
        api=api,
    )

    assert other.action == PAGE  # the same key under another job is a new condition
    assert sorted(api.open_titles()) == [
        "ops-checks paged: facet-reconcile",
        "ops-checks paged: vault-self-refresh-audit",
    ]


# --- dry run and drill -----------------------------------------------------------------------


class ExplodingIssues:
    """Any call at all is a failure: a dry run must not even read."""

    def __getattr__(self, name):
        raise AssertionError(f"dry run touched the issues API: {name}")


def test_a_dry_run_delivers_nothing_and_touches_no_issue(capsys) -> None:
    ch = Channels()
    env = {**SCHEDULED, "WATCHDOG_DRY_RUN": "1"}

    out = run_day(ExplodingIssues(), ch, 1, keys=["A"], env=env)
    resolved = run_day(ExplodingIssues(), ch, 2, keys=[], env=env)

    assert out.action == NONE and resolved.action == NONE
    assert (ch.pages, ch.reports) == ([], [])
    assert "PAGE: details of today" in capsys.readouterr().out  # shown, not sent


def test_manual_ssh_diagnostics_do_not_use_or_write_state() -> None:
    """issue_trail_mode is OFF for them: page as before, no state, no RESOLVED."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    env = {**SCHEDULED, "INFRA2_WATCHDOG_SSH_TARGETS_OVERRIDDEN": "1"}
    writes = list(api.writes)

    paged = run_day(api, ch, 2, keys=["A"], env=env)
    silent = run_day(api, ch, 3, keys=[], env=env)

    assert paged.action == PAGE and silent.action == NONE
    assert api.writes == writes and api.open_titles() != []


def test_a_drill_pages_but_records_nothing_so_the_next_scheduled_run_pages() -> None:
    """A drill's identity must not become what a scheduled run trusts: the real
    first page of that identity would otherwise read as "still unresolved"."""
    api, ch = FakeIssues(), Channels()
    drill = {
        **SCHEDULED,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "INFRA2_PEER_LIVENESS_BOUND_CAP_HOURS": "0",
    }

    first = run_day(api, ch, 1, keys=["A"], env=drill)

    assert first.action == PAGE and len(ch.pages) == 1
    assert api.issues == {} and api.writes == []  # nothing recorded, nothing opened
    # the next scheduled run with the same identity is its first appearance
    scheduled = run_day(api, ch, 2, keys=["A"])
    assert scheduled.action == PAGE and len(ch.pages) == 2 and ch.reports == []
    assert api.open_titles() == ["ops-checks paged: facet-reconcile"]


def test_a_drill_never_closes_resolves_or_rewrites_recorded_state() -> None:
    api, ch = FakeIssues(), Channels()
    drill = {
        **SCHEDULED,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "INFRA2_PEER_LIVENESS_BOUND_CAP_HOURS": "0",
    }
    run_day(api, ch, 1, keys=["A"])  # recorded by a scheduled run
    writes = list(api.writes)

    clear = run_day(api, ch, 2, keys=[], env=drill)
    changed = run_day(api, ch, 2, keys=["A", "drill"], env=drill)
    same = run_day(api, ch, 2, keys=["A"], env=drill)

    assert clear.action == NONE  # no RESOLVED from a run whose green proves nothing
    assert changed.action == PAGE and same.action == REPORT
    assert api.writes == writes and api.open_titles() != []
    # the scheduled state is untouched: tomorrow's real run is still day 2 of {A}
    assert run_day(api, ch, 3, keys=["A"]).action == REPORT
    assert run_day(api, ch, 4, keys=[]).action == RESOLVED


def test_a_branch_dispatch_never_closes_or_records_either() -> None:
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    writes = list(api.writes)

    out = run_day(api, ch, 2, keys=[], env=BRANCH_DISPATCH)
    new = run_day(api, ch, 2, keys=["B"], env=BRANCH_DISPATCH)

    assert out.action == NONE and new.action == PAGE
    assert api.writes == writes and api.open_titles() != []
    assert len(ch.pages) == 2


# --- a report shows what the identity leaves out ----------------------------------------------


def test_a_report_carries_the_current_detail_lines_so_a_worsening_is_visible() -> None:
    """Identity excludes readings, so a finding getting worse does not page; the
    daily report must show it."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])

    findings = [Finding("A", "A: backup is 190h old (bound 180h), 3 of 8 artifacts")]
    outcome = dedup_page(
        SCHEDULED,
        job=JOB,
        findings=findings,
        page_message="PAGE",
        deliver_page=ch.page,
        deliver_report=ch.report,
        now=day(2),
        api=api,
    )

    assert outcome.action == REPORT and len(ch.pages) == 1
    assert "A: backup is 190h old (bound 180h), 3 of 8 artifacts" in ch.reports[-1]
    # an explicit detail text wins over the findings' own lines, and is bounded
    explicit = "\n".join(f"- line {n}" for n in range(40)) + "\n- line 0"
    dedup_page(
        SCHEDULED,
        job=JOB,
        findings=findings,
        page_message="PAGE",
        deliver_page=ch.page,
        deliver_report=ch.report,
        detail=explicit,
        now=day(2),
        api=api,
    )
    text = ch.reports[-1]
    assert "- line 14" in text and "- line 15" not in text
    assert "…及另外 25 行" in text  # 40 unique lines, 15 shown
    assert text.count("- line 0") == 1  # unique


# --- the real workflow steps, executed ---------------------------------------------------------


#: The workflow job that pages for a dedup job, where the two names differ: the report
#: job pages once for every segment of the scheduled App audit (#2545).
PAGING_JOB = {"scheduled-app-audit": "scheduled-app-audit-report"}


def _steps(job: str) -> dict[str, dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    body = jobs[PAGING_JOB.get(job, job)]
    return {step["name"]: step for step in body["steps"] if "name" in step}


def _script(job: str, step: str) -> str:
    """The Python heredoc or CLI module call of a workflow step."""
    run = _steps(job)[step]["run"].strip()
    if run.startswith("python -m common.observability.page_dedup "):
        import shlex

        argv = shlex.split(run)[3:]
        return (
            "from common.observability import page_dedup\n"
            f"raise SystemExit(page_dedup.main({argv!r}))\n"
        )
    return run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


def _execute(job: str, step: str) -> int:
    with pytest.raises(SystemExit) as stop:
        exec(compile(_script(job, step), f"{job}/{step}", "exec"), {"__name__": "x"})
    return stop.value.code


#: job -> (alert step, resolve step)
DEDUPED_JOBS = {
    "audit": ("Alert on confirmed failure", "Resolve the paged failures"),
    "scheduled-app-audit": ("Alert on confirmed failure", "Resolve the paged failures"),
    "host-hygiene-schedule": ("Alert on failure", "Resolve the host-hygiene alert"),
    "facet-reconcile": ("Alert on confirmed findings", "Resolve the paged findings"),
    "vault-self-refresh-audit": (
        "Alert on confirmed failure",
        "Resolve the paged failures",
    ),
    "secrets-reconcile": ("Alert on confirmed findings", "Resolve the paged findings"),
}


@pytest.mark.parametrize("job", DEDUPED_JOBS)
def test_each_deduplicated_job_is_wired_through_page_dedup(job) -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    body = workflow["jobs"][PAGING_JOB.get(job, job)]
    alert, resolve = DEDUPED_JOBS[job]
    steps = _steps(job)
    names = [step.get("name") for step in body["steps"]]
    dry_run = "!(github.event_name == 'workflow_dispatch' && inputs.dry_run)"

    # issues: write for this job only, never workflow-wide (least privilege per job)
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    expected_perms = {"contents": "read", "issues": "write"}
    if job != "host-hygiene-schedule":
        expected_perms["actions"] = "read"
    assert body["permissions"] == expected_perms
    # the token reaches only the two steps that use it, not the job's other steps
    assert "GITHUB_TOKEN" not in body["env"]
    assert steps[alert]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert steps[resolve]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    # a failed run pages through the dedup, a green run resolves; neither on a dry run
    if job in PAGING_JOB:
        # The paging job also reads the result of each job that it pages for.
        needs = body["needs"]
        assert needs
        assert steps[alert]["if"] == (
            "${{ !cancelled() && (failure() || "
            + " || ".join(f"needs.{n}.result != 'success'" for n in needs)
            + f") && {dry_run} }}}}"
        )
        assert steps[resolve]["if"] == (
            "${{ success() && "
            + " && ".join(f"needs.{n}.result == 'success'" for n in needs)
            + f" && {dry_run} }}}}"
        )
    else:
        assert steps[alert]["if"] == f"failure() && {dry_run}"
        assert steps[resolve]["if"] == f"success() && {dry_run}"
    assert names.index(alert) < names.index(resolve)
    alert_run = steps[alert]["run"].strip()
    resolve_run = steps[resolve]["run"].strip()
    if alert_run.startswith("python -m common.observability.page_dedup "):
        assert "common.observability.page_dedup alert" in alert_run
        assert "common.observability.page_dedup resolve" in resolve_run
    else:
        assert f'job="{job}"' in alert_run and "dedup_page(" in alert_run
        assert "deliver_page=deliver_out_of_band_alert" in alert_run
        assert f'job="{job}"' in resolve_run
        assert "resolve_page_state(" in resolve_run
    # the pager is never called directly any more: that was the daily re-page
    assert "deliver_out_of_band_alert(" not in alert_run
    assert "deliver_out_of_band_alert(" not in resolve_run
    # the "still unresolved" report needs the reports chat in the alert step
    reports = {
        "INFRA2_REPORTS_FEISHU_APP_ID",
        "INFRA2_REPORTS_FEISHU_APP_SECRET",
        "INFRA2_REPORTS_FEISHU_CHAT_ID",
    }
    assert reports <= set(steps[alert].get("env", {})) | set(body["env"])


@pytest.fixture
def step_env(monkeypatch):
    """The environment of a scheduled run, with the page channels and issues faked."""
    api, channels = FakeIssues(), Channels()
    import tools.out_of_band_watchdog as watchdog

    monkeypatch.setattr(pd, "_api_from_env", lambda _env: api)
    monkeypatch.setattr(pd, "deliver_infra2_report", channels.report)
    monkeypatch.setattr(pd._alert_delivery, "deliver_out_of_band_alert", channels.page)
    monkeypatch.setattr(watchdog, "deliver_out_of_band_alert", channels.page)
    for name, value in SCHEDULED.items():
        monkeypatch.setenv(name, value)
    return api, channels, monkeypatch


def _assert_step_lifecycle(
    job: str,
    step_env,
    *,
    set_state,
    day1_str: str,
    day1_match: str,
    age: int,
    day2_str: str,
    day2_day: int,
    unproven_fn,
    clean_fn,
    clean_step: str,
    resolved_header: str,
) -> None:
    api, ch, _ = step_env
    alert, resolve = DEDUPED_JOBS[job]

    set_state(day1_str)
    assert _execute(job, alert) == 0
    assert len(ch.pages) == 1 and day1_match in ch.pages[0]

    age_state(api, job, age)
    set_state(day2_str)
    assert _execute(job, alert) == 0
    assert len(ch.pages) == 1
    assert ch.reports[0].startswith(f"[报告] 仍未恢复 · 第 {day2_day} 天 · {job}")

    unproven_fn()
    assert len(ch.pages) >= 1 and api.open_titles() != []

    clean_fn()
    assert _execute(job, resolve if clean_step == "resolve" else alert) == 0
    assert ch.pages[-1].startswith(resolved_header)
    assert api.open_titles() == []


def test_facet_steps_page_report_and_resolve(step_env, tmp_path) -> None:
    import common.deploy.facet_reconcile as fr

    # The workflow steps import `run_all` from the entry point, so the test patches
    # it there; the other names come from the module that holds the logic.
    import tools.facet_reconcile as entry

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["facet-reconcile"]
    observation = tmp_path / "observation.json"
    monkeypatch.setenv(fr.OBSERVATION_ENV, str(observation))

    def sections(note="", *, dns="ran", compose_blocked=False):
        return [
            fr.Section(
                "compose-id", blockers=["live lookup failed"] if compose_blocked else []
            ),
            fr.Section("config-hash"),
            fr.Section(
                "dns",
                confirmed=[f"a.example.test {note}"] if note else [],
                confirmed_keys=["dns:a.example.test"] if note else [],
                skipped="Cloudflare API observation blocked"
                if dns == "skipped"
                else "",
            ),
        ]

    def unproven():
        monkeypatch.setattr(entry, "run_all", lambda: sections(dns="skipped"))
        fr.write_observation(sections(dns="skipped"))
        assert _execute("facet-reconcile", resolve) == 0
        monkeypatch.setattr(entry, "run_all", lambda: sections(dns="skipped"))
        assert _execute("facet-reconcile", alert) == 0

    _assert_step_lifecycle(
        "facet-reconcile",
        step_env,
        set_state=lambda s: monkeypatch.setattr(entry, "run_all", lambda: sections(s)),
        day1_str="missing since 09-20",
        day1_match="[dns] a.example.test missing since 09-20",
        age=1,
        day2_str="missing since 09-20 (day 2)",
        day2_day=2,
        unproven_fn=unproven,
        clean_fn=lambda: (
            monkeypatch.setattr(entry, "run_all", lambda: sections()),
            fr.write_observation(sections()),
        ),
        clean_step="resolve",
        resolved_header="✅ [已恢复] 每日 facet 对账",
    )

    monkeypatch.setattr(entry, "run_all", lambda: sections(compose_blocked=True))
    fr.write_observation(sections(compose_blocked=True))
    assert _execute("facet-reconcile", alert) == 0
    assert ch.pages[-1].startswith("✅ [已恢复] 每日 facet 对账")
    assert api.open_titles() == []

    monkeypatch.setattr(entry, "run_all", lambda: sections("missing again"))
    fr.write_observation(sections("missing again"))
    assert _execute("facet-reconcile", alert) == 0
    pages = len(ch.pages)
    observation.unlink(missing_ok=True)
    assert _execute("facet-reconcile", resolve) == 0
    assert len(ch.pages) == pages and api.open_titles() != []
    monkeypatch.setattr(entry, "run_all", lambda: sections())
    fr.write_observation(sections())
    assert _execute("facet-reconcile", resolve) == 0
    assert ch.pages[-1].startswith("✅ [已恢复] 每日 facet 对账")
    assert api.open_titles() == []


def test_vault_steps_page_report_and_resolve(step_env, tmp_path) -> None:
    import tools.vault_self_refresh_audit_check as vault

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["vault-self-refresh-audit"]
    saved = tmp_path / "vault-report.json"
    monkeypatch.setenv(vault.REPORT_ENV, str(saved))

    def report(summary: str, status="fail", result_status="fail"):
        return {
            "status": status,
            "results": [
                {
                    "service_id": "platform/redis",
                    "check_id": "agent",
                    "status": result_status,
                    "severity": "critical",
                    "summary": summary,
                }
            ],
        }

    def write_report(data: dict) -> None:
        saved.write_text(json.dumps(data), encoding="utf-8")

    def unproven():
        write_report(report("?", "fail", "error"))
        assert _execute("vault-self-refresh-audit", alert) == 0
        assert _execute("vault-self-refresh-audit", resolve) == 0

    _assert_step_lifecycle(
        "vault-self-refresh-audit",
        step_env,
        set_state=lambda s: write_report(report(s)),
        day1_str="restarted 3 times",
        day1_match="restarted 3 times",
        age=2,
        day2_str="restarted 8 times",
        day2_day=3,
        unproven_fn=unproven,
        clean_fn=lambda: write_report(report("ok", "pass", "pass")),
        clean_step="alert",
        resolved_header="✅ [已恢复] Vault self-refresh 审计",
    )


def test_vault_info_for_a_check_that_could_not_compare_does_not_resolve_its_failure(
    step_env, tmp_path
) -> None:
    """`deployed-template` answers `info` ("could not compare") when it could not look
    and `fail` when the template is stale: the audit passes on the info, but the
    earlier failure is unknown, not gone."""
    import tools.vault_self_refresh_audit_check as vault

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["vault-self-refresh-audit"]
    saved = tmp_path / "vault-report.json"
    monkeypatch.setenv(vault.REPORT_ENV, str(saved))

    def report(result_status: str, status: str) -> dict:
        return {
            "status": status,
            "results": [
                {
                    "service_id": "platform/redis",
                    "check_id": "deployed-template",
                    "status": result_status,
                    "severity": "P1" if result_status == "fail" else "P3",
                    "summary": "template",
                }
            ],
        }

    saved.write_text(json.dumps(report("fail", "fail")), encoding="utf-8")
    assert _execute("vault-self-refresh-audit", alert) == 0
    assert len(ch.pages) == 1

    # failed job, rerun passes on an `info`
    saved.write_text(json.dumps(report("info", "pass")), encoding="utf-8")
    assert _execute("vault-self-refresh-audit", alert) == 0
    # green job whose saved report has the same `info`
    saved.write_text(json.dumps(report("info", "pass")), encoding="utf-8")
    assert _execute("vault-self-refresh-audit", resolve) == 0
    assert len(ch.pages) == 1 and api.open_titles() != []

    # the template was compared and matches: now it is resolved
    saved.write_text(json.dumps(report("pass", "pass")), encoding="utf-8")
    assert _execute("vault-self-refresh-audit", resolve) == 0
    assert ch.pages[-1].startswith("✅ [已恢复] Vault self-refresh 审计")
    assert api.open_titles() == []


def test_secrets_steps_page_report_and_resolve(step_env, tmp_path) -> None:
    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["secrets-reconcile"]
    path = tmp_path / "report.json"
    monkeypatch.setenv("SECRETS_RECONCILE_REPORT", str(path))

    def write(used: int, *, capacity=True, transport_error=""):
        path.write_text(
            json.dumps(
                {
                    "ok": False,
                    "stores": [],
                    "capacity": {
                        "ok": False,
                        "items": [
                            {
                                "name": "cloudflare.kv.write",
                                "used": used,
                                "limit": 1000,
                                "window": "day",
                                "level": "exceeded" if used > 1000 else "ok",
                            }
                        ],
                    }
                    if capacity
                    else None,
                    **({"transport_error": transport_error} if transport_error else {}),
                }
            ),
            encoding="utf-8",
        )

    def unproven():
        write(10, capacity=False)
        assert _execute("secrets-reconcile", alert) == 0
        assert _execute("secrets-reconcile", resolve) == 0
        path.write_text(json.dumps({"ok": False, "transport_error": "ssh"}), "utf-8")
        assert _execute("secrets-reconcile", alert) == 0

    _assert_step_lifecycle(
        "secrets-reconcile",
        step_env,
        set_state=lambda s: write(int(s)),
        day1_str="1198",
        day1_match="quota cloudflare.kv.write 1198/1000 per day exceeded",
        age=1,
        day2_str="1500",
        day2_day=2,
        unproven_fn=unproven,
        clean_fn=lambda: write(10),
        clean_step="resolve",
        resolved_header="✅ [已恢复] 密钥对账与容量",
    )


def test_secrets_store_reconciled_without_1password_does_not_resolve_its_findings(
    step_env, tmp_path
) -> None:
    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["secrets-reconcile"]
    path = tmp_path / "report.json"
    monkeypatch.setenv("SECRETS_RECONCILE_REPORT", str(path))

    def write(*, missing, note=""):
        row = {
            "service": "platform/alerting",
            "env": "staging",
            "missing": missing,
            "ok": not missing,
        }
        if note:
            row["note"] = note
        path.write_text(
            json.dumps({"ok": False, "stores": [row], "capacity": {"items": []}}),
            encoding="utf-8",
        )

    write(missing=["FEISHU_APP_ID"])
    assert _execute("secrets-reconcile", alert) == 0
    assert len(ch.pages) == 1

    # 1Password was unavailable, so the comparison that found it could not be repeated
    write(missing=[], note="1Password unavailable: ssh timeout")
    assert _execute("secrets-reconcile", resolve) == 0
    assert len(ch.pages) == 1 and api.open_titles() != []

    write(missing=[])
    assert _execute("secrets-reconcile", resolve) == 0
    assert ch.pages[-1].startswith("✅ [已恢复] 密钥对账与容量")


def test_audit_steps_page_report_and_resolve(step_env, tmp_path) -> None:
    import common.deploy.deploy_guard_audit as dga

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["audit"]
    guard_report = tmp_path / "deploy-guard-audit-report.json"
    monkeypatch.setenv(dga.REPORT_ENV, str(guard_report))

    def write_state(*, summary="unmapped compose"):
        checks = {k: {"status": "pass", "summary": k} for k in dga.STATIC_GUARD_KEYS}
        if summary:
            checks["guard:fanout-sufficiency"] = {
                "status": "fail",
                "summary": summary,
            }
        guard_report.write_text(json.dumps({"checks": checks}), encoding="utf-8")

    def unproven():
        guard_report.unlink(missing_ok=True)
        assert _execute("audit", resolve) == 0

    _assert_step_lifecycle(
        "audit",
        step_env,
        set_state=lambda s: write_state(summary=s),
        day1_str="unmapped compose",
        day1_match="unmapped compose",
        age=1,
        day2_str="unmapped compose v2",
        day2_day=2,
        unproven_fn=unproven,
        clean_fn=lambda: write_state(summary=""),
        clean_step="resolve",
        resolved_header="✅ [已恢复] 部署守卫审计",
    )


def test_scheduled_app_audit_steps_page_report_and_resolve(step_env, tmp_path) -> None:
    import common.deploy.deploy_guard_audit as dga
    from common.core._sdk_wire import CheckVerdict, StageRecord

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["scheduled-app-audit"]
    guard_report = tmp_path / "deploy-guard-audit-report.json"
    stage_dir = tmp_path / "stage-records"
    stage_record_path = (
        stage_dir / "stage-staging.provider_regression-post-sha-abc.json"
    )
    monkeypatch.setenv(dga.REPORT_ENV, str(guard_report))
    monkeypatch.setenv("STAGE_RECORD_DIR", str(stage_dir))

    def write_state(
        *, canary_fail=False, hook_summary="verdict age 49h", skip_hooks=False
    ):
        checks = {k: {"status": "pass", "summary": k} for k in dga.RUNTIME_GUARD_KEYS}
        if canary_fail:
            checks["guard:canary-verify-staging"] = {
                "status": "fail",
                "summary": "canary staging down",
            }
        guard_report.write_text(json.dumps({"checks": checks}), encoding="utf-8")
        if skip_hooks:
            stage_record_path.unlink(missing_ok=True)
        else:
            stage_dir.mkdir(exist_ok=True)
            rec = StageRecord(
                env="staging.provider_regression",
                phase="post",
                subject="sha:abc",
                ref="refs/heads/main",
                event="schedule",
                run_url="https://github.com/wangzitian0/infra2/actions/runs/9",
                started_at="2026-11-01T00:00:00Z",
                finished_at="2026-11-01T00:01:00Z",
                checks=(
                    CheckVerdict(
                        "truealpha/app:scheduled_audit",
                        not bool(hook_summary),
                        f"[v0.2.87] {hook_summary or 'ok'}",
                    ),
                ),
            )
            stage_record_path.write_text(json.dumps(rec.to_dict()), encoding="utf-8")

    def unproven():
        write_state(hook_summary="", skip_hooks=True)
        assert _execute("scheduled-app-audit", resolve) == 0
        write_state(canary_fail=True, hook_summary="verdict age 73h")
        assert _execute("scheduled-app-audit", alert) == 0
        assert len(ch.pages) == 2 and "guard:canary-verify-staging" in ch.pages[-1]

    _assert_step_lifecycle(
        "scheduled-app-audit",
        step_env,
        set_state=lambda s: write_state(hook_summary=s),
        day1_str="verdict age 49h",
        day1_match="verdict age 49h",
        age=1,
        day2_str="verdict age 73h",
        day2_day=2,
        unproven_fn=unproven,
        clean_fn=lambda: write_state(canary_fail=False, hook_summary=""),
        clean_step="resolve",
        resolved_header="✅ [已恢复] 应用运行态与 Canary 定时审计",
    )


@pytest.mark.parametrize("night", ["lost", "moved"])
def test_a_lost_or_moved_audit_segment_never_resolves_the_page_of_its_service(
    step_env, tmp_path, night
) -> None:
    """#2545: segment `b/app 1` sends no report (lost), or its release moved before its turn
    (moved). The other segment and the Canary check pass, yet the open `app-hook:b/app`
    page stays open. A lost segment pages; a moved one pages nothing and resolves nothing."""
    import common.deploy.deploy_guard_audit as dga
    from common.core._sdk_wire import CheckVerdict, StageRecord

    api, ch, monkeypatch = step_env
    alert, resolve = DEDUPED_JOBS["scheduled-app-audit"]
    report = tmp_path / "deploy-guard-audit-report.json"
    records = tmp_path / "stage-records"
    monkeypatch.setenv(dga.REPORT_ENV, str(report))
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    name = "stage-staging.provider_regression-post-sha-abc"

    def record(position: int, service: str, ok: bool) -> None:
        folder = records / f"{name}-{position}-2"
        folder.mkdir(parents=True, exist_ok=True)
        rec = StageRecord(
            env="staging.provider_regression",
            phase="post",
            subject="sha:abc",
            ref="refs/heads/main",
            event="schedule",
            run_url="https://github.com/wangzitian0/infra2/actions/runs/9",
            started_at="2026-11-01T00:00:00Z",
            finished_at="2026-11-01T00:01:00Z",
            checks=(CheckVerdict(f"{service}:x", ok, "[v1.0.0] x broke"),),
        )
        (folder / f"{name}.json").write_text(json.dumps(rec.to_dict()), "utf-8")

    def canary_passes() -> None:
        dga.record_check("guard:canary-verify-staging", "pass", "canary")

    def recorded_keys() -> list[str]:
        (issue,) = [i for i in api.issues.values() if i["state"] == "open"]
        return list(pd.parse_marker(issue["body"], "scheduled-app-audit").keys)

    # Day 1: `b/app` is red and pages.
    record(1, "b/app", False)
    record(0, "a/app", True)
    report.write_text(json.dumps({"checks": {}}), encoding="utf-8")
    canary_passes()
    assert _execute("scheduled-app-audit", alert) == 0
    assert "b/app [scheduled_audit @ v1.0.0]" in ch.pages[-1]
    assert recorded_keys() == ["app-hook:b/app:scheduled_audit:staging"]
    shutil.rmtree(records)

    # Day 2, run attempt 2: `a/app` passes; the segment of `b/app` is lost or moved.
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    record(0, "a/app", True)
    segments = tmp_path / "segments"
    green = {"checks": {"guard:scheduled-app-audit": {"status": "pass"}}}
    for position in (0, 1) if night == "moved" else (0,):
        folder = segments / f"{dga.SEGMENT_ARTIFACT_PREFIX}{position}-2"
        folder.mkdir(parents=True)
        (folder / report.name).write_text(json.dumps(green), encoding="utf-8")
    if night == "moved":
        dga.record_unevaluated(
            {"b/app": "release moved from v1.0.0 to v1.0.1 during the audit"},
            env={
                dga.REPORT_ENV: str(
                    segments / f"{dga.SEGMENT_ARTIFACT_PREFIX}1-2" / report.name
                )
            },
        )
    plan = json.dumps(
        [
            {"service": "a/app", "label": "a/app 1", "position": 0, "checks": ["x"]},
            {"service": "b/app", "label": "b/app 1", "position": 1, "checks": ["x"]},
        ]
    )
    merged = dga.cli(["--merge-reports", str(segments), str(records), plan])
    canary_passes()
    pages = len(ch.pages)
    if night == "lost":
        assert merged == 1
        assert _execute("scheduled-app-audit", alert) == 0
        assert "segment b/app 1: no readable report arrived" in ch.pages[-1]
        assert "guard:scheduled-app-audit:b/app#1" in recorded_keys()
    else:
        # Every job passed, so only the resolve step runs: no page of a release red.
        assert merged == 0
        assert recorded_keys() == ["app-hook:b/app:scheduled_audit:staging"]
    assert _execute("scheduled-app-audit", resolve) == 0
    assert not any(page.startswith("✅ [已恢复]") for page in ch.pages)
    assert len(ch.pages) == pages + (1 if night == "lost" else 0)
    assert api.open_titles() != []


def test_page_dedup_cli_alert_resolve_and_stage_bus(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """#2193: `python -m common.observability.page_dedup` drives alert, resolve, stage-alert, and stage-resolve."""
    import common.alerting.delivery as alert_delivery
    from common.core._sdk_wire import CheckVerdict, StageRecord
    from common.observability import page_dedup

    api = FakeIssues()
    pages: list[str] = []
    monkeypatch.setattr(page_dedup, "_api_from_env", lambda _env: api)
    monkeypatch.setattr(
        alert_delivery,
        "deliver_out_of_band_alert",
        lambda _env, text: pages.append(text),
    )

    base_env = {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REPOSITORY": "wangzitian0/infra2",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "42",
        "GITHUB_TOKEN": "tok",
    }

    # 1. Generic `alert --no-feishu` and `resolve --no-feishu`
    assert (
        page_dedup.main(
            [
                "alert",
                "--job",
                "ops-checks.cli-test",
                "--label",
                "CLI Test",
                "--finding",
                "k1=first failure",
                "--no-feishu",
            ],
            env=base_env,
        )
        == 0
    )
    assert pages == []
    assert api.open_titles() == ["ops-checks paged: ops-checks.cli-test"]
    capsys.readouterr()

    age_state(api, "ops-checks.cli-test", 1)
    assert (
        page_dedup.main(
            [
                "alert",
                "--job",
                "ops-checks.cli-test",
                "--label",
                "CLI Test",
                "--finding",
                "k1=first failure",
                "--no-feishu",
            ],
            env=base_env,
        )
        == 0
    )
    assert "仍未恢复 · 第 2 天 · ops-checks.cli-test" in capsys.readouterr().out

    assert (
        page_dedup.main(
            [
                "resolve",
                "--job",
                "ops-checks.cli-test",
                "--label",
                "CLI Test",
                "--no-feishu",
            ],
            env=base_env,
        )
        == 0
    )
    assert api.open_titles() == []

    # 2. `stage-alert` and `stage-resolve` from `StageRecord` directory
    records_dir = tmp_path / "stage-records"
    records_dir.mkdir()
    red_post = StageRecord(
        env="staging.release_validation",
        phase="post",
        subject="tag:v3.2.100",
        ref="refs/tags/v3.2.100",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/42",
        started_at="2026-12-01T00:00:00Z",
        finished_at="2026-12-01T00:01:00Z",
        checks=(
            CheckVerdict(
                "truealpha/app:staging_gate",
                False,
                "[v0.3.1] core journey failed",
            ),
        ),
        alert_text="⚠️ Post-deploy hook FAILED for v3.2.100",
    )
    record_file = (
        records_dir / "stage-staging.release_validation-post-tag-v3.2.100.json"
    )
    record_file.write_text(json.dumps(red_post.to_dict()), encoding="utf-8")

    stage_env = {
        **base_env,
        "GITHUB_EVENT_NAME": "push",
        "INPUT_AFTER": "v3.2.100",
        "INPUT_PROMOTE_PROD": "false",
        "RECONCILE_PHASE": "reconcile-deploy",
        "FAILED_JOB": "post",
    }
    assert (
        page_dedup.main(
            ["stage-alert", "--records-dir", str(records_dir)],
            env=stage_env,
        )
        == 0
    )
    assert len(pages) == 1
    assert "Post-deploy hook FAILED for v3.2.100" in pages[0]
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]

    green_post = StageRecord(
        env="staging.release_validation",
        phase="post",
        subject="tag:v3.2.101",
        ref="refs/tags/v3.2.101",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/43",
        started_at="2026-12-01T00:02:00Z",
        finished_at="2026-12-01T00:03:00Z",
        checks=(
            CheckVerdict(
                "truealpha/app:staging_gate",
                True,
                "[v0.3.2] ok",
            ),
        ),
    )
    record_file.write_text(json.dumps(green_post.to_dict()), encoding="utf-8")
    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env={
                **base_env,
                "GITHUB_EVENT_NAME": "push",
                "INPUT_PROMOTE_PROD": "false",
            },
        )
        == 0
    )
    assert len(pages) == 2 and pages[-1].startswith("✅ [已恢复]")
    assert api.open_titles() == []


def test_stage_dispatch_tag_ref_resolves_full_only_with_operation_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2367/#2402: tag-ref workflow_dispatch runs FULL in stage-alert/resolve with matching operation StageRecord."""
    import common.alerting.delivery as alert_delivery
    from common.core._sdk_wire import CheckVerdict, StageRecord
    from common.observability import page_dedup

    api = FakeIssues()
    pages: list[str] = []
    monkeypatch.setattr(page_dedup, "_api_from_env", lambda _env: api)
    monkeypatch.setattr(
        alert_delivery,
        "deliver_out_of_band_alert",
        lambda _env, text: pages.append(text),
    )

    records_dir = tmp_path / "stage-records"
    records_dir.mkdir()
    record_file = (
        records_dir / "stage-staging.release_validation-operation-tag-v4.10.17.json"
    )
    red_op = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.17",
        ref="refs/tags/v4.10.17",
        event="dispatch",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/100",
        started_at="2026-12-15T00:00:00Z",
        finished_at="2026-12-15T00:01:00Z",
        checks=(CheckVerdict("app:todo_v4_16/app", False, "deploy failed"),),
        alert_text="🚨 IaC reconcile FAILED for v4.10.17 (staging soak): deploy failed.",
    )
    record_file.write_text(json.dumps(red_op.to_dict()), encoding="utf-8")

    tag_dispatch_env = {
        **SCHEDULED,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/tags/v4.10.17",
        "GITHUB_REF_NAME": "v4.10.17",
        "INPUT_AFTER": "v4.10.17",
        "INPUT_PROMOTE_PROD": "false",
        "RECONCILE_PHASE": "reconcile-deploy",
        "FAILED_JOB": "operation",
    }
    assert (
        page_dedup.main(
            ["stage-alert", "--records-dir", str(records_dir)],
            env=tag_dispatch_env,
        )
        == 0
    )
    assert len(pages) == 1
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]

    green_op = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.17",
        ref="refs/tags/v4.10.17",
        event="dispatch",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/101",
        started_at="2026-12-15T00:02:00Z",
        finished_at="2026-12-15T00:03:00Z",
        checks=(CheckVerdict("app:todo_v4_16/app", True, "ok"),),
    )
    record_file.write_text(json.dumps(green_op.to_dict()), encoding="utf-8")
    resolve_env = {
        **tag_dispatch_env,
        "FAILED_JOB": "",
    }
    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env=resolve_env,
        )
        == 0
    )
    assert len(pages) == 2 and pages[-1].startswith("✅ [已恢复]")
    assert api.open_titles() == []


def test_stage_dispatch_partial_post_or_branch_stays_open_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Partial `post`-only tag dispatch, branch dispatch, or bounded/override runs stay OPEN_ONLY/OFF."""
    import common.alerting.delivery as alert_delivery
    from common.core._sdk_wire import CheckVerdict, StageRecord
    from common.observability import page_dedup
    from common.observability.estate_scheduler_liveness import BOUND_CAP_ENV

    api = FakeIssues()
    pages: list[str] = []
    monkeypatch.setattr(page_dedup, "_api_from_env", lambda _env: api)
    monkeypatch.setattr(
        alert_delivery,
        "deliver_out_of_band_alert",
        lambda _env, text: pages.append(text),
    )

    records_dir = tmp_path / "stage-records"
    records_dir.mkdir()
    red_op = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.16",
        ref="refs/tags/v4.10.16",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/90",
        started_at="2026-12-14T23:00:00Z",
        finished_at="2026-12-14T23:01:00Z",
        checks=(CheckVerdict("app:todo_v4_16/app", False, "deploy failed"),),
        alert_text="🚨 IaC reconcile FAILED for v4.10.16 (staging soak): deploy failed.",
    )
    op_file = (
        records_dir / "stage-staging.release_validation-operation-tag-v4.10.16.json"
    )
    op_file.write_text(json.dumps(red_op.to_dict()), encoding="utf-8")
    assert (
        page_dedup.main(
            ["stage-alert", "--records-dir", str(records_dir)],
            env={
                **SCHEDULED,
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_REF": "refs/tags/v4.10.16",
                "INPUT_AFTER": "v4.10.16",
                "INPUT_PROMOTE_PROD": "false",
                "RECONCILE_PHASE": "reconcile-deploy",
                "FAILED_JOB": "operation",
            },
        )
        == 0
    )
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]
    op_file.unlink()
    capsys.readouterr()

    # 1. Partial `phase="post"` only (no `operation` record) on tag workflow_dispatch stays OPEN_ONLY.
    post_only = StageRecord(
        env="staging.release_validation",
        phase="post",
        subject="tag:v4.10.17",
        ref="refs/tags/v4.10.17",
        event="dispatch",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/102",
        started_at="2026-12-15T00:04:00Z",
        finished_at="2026-12-15T00:05:00Z",
        checks=(CheckVerdict("truealpha/app:staging_gate", True, "[v0.3.2] ok"),),
    )
    post_file = records_dir / "stage-staging.release_validation-post-tag-v4.10.17.json"
    post_file.write_text(json.dumps(post_only.to_dict()), encoding="utf-8")

    tag_dispatch_env = {
        **SCHEDULED,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/tags/v4.10.17",
        "INPUT_PROMOTE_PROD": "false",
    }
    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env=tag_dispatch_env,
        )
        == 0
    )
    assert (
        "open-only run (drill or branch dispatch) never resolves"
        in capsys.readouterr().out
    )
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]
    assert len(pages) == 1

    # 2. Branch workflow_dispatch stays OPEN_ONLY even when an operation record exists.
    green_op = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.17",
        ref="refs/tags/v4.10.17",
        event="dispatch",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/103",
        started_at="2026-12-15T00:06:00Z",
        finished_at="2026-12-15T00:07:00Z",
        checks=(CheckVerdict("app:todo_v4_16/app", True, "ok"),),
    )
    op_v17 = (
        records_dir / "stage-staging.release_validation-operation-tag-v4.10.17.json"
    )
    op_v17.write_text(json.dumps(green_op.to_dict()), encoding="utf-8")

    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env={**BRANCH_DISPATCH, "INPUT_PROMOTE_PROD": "false"},
        )
        == 0
    )
    assert (
        "open-only run (drill or branch dispatch) never resolves"
        in capsys.readouterr().out
    )
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]

    # 3. Bound-cap or SSH-override on tag dispatch also stays non-FULL.
    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env={**tag_dispatch_env, BOUND_CAP_ENV: "5"},
        )
        == 0
    )
    assert (
        "open-only run (drill or branch dispatch) never resolves"
        in capsys.readouterr().out
    )
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]

    assert (
        page_dedup.main(
            ["stage-resolve", "--records-dir", str(records_dir)],
            env={**tag_dispatch_env, "INFRA2_WATCHDOG_SSH_TARGETS_OVERRIDDEN": "1"},
        )
        == 0
    )
    assert "dedup is off for this run" in capsys.readouterr().out
    assert api.open_titles() == ["ops-checks paged: reconcile-iac-inputs-staging"]


def test_dedup_run_mode_stays_open_only_for_ops_checks_tag_dispatch() -> None:
    """_dedup_run_mode remains OPEN_ONLY for ops-checks workflow_dispatch on tags."""
    assert (
        pd._dedup_run_mode(
            {
                **SCHEDULED,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF": "refs/tags/v4.10.17",
            }
        )
        == OPEN_ONLY
    )


def test_e2e_regressions_smoke_steps_page_report_and_resolve(step_env, capsys) -> None:
    api, ch, _ = step_env
    alert, resolve = "Alert on confirmed failure", "Resolve the paged failures"

    assert _execute("e2e-regressions-smoke", alert) == 0
    assert ch.pages == []  # GitHub-issue-only: no Feishu secrets
    assert api.open_titles() == ["ops-checks paged: e2e-regressions-smoke"]

    age_state(api, "e2e-regressions-smoke", 1)
    assert _execute("e2e-regressions-smoke", alert) == 0
    assert "仍未恢复 · 第 2 天 · e2e-regressions-smoke" in capsys.readouterr().out

    assert _execute("e2e-regressions-smoke", resolve) == 0
    assert api.open_titles() == []


def test_hook_findings_supports_prefixed_and_legacy_public_ingress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefixed `<svc>:public_ingress` and legacy unprefixed `public_ingress` share one page key."""
    from common.core._sdk_wire import CheckVerdict, StageRecord
    from common.observability import page_dedup

    monkeypatch.setattr(
        page_dedup,
        "_legacy_public_ingress_service",
        lambda *_a, **_k: "todo_v4_16/app",
    )

    legacy_red = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.0",
        ref="refs/tags/v4.10.0",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/1",
        started_at="2026-12-10T00:00:00Z",
        finished_at="2026-12-10T00:01:00Z",
        checks=(CheckVerdict("public_ingress", False, "502 Bad Gateway"),),
    )
    red, green = page_dedup.hook_findings_from_stage_records([legacy_red])
    expected_key = (
        f"{page_dedup.APP_HOOK_KEY_PREFIX}todo_v4_16/app:public_ingress:staging"
    )
    assert red == [
        (expected_key, "- todo_v4_16/app [public_ingress @ v4.10.0]: 502 Bad Gateway")
    ]
    assert green == []

    prefixed_green = StageRecord(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v4.10.1",
        ref="refs/tags/v4.10.1",
        event="tag",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/2",
        started_at="2026-12-10T00:02:00Z",
        finished_at="2026-12-10T00:03:00Z",
        checks=(CheckVerdict("todo_v4_16/app:public_ingress", True, "200 OK"),),
    )
    red_after, green_after = page_dedup.hook_findings_from_stage_records(
        [prefixed_green]
    )
    assert red_after == []
    assert green_after == [expected_key]


def test_legacy_public_ingress_service_resolves_newest_canary_without_deploy_import(
    tmp_path: Path,
) -> None:
    """Resolve newest Canary service from harness/apps.yaml + repos.yaml."""
    from common.core.constants import NO_CANARY_SERVICE
    from common.observability import page_dedup

    assert page_dedup._legacy_public_ingress_service(tmp_path) == NO_CANARY_SERVICE

    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_16\n    release_line: v4.16\n"
        "  - id: todo_v4_17\n    release_line: v4.17\n",
        encoding="utf-8",
    )
    (tmp_path / "harness" / "repos.yaml").write_text(
        "repositories:\n"
        "  - id: infra2-sdk\n"
        "    app_releases:\n"
        "      todo_v4_16/app:\n"
        "        release_tag: v4.16.4\n"
        "      todo_v4_17/app:\n"
        "        release_tag: v4.17.1\n",
        encoding="utf-8",
    )
    assert page_dedup._legacy_public_ingress_service(tmp_path) == "todo_v4_17/app"


def test_junit_findings_from_xml_splits_failures_and_falls_back(
    tmp_path: Path, step_env
) -> None:
    """#2458: failed smoke tests produce distinct finding keys while missing XML falls back."""
    from common.observability import page_dedup

    xml_path = tmp_path / "smoke.xml"
    xml_path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<testsuites><testsuite tests='3' failures='2'>\n"
        '  <testcase classname="tests.apps.test_portal_sso" name="test_portal_login">'
        '<failure message="502 Bad Gateway">trace</failure></testcase>\n'
        '  <testcase classname="tests.apps.test_health" name="test_ok"/>\n'
        '  <testcase classname="tests.apps.test_dns" name="test_tls">'
        '<error message="cert mismatch">trace</error></testcase>\n'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    findings = page_dedup.junit_findings_from_xml(xml_path, prefix="prod.e2e-smoke")
    assert [f.key for f in findings] == [
        "prod.e2e-smoke:tests.apps.test_portal_sso.test_portal_login",
        "prod.e2e-smoke:tests.apps.test_dns.test_tls",
    ]
    assert findings[0].line == "502 Bad Gateway"
    assert page_dedup.junit_findings_from_xml(tmp_path / "missing.xml") == []

    api, _, _ = step_env
    rc = page_dedup.main(
        [
            "alert",
            "--no-feishu",
            "--job",
            "e2e-regressions-smoke",
            "--label",
            "生产 e2e 冒烟",
            "--junit-xml",
            str(xml_path),
            "--finding-prefix",
            "prod.e2e-smoke",
            "--finding",
            "prod.e2e-smoke=fallback",
        ]
    )
    assert rc == 0
    issue = next(iter(api.issues.values()))
    marker = page_dedup.parse_marker(issue["body"], "e2e-regressions-smoke")
    assert marker is not None
    assert marker.keys == (
        "prod.e2e-smoke:tests.apps.test_dns.test_tls",
        "prod.e2e-smoke:tests.apps.test_portal_sso.test_portal_login",
    )


def test_corrupt_state_is_never_auto_resolved_even_with_empty_unevaluated() -> None:
    """#2499 Slice 3: CORRUPT state stays open on clean run when unevaluated is empty."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    api.issues[101]["body"] = "corrupted body without marker"

    out = run_day(api, ch, 2, keys=[], clean=True, unevaluated=())
    assert out.action == NONE
    assert api.issues[101]["state"] == "open"
    assert len(ch.pages) == 1

    # When a confirmed finding appears, it pages loud and repairs the marker.
    out2 = run_day(api, ch, 3, keys=["B"])
    assert out2.action == PAGE
    assert pd.parse_marker(api.issues[101]["body"], JOB) is not None


def test_multiple_open_state_issues_merge_findings_and_close_duplicates() -> None:
    """#2499 Slice 3: divergent open state issues merge keys and close trailing duplicates."""
    api, ch = FakeIssues(), Channels()
    run_day(api, ch, 1, keys=["A"])
    # Inject a second open state issue (#150) holding an independent finding B.
    state_b = State(pd.fingerprint(JOB, ["B"]), ("B",), int(day(1)), int(day(1)), 1)
    api.issues[150] = {
        "title": pd.state_title(JOB),
        "body": pd.state_body(
            JOB, LABEL, state_b, pd.make_identity(JOB, [Finding("B")]), ""
        ),
        "labels": ["incident"],
        "state": "open",
        "author": BOT,
        "comments": [],
    }

    # Day 2: both A and B are still present -> merged state reports rather than dropping B.
    out_report = run_day(api, ch, 2, keys=["A", "B"])
    assert out_report.action == REPORT

    # Day 3: set changes to C -> #101 is updated with C (removing A and B) and #150 is cleared & closed.
    out_page = run_day(api, ch, 3, keys=["C"])
    assert out_page.action == PAGE and out_page.exit_code == 0
    assert api.open_titles() == [pd.state_title(JOB)]
    assert api.issues[101]["state"] == "open"
    assert api.issues[150]["state"] == "closed"
    assert pd.is_cleared(api.issues[150]["body"], JOB)
    assert "consolidated duplicates: #150" in api.issues[101]["comments"][-1]
    assert "removed: `A`" in api.issues[101]["comments"][-1]
    assert "removed: `B`" in api.issues[101]["comments"][-1]

    # Also verify _narrow consolidates trailing duplicates cleanly.
    api2, ch2 = FakeIssues(), Channels()
    st1 = State(
        pd.fingerprint(JOB, ["app_hook:svc:staging", "other"]),
        ("app_hook:svc:staging", "other"),
        int(day(1)),
        int(day(1)),
        2,
    )
    st2 = State(
        pd.fingerprint(JOB, ["app_hook:svc:prod"]),
        ("app_hook:svc:prod",),
        int(day(1)),
        int(day(1)),
        1,
    )
    api2.issues[201] = {
        "title": pd.state_title(JOB),
        "body": pd.state_body(
            JOB,
            LABEL,
            st1,
            pd.make_identity(JOB, ["app_hook:svc:staging", "other"]),
            "",
        ),
        "labels": ["incident"],
        "state": "open",
        "author": BOT,
        "comments": [],
    }
    api2.issues[202] = {
        "title": pd.state_title(JOB),
        "body": pd.state_body(
            JOB, LABEL, st2, pd.make_identity(JOB, ["app_hook:svc:prod"]), ""
        ),
        "labels": ["incident"],
        "state": "open",
        "author": BOT,
        "comments": [],
    }
    narrow_out = dedup_page(
        SCHEDULED,
        job=JOB,
        label=LABEL,
        findings=(),
        page_message="",
        deliver_page=ch2.page,
        deliver_report=ch2.report,
        observed_clean=True,
        sticky_prefix="app_hook:",
        green=(),
        now=day(2),
        api=api2,
    )
    assert narrow_out.action == NONE and narrow_out.exit_code == 0
    assert api2.issues[201]["state"] == "open"
    assert api2.issues[202]["state"] == "closed"
    assert pd.is_cleared(api2.issues[202]["body"], JOB)
    assert pd.parse_marker(api2.issues[201]["body"], JOB).keys == (
        "app_hook:svc:prod",
        "app_hook:svc:staging",
    )


def test_facet_alert_step_with_empty_pairs_does_not_resolve_open_page(
    step_env, tmp_path
) -> None:
    """#2499 Slice 3: facet-reconcile Alert step uses observed_clean=bool(pairs)."""
    import common.deploy.facet_reconcile as fr
    import tools.facet_reconcile as entry

    api, ch, monkeypatch = step_env
    alert, _resolve = DEDUPED_JOBS["facet-reconcile"]
    observation = tmp_path / "observation.json"
    monkeypatch.setenv(fr.OBSERVATION_ENV, str(observation))

    red_sections = [
        fr.Section(
            "dns",
            confirmed=["a.example.test missing"],
            confirmed_keys=["dns:a.example.test"],
        )
    ]
    monkeypatch.setattr(entry, "run_all", lambda: red_sections)
    fr.write_observation(red_sections)
    assert _execute("facet-reconcile", alert) == 0
    assert len(api.open_titles()) == 1

    # Failed run with NO confirmed findings and empty unevaluated must NOT resolve!
    empty_sections = [fr.Section("dns")]
    monkeypatch.setattr(entry, "run_all", lambda: empty_sections)
    fr.write_observation(empty_sections)
    pages_before = len(ch.pages)
    assert _execute("facet-reconcile", alert) == 0
    assert len(api.open_titles()) == 1
    assert len(ch.pages) == pages_before
