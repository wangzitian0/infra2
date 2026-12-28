from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from common.core import harness_cli
from common.core.harness import prod_queue
from common.core.harness.prod_queue import (
    PROD_TITLE,
    ProductionQueue,
    ProductionRun,
    preflight,
    read_production_queue,
    render_queue_lines,
)
from common.core.harness.status import observe_online, render_online_table
from common.delivery import ledger as dl
from common.tests.test_harness_status import (
    BEHIND,
    BODIES,
    FakeFetcher,
    _manifest,
    _markers,
    _status,
)

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
#: The name of one matrix job of the scheduled App audit (#2545).
SEGMENT_JOB = f"{prod_queue.OPS_CHECKS_AUDIT_JOB_PREFIX} (svc/app 2)"


def _run(run_id: int, title: str, status: str, created: str) -> dict:
    return {
        "id": run_id,
        "display_title": title,
        "status": status,
        "created_at": created,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


WAITING = _run(
    111, "Reconcile IaC Inputs (PROD v3.1.32)", "waiting", "2026-11-10T10:31:00Z"
)
PENDING = _run(
    222, "Reconcile IaC Inputs (PROD v3.1.33)", "pending", "2026-11-10T11:50:00Z"
)
STAGING = _run(
    333,
    "Reconcile IaC Inputs (staging v3.1.33)",
    "in_progress",
    "2026-11-10T11:55:00Z",
)


def _runner(
    by_status: dict[str, list[dict]] | None = None, *, returncode=0, stdout=None
):
    calls: list[list[str]] = []

    def runner(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs["cwd"] == ROOT
        if returncode != 0:
            return subprocess.CompletedProcess(argv, returncode, "", "boom")
        if stdout is not None:
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        status = re.search(r"status=(\w+)", argv[2]).group(1)
        body = json.dumps({"workflow_runs": (by_status or {}).get(status, [])})
        return subprocess.CompletedProcess(argv, 0, body, "")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _read(runner) -> ProductionQueue:
    return read_production_queue(ROOT, runner=runner, now=lambda: NOW)


def test_queue_keeps_only_production_runs_of_every_active_status() -> None:
    runner = _runner(
        {"waiting": [WAITING], "pending": [PENDING], "in_progress": [STAGING]}
    )
    queue = _read(runner)
    assert [(r.run_id, r.tag, r.status) for r in queue.runs] == [
        (111, "v3.1.32", "waiting"),
        (222, "v3.1.33", "pending"),
    ]
    assert queue.runs[0].age_minutes == 89
    assert queue.error == ""
    assert len(runner.calls) == len(prod_queue.ACTIVE_STATUSES)
    queried = {re.search(r"status=(\w+)", c[2]).group(1) for c in runner.calls}
    assert queried == {"requested", "queued", "pending", "waiting", "in_progress"}
    lines = render_queue_lines(queue)
    assert lines[0].startswith(
        "prod_queue: run 111 PROD v3.1.32 status=waiting age=89m"
    )
    assert "run 222 PROD v3.1.33 status=pending" in lines[1]
    code, message = preflight(queue)
    assert code == 1
    text = "\n".join(message)
    assert "111" in text and "222" in text
    assert "gh run cancel <id> --repo wangzitian0/infra2" in text


def test_empty_queue_allows_dispatch() -> None:
    queue = _read(_runner({"in_progress": [STAGING]}))
    assert render_queue_lines(queue) == ["prod_queue: empty"]
    assert preflight(queue)[0] == 0


@pytest.mark.parametrize(
    "runner",
    [_runner(returncode=1), _runner(stdout="not json"), _runner(stdout="{}")],
    ids=["gh-failure", "bad-json", "missing-key"],
)
def test_unreadable_queue_is_never_empty(runner) -> None:
    queue = _read(runner)
    lines = render_queue_lines(queue)
    assert "UNREADABLE" in lines[0]
    assert "empty" not in lines[0]
    assert preflight(queue)[0] == 4


def test_same_run_in_two_statuses_is_listed_once() -> None:
    queue = _read(_runner({"waiting": [WAITING], "pending": [WAITING]}))
    assert [r.run_id for r in queue.runs] == [111]


def test_run_name_contract_matches_workflow_file() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/reconcile-iac-inputs.yml").read_text("utf-8")
    )
    template = workflow["run-name"]

    def render(promote: bool, after: str, sync: bool = False) -> str:
        def substitute(match: re.Match) -> str:
            expression = match.group(1).strip()
            if expression == (
                "inputs.sync_app_releases && 'sync' || "
                "inputs.promote_prod && 'PROD' || 'staging'"
            ):
                return "sync" if sync else "PROD" if promote else "staging"
            if expression == "inputs.after || github.ref_name":
                return after or "refs"
            raise AssertionError(f"unhandled expression: {expression}")

        return re.sub(r"\$\{\{(.*?)\}\}", substitute, template)

    prod = PROD_TITLE.search(render(True, "v9.9.9"))
    assert prod is not None and prod.group("tag") == "v9.9.9"
    assert PROD_TITLE.search(render(False, "v9.9.9")) is None
    # The ledger leaves out a sync run by its title, and no other run.
    skipped = dl.SKIPPED_TITLES["reconcile-iac-inputs.yml"]
    assert render(False, "", sync=True).startswith(skipped)
    assert not render(True, "v9.9.9").startswith(skipped)
    assert not render(False, "v9.9.9").startswith(skipped)

    operation = workflow["jobs"]["operation"]
    # Job-level concurrency must NOT sit on `operation` because it evaluates before
    # `environment: production` approval (#1125).
    assert "concurrency" not in operation
    assert operation["permissions"]["actions"] == "read"
    step_names = [s.get("name") for s in operation["steps"]]
    assert prod_queue.PEER_WAIT_STEP_NAME in step_names
    assert (
        step_names.index("Set up the train")
        < step_names.index(prod_queue.PEER_WAIT_STEP_NAME)
        < step_names.index(prod_queue.OPERATION_PHASE_STEP_NAME)
    )
    wait_step = operation["steps"][step_names.index(prod_queue.PEER_WAIT_STEP_NAME)]
    assert "common.core.harness.prod_queue --wait-peer" in wait_step["run"]
    assert "--timeout 2700" in wait_step["run"]

    sync = workflow["jobs"]["sync-inputs"]
    assert sync["permissions"]["actions"] == "read"
    tag_step = next(
        s
        for s in sync["steps"]
        if s.get("name") == "Cut the Staging release tag at a D3 trigger"
    )
    assert "--skip-if-prod-active" in tag_step["run"]


def test_has_active_production_operation_detects_in_progress_operation(
    tmp_path: Path,
) -> None:
    from common.core.harness.prod_queue import has_active_production_operation

    def fake_runner(argv, **kwargs):
        assert kwargs.get("timeout") == prod_queue.API_TIMEOUT_SECONDS
        url = argv[2]
        if "runs?status=in_progress" in url:
            body = json.dumps(
                {"workflow_runs": [WAITING | {"id": 999, "status": "in_progress"}]}
            )
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        if "runs/999/jobs" in url:
            body = json.dumps(
                {
                    "jobs": [
                        {
                            "name": "operation (deploy, smoke, marker)",
                            "status": "in_progress",
                        }
                    ]
                }
            )
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        raise AssertionError(f"unexpected call: {argv}")

    ids, err = has_active_production_operation(tmp_path, runner=fake_runner)
    assert ids == [999]
    assert err == ""


def test_find_active_train_operations_handles_waiting_staging_steps_and_errors(
    tmp_path: Path,
) -> None:
    def make_runner(runs: list[dict], jobs_by_id: dict[int, list[dict]]):
        def fake_runner(argv, **kwargs):
            assert kwargs.get("timeout") == prod_queue.API_TIMEOUT_SECONDS
            url = argv[2]
            if "runs?status=in_progress" in url:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"workflow_runs": runs}),
                    stderr="",
                )
            for run_id, jobs in jobs_by_id.items():
                if f"runs/{run_id}/jobs" in url:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"jobs": jobs}),
                        stderr="",
                    )
            raise AssertionError(f"unexpected call: {argv}")

        return fake_runner

    # Waiting-on-approval PROD run (`status == "waiting"`) is ignored, and an in_progress
    # PROD run still running `pre` (with `operation` not in_progress yet) does not block.
    prod_in_pre = WAITING | {"id": 112, "status": "in_progress"}
    waiting_and_pre = make_runner(
        [WAITING, prod_in_pre],
        {
            112: [
                {"name": "pre (guards and upstream record)", "status": "in_progress"},
                {"name": "operation (deploy, smoke, marker)", "status": "waiting"},
            ]
        },
    )
    ids, err = prod_queue.find_active_train_operations(
        tmp_path, target_env="production", runner=waiting_and_pre
    )
    assert ids == [] and err == ""

    # Staging run still inside PEER_WAIT_STEP_NAME does NOT hold the host (prevents deadlock),
    # while Staging run past PEER_WAIT_STEP_NAME or inside Operation phase DOES hold the host.
    staging_early = STAGING | {"id": 401}
    staging_holding = STAGING | {"id": 402}
    staging_runner = make_runner(
        [staging_early, staging_holding],
        {
            401: [
                {
                    "name": "operation (deploy, smoke, marker)",
                    "status": "in_progress",
                    "steps": [
                        {
                            "name": prod_queue.PEER_WAIT_STEP_NAME,
                            "status": "in_progress",
                        },
                        {
                            "name": prod_queue.OPERATION_PHASE_STEP_NAME,
                            "status": "queued",
                        },
                    ],
                }
            ],
            402: [
                {
                    "name": "operation (deploy, smoke, marker)",
                    "status": "in_progress",
                    "steps": [
                        {"name": prod_queue.PEER_WAIT_STEP_NAME, "status": "completed"},
                        {
                            "name": prod_queue.OPERATION_PHASE_STEP_NAME,
                            "status": "in_progress",
                        },
                    ],
                }
            ],
        },
    )
    ids, err = prod_queue.find_active_train_operations(
        tmp_path, target_env="staging", exclude_run_id=402, runner=staging_runner
    )
    assert ids == [] and err == ""
    ids, err = prod_queue.find_active_train_operations(
        tmp_path, target_env="staging", runner=staging_runner
    )
    assert ids == [402] and err == ""

    # TimeoutExpired on /jobs fails closed.
    def timeout_jobs(argv, **_kwargs):
        url = argv[2]
        if "runs?status=in_progress" in url:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"workflow_runs": [WAITING | {"id": 500, "status": "in_progress"}]}
                ),
                stderr="",
            )
        raise subprocess.TimeoutExpired(argv, 30)

    ids, err = prod_queue.find_active_train_operations(
        tmp_path, target_env="production", runner=timeout_jobs
    )
    assert ids == [] and "TimeoutExpired" in err


def test_wait_for_peer_train_operation_waits_clears_and_times_out(
    tmp_path: Path, capsys
) -> None:
    polls = iter(
        [
            [
                {
                    "name": "operation (deploy, smoke, marker)",
                    "status": "in_progress",
                }
            ],
            [],
        ]
    )
    sleeps: list[float] = []
    clock = [0.0]

    def runner(argv, **_kwargs):
        url = argv[2]
        if (
            f"workflows/{prod_queue.PREVIEW_WORKFLOW_FILE}/runs" in url
            or f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in url
        ):
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"workflow_runs": []}), stderr=""
            )
        if "runs?status=in_progress" in url:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"workflow_runs": [WAITING | {"id": 777, "status": "in_progress"}]}
                ),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"jobs": next(polls)}), stderr=""
        )

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        current_run_id=888,
        timeout_seconds=60,
        poll_seconds=15,
        runner=runner,
        sleeper=sleeper,
        monotonic=lambda: clock[0],
    )
    assert rc == 0
    assert sleeps == [15]
    assert "clear (no active production operation)" in capsys.readouterr().out

    # Timeout returns EXIT_OCCUPIED (1).
    clock[0] = 0.0

    def always_busy(argv, **_k):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "workflow_runs": [WAITING | {"id": 777, "status": "in_progress"}],
                    "jobs": [
                        {
                            "name": "operation (deploy, smoke, marker)",
                            "status": "in_progress",
                        }
                    ],
                }
            ),
            stderr="",
        )

    rc_timeout = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        timeout_seconds=10,
        poll_seconds=15,
        runner=always_busy,
        sleeper=sleeper,
        monotonic=lambda: clock[0],
    )
    assert rc_timeout == prod_queue.EXIT_OCCUPIED
    assert "TIMED OUT" in capsys.readouterr().out

    # Unreadable returns EXIT_UNREADABLE (4).
    rc_err = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="production",
        runner=lambda argv, **_k: SimpleNamespace(
            returncode=1, stdout="", stderr="api down"
        ),
    )
    assert rc_err == prod_queue.EXIT_UNREADABLE
    assert "UNREADABLE" in capsys.readouterr().out


def test_online_table_includes_queue_lines_when_reader_is_passed(
    tmp_path: Path,
) -> None:
    queue = ProductionQueue(
        runs=(
            ProductionRun(111, "v3.1.32", "waiting", "2026-11-10T10:31:00Z", 89, "u"),
        )
    )

    def observe(reader):
        return observe_online(
            _status(),
            tmp_path,
            _manifest(),
            fetcher=FakeFetcher(BODIES),
            marker_status=_markers(BEHIND),
            now=lambda: NOW,
            queue_reader=reader,
        )

    shown = observe(lambda root: queue)
    assert "prod_queue: run 111 PROD v3.1.32 status=waiting age=89m u" in (
        render_online_table(shown)
    )
    assert shown.to_dict()["prod_queue"]["runs"][0]["run_id"] == 111
    hidden = observe(None)
    assert not any(
        line.startswith("prod_queue") for line in render_online_table(hidden)
    )
    assert "prod_queue" not in hidden.to_dict()


@pytest.mark.parametrize(
    ("queue", "expected"),
    [
        (ProductionQueue(), 0),
        (
            ProductionQueue(
                runs=(
                    ProductionRun(
                        1, "v1.0.0", "waiting", "2026-11-10T10:00:00Z", 5, "u"
                    ),
                )
            ),
            1,
        ),
        (ProductionQueue(error="OSError: no gh"), 4),
    ],
    ids=["empty", "occupied", "unreadable"],
)
def test_cli_prod_queue_exit_code(monkeypatch, capsys, queue, expected) -> None:
    monkeypatch.setattr(
        harness_cli.harness_prod_queue, "read_production_queue", lambda root: queue
    )
    assert harness_cli.main(["prod-queue", "--root", str(ROOT)]) == expected
    assert "prod_queue:" in capsys.readouterr().out
    assert harness_cli.main(["prod-queue", "--root", str(ROOT), "--json"]) == expected
    assert json.loads(capsys.readouterr().out)["exit"] == expected


def test_skipped_peer_wait_hook_slot_does_not_hold_host(tmp_path: Path) -> None:
    """run_hook_slot / dry_run skips PEER_WAIT_STEP_NAME and must not block prod (#2305)."""
    hook_run = STAGING | {
        "id": 901,
        "display_title": "Reconcile IaC Inputs (staging main)",
    }
    deploy_run = STAGING | {"id": 902}

    def runner(argv, **_kwargs):
        url = argv[2]
        if "runs?status=in_progress" in url:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"workflow_runs": [hook_run, deploy_run]}),
                stderr="",
            )
        if "runs/901/jobs" in url:
            jobs = [
                {
                    "name": "operation (deploy, smoke, marker)",
                    "status": "in_progress",
                    "steps": [
                        {
                            "name": prod_queue.PEER_WAIT_STEP_NAME,
                            "status": "completed",
                            "conclusion": "skipped",
                        },
                        {
                            "name": prod_queue.OPERATION_PHASE_STEP_NAME,
                            "status": "in_progress",
                        },
                    ],
                }
            ]
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"jobs": jobs}), stderr=""
            )
        if "runs/902/jobs" in url:
            jobs = [
                {
                    "name": "operation (deploy, smoke, marker)",
                    "status": "in_progress",
                    "steps": [
                        {
                            "name": prod_queue.PEER_WAIT_STEP_NAME,
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {
                            "name": prod_queue.OPERATION_PHASE_STEP_NAME,
                            "status": "in_progress",
                        },
                    ],
                }
            ]
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"jobs": jobs}), stderr=""
            )
        raise AssertionError(f"unexpected call: {argv}")

    ids, err = prod_queue.find_active_train_operations(
        tmp_path, target_env="staging", runner=runner
    )
    assert err == ""
    assert ids == [902]


def test_active_staging_pre_and_post_detected_for_api_and_staging_wait(
    tmp_path: Path,
) -> None:
    """#2428: active_host_runs_via_api & wait_for_audit_turn cover pre/operation/post."""
    pre_run = STAGING | {"id": 910}
    post_run = STAGING | {"id": 911}
    hook_run = STAGING | {
        "id": 912,
        "display_title": "Reconcile IaC Inputs (staging main)",
    }
    jobs_by_id = {
        910: [{"name": "pre (guards and upstream record)", "status": "in_progress"}],
        911: [{"name": "post (gate hooks and record)", "status": "in_progress"}],
        912: [
            {
                "name": "operation (deploy, smoke, marker)",
                "status": "in_progress",
                "steps": [
                    {
                        "name": prod_queue.PEER_WAIT_STEP_NAME,
                        "status": "completed",
                        "conclusion": "skipped",
                    }
                ],
            }
        ],
    }

    def fake_get_json(path, _token, _opener, _ua):
        if f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in path:
            return {"workflow_runs": []}
        if "runs?status=in_progress" in path:
            return {"workflow_runs": [pre_run, post_run, hook_run]}
        for run_id, jobs in jobs_by_id.items():
            if f"runs/{run_id}/jobs" in path:
                return {"jobs": jobs}
        raise AssertionError(f"unexpected path: {path}")

    assert prod_queue.active_host_runs_via_api(
        "o/infra2", "tok", None, get_json_fn=fake_get_json, user_agent="ua"
    ) == [910, 911]

    polls = iter([[pre_run, post_run], [post_run], []])
    sleeps: list[float] = []
    clock = [0.0]

    def runner(argv, **_kwargs):
        url = argv[2]
        if f"workflows/{prod_queue.PREVIEW_WORKFLOW_FILE}/runs" in url:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"workflow_runs": []}), stderr=""
            )
        if "runs?status=in_progress" in url:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"workflow_runs": next(polls)}),
                stderr="",
            )
        for run_id, jobs in jobs_by_id.items():
            if f"runs/{run_id}/jobs" in url:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"jobs": jobs}), stderr=""
                )
        raise AssertionError(f"unexpected argv: {argv}")

    # Default find_active_train_operations stays scoped to `operation`.
    op_ids, err = prod_queue.find_active_train_operations(
        tmp_path,
        target_env="staging",
        runner=lambda argv, **k: (
            SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"workflow_runs": [pre_run, post_run]}),
                stderr="",
            )
            if "runs?status=in_progress" in argv[2]
            else runner(argv, **k)
        ),
    )
    assert err == "" and op_ids == []

    rc = prod_queue.wait_for_audit_turn(
        tmp_path,
        timeout_seconds=120,
        poll_seconds=10,
        runner=runner,
        sleeper=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
        monotonic=lambda: clock[0],
    )
    assert rc == prod_queue.EXIT_EMPTY
    assert sleeps == [10, 10]


def test_wait_for_peer_train_operation_waits_for_ops_checks_audit_past_setup(
    tmp_path: Path, capsys
) -> None:
    """#2428: Staging peer-wait yields to ops-checks scheduled-app-audit once cache setup completes."""
    audit_run = {
        "id": 950,
        "display_title": "Ops Checks",
        "path": ".github/workflows/ops-checks.yml",
        "status": "in_progress",
    }
    setup_in_progress = [
        {
            "name": SEGMENT_JOB,
            "status": "in_progress",
            "steps": [
                {
                    "name": prod_queue.OPS_CHECKS_CACHE_STEP_NAME,
                    "status": "in_progress",
                },
                {"name": prod_queue.OPS_CHECKS_AUDIT_STEP_NAME, "status": "queued"},
            ],
        }
    ]
    dry_run_skipped = [
        {
            "name": SEGMENT_JOB,
            "status": "in_progress",
            "steps": [
                {
                    "name": prod_queue.OPS_CHECKS_CACHE_STEP_NAME,
                    "status": "completed",
                    "conclusion": "skipped",
                },
                {
                    "name": prod_queue.OPS_CHECKS_AUDIT_STEP_NAME,
                    "status": "completed",
                    "conclusion": "skipped",
                },
            ],
        }
    ]
    holding_audit = [
        {
            "name": SEGMENT_JOB,
            "status": "in_progress",
            "steps": [
                {
                    "name": prod_queue.OPS_CHECKS_CACHE_STEP_NAME,
                    "status": "completed",
                    "conclusion": "success",
                },
                {
                    "name": prod_queue.OPS_CHECKS_AUDIT_STEP_NAME,
                    "status": "in_progress",
                },
            ],
        }
    ]

    def _runner_with(ops_runs, ops_jobs):
        def _run(argv, **_kwargs):
            url = argv[2]
            if f"workflows/{prod_queue.WORKFLOW_FILE}/runs" in url:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"workflow_runs": []}), stderr=""
                )
            if f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in url:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"workflow_runs": ops_runs}),
                    stderr="",
                )
            if "runs/950/jobs" in url:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"jobs": ops_jobs}), stderr=""
                )
            raise AssertionError(f"unexpected call: {argv}")

        return _run

    # Still in setup -> does not hold staging (asymmetric tie-breaker).
    ids, err = prod_queue.find_active_ops_checks_audits(
        tmp_path, runner=_runner_with([audit_run], setup_in_progress)
    )
    assert err == "" and ids == []

    # dry_run skipped -> does not hold staging.
    ids, err = prod_queue.find_active_ops_checks_audits(
        tmp_path, runner=_runner_with([audit_run], dry_run_skipped)
    )
    assert err == "" and ids == []

    # Past setup -> holds staging, and wait_for_peer_train_operation(staging) waits until clear.
    job_polls = iter([holding_audit, []])
    sleeps: list[float] = []
    clock = [0.0]

    def _polling_runner(argv, **_kwargs):
        url = argv[2]
        if f"workflows/{prod_queue.PREVIEW_WORKFLOW_FILE}/runs" in url:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"workflow_runs": []}), stderr=""
            )
        if f"workflows/{prod_queue.WORKFLOW_FILE}/runs" in url:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"workflow_runs": []}), stderr=""
            )
        if f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in url:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"workflow_runs": [audit_run]}),
                stderr="",
            )
        if "runs/950/jobs" in url:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"jobs": next(job_polls)}), stderr=""
            )
        raise AssertionError(f"unexpected call: {argv}")

    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        current_run_id=999,
        timeout_seconds=60,
        poll_seconds=10,
        runner=_polling_runner,
        sleeper=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
        monotonic=lambda: clock[0],
    )
    assert rc == prod_queue.EXIT_EMPTY
    assert sleeps == [10]
    out = capsys.readouterr().out
    assert "waiting for scheduled-app-audit run(s): 950" in out
    assert "clear (no active production operation)" in out


def _preview_job(*steps: tuple[str, str, str], name: str = "deploy_v2 preview") -> dict:
    return {
        "name": name,
        "status": "in_progress",
        "steps": [
            {"name": step, "status": status, "conclusion": conclusion}
            for step, status, conclusion in steps
        ],
    }


def _as_listed(runs: list[dict], url: str) -> list[dict]:
    """The runs that GitHub lists for `url`: its `status` filter, then its page size.

    A fake that ignored the query hid a finder that listed only `in_progress` runs (#2545)."""
    query = parse_qs(urlsplit(url).query)
    if "status" in query:
        runs = [run for run in runs if run.get("status") == query["status"][0]]
    return runs[: int(query.get("per_page", ["30"])[0])]


def _host_runner(
    *,
    trains: list | None = None,
    audits: list | None = None,
    previews: list | None = None,
    jobs: dict | None = None,
):
    """A `gh api` fake: the runs of each workflow as GitHub lists them, and the jobs of each run."""
    by_workflow = {
        prod_queue.WORKFLOW_FILE: trains or [],
        prod_queue.OPS_CHECKS_WORKFLOW_FILE: audits or [],
        prod_queue.PREVIEW_WORKFLOW_FILE: previews or [],
    }
    calls: list[str] = []

    def _run(argv, **_kwargs):
        url = argv[2]
        calls.append(url)
        for workflow, runs in by_workflow.items():
            if f"workflows/{workflow}/runs" in url:
                value = _as_listed(runs() if callable(runs) else runs, url)
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"workflow_runs": value}), stderr=""
                )
        for run_id, run_jobs in (jobs or {}).items():
            if f"runs/{run_id}/jobs" in url:
                value = run_jobs() if callable(run_jobs) else run_jobs
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"jobs": value}), stderr=""
                )
        raise AssertionError(f"unexpected call: {argv}")

    _run.calls = calls  # type: ignore[attr-defined]
    return _run


PREVIEW_RUN = {
    "id": 970,
    "display_title": "Preview check finance_report/app 6b8b2459",
    "path": ".github/workflows/deploy.yml",
    "status": "in_progress",
}


@pytest.mark.parametrize(
    ("job", "holds"),
    [
        (_preview_job(("Set up the train", "in_progress", "")), True),
        (_preview_job(("Run deploy_v2", "in_progress", "")), True),
        (
            _preview_job(
                ("Run deploy_v2", "completed", "success"),
                ("Run the Preview check", "in_progress", ""),
            ),
            True,
        ),
        (
            _preview_job(
                ("Run deploy_v2", "completed", "skipped"),
                ("Run the Preview check", "completed", "skipped"),
            ),
            False,
        ),
        (
            _preview_job(
                ("Run deploy_v2", "in_progress", ""), name="deploy_v2 staging"
            ),
            False,
        ),
        # A running check whose job still waits for a runner.
        (_preview_job() | {"status": "queued"}, True),
    ],
)
def test_a_preview_check_holds_the_host_once_it_deploys_or_runs_its_gate(
    tmp_path: Path, job: dict, holds: bool
) -> None:
    """#2545: a Preview check holds the host from the start of its job, setup too, unless it
    skips its deploy and its gate."""
    runner = _host_runner(previews=[PREVIEW_RUN], jobs={970: [job]})
    ids, err = prod_queue.find_active_preview_checks(tmp_path, runner=runner)
    assert err == ""
    assert ids == ([970] if holds else [])


def test_a_staging_operation_waits_for_a_running_preview_check(
    tmp_path: Path, capsys
) -> None:
    """#2545: a train started 71 s after a Preview check ran its gate beside it (run 50222593735)."""
    gate = [_preview_job(("Run the Preview check", "in_progress", ""))]
    polls = iter([[PREVIEW_RUN], []])
    runner = _host_runner(previews=lambda: next(polls), jobs={970: gate})
    sleeps: list[float] = []
    clock = [0.0]
    note: dict[str, str] = {}
    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        current_run_id=999,
        timeout_seconds=60,
        poll_seconds=10,
        runner=runner,
        sleeper=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
        monotonic=lambda: clock[0],
        note=note,
    )
    assert rc == prod_queue.EXIT_EMPTY
    assert sleeps == [10]
    assert "waiting for Preview check run(s): 970" in capsys.readouterr().out
    assert note["detail"] == "clear (no active production operation)"


def test_a_wait_that_runs_out_names_the_runs_that_held_the_host(tmp_path: Path) -> None:
    gate = [_preview_job(("Run the Preview check", "in_progress", ""))]
    runner = _host_runner(previews=[PREVIEW_RUN], jobs={970: gate})
    clock = [0.0]
    note: dict[str, str] = {}
    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        timeout_seconds=20,
        poll_seconds=10,
        runner=runner,
        sleeper=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
        note=note,
    )
    assert rc == prod_queue.EXIT_OCCUPIED
    assert note["detail"] == "TIMED OUT waiting for Preview check run(s): 970"


def test_a_production_operation_waits_for_the_staging_operation_only(
    tmp_path: Path,
) -> None:
    """#2545 changes no production wait: no audit and no Preview check is read."""
    runner = _host_runner(previews=[PREVIEW_RUN], audits=[PREVIEW_RUN])
    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path, current_env="production", timeout_seconds=0, runner=runner
    )
    assert rc == prod_queue.EXIT_EMPTY
    assert all(prod_queue.WORKFLOW_FILE in url for url in runner.calls)  # type: ignore[attr-defined]


def test_the_audit_waits_for_a_running_preview_check(tmp_path: Path, capsys) -> None:
    gate = [_preview_job(("Run deploy_v2", "in_progress", ""))]
    polls = iter([[PREVIEW_RUN], []])
    runner = _host_runner(previews=lambda: next(polls), jobs={970: gate})
    sleeps: list[float] = []
    clock = [0.0]
    rc = prod_queue.wait_for_audit_turn(
        tmp_path,
        timeout_seconds=60,
        poll_seconds=15,
        runner=runner,
        sleeper=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
        monotonic=lambda: clock[0],
    )
    assert rc == prod_queue.EXIT_EMPTY
    assert sleeps == [15]
    assert "waiting for active Preview check run(s): 970" in capsys.readouterr().err


def test_the_preview_plan_yields_to_an_audit_past_its_setup() -> None:
    audit = {"id": 950, "display_title": "Ops Checks"}
    holding = [
        {
            "name": SEGMENT_JOB,
            "status": "in_progress",
            "steps": [
                {
                    "name": prod_queue.OPS_CHECKS_CACHE_STEP_NAME,
                    "status": "completed",
                    "conclusion": "success",
                },
                {
                    "name": prod_queue.OPS_CHECKS_AUDIT_STEP_NAME,
                    "status": "in_progress",
                },
            ],
        }
    ]

    def fake_get_json(path, _token, _opener, _ua):
        if f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in path:
            return {"workflow_runs": [audit]}
        if f"workflows/{prod_queue.WORKFLOW_FILE}/runs" in path:
            return {"workflow_runs": []}
        if "runs/950/jobs" in path:
            return {"jobs": holding}
        raise AssertionError(f"unexpected path: {path}")

    assert prod_queue.active_host_runs_via_api(
        "o/infra2", "tok", None, get_json_fn=fake_get_json, user_agent="ua"
    ) == [950]


@pytest.mark.parametrize(
    ("code", "detail", "outcome"),
    [
        (prod_queue.EXIT_EMPTY, "clear (no active production operation)", "clear"),
        (
            prod_queue.EXIT_OCCUPIED,
            "TIMED OUT waiting for Preview check run(s): 970",
            "timed_out",
        ),
        (
            prod_queue.EXIT_UNREADABLE,
            "UNREADABLE (gh api failed:\nHTTP 502)",
            "unreadable",
        ),
    ],
)
def test_the_wait_writes_its_outcome_to_the_job_env_and_exits_zero(
    monkeypatch, tmp_path: Path, code: int, detail: str, outcome: str
) -> None:
    def fake_wait(_root, **kwargs):
        kwargs["note"]["detail"] = detail
        return code

    monkeypatch.setattr(prod_queue, "wait_for_peer_train_operation", fake_wait)
    job_env = tmp_path / "github_env"
    job_env.write_text("EARLIER=1\n", encoding="utf-8")
    argv = ["--wait-peer", "--env", "staging", "--run-id", "7"]

    assert prod_queue.main([*argv, "--github-env", str(job_env)]) == 0
    lines = job_env.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "EARLIER=1"
    assert lines[1] == f"HOST_ADMISSION={outcome}"
    assert re.fullmatch(r"HOST_ADMISSION_SECONDS=\d+", lines[2])
    assert lines[3].startswith("HOST_ADMISSION_DETAIL=waited ")
    assert lines[3].endswith(" ".join(detail.split()))
    assert len(lines) == 4

    # Without the job env (a production promotion) the exit code is the verdict.
    assert prod_queue.main(argv) == code


def test_the_preview_plan_yields_to_a_train_that_waits_for_the_host() -> None:
    """Else a Preview check every 15 minutes could keep a train waiting until its wait runs out."""
    waiting = {
        "name": "operation (deploy, smoke, marker)",
        "status": "in_progress",
        "steps": [{"name": prod_queue.PEER_WAIT_STEP_NAME, "status": "in_progress"}],
    }
    run = STAGING | {"id": 960}

    def fake_get_json(path, _token, _opener, _ua):
        if f"workflows/{prod_queue.WORKFLOW_FILE}/runs" in path:
            return {"workflow_runs": [run]}
        if f"workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}/runs" in path:
            return {"workflow_runs": []}
        if "runs/960/jobs" in path:
            return {"jobs": [waiting]}
        raise AssertionError(f"unexpected path: {path}")

    assert prod_queue.active_host_runs_via_api(
        "o/infra2", "tok", None, get_json_fn=fake_get_json, user_agent="ua"
    ) == [960]
    # The audit does not count a waiting train: the train waits for the audit (#2428).
    assert not prod_queue._staging_train_active(waiting)


def test_a_preview_check_that_waits_for_its_turn_holds_the_host(
    tmp_path: Path, capsys
) -> None:
    """Second review of #2545 slice 6.2: check 2 waits in the `deploy-v2-preview` group while
    check 1 runs, and starts when it ends; a 15 s poll between them saw a free host."""
    queued = PREVIEW_RUN | {"id": 971, "status": "queued"}
    deploy = PREVIEW_RUN | {
        "id": 972,
        "status": "queued",
        "display_title": "Deploy (deploy_v2)",
    }
    done = PREVIEW_RUN | {"id": 973, "status": "completed"}
    runner = _host_runner(previews=[queued, deploy, done])
    ids, err = prod_queue.find_active_preview_checks(tmp_path, runner=runner)
    assert (ids, err) == ([971], "")
    # A queued run has no job to read yet: no jobs call is made for it.
    assert not any("/jobs" in url for url in runner.calls)  # type: ignore[attr-defined]

    gate = [_preview_job(("Run the Preview check", "in_progress", ""))]
    polls = iter([[PREVIEW_RUN], [queued], []])
    runner = _host_runner(previews=lambda: next(polls), jobs={970: gate})
    clock = [0.0]
    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        timeout_seconds=120,
        poll_seconds=15,
        runner=runner,
        sleeper=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert rc == prod_queue.EXIT_EMPTY
    out = capsys.readouterr().out
    assert "waiting for Preview check run(s): 970" in out
    assert "waiting for Preview check run(s): 971" in out


def _audit_job(name: str, *, cache: str, audit: str) -> dict:
    return {
        "name": name,
        "status": "in_progress",
        "steps": [
            {
                "name": prod_queue.OPS_CHECKS_CACHE_STEP_NAME,
                "status": "completed" if cache != "in_progress" else cache,
                "conclusion": cache if cache != "in_progress" else None,
            },
            {"name": prod_queue.OPS_CHECKS_AUDIT_STEP_NAME, "status": audit},
        ],
    }


def test_a_segment_past_its_cache_step_holds_the_host_and_the_report_job_does_not() -> (
    None
):
    """#2545: each matrix segment of the audit holds the host from its cache step on; in
    the setup of the next segment the host is free; the report job never holds it."""
    holds = prod_queue._ops_checks_audit_holds_staging
    assert holds(_audit_job(SEGMENT_JOB, cache="success", audit="in_progress"))
    # The next segment in its setup: the host is free between two segments.
    assert not holds(_audit_job(SEGMENT_JOB, cache="in_progress", audit="queued"))
    report = "Report scheduled App runtime audits and Canary verification"
    assert not report.startswith(prod_queue.OPS_CHECKS_AUDIT_JOB_PREFIX)
    assert not holds(_audit_job(report, cache="success", audit="in_progress"))
    # The one job of a run that started before the matrix still holds the host.
    old = "Run scheduled App runtime audits and Canary verification"
    assert holds(_audit_job(old, cache="success", audit="in_progress"))
    # A dry run skips the work of a segment: it holds nothing.
    assert not holds(_audit_job(SEGMENT_JOB, cache="skipped", audit="queued"))


def _segmented_audit_runs() -> tuple[list[dict], dict[int, list[dict]]]:
    """Three ops-checks runs as GitHub lists them while segment 4 of an audit runs.

    With `max-parallel: 1` GitHub reports the run `queued` while one segment runs and the next
    wait (run 50261791392 at 09:07Z on 2026-12-18). Run 952 is queued with no segment started;
    run 953 has completed."""
    prefix = prod_queue.OPS_CHECKS_AUDIT_JOB_PREFIX
    plan = {
        "name": "Plan scheduled App runtime audit segments",
        "status": "completed",
        "conclusion": "success",
        "steps": [],
    }
    done = _audit_job(
        f"{prefix} (finance_report/app 3)", cache="success", audit="completed"
    ) | {"status": "completed", "conclusion": "success"}
    running = _audit_job(
        f"{prefix} (finance_report/app 4)", cache="success", audit="in_progress"
    )
    waiting = {"name": f"{prefix} (finance_report/app 5)", "status": "queued"}
    first = {"name": f"{prefix} (finance_report/app 1)", "status": "queued"}
    run = {
        "id": 951,
        "display_title": "Ops Checks",
        "path": ".github/workflows/ops-checks.yml",
        "status": "queued",
    }
    runs = [
        run,
        run | {"id": 952},
        run | {"id": 953, "status": "completed", "conclusion": "success"},
    ]
    return runs, {951: [plan, done, running, waiting], 952: [plan, first]}


def test_a_segmented_audit_that_github_reports_queued_holds_the_host(
    tmp_path: Path,
) -> None:
    """#2545: the Staging train v4.10.46 (run 50259610243) printed `peer-wait: clear` and
    deployed while segment `finance_report/app 5` of audit run 50255617341 ran its checks."""
    runs, jobs = _segmented_audit_runs()
    runner = _host_runner(audits=runs, jobs=jobs)
    ids, err = prod_queue.find_active_ops_checks_audits(tmp_path, runner=runner)
    assert (ids, err) == ([951], "")
    calls = runner.calls  # type: ignore[attr-defined]
    assert [url for url in calls if "/runs?" in url] == [
        f"repos/{{owner}}/{{repo}}/actions/workflows/{prod_queue.OPS_CHECKS_WORKFLOW_FILE}"
        "/runs?per_page=30"
    ]
    # A completed run holds nothing: its jobs are not read.
    assert not any("runs/953/jobs" in url for url in calls)

    note: dict[str, str] = {}
    rc = prod_queue.wait_for_peer_train_operation(
        tmp_path,
        current_env="staging",
        timeout_seconds=0,
        runner=_host_runner(audits=runs, jobs=jobs),
        monotonic=lambda: 0.0,
        note=note,
    )
    assert rc == prod_queue.EXIT_OCCUPIED
    assert note["detail"] == "TIMED OUT waiting for scheduled-app-audit run(s): 951"


def test_the_preview_plan_yields_to_a_segmented_audit_that_github_reports_queued() -> (
    None
):
    """#2545: the Preview plan reads the audit as the Staging wait does."""
    runs, jobs = _segmented_audit_runs()
    runner = _host_runner(audits=runs, jobs=jobs)

    def fake_get_json(path, _token, _opener, _ua):
        return json.loads(runner(["gh", "api", path]).stdout)

    assert prod_queue.active_host_runs_via_api(
        "o/infra2", "tok", None, get_json_fn=fake_get_json, user_agent="ua"
    ) == [951]
    assert not any("runs/953/jobs" in url for url in runner.calls)  # type: ignore[attr-defined]
