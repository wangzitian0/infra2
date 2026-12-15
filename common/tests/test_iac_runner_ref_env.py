"""The runner runs each deploy task under the uv.lock of the checked-out ref (#1822).

Staging v3.1.174 failed in the runner: the task ran with the image interpreter, so it
imported the image SDK, and that SDK rejected `x-infra2.vault.env` of the ref.
`prepare_ref_env` builds a venv from the ref lock (`uv sync --locked`), keyed by the
lock sha256, and `run_invoke_task` starts the task with that venv interpreter.

### Mutation evidence
- `run_invoke_task` with `sys.executable` instead of `python`:
  `test_invoke_task_runs_with_the_ref_env_interpreter` fails.
- Removing the venv reuse (sync on every call): `test_same_lock_reuses_the_venv` fails.
- A key that is not the lock hash (one shared venv):
  `test_a_different_lock_gets_its_own_venv` fails.
- Falling back to the image interpreter when the sync fails:
  `test_sync_failure_fails_the_deploy_with_no_fallback` fails.
- Removing the subprocess timeout handling: `test_sync_timeout_is_a_clear_error` fails.
- Keeping a venv without the marker: `test_partial_venv_is_rebuilt` fails.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SYNC_RUNNER = ROOT / "bootstrap/06.iac_runner/sync_runner.py"


@pytest.fixture
def runner(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_REPO_URL", "https://github.com/wangzitian0/infra2")
    name = "sync_runner_ref_env_under_test"
    spec = importlib.util.spec_from_file_location(name, SYNC_RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REF_ENV_ROOT", tmp_path / ".ref-envs")
    monkeypatch.setattr(module, "UV_CACHE_DIR", tmp_path / ".uv-cache")
    monkeypatch.setattr(module, "REF_ENV_LOCK_FILE", tmp_path / "ref-venv.lock")
    return module


class FakeUv:
    """`uv sync` writes `bin/python`; the probe of that interpreter prints the SDK."""

    def __init__(self, sdk: str = "8.7.0", sync_rc: int = 0, timeout: bool = False):
        self.sdk, self.sync_rc, self.timeout = sdk, sync_rc, timeout
        self.syncs: list[dict] = []

    def __call__(self, argv, **kwargs):
        if argv[0] == "uv":
            self.syncs.append({"argv": argv, **kwargs})
            if self.timeout:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if self.sync_rc == 0:
                venv = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"])
                (venv / "bin").mkdir(parents=True, exist_ok=True)
                (venv / "bin" / "python").write_text("#!fake\n")
            return subprocess.CompletedProcess(argv, self.sync_rc, "", "lock mismatch")
        return subprocess.CompletedProcess(argv, 0, f"{self.sdk}\n", "")


def _checkout(tmp_path: Path, lock: str = "version = 1\n") -> Path:
    repo = tmp_path / "workspace" / "infra2"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "uv.lock").write_text(lock)
    return repo


def test_sync_builds_the_ref_lock_venv(runner, monkeypatch, tmp_path) -> None:
    fake = FakeUv()
    monkeypatch.setattr(runner.subprocess, "run", fake)
    env = runner.prepare_ref_env(_checkout(tmp_path))

    assert env.error == ""
    assert env.sdk_version == "8.7.0"
    assert env.reused is False
    assert env.python.endswith(f"/.ref-envs/{env.lock_sha256[:16]}/bin/python")
    sync = fake.syncs[0]
    assert sync["argv"][:3] == ["uv", "sync", "--locked"]
    assert sync["timeout"] == runner.REF_ENV_SYNC_TIMEOUT
    assert sync["env"]["UV_PYTHON_DOWNLOADS"] == "never"


def test_same_lock_reuses_the_venv(runner, monkeypatch, tmp_path) -> None:
    fake = FakeUv()
    monkeypatch.setattr(runner.subprocess, "run", fake)
    repo = _checkout(tmp_path)
    first = runner.prepare_ref_env(repo)
    second = runner.prepare_ref_env(repo)

    assert len(fake.syncs) == 1
    assert second.reused is True
    assert second.python == first.python


def test_a_different_lock_gets_its_own_venv(runner, monkeypatch, tmp_path) -> None:
    fake = FakeUv()
    monkeypatch.setattr(runner.subprocess, "run", fake)
    first = runner.prepare_ref_env(_checkout(tmp_path, "version = 1\n# a\n"))
    second = runner.prepare_ref_env(_checkout(tmp_path, "version = 1\n# b\n"))

    assert len(fake.syncs) == 2
    assert first.python != second.python


def test_sync_failure_fails_the_deploy_with_no_fallback(
    runner, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(runner.subprocess, "run", FakeUv(sync_rc=2))
    repo = _checkout(tmp_path)
    env = runner.prepare_ref_env(repo)
    assert env.python == ""
    assert env.error.startswith("uv sync --locked failed (exit 2)")

    @contextmanager
    def unlocked(_path, _description):
        yield

    ran: list[str] = []
    monkeypatch.setattr(runner, "WORKSPACE", repo.parent)
    monkeypatch.setattr(runner, "file_lock", unlocked)
    monkeypatch.setattr(runner, "update_repo", lambda ref=None: True)
    monkeypatch.setattr(runner, "resolve_checkout_head", lambda _p: None)
    monkeypatch.setattr(
        runner, "run_invoke_task", lambda task, *_a, **_k: ran.append(task)
    )
    result = runner.sync_services({"platform/redis"}, ref="main")

    assert ran == []
    assert result.success is False
    assert result.error.startswith("ref venv (uv sync --locked) failed")
    assert result.to_public_dict()["ref_env"]["error"] == env.error


def test_sync_timeout_is_a_clear_error(runner, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(runner.subprocess, "run", FakeUv(timeout=True))
    env = runner.prepare_ref_env(_checkout(tmp_path))
    assert env.error == (
        f"uv sync --locked timed out after {runner.REF_ENV_SYNC_TIMEOUT}s"
    )
    assert env.python == ""


def test_partial_venv_is_rebuilt(runner, monkeypatch, tmp_path) -> None:
    fake = FakeUv()
    monkeypatch.setattr(runner.subprocess, "run", fake)
    repo = _checkout(tmp_path)
    env = runner.prepare_ref_env(repo)
    venv = Path(env.python).parents[1]
    (venv / runner.REF_ENV_MARKER).unlink()
    (venv / "stale-file").write_text("x")

    again = runner.prepare_ref_env(repo)

    assert len(fake.syncs) == 2
    assert again.reused is False
    assert not (venv / "stale-file").exists()


def test_old_venvs_are_pruned(runner, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(runner.subprocess, "run", FakeUv())
    for n in range(runner.REF_ENV_KEEP + 2):
        runner.prepare_ref_env(_checkout(tmp_path, f"version = 1\n# {n}\n"))
    assert len(list(runner.REF_ENV_ROOT.iterdir())) == runner.REF_ENV_KEEP


def test_invoke_task_runs_with_the_ref_env_interpreter(
    runner, monkeypatch, tmp_path
) -> None:
    seen: list[list[str]] = []

    def record(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(runner, "_run_in_process_group", record)
    monkeypatch.setattr(runner, "resolve_vault_token", lambda _env: None)
    runner.run_invoke_task(
        "redis.sync", tmp_path, "staging", python="/ref-envs/abc/bin/python"
    )
    assert seen[0][0] == "/ref-envs/abc/bin/python"
    assert seen[0][-1] == "redis.sync"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_update_repo_skips_fetch_when_exact_sha_is_already_local(
    runner, monkeypatch, tmp_path
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    _git("config", "user.email", "test@example.com", cwd=origin)
    _git("config", "user.name", "test", cwd=origin)
    (origin / "f.txt").write_text("v1\n")
    (origin / "uv.lock").write_text("version = 1\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "v1", cwd=origin)
    sha1 = _git("rev-parse", "HEAD", cwd=origin)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(
        "clone",
        "--no-recurse-submodules",
        str(origin),
        str(workspace / "infra2"),
        cwd=workspace,
    )

    (origin / "f.txt").write_text("v2\n")
    _git("commit", "-qam", "v2", cwd=origin)
    sha2 = _git("rev-parse", "HEAD", cwd=origin)

    monkeypatch.setattr(runner, "WORKSPACE", workspace)
    monkeypatch.setattr(runner, "WORKSPACE_LOCK_FILE", workspace / "workspace.lock")
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")

    git_calls: list[list[str]] = []
    real_run_git = runner.run_git_command

    def spy_run_git(args, repo_path, description, **kwargs):
        git_calls.append(list(args))
        return real_run_git(args, repo_path, description, **kwargs)

    monkeypatch.setattr(runner, "run_git_command", spy_run_git)

    # sha1 is already in the local clone -> fetch is skipped.
    assert runner.update_repo(sha1) is True
    assert not any(call[0] == "fetch" for call in git_calls)

    # sha2 is not yet in the local clone -> fetch runs and resolves it.
    git_calls.clear()
    assert runner.update_repo(sha2) is True
    assert any(call[0] == "fetch" for call in git_calls)
    assert _git("rev-parse", "HEAD", cwd=workspace / "infra2") == sha2

    # A branch ref ("main") still fetches even though local HEAD exists.
    git_calls.clear()
    assert runner.update_repo("main") is True
    assert any(call[0] == "fetch" for call in git_calls)


def test_preview_and_staging_use_isolated_checkouts_and_locks(
    runner, monkeypatch, tmp_path
) -> None:
    """#2428: preview uses /workspace/infra2-preview + preview locks while sharing .ref-envs."""
    assert runner.REF_ENV_KEEP == 8
    assert runner.PREVIEW_WORKSPACE_LOCK_FILE == Path("/tmp/workspace-preview.lock")
    assert runner.PREVIEW_DEPLOYMENT_LOCK_FILE == Path("/tmp/deployment-preview.lock")
    assert (
        'REF_ENV_LOCK_FILE = Path("/tmp/infra2-ref-venv.lock")'
        in SYNC_RUNNER.read_text(encoding="utf-8")
    )
    assert runner.REF_ENV_LOCK_FILE == tmp_path / "ref-venv.lock"

    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(runner, "WORKSPACE", ws)
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")

    preview_target = runner._deploy_target("preview")
    assert preview_target == (
        ws / "infra2-preview",
        runner.PREVIEW_WORKSPACE_LOCK_FILE,
        runner.PREVIEW_DEPLOYMENT_LOCK_FILE,
    )
    for env in ("staging", "production"):
        assert runner._deploy_target(env) == (
            ws / "infra2",
            runner.WORKSPACE_LOCK_FILE,
            runner.DEPLOYMENT_LOCK_FILE,
        )

    acquired_locks: list[Path] = []

    @contextmanager
    def record_lock(lock_path: Path, _desc: str):
        acquired_locks.append(lock_path)
        yield

    monkeypatch.setattr(runner, "file_lock", record_lock)
    monkeypatch.setattr(runner, "_update_repo_checkout", lambda *_a, **_k: True)
    monkeypatch.setattr(runner, "resolve_checkout_head", lambda _p: None)
    monkeypatch.setattr(runner.subprocess, "run", FakeUv())
    monkeypatch.setattr(
        runner, "_service_task_map", lambda: {"finance_report/app": "fr.sync"}
    )
    monkeypatch.setattr(
        runner,
        "run_invoke_task",
        lambda task, repo_path, *_a, **_k: {
            "task": task,
            "success": repo_path == ws / "infra2-preview",
            "stdout": "",
            "stderr": "",
        },
    )
    (ws / "infra2-preview").mkdir(parents=True)
    (ws / "infra2-preview" / "uv.lock").write_text("version = 1\n")

    res = runner.sync_services({"finance_report/app"}, ref="main", deploy_env="preview")
    assert res.success is True
    assert acquired_locks == [
        runner.PREVIEW_DEPLOYMENT_LOCK_FILE,
        runner.REF_ENV_LOCK_FILE,
    ]


def _init_two_commit_origin(tmp_path: Path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    _git("config", "user.email", "test@example.com", cwd=origin)
    _git("config", "user.name", "test", cwd=origin)
    (origin / "f.txt").write_text("v1\n")
    (origin / "uv.lock").write_text("version = 1\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "v1", cwd=origin)
    sha1 = _git("rev-parse", "HEAD", cwd=origin)
    (origin / "f.txt").write_text("v2\n")
    _git("commit", "-qam", "v2", cwd=origin)
    sha2 = _git("rev-parse", "HEAD", cwd=origin)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(
        "clone",
        "--no-recurse-submodules",
        str(origin),
        str(workspace / "infra2"),
        cwd=workspace,
    )
    _git("checkout", "--detach", sha1, cwd=workspace / "infra2")
    return workspace, sha1, sha2


def test_fast_same_sha_update_repo_skips_git_reset_clean_and_recovers_dirty(
    runner, monkeypatch, tmp_path
) -> None:
    workspace, sha1, _sha2 = _init_two_commit_origin(tmp_path)
    repo = workspace / "infra2"
    monkeypatch.setattr(runner, "WORKSPACE", workspace)
    monkeypatch.setattr(runner, "WORKSPACE_LOCK_FILE", workspace / "workspace.lock")
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")

    git_calls: list[list[str]] = []
    real_run_git = runner.run_git_command

    def spy_run_git(args, repo_path, description, **kwargs):
        git_calls.append(list(args))
        return real_run_git(args, repo_path, description, **kwargs)

    monkeypatch.setattr(runner, "run_git_command", spy_run_git)

    # Clean checkout already at sha1: skips reset, clean, fetch, and checkout.
    assert runner.update_repo(sha1) is True
    assert git_calls == []

    # Dirty checkout at sha1 must NOT take fast no-op and cleans up.
    (repo / "untracked.txt").write_text("dirty\n")
    assert runner.update_repo(sha1) is True
    assert any(call[0] == "clean" for call in git_calls)
    assert not (repo / "untracked.txt").exists()


def test_concurrent_same_sha_staging_deploys_overlap_and_same_service_serializes(
    runner, monkeypatch, tmp_path
) -> None:
    import concurrent.futures
    import threading

    workspace, sha1, sha2 = _init_two_commit_origin(tmp_path)

    real_subprocess_run = runner.subprocess.run
    fake_uv = FakeUv()

    def run_with_real_git(argv, **kwargs):
        if argv and argv[0] == "git":
            return real_subprocess_run(argv, **kwargs)
        return fake_uv(argv, **kwargs)

    monkeypatch.setattr(runner, "WORKSPACE", workspace)
    monkeypatch.setattr(runner, "WORKSPACE_LOCK_FILE", workspace / "workspace.lock")
    monkeypatch.setattr(runner, "DEPLOYMENT_LOCK_FILE", workspace / "deployment.lock")
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")
    monkeypatch.setattr(runner.subprocess, "run", run_with_real_git)
    monkeypatch.setattr(
        runner,
        "_service_task_map",
        lambda: {"finance_report/app": "fr.sync", "truealpha/app": "ta.sync"},
    )

    # 1. Two different single services on the same SHA overlap in parallel.
    overlap_barrier = threading.Barrier(2, timeout=3.0)

    def parallel_invoke(task_name, *_a, **_kw):
        overlap_barrier.wait()
        return {"task": task_name, "success": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(runner, "run_invoke_task", parallel_invoke)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            runner.sync_services,
            {"finance_report/app"},
            ref=sha1,
            deploy_env="staging",
        )
        f2 = pool.submit(
            runner.sync_services,
            {"truealpha/app"},
            ref=sha1,
            deploy_env="staging",
        )
        assert f1.result(timeout=5).success is True
        assert f2.result(timeout=5).success is True

    # 2. Same service serializes via its per-service lock.
    active = 0
    max_active = 0
    counter_lock = threading.Lock()

    def serialized_invoke(task_name, *_a, **_kw):
        nonlocal active, max_active
        with counter_lock:
            active += 1
            max_active = max(max_active, active)
        threading.Event().wait(0.05)
        with counter_lock:
            active -= 1
        return {"task": task_name, "success": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(runner, "run_invoke_task", serialized_invoke)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        s1 = pool.submit(
            runner.sync_services,
            {"finance_report/app"},
            ref=sha1,
            deploy_env="staging",
        )
        s2 = pool.submit(
            runner.sync_services,
            {"finance_report/app"},
            ref=sha1,
            deploy_env="staging",
        )
        assert s1.result(timeout=5).success is True
        assert s2.result(timeout=5).success is True
    assert max_active == 1

    # 3. A different SHA waits for active sha1 LOCK_SH reader before mutating checkout.
    reader_entered = threading.Event()
    release_reader = threading.Event()
    events: list[str] = []

    def gated_invoke(task_name, task_repo, *_a, **_kw):
        head_now = _git("rev-parse", "HEAD", cwd=task_repo)
        events.append(f"start:{task_name}:{head_now}")
        if head_now == sha1:
            reader_entered.set()
            assert release_reader.wait(timeout=3.0)
        events.append(f"end:{task_name}:{head_now}")
        return {"task": task_name, "success": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(runner, "run_invoke_task", gated_invoke)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        r_sha1 = pool.submit(
            runner.sync_services,
            {"finance_report/app"},
            ref=sha1,
            deploy_env="staging",
        )
        assert reader_entered.wait(timeout=3.0)
        r_sha2 = pool.submit(
            runner.sync_services,
            {"truealpha/app"},
            ref=sha2,
            deploy_env="staging",
        )
        threading.Event().wait(0.08)
        assert not r_sha2.done()
        release_reader.set()
        assert r_sha1.result(timeout=5).success is True
        assert r_sha2.result(timeout=5).success is True

    assert events.index(f"end:fr.sync:{sha1}") < events.index(f"start:ta.sync:{sha2}")


def test_preview_cross_checkout_import_isolation(runner, monkeypatch, tmp_path) -> None:
    ws = tmp_path / "workspace"
    staging_repo = ws / "infra2"
    preview_repo = ws / "infra2-preview"
    for root, svc, task in (
        (staging_repo, "staging/only", "staging.sync"),
        (preview_repo, "preview/only", "preview.sync"),
    ):
        (root / "common" / "deploy").mkdir(parents=True)
        (root / "common" / "__init__.py").write_text("")
        (root / "common" / "deploy" / "__init__.py").write_text("")
        (root / "common" / "deploy" / "deployer.py").write_text(
            f"def discover_services():\n    return {{{svc!r}: {task!r}}}\n"
        )
        (root / "common" / "deploy" / "dependencies.py").write_text(
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Decision:\n"
            "    selected: dict\n"
            "    dropped: set\n"
            f"def match_changed_services(files):\n    return {{{svc!r}}}\n"
            f"def explain_fanout(files):\n    return Decision(selected={{{svc!r}: 'changed'}}, dropped=set())\n"
        )

    monkeypatch.setattr(runner, "WORKSPACE", ws)
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")

    assert runner._all_services(staging_repo) == ["staging/only"]
    assert runner._service_task_map(staging_repo)["staging/only"] == "staging.sync"
    assert runner.get_changed_services_from_files(["a.py"], staging_repo) == {
        "staging/only"
    }

    # Preview checkout must NOT see staging/only even right after staging imported common.*
    assert runner._all_services(preview_repo) == ["preview/only"]
    assert "staging/only" not in runner._service_task_map(preview_repo)
    assert runner.get_changed_services_from_files(["a.py"], preview_repo) == {
        "preview/only"
    }
    # Host process's real `common` module must remain intact after isolated calls.
    from common.deploy.deployer import discover_services as real_discover

    assert "platform/redis" in real_discover()


def test_non_preview_multi_service_acquires_sorted_per_service_locks(
    runner, monkeypatch, tmp_path
) -> None:
    ws = tmp_path / "workspace"
    repo = ws / "infra2"
    repo.mkdir(parents=True)
    (repo / "uv.lock").write_text("version = 1\n")

    deployment_lock = tmp_path / "deployment.lock"
    monkeypatch.setattr(runner, "WORKSPACE", ws)
    monkeypatch.setattr(runner, "REPO_NAME", "infra2")
    monkeypatch.setattr(runner, "DEPLOYMENT_LOCK_FILE", deployment_lock)
    monkeypatch.setattr(runner, "WORKSPACE_LOCK_FILE", tmp_path / "workspace.lock")

    acquired_locks: list[Path] = []

    @contextmanager
    def record_lock(lock_path: Path, _desc: str):
        acquired_locks.append(lock_path)
        yield

    monkeypatch.setattr(runner, "file_lock", record_lock)
    monkeypatch.setattr(runner, "update_repo", lambda ref=None: True)
    monkeypatch.setattr(runner, "resolve_checkout_head", lambda _p: None)
    monkeypatch.setattr(runner.subprocess, "run", FakeUv())
    monkeypatch.setattr(
        runner,
        "_service_task_map",
        lambda: {"finance_report/app": "fr.sync", "truealpha/app": "ta.sync"},
    )
    monkeypatch.setattr(
        runner,
        "run_invoke_task",
        lambda task, *_a, **_k: {
            "task": task,
            "success": True,
            "stdout": "",
            "stderr": "",
        },
    )

    res = runner.sync_services(
        {"truealpha/app", "finance_report/app"},
        ref="main",
        deploy_env="staging",
    )
    assert res.success is True

    expected_fr_lock = tmp_path / "deployment-staging-finance_report__app.lock"
    expected_ta_lock = tmp_path / "deployment-staging-truealpha__app.lock"
    assert (
        runner._service_lock_path("staging", {"finance_report/app"}, deployment_lock)[0]
        == expected_fr_lock
    )
    assert acquired_locks == [
        runner.REF_ENV_LOCK_FILE,
        expected_fr_lock,
        expected_ta_lock,
    ]


def test_checkout_read_lock_fails_closed_after_three_unverified_attempts(
    runner, monkeypatch, tmp_path
) -> None:
    repo = tmp_path / "workspace" / "infra2"
    repo.mkdir(parents=True)
    ws_lock = tmp_path / "workspace.lock"
    calls = 0

    def fake_update() -> bool:
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(runner, "_checkout_matches_exact_ref", lambda *_a: False)

    with runner._checkout_read_lock(
        repo,
        ws_lock,
        "a" * 40,
        update_fn=fake_update,
        update_fn_is_default=True,
    ) as updated:
        assert updated is False

    assert calls == 3
