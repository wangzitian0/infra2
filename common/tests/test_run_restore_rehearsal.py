"""Unit tests for common/backup/restore_rehearsal_cli.py (CLI: tools/run_restore_rehearsal.py).

Asserts docker command structure, network isolation, invariant thresholds,
teardown safety, and CLI entry point without requiring Docker or a live host.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from common.backup.restore_rehearsal_cli import (
    _build_rehearsal_invariants,
    main,
    run_rehearsal,
    wait_for_postgres,
)


def test_wait_for_postgres_ignores_temporary_init_server() -> None:
    """The image's init server can pass pg_isready before the final server starts."""
    log_reads = 0
    readiness_checks = 0

    def fake_run(cmd, *args, **kwargs):
        nonlocal log_reads, readiness_checks
        result = MagicMock(returncode=0)
        if cmd[:2] == ["docker", "logs"]:
            log_reads += 1
            result.stderr = ""
            result.stdout = (
                "PostgreSQL init process complete; ready for start up."
                if log_reads >= 2
                else "database system is ready to accept connections"
            )
        elif cmd[:2] == ["docker", "exec"]:
            assert log_reads >= 2, "checked readiness against the temporary server"
            readiness_checks += 1
            result.returncode = 0 if readiness_checks >= 2 else 2
        return result

    with (
        patch(
            "common.backup.restore_rehearsal_cli.subprocess.run", side_effect=fake_run
        ),
        patch("common.backup.restore_rehearsal_cli.time.sleep"),
    ):
        wait_for_postgres("infra022-restore-rehearsal", "postgres", timeout=5)

    assert log_reads >= 2
    assert readiness_checks == 2


@pytest.fixture
def mock_manifest_file(tmp_path: Path) -> Path:
    now_ts = int(time.time())
    manifest_data = {
        "schema_version": 1,
        "environment": "production",
        "generated_at": now_ts,
        "verified_at": now_ts,
        "artifacts": [
            {
                "service_id": "finance_report/postgres",
                "created_at": now_ts,
                "size_bytes": 1024,
                "sha256": "0123456789abcdef" * 4,
                "remote_uri": "gdrive-backup:infra2/weekly/20260921T033000Z/finance_report/postgres/dump.sql.gz",
                "method": "pg_dumpall_gz",
            }
        ],
    }
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")
    return manifest_file


def test_rehearsal_rejects_staging_manifest_before_starting_container(
    mock_manifest_file: Path,
) -> None:
    manifest = json.loads(mock_manifest_file.read_text(encoding="utf-8"))
    manifest["environment"] = "staging"
    mock_manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    with patch("subprocess.run") as run_command:
        with pytest.raises(ValueError, match="expected 'production'"):
            run_rehearsal(manifest_path=str(mock_manifest_file))
    run_command.assert_not_called()


def test_run_rehearsal_docker_args_and_invariants(
    tmp_path: Path, mock_manifest_file: Path
) -> None:
    dl_dir = tmp_path / "infra2-backup-restore-rehearsal"
    fake_archive = dl_dir / "dump.sql.gz"
    dl_dir.mkdir(parents=True, exist_ok=True)
    fake_archive.write_bytes(b"dummy sql")

    captured_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, *args, **kwargs):
        captured_cmds.append(cmd)
        mock_res = MagicMock()
        if "psql" in cmd:
            mock_res.stdout = "42\n"
        else:
            mock_res.stdout = "ready\n"
        mock_res.returncode = 0
        return mock_res

    with (
        patch("subprocess.run", side_effect=fake_subprocess_run),
        patch("common.backup.restore_rehearsal_cli.wait_for_postgres"),
        patch(
            "common.backup.restore_rehearsal_cli.materialize_artifact",
            return_value=fake_archive,
        ),
        patch(
            "common.backup.restore_rehearsal_cli.run_postgres_restore_rehearsal"
        ) as mock_restore,
    ):
        report = run_rehearsal(
            manifest_path=str(mock_manifest_file),
            service_id="finance_report/postgres",
            database="finance_report",
            download_dir=str(dl_dir),
            keep_container=False,
        )

        assert report["status"] == "PASS"
        assert report["service_id"] == "finance_report/postgres"
        assert report["teardown"] is True

        # Assert docker run command has network isolation and trust auth
        docker_run_cmds = [
            cmd
            for cmd in captured_cmds
            if len(cmd) > 2 and cmd[0] == "docker" and cmd[1] == "run"
        ]
        assert len(docker_run_cmds) == 1
        run_cmd = docker_run_cmds[0]
        assert "--network=none" in run_cmd
        assert "POSTGRES_HOST_AUTH_METHOD=trust" in " ".join(run_cmd)
        assert "--memory=1g" in run_cmd
        assert "--cpus=1" in run_cmd

        # Assert plan invariants contain enforceable thresholds
        assert mock_restore.call_count == 1
        plan = mock_restore.call_args[0][0]
        assert len(plan.invariant_sql) == 5
        invariants = " ".join(plan.invariant_sql)
        # Thresholds are tuned per service, so assert the property that matters
        # rather than the numbers: every floor must actually be enforceable and
        # above 1, since a `< 1` floor only proves the database is not empty.
        floors = [
            int(m) for m in re.findall(r"< (\d+) THEN RAISE EXCEPTION", invariants)
        ]
        assert len(floors) >= 2
        assert all(floor > 1 for floor in floors), f"tautological floor in {floors}"
        assert "unexpected alembic_version" in invariants
        assert "substring(version_num FROM '^([0-9]{4})')::int >= 62" in invariants
        assert "version_num ~ '^[0-9]{4}_[a-z0-9_]+$'" in invariants
        assert "0065_user_soft_delete" not in invariants

        # Assert container teardown
        rm_cmds = [
            cmd
            for cmd in captured_cmds
            if len(cmd) > 2 and cmd[0] == "docker" and cmd[1] == "rm"
        ]
        assert len(rm_cmds) == 1
        assert "-f" in rm_cmds[0] and "-v" in rm_cmds[0]


def test_failed_sandbox_start_removes_container_and_volume(
    mock_manifest_file: Path,
) -> None:
    commands: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        commands.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(1, cmd)
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        with pytest.raises(subprocess.CalledProcessError):
            run_rehearsal(manifest_path=str(mock_manifest_file))

    assert len([c for c in commands if c[:2] == ["docker", "run"]]) == 1
    cleanup = [c for c in commands if c[:2] == ["docker", "rm"]]
    assert len(cleanup) == 1
    assert "-f" in cleanup[0] and "-v" in cleanup[0]


def test_failed_cleanup_is_reported_even_when_start_fails(
    mock_manifest_file: Path,
) -> None:
    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(1, cmd)
        if cmd[:2] == ["docker", "rm"]:
            return MagicMock(returncode=1, stderr="removal failed")
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="removal failed"):
            run_rehearsal(manifest_path=str(mock_manifest_file))


def test_start_failure_before_container_exists_keeps_original_error(
    mock_manifest_file: Path,
) -> None:
    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(125, cmd)
        if cmd[:2] == ["docker", "rm"]:
            return MagicMock(returncode=1, stderr="No such container")
        if cmd[:3] == ["docker", "container", "inspect"]:
            return MagicMock(returncode=1)
        raise AssertionError(cmd)

    with patch("subprocess.run", side_effect=fake_run):
        with pytest.raises(subprocess.CalledProcessError) as exc:
            run_rehearsal(manifest_path=str(mock_manifest_file))

    assert exc.value.returncode == 125


def test_failed_restore_respects_keep_container(
    tmp_path: Path, mock_manifest_file: Path
) -> None:
    archive = tmp_path / "dump.sql.gz"
    archive.write_bytes(b"dump")
    commands: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        commands.append(cmd)
        return MagicMock(returncode=0)

    with (
        patch("subprocess.run", side_effect=fake_run),
        patch("common.backup.restore_rehearsal_cli.wait_for_postgres"),
        patch(
            "common.backup.restore_rehearsal_cli.materialize_artifact",
            return_value=archive,
        ),
        patch(
            "common.backup.restore_rehearsal_cli.run_postgres_restore_rehearsal",
            side_effect=RuntimeError("restore failed"),
        ),
    ):
        with pytest.raises(RuntimeError, match="restore failed"):
            run_rehearsal(manifest_path=str(mock_manifest_file), keep_container=True)

    assert not any(cmd[:2] == ["docker", "rm"] for cmd in commands)


def test_sequential_runs_use_separate_download_directories(
    tmp_path: Path, mock_manifest_file: Path
) -> None:
    archive = tmp_path / "dump.sql.gz"
    archive.write_bytes(b"dump")
    download_root = tmp_path / "infra2-backup-restore-rehearsal"

    def fake_run(cmd, *args, **kwargs):
        return MagicMock(returncode=0, stdout="42\n")

    with (
        patch("subprocess.run", side_effect=fake_run),
        patch("common.backup.restore_rehearsal_cli.wait_for_postgres"),
        patch(
            "common.backup.restore_rehearsal_cli.materialize_artifact",
            return_value=archive,
        ) as materialize,
        patch("common.backup.restore_rehearsal_cli.run_postgres_restore_rehearsal"),
    ):
        for _ in range(2):
            run_rehearsal(
                manifest_path=str(mock_manifest_file),
                download_dir=str(download_root),
            )

    directories = [call.args[1] for call in materialize.call_args_list]
    assert len(directories) == 2
    assert directories[0] != directories[1]
    assert all(path.parent == download_root for path in directories)


def test_teardown_safety_guard_rejects_arbitrary_path(
    tmp_path: Path, mock_manifest_file: Path
) -> None:
    unsafe_dir = Path("/etc/cron.d")  # should never be wiped
    with (
        patch("subprocess.run") as run_command,
        patch("shutil.rmtree") as mock_rmtree,
    ):
        with pytest.raises(ValueError, match="unsafe download_dir"):
            run_rehearsal(
                manifest_path=str(mock_manifest_file),
                service_id="finance_report/postgres",
                database="finance_report",
                download_dir=str(unsafe_dir),
                keep_container=False,
            )
        run_command.assert_not_called()
        mock_rmtree.assert_not_called()


def test_main_cli_success(
    mock_manifest_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_report = {
        "status": "PASS",
        "service_id": "finance_report/postgres",
        "database": "finance_report",
        "duration_seconds": 1.2,
    }
    with (
        patch(
            "common.backup.restore_rehearsal_cli.run_rehearsal",
            return_value=fake_report,
        ),
        patch(
            "sys.argv",
            ["run_restore_rehearsal.py", "--manifest", str(mock_manifest_file)],
        ),
    ):
        exit_code = main()
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "RESTORE_PROOF: PASS" in captured.out


def test_cron_invocation_starts_in_a_fresh_interpreter() -> None:
    """The VPS cron runs this file with ``PYTHONPATH=.`` from the repo root (#892).

    The repo's top-level ``platform/`` package then shadows the stdlib module, and
    on Linux ``uuid`` calls ``platform.system()`` at import time. pytest has already
    loaded the real ``platform`` in this process, so only a fresh interpreter shows
    the crash; it is Linux-only because CPython skips that import on darwin/win32.
    The cron sets no PYTHONSAFEPATH, so the CI job's value is dropped here.
    """
    repo_root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    result = subprocess.run(
        [
            sys.executable,
            "tools/run_restore_rehearsal.py",
            "--service-id",
            "all",
            "--help",
        ],
        cwd=repo_root,
        env={**env, "PYTHONPATH": "."},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "--service-id" in result.stdout


def test_run_restore_rehearsal_rejects_unsafe_database_name() -> None:
    from common.backup.restore_rehearsal_cli import run_rehearsal

    with pytest.raises(ValueError, match="Invalid database name"):
        run_rehearsal(
            manifest_path="/dummy/manifest.json",
            service_id="finance_report/postgres",
            database="finance_report'; DROP TABLE accounts; --",
        )

    with pytest.raises(ValueError, match="Invalid database name: ''"):
        run_rehearsal(
            manifest_path="/dummy/manifest.json",
            service_id="finance_report/postgres",
            database="",
        )


def test_rehearsal_all_attempts_every_service_when_one_fails(
    monkeypatch, capsys
) -> None:
    """One failing service never stops the others (#618)."""
    import common.backup.restore_rehearsal_cli as rrr

    attempted: list[str] = []

    def fake_run_rehearsal(
        *, manifest_path, environment, service_id, database, keep_container
    ):
        assert environment == "production"
        assert manifest_path == "/data/backups/infra2/production-manifest.json"
        attempted.append(service_id)
        if service_id == "finance_report/postgres":
            raise RuntimeError("sandbox container failed to become ready")
        return {"status": "PASS", "service_id": service_id}

    monkeypatch.setattr(rrr, "run_rehearsal", fake_run_rehearsal)
    monkeypatch.setattr("sys.argv", ["run_restore_rehearsal", "--service-id", "all"])

    rc = rrr.main()

    assert attempted == ["finance_report/postgres", "truealpha/postgres"]
    assert rc == 1
    out = capsys.readouterr().out
    assert "finance_report/postgres" in out
    assert "RESTORE_PROOF: FAIL" in out
    assert "RESTORE_PROOF: PASS" in out


def test_rehearsal_all_survives_a_malformed_report(monkeypatch, capsys) -> None:
    """A report missing 'status' must not abort the services that follow it."""
    import common.backup.restore_rehearsal_cli as rrr

    attempted: list[str] = []

    def fake_run_rehearsal(
        *, manifest_path, environment, service_id, database, keep_container
    ):
        assert environment == "production"
        assert manifest_path == "/data/backups/infra2/production-manifest.json"
        attempted.append(service_id)
        if service_id == "finance_report/postgres":
            return {"service_id": service_id}  # no "status" key
        return {"status": "PASS", "service_id": service_id}

    monkeypatch.setattr(rrr, "run_rehearsal", fake_run_rehearsal)
    monkeypatch.setattr("sys.argv", ["run_restore_rehearsal", "--service-id", "all"])

    rc = rrr.main()

    assert attempted == ["finance_report/postgres", "truealpha/postgres"]
    assert rc == 1
    assert "KeyError" in capsys.readouterr().out


def test_finance_report_alembic_invariant_uses_monotonic_floor() -> None:
    """Verify finance_report alembic invariant enforces monotonic floor >= 62."""
    invariants = " ".join(
        _build_rehearsal_invariants("finance_report/postgres", "finance_report")
    )
    assert "substring(version_num FROM '^([0-9]{4})')::int >= 62" in invariants
    assert "0065_user_soft_delete" not in invariants


def test_default_fallback_rehearsal_invariants_pass_restore_scalar_check(
    tmp_path: Path,
) -> None:
    """#1393: fallback rehearsal invariants exclude non-boolean SELECT queries."""
    import gzip

    from common.backup.rehearsal import (
        RestoreRehearsalPlan,
        run_postgres_restore_rehearsal,
    )

    invariants = _build_rehearsal_invariants("platform/postgres", "postgres")
    assert "SELECT current_database()" not in invariants
    select_invariants = tuple(
        sql for sql in invariants if sql.strip().upper().startswith("SELECT")
    )
    assert select_invariants == ("SELECT 1",)

    dump_file = tmp_path / "dump.sql.gz"
    with gzip.open(dump_file, "wb") as handle:
        handle.write(b"SELECT 1;\n")

    class _Stdin:
        def write(self, _data: bytes) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    class _Proc:
        def __init__(self) -> None:
            self.stdin = _Stdin()

        def wait(self) -> int:
            return 0

    class _Result:
        returncode = 0
        stdout = "1\n"
        stderr = ""

    plan = RestoreRehearsalPlan(
        service_id="platform/postgres",
        source_uri="r2:infra2/platform/postgres/dump.sql.gz",
        archive_path=dump_file,
        target_container="platform-postgres-restore-rehearsal",
        pg_user="postgres",
        database="postgres",
        invariant_sql=invariants,
    )
    res = run_postgres_restore_rehearsal(
        plan,
        popen=lambda _cmd, stdin=None: _Proc(),
        runner=lambda _cmd, **_kwargs: _Result(),
    )
    assert res["status"] == "pass"
    assert res["invariants_checked"] == len(invariants)


def test_truealpha_rehearsal_invariants_support_slice3_and_slice4_relations() -> None:
    """Restore invariants prefer ops.capture_status and fall back to legacy relations."""
    invariants = " ".join(
        _build_rehearsal_invariants("truealpha/postgres", "truealpha")
    )
    ops_check = "IF to_regclass('ops.capture_status') IS NOT NULL"
    mart_check = "ELSIF to_regclass('mart.capture_status') IS NOT NULL"
    legacy_select = "FROM mart.topt_capture_status WHERE complete = true"
    assert ops_check in invariants
    assert "FROM ops.capture_status WHERE complete = true" in invariants
    assert mart_check in invariants
    assert "FROM mart.capture_status WHERE complete = true" in invariants
    assert legacy_select in invariants
    assert (
        invariants.index(ops_check)
        < invariants.index(mart_check)
        < invariants.index(legacy_select)
    )
    assert "to_regclass('mart.topt_gppe_results') IS NOT NULL" in invariants
    assert "FROM mart.topt_gppe_results" in invariants
    assert (
        "FROM mart.metric_node_values WHERE availability_status = 'available' AND node_key = 'gppe_uniform_charge_v0'"
        in invariants
    )
    assert "cnt < 80" in invariants
    assert "cnt < 1400" in invariants


def test_truealpha_collect_rehearsal_evidence_switches_on_regclass() -> None:
    """Evidence collection prefers ops.capture_status and falls back to mart views/tables."""
    from common.backup.restore_rehearsal_cli import _collect_rehearsal_evidence

    seen_ops: list[str] = []

    def fake_run_ops(cmd, *args, **kwargs):
        sql = cmd[-1]
        seen_ops.append(sql)
        result = MagicMock(returncode=0)
        if "information_schema.tables" in sql:
            result.stdout = "82\n"
        elif "to_regclass('ops.capture_status')" in sql:
            result.stdout = "t\n"
        elif "FROM ops.capture_status" in sql:
            result.stdout = "725\n"
        elif "to_regclass('mart.topt_gppe_results')" in sql:
            result.stdout = "f\n"
        elif "FROM mart.metric_node_values" in sql:
            result.stdout = "2050\n"
        elif "pg_database_size" in sql:
            result.stdout = "123456\n"
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return result

    with patch(
        "common.backup.restore_rehearsal_cli.subprocess.run",
        side_effect=fake_run_ops,
    ):
        tables_o, size_o, stats_o = _collect_rehearsal_evidence(
            "ta-rehearsal", "postgres", "truealpha", "truealpha/postgres"
        )

    assert tables_o == 82
    assert size_o == 123456
    assert stats_o == {
        "topt_capture_complete_count": 725,
        "topt_gppe_available_count": 2050,
    }
    assert any("FROM ops.capture_status" in s for s in seen_ops)
    assert not any("mart.capture_status" in s for s in seen_ops)

    seen_post: list[str] = []

    def fake_run_post_slice4(cmd, *args, **kwargs):
        sql = cmd[-1]
        seen_post.append(sql)
        result = MagicMock(returncode=0)
        if "information_schema.tables" in sql:
            result.stdout = "82\n"
        elif "to_regclass('ops.capture_status')" in sql:
            result.stdout = "f\n"
        elif "to_regclass('mart.capture_status')" in sql:
            result.stdout = "t\n"
        elif "FROM mart.capture_status" in sql:
            result.stdout = "711\n"
        elif "to_regclass('mart.topt_gppe_results')" in sql:
            result.stdout = "f\n"
        elif "FROM mart.metric_node_values" in sql:
            result.stdout = "1999\n"
        elif "pg_database_size" in sql:
            result.stdout = "123456\n"
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return result

    with patch(
        "common.backup.restore_rehearsal_cli.subprocess.run",
        side_effect=fake_run_post_slice4,
    ):
        tables, size_bytes, stats = _collect_rehearsal_evidence(
            "ta-rehearsal", "postgres", "truealpha", "truealpha/postgres"
        )

    assert tables == 82
    assert size_bytes == 123456
    assert stats == {
        "topt_capture_complete_count": 711,
        "topt_gppe_available_count": 1999,
    }
    assert any("FROM mart.capture_status" in s for s in seen_post)
    assert any(
        "FROM mart.metric_node_values" in s and "gppe_uniform_charge_v0" in s
        for s in seen_post
    )

    seen_legacy: list[str] = []

    def fake_run_legacy(cmd, *args, **kwargs):
        sql = cmd[-1]
        seen_legacy.append(sql)
        result = MagicMock(returncode=0)
        if "information_schema.tables" in sql:
            result.stdout = "90\n"
        elif "to_regclass('ops.capture_status')" in sql:
            result.stdout = "f\n"
        elif "to_regclass('mart.capture_status')" in sql:
            result.stdout = "f\n"
        elif "FROM mart.topt_capture_status" in sql:
            result.stdout = "650\n"
        elif "to_regclass('mart.topt_gppe_results')" in sql:
            result.stdout = "t\n"
        elif "FROM mart.topt_gppe_results" in sql:
            result.stdout = "7488\n"
        elif "pg_database_size" in sql:
            result.stdout = "654321\n"
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return result

    with patch(
        "common.backup.restore_rehearsal_cli.subprocess.run",
        side_effect=fake_run_legacy,
    ):
        tables_l, size_l, stats_l = _collect_rehearsal_evidence(
            "ta-rehearsal", "postgres", "truealpha", "truealpha/postgres"
        )

    assert tables_l == 90
    assert size_l == 654321
    assert stats_l == {
        "topt_capture_complete_count": 650,
        "topt_gppe_available_count": 7488,
    }
    assert any("FROM mart.topt_capture_status" in s for s in seen_legacy)
    assert any("FROM mart.topt_gppe_results" in s for s in seen_legacy)


def test_main_writes_atomic_status_file_on_pass(tmp_path: Path) -> None:
    import common.backup.restore_rehearsal_cli as rrr

    status_file = tmp_path / "restore-rehearsal-latest.json"
    with (
        patch.object(rrr, "run_rehearsal", return_value={"status": "PASS"}),
        patch.object(
            sys,
            "argv",
            [
                "run_restore_rehearsal",
                "--service-id",
                "all",
                "--status-file",
                str(status_file),
            ],
        ),
    ):
        rc = rrr.main()

    assert rc == 0
    assert (status_file.stat().st_mode & 0o777) == 0o644
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["environment"] == "production"
    assert data["passed_services"] == ["finance_report/postgres", "truealpha/postgres"]
    assert data["failed_services"] == []
    assert isinstance(data["checked_at_epoch"], int)
    assert isinstance(data["infra2_sha"], str)


def test_main_writes_failed_status_file_when_one_service_fails(tmp_path: Path) -> None:
    import common.backup.restore_rehearsal_cli as rrr

    status_file = tmp_path / "restore-rehearsal-latest.json"

    def fake_rehearsal(**kwargs):
        return {
            "status": (
                "FAIL" if kwargs["service_id"] == "finance_report/postgres" else "PASS"
            )
        }

    with (
        patch.object(rrr, "run_rehearsal", side_effect=fake_rehearsal),
        patch.object(
            sys,
            "argv",
            [
                "run_restore_rehearsal",
                "--service-id",
                "all",
                "--status-file",
                str(status_file),
            ],
        ),
    ):
        rc = rrr.main()

    assert rc == 1
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["ok"] is False
    assert data["failed_services"] == ["finance_report/postgres"]
    assert data["passed_services"] == ["truealpha/postgres"]


def test_main_default_status_file_only_written_for_production_all(
    tmp_path: Path,
) -> None:
    import common.backup.restore_rehearsal_cli as rrr

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    default_status = tmp_path / "infra2-status" / "restore-rehearsal-latest.json"
    with (
        patch.object(rrr, "HOST_BACKUP_DIR", backup_dir),
        patch.object(rrr, "RESTORE_REHEARSAL_STATUS_PATH", default_status),
        patch.object(rrr, "run_rehearsal", return_value={"status": "PASS"}),
        patch.object(
            sys,
            "argv",
            [
                "run_restore_rehearsal",
                "--environment",
                "staging",
                "--service-id",
                "all",
            ],
        ),
    ):
        assert rrr.main() == 0
        assert not default_status.exists()

    with (
        patch.object(rrr, "HOST_BACKUP_DIR", backup_dir),
        patch.object(rrr, "RESTORE_REHEARSAL_STATUS_PATH", default_status),
        patch.object(rrr, "run_rehearsal", return_value={"status": "PASS"}),
        patch.object(
            sys,
            "argv",
            [
                "run_restore_rehearsal",
                "--environment",
                "production",
                "--service-id",
                "all",
            ],
        ),
    ):
        assert rrr.main() == 0
        assert default_status.is_file()
        assert (default_status.parent.stat().st_mode & 0o777) == 0o755
        assert json.loads(default_status.read_text(encoding="utf-8"))["ok"] is True
