"""Smoke coverage for side-effect-light CLI helper modules."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from common.tests.fakes import FakeSecrets
from common.core import local_init
from tools import dokploy_env, env_tool

ROOT = Path(__file__).resolve().parents[2]


class FakeDokployClient:
    def __init__(self):
        self.environments = []
        self.compose = None
        self.compose_env = ""
        self.latest_deployment = None
        self.compose_details = {}
        self.ensure_calls = []

    def list_environments(self, project):
        return self.environments

    def ensure_environment(self, project, env_name, description=""):
        self.ensure_calls.append((project, env_name, description))
        return {"environmentId": "env-1", "name": env_name}, True

    def find_compose_by_name(self, name, project_name="platform", env_name=None):
        return self.compose

    def get_compose_env(self, compose_id):
        return self.compose_env

    def get_latest_deployment(self, compose_id):
        return self.latest_deployment

    def get_compose(self, compose_id):
        return self.compose_details


def test_local_init_check_command_handles_success_and_errors(monkeypatch) -> None:
    monkeypatch.setattr(
        local_init.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    assert local_init._check_command("vault version") is True

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("vault", timeout=10)

    monkeypatch.setattr(local_init.subprocess, "run", raise_timeout)
    assert local_init._check_command("vault version") is False


def test_local_init_collects_cli_status(monkeypatch) -> None:
    monkeypatch.setattr(local_init, "_check_command", lambda cmd: cmd.startswith("op"))

    results = local_init._collect_cli_status()

    assert ("op", True, "https://developer.1password.com/docs/cli") in results
    assert any(name == "vault" and ok is False for name, ok, _docs in results)


def test_required_uv_reads_the_pin_and_fails_soft(tmp_path) -> None:
    pin = tmp_path / "pyproject.toml"
    pin.write_text('[tool.uv]\nrequired-version = " ==1.2.3 "\n', encoding="utf-8")
    assert local_init._required_uv(pin) == "==1.2.3"

    pin.write_text('[tool.uv]\nfoo = "bar"\n', encoding="utf-8")
    assert local_init._required_uv(pin) is None
    pin.write_text("[tool.uv\n", encoding="utf-8")
    assert local_init._required_uv(pin) is None
    assert local_init._required_uv(tmp_path / "missing.toml") is None
    # The repository's own pyproject.toml declares one.
    assert (local_init._required_uv() or "").startswith("==")


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        ("uv 0.9.18\n", 0, "0.9.18"),
        ("uv 0.11.32 (a1b2c3d4e 2026-07-23 x86_64-unknown-linux-gnu)\n", 0, "0.11.32"),
        ("uv 0.9.18\n", 2, None),
        ("something else\n", 0, None),
    ],
)
def test_installed_uv_parses_the_version_output(
    monkeypatch, stdout: str, returncode: int, expected: str | None
) -> None:
    monkeypatch.setattr(
        local_init.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=stdout, returncode=returncode),
    )
    assert local_init._installed_uv() == expected


def test_installed_uv_is_none_when_uv_cannot_run(monkeypatch) -> None:
    def missing(*args, **kwargs):
        raise FileNotFoundError("uv")

    monkeypatch.setattr(local_init.subprocess, "run", missing)
    assert local_init._installed_uv() is None


def test_uv_status_ok_when_the_installed_uv_is_the_pinned_one() -> None:
    level, lines = local_init._uv_status("==1.2.3", "1.2.3")
    assert level == "ok"
    assert len(lines) == 1


def test_uv_status_names_the_pinned_install_when_the_version_differs() -> None:
    """`uv` on PATH is not enough: another version is refused by uv itself."""
    for installed in ("1.2.4", "0.11.32", None):
        level, lines = local_init._uv_status("==1.2.3", installed)
        text = "\n".join(lines)
        assert level == "warn"
        # The commands come from the pin, so a bump of the pin cannot leave them stale.
        assert 'pip install "uv==1.2.3"' in text
        assert "uv self update 1.2.3" in text
        assert "astral.sh/uv/install.sh" not in text


def test_uv_status_leaves_a_range_pin_to_uv() -> None:
    level, lines = local_init._uv_status(">=1.2,<1.3", "1.2.9")
    assert level == "info"
    assert "uv self update" not in "\n".join(lines)
    level, lines = local_init._uv_status(">=1.2,<1.3", None)
    assert level == "warn"
    assert 'pip install "uv>=1.2,<1.3"' in "\n".join(lines)


def test_uv_status_warns_when_there_is_no_pin_to_compare() -> None:
    level, lines = local_init._uv_status(None, "1.2.3")
    assert level == "warn"
    assert "required-version" in lines[0]


def test_local_init_prints_the_uv_check_with_its_brackets(monkeypatch, capsys) -> None:
    """What `init` shows: Rich reads `[tool.uv]` as a style tag and would drop it from the text."""
    monkeypatch.setattr(local_init, "_check_command", lambda cmd: True)
    monkeypatch.setattr(local_init, "_collect_cli_status", lambda: [])
    monkeypatch.setattr(local_init, "_print_cli_status", lambda results: True)
    monkeypatch.setattr(local_init, "_required_uv", lambda *a: "==1.2.3")

    monkeypatch.setattr(local_init, "_installed_uv", lambda: "0.11.32")
    local_init.init.body(None)
    out = capsys.readouterr().out
    assert "uv 0.11.32 installed but pyproject.toml requires uv==1.2.3" in out
    assert 'pip install "uv==1.2.3"' in out

    monkeypatch.setattr(local_init, "_installed_uv", lambda: "1.2.3")
    local_init.init.body(None)
    assert "matches [tool.uv] required-version ==1.2.3" in capsys.readouterr().out


def test_local_init_status_reads_vault_root_token_item(monkeypatch) -> None:
    calls: list[tuple[str | None, str]] = []

    class FakeOpSecrets:
        INIT_ITEM = "init/env_vars"

        def __init__(self, item: str | None = None) -> None:
            self.item = item

        def get_all(self) -> dict[str, str]:
            return {"VPS_HOST": "h", "INTERNAL_DOMAIN": "example.org"}

        def get(self, field: str) -> str:
            calls.append((self.item, field))
            return (
                "tok"
                if (self.item, field) == ("bootstrap/vault/Root Token", "Root Token")
                else ""
            )

    monkeypatch.setattr("common.security.store.OpSecrets", FakeOpSecrets)
    local_init.phase.body(None)
    assert ("bootstrap/vault/Root Token", "Root Token") in calls


def test_env_tool_validates_type_values() -> None:
    assert env_tool._validate_type("bootstrap") == "bootstrap"
    assert env_tool._validate_type(None) is None
    assert env_tool._validate_type("invalid") is None


def test_env_tool_get_and_set_secret_use_selected_backend(monkeypatch) -> None:
    secrets = FakeSecrets({"TOKEN": "secret"})
    monkeypatch.setattr(env_tool, "get_secrets", lambda *args, **kwargs: secrets)

    env_tool.get.body(
        None,
        "TOKEN",
        project="platform",
        service="app",
        env="staging",
        credential_type="app_vars",
    )
    # Vault (app_vars) is written by the deploy-time supply; a hand write is break-glass.
    env_tool.set_secret.body(
        None,
        "TOKEN=new",
        project="platform",
        service="app",
        env="staging",
        credential_type="app_vars",
    )
    assert secrets.set_calls == []
    env_tool.set_secret.body(
        None,
        "TOKEN=new",
        project="platform",
        service="app",
        env="staging",
        credential_type="app_vars",
        break_glass=True,
    )
    assert secrets.set_calls == [("TOKEN", "new")]
    # 1Password (root_vars) writes stay routine
    env_tool.set_secret.body(
        None,
        "TOKEN=human",
        project="platform",
        service="app",
        env="staging",
        credential_type="root_vars",
    )
    assert secrets.set_calls == [("TOKEN", "new"), ("TOKEN", "human")]


def test_env_tool_rejects_bad_set_format(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        env_tool, "get_secrets", lambda *args, **kwargs: calls.append(args)
    )

    env_tool.set_secret.body(None, "TOKEN", credential_type="app_vars")

    assert calls == []


def test_dokploy_env_list_and_ensure_use_client(monkeypatch) -> None:
    client = FakeDokployClient()
    client.environments = [
        {"name": "production", "isDefault": True, "environmentId": "env-prod"}
    ]
    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: client)

    dokploy_env.env_list.body(None, project="platform", host="cloud.example.test")
    dokploy_env.env_ensure.body(
        None,
        project="platform",
        env="Staging",
        description="staging env",
        host="cloud.example.test",
    )

    assert client.ensure_calls == [("platform", "staging", "staging env")]


def test_dokploy_logs_fails_fast_when_compose_or_host_missing(monkeypatch) -> None:
    client = FakeDokployClient()
    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: client)
    monkeypatch.setattr(dokploy_env, "get_env", lambda env_name=None: {})

    dokploy_env.logs.body(None, "app", project="platform")

    client.compose = {"composeId": "compose-1"}
    dokploy_env.logs.body(None, "app", project="platform")


def test_dokploy_logs_runs_deployment_tail(monkeypatch) -> None:
    client = FakeDokployClient()
    client.compose = {"composeId": "compose-1"}
    client.latest_deployment = {
        "deploymentId": "deploy-1",
        "logPath": "/tmp/deploy.log",
    }
    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: client)
    monkeypatch.setattr(
        dokploy_env,
        "get_env",
        lambda env_name=None: {
            "VPS_HOST": "vps.example.test",
            "INTERNAL_DOMAIN": "example.test",
        },
    )
    context = SimpleNamespace(commands=[])
    context.run = lambda cmd: context.commands.append(cmd)

    dokploy_env.logs.body(context, "app", project="platform", deployment=True, tail=25)

    assert context.commands == [
        "ssh root@vps.example.test 'tail -n 25 /tmp/deploy.log'"
    ]


def test_dokploy_logs_without_an_environment_fails_closed(monkeypatch) -> None:
    """A bare `invoke dokploy.logs` has no environment: it must not default to production."""
    from common.core.environ import EnvironmentNotSetError

    monkeypatch.setattr(
        dokploy_env, "get_dokploy", lambda host=None: FakeDokployClient()
    )

    with pytest.raises(EnvironmentNotSetError, match="INFRA_ENVIRONMENT"):
        dokploy_env.logs.body(None, "app", project="platform")


def test_dokploy_logs_named_environment_selects_the_config(monkeypatch) -> None:
    """`--env staging` is enough: the task asks for staging's config, not the process's."""
    client = FakeDokployClient()
    client.compose = {"composeId": "compose-1"}
    client.latest_deployment = {
        "deploymentId": "deploy-1",
        "logPath": "/tmp/deploy.log",
    }
    requested: list[str | None] = []

    def fake_get_env(env_name=None):
        requested.append(env_name)
        return {"VPS_HOST": "vps.example.test", "INTERNAL_DOMAIN": "example.test"}

    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: client)
    monkeypatch.setattr(dokploy_env, "get_env", fake_get_env)
    context = SimpleNamespace(run=lambda cmd: None)

    dokploy_env.logs.body(
        context, "app", project="platform", env="staging", deployment=True
    )

    assert requested == ["staging"]


def test_platform_dir_does_not_shadow_stdlib_platform() -> None:
    """Ensure the repository platform directory does not shadow stdlib platform."""
    assert not (ROOT / "platform" / "__init__.py").exists()
    res1 = subprocess.run(
        [sys.executable, "tools/preview_leak_check.py", "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0
    res2 = subprocess.run(
        [sys.executable, "tools/dokploy_config_drift.py", "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0
