"""Tests for the pre-deploy schema gate's SSH/docker wiring (#698, #1824, TODOWRITE:20).

No live SSH/docker here. ``runner`` is a fake that records the exact commands and
returns a canned result, so these tests examine the command and the fail-closed
decision in isolation. The ``_LAUNCHER`` tests run the launcher in a real Python
subprocess against a stub SDK and against the installed SDK.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from common.deploy import schema_gate as sg

FIXED_FINANCE_REPORT_COMPOSE = (
    Path(__file__).parents[2] / "finance_report/finance_report/10.app/compose.yaml"
)


class FakeRunner:
    """Records every call; replays canned CompletedProcess-shaped results in order."""

    def __init__(self, results):
        self._results = list(results)
        self.calls: list[dict] = []

    def __call__(self, args, **kwargs):
        self.calls.append({"args": args, **kwargs})
        return self._results.pop(0)


def _ok(stdout="", stderr=""):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)


def _fail(code, stdout="", stderr=""):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


# The answer of ``docker pull`` on the host: the gate pulls before the check.
_PULLED = _ok()


# --- gate_applies -----------------------------------------------------------------


def test_gate_applies_true_for_a_service_whose_manifest_declares_schema_check():
    manifest = json.dumps(
        {
            "schema_version": 3,
            "service": "todo_v4_16/app",
            "checks": [],
            "schema_check": {
                "image_repository": "ghcr.io/wangzitian0/infra2-canary-todo",
                "metadata": "canary_schema:METADATA",
            },
        }
    ).encode("utf-8")
    assert (
        sg.gate_applies(
            "todo_v4_16/app",
            source_sha="a" * 40,
            manifest_fetcher=lambda _url: manifest,
        )
        is True
    )


def test_gate_applies_false_for_an_unregistered_service():
    # Without source_sha + a manifest declaration no service is gated (#2464).
    assert sg.gate_applies("finance_report/app") is False
    assert sg.gate_applies("todo_v4_16/app") is False
    assert sg.gate_applies("todo_v4_17/app") is False
    assert sg.gate_applies("truealpha/app") is False
    assert sg.gate_applies("platform/redis") is False


# --- SSH argv construction ----------------------------------------------------------


def test_ssh_args_uses_watchdog_key_port_user_when_provisioned(monkeypatch):
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_KEY_PATH", "/tmp/key")
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_PORT", "2222")
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_USER", "deploy")
    args = sg._ssh_args("1.2.3.4")
    assert "-i" in args and args[args.index("-i") + 1] == "/tmp/key"
    assert "-p" in args and args[args.index("-p") + 1] == "2222"
    assert args[-1] == "deploy@1.2.3.4"


def test_ssh_args_omits_key_and_port_flags_when_absent(monkeypatch):
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_KEY_PATH", raising=False)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_PORT", raising=False)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_USER", raising=False)
    args = sg._ssh_args("1.2.3.4")
    assert "-i" not in args
    assert "-p" not in args
    assert args[-1] == "root@1.2.3.4"  # default user


def test_ssh_args_sets_keepalive_options(monkeypatch):
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_KEY_PATH", raising=False)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_PORT", raising=False)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_USER", raising=False)
    args = sg._ssh_args("1.2.3.4")
    pairs = list(zip(args, args[1:]))
    assert ("-o", "ServerAliveInterval=15") in pairs
    assert ("-o", "ServerAliveCountMax=3") in pairs


def test_ssh_host_prefers_watchdog_host_over_vps_host(monkeypatch):
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_HOST", "watchdog.example")
    monkeypatch.setenv("VPS_HOST", "vps.example")
    assert sg._ssh_host() == "watchdog.example"


def test_ssh_host_falls_back_to_vps_host(monkeypatch):
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_HOST", raising=False)
    monkeypatch.setenv("VPS_HOST", "vps.example")
    assert sg._ssh_host() == "vps.example"


def test_ssh_host_raises_without_either_env_var(monkeypatch):
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_HOST", raising=False)
    monkeypatch.delenv("VPS_HOST", raising=False)
    with pytest.raises(sg.SchemaGateError, match="no VPS host"):
        sg._ssh_host()


# --- vault-agent container resolution ------------------------------------------------


def test_vault_agent_container_resolves_from_the_real_compose_file():
    from common.deploy.compose_compile import load_stack
    from common.deploy.in_service import container_names

    # The compiled text holds the sidecar of the x-infra2 stack (#1822 Slice 3).
    text = load_stack(FIXED_FINANCE_REPORT_COMPOSE).compiled

    assert container_names(text, "-staging")["vault-agent"] == (
        "finance_report-app-vault-agent-staging"
    )
    name = sg._vault_agent_container(
        "finance_report/app",
        "finance_report/finance_report/10.app/compose.yaml",
        "-staging",
    )
    assert name == "finance_report-app-vault-agent-staging"


def test_vault_agent_container_raises_when_compose_declares_none(tmp_path):
    compose = tmp_path / "compose.yaml"
    compose.write_text("services:\n  backend:\n    container_name: x\n")
    # An ABSOLUTE compose_path: Path(REPO_ROOT) / <absolute> resolves to the absolute
    # path outright (pathlib's own `/` semantics), so this needs no REPO_ROOT patching.
    with pytest.raises(sg.SchemaGateError, match="declares no 'vault-agent'"):
        sg._vault_agent_container("some/service", str(compose), "")


# --- DATABASE_URL retrieval -----------------------------------------------------------


def test_read_database_url_parses_the_rendered_secrets_file():
    runner = FakeRunner(
        [_ok(stdout='OTHER=1\nDATABASE_URL="postgresql+asyncpg://u:p@h:5432/db"\n')]
    )
    url = sg._read_database_url("1.2.3.4", "vault-agent-x", runner=runner, timeout=5)
    assert url == "postgresql+asyncpg://u:p@h:5432/db"
    call = runner.calls[0]
    assert call["args"][0] == "ssh"
    assert "docker exec vault-agent-x" in call["args"][-1]
    assert call["timeout"] == 5


def test_read_database_url_raises_on_ssh_failure():
    runner = FakeRunner([_fail(255, stderr="ssh: connect refused")])
    with pytest.raises(sg.SchemaGateError, match="could not read the rendered secrets"):
        sg._read_database_url("1.2.3.4", "vault-agent-x", runner=runner, timeout=5)


def test_read_database_url_failure_never_echoes_captured_stdout():
    """The command reads /vault/secrets/.env -- a rendered secrets file. A failure
    exception must never carry its stdout, or one failed read could print a real
    credential straight into a public GitHub Actions step log."""
    secret_marker = "sk-live-SECRET-DO-NOT-LEAK-1234567890"
    runner = FakeRunner(
        [_fail(1, stdout=f'DATABASE_URL="postgresql://u:{secret_marker}@h/db"\n')]
    )
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg._read_database_url("1.2.3.4", "vault-agent-x", runner=runner, timeout=5)
    message = str(exc_info.value)
    assert secret_marker not in message
    # still identifies the failing step + exit code for ops triage -- withholding the
    # secret content must not degrade into withholding everything.
    assert "vault-agent-x" in message
    assert "1.2.3.4" in message
    assert "exit 1" in message


def test_read_database_url_failure_never_echoes_captured_stderr():
    """Same guarantee for stderr -- the old code fell back to it when stdout was
    empty, which is exactly as capable of carrying rendered secret content."""
    secret_marker = "sk-live-SECRET-DO-NOT-LEAK-in-stderr"
    runner = FakeRunner([_fail(2, stderr=f"partial read: {secret_marker}")])
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg._read_database_url("1.2.3.4", "vault-agent-x", runner=runner, timeout=5)
    assert secret_marker not in str(exc_info.value)


def test_read_database_url_raises_when_key_is_absent():
    runner = FakeRunner([_ok(stdout="OTHER=1\n")])
    with pytest.raises(sg.SchemaGateError, match="rendered no DATABASE_URL"):
        sg._read_database_url("1.2.3.4", "vault-agent-x", runner=runner, timeout=5)


# --- run_schema_gate: the fail-closed decision ----------------------------------------


_FINANCE_TEST_SPEC = sg.SchemaCheckSpec(
    image_repository="ghcr.io/wangzitian0/finance_report-backend",
    metadata="src.database:Base.metadata",
    imports=(
        "src.counter.extension.sql",
        "src.identity.extension.sql",
        "src.orm_registry",
        "src.platform.extension.sql",
    ),
    alembic_config="alembic.ini",
)


def _gate_kwargs(**overrides):
    kwargs = dict(
        service="finance_report/app",
        compose_path="finance_report/finance_report/10.app/compose.yaml",
        env_suffix="-staging",
        image_ref="abc1234",
        host="1.2.3.4",
        spec=_FINANCE_TEST_SPEC,
    )
    kwargs.update(overrides)
    return kwargs


def test_run_schema_gate_returns_rollback_class_on_a_clean_pass():
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="Pre-deploy schema check verified...\nROLLBACK_CLASS: A\n"),
        ]
    )
    result = sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert result == "A"


def test_run_schema_gate_docker_command_runs_the_sdk_check_with_the_spec_options():
    url = "postgresql://u:p@h:5432/db"
    runner = FakeRunner(
        [
            _ok(stdout=f'DATABASE_URL="{url}"\n'),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: A\n"),
        ]
    )
    sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    docker_call = runner.calls[2]
    assert docker_call["args"][0] == "ssh"
    assert docker_call["args"][-2] == "root@1.2.3.4"
    assert shlex.split(docker_call["args"][-1]) == [
        "timeout",
        "-k",
        "10",
        "5",
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network",
        "dokploy-network",
        "--memory=1g",
        "--cpus=1",
        "--entrypoint",
        "python3",
        "ghcr.io/wangzitian0/finance_report-backend:abc1234",
        "-c",
        sg._LAUNCHER,
        "--metadata",
        "src.database:Base.metadata",
        "--import",
        "src.counter.extension.sql",
        "--import",
        "src.identity.extension.sql",
        "--import",
        "src.orm_registry",
        "--import",
        "src.platform.extension.sql",
        "--alembic-config",
        "alembic.ini",
        "--label",
        "finance_report/app",
        "--timeout",
        "30",
    ]
    # The database URL travels on stdin only; the launcher adds it as --db-url.
    assert docker_call["input"] == f"{url}\n"
    assert url not in docker_call["args"][-1]
    assert docker_call["timeout"] == 5


def test_run_schema_gate_blocked_message_includes_the_rollback_class_when_present():
    """The blocked path is exactly when an operator most wants the classification --
    it must not depend on the raw diagnostic dump happening to still contain the line
    after truncation (#783 review). ROLLBACK_CLASS is printed FIRST here and the dump
    is truncated to its last 2000 chars, so a plain "is the raw text present somewhere"
    check would pass by accident even without parsing it out explicitly; put enough
    filler after it that only an explicit parse (of the FULL, untruncated stdout)
    survives the truncation.
    """
    stdout = "ROLLBACK_CLASS: C\n" + ("noise " * 400)  # > 2000 chars of trailing filler
    assert stdout.strip()[-2000:].count("ROLLBACK_CLASS") == 0  # verifies the setup
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(1, stdout=stdout),
        ]
    )
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert "(ROLLBACK_CLASS: C)" in str(exc_info.value)


def test_run_schema_gate_blocks_on_exit_1_discrepancy():
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(1, stdout="ERROR: Schema discrepancies found\nROLLBACK_CLASS: C\n"),
        ]
    )
    with pytest.raises(
        sg.SchemaGateError, match="BLOCKED finance_report/app \\(exit 1\\)"
    ) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert exc_info.value.verdict == sg.VERDICT_BLOCKED == "BLOCKED"


def test_run_schema_gate_blocks_on_exit_3_not_evaluated():
    """#718 review: NOT EVALUATED must block exactly like a real discrepancy."""
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(3, stderr="NOT EVALUATED — deploy blocked: no database URL"),
        ]
    )
    with pytest.raises(
        sg.SchemaGateError, match="NOT EVALUATED finance_report/app \\(exit 3\\)"
    ) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert exc_info.value.verdict == sg.VERDICT_NOT_EVALUATED == "NOT EVALUATED"


def test_run_schema_gate_blocks_on_an_unexpected_exit_code():
    """Not just 1/3 -- ANY non-zero (e.g. a docker-level failure) blocks too."""
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(125, stderr="docker: Error response from daemon: no such image"),
        ]
    )
    with pytest.raises(sg.SchemaGateError, match="NO VERDICT .*exit 125") as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert exc_info.value.verdict == sg.VERDICT_NO_VERDICT


def test_run_schema_gate_pulls_the_image_before_the_check_under_the_pull_timeout():
    """The pull has its own bound, so the check timeout holds only the check.

    On 2026-12-11 the first pull of a new 157.6 MB Canary image took about 15 minutes
    (the host read GHCR at 171 kB/s). With one 300 s timeout for the pull and the check,
    the gate stopped a correct deploy with no verdict.
    """
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: A\n"),
        ]
    )
    result = sg.run_schema_gate(
        **_gate_kwargs(runner=runner, timeout=5, pull_timeout=3300)
    )
    assert result == "A"
    pull_call, check_call = runner.calls[1], runner.calls[2]
    assert pull_call["args"][-2] == "root@1.2.3.4"
    assert pull_call["args"][-1] == (
        "docker image inspect ghcr.io/wangzitian0/finance_report-backend:abc1234 >/dev/null 2>&1 || "
        "timeout -k 10 3300 docker pull --quiet ghcr.io/wangzitian0/finance_report-backend:abc1234"
    )
    assert pull_call["timeout"] == 3300
    assert "--pull=never" in shlex.split(check_call["args"][-1])
    assert check_call["timeout"] == 5


def test_run_schema_gate_stops_with_no_verdict_and_no_check_when_the_pull_fails():
    def timed_out(args, **kwargs):
        if "docker exec" in args[-1]:
            return _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n')
        raise subprocess.TimeoutExpired(
            cmd=args, timeout=kwargs["timeout"], stderr=b"pulling layer sha256:abc"
        )

    with pytest.raises(
        sg.SchemaGateError,
        match="pull of .* did not finish \\(TimeoutExpired\\) within 7s.*pulling layer",
    ) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=timed_out, timeout=5, pull_timeout=7))
    assert exc_info.value.verdict == sg.VERDICT_NO_VERDICT

    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _fail(1, stderr="denied: postgresql://user:pull_pw@db:5432/app"),
        ]
    )
    with pytest.raises(
        sg.SchemaGateError, match="pull of .* failed \\(exit 1\\)"
    ) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert "pull_pw" not in str(exc_info.value)
    assert len(runner.calls) == 2  # no docker run after a failed pull


def test_pull_image_retries_once_on_transient_cold_blob_failure_and_fails_closed():
    """#2386: transient pull failure retries once, succeeds on recovery, fails closed after 2."""
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _fail(1, stderr="unexpected EOF while reading blob"),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: A\n"),
        ]
    )
    assert sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5)) == "A"
    assert len(runner.calls) == 4

    exhausted = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _fail(124, stderr="timeout pulling layer"),
            _fail(124, stderr="timeout pulling layer"),
        ]
    )
    with pytest.raises(sg.SchemaGateError, match="pull of .* failed \\(exit 124\\)"):
        sg.run_schema_gate(**_gate_kwargs(runner=exhausted, timeout=5))
    assert len(exhausted.calls) == 3  # 1 secrets read + 2 pull attempts, no docker run


def test_run_schema_gate_blocks_on_ssh_transport_failure():
    runner = FakeRunner([_fail(255, stderr="ssh: connect refused")])
    with pytest.raises(sg.SchemaGateError, match="could not read the rendered secrets"):
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))


# --- first deploy: no sidecar, the URL comes from the secret store --------------------

_SIDECAR = "finance_report-app-vault-agent-staging"
_NO_SIDECAR = f"Error response from daemon: No such container: {_SIDECAR}"


def test_run_schema_gate_takes_the_store_url_when_the_sidecar_does_not_exist():
    runner = FakeRunner(
        [
            _fail(1),
            _fail(1, stderr=f"{_NO_SIDECAR}\n"),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: C pending=True\n"),
        ]
    )
    url = "postgresql://role:word@db-staging:5432/app"
    result = sg.run_schema_gate(
        **_gate_kwargs(runner=runner, timeout=5, store_url=lambda: url)
    )
    assert result == "C"
    assert runner.calls[1]["args"][-1] == (
        f"docker container inspect --format '{{{{.Name}}}}' {_SIDECAR}"
    )
    assert runner.calls[3]["input"] == f"{url}\n"


@pytest.mark.parametrize(
    "lookup",
    [
        _ok(stdout=f"/{_SIDECAR}\n"),
        _ok(stdout=""),
        _fail(255, stderr="ssh: connect refused"),
        _fail(1, stderr="Cannot connect to the Docker daemon"),
        _fail(1, stderr=f"{_NO_SIDECAR}-old"),
        _fail(125, stderr=_NO_SIDECAR),
    ],
    ids=[
        "the-sidecar-exists",
        "no-name-and-no-error",
        "no-connection",
        "no-daemon",
        "another-container-does-not-exist",
        "another-exit-code",
    ],
)
def test_run_schema_gate_stops_unless_the_host_says_the_sidecar_does_not_exist(lookup):
    asked = []
    runner = FakeRunner([_fail(1), lookup])
    with pytest.raises(sg.SchemaGateError):
        sg.run_schema_gate(
            **_gate_kwargs(
                runner=runner, timeout=5, store_url=lambda: asked.append(1) or "url"
            )
        )
    assert asked == []
    assert len(runner.calls) == 2


class _Store:
    def __init__(self, values=None, error=None):
        self.values, self.error = values or {}, error

    def get(self, key):
        if self.error is not None:
            raise self.error
        return self.values.get(key)


def _deployer_with(store, environments):
    class _Deployer:
        @classmethod
        def secrets_backend(cls, env=None):
            environments.append(env)
            return store

    return lambda _service: _Deployer


@pytest.mark.parametrize(
    ("environment", "env_suffix", "host"),
    [
        ("staging", "-staging", "platform-postgres-staging"),
        ("production", "", "platform-postgres"),
    ],
)
def test_database_url_from_store_composes_the_field_of_the_manifest(
    monkeypatch, environment, env_suffix, host
):
    environments = []
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        _deployer_with(_Store({"POSTGRES_PASSWORD": "word"}), environments),
    )
    url = sg.database_url_from_store(
        "todo_v4_16/app", environment, env_suffix=env_suffix
    )
    assert url == f"postgresql://todo_v4_16_app:word@{host}:5432/todo_v4_16"
    assert environments == [environment]


def test_database_url_from_store_stops_for_a_url_from_the_store_of_another_service(
    monkeypatch,
):
    environments = []
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        _deployer_with(_Store({"POSTGRES_PASSWORD": "word"}), environments),
    )
    with pytest.raises(sg.SchemaGateError, match="from its own store"):
        sg.database_url_from_store(
            "finance_report/app", "staging", env_suffix="-staging"
        )
    assert environments == []


def test_database_url_from_store_stops_when_the_store_holds_no_value(monkeypatch):
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class", _deployer_with(_Store(), [])
    )
    with pytest.raises(sg.SchemaGateError, match="holds no POSTGRES_PASSWORD"):
        sg.database_url_from_store("todo_v4_16/app", "staging", env_suffix="-staging")


def test_database_url_from_store_keeps_the_store_error_out_of_the_message(monkeypatch):
    marker = "word-that-the-store-answered"
    monkeypatch.setattr(
        "common.deploy.deployer.load_deployer_class",
        _deployer_with(_Store(error=RuntimeError(marker)), []),
    )
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg.database_url_from_store("todo_v4_16/app", "staging", env_suffix="-staging")
    assert marker not in str(exc_info.value)
    assert "(RuntimeError)" in str(exc_info.value)


def test_run_schema_gate_blocks_an_unparseable_pass_rather_than_trusting_it():
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="looks fine but no ROLLBACK_CLASS line\n"),
        ]
    )
    with pytest.raises(sg.SchemaGateError, match="no ROLLBACK_CLASS"):
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))


def test_run_schema_gate_raises_for_a_service_with_no_registered_backend_image():
    runner = FakeRunner([])
    with pytest.raises(sg.SchemaGateError, match="no registered backend image"):
        sg.run_schema_gate(
            **_gate_kwargs(
                service="not/registered-but-gated", spec=None, runner=runner, timeout=5
            )
        )
    assert runner.calls == []  # never even attempted SSH


def test_sanitize_db_url_masks_credentials() -> None:
    raw = (
        "connection failed: postgresql://admin:super_secret_pwd@db.internal:5432/proddb"
    )
    sanitized = sg._sanitize_db_url(raw)
    assert "super_secret_pwd" not in sanitized
    assert "postgresql://admin:******@db.internal:5432/proddb" in sanitized


def test_run_schema_gate_sanitizes_db_credentials_in_error() -> None:
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(
                1,
                stderr="fatal: connection to postgresql://user:sensitive_pw@db:5432/app failed",
            ),
        ]
    )
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    err_msg = str(exc_info.value)
    assert "sensitive_pw" not in err_msg
    assert "postgresql://user:******@db:5432/app" in err_msg


def test_run_schema_gate_sanitizes_db_credentials_on_missing_rollback_class() -> None:
    """#569-R4: exit 0 without a ROLLBACK_CLASS line must also sanitize DB URLs in the
    captured output before raising SchemaGateError."""
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(
                stdout="connected to postgresql://user:leak_secret_pw@db.internal:5432/app without class\n"
            ),
        ]
    )
    with pytest.raises(sg.SchemaGateError, match="no ROLLBACK_CLASS") as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    err_msg = str(exc_info.value)
    assert "leak_secret_pw" not in err_msg
    assert "postgresql://user:******@db.internal:5432/app" in err_msg


def test_run_schema_gate_timeout_blocks_without_echoing_the_command():
    """subprocess.TimeoutExpired prints its command; the gate message must not."""
    secret = "leak_on_timeout_pw"

    def runner(args, **kwargs):
        if "docker exec" in args[-1]:
            return _ok(stdout=f'DATABASE_URL="postgresql://u:{secret}@h/db"\n')
        raise subprocess.TimeoutExpired(cmd=[*args, secret], timeout=5)

    with pytest.raises(sg.SchemaGateError, match="TimeoutExpired") as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    assert secret not in str(exc_info.value)
    assert exc_info.value.verdict == sg.VERDICT_NO_VERDICT


def test_run_schema_gate_timeout_includes_sanitized_bounded_output():
    """TimeoutExpired carries decoded, sanitized, <=400-char stdout/stderr tails."""
    secret = "super_secret_timeout_pw"
    long_prefix = "x" * 600
    err_bytes = (
        f"{long_prefix} connecting postgresql://u:{secret}@db:5432/app hung".encode(
            "utf-8"
        )
    )

    def runner(args, **kwargs):
        if "docker exec" in args[-1]:
            return _ok(stdout='DATABASE_URL="postgresql://u:p@h/db"\n')
        if "docker pull" in args[-1]:
            return _ok()
        raise subprocess.TimeoutExpired(
            cmd=args,
            timeout=5,
            output=b"waiting on engine",
            stderr=err_bytes,
        )

    with pytest.raises(sg.SchemaGateError, match="the check of") as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    msg = str(exc_info.value)
    assert secret not in msg
    assert "postgresql://u:******@db:5432/app hung" in msg
    assert "stdout=waiting on engine" in msg
    assert "x" * 450 not in msg


def test_run_schema_gate_oserror_blocks_without_echoing_the_command():
    """An OSError (no ssh binary, a broken pipe) can carry the command; never echo it."""
    marker = "launcher-command-marker"

    def runner(args, **kwargs):
        if "docker exec" in args[-1]:
            return _ok(stdout='DATABASE_URL="postgresql://u:p@h/db"\n')
        raise OSError(f"cannot run {args[-1]} {marker}")

    with pytest.raises(
        sg.SchemaGateError, match="did not finish \\(OSError\\)"
    ) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=runner, timeout=5))
    message = str(exc_info.value)
    assert marker not in message
    assert "docker run" not in message
    assert exc_info.value.verdict == sg.VERDICT_NO_VERDICT


# --- exit codes: one mapping, equal to the SDK ---------------------------------------


@pytest.mark.parametrize(
    ("returncode", "verdict"),
    [
        (1, "BLOCKED"),
        (3, "NOT EVALUATED"),
        (2, "NO VERDICT"),
        (125, "NO VERDICT"),
        (255, "NO VERDICT"),
    ],
)
def test_verdict_for_exit_maps_each_code(returncode, verdict):
    assert sg.verdict_for_exit(returncode) == verdict


def test_exit_codes_equal_the_sdk_schema_check_codes():
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-schema",
            "--metadata",
            "src.database:Base.metadata",
            "--db-url",
            "",
            "--label",
            "test",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (sg.EXIT_OK, sg.EXIT_BLOCKED, sg.EXIT_NOT_EVALUATED) == (0, 1, 3)
    assert proc.returncode == sg.EXIT_NOT_EVALUATED


# --- _LAUNCHER: runs in the target image ------------------------------------------------


def _run_launcher(cwd: Path, argv: list[str], stdin: str, pythonpath: Path | None):
    env = {"PATH": "/usr/bin:/bin"}
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return subprocess.run(
        [sys.executable, "-c", sg._LAUNCHER, *argv],
        input=stdin,
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        timeout=60,
    )


def _stub_sdk(
    root: Path,
    delivery_source: str | None = None,
) -> Path:
    sdk_dir = root / "stub" / "infra2_sdk"
    sdk_dir.mkdir(parents=True)
    (sdk_dir / "__init__.py").write_text("")
    if delivery_source is not None:
        (sdk_dir / "delivery.py").write_text(delivery_source)
    return root / "stub"


def test_launcher_maps_an_image_without_schema_check_to_not_evaluated(tmp_path):
    """An image without infra2_sdk.delivery exits EXIT_NOT_EVALUATED."""
    stub = _stub_sdk(tmp_path, delivery_source=None)
    result = _run_launcher(tmp_path, ["--metadata", "m:x"], "postgresql://h/db\n", stub)
    assert result.returncode == sg.EXIT_NOT_EVALUATED == 3
    assert "NOT EVALUATED" in result.stderr
    assert "infra2_sdk.delivery" in result.stderr
    assert result.stdout == ""


def test_launcher_maps_an_image_without_infra2_sdk_to_not_evaluated(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    code = (
        "import sys, importlib.abc\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] == 'infra2_sdk':\n"
        "            raise ModuleNotFoundError(name)\n"
        "sys.meta_path.insert(0, Block())\n"
    )
    (empty / "sitecustomize.py").write_text(code)
    result = _run_launcher(
        tmp_path, ["--metadata", "m:x"], "postgresql://h/db\n", empty
    )
    assert result.returncode == sg.EXIT_NOT_EVALUATED
    assert "NOT EVALUATED" in result.stderr


def test_launcher_passes_the_spec_options_and_stdin_url_as_db_url(tmp_path):
    stub = _stub_sdk(
        tmp_path,
        "import json, sys\n"
        "if __name__ == '__main__':\n"
        "    print(json.dumps({'argv': sys.argv[1:]}))\n"
        "    raise SystemExit(7)\n",
    )
    spec_argv = [
        "--metadata",
        "m:x",
        "--import",
        "x_mod",
        "--label",
        "finance_report/app",
    ]
    url = "postgresql+asyncpg://u:p@h:5432/db"
    result = _run_launcher(tmp_path, spec_argv, f"{url}\n", stub)
    # The launcher returns the SDK exit code unchanged.
    assert result.returncode == 7, result.stderr
    payload = json.loads(result.stdout)
    assert payload["argv"] == [
        "check-schema",
        "--metadata",
        "m:x",
        "--import",
        "x_mod",
        "--label",
        "finance_report/app",
        "--db-url",
        url,
        "--json",
    ]


@pytest.mark.parametrize(
    "source",
    [
        "raise AttributeError('broken module attribute')\n",
        "def _main(argv:\n",  # SyntaxError at import
    ],
    ids=["attribute-error", "syntax-error"],
)
def test_launcher_maps_a_broken_sdk_import_to_not_evaluated(tmp_path, source):
    stub = _stub_sdk(tmp_path, source)
    result = _run_launcher(tmp_path, ["--metadata", "m:x"], "postgresql://h/db\n", stub)
    assert result.returncode == sg.EXIT_NOT_EVALUATED, result.stderr
    assert "NOT EVALUATED" in result.stderr
    assert "infra2_sdk.delivery" in result.stderr


def test_launcher_maps_an_exception_in_main_to_not_evaluated(tmp_path):
    stub = _stub_sdk(
        tmp_path,
        "if __name__ == '__main__':\n    raise RuntimeError('crash inside main')\n",
    )
    result = _run_launcher(tmp_path, ["--metadata", "m:x"], "postgresql://h/db\n", stub)
    assert result.returncode == sg.EXIT_NOT_EVALUATED, result.stderr
    assert "infra2_sdk.delivery raised RuntimeError" in result.stderr


@pytest.mark.parametrize("code", [0, 1, 3])
def test_launcher_keeps_the_return_code_of_main(tmp_path, code):
    """A real verdict of infra2_sdk.delivery, including BLOCKED (1), is never rewritten."""
    stub = _stub_sdk(tmp_path, f"raise SystemExit({code})\n")
    result = _run_launcher(tmp_path, ["--metadata", "m:x"], "postgresql://h/db\n", stub)
    assert result.returncode == code, result.stderr
    assert "NOT EVALUATED" not in result.stderr


def test_launcher_emits_rollback_class_and_diff_details_on_blocked(tmp_path):
    """On blocked exit, _LAUNCHER prints ROLLBACK_CLASS to stdout and SCHEMA_DIFF JSON to stderr."""
    payload = {
        "label": "finance_report/app",
        "rollback_class": "C",
        "migrations_pending": False,
        "dropped_tables": [["public", "legacy_tbl"]],
        "dropped_columns": [],
        "enum_discrepancies": [],
        "precondition_failures": [],
    }
    stub = _stub_sdk(
        tmp_path,
        delivery_source=(
            f"import json\nprint(json.dumps({payload!r}))\nraise SystemExit(1)\n"
        ),
    )
    result = _run_launcher(
        tmp_path,
        ["--metadata", "m:x", "--label", "finance_report/app"],
        "postgresql://h/db\n",
        stub,
    )
    assert result.returncode == sg.EXIT_BLOCKED == 1, result.stderr
    assert "[finance_report/app] ROLLBACK_CLASS: C pending=False" in result.stdout
    assert "SCHEMA_DIFF:" in result.stderr
    assert "legacy_tbl" in result.stderr


def test_launcher_omits_diff_details_on_ok(tmp_path):
    """On exit 0 pass, _LAUNCHER prints ROLLBACK_CLASS and emits no SCHEMA_DIFF on stderr."""
    payload = {
        "label": "finance_report/app",
        "rollback_class": "A",
        "migrations_pending": False,
        "dropped_tables": [],
        "dropped_columns": [],
        "enum_discrepancies": [],
        "precondition_failures": [],
    }
    stub = _stub_sdk(
        tmp_path,
        delivery_source=(
            f"import json\nprint(json.dumps({payload!r}))\nraise SystemExit(0)\n"
        ),
    )
    result = _run_launcher(
        tmp_path,
        ["--metadata", "m:x", "--label", "finance_report/app"],
        "postgresql://h/db\n",
        stub,
    )
    assert result.returncode == sg.EXIT_OK == 0, result.stderr
    assert "[finance_report/app] ROLLBACK_CLASS: A pending=False" in result.stdout
    assert "SCHEMA_DIFF:" not in result.stderr


def test_launcher_runpy_alter_sys_resolves_pydantic_forward_refs_in_delivery_module(
    tmp_path,
):
    """Running delivery via runpy with alter_sys=True binds sys.modules['__main__'] so postponed annotations resolve."""
    delivery_source = """\
from __future__ import annotations

import json
from pydantic import BaseModel


class _Child(BaseModel):
    name: str


class _Parent(BaseModel):
    children: tuple[_Child, ...] = ()


if __name__ == "__main__":
    _Parent(children=(_Child(name="ok"),))
    print(json.dumps({"label": "finance_report/app", "rollback_class": "A", "migrations_pending": False}))
"""
    stub = _stub_sdk(tmp_path, delivery_source=delivery_source)
    result = _run_launcher(
        tmp_path,
        ["--metadata", "m:x", "--label", "finance_report/app"],
        "postgresql://h/db\n",
        stub,
    )
    assert result.returncode == sg.EXIT_OK == 0, result.stderr
    assert "[finance_report/app] ROLLBACK_CLASS: A pending=False" in result.stdout


def test_launcher_accepts_import_modules_against_real_delivery_cli(tmp_path):
    """Real installed infra2_sdk.delivery CLI accepts --import and fails closed on empty DATABASE_URL."""
    (tmp_path / "mod_a.py").write_text("VALUE = 1\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            sg._LAUNCHER,
            "--metadata",
            "m:x",
            "--import",
            "mod_a",
            "--label",
            "finance_report/app",
            "--timeout",
            "30",
        ],
        input="\n",
        text=True,
        capture_output=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(tmp_path)},
        timeout=60,
    )
    assert result.returncode == sg.EXIT_NOT_EVALUATED, result.stderr
    assert "DATABASE_URL is required" in result.stderr


def test_launcher_fails_closed_when_import_module_fails(tmp_path):
    """Failing to import an --import module exits EXIT_NOT_EVALUATED with a clear message."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            sg._LAUNCHER,
            "--metadata",
            "m:x",
            "--import",
            "nonexistent_schema_mod",
            "--label",
            "finance_report/app",
            "--timeout",
            "30",
        ],
        input="postgresql://h/db\n",
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert result.returncode == sg.EXIT_NOT_EVALUATED, result.stderr
    assert "nonexistent_schema_mod" in result.stderr


def test_run_schema_gate_parses_labeled_delivery_cli_rollback_class():
    """Prefixed `[label] ROLLBACK_CLASS: <cls> pending=...` output parses cleanly on pass and block."""
    pass_runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="[finance_report/app] ROLLBACK_CLASS: A pending=0\n"),
        ]
    )
    assert sg.run_schema_gate(**_gate_kwargs(runner=pass_runner, timeout=5)) == "A"

    block_runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _fail(1, stdout="[finance_report/app] ROLLBACK_CLASS: C pending=1\n"),
        ]
    )
    with pytest.raises(sg.SchemaGateError) as exc_info:
        sg.run_schema_gate(**_gate_kwargs(runner=block_runner, timeout=5))
    assert "(ROLLBACK_CLASS: C)" in str(exc_info.value)


def test_launcher_with_the_installed_sdk_and_no_url_is_not_evaluated(tmp_path):
    """End to end with the real SDK CLI: an empty --db-url compares nothing (exit 3)."""
    result = subprocess.run(
        [sys.executable, "-c", sg._LAUNCHER, "--metadata", "absent_module:metadata"],
        input="\n",
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert result.returncode == sg.EXIT_NOT_EVALUATED, result.stderr
    assert "DATABASE_URL is required" in result.stderr


# --- the service declaration ---------------------------------------------------------


def test_schema_check_argv_lists_each_import_in_order():
    spec = sg.SchemaCheckSpec(image_repository="r", metadata="a:b", imports=("x", "y"))
    assert sg.schema_check_argv("s/app", spec) == [
        "--metadata",
        "a:b",
        "--import",
        "x",
        "--import",
        "y",
        "--label",
        "s/app",
        "--timeout",
        "30",
    ]
    spec_with_alembic = sg.SchemaCheckSpec(
        image_repository="r",
        metadata="a:b",
        imports=("x", "y"),
        alembic_config="alembic.ini",
    )
    assert sg.schema_check_argv("s/app", spec_with_alembic) == [
        "--metadata",
        "a:b",
        "--import",
        "x",
        "--import",
        "y",
        "--alembic-config",
        "alembic.ini",
        "--label",
        "s/app",
        "--timeout",
        "30",
    ]
    spec_ignore = sg.SchemaCheckSpec(
        image_repository="r",
        metadata="a:b",
        ignore_tables=("public.schema_migrations",),
    )
    assert sg.schema_check_argv("s/app", spec_ignore) == [
        "--metadata",
        "a:b",
        "--ignore-table",
        "public.schema_migrations",
        "--label",
        "s/app",
        "--timeout",
        "30",
    ]


def test_a_raw_sql_app_has_no_deploy_time_comparison_and_the_old_option_is_never_passed(
    monkeypatch, capsys
):
    """infra2-sdk#428: a ``schema_check`` with only ``sql_migrations_dir`` names nothing to
    compare with the live database (the text scan gave class A for 25 of 25 commits of
    truealpha ``db/migrations``, 2 of them break the previous release). The gate does not run
    for it, and no image gets ``--sql-migrations-dir`` (SDK 4.18 refuses it with exit 2)."""
    from common.deploy.steps import app_rollout

    body = _hooks_manifest(
        {
            "image_repository": "ghcr.io/wangzitian0/truealpha-llm-service",
            "sql_migrations_dir": "db/migrations",
        }
    )
    spec = sg.resolve_schema_check_spec(
        "truealpha/app", source_sha="a" * 40, manifest_fetcher=lambda _url: body
    )
    assert spec == sg.SchemaCheckSpec(
        image_repository="ghcr.io/wangzitian0/truealpha-llm-service"
    )
    assert spec.compares_live_schema is False
    # No comparison flag at all: an image of SDK 4.18 refuses the removed option with exit 2.
    assert sg.schema_check_argv("truealpha/app", spec) == [
        "--label",
        "truealpha/app",
        "--timeout",
        "30",
    ]
    # `imports` and `ignore_tables` alone compare nothing either; `metadata` next to the
    # old field still gates, with no trace of the field in the command.
    only_names = _hooks_manifest(
        {
            "image_repository": "ghcr.io/wangzitian0/truealpha-llm-service",
            "sql_migrations_dir": "db/migrations",
            "imports": ["app.models"],
            "ignore_tables": ["public.legacy"],
        }
    )
    named = sg.resolve_schema_check_spec(
        "truealpha/app", source_sha="a" * 40, manifest_fetcher=lambda _url: only_names
    )
    assert named is not None and named.compares_live_schema is False
    mixed_body = _hooks_manifest(
        {
            "image_repository": "ghcr.io/wangzitian0/truealpha-llm-service",
            "sql_migrations_dir": "db/migrations",
            "metadata": "app.db:METADATA",
        }
    )
    mixed = sg.resolve_schema_check_spec(
        "truealpha/app", source_sha="a" * 40, manifest_fetcher=lambda _url: mixed_body
    )
    assert mixed is not None and mixed.compares_live_schema is True
    assert sg.schema_check_argv("truealpha/app", mixed) == [
        "--metadata",
        "app.db:METADATA",
        "--label",
        "truealpha/app",
        "--timeout",
        "30",
    ]
    assert (
        sg.gate_applies(
            "truealpha/app", source_sha="a" * 40, manifest_fetcher=lambda _url: body
        )
        is False
    )
    # The block is still read, so a release with a broken block is still found by file alone.
    assert (
        sg.declared_schema_check_problem(
            "truealpha/app", "a" * 40, manifest_fetcher=lambda _url: body
        )
        == ""
    )

    def must_not_run(*_a, **_k):
        raise AssertionError("the gate ran for an App with no live comparison")

    monkeypatch.setattr(sg, "resolve_schema_check_spec", lambda *_a, **_k: spec)
    monkeypatch.setattr(sg, "run_schema_gate", must_not_run)
    assert (
        app_rollout.evaluate_schema_gate(
            "truealpha/app", object(), "v1.2.3", source_sha="a" * 40
        )
        is None
    )
    assert "raw SQL migrations" in capsys.readouterr().out

    # An App with metadata or an Alembic config still runs the gate.
    ran: list[str] = []
    monkeypatch.setattr(
        sg,
        "resolve_schema_check_spec",
        lambda *_a, **_k: sg.SchemaCheckSpec(
            image_repository="r", alembic_config="a.ini"
        ),
    )
    monkeypatch.setattr(
        app_rollout._registry,
        "service_attrs",
        lambda: {"todo/app": SimpleNamespace(compose_path="c.yml")},
    )
    monkeypatch.setattr(
        sg, "run_schema_gate", lambda service, **_k: ran.append(service) or "RAN"
    )
    assert (
        app_rollout.evaluate_schema_gate(
            "todo/app", SimpleNamespace(env_suffix=""), "v1.2.3"
        )
        == "RAN"
    )
    assert ran == ["todo/app"]


def test_infra2_keeps_no_copy_of_the_schema_check():
    """The SDK owns the check; infra2 holds only the gate wiring (#1824)."""
    root = Path(__file__).resolve().parents[2]
    assert not (root / "tools" / "pre_deploy_schema_check.py").exists()
    gate_source = (root / "common" / "deploy" / "schema_gate.py").read_text()
    assert "def check_enums" not in gate_source
    assert "pre_deploy_schema_check" not in gate_source


def _hooks_manifest(schema_check: object = None, **extra: object) -> bytes:
    body: dict[str, object] = {
        "schema_version": 3,
        "service": "newapp/app",
        "checks": [],
        **extra,
    }
    if schema_check is not None:
        body["schema_check"] = schema_check
    return json.dumps(body).encode("utf-8")


def test_declared_schema_check_problem_finds_a_release_that_the_gate_cannot_run() -> (
    None
):
    """Replay of v4.10.36: the manifest of the release commit had an empty
    ``schema_check.image_repository``, and ``staging.operation`` was the first to read it.
    The same read by file alone gives the reason, with no image and no database."""
    sha = "a" * 40

    def problem(body: bytes) -> str:
        return sg.declared_schema_check_problem(
            "newapp/app", sha, manifest_fetcher=lambda _url: body
        )

    empty = problem(
        _hooks_manifest(
            {"image_repository": "", "metadata": "app.db:Base.metadata"},
        )
    )
    assert "image_repository" in empty
    assert "image_repository" in problem(
        _hooks_manifest({"metadata": "app.db:Base.metadata"})
    )
    assert "schema_check must be a JSON object" in problem(
        _hooks_manifest(["image_repository"])
    )
    assert "is not valid JSON" in problem(b"{not json")
    assert (
        problem(
            _hooks_manifest(
                {
                    "image_repository": "ghcr.io/wangzitian0/newapp-backend",
                    "metadata": "app.db:Base.metadata",
                }
            )
        )
        == ""
    )
    # No block: the service declares no gate, which is no defect.
    assert problem(_hooks_manifest()) == ""


def test_declared_schema_check_problem_gives_no_verdict_on_an_unreadable_file() -> None:
    def fetch_503(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP Error 503: Service Unavailable")

    def fetch_404(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP Error 404: Not Found")

    with pytest.raises(sg.SchemaManifestUnreadable, match="failed to fetch"):
        sg.declared_schema_check_problem(
            "newapp/app", "a" * 40, manifest_fetcher=fetch_503
        )
    # The error is also a SchemaGateError, so the gate of ``staging.operation`` still stops.
    assert issubclass(sg.SchemaManifestUnreadable, sg.SchemaGateError)
    # A missing file is not a defect of the schema block: no manifest, no declared gate.
    assert (
        sg.declared_schema_check_problem(
            "newapp/app", "a" * 40, manifest_fetcher=fetch_404
        )
        == ""
    )


def test_schema_gate_reads_self_declared_schema_check_from_hooks_manifest() -> None:
    """#2394: runtime-hooks.manifest.json schema_check overrides/enables schema gate with ignore_tables."""
    manifest_bytes = json.dumps(
        {
            "schema_version": 3,
            "service": "newapp/app",
            "checks": [],
            "schema_check": {
                "image_repository": "ghcr.io/wangzitian0/newapp-backend",
                "metadata": "app.db:Base.metadata",
                "imports": ["app.models"],
                "alembic_config": "alembic.ini",
                "ignore_tables": ["public.alembic_version", "public.tmp_cache"],
            },
        }
    ).encode("utf-8")

    spec = sg.resolve_schema_check_spec(
        "newapp/app",
        source_sha="a" * 40,
        manifest_fetcher=lambda _url: manifest_bytes,
    )
    assert spec == sg.SchemaCheckSpec(
        image_repository="ghcr.io/wangzitian0/newapp-backend",
        metadata="app.db:Base.metadata",
        imports=("app.models",),
        alembic_config="alembic.ini",
        ignore_tables=("public.alembic_version", "public.tmp_cache"),
    )
    assert sg.gate_applies(
        "newapp/app", source_sha="a" * 40, manifest_fetcher=lambda _url: manifest_bytes
    )
    assert sg.schema_check_argv("newapp/app", spec) == [
        "--metadata",
        "app.db:Base.metadata",
        "--import",
        "app.models",
        "--alembic-config",
        "alembic.ini",
        "--ignore-table",
        "public.alembic_version",
        "--ignore-table",
        "public.tmp_cache",
        "--label",
        "newapp/app",
        "--timeout",
        "30",
    ]

    # A manifest that omits schema_check leaves the service ungated (no legacy fallback
    # table remains): todo_v4_16/app, finance_report/app & truealpha/app return None.
    no_block_todo = json.dumps(
        {"schema_version": 3, "service": "todo_v4_16/app", "checks": []}
    ).encode("utf-8")
    assert (
        sg.resolve_schema_check_spec(
            "todo_v4_16/app",
            source_sha="a" * 40,
            manifest_fetcher=lambda _url: no_block_todo,
        )
        is None
    )
    no_block_fr = json.dumps(
        {"schema_version": 3, "service": "finance_report/app", "checks": []}
    ).encode("utf-8")
    assert (
        sg.resolve_schema_check_spec(
            "finance_report/app",
            source_sha="a" * 40,
            manifest_fetcher=lambda _url: no_block_fr,
        )
        is None
    )
    assert (
        sg.gate_applies(
            "truealpha/app",
            source_sha="a" * 40,
            manifest_fetcher=lambda _url: no_block_fr,
        )
        is False
    )

    # Malformed schema_check fails closed
    bad_bytes = json.dumps(
        {
            "schema_version": 3,
            "service": "newapp/app",
            "checks": [],
            "schema_check": {"metadata": "app.db:Base.metadata"},
        }
    ).encode("utf-8")
    with pytest.raises(sg.SchemaGateError, match="image_repository"):
        sg.resolve_schema_check_spec(
            "newapp/app",
            source_sha="a" * 40,
            manifest_fetcher=lambda _url: bad_bytes,
        )

    # End-to-end run_schema_gate with self-declared schema_check passes --ignore-table
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: A\n"),
        ]
    )
    res = sg.run_schema_gate(
        "newapp/app",
        compose_path="finance_report/finance_report/10.app/compose.yaml",
        env_suffix="-staging",
        image_ref="abc1234",
        host="1.2.3.4",
        runner=runner,
        timeout=5,
        source_sha="a" * 40,
        manifest_fetcher=lambda _url: manifest_bytes,
    )
    assert res == "A"
    docker_argv = shlex.split(runner.calls[2]["args"][-1])
    assert "ghcr.io/wangzitian0/newapp-backend:abc1234" in docker_argv
    assert "--ignore-table" in docker_argv
    assert "public.alembic_version" in docker_argv

    # Non-404 fetch error must fail closed even when source_sha contains "404".
    sha_with_404 = "a404b" + "0" * 35

    def _fetch_503(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP Error 503: Service Unavailable")

    with pytest.raises(sg.SchemaGateError, match="failed to fetch"):
        sg.resolve_schema_check_spec(
            "newapp/app",
            source_sha=sha_with_404,
            manifest_fetcher=_fetch_503,
        )

    def _fetch_404(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP Error 404: Not Found")

    assert (
        sg.resolve_schema_check_spec(
            "todo_v4_16/app",
            source_sha=sha_with_404,
            manifest_fetcher=_fetch_404,
        )
        is None
    )
    assert (
        sg.resolve_schema_check_spec(
            "finance_report/app",
            source_sha=sha_with_404,
            manifest_fetcher=_fetch_404,
        )
        is None
    )

    from infra2_sdk.delivery import RuntimeHooksManifest

    model_manifest = RuntimeHooksManifest.from_dict(
        {
            "schema_version": 3,
            "service": "newapp/app",
            "inherit": "sdk",
            "checks": [],
            "schema_check": {
                "image_repository": "ghcr.io/wangzitian0/newapp-backend",
                "metadata": "app.db:Base.metadata",
                "ignore_tables": ["public.alembic_version"],
            },
        }
    )
    model_spec = sg.schema_check_spec_from_hooks_manifest(
        model_manifest, service="newapp/app"
    )
    assert model_spec == sg.SchemaCheckSpec(
        image_repository="ghcr.io/wangzitian0/newapp-backend",
        metadata="app.db:Base.metadata",
        ignore_tables=("public.alembic_version",),
    )


def test_ssh_control_path_is_pid_scoped(monkeypatch) -> None:
    import os

    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_KEY_PATH", raising=False)
    args = sg._ssh_args("1.2.3.4")
    expected = f"ControlPath=/tmp/infra2-schema-gate-{os.getpid()}-%r@%h:%p"
    assert expected in args


@pytest.mark.parametrize(
    ("image_ref", "expected_image", "expect_inspect"),
    [
        (
            "sha256:" + "a" * 64,
            "ghcr.io/wangzitian0/finance_report-backend@sha256:" + "a" * 64,
            True,
        ),
        (
            "@sha256:" + "b" * 64,
            "ghcr.io/wangzitian0/finance_report-backend@sha256:" + "b" * 64,
            True,
        ),
        (
            "v1.2.3",
            "ghcr.io/wangzitian0/finance_report-backend:v1.2.3",
            True,
        ),
        (
            "sha-deadbee",
            "ghcr.io/wangzitian0/finance_report-backend:sha-deadbee",
            True,
        ),
        (
            "ci-sha-deadbee",
            "ghcr.io/wangzitian0/finance_report-backend:ci-sha-deadbee",
            True,
        ),
        (
            "main",
            "ghcr.io/wangzitian0/finance_report-backend:main",
            False,
        ),
        (
            "latest",
            "ghcr.io/wangzitian0/finance_report-backend:latest",
            False,
        ),
    ],
)
def test_pull_image_formats_sha256_and_gates_inspect_short_circuit_to_immutable_refs(
    image_ref: str, expected_image: str, expect_inspect: bool
) -> None:
    runner = FakeRunner(
        [
            _ok(stdout='DATABASE_URL="postgresql://u:p@h:5432/db"\n'),
            _PULLED,
            _ok(stdout="ROLLBACK_CLASS: A\n"),
        ]
    )
    res = sg.run_schema_gate(
        **_gate_kwargs(image_ref=image_ref, runner=runner, timeout=5)
    )
    assert res == "A"
    pull_remote = runner.calls[1]["args"][-1]
    if expect_inspect:
        assert pull_remote == (
            f"docker image inspect {expected_image} >/dev/null 2>&1 || "
            f"timeout -k 10 5 docker pull --quiet {expected_image}"
        )
    else:
        assert "docker image inspect" not in pull_remote
        assert pull_remote == f"timeout -k 10 5 docker pull --quiet {expected_image}"
    check_argv = shlex.split(runner.calls[2]["args"][-1])
    assert expected_image in check_argv


def test_a_rollout_with_no_schema_check_says_the_gate_was_not_evaluated(
    monkeypatch, capsys
) -> None:
    """#2519 G10: no ``schema_check`` block, or a 404 on the hooks manifest, ran no gate and
    printed nothing. The log now says that the gate was not evaluated."""
    from common.deploy.steps import app_rollout

    monkeypatch.setattr(sg, "resolve_schema_check_spec", lambda *_a, **_k: None)
    assert (
        app_rollout.evaluate_schema_gate(
            "todo/app", object(), "v1.2.3", source_sha="b" * 40
        )
        is None
    )
    assert "[schema gate] todo/app: not evaluated" in capsys.readouterr().out
