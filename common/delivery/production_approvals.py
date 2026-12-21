"""Who started and who approved each production run: a daily fact card (#2517).

Since 2026-12-21 personal projects act on GitHub as ``wangzitian-ai`` and the owner's own
login ``wangzitian0`` approves production runs and starts none (wangzitian0/dev_env#658). The
``production`` environment lists ``wangzitian0`` as its only required reviewer and has
``prevent_self_review`` off (``GET /repos/{repo}/environments/production``), so GitHub does
not stop a starter from approving their own run. This module observes that pair instead. For
each run of a job that uses the ``production`` environment it reads the starter (``actor``
and ``triggering_actor``) and the approvals (``GET /actions/runs/{id}/approvals``), and names
each pair that differs from ``STARTER`` and ``APPROVER``. It reports. It gates nothing,
changes no environment setting and decides no job's wait.

The facts, each from one GitHub endpoint that the ``actions: read`` token of the digest job
can read:

* the runs of the workflows in ``SOURCES`` (``event=workflow_dispatch``, created since
  ``OBSERVED_FROM``): ``actor``, ``triggering_actor``, ``status``, title and URL;
* the jobs of a run: a production job that has steps has started; one with none has not;
* the approvals of a run: ``user.login`` and ``state`` of each.

A job with a rejected approval that started anyway, a job with no approval that started, an
approver who is a starter, an approver other than ``APPROVER`` and a starter other than
``STARTER`` are findings. A run that waits for approval, or that never started its job, is
shown and only its starter is judged. ``common/tests/test_production_approvals.py`` holds the
recorded responses of each pair.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from common.alerting import build_feishu_report_card
from common.deploy.github_api import get_json
from common.deploy.stage_record_reader import open_url

AGENT = "infra2-production-approvals/1.0"
#: The starter and the approver that the owner expects (dev_env#658, 2026-12-21).
STARTER = "wangzitian-ai"
APPROVER = "wangzitian0"
#: 2026-12-21 00:00 UTC+8, the day of the owner decision. An earlier run was started by the
#: owner's own login and is not judged against the new pair.
OBSERVED_FROM = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
LOOKBACK_DAYS = 14
_PAGE_SIZE = 100
MAX_PAGES = 5
#: The digest step that sends the card has a 3-minute limit and sends the board first.
BUDGET_SECONDS = 90
#: The most findings that the card lists; the row counts all of them.
MAX_LISTED = 6

#: ``started``: a production job has steps. ``waiting``: the run waits for approval.
#: ``idle``: the production job did not start (cancelled, skipped or refused).
STARTED, WAITING, IDLE = "started", "waiting", "idle"
_WAITING_STATUSES = frozenset({"waiting", "pending", "queued", "requested"})


@dataclass(frozen=True)
class Source:
    """One workflow with a job that uses the ``production`` environment."""

    workflow: str
    #: Names of the production jobs, matched by prefix.
    jobs: tuple[str, ...]
    #: ``False`` for a run of the workflow that cannot reach the job (a Preview check).
    wants: Callable[[str], bool] = lambda title: True


#: The train job ``operation`` has the environment ``production`` only when the run is a
#: promotion (title ``(PROD <tag>)``); ``deploy.yml`` runs one for each ``prod`` deploy and
#: for the L1 bootstrap; the other two workflows wait for the owner on every run.
#: ``test_every_job_with_the_production_environment_has_a_source`` ties this to the files.
SOURCES: tuple[Source, ...] = (
    Source(
        "reconcile-iac-inputs.yml",
        ("operation",),
        lambda title: "(PROD " in title,
    ),
    Source(
        "deploy.yml",
        ("deploy_v2 prod", "update iac_runner bootstrap"),
        lambda title: not title.startswith("Preview check "),
    ),
    Source("apply-observability.yml", ("reconcile SigNoz alerts + dashboard",)),
    Source("deploy-cloudflare-watchdog.yml", ("Deploy Cloudflare Watchdog",)),
)


@dataclass(frozen=True)
class Review:
    login: str
    state: str


@dataclass(frozen=True)
class ProductionRun:
    run_id: int
    workflow: str
    title: str
    url: str
    created_at: str
    actor: str
    triggering_actor: str
    state: str
    reviews: tuple[Review, ...] = ()

    def findings(self) -> list[tuple[str, str]]:
        """(code, text) of each pair that differs from the expected one."""
        found: list[tuple[str, str]] = []
        starters = sorted({self.actor, self.triggering_actor} - {STARTER})
        if starters:
            found.append(("starter", f"starter {'/'.join(starters)}"))
        if self.state != STARTED:
            return found
        approved = [r for r in self.reviews if r.state == "approved"]
        if not approved:
            found.append(("no_approval", "started with no approval record"))
        own = sorted({r.login for r in approved} & {self.actor, self.triggering_actor})
        if own:
            found.append(("self_approval", f"approver {'/'.join(own)} is the starter"))
        others = sorted({r.login for r in approved} - {APPROVER} - set(own))
        if others:
            found.append(("approver", f"approver {'/'.join(others)}"))
        if any(r.state == "rejected" for r in self.reviews):
            found.append(("rejected", "rejected approval and the job started"))
        return found


@dataclass(frozen=True)
class Report:
    """The production runs of the window, or the reason that they were not read."""

    since: datetime
    runs: tuple[ProductionRun, ...] = ()
    error: str = ""
    #: Runs that were listed but whose production job could not be read.
    unreadable: tuple[str, ...] = field(default_factory=tuple)

    def count(self, state: str) -> int:
        return sum(run.state == state for run in self.runs)

    def flagged(self) -> list[tuple[ProductionRun, list[tuple[str, str]]]]:
        return [(run, found) for run in self.runs if (found := run.findings())]

    def row(self) -> tuple[str, str]:
        """The (label, value) row of the card."""
        label = f"生产审批（自 {self.since.astimezone(_UTC8):%m-%d} 起）"
        if self.error:
            return label, f"❔ 未读取（{self.error}）"
        started, waiting = self.count(STARTED), self.count(WAITING)
        flagged = self.flagged()
        head = f"{started} 次已启动 · {waiting} 次等待批准"
        if self.unreadable:
            head += f" · {len(self.unreadable)} 次读不到"
        if flagged:
            return label, f"❌ {head} · {len(flagged)} 个异常"
        return label, f"✅ {head} · 起动 {STARTER}，批准 {APPROVER}"

    def lines(self) -> list[str]:
        """One line for each flagged run, newest first, and a pointer to the rest."""
        flagged = sorted(
            self.flagged(), key=lambda item: item[0].created_at, reverse=True
        )
        lines = [
            f"❌ {run.title} · [run {run.run_id}]({run.url}) · "
            + "；".join(text for _, text in found)
            for run, found in flagged[:MAX_LISTED]
        ]
        if len(flagged) > MAX_LISTED:
            lines.append(f"……另有 {len(flagged) - MAX_LISTED} 个异常，见 Actions 日志")
        lines += [f"❔ 读不到：{item}" for item in self.unreadable]
        return lines


_UTC8 = timezone(timedelta(hours=8))


def card(report: Report, *, at: datetime) -> dict[str, Any]:
    """The Lark card of the report: red with a finding, orange when it was not read."""
    template = "orange" if report.error else "red" if report.flagged() else "green"
    return build_feishu_report_card(
        title=f"生产审批 {at.astimezone(_UTC8):%Y-%m-%d %H:%M} UTC+8",
        template=template,
        kpi_fields=[report.row()],
        sections=report.lines(),
    )


def _login(user: Any) -> str:
    return str((user or {}).get("login") or "")


def _time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _list_runs(
    repo: str, token: str, source: Source, since: datetime, opener: Callable
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        payload = get_json(
            f"/repos/{repo}/actions/workflows/{source.workflow}/runs"
            f"?event=workflow_dispatch&created=%3E%3D{_time(since)}"
            f"&per_page={_PAGE_SIZE}&page={page}",
            token,
            opener,
            AGENT,
        )
        batch = payload["workflow_runs"]
        found += [run for run in batch if source.wants(str(run["display_title"]))]
        if len(batch) < _PAGE_SIZE:
            return found
    raise RuntimeError(
        f"more than {MAX_PAGES * _PAGE_SIZE} runs of {source.workflow} since {_time(since)}"
    )


def _state(run: dict[str, Any], jobs: Sequence[dict[str, Any]], names: tuple[str, ...]):
    """``None`` when the run has no production job; else its state."""
    # A job that the workflow skipped (the bootstrap job of a plain deploy) did not use
    # the environment.
    production = [
        job
        for job in jobs
        if str(job["name"]).startswith(names) and job.get("conclusion") != "skipped"
    ]
    if not production:
        return None
    if any(job.get("steps") for job in production):
        return STARTED
    return WAITING if run["status"] in _WAITING_STATUSES else IDLE


def read(
    repo: str,
    token: str,
    *,
    now: datetime | None = None,
    since: datetime | None = None,
    opener: Callable = open_url,
) -> Report:
    """Read the production runs since ``since``. A failed read is in ``Report.error``."""
    now = now or datetime.now(timezone.utc)
    since = since or max(OBSERVED_FROM, now - timedelta(days=LOOKBACK_DAYS))
    runs: list[ProductionRun] = []
    unreadable: list[str] = []
    deadline = time.monotonic() + BUDGET_SECONDS
    try:
        for source in SOURCES:
            for raw in _list_runs(repo, token, source, since, opener):
                run_id = int(raw["id"])
                if time.monotonic() > deadline:
                    unreadable.append(f"run {run_id} (time budget)")
                    continue
                try:
                    jobs = get_json(
                        f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page=100",
                        token,
                        opener,
                        AGENT,
                    )["jobs"]
                    state = _state(raw, jobs, source.jobs)
                    if state is None:
                        continue
                    approvals = get_json(
                        f"/repos/{repo}/actions/runs/{run_id}/approvals",
                        token,
                        opener,
                        AGENT,
                    )
                except Exception as exc:  # noqa: BLE001 - the card names the run
                    unreadable.append(f"run {run_id} ({type(exc).__name__})")
                    continue
                runs.append(
                    ProductionRun(
                        run_id=run_id,
                        workflow=source.workflow,
                        title=str(raw["display_title"]),
                        url=str(raw["html_url"]),
                        created_at=str(raw["created_at"]),
                        actor=_login(raw.get("actor")),
                        triggering_actor=_login(raw.get("triggering_actor")),
                        state=state,
                        reviews=tuple(
                            Review(_login(item.get("user")), str(item.get("state")))
                            for item in approvals
                        ),
                    )
                )
    except Exception as exc:  # noqa: BLE001 - the card shows the reason and goes on
        return Report(since, error=f"{type(exc).__name__}: {exc}"[:160])
    runs.sort(key=lambda run: run.created_at)
    return Report(since, tuple(runs), unreadable=tuple(unreadable))


def main(argv: Sequence[str] | None = None) -> int:
    """The live read: print the runs and their findings. Exit 1 when a run has one."""
    parser = argparse.ArgumentParser(
        prog="python -m common.delivery.production_approvals",
        description="Print who started and who approved each production run. "
        "Reads GITHUB_TOKEN (actions: read). Read-only.",
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument(
        "--since", help="ISO time; default: the owner decision, 2026-12-21"
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    since = (
        datetime.fromisoformat(args.since.replace("Z", "+00:00"))
        if args.since
        else None
    )
    report = read(args.repo, os.environ.get("GITHUB_TOKEN", ""), since=since)
    rows = [
        {
            "run_id": run.run_id,
            "title": run.title,
            "created_at": run.created_at,
            "state": run.state,
            "actor": run.actor,
            "triggering_actor": run.triggering_actor,
            "approvals": [f"{r.login}:{r.state}" for r in run.reviews],
            "findings": [code for code, _ in run.findings()],
        }
        for run in report.runs
    ]
    if args.as_json:
        print(
            json.dumps(
                {"error": report.error, "runs": rows, "unreadable": report.unreadable}
            )
        )
    else:
        print(report.row()[0], report.row()[1])
        for row in rows:
            print(
                f"{row['created_at']} run {row['run_id']} {row['title']} [{row['state']}] "
                f"actor={row['actor']} triggering={row['triggering_actor']} "
                f"approvals={row['approvals'] or '-'} findings={row['findings'] or '-'}"
            )
        for line in report.unreadable:
            print(f"unreadable: {line}")
    if report.error:
        print(report.error, file=sys.stderr)
        return 4
    return 1 if report.flagged() else 0


if __name__ == "__main__":
    raise SystemExit(main())
