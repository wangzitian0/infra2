"""Graduate a Canary line to production: the mechanical edits of the release that carries it.

A new Canary line (``harness/apps.yaml`` row with a ``release_line``) starts in Staging only
(``docs/onboarding/07.new-service-sop.md``): its Deployer sets ``not_yet_in_production``, its
registry row and its telemetry alert name Staging only, and it has no production watchdog
signal. The promotion guard (``assert_promoted_apps_canary_in_production``) refuses a business
App that locks the line while the flag is set at the promoted ref, so the edits below must be in
the release that carries the first such App. ``pin_sync_bot`` calls ``graduate_canary_line`` in
the pull request that moves that App pin; ``python -m common.deploy.canary_graduation <service>``
makes the same edits by hand.

The edits are text edits of four files. Each one either matches its Staging-only form exactly
once, or is already in its graduated form, or the call raises ``ValueError`` and writes nothing.
The production AppRole (``DEPLOY_ENV=production invoke vault.setup-approle``) is not made here:
it is a production change that the owner approves.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Sequence
from pathlib import Path

from common.core.constants import REPO_ROOT

REGISTRY_PATH = "common/security/registry.py"
WATCHDOG_SIGNALS_PATH = "docs/ssot/watchdog-signals.yaml"

_FLAG_COMMENT = "    # A new Canary line starts in Staging only, until its promotion (onboarding SOP).\n"
_FLAG_LINE = "    not_yet_in_production = True\n"
_FLAG_RE = re.compile(
    rf"(?:{re.escape(_FLAG_COMMENT)})?{re.escape(_FLAG_LINE)}", re.MULTILINE
)
_ALERT_ENV_LINE = '      "environments": ["staging"],\n'
_REGISTRY_ENV_LINE = '        environments=("staging",),\n'


def _app_id(service: str) -> str:
    app_id, _, role = service.partition("/")
    if not app_id or role not in ("", "app"):
        raise ValueError(f"not an App service id: {service!r}")
    return app_id


def deployer_path(app_id: str) -> str:
    return f"{app_id}/{app_id}/10.app/deploy.py"


def alert_rules_path(app_id: str) -> str:
    return f"{app_id}/{app_id}/observability/alert_rules.json"


def is_staging_only(service: str, *, repo_root: Path = REPO_ROOT) -> bool:
    """True when the Deployer of ``service`` sets ``not_yet_in_production = True``."""
    path = Path(repo_root) / deployer_path(_app_id(service))
    return bool(_FLAG_RE.search(path.read_text(encoding="utf-8")))


def _drop_once(text: str, pattern: re.Pattern[str] | str, what: str) -> str | None:
    """``text`` without its one match, ``None`` when there is none, ``ValueError`` on several."""
    if isinstance(pattern, str):
        count = text.count(pattern)
        if count > 1:
            raise ValueError(f"{what}: {count} matches, expected 1")
        return text.replace(pattern, "", 1) if count else None
    matches = pattern.findall(text)
    if len(matches) > 1:
        raise ValueError(f"{what}: {len(matches)} matches, expected 1")
    return pattern.sub("", text, count=1) if matches else None


def _registry_edit(text: str, app_id: str) -> str:
    head = f'        "{app_id}/{app_id}/10.app",\n'
    start = text.find(head)
    if start < 0 or text.count(head) != 1:
        raise ValueError(f"{REGISTRY_PATH}: no single registry row for {app_id}")
    end = text.find("\n    ),\n", start)
    if end < 0:
        raise ValueError(f"{REGISTRY_PATH}: the row of {app_id} does not end")
    block = text[start:end]
    new = _drop_once(
        block, _REGISTRY_ENV_LINE, f"{REGISTRY_PATH} {app_id} environments"
    )
    return text if new is None else text[:start] + new + text[end:]


def _watchdog_edit(text: str, app_id: str) -> str:
    slug = app_id.replace("_", "-")
    production = f"  - signal_id: production.{slug}-api.public-route\n"
    staging = f"  - signal_id: staging.{slug}-api.public-route\n"
    if production in text:
        return text
    start = text.find(staging)
    if start < 0 or text.count(staging) != 1:
        raise ValueError(
            f"{WATCHDOG_SIGNALS_PATH}: no single Staging signal for {slug}"
        )
    end = text.find("\n\n", start)
    block = text[start : end + 1] if end >= 0 else text[start:]
    copy = (
        block.replace(staging, production, 1)
        .replace("    environment: staging\n", "    environment: production\n", 1)
        .replace("    severity: warning\n", "    severity: error\n", 1)
    )
    if copy.count("production") != 2 or "severity: error" not in copy:
        raise ValueError(
            f"{WATCHDOG_SIGNALS_PATH}: the Staging signal of {slug} has an unexpected shape"
        )
    return text[:start] + copy + "\n" + text[start:]


def graduate_canary_line(service: str, *, repo_root: Path = REPO_ROOT) -> list[str]:
    """Make the graduation edits of ``service``; return the changed paths (empty: nothing to do)."""
    app_id = _app_id(service)
    root = Path(repo_root)
    deployer = deployer_path(app_id)
    deployer_text = (root / deployer).read_text(encoding="utf-8")
    no_flag = _drop_once(deployer_text, _FLAG_RE, f"{deployer} flag")
    if no_flag is None:
        return []  # already graduated: the other files are not touched on a partial state
    edits: dict[str, str] = {deployer: no_flag}
    registry = (root / REGISTRY_PATH).read_text(encoding="utf-8")
    edits[REGISTRY_PATH] = _registry_edit(registry, app_id)
    alerts = alert_rules_path(app_id)
    alerts_text = (root / alerts).read_text(encoding="utf-8")
    edits[alerts] = _drop_once(
        alerts_text, _ALERT_ENV_LINE, f"{alerts} environments"
    ) or (alerts_text)
    signals = (root / WATCHDOG_SIGNALS_PATH).read_text(encoding="utf-8")
    edits[WATCHDOG_SIGNALS_PATH] = _watchdog_edit(signals, app_id)
    changed = []
    for rel, new in edits.items():
        if new != (root / rel).read_text(encoding="utf-8"):
            (root / rel).write_text(new, encoding="utf-8")
            changed.append(rel)
    return changed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Graduate a Canary line to production: the edits that its first business "
        "App release carries (see this module's docstring)."
    )
    parser.add_argument("service", help="Canary service id, for example todo_v4_18/app")
    args = parser.parse_args(argv)
    changed = graduate_canary_line(args.service)
    print("\n".join(changed) if changed else f"{args.service}: already graduated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
