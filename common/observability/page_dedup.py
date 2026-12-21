"""Deduplicate daily alerts on the GitHub plane using issue state markers."""
# alert-delivery-exempt: shared cross-run page-dedup state engine and CLI (#962, #2193); review=2027-06-01

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from common.alerting import (
    DISPLAY_TIMEZONE,
    REPORT_TITLE_PREFIX,
    deliver_infra2_report,
    format_time,
    since_text,
)
from common.alerting import delivery as _alert_delivery
from common.core._sdk_wire import (
    APP_HOOK_KEY_PREFIX,
    StageRecord,
    canonical_json_bytes,
)
from common.core.constants import (
    NO_CANARY_SERVICE,
    REPO_ROOT,
    parse_repos_yaml_release_tags,
)
from common.observability import ops_report_readers as _ops_reports
from common.observability.estate_scheduler_liveness import BOUND_CAP_ENV
from common.observability.issue_trail import GitHubIssues, issue_trail_mode, scrub

ISSUE_LABELS = ("incident",)
DRY_RUN_ENV = "WATCHDOG_DRY_RUN"
FULL = "full"
OPEN_ONLY = "open-only"
OFF = "off"


def _dedup_run_mode(env: Mapping[str, str]) -> str:
    """Resolve page-dedup run mode (full/open-only/off) for workflow triggers."""
    if issue_trail_mode(env) == OFF:
        return OFF
    event = env.get("GITHUB_EVENT_NAME", "")
    if event not in ("schedule", "workflow_dispatch"):
        return OFF
    if (env.get(BOUND_CAP_ENV) or "").strip():
        return OPEN_ONLY
    return (
        FULL
        if event == "schedule" or env.get("GITHUB_REF") == "refs/heads/main"
        else OPEN_ONLY
    )


STATE_TITLE_PREFIX = "ops-checks paged: "
MARKER = "infra2-page-dedup"
STATE_VERSION = 1
#: Keys kept in the issue marker (the fingerprint covers all of them).
MAX_STORED_KEYS = 100
#: Keys listed in a report or RESOLVED message; the rest are counted.
MAX_LISTED_KEYS = 10
#: A key is shown (issue body, report, RESOLVED) at most this long; its fingerprint
#: always covers the whole key.
MAX_SHOWN_KEY_CHARS = 200
#: Detail lines shown in a report, each at most this long.
MAX_DETAIL_LINES = 15
MAX_DETAIL_CHARS = 300
#: Issues authored by these (plus the repository owner) count as page state.
TRUSTED_AUTHORS = ("github-actions[bot]",)

PAGE, REPORT, RESOLVED, NONE = "page", "report", "resolved", "none"
#: Some recorded keys are green now, others stay red: record the red ones, send nothing.
NARROW = "narrow"
#: `unevaluated` for a run that observed nothing: every recorded finding is unproven.
ALL_UNEVALUATED = ("",)
FOUND, ABSENT, CORRUPT, UNREADABLE = "found", "none", "corrupt", "unreadable"

_BLANK = re.compile(r"\s+")
_MARKER = re.compile(r"<!-- " + re.escape(MARKER) + r" (\{.*?\}) -->", re.DOTALL)
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


# --- identity ----------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """One confirmed finding: ``key`` is its identity, ``line`` only its display."""

    key: str
    line: str = ""


@dataclass(frozen=True)
class Identity:
    job: str
    #: Sorted, unique, whitespace-normalised keys: what the fingerprint covers.
    keys: tuple[str, ...]
    #: The same keys scrubbed for a public issue, in the same order.
    shown: tuple[str, ...]
    fingerprint: str


def _as_finding(item: Finding | tuple[str, str] | str) -> Finding:
    if isinstance(item, Finding):
        return item
    if isinstance(item, str):
        return Finding(item)
    key, line = item
    return Finding(key, line)


def _clean(text: str) -> str:
    return _BLANK.sub(" ", str(text)).strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fingerprint(job: str, keys: Iterable[str]) -> str:
    return hashlib.sha256("\n".join([job, *keys]).encode("utf-8")).hexdigest()


def make_identity(
    job: str,
    findings: Iterable[Finding | tuple[str, str] | str],
    env: Mapping[str, str] | None = None,
) -> Identity:
    """Build identity tuple and fingerprint for job findings."""
    keys = sorted(
        {
            _clean(item.key) or _clean(item.line) or "unkeyed finding"
            for item in map(_as_finding, findings)
        }
    )
    shown = tuple(
        _clip(scrub(key, env or {}).replace("`", "'"), MAX_SHOWN_KEY_CHARS)
        for key in keys
    )
    return Identity(job, tuple(keys), shown, fingerprint(job, keys))


def day_number(since: float, now: float) -> int:
    """Return calendar day number in display timezone since first page."""
    first = datetime.fromtimestamp(since, tz=DISPLAY_TIMEZONE).date()
    today = datetime.fromtimestamp(now, tz=DISPLAY_TIMEZONE).date()
    return max(1, (today - first).days + 1)


# --- recorded state --------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    fingerprint: str
    keys: tuple[str, ...]
    #: When this exact identity was first paged (epoch seconds).
    since: int
    #: When the job first went red; survives identity changes (RESOLVED duration).
    incident_since: int
    #: How many keys the identity had; more than ``keys`` holds when it was cut.
    total: int = 0
    #: The run that paged this identity; empty in a marker from before #2367.
    run: str = ""


def state_title(job: str) -> str:
    return f"{STATE_TITLE_PREFIX}{job}"


def encode_marker(job: str, state: State, count: int) -> str:
    payload = {
        "v": STATE_VERSION,
        "job": job,
        "fingerprint": state.fingerprint,
        "keys": list(state.keys),
        "count": count,
        "since": state.since,
        "incident_since": state.incident_since,
        **({"run": state.run} if state.run else {}),
    }
    text = canonical_json_bytes(payload).decode("utf-8")
    # `-->` or a tag inside a key must not end the HTML comment.
    text = text.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- {MARKER} {text} -->"


def parse_marker(body: str, job: str) -> State | None:
    """The state a body records, or None when the marker is absent, torn, from another
    job or does not have the recorded shape."""
    matches = _MARKER.findall(body or "")
    if not matches:
        return None
    try:
        payload = json.loads(matches[-1])
        keys = payload["keys"]
        if (
            payload["v"] != STATE_VERSION
            or payload["job"] != job
            or not _FINGERPRINT.match(payload["fingerprint"])
            or not isinstance(keys, list)
            or not all(isinstance(key, str) for key in keys)
            or type(payload["since"]) is not int
            or type(payload["incident_since"]) is not int
        ):
            return None
        total = payload.get("count")
        run = payload.get("run")
        return State(
            payload["fingerprint"],
            tuple(keys),
            payload["since"],
            payload["incident_since"],
            total if type(total) is int else len(keys),
            run if isinstance(run, str) else "",
        )
    except (ValueError, KeyError, TypeError):
        return None


def encode_cleared_marker(job: str) -> str:
    """The marker of a state issue whose findings were resolved: lookups ignore it."""
    payload = {"v": STATE_VERSION, "job": job, "cleared": True}
    return f"<!-- {MARKER} {canonical_json_bytes(payload).decode('utf-8')} -->"


def is_cleared(body: str, job: str) -> bool:
    """Was this state resolved? An issue that stayed open after RESOLVED went out
    (the close call failed) says so in its marker, and is not state any more."""
    matches = _MARKER.findall(body or "")
    if not matches:
        return False
    try:
        payload = json.loads(matches[-1])
        return payload["cleared"] is True and payload["job"] == job
    except (ValueError, KeyError, TypeError):
        return False


@dataclass(frozen=True)
class Lookup:
    kind: str
    #: Every trusted open state issue of the job, oldest first.
    numbers: tuple[int, ...] = ()
    state: State | None = None
    detail: str = ""


class StateApi(Protocol):
    def open_issues(self, *, with_body: bool = False) -> list[dict]: ...

    def create(self, title: str, body: str, labels: Iterable[str]) -> int: ...

    def comment(self, number: int, body: str) -> None: ...

    def update_body(self, number: int, body: str) -> None: ...

    def close(self, number: int) -> None: ...


def trusted_authors(env: Mapping[str, str]) -> frozenset[str]:
    owner = (env.get("GITHUB_REPOSITORY") or "").partition("/")[0].strip()
    return frozenset(
        name.lower() for name in (*TRUSTED_AUTHORS, owner) if name and name.strip()
    )


def find_state(api: StateApi, job: str, trusted: frozenset[str]) -> Lookup:
    """Read the job state issue from GitHub."""
    try:
        issues = api.open_issues(with_body=True)
    except Exception as exc:  # noqa: BLE001 - an unreadable state must page, not crash.
        return Lookup(UNREADABLE, detail=f"{type(exc).__name__}: {exc}")
    title = state_title(job)
    named = sorted(
        (issue for issue in issues if issue.get("title") == title),
        key=lambda issue: issue["number"],
    )
    mine = [issue for issue in named if str(issue.get("author", "")).lower() in trusted]
    for issue in named:
        if issue not in mine:
            print(
                f"::warning::page dedup: ignoring #{issue['number']} ({title!r}): "
                f"authored by {issue.get('author') or 'an unknown author'}, not the "
                "Actions bot or the repository owner"
            )
    # A resolved state that could not be closed is no longer state: a relapse of the
    # same identity is a new incident and must page, not read as "still unresolved".
    mine = [
        issue for issue in mine if not is_cleared(str(issue.get("body") or ""), job)
    ]
    if not mine:
        return Lookup(ABSENT)
    numbers = tuple(issue["number"] for issue in mine)
    states: list[State] = []
    for issue, number in zip(mine, numbers, strict=True):
        parsed = parse_marker(str(issue.get("body") or ""), job)
        if parsed is None:
            return Lookup(CORRUPT, numbers, detail=f"#{number} has no readable marker")
        states.append(parsed)
    if len(states) == 1:
        return Lookup(FOUND, numbers, states[0])
    merged_keys = tuple(sorted({key for st in states for key in st.keys}))
    same_keys = all(st.keys == states[0].keys for st in states)
    merged_fp = states[0].fingerprint if same_keys else fingerprint(job, merged_keys)
    merged_total = (
        max(st.total for st in states)
        if same_keys
        else max(
            len(merged_keys),
            sum(st.total for st in states)
            if any(st.total > len(st.keys) for st in states)
            else len(merged_keys),
        )
    )
    merged_state = State(
        merged_fp,
        merged_keys[:MAX_STORED_KEYS],
        min(st.since for st in states),
        min(st.incident_since for st in states),
        merged_total,
        next((st.run for st in reversed(states) if st.run), ""),
    )
    return Lookup(FOUND, numbers, merged_state)


# --- the decision ------------------------------------------------------------------------

_STATE_NOTE = "注:跨运行去重状态读取失败,本次按新故障呼出(宁可多呼,不静默)。"


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    day: int = 0
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    #: For NARROW: the keys that stay recorded.
    remaining: tuple[str, ...] = ()
    #: Record the identity once the page was delivered.
    write: bool = False
    #: A line appended to the page: the dedup state itself was unusable.
    note: str = ""


def _unproven(lookup: Lookup, unevaluated: Sequence[str]) -> str:
    """Which recorded finding belongs to a check this run did not evaluate, or ''.

    ``unevaluated`` are key prefixes: a skipped section, a quota that could not be
    read, a check that answered "could not tell". Its recorded findings have not
    recovered, they are unknown; ``""`` (all) when nothing was observed.
    """
    if not unevaluated:
        return ""
    state = lookup.state
    if state is None:
        return "the recorded findings are unknown (unreadable state)"
    if state.total > len(state.keys):
        return "the recorded findings were cut short"
    hit = next(
        (key for key in state.keys if any(key.startswith(p) for p in unevaluated)),
        None,
    )
    return "" if hit is None else f"`{hit}` was not evaluated in this run"


def _sticky_keys(lookup: Lookup, prefix: str, green: Sequence[str]) -> list[str]:
    """The recorded keys under ``prefix`` that no run evaluated green."""
    if not prefix or lookup.state is None:
        return []
    return [
        key for key in lookup.state.keys if key.startswith(prefix) and key not in green
    ]


def decide(
    identity: Identity,
    lookup: Lookup,
    *,
    mode: str,
    now: float,
    observed_clean: bool = False,
    unevaluated: Sequence[str] = (),
    sticky_prefix: str = "",
    green: Sequence[str] = (),
) -> Decision:
    """Evaluate findings against recorded state and return action decision.

    A recorded key that starts with ``sticky_prefix`` is resolved only when it is in
    ``green`` (a run evaluated it and it passed): no other run resolves it."""
    if mode == OFF:
        if identity.keys:
            return Decision(PAGE, "dedup is off for this run: paging as before")
        return Decision(NONE, "dedup is off for this run and nothing is red")
    #: A drill or a branch dispatch may page and report, but what it records is what
    #: the next scheduled run would trust: it records nothing.
    write = mode != OPEN_ONLY
    if not identity.keys:
        if not observed_clean:
            return Decision(
                NONE,
                "no confirmed finding, but the run did not prove there are none: "
                "recorded state kept",
            )
        if lookup.kind == FOUND:
            if mode == OPEN_ONLY:
                return Decision(
                    NONE, "open-only run (drill or branch dispatch) never resolves"
                )
            if sticky_prefix and lookup.state is None:
                return Decision(
                    NONE, "recorded state is unreadable: sticky findings kept"
                )
            held = _sticky_keys(lookup, sticky_prefix, green)
            if held:
                reason = f"`{held[0]}` is still red: no run evaluated it green"
                assert lookup.state is not None
                removed = tuple(k for k in lookup.state.keys if k not in held)
                if removed:
                    return Decision(
                        NARROW, reason, removed=removed, remaining=tuple(held)
                    )
                return Decision(NONE, reason)
            unproven = _unproven(lookup, unevaluated)
            if unproven:
                return Decision(
                    NONE, f"cannot prove the paged findings are gone: {unproven}"
                )
            removed = lookup.state.keys if lookup.state else ()
            return Decision(RESOLVED, "every paged finding is gone", removed=removed)
        if lookup.kind == CORRUPT:
            return Decision(
                NONE,
                f"recorded state is unreadable ({lookup.detail}): keeping open",
            )
        return Decision(NONE, "nothing is red and no page is outstanding")
    if lookup.kind == UNREADABLE:
        return Decision(
            PAGE,
            f"state could not be read ({lookup.detail}): paging, nothing recorded",
            note=_STATE_NOTE,
        )
    if lookup.kind == ABSENT:
        return Decision(PAGE, "first appearance", write=write)
    if lookup.kind == CORRUPT:
        return Decision(
            PAGE,
            f"recorded state is unreadable ({lookup.detail}): paging",
            write=write,
            note=_STATE_NOTE,
        )
    state = lookup.state
    assert state is not None  # FOUND always carries its state
    if state.fingerprint == identity.fingerprint:
        return Decision(
            REPORT,
            "same identity as the last page",
            day=day_number(state.since, now),
        )
    recorded, current = set(state.keys), set(identity.shown)
    added = tuple(key for key in identity.shown if key not in recorded)
    removed = tuple(key for key in state.keys if key not in current)
    return Decision(
        PAGE,
        f"identity changed (+{len(added)} -{len(removed)})",
        added=added,
        removed=removed,
        write=write,
    )


# --- messages ----------------------------------------------------------------------------


def run_url_from_env(env: Mapping[str, str]) -> str:
    parts = [
        env.get(key, "")
        for key in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    ]
    return f"{parts[0]}/{parts[1]}/actions/runs/{parts[2]}" if all(parts) else ""


def _key_lines(keys: Sequence[str]) -> list[str]:
    lines = [f"• {key}" for key in keys[:MAX_LISTED_KEYS]]
    if len(keys) > MAX_LISTED_KEYS:
        lines.append(f"…及另外 {len(keys) - MAX_LISTED_KEYS} 项")
    return lines


def detail_lines(detail: str, findings: Sequence[Finding]) -> list[str]:
    """The current detail of the findings, one clipped line each: the explicit
    ``detail`` text, else the findings' own display lines. Unique, in order."""
    raw = detail.splitlines() if detail.strip() else [f.line for f in findings]
    seen: dict[str, None] = {}
    for line in raw:
        text = _clip(_clean(line), MAX_DETAIL_CHARS)
        if text:
            seen.setdefault(text)
    lines = list(seen)
    if len(lines) > MAX_DETAIL_LINES:
        hidden = len(lines) - MAX_DETAIL_LINES
        lines = [*lines[:MAX_DETAIL_LINES], f"…及另外 {hidden} 行"]
    return lines


def report_text(
    job: str,
    identity: Identity,
    state: State,
    day: int,
    run_url: str,
    detail: Sequence[str] = (),
) -> str:
    """The compact "still unresolved" report for the reports chat.

    The identity excludes readings, so a finding that got worse (older, bigger,
    more of them) does not page. The current ``detail`` lines are here so that it is
    still visible to whoever reads the daily report."""
    lines = [
        f"{REPORT_TITLE_PREFIX}仍未恢复 · 第 {day} 天 · {job}",
        f"{len(identity.keys)} 项结论与上次呼出相同,不再呼人;首次呼出 "
        f"{format_time(state.since)}。",
        *_key_lines(identity.shown),
    ]
    if detail:
        lines += ["今日详情(读数可能已变化):", *detail]
    if run_url:
        lines.append(f"运行:{run_url}")
    return "\n".join(lines)


def resolved_text(
    job: str, label: str, state: State | None, *, now: float, run_url: str
) -> str:
    """The RESOLVED page: what recovered and how long it was broken (§3.1)."""
    keys = state.keys if state else ()
    lines = [f"✅ [已恢复] {label} · 全部已恢复"]
    if keys:
        lines.append(f"已恢复 {len(keys)} 项:")
        lines += _key_lines(keys)
    else:
        lines.append(f"{job}:此前呼出的结论已消失。")
    if state:
        lines.append(f"开始于:{since_text(state.incident_since, now=now, end=now)}")
    if run_url:
        lines.append(f"运行:{run_url}")
    return "\n".join(lines)


def _page_with_note(message: str, decision: Decision) -> str:
    return f"{message}\n{decision.note}" if decision.note else message


# --- recording ------------------------------------------------------------------------------


def state_body(
    job: str, label: str, state: State, identity: Identity, run_url: str
) -> str:
    lines = [
        f"**`{job}` has an outstanding page** ({label}): "
        f"{len(identity.keys)} confirmed finding(s), first paged "
        f"{datetime.fromtimestamp(state.since, tz=DISPLAY_TIMEZONE):%Y-%m-%d %H:%M} (UTC+8).",
        "",
        "Findings (names only, never readings):",
        *(f"- `{key}`" for key in identity.shown[:MAX_STORED_KEYS]),
    ]
    if len(identity.shown) > MAX_STORED_KEYS:
        lines.append(f"- ...and {len(identity.shown) - MAX_STORED_KEYS} more")
    lines += [
        "",
        f"- Paged by: {run_url or '(no run URL)'}",
        "",
        "Page-dedup state (`common/observability/page_dedup.py`, #962): the job pages the "
        "pager chat only when this set changes (a finding appears or disappears, or "
        "everything resolves) and reports `仍未恢复` to the reports chat while it stays "
        "the same. One open issue per job; the next clean scheduled run closes it. "
        "Do not edit the marker below.",
        "",
        encode_marker(job, state, len(identity.keys)),
    ]
    return "\n".join(lines)


def _consolidate_duplicates(
    api: StateApi,
    job: str,
    primary_number: int,
    duplicate_numbers: Sequence[int],
    *,
    run_url: str,
) -> None:
    """Clear and close trailing duplicate state issues after updating ``primary_number``."""
    if not duplicate_numbers:
        return
    note = (
        f"Consolidated into #{primary_number} by page_dedup "
        f"({run_url or 'no run URL'})."
    )
    cleared = "\n".join([note, "", encode_cleared_marker(job)])
    failures: list[str] = []
    for dup in duplicate_numbers:
        api.update_body(dup, cleared)
        for step, call in (
            ("comment", lambda n=dup: api.comment(n, note)),
            ("close", lambda n=dup: api.close(n)),
        ):
            try:
                call()
            except Exception as exc:  # noqa: BLE001 - cleared already; keep going.
                failures.append(f"#{dup} {step}: {type(exc).__name__}: {exc}")
        print(
            f"page dedup: consolidated #{dup} into #{primary_number} ({state_title(job)})"
        )
    if failures:
        raise RuntimeError("; ".join(failures))


def _record(
    api: StateApi,
    job: str,
    label: str,
    identity: Identity,
    lookup: Lookup,
    decision: Decision,
    *,
    now: float,
    run_url: str,
) -> None:
    """Record the identity that was just paged. Raises on a failed write."""
    incident = now
    if lookup.kind == FOUND and lookup.state is not None:
        incident = lookup.state.incident_since
    state = State(
        identity.fingerprint,
        identity.shown[:MAX_STORED_KEYS],
        int(now),
        int(incident),
        len(identity.keys),
        run_url,
    )
    body = state_body(job, label, state, identity, run_url)
    if lookup.numbers:
        number = lookup.numbers[0]
        duplicates = lookup.numbers[1:]
        api.update_body(number, body)
        comment_body = _change_comment(decision, identity, run_url)
        if duplicates:
            dup_list = ", ".join(f"#{dup}" for dup in duplicates)
            comment_body += f"\n- consolidated duplicates: {dup_list}"
        api.comment(number, comment_body)
        _consolidate_duplicates(api, job, number, duplicates, run_url=run_url)
        print(f"page dedup: updated #{number} ({state_title(job)})")
    else:
        number = api.create(state_title(job), body, ISSUE_LABELS)
        print(f"page dedup: opened #{number} ({state_title(job)})")


def _narrow(
    api: StateApi,
    job: str,
    label: str,
    lookup: Lookup,
    decision: Decision,
    *,
    run_url: str,
) -> None:
    """Record only the keys that stay red; ``since`` and ``incident_since`` are kept."""
    old = lookup.state
    assert old is not None and lookup.numbers
    identity = make_identity(job, decision.remaining)
    state = State(
        identity.fingerprint,
        identity.shown[:MAX_STORED_KEYS],
        old.since,
        old.incident_since,
        len(identity.keys),
        old.run,
    )
    number = lookup.numbers[0]
    duplicates = lookup.numbers[1:]
    api.update_body(number, state_body(job, label, state, identity, run_url))
    dup_note = (
        f" Consolidated duplicates: {', '.join(f'#{d}' for d in duplicates)}."
        if duplicates
        else ""
    )
    api.comment(
        number,
        f"Recovered, no longer recorded: {', '.join(f'`{k}`' for k in decision.removed)}. "
        f"Still red: {len(identity.keys)}.{dup_note} Run: {run_url or '(no run URL)'}",
    )
    _consolidate_duplicates(api, job, number, duplicates, run_url=run_url)
    print(f"page dedup: narrowed #{number} ({state_title(job)})")


def _change_comment(decision: Decision, identity: Identity, run_url: str) -> str:
    lines = [
        f"Paged again: {decision.reason}; now {len(identity.keys)} finding(s) "
        f"({run_url or 'no run URL'}).",
    ]
    lines += [f"- added: `{key}`" for key in decision.added[:MAX_LISTED_KEYS]]
    lines += [f"- removed: `{key}`" for key in decision.removed[:MAX_LISTED_KEYS]]
    return "\n".join(lines)


def _cleared_record(state: State | None) -> list[str]:
    """What a cleared state issue keeps of its last page (#2367): the finding names
    (never readings), when that set was first paged and the run that paged it. The
    closed issue is the only record of the page once the run log is gone.

    It is text only and never stops the clear: a time that cannot be shown is left
    out, and the list has the bound of the open body (``MAX_STORED_KEYS``)."""
    if state is None:
        return []
    try:
        paged = datetime.fromtimestamp(state.since, tz=DISPLAY_TIMEZONE)
        when = f"this set was first paged {paged:%Y-%m-%d %H:%M} (UTC+8)"
    except (OverflowError, OSError, ValueError):
        when = "the time of the page is not readable"
    shown = state.keys[:MAX_STORED_KEYS]
    more = max(state.total, len(state.keys)) - len(shown)
    lines = [
        "",
        f"Findings of the last page (names only, never readings); {when}:",
        *(f"- `{key}`" for key in shown),
    ]
    if more > 0:
        lines.append(f"- ...and {more} more")
    return [*lines, "", f"- Paged by: {state.run or '(not recorded)'}"]


def _close(
    api: StateApi, job: str, lookup: Lookup, *, now: float, run_url: str
) -> None:
    """Clear and close every trusted state issue of the job (a duplicate left open
    would read as a live page tomorrow).

    The cleared marker is written first: it is what makes a state issue stop being
    state, so even when the comment or the close call then fails, a relapse of the same
    identity is a new incident that pages, not "still unresolved". If the marker
    itself cannot be written nothing is cleared and the next run resolves again.
    The cleared body keeps the findings of the last page as text (`_cleared_record`).
    """
    state = lookup.state
    duration = (
        f" after {since_text(state.incident_since, now=now, end=now)}" if state else ""
    )
    body = (
        f"**`{job}` is clear**{duration}: every paged finding is gone in "
        f"{run_url or 'the latest run'}. Closed by the page-dedup state "
        "(`common/observability/page_dedup.py`, #962). A later red run opens a new issue."
    )
    cleared = "\n".join([body, *_cleared_record(state), "", encode_cleared_marker(job)])
    failures: list[str] = []
    for number in lookup.numbers:
        api.update_body(number, cleared)
        for step, call in (
            ("comment", lambda n=number: api.comment(n, body)),
            ("close", lambda n=number: api.close(n)),
        ):
            try:
                call()
            except Exception as exc:  # noqa: BLE001 - cleared already; keep going.
                failures.append(f"#{number} {step}: {type(exc).__name__}: {exc}")
        print(f"page dedup: cleared #{number} ({state_title(job)})")
    if failures:
        raise RuntimeError("; ".join(failures))


# --- the entry points ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """What was done. ``action`` is what was delivered, not what was planned: a
    report that could not be delivered and fell back to a page says ``page``."""

    action: str
    reason: str
    #: 1 when the state could not be written after a good delivery: the
    #: page/report/resolution itself happened, but the next run will repeat it.
    exit_code: int = 0
    day: int = 0


def _api_from_env(env: Mapping[str, str]) -> StateApi | None:
    repository = (env.get("GITHUB_REPOSITORY") or "").strip()
    token = (env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or "").strip()
    if "/" not in repository or not token:
        return None
    return GitHubIssues(repository, token)


def _exec_state_sync(action_fn: Callable[[], None], job: str, err_fmt: str) -> int:
    try:
        action_fn()
        return 0
    except Exception as exc:  # noqa: BLE001 - the page went out; say loudly.
        err_msg = err_fmt.format(exc_type=type(exc).__name__, exc=exc)
        print(f"::error::page dedup [{job}]: {err_msg}")
        return 1


def dedup_page(
    env: Mapping[str, str],
    *,
    job: str,
    findings: Iterable[Finding | tuple[str, str] | str],
    page_message: str,
    deliver_page: Callable[[Mapping[str, str], str], None],
    deliver_report: Callable[[str, Mapping[str, str]], bool] | None = None,
    label: str = "",
    run_url: str | None = None,
    observed_clean: bool = False,
    unevaluated: Sequence[str] = (),
    sticky_prefix: str = "",
    green: Sequence[str] = (),
    detail: str = "",
    mode: str | None = None,
    now: float | None = None,
    api: StateApi | None = None,
) -> Outcome:
    """Deliver alert or report according to state machine decision."""
    findings = list(findings)
    now = time.time() if now is None else now
    run_url = run_url_from_env(env) if run_url is None else run_url
    label = label or job
    if env.get(DRY_RUN_ENV) == "1":
        print(f"page dedup [{job}]: dry run, nothing delivered, nothing written")
        if findings:
            print(page_message)
        return Outcome(NONE, "dry run")

    identity: Identity | None = None
    lookup = Lookup(ABSENT)
    try:
        run_mode = _dedup_run_mode(env) if mode is None else mode
        identity = make_identity(job, findings, env)
        if run_mode != OFF and (identity.keys or observed_clean):
            api = api or _api_from_env(env)
            lookup = (
                find_state(api, job, trusted_authors(env))
                if api is not None
                else Lookup(UNREADABLE, detail="no GITHUB_TOKEN or GITHUB_REPOSITORY")
            )
        carried = _sticky_keys(lookup, sticky_prefix, green)
        if carried and identity.keys:
            # a recorded sticky key that this run did not clear is still red: keep it
            identity = make_identity(
                job,
                [
                    *findings,
                    *(Finding(key, "(not evaluated in this run)") for key in carried),
                ],
                env,
            )
        decision = decide(
            identity,
            lookup,
            mode=run_mode,
            now=now,
            observed_clean=observed_clean,
            unevaluated=unevaluated,
            sticky_prefix=sticky_prefix,
            green=green,
        )
    except Exception as exc:  # noqa: BLE001 - a bug here must page, never silence.
        print(
            f"::error::page dedup [{job}]: planning failed: {type(exc).__name__}: {exc}"
        )
        identity = None
        decision = (
            Decision(
                PAGE, f"page dedup failed ({type(exc).__name__}): paging as before"
            )
            if findings
            else Decision(NONE, "page dedup failed and nothing is red")
        )
    print(f"page dedup [{job}]: {decision.action} ({decision.reason})")

    if decision.action == NONE:
        return Outcome(NONE, decision.reason)

    if decision.action == NARROW:
        assert api is not None and lookup.state is not None
        code = _exec_state_sync(
            lambda: _narrow(api, job, label, lookup, decision, run_url=run_url),
            job,
            "the recorded state could not be narrowed ({exc_type}: {exc}); the next run retries",
        )
        return Outcome(NONE, decision.reason, exit_code=code)

    if decision.action == REPORT:
        assert identity is not None and lookup.state is not None
        text = report_text(
            job,
            identity,
            lookup.state,
            decision.day,
            run_url,
            detail_lines(detail, [_as_finding(item) for item in findings]),
        )
        try:
            delivered = (deliver_report or deliver_infra2_report)(text, env)
            failure = "" if delivered else "the reports chat is not configured"
        except Exception as exc:  # noqa: BLE001 - an unreadable report must page.
            failure = f"{type(exc).__name__}: {exc}"
        if not failure:
            return Outcome(REPORT, decision.reason, day=decision.day)
        print(
            f"::warning::page dedup [{job}]: report not delivered ({failure}): paging"
        )
        deliver_page(
            env,
            f"{page_message}\n注:仍未恢复(第 {decision.day} 天),报告群不可用"
            f"({failure}),回落到告警群。",
        )
        return Outcome(PAGE, f"report undeliverable ({failure})", day=decision.day)

    if decision.action == PAGE:
        deliver_page(env, _page_with_note(page_message, decision))
        code = 0
        if decision.write and identity is not None and lookup.kind != UNREADABLE:
            assert api is not None
            code = _exec_state_sync(
                lambda: _record(
                    api,
                    job,
                    label,
                    identity,
                    lookup,
                    decision,
                    now=now,
                    run_url=run_url,
                ),
                job,
                "the page was delivered but its state was not recorded ({exc_type}: {exc}); the next run pages again",
            )
        return Outcome(PAGE, decision.reason, exit_code=code)

    # RESOLVED
    assert api is not None
    deliver_page(
        env,
        resolved_text(job, label, lookup.state, now=now, run_url=run_url),
    )
    code = _exec_state_sync(
        lambda: _close(api, job, lookup, now=now, run_url=run_url),
        job,
        "RESOLVED was delivered but clearing or closing the state issue failed ({exc_type}: {exc})",
    )
    return Outcome(RESOLVED, decision.reason, exit_code=code)


def resolve_page_state(
    env: Mapping[str, str],
    *,
    job: str,
    deliver_page: Callable[[Mapping[str, str], str], None],
    label: str = "",
    run_url: str | None = None,
    unevaluated: Sequence[str] = (),
    sticky_prefix: str = "",
    green: Sequence[str] = (),
    mode: str | None = None,
    now: float | None = None,
    api: StateApi | None = None,
) -> Outcome:
    """Resolve paged state for a proven clean run."""
    outcome = dedup_page(
        env,
        job=job,
        findings=(),
        page_message="",
        deliver_page=deliver_page,
        label=label,
        run_url=run_url,
        observed_clean=True,
        unevaluated=unevaluated,
        sticky_prefix=sticky_prefix,
        green=green,
        mode=mode,
        now=now,
        api=api,
    )
    _close_unconfirmed_record(env, job=job, run_url=run_url, mode=mode, api=api)
    return outcome


# --- a failed run that confirmed nothing (#2367) -------------------------------------------

UNCONFIRMED_TITLE_PREFIX = "ops-checks failed without a finding: "


def unconfirmed_title(job: str) -> str:
    return f"{UNCONFIRMED_TITLE_PREFIX}{job}"


def _unconfirmed_records(api: StateApi, job: str, env: Mapping[str, str]) -> list[int]:
    """The open record issues of the job that the Actions bot or the owner opened.
    The listing gives the author only together with the body."""
    title, trusted = unconfirmed_title(job), trusted_authors(env)
    return sorted(
        issue["number"]
        for issue in api.open_issues(with_body=True)
        if issue.get("title") == title
        and str(issue.get("author", "")).lower() in trusted
    )


def _close_unconfirmed_record(
    env: Mapping[str, str],
    *,
    job: str,
    run_url: str | None,
    mode: str | None,
    api: StateApi | None,
) -> None:
    """A clean run ends the unknown: close the job's record of failed runs. Never
    raises: a record that stays open is closed by the next clean run."""
    if env.get(DRY_RUN_ENV) == "1":
        return
    if (_dedup_run_mode(env) if mode is None else mode) != FULL:
        return
    run_url = run_url_from_env(env) if run_url is None else run_url
    try:
        api = api or _api_from_env(env)
        if api is None:
            return
        for number in _unconfirmed_records(api, job, env):
            api.comment(number, f"The job ran clean in {run_url}.")
            api.close(number)
            print(f"page dedup [{job}]: closed the record of failed runs #{number}")
    except Exception as exc:  # noqa: BLE001 - never fail a clean run for a record.
        print(
            f"::warning::page dedup [{job}]: the record of failed runs was not "
            f"closed ({type(exc).__name__}: {exc})"
        )


def record_unconfirmed_failure(
    env: Mapping[str, str],
    *,
    job: str,
    label: str = "",
    run_url: str | None = None,
    mode: str | None = None,
    now: float | None = None,
    api: StateApi | None = None,
) -> bool:
    """Record a run that failed and confirmed no finding (#2367).

    Such a run did not finish its check, so the state of what the check guards is
    unknown. It does not page yet: one open issue per job gets one line per run, and
    #2367 reads those lines before such a run pages. The next clean run closes the
    issue (``resolve_page_state``). Only a scheduled run or a run on main is recorded
    (the runs that write page state). It never raises and never touches the page
    state. Returns whether the run is on record."""
    what = (
        f"page dedup [{job}]: the job failed without a confirmed finding -- not paging"
    )
    if env.get(DRY_RUN_ENV) == "1":
        print(f"{what}; dry run, not recorded")
        return False
    run_mode = _dedup_run_mode(env) if mode is None else mode
    if run_mode != FULL:
        print(f"{what}; not recorded ({run_mode} run)")
        return False
    now = time.time() if now is None else now
    run_url = run_url_from_env(env) if run_url is None else run_url
    line = f"- {datetime.fromtimestamp(now, tz=DISPLAY_TIMEZONE):%Y-%m-%d %H:%M} (UTC+8): {run_url}"
    try:
        api = api or _api_from_env(env)
        if api is None:
            raise RuntimeError("no GITHUB_TOKEN or GITHUB_REPOSITORY")
        numbers = _unconfirmed_records(api, job, env)
        if numbers:
            api.comment(numbers[0], line)
        else:
            body = "\n".join(
                [
                    f"`{label or job}` (`{job}`) failed without a confirmed finding. "
                    "The check did not finish, so the state of what it guards is "
                    "unknown. This issue is a record, not a page (#2367).",
                    "",
                    "Each such run is one line, here and in the comments:",
                    line,
                ]
            )
            numbers = [api.create(unconfirmed_title(job), body, ISSUE_LABELS)]
    except Exception as exc:  # noqa: BLE001 - a record must never fail the alert step.
        print(f"::warning::{what}; not recorded ({type(exc).__name__}: {exc})")
        return False
    print(f"{what}; recorded on #{numbers[0]}")
    return True


_STAGE_PHASES = ("pre", "operation", "post")
_STAGE_HOOK_SLOTS = frozenset(
    {
        "smoke",
        "staging_gate",
        "prod_gate",
        "preview_gate",
        "scheduled_audit",
        "canary_verify",
        "public_ingress",
    }
)
_STAGE_ALERT_STATE_BY_JOB = {
    "pre": "refused",
    "operation": "deploy failed",
    "post": "hook failed",
}


def load_stage_records(
    directory: str | Path = "stage-records",
    *,
    env_prefix: str = "",
    subject: str = "",
) -> list[StageRecord]:
    """Load valid ``StageRecord`` JSON files from ``directory`` ordered by phase."""
    base = Path(directory)
    if not base.is_dir():
        return []
    loaded: list[StageRecord] = []
    for path in sorted(base.glob("*.json")):
        try:
            rec = StageRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if env_prefix and not (
            rec.env == env_prefix or rec.env.startswith(f"{env_prefix}.")
        ):
            continue
        if subject and rec.subject != subject:
            continue
        loaded.append(rec)
    loaded.sort(key=lambda r: _STAGE_PHASES.index(r.phase))
    return loaded


def _split_version_tag_prefix(detail: str) -> tuple[str, str]:
    text = detail.strip()
    if text.startswith("["):
        end = text.find("]")
        if end > 1:
            return text[1:end].strip(), text[end + 1 :].strip()
    return "", text


def _legacy_public_ingress_service(repo_root: Path = REPO_ROOT) -> str:
    """Resolve the newest Canary service for legacy unprefixed ``public_ingress`` checks."""
    import yaml

    def _ver_key(raw: str) -> tuple[int, int, int] | None:
        cleaned = raw.strip().removeprefix("v")
        parts = cleaned.split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return (int(parts[0]), int(parts[1]), int(parts[2]))
        return None

    candidates: list[tuple[tuple[int, int, int], str]] = []
    apps_file = repo_root / "harness" / "apps.yaml"
    repos_file = repo_root / "harness" / "repos.yaml"
    if apps_file.is_file() and repos_file.is_file():
        try:
            apps_doc = yaml.safe_load(apps_file.read_text(encoding="utf-8")) or {}
            repos_doc = yaml.safe_load(repos_file.read_text(encoding="utf-8")) or {}
            tags = parse_repos_yaml_release_tags(repos_doc)
            for row in apps_doc.get("apps") or ():
                if not isinstance(row, Mapping) or row.get("release_line") is None:
                    continue
                app_id = str(row.get("id") or "").strip()
                if not app_id:
                    continue
                svc = f"{app_id}/app"
                if (ver := _ver_key(tags.get(svc, ""))) is not None:
                    candidates.append((ver, svc))
        except (OSError, yaml.YAMLError):
            pass

    if not candidates:
        return NO_CANARY_SERVICE
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


#: The first part of the name of a deploy check of an ``operation`` record (``staging:<unit>``).
_DEPLOY_CHECK_HEADS = frozenset({"staging", "prod"})


def hook_findings_from_stage_records(
    records: Sequence[StageRecord],
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ``(red_hook_pairs, green_hook_keys)`` extracted from ``StageRecord`` checks (#2193)."""
    red_by_key: dict[str, str] = {}
    green_keys: set[str] = set()
    legacy_ingress_service: str | None = None
    for rec in records:
        norm_env = "production" if rec.env.startswith("prod.") else "staging"
        default_vref = (
            rec.subject.removeprefix("tag:")
            if rec.subject.startswith("tag:")
            else rec.subject
        )
        for chk in rec.checks:
            if chk.skipped:
                continue
            head, _, rest = chk.name.partition(":")
            if rec.phase == "operation" and head in _DEPLOY_CHECK_HEADS:
                # A deploy command of the operation: one key for each unit that it holds, so
                # a second red unit of the phase pages by itself and a later run resolves
                # only the units that it deployed green (#2519 R2).
                summary = (chk.detail.strip() or "deploy failed").splitlines()[0][:200]
                for unit in (u.strip() for u in rest.split(",") if u.strip()):
                    key = f"{APP_HOOK_KEY_PREFIX}{unit}:deploy:{norm_env}"
                    if chk.ok:
                        green_keys.add(key)
                    else:
                        red_by_key[key] = (
                            f"- {unit} [deploy @ {default_vref}]: {summary}"
                        )
                continue
            if chk.name == "public_ingress":
                if legacy_ingress_service is None:
                    legacy_ingress_service = _legacy_public_ingress_service()
                svc, slot = legacy_ingress_service, chk.name
                vref, clean_detail = default_vref, chk.detail.strip()
            elif ":" in chk.name:
                svc, raw_slot = chk.name.split(":", 1)
                slot = raw_slot.split("#", 1)[0]
                if slot not in _STAGE_HOOK_SLOTS or svc in (
                    "staging",
                    "prod",
                    "production",
                ):
                    continue
                parsed_vref, clean_detail = _split_version_tag_prefix(chk.detail)
                vref = parsed_vref or default_vref
            else:
                continue
            key = f"{APP_HOOK_KEY_PREFIX}{svc}:{slot}:{norm_env}"
            if chk.ok:
                green_keys.add(key)
            else:
                summary = (clean_detail or "hook failed").splitlines()[0][:200]
                red_by_key[key] = f"- {svc} [{slot} @ {vref}]: {summary}"
    green_only = sorted(green_keys - set(red_by_key))
    return sorted(red_by_key.items()), green_only


#: The state issue of the scheduled App release sync (#2613): its own job name, so a stuck
#: sync never shares an issue with a Staging or production reconcile failure.
SYNC_FAILURE_JOB = "reconcile-iac-inputs-sync"
SYNC_FAILURE_KEY = "sync-app-releases"
SYNC_FAILURE_HEAD = (
    "🛑 App release sync FAILED (the sync-inputs job of the scheduled reconcile)."
)


def resolve_stage_failure_alert(
    records: Sequence[StageRecord],
    *,
    after: str,
    promote_prod: bool,
    run_url: str,
    reconcile_phase: str = "",
    failed_job: str = "",
) -> tuple[str | None, str | None]:
    """Resolve ``(alert_text, skip_notice)`` from ``StageRecord`` artifacts (#2193)."""
    if reconcile_phase == "sync-app-releases" and not records:
        if failed_job == "sync-inputs":
            # A sync tick writes no stage record. The page has one fixed first line and one
            # fixed key (``SYNC_FAILURE_KEY``): a stuck token pages once, not once per tick.
            return (
                "\n".join(
                    [
                        SYNC_FAILURE_HEAD,
                        "No App release pull request, release tag or pin update came from this tick;"
                        " the next tick repeats it. This page is sent once until a tick is green.",
                        f"Run: {run_url}",
                    ]
                ),
                None,
            )
        return (
            None,
            "::warning::App release PR sync failed before reconcile-deploy phase; skipping deploy-outage Feishu alert.",
        )
    for rec in records:
        if failed_job and rec.phase == failed_job and rec.alert_text.strip():
            # A red Staging operation still runs post (#2520): its red units join the text.
            later = [
                other.alert_text.strip()
                for other in records
                if other.phase == "post"
                and other.phase != failed_job
                and other.alert_text.strip()
            ]
            return ("\n".join([rec.alert_text, *later]), None)
    for rec in records:
        if rec.verdict == "fail" and rec.alert_text.strip():
            return (rec.alert_text, None)
    for rec in records:
        if rec.alert_text.strip():
            return (rec.alert_text, None)
    failed_records = [rec for rec in records if rec.verdict == "fail"]
    if failed_records:
        target = next(
            (rec for rec in failed_records if rec.phase == failed_job),
            failed_records[-1],
        )
        kind = "PRODUCTION promotion" if promote_prod else "staging soak"
        state = _STAGE_ALERT_STATE_BY_JOB.get(failed_job or target.phase, "failed")
        red_hooks, _ = hook_findings_from_stage_records([target])
        if red_hooks:
            head = (
                f"⚠️ Post-deploy hook FAILED for {after} ({kind}; container deploys succeeded)"
                f": {_STAGE_ALERT_STATE_BY_JOB['post']}."
            )
            lines = [head, *(line for _k, line in red_hooks), f"Run: {run_url}"]
            return ("\n".join(lines), None)
        header = (
            f"🛑 IaC reconcile REFUSED for {after} ({kind}): {state}; nothing was deployed."
            if (failed_job or target.phase) == "pre"
            else f"🚨 IaC reconcile FAILED for {after} ({kind}): {state}."
        )
        lines = [
            header,
            *(
                f"- {chk.name}: {chk.detail.strip()[:200] or 'failed'}"
                for chk in target.checks
                if not chk.skipped and not chk.ok
            ),
            f"Run: {run_url}",
        ]
        return ("\n".join(lines), None)
    kind = "PRODUCTION promotion" if promote_prod else "staging soak"
    state = _STAGE_ALERT_STATE_BY_JOB.get(failed_job, "")
    crash_fallback_text = (
        f"🚨 IaC reconcile FAILED for {after} ({kind}) before any "
        f"deploy result was recorded (guard, provenance or runner unreachable)"
        + (f"; state: {state}" if state else "")
        + f".\nRun: {run_url}"
    )
    return (crash_fallback_text, None)


def _parse_finding_arg(raw: str) -> Finding:
    if "=" in raw:
        key, line = raw.split("=", 1)
        return Finding(key, line)
    return Finding(raw)


def _stdout_report(text: str, _env: Mapping[str, str]) -> bool:
    print(text)
    return True


def _stdout_page(_env: Mapping[str, str], text: str) -> None:
    print(text)


_PRESET_CHOICES = (
    "deploy-guard-static",
    "deploy-guard-runtime",
    "vault-self-refresh",
    "secrets-reconcile",
    "watchdog-digest",
)


def _is_daily_board_run(env: Mapping[str, str]) -> bool:
    return (
        env.get("WATCHDOG_SCHEDULE") == "0 13 * * *"
        or env.get("WATCHDOG_TASK") == "promotion-reminder"
        or env.get("INPUT_TASK") == "promotion-reminder"
    )


def _preset_alert_params(
    preset: str,
    eff_env: Mapping[str, str],
    run_url: str,
) -> dict[str, object]:
    """Build keyword arguments for ``dedup_page`` from a workflow alert preset."""
    if preset in ("deploy-guard-static", "deploy-guard-runtime"):
        static = preset == "deploy-guard-static"
        job = "audit" if static else "scheduled-app-audit"
        label = "部署守卫审计" if static else "应用运行态与 Canary 定时审计"
        keys = (
            _ops_reports.STATIC_GUARD_KEYS
            if static
            else _ops_reports.RUNTIME_GUARD_KEYS
        )
        include_hooks = not static
        pairs = _ops_reports.deploy_guard_confirmed_finding_pairs(
            eff_env, keys=keys, include_hooks=include_hooks
        )
        if not pairs:
            record_unconfirmed_failure(eff_env, job=job, label=label)
        detail = "\n".join(line for _key, line in pairs)
        heading = "Deploy-guard audit" if static else "Scheduled App runtime audit"
        return {
            "job": job,
            "label": label,
            "findings": pairs,
            "observed_clean": _ops_reports.deploy_guard_observed_all_clean(
                eff_env, keys=keys, include_hooks=include_hooks
            ),
            "unevaluated": _ops_reports.deploy_guard_unevaluated_prefixes(
                eff_env, keys=keys, include_hooks=include_hooks
            ),
            "detail": detail,
            "page_message": (
                f"🚨 {heading} found {len(pairs)} failing check(s).\n"
                f"{detail}\n"
                f"Run: {run_url}"
            ),
        }
    if preset == "vault-self-refresh":
        report = _ops_reports.load_vault_report(eff_env)
        if report is None:
            pairs: list[tuple[str, str]] = []
            observed_clean = False
            unevaluated = [""]
        else:
            pairs = _ops_reports.vault_confirmed_finding_pairs(report)
            observed_clean = report.get("status") == "pass"
            unevaluated = _ops_reports.vault_unevaluated_keys(report)
        if not pairs:
            print(
                "vault self-refresh audit step failed without a confirmed fail "
                "result -- not paging."
            )
        detail = "\n".join(line for _key, line in pairs)
        return {
            "job": "vault-self-refresh-audit",
            "label": "Vault self-refresh 审计",
            "findings": pairs,
            "observed_clean": observed_clean,
            "unevaluated": unevaluated,
            "detail": detail,
            "page_message": (
                f"🚨 Vault self-refresh audit found {len(pairs)} confirmed failing "
                "check(s).\n"
                f"{detail}\n"
                "Read-only findings — investigate the named service's vault-agent/app "
                "containers on the VPS.\n"
                f"Run: {run_url}"
            ),
        }
    if preset == "secrets-reconcile":
        report = _ops_reports.load_secrets_report(eff_env)
        summary = _ops_reports.secrets_page_worthy_summary(report)
        if not summary:
            record_unconfirmed_failure(
                eff_env, job="secrets-reconcile", label="密钥对账与容量"
            )
        return {
            "job": "secrets-reconcile",
            "label": "密钥对账与容量",
            "findings": _ops_reports.secrets_page_worthy_keys(report),
            "observed_clean": True,
            "unevaluated": _ops_reports.secrets_unevaluated_prefixes(report),
            "detail": summary,
            "page_message": (
                "🚨 Secrets reconcile found drift or a quota over budget.\n"
                f"{summary}\n"
                "Names only; fix the 1Password item or rerun the deploy, never type into Vault.\n"
                f"Run: {run_url}"
            ),
        }
    if preset == "watchdog-digest":
        if _is_daily_board_run(eff_env):
            detail = "the delivery board or promotion probe failed"
            return {
                "job": "daily-delivery-board",
                "label": "每日交付看板与晋升探针",
                "findings": [Finding("daily-delivery-board", detail)],
                "detail": detail,
                "page_message": (
                    f"🚨 Daily delivery board / promotion probe FAILED.\nRun: {run_url}"
                ),
            }
        detail = "the digest or the stability report was not delivered"
        return {
            "job": "weekly-digest",
            "label": "每周 watchdog 摘要",
            "findings": [Finding("weekly-digest", detail)],
            "detail": detail,
            "page_message": (
                "🚨 Weekly watchdog digest / stability report FAILED.\n"
                "The week's digest or the positive availability report was not delivered. "
                "Broken is one of: the production availability ledger read over SSH "
                "(missing, empty or stale), the Worker /outages fetch, or the Feishu "
                "delivery -- not necessarily the estate.\n"
                f"Run: {run_url}"
            ),
        }
    raise ValueError(f"unknown preset: {preset}")


def _preset_resolve_params(
    preset: str, eff_env: Mapping[str, str]
) -> dict[str, object]:
    """Build keyword arguments for ``resolve_page_state`` from a workflow preset."""
    if preset in ("deploy-guard-static", "deploy-guard-runtime"):
        static = preset == "deploy-guard-static"
        return {
            "job": "audit" if static else "scheduled-app-audit",
            "label": "部署守卫审计" if static else "应用运行态与 Canary 定时审计",
            "unevaluated": _ops_reports.deploy_guard_unevaluated_prefixes(
                eff_env,
                keys=(
                    _ops_reports.STATIC_GUARD_KEYS
                    if static
                    else _ops_reports.RUNTIME_GUARD_KEYS
                ),
                include_hooks=not static,
            ),
        }
    if preset == "vault-self-refresh":
        return {
            "job": "vault-self-refresh-audit",
            "label": "Vault self-refresh 审计",
            "unevaluated": _ops_reports.read_vault_unevaluated(eff_env),
        }
    if preset == "secrets-reconcile":
        report = _ops_reports.load_secrets_report(eff_env)
        return {
            "job": "secrets-reconcile",
            "label": "密钥对账与容量",
            "unevaluated": _ops_reports.secrets_unevaluated_prefixes(report),
        }
    if preset == "watchdog-digest":
        if _is_daily_board_run(eff_env):
            return {
                "job": "daily-delivery-board",
                "label": "每日交付看板与晋升探针",
            }
        return {
            "job": "weekly-digest",
            "label": "每周 watchdog 摘要",
        }
    raise ValueError(f"unknown preset: {preset}")


_RELEASE_TAG_REF = re.compile(r"refs/tags/(v\d+\.\d+\.\d+)")


def _stage_dedup_mode(
    eff_env: Mapping[str, str], records: Sequence[StageRecord]
) -> str | None:
    """Resolve explicit dedup mode for stage-alert/stage-resolve (#2367, #2402)."""
    event = eff_env.get("GITHUB_EVENT_NAME")
    if event == "push":
        return FULL
    if (
        event == "workflow_dispatch"
        and issue_trail_mode(eff_env) != OFF
        and not (eff_env.get(BOUND_CAP_ENV) or "").strip()
        and (m := _RELEASE_TAG_REF.fullmatch(eff_env.get("GITHUB_REF", ""))) is not None
    ):
        expected_subject = f"tag:{m.group(1)}"
        if any(
            rec.phase == "operation" and rec.subject == expected_subject
            for rec in records
        ):
            return FULL
    return None


def junit_findings_from_xml(
    xml_path: str | Path, *, prefix: str = "prod.e2e-smoke"
) -> list[Finding]:
    """Extract per-testcase findings from a pytest JUnit XML report (#2458)."""
    path = Path(xml_path)
    if not path.is_file():
        return []
    try:
        root = ET.fromstring(path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError):
        return []
    findings: list[Finding] = []
    seen: set[str] = set()
    for tc in root.iter("testcase"):
        failure = tc.find("failure")
        if failure is None:
            failure = tc.find("error")
        if failure is None:
            continue
        classname = (tc.get("classname") or "").strip()
        name = (tc.get("name") or "").strip() or "unknown"
        ident = f"{classname}.{name}" if classname else name
        key = f"{prefix}:{ident}" if prefix else ident
        if key in seen:
            continue
        seen.add(key)
        raw_msg = (failure.get("message") or failure.text or "").strip()
        summary = _BLANK.sub(" ", raw_msg).strip()[:160]
        findings.append(Finding(key, summary or ident))
    return findings


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """CLI entry point for ``python -m common.observability.page_dedup`` (#2193)."""
    eff_env = os.environ if env is None else env
    parser = argparse.ArgumentParser(
        description="cross-run GitHub-issue alert deduplication and StageRecord alert router"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_alert = sub.add_parser("alert", help="deduplicate and deliver a failure alert")
    p_alert.add_argument("--job", default="")
    p_alert.add_argument("--preset", choices=_PRESET_CHOICES, default=None)
    p_alert.add_argument("--label", default="")
    p_alert.add_argument("--finding", action="append", default=[])
    p_alert.add_argument("--junit-xml", default="")
    p_alert.add_argument("--finding-prefix", default="")
    p_alert.add_argument("--message", default="")
    p_alert.add_argument("--detail", default="")
    p_alert.add_argument("--sticky-prefix", default="")
    p_alert.add_argument("--green", action="append", default=[])
    p_alert.add_argument("--unevaluated", action="append", default=[])
    p_alert.add_argument("--observed-clean", action="store_true")
    p_alert.add_argument("--no-feishu", action="store_true")
    p_alert.add_argument("--mode", choices=(FULL, OPEN_ONLY, OFF), default=None)

    p_resolve = sub.add_parser("resolve", help="resolve an open deduplicated alert")
    p_resolve.add_argument("--job", default="")
    p_resolve.add_argument("--preset", choices=_PRESET_CHOICES, default=None)
    p_resolve.add_argument("--label", default="")
    p_resolve.add_argument("--sticky-prefix", default="")
    p_resolve.add_argument("--green", action="append", default=[])
    p_resolve.add_argument("--unevaluated", action="append", default=[])
    p_resolve.add_argument("--no-feishu", action="store_true")
    p_resolve.add_argument("--mode", choices=(FULL, OPEN_ONLY, OFF), default=None)

    p_sa = sub.add_parser(
        "stage-alert", help="deliver deduplicated reconcile alert from StageRecords"
    )
    p_sa.add_argument("--records-dir", default="stage-records")
    p_sa.add_argument("--after", default=None)
    p_sa.add_argument("--promote-prod", action="store_true")
    p_sa.add_argument("--reconcile-phase", default=None)
    p_sa.add_argument("--failed-job", default=None)
    p_sa.add_argument("--label", default="IaC 输入对账")
    p_sa.add_argument("--sync-label", default="App 发布同步")

    p_sr = sub.add_parser(
        "stage-resolve", help="resolve reconcile alert state from StageRecords"
    )
    p_sr.add_argument("--records-dir", default="stage-records")
    p_sr.add_argument("--after", default=None)
    p_sr.add_argument("--promote-prod", action="store_true")
    p_sr.add_argument("--label", default="IaC 输入对账")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "alert":
        if not args.preset and not args.job:
            parser.error("--job is required unless --preset is given")
        run_url = run_url_from_env(eff_env)
        deliver_page = (
            _stdout_page
            if args.no_feishu
            else _alert_delivery.deliver_out_of_band_alert
        )
        deliver_rep = _stdout_report if args.no_feishu else None
        if args.preset:
            params = _preset_alert_params(args.preset, eff_env, run_url)
            outcome = dedup_page(
                eff_env,
                deliver_page=deliver_page,
                deliver_report=deliver_rep,
                mode=args.mode,
                **params,  # type: ignore[arg-type]
            )
            return outcome.exit_code
        if args.message:
            message = (
                args.message
                if "Run:" in args.message
                else f"{args.message}\nRun: {run_url}"
            )
        else:
            message = f"🚨 {args.label or args.job} failed.\nRun: {run_url}"
        xml_findings = (
            junit_findings_from_xml(
                args.junit_xml, prefix=args.finding_prefix or args.job
            )
            if args.junit_xml
            else []
        )
        findings = (
            xml_findings
            if xml_findings
            else (
                [_parse_finding_arg(item) for item in args.finding]
                if args.finding
                else (
                    []
                    if args.observed_clean
                    else [Finding(args.job, message.splitlines()[0])]
                )
            )
        )
        detail = (
            "\n".join(
                f"- `{f.key}`: {f.line}" if f.line else f"- `{f.key}`"
                for f in xml_findings
            )
            if xml_findings
            else args.detail
        )
        outcome = dedup_page(
            eff_env,
            job=args.job,
            label=args.label,
            findings=findings,
            page_message=message,
            detail=detail,
            deliver_page=deliver_page,
            deliver_report=deliver_rep,
            observed_clean=args.observed_clean,
            unevaluated=args.unevaluated,
            sticky_prefix=args.sticky_prefix,
            green=args.green,
            mode=args.mode,
        )
        return outcome.exit_code

    if args.command == "resolve":
        if not args.preset and not args.job:
            parser.error("--job is required unless --preset is given")
        deliver_page = (
            _stdout_page
            if args.no_feishu
            else _alert_delivery.deliver_out_of_band_alert
        )
        if args.preset:
            params = _preset_resolve_params(args.preset, eff_env)
            outcome = resolve_page_state(
                eff_env,
                deliver_page=deliver_page,
                mode=args.mode,
                **params,  # type: ignore[arg-type]
            )
            return outcome.exit_code
        outcome = resolve_page_state(
            eff_env,
            job=args.job,
            label=args.label,
            deliver_page=deliver_page,
            unevaluated=args.unevaluated,
            sticky_prefix=args.sticky_prefix,
            green=args.green,
            mode=args.mode,
        )
        return outcome.exit_code

    promote_prod = bool(
        args.promote_prod or eff_env.get("INPUT_PROMOTE_PROD") == "true"
    )
    after = (
        args.after
        if args.after is not None
        else (eff_env.get("INPUT_AFTER") or eff_env.get("GITHUB_REF_NAME") or "")
    )
    env_prefix = "prod" if promote_prod else "staging"
    records = load_stage_records(args.records_dir, env_prefix=env_prefix)
    job = "reconcile-iac-inputs-" + ("production" if promote_prod else "staging")
    mode = _stage_dedup_mode(eff_env, records)

    if args.command == "stage-alert":
        reconcile_phase = (
            args.reconcile_phase
            if args.reconcile_phase is not None
            else (eff_env.get("RECONCILE_PHASE") or "")
        )
        failed_job = (
            args.failed_job
            if args.failed_job is not None
            else (eff_env.get("FAILED_JOB") or "")
        )
        run_url = (
            run_url_from_env(eff_env) or "(run URL unavailable outside GitHub Actions)"
        )
        alert_text, skip_notice = resolve_stage_failure_alert(
            records,
            after=after,
            promote_prod=promote_prod,
            run_url=run_url,
            reconcile_phase=reconcile_phase,
            failed_job=failed_job,
        )
        if skip_notice:
            print(skip_notice)
            return 0
        assert alert_text is not None
        phase = reconcile_phase or "reconcile"
        if (
            reconcile_phase == "sync-app-releases"
            and failed_job == "sync-inputs"
            and not records
        ):
            outcome = dedup_page(
                eff_env,
                job=SYNC_FAILURE_JOB,
                label=args.sync_label,
                findings=[(SYNC_FAILURE_KEY, alert_text.splitlines()[0])],
                detail=alert_text,
                page_message=alert_text,
                deliver_page=_alert_delivery.deliver_out_of_band_alert,
                mode=mode,
            )
            return outcome.exit_code
        red_hooks, green_hooks = hook_findings_from_stage_records(records)
        findings_list: list[tuple[str, str]] = red_hooks or [
            (phase, alert_text.splitlines()[0])
        ]
        outcome = dedup_page(
            eff_env,
            job=job,
            label=args.label,
            findings=findings_list,
            sticky_prefix=APP_HOOK_KEY_PREFIX,
            green=green_hooks,
            detail=alert_text,
            page_message=alert_text,
            deliver_page=_alert_delivery.deliver_out_of_band_alert,
            mode=mode,
        )
        return outcome.exit_code

    _, green_hooks = hook_findings_from_stage_records(records)
    outcome = resolve_page_state(
        eff_env,
        job=job,
        label=args.label,
        deliver_page=_alert_delivery.deliver_out_of_band_alert,
        sticky_prefix=APP_HOOK_KEY_PREFIX,
        green=green_hooks,
        mode=mode,
    )
    return outcome.exit_code


__all__ = [
    "ABSENT",
    "ALL_UNEVALUATED",
    "CORRUPT",
    "Decision",
    "Finding",
    "FOUND",
    "Identity",
    "Lookup",
    "MAX_SHOWN_KEY_CHARS",
    "NARROW",
    "NONE",
    "Outcome",
    "PAGE",
    "REPORT",
    "RESOLVED",
    "State",
    "StateApi",
    "UNREADABLE",
    "day_number",
    "decide",
    "dedup_page",
    "encode_marker",
    "find_state",
    "fingerprint",
    "hook_findings_from_stage_records",
    "junit_findings_from_xml",
    "load_stage_records",
    "main",
    "make_identity",
    "parse_marker",
    "record_unconfirmed_failure",
    "resolve_page_state",
    "resolve_stage_failure_alert",
    "run_url_from_env",
]


if __name__ == "__main__":
    raise SystemExit(main())
