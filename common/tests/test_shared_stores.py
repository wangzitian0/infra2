"""Tests for generic shared Postgres and S3 bucket provisioning (#2239 Slice 5)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from common.deploy import shared_stores
from common.tests.conftest import load_repo_module

ROOT = Path(__file__).resolve().parents[2]
VALID_PW = "AbCdEfGhIjKlMnOpQrStUvWx01234567"


def test_shared_postgres_sql_generates_idempotent_role_db_and_ownership() -> None:
    sql = shared_stores.shared_postgres_sql(
        [("todo_v4_15_app", "todo_v4_15")], VALID_PW
    )
    normalized = " ".join(sql.split())
    assert "SET log_min_error_statement = 'panic';" in normalized
    assert (
        "IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'todo_v4_15_app')"
        in normalized
    )
    assert (
        f"ALTER ROLE todo_v4_15_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 20 PASSWORD '{VALID_PW}';"
        in normalized
    )
    assert "SELECT 'CREATE DATABASE todo_v4_15 OWNER todo_v4_15_app'" in normalized
    assert "\\connect todo_v4_15" in sql
    assert "OWNER TO %I" in sql


def test_shared_postgres_sql_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="password"):
        shared_stores.shared_postgres_sql([("app_role", "app_db")], "bad'pw")
    with pytest.raises(ValueError, match="identifier"):
        shared_stores.shared_postgres_sql([("bad-role", "app_db")], VALID_PW)
    with pytest.raises(ValueError, match="at least one"):
        shared_stores.shared_postgres_sql([], VALID_PW)


def test_ensure_shared_postgres_retries_and_redacts_password(monkeypatch) -> None:
    monkeypatch.setattr(
        shared_stores,
        "get_env",
        lambda _env=None: {"ENV": "staging", "ENV_SUFFIX": "-staging"},
    )
    calls: list[tuple[str, str]] = []
    slept: list[float] = []
    errors: list[str] = []

    def flaky_host(cmd: str, *, in_stream=None):
        calls.append((cmd, in_stream.read()))
        if len(calls) < 2:
            return SimpleNamespace(failed=True, stderr=f"PASSWORD '{VALID_PW}' failed")
        return SimpleNamespace(failed=False, stderr="")

    ok = shared_stores.ensure_shared_postgres(
        MagicMock(),
        env="staging",
        pairs=[("todo_v4_15_app", "todo_v4_15")],
        password=VALID_PW,
        on_host=flaky_host,
        attempts=3,
        retry_seconds=0.5,
        sleep_fn=slept.append,
        error_fn=errors.append,
    )
    assert ok is True
    assert len(calls) == 2
    assert slept == [0.5]
    assert not errors

    def always_fail(cmd: str, *, in_stream=None):
        return SimpleNamespace(failed=True, stderr=f"ERROR near PASSWORD '{VALID_PW}'")

    ok_fail = shared_stores.ensure_shared_postgres(
        MagicMock(),
        env="staging",
        pairs=[("todo_v4_15_app", "todo_v4_15")],
        password=VALID_PW,
        on_host=always_fail,
        attempts=2,
        retry_seconds=0.0,
        sleep_fn=slept.append,
        error_fn=errors.append,
    )
    assert ok_fail is False
    assert errors
    assert VALID_PW not in errors[-1]
    assert "<redacted>" in errors[-1]


class _FakeVaultStore:
    def __init__(self, data: dict[str, str]) -> None:
        self.data = dict(data)
        self.writes: list[dict[str, str]] = []

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set_many(self, values: dict[str, str]) -> bool:
        self.writes.append(dict(values))
        self.data.update(values)
        return True


def test_ensure_shared_s3_bucket_with_existing_creds_runs_mc_mb_only(
    monkeypatch,
) -> None:
    app_store = _FakeVaultStore(
        {
            "S3_ACCESS_KEY": "ak_existing",
            "S3_SECRET_KEY": "sk_existing",
            "S3_BUCKET": "todo-v4-15-staging",
        }
    )
    root_store = _FakeVaultStore(
        {"root_user": "admin", "root_password": "RootSecretValue123456"}
    )

    def fake_get_secrets(project, service=None, env="production"):
        if project == "platform":
            return root_store
        return app_store

    monkeypatch.setattr(shared_stores, "get_secrets", fake_get_secrets)
    monkeypatch.setattr(
        shared_stores,
        "get_env",
        lambda _env=None: {"ENV": "staging", "ENV_SUFFIX": "-staging"},
    )
    cmds: list[tuple[str, str | None]] = []

    def fake_host(cmd: str, *, in_stream=None):
        cmds.append((cmd, in_stream.read() if in_stream is not None else None))
        return SimpleNamespace(failed=False, stderr="")

    ok, changed = shared_stores.ensure_shared_s3_bucket(
        MagicMock(),
        env="staging",
        bucket="todo-v4-15-staging",
        vault_project="todo_v4_15",
        vault_service="app",
        on_host=fake_host,
    )
    assert ok is True
    assert changed == ()
    assert len(cmds) == 3
    alias_cmd, alias_stdin = cmds[0]
    assert "mc alias import local /dev/stdin" in alias_cmd
    assert json.loads(alias_stdin)["secretKey"] == "RootSecretValue123456"
    assert "mc mb local/todo-v4-15-staging --ignore-existing" in cmds[1][0]
    assert "mc anonymous set none local/todo-v4-15-staging" in cmds[2][0]
    assert not app_store.writes


def test_ensure_shared_s3_bucket_creates_scoped_creds_and_persists_to_vault(
    monkeypatch,
) -> None:
    app_store = _FakeVaultStore({})
    root_store = _FakeVaultStore(
        {"root_user": "admin", "root_password": "RootSecretValue123456"}
    )

    def fake_get_secrets(project, service=None, env="production"):
        if project == "platform":
            return root_store
        return app_store

    monkeypatch.setattr(shared_stores, "get_secrets", fake_get_secrets)
    monkeypatch.setattr(
        shared_stores,
        "get_env",
        lambda _env=None: {"ENV": "staging", "ENV_SUFFIX": "-staging"},
    )
    monkeypatch.setattr(
        shared_stores,
        "generate_password",
        lambda _n=32: "GeneratedS3SecretValue1234567890",
    )
    cmds: list[tuple[str, str | None]] = []

    def fake_host(cmd: str, *, in_stream=None):
        cmds.append((cmd, in_stream.read() if in_stream is not None else None))
        return SimpleNamespace(failed=False, stderr="")

    ok, changed = shared_stores.ensure_shared_s3_bucket(
        MagicMock(),
        env="staging",
        bucket="todo-v4-15-staging",
        vault_project="todo_v4_15",
        vault_service="app",
        on_host=fake_host,
        public_download=True,
    )
    assert ok is True
    assert changed == ("S3_ACCESS_KEY", "S3_BUCKET", "S3_SECRET_KEY")
    assert "mc anonymous set download local/todo-v4-15-staging" in cmds[2][0]
    assert "mc admin user add" in cmds[3][0]
    assert cmds[3][1] == "todo_v4_15_staging\nGeneratedS3SecretValue1234567890\n"
    assert "mc admin policy create" in cmds[4][0]
    assert "arn:aws:s3:::todo-v4-15-staging/*" in (cmds[4][1] or "")
    assert "mc admin policy attach" in cmds[5][0]
    assert app_store.data == {
        "S3_ACCESS_KEY": "todo_v4_15_staging",
        "S3_SECRET_KEY": "GeneratedS3SecretValue1234567890",
        "S3_BUCKET": "todo-v4-15-staging",
    }

    # Verify env="prod" normalizes to "production" for platform root credentials.
    seen_root_envs: list[str] = []

    def track_root(project, service=None, env="production"):
        if project == "platform":
            seen_root_envs.append(env)
            return root_store
        return _FakeVaultStore(
            {"S3_ACCESS_KEY": "ak", "S3_SECRET_KEY": "sk", "S3_BUCKET": "b"}
        )

    monkeypatch.setattr(shared_stores, "get_secrets", track_root)
    monkeypatch.setattr(
        shared_stores,
        "get_env",
        lambda _env=None: {"ENV": "production", "ENV_SUFFIX": ""},
    )
    ok_prod, _ = shared_stores.ensure_shared_s3_bucket(
        MagicMock(),
        env="prod",
        bucket="b",
        vault_project="todo_v4_15",
        vault_service="app",
        on_host=fake_host,
    )
    assert ok_prod is True
    assert seen_root_envs == ["production"]


class _FakeSshHost:
    def __init__(self, ok: bool = True, stderr: str = "") -> None:
        self.commands: list[str] = []
        self.stdin: list[str] = []
        self._ok, self._stderr = ok, stderr

    def run(
        self,
        command: str,
        in_stream=None,
        hide: bool = True,
        warn: bool = True,
        **kwargs,
    ):
        self.commands.append(command)
        self.stdin.append(in_stream.read() if in_stream is not None else "")
        return SimpleNamespace(
            ok=self._ok, failed=not self._ok, stdout="", stderr=self._stderr
        )


def test_todo_v4_15_policy_never_reads_superuser_secrets() -> None:
    """Canary App policy must not read Postgres, MinIO/S3 root, or alerting secrets."""
    policy = (ROOT / "todo_v4_15/todo_v4_15/10.app/vault-policy.hcl").read_text(
        encoding="utf-8"
    )
    paths = set(re.findall(r'path "([^"]+)"', policy))
    assert "secret/data/todo_v4_15/{{env}}/app" in paths
    assert "secret/data/platform/{{env}}/redis" in paths
    for forbidden in ("postgres", "minio", "s3", "alerting"):
        assert not any(forbidden in path for path in paths), (forbidden, paths)


def test_ensure_shared_postgres_runs_sql_over_stdin_so_password_never_hits_argv() -> (
    None
):
    """Shared Postgres provisioning pipes SQL over stdin so passwords never appear in argv."""
    host = _FakeSshHost()
    ok = shared_stores.ensure_shared_postgres(
        host,
        env="staging",
        pairs=[("todo_v4_15_app", "todo_v4_15")],
        password=VALID_PW,
        label="todo_v4_15/app",
        env_dict={
            "ENV": "staging",
            "ENV_SUFFIX": "-staging",
            "VPS_HOST": "vps.example",
        },
    )
    assert ok is True
    (command,) = host.commands
    assert command.startswith("ssh root@vps.example ")
    assert "docker exec -i platform-postgres-staging psql -U postgres" in command
    assert "ON_ERROR_STOP=1" in command
    assert VALID_PW not in command
    assert VALID_PW in host.stdin[0]
    assert host.stdin[0] == shared_stores.shared_postgres_sql(
        [("todo_v4_15_app", "todo_v4_15")], VALID_PW
    )


def test_ensure_shared_stores_fails_closed_when_postgres_password_missing_in_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deployer._ensure_shared_stores fails closed without running SSH when Vault lacks Postgres password."""
    deploy_mod = load_repo_module(
        ROOT / "todo_v4_15/todo_v4_15/10.app/deploy.py",
        "todo_v4_15_app_deploy_shared_stores",
    )
    deployer = deploy_mod.AppDeployer
    monkeypatch.setattr(
        deployer,
        "_env_for",
        classmethod(
            lambda cls, _env=None: {
                "ENV": "staging",
                "ENV_SUFFIX": "-staging",
                "VPS_HOST": "vps.example",
            }
        ),
    )
    monkeypatch.setattr(
        deployer,
        "secrets_backend",
        classmethod(lambda cls, env=None: _FakeVaultStore({})),
    )
    host = _FakeSshHost()
    ok, changed = deployer._ensure_shared_stores(host, "staging")
    assert ok is False
    assert changed == ()
    assert host.commands == []
