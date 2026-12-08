#!/usr/bin/env python3
"""The Dokploy compose of each App service, read by name (#524, #2245).

The repository holds no compose id. ``common.deploy.env_config.app_compose_target`` gives
the Dokploy project, environment and compose name of an App service from its App row.
``resolve_compose_id`` reads the id from Dokploy by those names. The deploy of an App
service calls it before the first write.

The scheduled check (``scan``) does the same read for each target of
``app_compose_targets()``. It reports a compose that is missing, and a name that more
than one compose has, before a deploy needs it.

READ-ONLY (Dokploy GETs only; no deploy, no writes).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.core.environ import normalize_env_name  # noqa: E402
from common.deploy.env_config import (  # noqa: E402
    ComposeTarget,
    app_compose_target,
    app_compose_targets,
)


def compose_ids(client, target: ComposeTarget, projects=None) -> list[str]:
    """The id of each Dokploy compose that has the names of ``target``.

    ``projects`` is the result of one ``client.list_projects()`` read; without it this
    function reads Dokploy.
    """
    found: list[str] = []
    for project in client.list_projects() if projects is None else projects:
        if project.get("name") != target.project_name:
            continue
        for env in project.get("environments") or ():
            if _env_name(env) != target.dokploy_env_name:
                continue
            for compose in env.get("compose") or ():
                if compose.get("name") != target.compose_name:
                    continue
                compose_id = compose.get("composeId")
                if not compose_id:
                    raise RuntimeError(
                        f"Dokploy compose {_where(target)} has no composeId"
                    )
                found.append(str(compose_id))
    return found


def _env_name(env) -> str | None:
    """The normalized name of a Dokploy environment. A blank or invalid name is no target."""
    name = str(env.get("name") or "").strip()
    if not name:
        return None
    try:
        return normalize_env_name(name)
    except ValueError:
        return None


def _where(target: ComposeTarget) -> str:
    return f"{target.project_name}/{target.dokploy_env_name}/{target.compose_name}"


def resolve_compose_id(client, service: str, env: str) -> str:
    """The compose id of the App service ``<id>/app`` in ``env``.

    Raises ValueError when Dokploy has no compose with the names of the service, or more
    than one: a deploy must not select one of two.
    """
    target = app_compose_target(service, env)
    found = compose_ids(client, target)
    if len(found) != 1:
        raise ValueError(
            f"{service!r} env {env!r}: Dokploy has {len(found)} composes named "
            f"{_where(target)}, expected 1"
        )
    return found[0]


@dataclass
class Row:
    target: ComposeTarget
    verdict: str  # "ok" | "DRIFT" | "missing" | "error"
    live_compose_id: str | None = None
    note: str = ""


def check_target(client, target: ComposeTarget, projects=None) -> Row:
    """Read the compose of ``target`` by name. ``DRIFT`` is a name that 2 composes have."""
    try:
        found = compose_ids(client, target, projects)
    except Exception as exc:  # noqa: BLE001 — a lookup failure is not proof of a problem
        return Row(target, "error", note=f"live lookup failed: {exc}")
    if not found:
        return Row(
            target,
            "missing",
            note=f"Dokploy has no compose named {_where(target)}",
        )
    if len(found) > 1:
        return Row(
            target,
            "DRIFT",
            note=(
                f"Dokploy has {len(found)} composes named {_where(target)}: {found}. "
                "A deploy of this service stops until one of them is removed."
            ),
        )
    return Row(target, "ok", live_compose_id=found[0])


def scan(client) -> list[Row]:
    """One row for each compose target, each from the same Dokploy read."""
    targets = app_compose_targets()
    try:
        projects = list(client.list_projects())
    except Exception as exc:  # noqa: BLE001 — a lookup failure is not proof of a problem
        return [Row(t, "error", note=f"live lookup failed: {exc}") for t in targets]
    return [check_target(client, target, projects) for target in targets]


def format_report(rows: list[Row]) -> str:
    drift = [r for r in rows if r.verdict == "DRIFT"]
    missing = [r for r in rows if r.verdict == "missing"]
    errors = [r for r in rows if r.verdict == "error"]
    lines = [
        f"📋 [Infra2] App compose lookup · {len(rows)} target(s) checked "
        f"· DRIFT {len(drift)} · missing {len(missing)} · error {len(errors)}",
    ]
    for r in drift:
        lines.append(f"🔴 DRIFT {r.target.service} ({r.target.env}): {r.note}")
    for r in missing:
        lines.append(f"🔴 MISSING {r.target.service} ({r.target.env}): {r.note}")
    for r in errors:
        lines.append(f"⚠️ ERROR {r.target.service} ({r.target.env}): {r.note}")
    if not drift and not missing and not errors:
        lines.append("✅ each App service has one Dokploy compose with its names.")
    return "\n".join(lines)


def blockers(rows: list[Row]) -> list[Row]:
    """Rows that fail the check (2 composes with one name, no compose, or a failed lookup)."""
    return [r for r in rows if r.verdict != "ok"]


def confirmed_drift(rows: list[Row]) -> list[Row]:
    """Rows that are an actual, confirmed problem — never a transient lookup error.

    A "error" verdict means the live Dokploy lookup itself failed (network blip, a
    momentary API hiccup) — it is NOT proof of a problem, only that this run
    couldn't confirm either way. Alerting on that indiscriminately is exactly the
    "pages on a transient blip, not a real failure" anti-pattern #425/#475 exist to
    eliminate. Only "DRIFT"/"missing" are confirmed, alert-worthy findings.
    """
    return [r for r in rows if r.verdict in ("DRIFT", "missing")]


def main() -> int:
    from common.deploy.dokploy_client import get_dokploy

    client = get_dokploy()
    rows = scan(client)
    report = format_report(rows)
    print(report)
    # Any non-ok row fails the CI step (so a transient lookup error is still visible in
    # the run log and gets retried on tomorrow's schedule) — but only confirmed_drift()
    # rows are alert-worthy; the caller (this module's CI step) must check that
    # separately before paging Feishu, not just "did this step fail."
    return 1 if blockers(rows) else 0


if __name__ == "__main__":
    sys.exit(main())
