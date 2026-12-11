"""#895: the out-of-band watchdog's backup-freshness and restore-rehearsal checks.

Every red case here is a way the weekly backup or rehearsal has failed silently
before (#618 aborted runs, a Staging run overwriting the only pointer, the #892
rehearsal cron that had never run), so each must turn its signal red. A
rehearsal whose cron is newer than a whole bound is not yet due, though (#926).
The watchdog's real remote commands run under a local `sh` against temp files, so a
wrong path, a broken pipeline or an undecodable byte fails here, not on the host.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import common.backup.verification as verification
import common.observability.out_of_band_watchdog as watchdog
from common.backup.verification import load_backup_inventory
from common.backup import restore_rehearsal_cli as run_restore_rehearsal

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 9, 28, 2, 17, tzinfo=UTC)
NOW_TS = int(NOW.timestamp())
CONFIG = watchdog.SshConfig(host="vps", user="root", port=22, key_path="/k")
PASS_LINE = run_restore_rehearsal.PASS_SUMMARY_PREFIX + ", ".join(
    run_restore_rehearsal.ALL_SERVICES
)
PASS_LOG = f"RESTORE_PROOF: PASS\n\n{PASS_LINE}\n"
PRODUCTION, STAGING = "infra2-backup-production", "infra2-backup-staging"
REHEARSAL = watchdog.RESTORE_REHEARSAL_CHECK
BACKUP_SIGNALS = {name for name, _ in watchdog.BACKUP_CHECKS} | {REHEARSAL}
SSH_NOISE = (
    "Warning: Permanently added '203.0.113.9' (ED25519) to the list of known hosts."
)


def _manifest(environment: str, *, drop=(), stale=(), created_at=None) -> dict:
    artifacts = []
    for entry in load_backup_inventory(environment=environment):
        if entry.service_id in drop:
            continue
        age_hours = entry.rpo_hours + 1 if entry.service_id in stale else 24
        artifacts.append(
            {
                "service_id": entry.service_id,
                "created_at": created_at or NOW_TS - age_hours * 3600,
                "size_bytes": 10,
                "sha256": "a" * 64,
                "remote_uri": f"{entry.remote}:infra2/weekly/{environment}/"
                f"20260927T033001Z/{entry.service_id}/archive.gz",
            }
        )
    return {"schema_version": 1, "environment": environment, "artifacts": artifacts}


def _crontab(log: str) -> str:
    """Root's crontab as installed on the host (#892), plus a job with an env var."""
    return (
        "30 3 * * 0 BACKUP_REMOTE=gdrive-backup:infra2 "
        "/usr/local/sbin/infra2-host-backup.sh >> /var/log/infra2-backup.log 2>&1\n"
        "# Infra2 weekly sandboxed backup restore rehearsal (Sundays 04:15 UTC)\n"
        "15 4 * * 0 cd /opt/infra2 && git pull -q origin main && PYTHONPATH=. "
        f"python3 tools/run_restore_rehearsal.py --service-id all >> {log} 2>&1\n"
    )


class Host:
    """The VPS stand-in: manifests, the rehearsal log and its crontab as real files."""

    def __init__(self, root: Path):
        self.root = root

    def manifest_path(self, environment: str) -> Path:
        return self.root / f"{environment}-manifest.json"

    def write_manifest(self, environment: str, content) -> None:
        if isinstance(content, dict):
            content = json.dumps(content)
        if isinstance(content, str):
            content = content.encode()
        self.manifest_path(environment).write_bytes(content)

    def write_rehearsal(self, text: str, *, age_hours: float) -> None:
        log = self.root / "rehearsal.log"
        log.write_text(text)
        mtime = NOW_TS - age_hours * 3600
        os.utime(log, (mtime, mtime))

    def write_crontab(self, text: str, *, age_hours: float) -> None:
        crontab = self.root / "crontab"
        crontab.write_text(text)
        mtime = NOW_TS - age_hours * 3600
        os.utime(crontab, (mtime, mtime))

    def never_rehearsed(self, *, crontab_age_hours: float) -> Host:
        """No log yet; the rehearsal cron was written `crontab_age_hours` ago."""
        (self.root / "rehearsal.log").unlink()
        self.write_crontab(
            _crontab(str(self.root / "rehearsal.log")), age_hours=crontab_age_hours
        )
        return self

    def healthy(self) -> Host:
        for environment in ("production", "staging"):
            self.write_manifest(environment, _manifest(environment))
        self.write_rehearsal(PASS_LOG, age_hours=22)
        self.write_crontab(_crontab(str(self.root / "rehearsal.log")), age_hours=400)
        return self

    def results(self) -> dict[str, watchdog.CheckResult]:
        results = watchdog.run_backup_checks(CONFIG, now=NOW)
        return {result.name: result for result in results}


@pytest.fixture
def host(tmp_path, monkeypatch) -> Host:
    stand_in = Host(tmp_path)
    monkeypatch.setattr(
        verification,
        "latest_manifest_path",
        lambda env: str(stand_in.manifest_path(env)),
    )
    monkeypatch.setattr(
        watchdog, "RESTORE_REHEARSAL_LOG", str(tmp_path / "rehearsal.log")
    )
    monkeypatch.setattr(
        watchdog, "RESTORE_REHEARSAL_CRONTAB", str(tmp_path / "crontab")
    )
    # The exact remote command string, run by a real shell instead of over ssh.
    monkeypatch.setattr(
        watchdog, "_ssh_argv", lambda _config, command: ["sh", "-c", command]
    )
    return stand_in


def test_a_healthy_host_is_green_for_every_backup_signal(host) -> None:
    results = host.healthy().results()

    assert set(results) == BACKUP_SIGNALS
    assert all(result.ok for result in results.values()), results
    total = len(load_backup_inventory())
    staging_total = len(load_backup_inventory(environment="staging"))
    assert f"{total}/{total} artifacts" in results[PRODUCTION].detail
    assert f"{staging_total}/{staging_total} artifacts" in results[STAGING].detail
    assert results[REHEARSAL].detail == f"{PASS_LINE} (22.0h ago)"


def test_a_missing_manifest_is_red(host) -> None:
    host.healthy().manifest_path("staging").unlink()

    results = host.results()

    assert not results[STAGING].ok
    assert results[STAGING].detail.startswith("no staging manifest at ")
    assert results[PRODUCTION].ok


def test_a_staging_manifest_behind_the_production_pointer_is_red(host) -> None:
    host.healthy().write_manifest("production", _manifest("staging"))

    result = host.results()[PRODUCTION]

    assert not result.ok
    assert "environment 'staging'" in result.detail


def test_a_missing_or_stale_service_is_red_and_named(host) -> None:
    host.healthy().write_manifest(
        "production",
        _manifest("production", drop=["platform/s3"], stale=["truealpha/postgres"]),
    )

    detail = host.results()[PRODUCTION].detail

    assert "platform/s3: backup artifact is missing" in detail
    assert "truealpha/postgres: backup artifact is stale" in detail
    assert detail.startswith(f"2/{len(load_backup_inventory())} artifacts failed")


def test_the_failing_artifacts_are_structured_units_not_parsed_prose(host) -> None:
    """#962: the page dedup's identity of the aggregated backup check is which
    artifacts fail and how, taken from the verifier's own structure."""
    inventory_size = len(load_backup_inventory())
    host.healthy().write_manifest(
        "production",
        _manifest("production", drop=["platform/s3"], stale=["truealpha/postgres"]),
    )

    result = host.results()[PRODUCTION]

    assert result.units == (
        "platform/s3:P1:backup artifact is missing from manifest",
        "truealpha/postgres:P1:backup artifact is stale",
    )
    assert (
        f"2/{inventory_size} artifacts failed" in result.detail
    )  # the count stays prose


def test_the_units_ignore_ages_and_sizes_but_not_which_artifact_or_how(host) -> None:
    def units(**manifest_kwargs) -> tuple[str, ...]:
        host.healthy().write_manifest(
            "production", _manifest("production", **manifest_kwargs)
        )
        return host.results()[PRODUCTION].units

    stale = units(stale=["truealpha/postgres"])
    # the same artifact is older tomorrow: the reading moves, the unit does not
    manifest = _manifest("production", stale=["truealpha/postgres"])
    for artifact in manifest["artifacts"]:
        if artifact["service_id"] == "truealpha/postgres":
            artifact["created_at"] -= 40 * 3600
            artifact["size_bytes"] = 99999
    host.write_manifest("production", manifest)
    older = host.results()[PRODUCTION]

    assert older.units == stale
    assert older.detail != host.healthy().results()[PRODUCTION].detail
    # a second artifact, a different one, or the same one failing another way differ
    assert units(stale=["truealpha/postgres", "platform/s3"]) != stale
    assert units(stale=["platform/s3"]) != stale
    assert units(drop=["truealpha/postgres"]) != stale


def test_every_manifest_level_failure_has_its_own_mode_token(host) -> None:
    host.healthy().manifest_path("production").unlink()
    missing = host.results()[PRODUCTION].units
    host.write_manifest("production", "{not json")
    not_json = host.results()[PRODUCTION].units
    host.write_manifest("production", _manifest("staging"))
    wrong_environment = host.results()[PRODUCTION].units

    assert [missing, not_json, wrong_environment] == [
        ("manifest:missing",),
        ("manifest:not-json",),
        ("manifest:wrong-environment",),
    ]


def test_a_future_timestamp_is_red_not_fresh(host) -> None:
    """Clock skew or milliseconds in a seconds field must not read as fresh."""
    host.healthy().write_manifest(
        "production", _manifest("production", created_at=NOW_TS * 1000)
    )
    host.write_rehearsal(PASS_LOG, age_hours=-30 * 24)

    results = host.results()

    assert not results[PRODUCTION].ok
    assert "backup artifact timestamp is in the future" in results[PRODUCTION].detail
    assert not results[REHEARSAL].ok
    assert "720.0h in the future" in results[REHEARSAL].detail


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"{trunc", "is not JSON"),
        (b"\xff\xfe{", "is not JSON"),
        (b"[]", "is not a JSON object"),
        (
            json.dumps({"environment": "production", "artifacts": None}),
            "backup check raised TypeError",
        ),
    ],
    ids=["truncated", "not-utf8", "array", "null-artifacts"],
)
def test_a_malformed_manifest_is_red_not_a_crash(host, content, expected) -> None:
    host.healthy().write_manifest("production", content)

    results = host.results()

    assert not results[PRODUCTION].ok
    assert expected in results[PRODUCTION].detail
    assert results[STAGING].ok and results[REHEARSAL].ok


def test_a_malformed_manifest_does_not_end_the_watchdog_run(
    host, monkeypatch, capsys
) -> None:
    """main() must still report and page for every other check."""
    host.healthy().write_manifest(
        "production", '{"environment": "production", "artifacts": null}'
    )
    for name in (
        "run_http_checks",
        "run_worker_status_check",
        "run_dokploy_status_check",
        "run_estate_scheduler_liveness_check",
        "run_scheduled_job_start_check",
    ):
        monkeypatch.setattr(watchdog, name, lambda *_args, **_kwargs: [])
    monkeypatch.setattr(watchdog, "run_ssh_checks", lambda _config, _targets: [])
    env = {
        "WATCHDOG_DRY_RUN": "1",
        "INFRA2_WATCHDOG_SSH_HOST": "vps",
        "INFRA2_WATCHDOG_SSH_USER": "root",
        "INFRA2_WATCHDOG_SSH_KEY_PATH": "/k",
    }
    with patch.object(watchdog, "datetime") as fake_datetime:
        fake_datetime.now.return_value = NOW

        assert watchdog.main(env) == 1

    out = capsys.readouterr().out
    assert f"FAIL {PRODUCTION}: backup check raised TypeError" in out
    assert f"OK {STAGING}" in out


def test_an_ssh_transport_failure_is_not_reported_as_a_missing_file() -> None:
    def unreachable(_command):
        refused = "ssh: connect to host vps port 22: Connection refused"
        return 255, "", f"{SSH_NOISE}\n{refused}"

    results = {
        result.name: result
        for result in watchdog.run_backup_checks(CONFIG, now=NOW, capture=unreachable)
    }

    for name in BACKUP_SIGNALS:
        assert not results[name].ok
        assert results[name].detail.startswith("could not reach the host")
        assert results[name].detail.endswith("Connection refused")
        assert "203.0.113.9" not in results[name].detail


def test_an_empty_inventory_is_red_not_zero_of_zero(host, monkeypatch) -> None:
    host.healthy()
    monkeypatch.setattr(verification, "load_backup_inventory", lambda: [])

    results = host.results()

    for name, _ in watchdog.BACKUP_CHECKS:
        assert not results[name].ok
        assert results[name].detail == "backup inventory is empty"


@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("No module named 'yaml'"),
        ValueError("duplicate backup inventory id 'platform/redis'"),
        AttributeError("module 'platform' has no attribute 'system'"),
    ],
    ids=["no-pyyaml", "bad-inventory", "shadowed-stdlib"],
)
def test_a_broken_verifier_is_red_for_every_signal_not_a_crash(
    host, monkeypatch, error
) -> None:
    def broken():
        raise error

    host.healthy()
    monkeypatch.setattr(verification, "load_backup_inventory", broken)

    results = host.results()

    assert set(results) == BACKUP_SIGNALS
    for result in results.values():
        assert not result.ok
        assert result.failure_domain == "configuration"
        assert f"backup verifier unavailable: {type(error).__name__}" in result.detail


def test_missing_ssh_config_is_red_for_every_signal() -> None:
    results = watchdog.run_backup_checks(None, now=NOW)

    assert {result.name for result in results} == BACKUP_SIGNALS
    assert not any(result.ok for result in results)


@pytest.mark.parametrize(
    ("log", "age_hours", "expected"),
    [
        (None, 0, "has never run"),
        ("Traceback (most recent call last):\nAttributeError: x\n", 1, "did not pass"),
        ("[!] restore rehearsal FAILED for: truealpha/postgres\n", 1, "did not pass"),
        (
            run_restore_rehearsal.PASS_SUMMARY_PREFIX + "finance_report/postgres\n",
            1,
            "did not pass",
        ),
        ("", 1, "did not pass"),
        (PASS_LOG, 181, "181.0h ago (bound 180h)"),
    ],
    ids=["never-ran", "crashed", "failed", "partial", "empty", "stale"],
)
def test_a_rehearsal_that_did_not_prove_every_restore_is_red(
    host, log, age_hours, expected
) -> None:
    host.healthy()
    if log is None:
        (host.root / "rehearsal.log").unlink()
    else:
        host.write_rehearsal(log, age_hours=age_hours)

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert expected in result.detail


def test_a_rehearsal_cron_younger_than_the_bound_is_not_yet_due(host) -> None:
    """#926: the cron went in on Monday; the watchdog paged "never run" on Friday.

    Root's crontab was written 2026-09-21 10:19:06Z, after that Sunday's 04:15
    slot, and the red run came 88.3h later: no slot had passed yet.
    """
    host.healthy().never_rehearsed(crontab_age_hours=88.3)

    result = host.results()[REHEARSAL]

    assert result.ok, result.detail
    assert result.detail.startswith("first rehearsal not yet due: no log yet")
    assert "last written 88.3h ago (bound 180h)" in result.detail


def test_a_rehearsal_cron_older_than_the_bound_without_a_log_has_never_run(
    host,
) -> None:
    host.healthy().never_rehearsed(crontab_age_hours=181)

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert "last written 181.0h ago (bound 180h)" in result.detail
    assert result.detail.endswith("so the weekly restore rehearsal has never run")


@pytest.mark.parametrize(
    "crontab",
    [
        "30 3 * * 0 /usr/local/sbin/infra2-host-backup.sh\n",
        "#15 4 * * 0 python3 tools/run_restore_rehearsal.py >> {log} 2>&1\n",
        "   # 15 4 * * 0 python3 tools/run_restore_rehearsal.py >> {log} 2>&1\n",
        "",
    ],
    ids=["other-jobs-only", "commented-out", "indented-comment", "empty"],
)
def test_no_log_and_no_cron_writing_it_is_not_scheduled(host, crontab) -> None:
    host.healthy().never_rehearsed(crontab_age_hours=1)
    host.write_crontab(crontab.format(log=host.root / "rehearsal.log"), age_hours=1)

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert result.detail.endswith("so the weekly restore rehearsal is not scheduled")


def test_the_not_scheduled_detail_never_echoes_the_crontab(host) -> None:
    host.healthy().never_rehearsed(crontab_age_hours=1)
    host.write_crontab(_crontab("/var/log/elsewhere.log"), age_hours=1)

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert "gdrive-backup" not in result.detail
    assert "run_restore_rehearsal" not in result.detail


def test_no_log_and_an_unreadable_crontab_is_red(host) -> None:
    host.healthy().never_rehearsed(crontab_age_hours=1)
    (host.root / "crontab").unlink()

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert "crontab is unreadable" in result.detail


def test_no_log_and_a_future_crontab_mtime_is_red(host) -> None:
    host.healthy().never_rehearsed(crontab_age_hours=-2)

    result = host.results()[REHEARSAL]

    assert not result.ok
    assert "mtime is 2.0h in the future (clock skew?)" in result.detail


def test_an_ssh_failure_reading_the_crontab_is_not_reported_as_not_due() -> None:
    def log_missing_then_unreachable(command):
        if "crontab" in command:
            return 255, "", f"{SSH_NOISE}\nssh: connect to host vps port 22: timed out"
        if "rehearsal" in command:
            return 1, "", "date: rehearsal.log: No such file or directory"
        return 0, json.dumps(_manifest("production")), ""

    results = {
        result.name: result
        for result in watchdog.run_backup_checks(
            CONFIG, now=NOW, capture=log_missing_then_unreachable
        )
    }

    assert not results[REHEARSAL].ok
    assert "could not reach the host to read" in results[REHEARSAL].detail
    assert results[REHEARSAL].detail.endswith("timed out")


def _rehearsal_output(capsys, statuses: dict[str, str]) -> str:
    def fake_run_rehearsal(*, service_id, **_kwargs):
        return {"status": statuses[service_id], "service_id": service_id}

    argv = ["run_restore_rehearsal.py", "--service-id", "all"]
    with (
        patch.object(run_restore_rehearsal, "run_rehearsal", fake_run_rehearsal),
        patch.object(sys, "argv", argv),
    ):
        run_restore_rehearsal.main()
    return capsys.readouterr().out


def test_the_rehearsal_tools_own_output_is_the_contract(host, capsys) -> None:
    """The watchdog parses what run_restore_rehearsal.main() actually prints."""
    everything = dict.fromkeys(run_restore_rehearsal.ALL_SERVICES, "PASS")
    passed = _rehearsal_output(capsys, everything)
    failed = _rehearsal_output(capsys, {**everything, "truealpha/postgres": "FAIL"})

    host.healthy().write_rehearsal(passed, age_hours=1)
    assert host.results()[REHEARSAL].ok
    host.write_rehearsal(failed, age_hours=1)
    assert not host.results()[REHEARSAL].ok


def test_severity_and_runbook_route_backup_failures() -> None:
    assert watchdog._severity_for(PRODUCTION, "backup") == "P1"
    assert watchdog._severity_for(STAGING, "backup") == "P2"
    assert watchdog._severity_for(REHEARSAL, "restore-rehearsal") == "P1"
    headings = {
        re.sub(r"[^\w\- ]", "", line.lstrip("#").strip().lower()).replace(" ", "-")
        for line in (ROOT / "docs/ssot/ops.recovery.md").read_text().splitlines()
        if line.startswith("#")
    }
    for domain in ("backup", "restore-rehearsal"):
        url = watchdog._runbook_url_for_failure(domain)
        assert url.split("#", 1)[1] in headings, url


def test_the_watchdog_job_installs_what_the_backup_checks_import() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/watchdog.yml").read_text(encoding="utf-8")
    )
    [job] = [
        job
        for job in workflow["jobs"].values()
        if any(
            step.get("run", "").strip() == "python tools/out_of_band_watchdog.py"
            for step in job.get("steps", [])
        )
    ]
    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    if "uv sync" in runs:
        sync_lines = [line.strip() for line in runs.splitlines() if "uv sync" in line]
        assert sync_lines and all("--locked" in line for line in sync_lines)
        return
    installs = " ".join(
        step["run"] for step in job["steps"] if "pip install" in step.get("run", "")
    )
    tokens = installs.split()
    assert "PyYAML" in tokens or "." in tokens


#: Top-level modules the watchdog job's `pip install httpx python-dotenv rich PyYAML`
#: provides (measured in a clean Python 3.11 venv); anything else in site-packages
#: exists only in the test venv.
JOB_INSTALLED = {
    "_yaml",
    "anyio",
    "certifi",
    "dotenv",
    "h11",
    "httpcore",
    "httpx",
    "idna",
    "infra2_sdk",
    "markdown_it",
    "mdurl",
    "pygments",
    "rich",
    "typing_extensions",
    "yaml",
}
_JOB_ONLY_IMPORTS = f"""
import importlib.machinery, sys
class JobOnly:
    def find_spec(self, name, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec and "site-packages" in (spec.origin or "") and (
            name.split(".")[0] not in {sorted(JOB_INSTALLED)!r}
        ):
            raise ImportError(name + " is not installed in the watchdog job")
        return None
sys.meta_path.insert(0, JobOnly())
"""


def test_the_lazy_imports_resolve_with_only_the_jobs_packages() -> None:
    """A fresh interpreter, the repo root ahead of the stdlib, the job's packages only.

    The job runs the watchdog as a script, so the repo's platform/ package
    shadows the stdlib module on Linux (#892); pytest already holds the real one.
    A new third-party import on the backup path would make all three signals red
    every day in the job while the in-process tests stay green.
    """
    code = _JOB_ONLY_IMPORTS + (
        "import common.observability.out_of_band_watchdog as w\n"
        "results = w.run_backup_checks(w.SshConfig('h', 'u', 22, 'k'),"
        " capture=lambda command: (1, '', 'absent'))\n"
        "print('\\n'.join(r.detail for r in results))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**env, "PYTHONPATH": "."},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "verifier unavailable" not in result.stdout, result.stdout
    assert "no production manifest" in result.stdout


def test_the_routing_inputs_resolve_with_only_the_jobs_packages() -> None:
    """#908: which checks page and the Worker's bound are read at run time.

    Both come from repo files through lazy imports (PyYAML, tomllib); under the
    job's packages alone a broken import would page every failure every day.
    """
    code = _JOB_ONLY_IMPORTS + (
        "import common.observability.out_of_band_watchdog as w\n"
        "print(sorted(w.load_report_only_checks()))\n"
        "print(w.worker_status_max_age_seconds())\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**env, "PYTHONPATH": "."},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    report_only, bound = result.stdout.splitlines()
    assert report_only == str(sorted(watchdog.load_report_only_checks()))
    assert int(bound) == watchdog.worker_status_max_age_seconds() > 0


def test_restore_rehearsal_status_json_handles_pass_fail_and_stale() -> None:
    good = json.dumps(
        {
            "schema_version": 1,
            "checked_at_epoch": NOW_TS - 3600,
            "environment": "production",
            "passed_services": list(run_restore_rehearsal.ALL_SERVICES),
            "failed_services": [],
            "ok": True,
            "infra2_sha": "abc123def456",
        }
    )
    ok_res = watchdog._restore_rehearsal_status_result(
        (0, good, ""),
        now_ts=NOW_TS,
        max_age_hours=180,
        future_tolerance_hours=1,
        expected_services=run_restore_rehearsal.ALL_SERVICES,
        pass_summary_prefix=run_restore_rehearsal.PASS_SUMMARY_PREFIX,
    )
    assert ok_res.ok, ok_res.detail
    assert "abc123def456" in ok_res.detail

    failed = json.dumps(
        {
            "schema_version": 1,
            "checked_at_epoch": NOW_TS - 60,
            "environment": "production",
            "passed_services": ["finance_report/postgres"],
            "failed_services": ["truealpha/postgres"],
            "ok": False,
        }
    )
    fail_res = watchdog._restore_rehearsal_status_result(
        (0, failed, ""),
        now_ts=NOW_TS,
        max_age_hours=180,
        future_tolerance_hours=1,
        expected_services=run_restore_rehearsal.ALL_SERVICES,
        pass_summary_prefix=run_restore_rehearsal.PASS_SUMMARY_PREFIX,
    )
    assert not fail_res.ok
    assert "failed=truealpha/postgres" in fail_res.detail

    stale = json.dumps(
        {
            "schema_version": 1,
            "checked_at_epoch": NOW_TS - 200 * 3600,
            "environment": "production",
            "passed_services": list(run_restore_rehearsal.ALL_SERVICES),
            "failed_services": [],
            "ok": True,
        }
    )
    stale_res = watchdog._restore_rehearsal_status_result(
        (0, stale, ""),
        now_ts=NOW_TS,
        max_age_hours=180,
        future_tolerance_hours=1,
        expected_services=run_restore_rehearsal.ALL_SERVICES,
        pass_summary_prefix=run_restore_rehearsal.PASS_SUMMARY_PREFIX,
    )
    assert not stale_res.ok
    assert "bound 180h" in stale_res.detail


def test_run_backup_checks_prefers_status_json_over_legacy_log() -> None:
    seen_commands: list[str] = []
    good = json.dumps(
        {
            "schema_version": 1,
            "checked_at_epoch": NOW_TS - 1800,
            "environment": "production",
            "passed_services": list(run_restore_rehearsal.ALL_SERVICES),
            "failed_services": [],
            "ok": True,
            "infra2_sha": "deadbeef1234",
        }
    )

    def fake_capture(cmd: str) -> tuple[int, str, str]:
        seen_commands.append(cmd)
        if watchdog.RESTORE_REHEARSAL_STATUS_PATH in cmd:
            return 0, good, ""
        return 1, "", "absent"

    results = {
        r.name: r
        for r in watchdog.run_backup_checks(CONFIG, now=NOW, capture=fake_capture)
    }
    res = results[REHEARSAL]
    assert res.ok, res.detail
    assert "deadbeef1234" in res.detail
    assert not any(watchdog.RESTORE_REHEARSAL_LOG in c for c in seen_commands)


@pytest.mark.parametrize(
    ("raw_payload", "needle"),
    [
        ("{bad", "invalid"),
        ("[]", "not an object"),
        (
            json.dumps(
                {
                    "schema_version": 2,
                    "environment": "production",
                    "checked_at_epoch": NOW_TS,
                }
            ),
            "schema_version",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "environment": "staging",
                    "checked_at_epoch": NOW_TS,
                }
            ),
            "environment",
        ),
        (
            json.dumps({"schema_version": 1, "environment": "production"}),
            "checked_at_epoch",
        ),
        (
            '{"schema_version": 1, "environment": "production", "checked_at_epoch": NaN}',
            "checked_at_epoch",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "environment": "production",
                    "checked_at_epoch": NOW_TS + 7200,
                    "passed_services": list(run_restore_rehearsal.ALL_SERVICES),
                    "failed_services": [],
                    "ok": True,
                }
            ),
            "in the future",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "environment": "production",
                    "checked_at_epoch": NOW_TS - 60,
                    "passed_services": ["finance_report/postgres"],
                    "failed_services": [],
                    "ok": True,
                }
            ),
            "missing=truealpha/postgres",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "environment": "production",
                    "checked_at_epoch": NOW_TS - 60,
                    "passed_services": list(run_restore_rehearsal.ALL_SERVICES),
                    "failed_services": [],
                    "ok": False,
                }
            ),
            "ok!=true",
        ),
    ],
)
def test_restore_rehearsal_status_json_fails_closed_on_malformed_inputs(
    raw_payload: str, needle: str
) -> None:
    res = watchdog._restore_rehearsal_status_result(
        (0, raw_payload, ""),
        now_ts=NOW_TS,
        max_age_hours=180,
        future_tolerance_hours=1,
        expected_services=run_restore_rehearsal.ALL_SERVICES,
        pass_summary_prefix=run_restore_rehearsal.PASS_SUMMARY_PREFIX,
    )
    assert not res.ok
    assert needle in res.detail
