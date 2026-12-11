#!/usr/bin/env python3
"""Automated end-to-end sandboxed backup restore rehearsal for Infra2.

Spins up an ephemeral, isolated throwaway container (zero host port binds,
zero mount to production /data, memory-capped), restores the latest verified
off-host backup artifact from Google Drive, validates core database and
domain-specific invariants, and guarantees clean teardown.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from common.backup.rehearsal import (
    ALL_SERVICES,
    PASS_SUMMARY_PREFIX,
    assert_manifest_is_rehearsable,
    assert_rehearsal_target,
    build_postgres_rehearsal_plan,
    materialize_artifact,
    run_postgres_restore_rehearsal,
)
from common.backup.verification import (
    latest_manifest_path,
    load_backup_inventory,
)

RESTORE_REHEARSAL_STATUS_PATH = Path(
    "/data/infra2-status/restore-rehearsal-latest.json"
)
HOST_BACKUP_DIR = Path("/data/backups/infra2")


def wait_for_postgres(container: str, user: str, timeout: int = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        # The official Postgres image starts a temporary server during init.
        # pg_isready can succeed there, just before that server is stopped.
        logs = subprocess.run(
            ["docker", "logs", container],
            capture_output=True,
            text=True,
        )
        if (
            logs.returncode == 0
            and "PostgreSQL init process complete; ready for start up."
            in (logs.stdout + logs.stderr)
        ):
            res = subprocess.run(
                ["docker", "exec", container, "pg_isready", "-U", user],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                return
        time.sleep(1)
    raise RuntimeError(
        f"Sandbox container {container} failed to finish initialization and "
        f"become ready within {timeout}s"
    )


def default_database_for_service(service_id: str) -> str:
    if service_id == "truealpha/postgres":
        return "truealpha"
    elif service_id == "finance_report/postgres":
        return "finance_report"
    return "postgres"


def _build_rehearsal_invariants(service_id: str, db: str) -> tuple[str, ...]:
    """Define invariants for the specific service being restored."""
    db_exists_check = (
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = '{db}') "
        f"THEN RAISE EXCEPTION 'database {db} does not exist'; END IF; END $$;"
    )
    if service_id == "finance_report/postgres":
        return (
            "SELECT 1",
            db_exists_check,
            "DO $$ BEGIN IF (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public') < 40 THEN RAISE EXCEPTION 'table count below threshold (<40)'; END IF; END $$;",
            "DO $$ BEGIN IF (SELECT count(*) FROM accounts) < 3 THEN RAISE EXCEPTION 'accounts count below threshold (<3)'; END IF; END $$;",
            "DO $$ BEGIN IF (SELECT count(*) FROM alembic_version) <> 1 OR NOT EXISTS (SELECT 1 FROM alembic_version WHERE version_num ~ '^[0-9]{4}_[a-z0-9_]+$' AND substring(version_num FROM '^([0-9]{4})')::int >= 62) THEN RAISE EXCEPTION 'unexpected alembic_version'; END IF; END $$;",
        )
    if service_id == "truealpha/postgres":
        return (
            "SELECT 1",
            db_exists_check,
            "DO $$ BEGIN IF (SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('raw', 'staging', 'mart', 'app')) < 50 THEN RAISE EXCEPTION 'table count below threshold (<50)'; END IF; END $$;",
            (
                "DO $$ DECLARE cnt bigint; BEGIN "
                "IF to_regclass('ops.capture_status') IS NOT NULL THEN "
                "SELECT count(*) INTO cnt FROM ops.capture_status WHERE complete = true; "
                "ELSIF to_regclass('mart.capture_status') IS NOT NULL THEN "
                "SELECT count(*) INTO cnt FROM mart.capture_status WHERE complete = true; "
                "ELSE "
                "SELECT count(*) INTO cnt FROM mart.topt_capture_status WHERE complete = true; "
                "END IF; "
                "IF cnt < 80 THEN RAISE EXCEPTION 'capture_status count below threshold (<80): %', cnt; END IF; "
                "END $$;"
            ),
            (
                "DO $$ DECLARE cnt bigint; BEGIN "
                "IF to_regclass('mart.topt_gppe_results') IS NOT NULL THEN "
                "SELECT count(*) INTO cnt FROM mart.topt_gppe_results WHERE payload->>'availability' = 'available'; "
                "ELSE "
                "SELECT count(*) INTO cnt FROM mart.metric_node_values WHERE availability_status = 'available' AND node_key = 'gppe_uniform_charge_v0'; "
                "END IF; "
                "IF cnt < 1400 THEN RAISE EXCEPTION 'gppe available count below threshold (<1400): %', cnt; END IF; "
                "END $$;"
            ),
        )
    return (
        "SELECT 1",
        db_exists_check,
        "DO $$ BEGIN IF (SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')) < 1 THEN RAISE EXCEPTION 'no tables restored'; END IF; END $$;",
    )


def _collect_rehearsal_evidence(
    container: str, bootstrap_user: str, db: str, service_id: str
) -> tuple[int, int, dict[str, Any]]:
    """Query business metrics and database size from the restored database."""

    def query_val(sql: str) -> str:
        res = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "psql",
                "-U",
                bootstrap_user,
                "-d",
                db,
                "-Atqc",
                sql,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    domain_stats: dict[str, Any] = {}
    if service_id == "finance_report/postgres":
        tables_count = int(
            query_val(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
            )
        )
        domain_stats = {
            "accounts_count": int(query_val("SELECT count(*) FROM accounts")),
            "alembic_version": query_val("SELECT version_num FROM alembic_version"),
        }
    elif service_id == "truealpha/postgres":
        tables_count = int(
            query_val(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('raw', 'staging', 'mart', 'app')"
            )
        )
        if query_val("SELECT to_regclass('ops.capture_status') IS NOT NULL") == "t":
            capture_sql = (
                "SELECT count(*) FROM ops.capture_status WHERE complete = true"
            )
        elif query_val("SELECT to_regclass('mart.capture_status') IS NOT NULL") == "t":
            capture_sql = (
                "SELECT count(*) FROM mart.capture_status WHERE complete = true"
            )
        else:
            capture_sql = (
                "SELECT count(*) FROM mart.topt_capture_status WHERE complete = true"
            )
        gppe_sql = (
            "SELECT count(*) FROM mart.topt_gppe_results WHERE payload->>'availability' = 'available'"
            if query_val("SELECT to_regclass('mart.topt_gppe_results') IS NOT NULL")
            == "t"
            else "SELECT count(*) FROM mart.metric_node_values WHERE availability_status = 'available' AND node_key = 'gppe_uniform_charge_v0'"
        )
        domain_stats = {
            "topt_capture_complete_count": int(query_val(capture_sql)),
            "topt_gppe_available_count": int(query_val(gppe_sql)),
        }
    else:
        tables_count = int(
            query_val(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')"
            )
        )
    db_size_bytes = int(query_val("SELECT pg_database_size(current_database())"))
    return tables_count, db_size_bytes, domain_stats


def _teardown_rehearsal_sandbox(
    container: str, artifact_dir: Path, safe_root: Path, started: bool
) -> None:
    """Tear down temporary container and artifacts with fail-closed checks."""
    print(f"[*] Teardown: removing sandbox container and volumes {container}...")
    cleanup = subprocess.run(
        ["docker", "rm", "-f", "-v", container],
        capture_output=True,
        text=True,
    )
    missing_before_start = (
        not started
        and cleanup.returncode != 0
        and "No such container" in cleanup.stderr
    )
    if missing_before_start:
        inspect = subprocess.run(
            ["docker", "container", "inspect", container],
            capture_output=True,
        )
        missing_before_start = inspect.returncode != 0
    if cleanup.returncode != 0 and not missing_before_start:
        raise RuntimeError(
            f"Could not remove restore sandbox {container} and its volumes: "
            f"{cleanup.stderr.strip()}"
        )
    p_dl = artifact_dir.resolve()
    if not p_dl.is_relative_to(safe_root):
        raise RuntimeError(f"restore download path escaped its root: {p_dl}")
    if p_dl.exists():
        shutil.rmtree(p_dl)
    if missing_before_start:
        print("[+] No sandbox container exists; download directory cleaned.")
    else:
        print("[+] Teardown completed. Container and volumes removed.")


def run_rehearsal(
    *,
    manifest_path: str,
    environment: str = "production",
    service_id: str = "finance_report/postgres",
    database: str | None = None,
    download_dir: str = "/tmp/infra2-backup-restore-rehearsal",
    image: str = "postgres:16-alpine",
    keep_container: bool = False,
) -> dict[str, Any]:
    db = default_database_for_service(service_id) if database is None else database
    if not re.fullmatch(r"^[a-zA-Z0-9_]+$", db):
        raise ValueError(f"Invalid database name: {db!r}")

    safe_name = service_id.replace("/", "-")
    container = f"{safe_name}-restore-rehearsal-{secrets.token_hex(4)}-throwaway"
    download_root = Path(download_dir)
    safe_root = download_root.resolve()
    tmp_root = Path(tempfile.gettempdir()).resolve()
    if not ("rehearsal" in safe_root.name or safe_root.is_relative_to(tmp_root)):
        raise ValueError(f"unsafe download_dir for restore rehearsal: {download_dir}")
    artifact_dir = download_root / container
    bootstrap_user = "postgres"
    start_time = time.time()

    entries = {entry.service_id: entry for entry in load_backup_inventory()}
    if service_id not in entries:
        raise ValueError(f"Unknown backup service: {service_id}")

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if manifest.get("environment") != environment:
        raise ValueError(
            f"Restore manifest environment is {manifest.get('environment')!r}, "
            f"expected {environment!r}"
        )
    artifact = assert_manifest_is_rehearsable(
        entries[service_id],
        manifest,
        now=int(time.time()),
    )
    assert_rehearsal_target(container)

    print(f"[*] Starting sandbox container: {container} (image: {image})...")
    run_cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        container,
        "--network=none",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-e",
        f"POSTGRES_USER={bootstrap_user}",
        "--memory=1g",
        "--cpus=1",
        image,
    ]
    started = False
    try:
        subprocess.run(run_cmd, check=True, capture_output=True)
        started = True
        wait_for_postgres(container, bootstrap_user)
        print("[+] Sandbox database is ready for ingestion.")

        print(f"[*] Materializing artifact from {artifact.get('remote_uri')}...")
        archive_path = materialize_artifact(artifact, artifact_dir)
        print(
            f"[+] Materialized archive: {archive_path} ({archive_path.stat().st_size} bytes)"
        )

        invariants = _build_rehearsal_invariants(service_id, db)
        plan = build_postgres_rehearsal_plan(
            entry=entries[service_id],
            artifact=artifact,
            archive_path=archive_path,
            target_container=container,
            pg_user=bootstrap_user,
            database=db,
            invariant_sql=invariants,
        )

        print(
            f"[*] Restoring into {container} and running {len(invariants)} invariants..."
        )
        run_postgres_restore_rehearsal(plan)
        print("[+] Rehearsal ingestion and base invariants PASSED.")

        tables_count, db_size_bytes, domain_stats = _collect_rehearsal_evidence(
            container=container,
            bootstrap_user=bootstrap_user,
            db=db,
            service_id=service_id,
        )

        elapsed = round(time.time() - start_time, 2)
        return {
            "status": "PASS",
            "service_id": service_id,
            "database": db,
            "artifact_uri": artifact.get("remote_uri"),
            "artifact_sha256": artifact.get("sha256"),
            "archive_size_bytes": archive_path.stat().st_size,
            "restored_db_size_bytes": db_size_bytes,
            "verified_tables_count": tables_count,
            "verified_accounts_count": domain_stats.get("accounts_count"),
            "verified_alembic_version": domain_stats.get("alembic_version"),
            "domain_stats": domain_stats,
            "duration_seconds": elapsed,
            "sandbox_container": container,
            "teardown": not keep_container,
        }

    finally:
        if not keep_container:
            _teardown_rehearsal_sandbox(container, artifact_dir, safe_root, started)
        else:
            print(f"[!] Sandbox container {container} preserved for inspection.")


def _infra2_head_sha() -> str:
    """Return the current infra2 short commit SHA, or '' if unavailable (#2250)."""
    repo_root = Path(__file__).resolve().parents[2]
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _write_rehearsal_status(
    target: Path,
    *,
    environment: str,
    services: list[str],
    passed: list[str],
    failures: list[str],
) -> None:
    """Atomically write world-readable structured rehearsal status JSON (#2250)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.parent.chmod(0o755)
    payload = {
        "schema_version": 1,
        "checked_at_epoch": int(time.time()),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": environment,
        "services": list(services),
        "passed_services": list(passed),
        "failed_services": list(failures),
        "ok": not failures and set(passed) == set(services),
        "infra2_sha": _infra2_head_sha(),
    }
    with tempfile.NamedTemporaryFile(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
        mode="w",
        encoding="utf-8",
        delete=False,
    ) as tmp:
        tmp.write(json.dumps(payload, indent=2) + "\n")
        tmp_path = Path(tmp.name)
    tmp_path.chmod(0o644)
    tmp_path.replace(target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", default=latest_manifest_path("production"))
    parser.add_argument(
        "--environment", choices=("production", "staging"), default="production"
    )
    parser.add_argument("--service-id", default="finance_report/postgres")
    parser.add_argument("--database", default=None)
    parser.add_argument("--keep-container", action="store_true")
    parser.add_argument(
        "--status-file",
        type=Path,
        default=None,
        help="Optional path to write structured restore-rehearsal status JSON.",
    )
    args = parser.parse_args()

    if args.service_id == "all" and args.database:
        parser.error(
            "--database cannot be combined with --service-id all: "
            "each service restores into its own database"
        )

    services = list(ALL_SERVICES) if args.service_id == "all" else [args.service_id]

    # One failing service never stops the others (#618): every service is
    # attempted, and the run exits 1 naming each failure. Otherwise a permanent
    # failure in the first service would silently leave the rest never drilled.
    failures: list[str] = []
    passed: list[str] = []
    for s_id in services:
        print("\n" + "=" * 60)
        print(f"RESTORE REHEARSAL PROOF REPORT ({s_id}):")
        print("=" * 60)
        try:
            report = run_rehearsal(
                manifest_path=args.manifest,
                environment=args.environment,
                service_id=s_id,
                database=args.database,
                keep_container=args.keep_container,
            )
            # Reading and serializing the report belongs inside the guard too:
            # a malformed report would otherwise raise here and abort the run,
            # skipping every remaining service.
            status = report["status"]
            rendered = json.dumps(report, indent=2)
        except Exception as exc:  # noqa: BLE001 - one service must not abort the run
            failures.append(s_id)
            print(f"[!] rehearsal raised: {type(exc).__name__}: {exc}")
            print("RESTORE_PROOF: FAIL")
            continue
        print(rendered)
        print(f"RESTORE_PROOF: {status}")
        if status == "PASS":
            passed.append(s_id)
        else:
            failures.append(s_id)

    status_target: Path | None = args.status_file
    if (
        status_target is None
        and args.environment == "production"
        and args.service_id == "all"
        and (RESTORE_REHEARSAL_STATUS_PATH.parent.is_dir() or HOST_BACKUP_DIR.is_dir())
    ):
        status_target = RESTORE_REHEARSAL_STATUS_PATH
    if status_target is not None:
        _write_rehearsal_status(
            status_target,
            environment=args.environment,
            services=services,
            passed=passed,
            failures=failures,
        )

    if failures:
        print(f"\n[!] restore rehearsal FAILED for: {', '.join(failures)}")
        return 1
    print(f"\n{PASS_SUMMARY_PREFIX}{', '.join(services)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
