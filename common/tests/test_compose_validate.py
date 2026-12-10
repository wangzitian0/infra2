"""`docker compose config` validates the compiled text of an x-infra2 stack (infra2#1884)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from common.deploy import compose_validate
from common.deploy.compose_compile import has_x_infra2, load_stack
from common.deploy.compose_validate import (
    CI_COMPOSE_ENV,
    config_command,
    validate,
)

ROOT = Path(__file__).resolve().parents[2]
TODO = "platform/30.todo/compose.yaml"
INFRA_CI = ROOT / ".github/workflows/infra-ci.yml"


def _tracked_compose_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "*compose.yaml"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split()
    return sorted(p for p in out if Path(p).name == "compose.yaml")


def test_every_plain_file_keeps_the_source_command(tmp_path):
    plain = [
        p
        for p in _tracked_compose_files()
        if not has_x_infra2((ROOT / p).read_text(encoding="utf-8"))
    ]
    # 8 plain files on 2026-11-27 (measured), after moving platform/12.alerting and
    # app preview stacks to x-infra2 (#1822).
    assert len(plain) >= 8
    for rel in plain:
        assert config_command(rel, tmp_path) == [
            "docker",
            "compose",
            "-f",
            rel,
            "config",
        ], rel
    assert list(tmp_path.iterdir()) == []


def test_the_x_infra2_stack_validates_its_compiled_text(tmp_path):
    assert has_x_infra2((ROOT / TODO).read_text(encoding="utf-8"))
    cmd = config_command(TODO, tmp_path)
    assert cmd[:3] == ["docker", "compose", "-f"] and cmd[4:] == ["config"]
    written = Path(cmd[3])
    # The work copy keeps the repository-relative path, so the project name stays `30.todo`.
    assert written == tmp_path / TODO
    text = written.read_text(encoding="utf-8")
    assert text == load_stack(TODO).compiled
    assert text != (ROOT / TODO).read_text(encoding="utf-8")
    assert "x-infra2" not in yaml.safe_load(text)
    assert "vault-agent" in yaml.safe_load(text)["services"]


def test_validate_reports_failed_files_and_uses_the_ci_env():
    seen: list[tuple[list[str], dict[str, str]]] = []

    # The failing sample is a plain file, so docker compose reads its source path.
    # platform/02.redis moved to x-infra2 (#1822); it validates a compiled work copy.
    bad = "platform/03.clickhouse/compose.yaml"

    def fake_run(cmd, *, env, capture_output, text):
        assert capture_output is True and text is True
        seen.append((list(cmd), env))
        rc = 1 if cmd[cmd.index("-f") + 1] == bad else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

    failed = validate(
        [bad, TODO, "platform/01.postgres/compose.yaml"],
        run=fake_run,
    )
    assert failed == [bad]
    assert len(seen) == 3
    for _cmd, env in seen:
        assert {k: env[k] for k in CI_COMPOSE_ENV} == CI_COMPOSE_ENV
    assert seen[1][0][3] != TODO and seen[1][0][3].endswith(TODO)


def test_validate_fails_an_x_infra2_file_that_does_not_compile(tmp_path, capsys):
    bad = tmp_path / "compose.yaml"
    bad.write_text(
        "x-infra2: {}\nservices:\n  a:\n    image: x\n    x-capabilities: [nope]\n",
        encoding="utf-8",
    )

    def never_run(cmd, **_kw):
        raise AssertionError(f"docker must not run for a compile failure: {cmd}")

    assert validate([bad], run=never_run) == [str(bad)]
    assert "x-infra2 compile failed" in capsys.readouterr().err


def test_tool_validate_exits_1_on_a_failed_file(monkeypatch, capsys):
    from tools import compose_compile as tool

    monkeypatch.setattr(
        compose_validate.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1),
    )
    assert tool.main(["validate", TODO]) == 1
    assert f"invalid compose configuration: {TODO}" in capsys.readouterr().err
    monkeypatch.setattr(
        compose_validate.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0),
    )
    assert tool.main(["validate", TODO]) == 0


def _validate_step() -> dict:
    jobs = yaml.safe_load(INFRA_CI.read_text(encoding="utf-8"))["jobs"]
    steps = jobs["validate-compose"]["steps"]
    matches = [s for s in steps if s.get("name") == "Validate all compose.yaml files"]
    assert len(matches) == 1
    names = [s.get("name") for s in steps]
    assert names.index("Install lint dependencies") < names.index(
        "Validate all compose.yaml files"
    )
    return matches[0]


def test_the_ci_job_runs_the_compiled_validation():
    step = _validate_step()
    assert "python3 -m tools.compose_compile validate" in step["run"]
    assert "*.compose.yaml" in step["run"]
    assert "docker compose -f" not in step["run"]
    # CI_COMPOSE_ENV is the one dummy environment; the step must not define a second one.
    assert "env" not in step


@pytest.mark.parametrize("key", ["ENV", "ENV_SUFFIX", "VAULT_ADDR", "IMAGE_DIGEST"])
def test_ci_compose_env_holds_the_deploy_variables(key):
    assert CI_COMPOSE_ENV[key]


def test_ci_compose_env_holds_todo_preview_throwaway_secrets():
    from common.deploy.env_config import preview_service_config

    config = preview_service_config("platform/todo")
    missing = [
        name for name in config.throwaway_secrets if not CI_COMPOSE_ENV.get(name)
    ]
    assert missing == []


def test_validate_runs_preview_mode_for_x_infra2_preview_stacks():
    seen: list[tuple[list[str], str]] = []
    todo_v4_15 = "todo_v4_15/todo_v4_15/10.app/compose.yaml"

    def fake_run(cmd, *, env, capture_output, text):
        assert capture_output is True and text is True
        assert {k: env[k] for k in CI_COMPOSE_ENV} == CI_COMPOSE_ENV
        compiled_text = Path(cmd[cmd.index("-f") + 1]).read_text(encoding="utf-8")
        assert "x-infra2" not in yaml.safe_load(compiled_text)
        seen.append((list(cmd), compiled_text))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert validate([todo_v4_15], run=fake_run) == []
    assert len(seen) == 2
    assert "todo_v4_15-preview-db" not in seen[0][1]
    assert "todo_v4_15-preview-db" in seen[1][1]


def test_validate_fails_when_preview_mode_compile_fails(tmp_path, capsys):
    bad = tmp_path / "compose.yaml"
    bad.write_text(
        "x-infra2:\n"
        "  preview:\n"
        "    db_container: demo-preview-db\n"
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/example/demo:v1\n"
        "    x-routes:\n"
        "      service: demo-app\n"
        "      port: 8000\n"
        "      routes:\n"
        "        - name: demo-app\n"
        "          rule: Host(`demo.example.com`)\n"
        "          preview: false\n",
        encoding="utf-8",
    )
    seen: list[list[str]] = []

    def fake_run(cmd, **_kw):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    assert validate([bad], run=fake_run) == [str(bad)]
    assert len(seen) == 1
    assert "x-infra2 compile failed" in capsys.readouterr().err


def test_validate_isolates_ambient_environ(monkeypatch):
    monkeypatch.setenv("AMBIENT_HOST_SECRET", "should-not-leak")
    monkeypatch.setenv("APP_HOST", "ambient-override.invalid")
    seen_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, env, **_kw):
        seen_envs.append(env)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert validate([TODO], run=fake_run) == []
    assert len(seen_envs) == 1
    assert "AMBIENT_HOST_SECRET" not in seen_envs[0]
    assert seen_envs[0]["APP_HOST"] == CI_COMPOSE_ENV["APP_HOST"]


def test_validate_fails_on_unset_variable_warning(capsys):
    def fake_run(cmd, **_kw):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="services: {}\n",
            stderr='level=warning msg="The \\"APP_HOST\\" variable is not set. Defaulting to a blank string."',
        )

    assert validate([TODO], run=fake_run) == [TODO]
    assert "variable is not set" in capsys.readouterr().err


def test_validate_runs_sh_n_on_rendered_shell_scripts(capsys):
    broken_rendered = yaml.safe_dump(
        {
            "services": {
                "app": {
                    "healthcheck": {
                        "test": [
                            "CMD-SHELL",
                            "for f in /a /b; do if then touch /tmp/x; fi",
                        ]
                    },
                    "command": ["sh", "-c", "echo ok && exit 0"],
                }
            }
        }
    )

    def broken_run(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=broken_rendered, stderr="")

    assert validate([TODO], run=broken_run) == [TODO]
    assert "sh -n" in capsys.readouterr().err

    valid_rendered = yaml.safe_dump(
        {
            "services": {
                "app": {
                    "healthcheck": {
                        "test": [
                            "CMD-SHELL",
                            'for f in /a /b; do if [ ! -f "$f" ]; then exit 1; fi; done',
                        ]
                    },
                    "entrypoint": ["/bin/sh", "-ec", "echo hello"],
                }
            }
        }
    )

    def valid_run(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=valid_rendered, stderr="")

    assert validate([TODO], run=valid_run) == []


@pytest.mark.parametrize(
    "key", ["APP_HOST", "FREE_PATH", "INFRA_SERVICE_ID", "TA_MINIO_S3_PORT"]
)
def test_ci_compose_env_includes_previously_unset_compose_vars(key):
    assert CI_COMPOSE_ENV[key]
