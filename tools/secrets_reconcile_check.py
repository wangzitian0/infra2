#!/usr/bin/env python3
"""Scheduled CI wrapper for tools/secrets_reconcile.py (secrets supply chain, PR-E).

The reconcile needs the Vault AppRole and the 1Password service account, which live in
the iac-runner container on the VPS — a GitHub Actions runner has neither. This wrapper
SSHes in with the watchdog key the other ops checks already provision, runs the
reconcile inside the container over its own ``/secrets/.env``, keeps the JSON report for
the alert step, and exits 1 on any finding or transport error. READ-ONLY.

Paging policy (as #531): the step fails on anything, but only a confirmed finding
(store drift or a quota over budget) is page-worthy — never an SSH hiccup.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.observability.ops_report_readers import (  # noqa: E402, F401
    PAGING_FINDINGS,
    SECRETS_DEFAULT_REPORT_PATH as DEFAULT_REPORT_PATH,
    _secrets_page_worthy as _page_worthy,
    load_secrets_report as load_report,
    secrets_page_worthy_keys as page_worthy_keys,
    secrets_page_worthy_summary as page_worthy_summary,
    secrets_report_path as report_path,
    secrets_unevaluated_prefixes as unevaluated_prefixes,
)
from common.security.secrets_reconcile import (  # noqa: E402
    merge_remote_reports,
    remote_script_for_env,
)

RUNNER_CONTAINER = "iac-runner"
STAGING_RUNNER_CONTAINER = "iac-runner-staging"
ENV_TARGETS: tuple[tuple[str, str, bool], ...] = (
    ("production", RUNNER_CONTAINER, True),
    ("staging", STAGING_RUNNER_CONTAINER, False),
)
REMOTE_SCRIPT = remote_script_for_env("production", with_capacity=True)


def remote_command(
    *,
    container: str = RUNNER_CONTAINER,
    target_env: str = "production",
    with_capacity: bool = True,
) -> str:
    script = (
        REMOTE_SCRIPT
        if (
            container == RUNNER_CONTAINER
            and target_env == "production"
            and with_capacity
        )
        else remote_script_for_env(target_env, with_capacity=with_capacity)
    )
    return f"docker exec {shlex.quote(container)} sh -c {shlex.quote(script)}"


def ssh_args(
    env: Mapping[str, str],
    *,
    container: str = RUNNER_CONTAINER,
    target_env: str = "production",
    with_capacity: bool = True,
) -> list[str]:
    """The watchdog SSH convention (see common/security/vault_self_refresh_audit._ssh)."""
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if key_path := env.get("INFRA2_WATCHDOG_SSH_KEY_PATH", "").strip():
        args += [
            "-i",
            key_path,
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
        ]
    if port := env.get("INFRA2_WATCHDOG_SSH_PORT", "").strip():
        args += ["-p", port]
    user = env.get("INFRA2_WATCHDOG_SSH_USER", "").strip() or "root"
    host = (
        env.get("INFRA2_WATCHDOG_SSH_HOST", "").strip()
        or env.get("VPS_HOST", "").strip()
    )
    if not host:
        raise SystemExit("INFRA2_WATCHDOG_SSH_HOST (or VPS_HOST) is required")
    return [
        *args,
        f"{user}@{host}",
        remote_command(
            container=container, target_env=target_env, with_capacity=with_capacity
        ),
    ]


def run(
    env: Mapping[str, str] | None = None, *, runner=subprocess.run
) -> dict[str, Any]:
    env = os.environ if env is None else env
    reports: list[tuple[str, dict[str, Any]]] = []
    for target_env, container, with_capacity in ENV_TARGETS:
        res = runner(
            ssh_args(
                env,
                container=container,
                target_env=target_env,
                with_capacity=with_capacity,
            ),
            text=True,
            capture_output=True,
            check=False,
            timeout=600,
        )
        out = (res.stdout or "").strip()
        try:
            rep = json.loads(out[out.index("{") :]) if "{" in out else None
        except json.JSONDecodeError:
            rep = None
        if not isinstance(rep, dict):
            tail = (res.stderr or out or "no output").strip()[-800:]
            rep = {
                "ok": False,
                "transport_error": f"{container} ({target_env}) ssh/docker exec exited {res.returncode}: {tail}",
            }
        reports.append((target_env, rep))
    return merge_remote_reports(reports)


def main() -> int:
    report = run()
    report_path(os.environ).write_text(json.dumps(report, indent=1), encoding="utf-8")
    if error := report.get("transport_error"):
        print(f"secrets reconcile could not run: {error}")
        return 1
    print(report.get("rendered") or json.dumps(report, indent=1))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
