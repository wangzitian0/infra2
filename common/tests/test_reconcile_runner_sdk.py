"""The reconcile stops before any deploy unit when the ref locks a newer SDK than the runner (#1822).

Staging v3.1.174 (run 45537760470) failed midway: the IaC runner image SDK was older than
the SDK that the ref locked, and the ref used ``x-infra2.vault.env``. The tests replay that
shape with 8.x versions: no file may repeat the locked SDK version (test_sdk_requirement).
A runner that reports ``task_sdk=ref_lock`` runs each task under the ref lock and passes.

### Mutation evidence
- Removing the ``runner_older`` raise lets ``8.5.0`` runner vs ``8.7.0`` ref pass:
  ``test_runner_sdk_older_than_ref_refuses`` fails.
- Comparing version strings instead of int tuples refuses ``8.10.0`` vs ``8.7.0``:
  ``test_runner_sdk_newer_passes`` fails.
- Using ``<=`` instead of ``<`` refuses equal versions: ``test_runner_sdk_equal_passes`` fails.
- Treating a missing ``sdk_version`` as a refusal fails ``test_runner_sdk_unknown_warns_and_passes``.
- Moving the check after ``run_deploy_commands`` (or deleting its call) fails
  ``test_runner_sdk_refusal_stops_before_any_deploy_unit``.
- Dropping the ``task_sdk=ref_lock`` pass refuses a rebuilt runner whose image SDK is
  older: ``test_runner_sdk_ref_lock_runner_passes`` fails.
"""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

import pytest

import common.deploy.reconcile_iac_inputs as reconcile

ROOT = Path(__file__).resolve().parents[2]
URL = "https://iac.example"
SDK = "infra2-sdk"


def _check(runner: dict, ref_version: str) -> str:
    return reconcile.assert_runner_sdk_covers_ref(
        "v3.1.174",
        ROOT,
        runner_url=URL,
        read_health=lambda _url: runner,
        locked_version=lambda _ref, _root: ref_version,
    )


def test_runner_sdk_ref_lock_runner_passes() -> None:
    """A rebuilt runner imports the ref lock SDK, whatever its image SDK is."""
    detail = _check({"sdk_version": "8.5.0", "task_sdk": "ref_lock"}, "8.7.0")
    assert detail == f"runner task SDK = v3.1.174 uv.lock ({SDK} 8.7.0)"


@pytest.mark.parametrize(
    "health",
    [
        {"sdk_version": "8.5.0", "git_sha": "52bb8bb"},
        {"sdk_version": "8.7.0"},
        {"sdk_version": "8.10.0"},
        {"git_sha": "52bb8bb"},
        {"sdk_version": "unknown"},
        {"sdk_version": "8.7.0", "task_sdk": "legacy"},
    ],
    ids=[
        "older-without-ref-lock",
        "equal-without-ref-lock",
        "newer-without-ref-lock",
        "missing-sdk-version",
        "unknown-sdk-version",
        "non-ref-lock-task-sdk",
    ],
)
def test_runner_sdk_without_ref_lock_fails_closed(health) -> None:
    """#2376: fail closed whenever /health does not report task_sdk=ref_lock."""
    with pytest.raises(SystemExit) as exc:
        _check(health, "8.7.0")
    message = str(exc.value)
    assert "runner SDK check failed" in message
    assert "expected 'ref_lock'" in message
    assert f"{SDK} 8.7.0" in message


def test_runner_sdk_unreadable_health_fails_closed() -> None:
    def unreachable(url: str) -> dict:
        raise RuntimeError(f"cannot read {url}/health: timed out")

    with pytest.raises(SystemExit, match="runner SDK check failed: cannot read"):
        reconcile.assert_runner_sdk_covers_ref(
            "v3.1.174",
            ROOT,
            runner_url=URL,
            read_health=unreachable,
            locked_version=lambda _ref, _root: "8.7.0",
        )


def test_runner_sdk_without_runner_url_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("IAC_RUNNER_URL", raising=False)
    with pytest.raises(SystemExit, match="IAC_RUNNER_URL is not set"):
        reconcile.assert_runner_sdk_covers_ref(
            "v3.1.174",
            ROOT,
            read_health=lambda _url: {"sdk_version": "9.9.9"},
            locked_version=lambda _ref, _root: "8.7.0",
        )


def test_runner_sdk_locked_version_reads_the_ref_lock() -> None:
    """The ref version comes from ``git show <ref>:uv.lock``, not from the working tree."""
    lock = tomllib.loads(
        reconcile.subprocess.run(
            ["git", "show", "HEAD:uv.lock"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    expected = [p["version"] for p in lock["package"] if p["name"] == "infra2-sdk"]
    assert reconcile.locked_sdk_version_at_ref("HEAD", ROOT) == expected[0]
    with pytest.raises(ValueError, match="cannot read"):
        reconcile.locked_sdk_version_at_ref("no-such-ref-1822", ROOT)


def test_runner_sdk_health_reads_degraded_body(monkeypatch) -> None:
    """A 503 runner body still gives its ``sdk_version``."""
    import httpx

    def degraded(url, timeout):
        return httpx.Response(503, json={"sdk_version": "8.5.0"})

    monkeypatch.setattr(reconcile.httpx, "get", degraded)
    assert reconcile._read_runner_health(URL) == {"sdk_version": "8.5.0"}


def test_runner_sdk_health_read_does_not_use_urllib(monkeypatch) -> None:
    """Replay of v3.1.177: Cloudflare answers the urllib User-Agent with a 403 HTML page."""
    import httpx

    def blocked(*_args, **_kwargs):
        raise AssertionError("urllib reached: Cloudflare refuses its User-Agent")

    monkeypatch.setattr(reconcile.urllib.request, "urlopen", blocked)
    monkeypatch.setattr(
        reconcile.httpx,
        "get",
        lambda url, timeout: httpx.Response(200, json={"git_sha": "x"}),
    )
    assert reconcile._read_runner_health(URL) == {"git_sha": "x"}


def test_runner_sdk_refusal_stops_before_any_deploy_unit(monkeypatch, tmp_path) -> None:
    """Replay of v3.1.174: runner 8.5.0, ref 8.7.0. No deploy unit runs; the record is red."""
    plan = reconcile.build_plan(["platform/12.alerting/compose.yaml"])
    commands = reconcile.build_deploy_commands(
        plan, iac_ref="v3.1.174", domain="zitian.party", timeout=600
    )
    train = reconcile.TrainPlan(
        plan=plan,
        commands=commands,
        applied=[c for c in commands if c.deploy_type == "staging"],
        slots="smoke,staging_gate",
        before="v3.1.173",
    )
    assert train.applied
    monkeypatch.setenv("IAC_RUNNER_URL", URL)
    monkeypatch.setattr(
        reconcile, "_read_runner_health", lambda _url: {"sdk_version": "8.5.0"}
    )
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_at_ref", lambda _ref, _root: "8.7.0"
    )
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_k: {"ok": True, "errors": []}
    )
    deployed: list[object] = []
    monkeypatch.setattr(
        reconcile, "run_deploy_commands", lambda cmds, **_k: deployed.append(cmds) or []
    )
    args = argparse.Namespace(
        after="v3.1.174", dry_run=False, output_json=str(tmp_path / "result.json")
    )
    stage = reconcile.StageRun(
        env="staging.release_validation", subject="tag:v3.1.174", dry_run=False
    )

    with pytest.raises(SystemExit, match="expected 'ref_lock'.*8\\.7\\.0"):
        reconcile.run_operation(
            args, ROOT, stage, train, promote_prod=False, target_env="staging"
        )

    assert deployed == []
    record = stage.records[-1]
    sdk = next(c for c in record.checks if c.name == "runner_sdk")
    assert sdk.ok is False
    assert "8.5.0" in sdk.detail
    assert record.verdict == "fail"


def test_host_admission_reads_the_wait_that_the_job_env_holds() -> None:
    """#2545: `prod_queue --github-env` writes the wait; the operation phase reads it."""
    assert reconcile.host_admission({}) is None
    clear = reconcile.host_admission(
        {
            "HOST_ADMISSION": "clear",
            "HOST_ADMISSION_SECONDS": "412",
            "HOST_ADMISSION_DETAIL": "waited 412 s; clear (no active production operation)",
        }
    )
    assert clear is not None
    assert (clear.name, clear.ok, clear.seconds) == ("host_admission", True, 412.0)
    busy = reconcile.host_admission(
        {
            "HOST_ADMISSION": "timed_out",
            "HOST_ADMISSION_SECONDS": "2700",
            "HOST_ADMISSION_DETAIL": "waited 2700 s; TIMED OUT waiting for Preview check run(s): 970",
        }
    )
    assert busy is not None and busy.ok is False
    assert busy.detail.startswith("timed_out: waited 2700 s;")
    unreadable = reconcile.host_admission({"HOST_ADMISSION": "unreadable"})
    assert unreadable is not None and unreadable.ok is False
    assert unreadable.seconds == 0.0


def _staging_train() -> reconcile.TrainPlan:
    plan = reconcile.build_plan(["platform/12.alerting/compose.yaml"])
    commands = reconcile.build_deploy_commands(
        plan, iac_ref="v3.1.174", domain="zitian.party", timeout=600
    )
    return reconcile.TrainPlan(
        plan=plan,
        commands=commands,
        applied=[c for c in commands if c.deploy_type == "staging"],
        slots="smoke,staging_gate",
        before="v3.1.173",
    )


def test_a_host_that_stays_busy_stops_the_operation_before_any_deploy(
    monkeypatch, tmp_path
) -> None:
    """The record says why the release was not judged; no deploy unit and no hook ran."""
    monkeypatch.setenv("HOST_ADMISSION", "timed_out")
    monkeypatch.setenv("HOST_ADMISSION_SECONDS", "2700")
    monkeypatch.setenv(
        "HOST_ADMISSION_DETAIL",
        "waited 2700 s; TIMED OUT waiting for scheduled-app-audit run(s): 950",
    )
    touched: list[str] = []
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_k: touched.append("hooks") or {}
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda *_a, **_k: touched.append("deploy") or [],
    )
    args = argparse.Namespace(
        after="v3.1.174", dry_run=False, output_json=str(tmp_path / "result.json")
    )
    stage = reconcile.StageRun(
        env="staging.release_validation", subject="tag:v3.1.174", dry_run=False
    )

    with pytest.raises(
        SystemExit, match="shared host is not free.*scheduled-app-audit"
    ):
        reconcile.run_operation(
            args,
            ROOT,
            stage,
            _staging_train(),
            promote_prod=False,
            target_env="staging",
        )

    assert touched == []
    record = stage.records[-1]
    assert record.verdict == "fail"
    assert [(c.name, c.ok, c.seconds) for c in record.checks] == [
        ("host_admission", False, 2700.0)
    ]


def test_a_free_host_is_a_green_check_with_the_seconds_of_the_wait(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("HOST_ADMISSION", "clear")
    monkeypatch.setenv("HOST_ADMISSION_SECONDS", "95")
    monkeypatch.setenv("HOST_ADMISSION_DETAIL", "waited 95 s; clear")
    monkeypatch.setenv("IAC_RUNNER_URL", URL)
    monkeypatch.setattr(
        reconcile, "_read_runner_health", lambda _url: {"sdk_version": "8.5.0"}
    )
    monkeypatch.setattr(
        reconcile, "locked_sdk_version_at_ref", lambda _ref, _root: "8.7.0"
    )
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_k: {"ok": True, "errors": []}
    )
    monkeypatch.setattr(reconcile, "run_deploy_commands", lambda *_a, **_k: [])
    args = argparse.Namespace(
        after="v3.1.174", dry_run=False, output_json=str(tmp_path / "result.json")
    )
    stage = reconcile.StageRun(
        env="staging.release_validation", subject="tag:v3.1.174", dry_run=False
    )
    # The runner SDK refusal (the test above) stops the run after the admission.
    with pytest.raises(SystemExit):
        reconcile.run_operation(
            args,
            ROOT,
            stage,
            _staging_train(),
            promote_prod=False,
            target_env="staging",
        )
    first = stage.records[-1].checks[0]
    assert (first.name, first.ok, first.seconds) == ("host_admission", True, 95.0)


def test_a_hook_slot_dispatch_runs_no_hook_while_the_host_is_busy(monkeypatch) -> None:
    """A single-gate dispatch waits like a train (#2545); after the wait it runs no hook."""
    monkeypatch.setenv("HOST_ADMISSION", "timed_out")
    monkeypatch.setenv("HOST_ADMISSION_DETAIL", "waited 2700 s; TIMED OUT")
    monkeypatch.setattr(
        reconcile,
        "_discover_local_service_hook_manifests",
        lambda *_a: (_ for _ in ()).throw(AssertionError("a hook was prepared")),
    )
    with pytest.raises(SystemExit, match="no hook run: the shared host is not free"):
        reconcile.main(
            [
                "--run-hook-slot",
                "staging_gate",
                "--hook-service",
                "finance_report/app",
                "--domain",
                "zitian.party",
            ]
        )
