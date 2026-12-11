"""Validate stack compose files with ``docker compose config`` (infra2#1884).

The CI job ``validate-compose`` and ``tools/ci_runner.py compose`` both use this module.

Rules:

1. A plain file is validated as its source file. The command is
   ``docker compose -f <file> config``, the same command as before ``x-infra2``.
2. An ``x-infra2`` file is validated as its compiled text
   (``compose_compile.load_stack(path).compiled``), the text that the deploy uploads. The
   compiled text goes to ``<work dir>/<repository-relative path>``, so the project
   directory has the same name and the project name does not change. A raw-eligible
   stack has no path relative to the checkout, so the directory change has no effect.
3. ``CI_COMPOSE_ENV`` holds the dummy values for the deploy variables. It is the one
   definition for CI and for ``ci_runner``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Sequence

import yaml

from common.core.constants import REPO_ROOT
from common.deploy.compose_compile import ComposeSourceError, has_x_infra2, load_stack
from common.deploy.yaml_text import safe_load_text

COMPOSE_CMD: tuple[str, ...] = ("docker", "compose")

CI_COMPOSE_ENV: dict[str, str] = {
    "DATA_PATH": "/tmp/infra2-data",
    "ENV": "ci",
    "ENV_SUFFIX": "-ci",
    "ENV_DOMAIN_SUFFIX": "ci",
    "INTERNAL_DOMAIN": "internal.example.test",
    "VAULT_ADDR": "http://vault.example.test:8200",
    "FEISHU_APP_ID": "dummy-feishu-app-id",
    "FEISHU_APP_SECRET": "dummy-feishu-app-secret",
    "FEISHU_VERIFICATION_TOKEN": "dummy-feishu-verification-token",
    "FEISHU_ENCRYPT_KEY": "dummy-feishu-encrypt-key",
    "LLM_API_KEY": "dummy-llm-api-key",
    "IMAGE_TAG": "0000000",
    "IMAGE_DIGEST": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
    "RELEASE_ID": "release-manifest:0000000000000000000000000000000000000000000000000000000000000000",
    "CONFIGURATION_SHA256": "0000000000000000000000000000000000000000000000000000000000000000",
    # The deploy issues the full infra2 commit SHA and 32-hex input tags (`:?`).
    "INFRA_IAC_REF": "0" * 40,
    "INFRA_ALERTING_IMAGE_TAG": "0" * 32,
    "CAPTURE_APPROVED_BY": "ci:compose-validation",
    "TA_POSTGRES_PORT": "15432",
    "OP_CONNECT_TOKEN": "dummy-op-connect-token",
    "OP_VAULT_ID": "dummy-op-vault-id",
    "OP_ITEM_ID": "dummy-op-item-id",
    "REDIS_PASSWORD": "dummy-redis-password",
    "POSTGRES_ADMIN_PASSWORD": "dummy-postgres-admin-password",
    "TODO_POSTGRES_PASSWORD": "dummy-todo-postgres-password",
    "S3_ACCESS_KEY": "dummy-storage-access-key",
    "S3_SECRET_KEY": "dummy-storage-secret-key",
    "APP_HOST": "app.example.test",
    "FREE_PATH": "/api/v1/free-sub",
    "INFRA_SERVICE_ID": "ci/service",
    "TA_MINIO_S3_PORT": "19000",
}


def has_preview_overlay(compose_text: str) -> bool:
    """Return True when an ``x-infra2`` compose file declares a preview overlay."""
    if not has_x_infra2(compose_text):
        return False
    try:
        doc = safe_load_text(yaml, compose_text)
    except yaml.YAMLError:
        return False
    if not isinstance(doc, dict):
        return False
    x_infra2 = doc.get("x-infra2")
    if isinstance(x_infra2, dict) and "preview" in x_infra2:
        return True
    services = doc.get("services")
    if isinstance(services, dict):
        return any(
            isinstance(spec, dict) and "x-preview" in spec for spec in services.values()
        )
    return False


def config_command(
    compose_path: str | Path,
    work_dir: Path,
    *,
    compose_cmd: Sequence[str] = COMPOSE_CMD,
    mode: str = "deploy",
) -> list[str]:
    """The ``docker compose config`` command that validates one stack compose file.

    ``compose_path`` is relative to the repository root or absolute. An ``x-infra2`` file
    writes its compiled text below ``work_dir``. Raises ``ComposeSourceError`` when the
    ``x-infra2`` file does not compile.
    """
    path = Path(compose_path)
    stack = load_stack(path, mode=mode)
    if not stack.x_infra2:
        return [*compose_cmd, "-f", str(compose_path), "config"]
    disk = path if path.is_absolute() else REPO_ROOT / path
    try:
        rel = disk.resolve().relative_to(REPO_ROOT.resolve())
    except ValueError:
        rel = Path(disk.parent.name) / disk.name
    target = work_dir / rel if mode == "deploy" else work_dir / mode / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(stack.compiled, encoding="utf-8")
    return [*compose_cmd, "-f", str(target), "config"]


def _compose_has_preview_overlay(compose_path: str | Path) -> bool:
    path = Path(compose_path)
    disk = path if path.is_absolute() else REPO_ROOT / path
    if not disk.is_file():
        return False
    return has_preview_overlay(disk.read_text(encoding="utf-8"))


_UNSET_VAR_MARKER = "variable is not set"
_SHELL_NAMES = frozenset({"sh", "bash"})


def _hermetic_compose_env() -> dict[str, str]:
    """Return isolated environment for ``docker compose config`` (no ambient secrets)."""
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_CONFIG")
        if key in os.environ
    }
    env.update(CI_COMPOSE_ENV)
    return env


def _shell_flag_arg(arg: object) -> tuple[str, bool]:
    text = str(arg)
    if text == "-c":
        return "sh", True
    if text.startswith("-") and "c" in text[1:]:
        return "sh", True
    return "", False


def _extract_rendered_shell_scripts(rendered_yaml: str) -> list[tuple[str, str, str]]:
    """Extract ``(service, shell_bin, script)`` from rendered ``docker compose config`` YAML."""
    if not rendered_yaml.strip():
        return []
    doc = safe_load_text(yaml, rendered_yaml)
    if not isinstance(doc, dict):
        return []
    services = doc.get("services")
    if not isinstance(services, dict):
        return []
    extracted: list[tuple[str, str, str]] = []
    for svc_name, cfg in services.items():
        if not isinstance(cfg, dict):
            continue
        healthcheck = cfg.get("healthcheck")
        if isinstance(healthcheck, dict):
            test = healthcheck.get("test")
            if isinstance(test, list) and len(test) >= 2 and test[0] == "CMD-SHELL":
                extracted.append((str(svc_name), "sh", str(test[1])))
            elif isinstance(test, str) and test.strip():
                extracted.append((str(svc_name), "sh", test))
        for field in ("entrypoint", "command"):
            val = cfg.get(field)
            if isinstance(val, list) and len(val) >= 3:
                exe = Path(str(val[0])).name
                _, has_c = _shell_flag_arg(val[1])
                if exe in _SHELL_NAMES and has_c:
                    extracted.append((str(svc_name), exe, str(val[2])))
    return extracted


def _check_rendered_shell_syntax(
    compose_path: str | Path,
    rendered_yaml: str,
    *,
    shell_run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """Run ``sh -n`` / ``bash -n`` on rendered shell scripts; return error messages."""
    try:
        scripts = _extract_rendered_shell_scripts(rendered_yaml)
    except yaml.YAMLError as exc:
        return [f"rendered YAML parse failed: {exc}"]
    errors: list[str] = []
    for svc_name, shell_bin, script in scripts:
        # ``docker compose config`` preserves Compose's ``$$`` escaping in YAML output so the
        # rendered config remains re-entrant; container runtime un-escapes ``$$`` -> ``$`` before ``sh``.
        runtime_script = script.replace("$$", "$")
        proc = shell_run(
            [shell_bin, "-n"],
            input=runtime_script,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
            errors.append(
                f"{compose_path} service {svc_name!r} ({shell_bin} -n): {detail}"
            )
    return errors


def validate(
    paths: Sequence[str | Path],
    *,
    compose_cmd: Sequence[str] = COMPOSE_CMD,
    run: Callable[..., subprocess.CompletedProcess] | None = None,
    shell_run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """Run ``docker compose config`` for each file and return the files that fail.

    Uses a hermetic environment (``PATH``/``HOME``/``DOCKER_CONFIG`` + ``CI_COMPOSE_ENV``),
    rejects compose stderr ``variable is not set`` warnings, and runs ``sh -n`` over every
    rendered ``CMD-SHELL`` healthcheck and ``sh -c``/``bash -c`` command.
    """
    run = run or subprocess.run
    env = _hermetic_compose_env()
    failed: list[str] = []
    with tempfile.TemporaryDirectory(prefix="compose-validate-") as work:
        for compose_path in paths:
            path_str = str(compose_path)
            print(f"Validating: {compose_path}", flush=True)
            modes = ["deploy"]
            if _compose_has_preview_overlay(compose_path):
                modes.append("preview")
            for mode in modes:
                if mode != "deploy":
                    print(f"Validating ({mode}): {compose_path}", flush=True)
                try:
                    cmd = config_command(
                        compose_path, Path(work), compose_cmd=compose_cmd, mode=mode
                    )
                except ComposeSourceError as exc:
                    print(f"ERROR: {compose_path}: {exc}", file=sys.stderr)
                    if path_str not in failed:
                        failed.append(path_str)
                    continue
                proc = run(cmd, env=env, capture_output=True, text=True)
                stderr_text = proc.stderr or ""
                stdout_text = proc.stdout or ""
                if proc.returncode != 0:
                    if stderr_text.strip():
                        print(stderr_text.rstrip(), file=sys.stderr)
                    if path_str not in failed:
                        failed.append(path_str)
                    continue
                if _UNSET_VAR_MARKER in stderr_text:
                    print(
                        f"ERROR: {compose_path}: compose stderr reported unset variable:\n{stderr_text.rstrip()}",
                        file=sys.stderr,
                    )
                    if path_str not in failed:
                        failed.append(path_str)
                    continue
                if shell_errors := _check_rendered_shell_syntax(
                    compose_path, stdout_text, shell_run=shell_run
                ):
                    for err in shell_errors:
                        print(f"ERROR: {err}", file=sys.stderr)
                    if path_str not in failed:
                        failed.append(path_str)
    return failed


__all__ = [
    "CI_COMPOSE_ENV",
    "COMPOSE_CMD",
    "config_command",
    "has_preview_overlay",
    "validate",
]
