"""Vault self-refresh audit invoke tasks."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

from invoke import Exit, task

from common.console import console, error, header, success
from common.security.backends import policy_name as vault_policy_name
from common.security.vault_audit import (
    audit_from_observations,
    diff_runner_vault_policy,
    load_inventory,
)
from common.security.vault_self_refresh_audit import (
    collect_live_observations,
    write_report,
)


@task
def self_refresh(
    c,
    env: str = "production",
    service: str | None = None,
    observations: str | None = None,
    json_output: bool = False,
    host: str | None = None,
):
    """Audit Vault app-token self-refresh without mutating live services."""
    header("Vault Self-Refresh Audit", env)
    services = load_inventory()
    if service:
        services = [item for item in services if item.id == service]
        if not services:
            error(f"Unknown service id: {service}")
            raise Exit(code=1)

    if observations:
        observed = json.loads(Path(observations).read_text(encoding="utf-8"))
    else:
        observed = collect_live_observations(services, env=env, host=host)

    report = audit_from_observations(services, observed, env=env)
    console.print(write_report(report, as_json=json_output))
    if report["status"] == "pass":
        success("Vault self-refresh audit passed")
        return
    error("Vault self-refresh audit failed")
    raise Exit(code=1)


@task
def runner_policy(
    c,
    env: str = "production",
    policy_name: str = "",
    host: str | None = None,
    live_file: str | None = None,
    json_output: bool = False,
):
    """Compare live Vault HCL policy for iac_runner against bootstrap/06.iac_runner/vault-policy.hcl (read-only)."""
    target_policy = policy_name or vault_policy_name("bootstrap", env, "iac_runner")
    header("Vault Runner Policy Diff", f"{env} ({target_policy})")
    if live_file:
        live_hcl = Path(live_file).read_text(encoding="utf-8")
    else:
        from common.core.environ import get_env

        vps_host = host or get_env(env).get("VPS_HOST")
        if not vps_host:
            error("VPS_HOST is required when --live-file is omitted")
            raise Exit(code=1)
        vault_token = os.environ.get("VAULT_TOKEN", "").strip()
        if not vault_token:
            error("VAULT_TOKEN env var is required when --live-file is omitted")
            raise Exit(code=1)
        ssh_cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            f"root@{vps_host}",
            "docker exec -i -e VAULT_ADDR=http://127.0.0.1:8200 vault sh -c "
            + shlex.quote(
                f'read -r t && VAULT_TOKEN="$t" vault policy read {shlex.quote(target_policy)}'
            ),
        ]
        res = subprocess.run(
            ssh_cmd,
            input=f"{vault_token}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            error(
                f"Failed to read live Vault policy {target_policy}: "
                f"{res.stderr.strip() or res.stdout.strip()}"
            )
            raise Exit(code=1)
        live_hcl = res.stdout

    diff = diff_runner_vault_policy(live_hcl, env=env)
    if json_output:
        console.print(json.dumps(diff, indent=2, sort_keys=True))
    else:
        console.print(
            f"Policy {target_policy} ({env}): ok={diff['ok']} "
            f"missing={diff['missing_paths']} extra={diff['extra_paths']} "
            f"mismatches={diff['capability_mismatches']}"
        )
    if diff["ok"]:
        success(f"Vault runner policy {target_policy} matches repo template")
        return
    error(f"Vault runner policy {target_policy} drifted from repo template")
    raise Exit(code=1)
