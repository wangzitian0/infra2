"""Unit tests for x-vault fail-closed boot, hash-stamped .env, and depends_on health."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from common.deploy.compose_rules import compile_compose


def _compiled_vault_stack(depends_on=None) -> dict:
    app_spec: dict = {
        "image": "ghcr.io/example/app:1.0.0",
        "mem_limit": "256m",
        "cpus": 0.5,
        "command": ["python", "app.py"],
        "x-vault": {},
    }
    if depends_on is not None:
        app_spec["depends_on"] = depends_on
    source = {
        "x-infra2": {"vault": {"name": "demo-app"}},
        "services": {"app": app_spec},
    }
    return yaml.safe_load(compile_compose(source, vault_template="API_KEY=1\n"))


def _rewrite_paths(script: str, root: Path) -> str:
    mapping = {
        "/tmp/.vault_hc": str(root / "tmp/.vault_hc"),
        "/tmp/vault-agent": str(root / "tmp/vault-agent"),
        "/vault": str(root / "vault"),
    }
    return re.sub(
        r"/tmp/\.vault_hc|/tmp/vault-agent|/vault",
        lambda m: mapping[m.group(0)],
        script.replace("$$", "$"),
    )


def _setup_sandbox(
    tmp_path: Path, vault_bin_body: str
) -> tuple[Path, dict[str, str], str]:
    (tmp_path / "vault/secrets").mkdir(parents=True)
    (tmp_path / "tmp").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    vault_exe = bin_dir / "vault"
    vault_exe.write_text(vault_bin_body, encoding="utf-8")
    vault_exe.chmod(0o755)

    doc = _compiled_vault_stack()
    sidecar = doc["services"]["vault-agent"]
    env = dict(sidecar["environment"])
    template = env["VAULT_SECRETS_TEMPLATE"].replace("$$", "$")
    hcl = env["VAULT_AGENT_HCL"].replace("$$", "$")
    tpl_sha = env["VAULT_TEMPLATE_SHA256"]
    assert tpl_sha == hashlib.sha256(template.encode()).hexdigest()

    proc_env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "VAULT_ADDR": "http://vault:8200",
        "VAULT_ROLE_ID": "role-1",
        "VAULT_SECRET_ID": "secret-1",
        "CONFIGURATION_SHA256": "cfg-sha-1",
        "VAULT_TEMPLATE_SHA256": tpl_sha,
        "VAULT_AGENT_HCL": hcl.replace("/vault", str(tmp_path / "vault")),
        "VAULT_SECRETS_TEMPLATE": template,
    }
    script = _rewrite_paths(sidecar["entrypoint"][2], tmp_path)
    return tmp_path, proc_env, script


@pytest.mark.parametrize(
    "source_depends",
    [
        None,
        ["other"],
        ["vault-agent", "other"],
        {
            "vault-agent": {"condition": "service_started"},
            "db": {"condition": "service_healthy"},
        },
    ],
)
def test_x_vault_upgrades_depends_on_to_service_healthy(source_depends) -> None:
    doc = _compiled_vault_stack(depends_on=source_depends)
    services = doc["services"]
    assert "healthcheck" in services["vault-agent"]
    assert services["app"]["depends_on"]["vault-agent"] == {
        "condition": "service_healthy"
    }
    if isinstance(source_depends, dict) and "db" in source_depends:
        assert services["app"]["depends_on"]["db"] == {"condition": "service_healthy"}


def test_sidecar_clears_token_hc_and_mismatched_env_stamp_upfront(
    tmp_path: Path,
) -> None:
    root, proc_env, script = _setup_sandbox(
        tmp_path,
        "#!/bin/sh\necho 'Code: 503. Errors: Vault is sealed' >&2\nexit 1\n",
    )
    env_file = root / "vault/secrets/.env"
    stamp_file = root / "vault/secrets/.env.sha256"
    token_file = root / "vault/.token"
    hc_file = root / "tmp/.vault_hc"
    env_file.write_text("OLD_SECRET=stale\n", encoding="utf-8")
    stamp_file.write_text(
        f"{proc_env['VAULT_TEMPLATE_SHA256']}:old-cfg-sha", encoding="utf-8"
    )
    token_file.write_text("hvs.stale-token", encoding="utf-8")
    hc_file.write_text("", encoding="utf-8")

    res = subprocess.run(
        ["sh", "-c", script], env=proc_env, capture_output=True, text=True
    )
    assert res.returncode != 0
    assert not token_file.exists()
    assert not hc_file.exists()
    assert not env_file.exists()
    assert not stamp_file.exists()


def test_sidecar_preserves_stamped_env_across_transient_5xx_vault_blip(
    tmp_path: Path,
) -> None:
    root, proc_env, script = _setup_sandbox(
        tmp_path,
        "#!/bin/sh\necho 'Error making API request.\nCode: 503. Errors:\n* Vault is sealed' >&2\nexit 1\n",
    )
    expected_stamp = (
        f"{proc_env['VAULT_TEMPLATE_SHA256']}:{proc_env['CONFIGURATION_SHA256']}"
    )
    env_file = root / "vault/secrets/.env"
    stamp_file = root / "vault/secrets/.env.sha256"
    token_file = root / "vault/.token"
    hc_file = root / "tmp/.vault_hc"
    env_file.write_text("API_KEY=valid\n", encoding="utf-8")
    stamp_file.write_text(expected_stamp, encoding="utf-8")
    token_file.write_text("hvs.stale-token", encoding="utf-8")
    hc_file.write_text("", encoding="utf-8")

    res = subprocess.run(
        ["sh", "-c", script], env=proc_env, capture_output=True, text=True
    )
    assert res.returncode != 0
    assert not token_file.exists()
    assert not hc_file.exists()
    assert env_file.read_text(encoding="utf-8") == "API_KEY=valid\n"
    assert stamp_file.read_text(encoding="utf-8") == expected_stamp


@pytest.mark.parametrize(
    "auth_error",
    [
        "Code: 400. Errors:\n* invalid secret id",
        "Code: 403. Errors:\n* permission denied",
    ],
)
def test_sidecar_deletes_env_and_fails_closed_on_400_or_403_approle_error(
    tmp_path: Path, auth_error: str
) -> None:
    root, proc_env, script = _setup_sandbox(
        tmp_path,
        f"#!/bin/sh\nprintf '%s\\n' {auth_error!r} >&2\nexit 1\n",
    )
    expected_stamp = (
        f"{proc_env['VAULT_TEMPLATE_SHA256']}:{proc_env['CONFIGURATION_SHA256']}"
    )
    env_file = root / "vault/secrets/.env"
    stamp_file = root / "vault/secrets/.env.sha256"
    env_file.write_text("API_KEY=revoked\n", encoding="utf-8")
    stamp_file.write_text(expected_stamp, encoding="utf-8")

    res = subprocess.run(
        ["sh", "-c", script], env=proc_env, capture_output=True, text=True
    )
    assert res.returncode != 0
    assert not env_file.exists()
    assert not stamp_file.exists()


def _extract_hcl_command_elements(hcl: str) -> list[str]:
    """Parse HCL double-quoted strings inside `command = [...]` strictly (no unescaped inner quotes)."""
    match = re.search(r"command\s*=\s*\[(.*?)\]", hcl, re.S)
    assert match is not None, f"missing command = [...] in HCL:\n{hcl}"
    body = match.group(1)
    idx = 0
    items: list[str] = []
    while idx < len(body):
        while idx < len(body) and body[idx] in " \t\r\n,":
            idx += 1
        if idx >= len(body):
            break
        assert body[idx] == '"', (
            f"expected '\"' at offset {idx} of command list: {body!r}"
        )
        idx += 1
        chars: list[str] = []
        while idx < len(body):
            ch = body[idx]
            if ch == "\\":
                assert idx + 1 < len(body), (
                    f"trailing backslash in HCL string: {body!r}"
                )
                chars.append(body[idx + 1])
                idx += 2
                continue
            if ch == '"':
                idx += 1
                break
            chars.append(ch)
            idx += 1
        else:
            raise AssertionError(f"unterminated HCL string in command list: {body!r}")
        while idx < len(body) and body[idx] in " \t\r\n":
            idx += 1
        assert idx == len(body) or body[idx] == ",", (
            f"unexpected trailing characters after HCL string at offset {idx}: {body[idx:]!r}"
        )
        items.append("".join(chars))
    assert items, f"empty command list in HCL:\n{hcl}"
    return items


def test_vault_agent_hcl_command_quotes_are_valid_hcl() -> None:
    doc = _compiled_vault_stack()
    hcl = doc["services"]["vault-agent"]["environment"]["VAULT_AGENT_HCL"].replace(
        "$$", "$"
    )
    elements = _extract_hcl_command_elements(hcl)
    assert elements[:2] == ["sh", "-c"]
    assert '"$VAULT_EXPECTED_STAMP"' in elements[2]


def test_sidecar_atomic_write_and_healthcheck_enforce_expected_stamp(
    tmp_path: Path,
) -> None:
    # Fake vault agent: renders destination .env.tmp and runs the strictly parsed HCL exec command.
    fake_vault = """#!/bin/sh
set -e
cfg=""
for arg in "$@"; do
  case "$arg" in
    -config=*) cfg="${arg#-config=}" ;;
  esac
done
dest=$(sed -n 's/.*destination *= *"\\([^"]*\\)".*/\\1/p' "$cfg")
printf 'API_KEY=fresh\\n' > "$dest"
python3 - "$cfg" <<'PY'
import re, subprocess, sys
from pathlib import Path
hcl = Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r"command\\s*=\\s*\\[(.*?)\\]", hcl, re.S)
assert m, f"missing command in {hcl}"
body = m.group(1)
i = 0
args = []
while i < len(body):
    while i < len(body) and body[i] in " \\t\\r\\n,":
        i += 1
    if i >= len(body):
        break
    assert body[i] == '"', f"invalid HCL token at {i}: {body[i:]!r}"
    i += 1
    buf = []
    while i < len(body):
        c = body[i]
        if c == "\\\\":
            buf.append(body[i + 1])
            i += 2
        elif c == '"':
            i += 1
            break
        else:
            buf.append(c)
            i += 1
    while i < len(body) and body[i] in " \\t\\r\\n":
        i += 1
    assert i == len(body) or body[i] == ",", f"unescaped inner quote near {body[i:]!r}"
    args.append("".join(buf))
subprocess.run(args, check=True)
PY
exit 0
"""
    root, proc_env, script = _setup_sandbox(tmp_path, fake_vault)
    res = subprocess.run(
        ["sh", "-c", script], env=proc_env, capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr + res.stdout

    expected_stamp = (
        f"{proc_env['VAULT_TEMPLATE_SHA256']}:{proc_env['CONFIGURATION_SHA256']}"
    )
    assert (root / "vault/secrets/.env").read_text(
        encoding="utf-8"
    ) == "API_KEY=fresh\n"
    assert (root / "vault/secrets/.env.sha256").read_text(
        encoding="utf-8"
    ) == expected_stamp

    # Verify healthcheck enforces stamp and token.
    hc_script = _rewrite_paths(
        _compiled_vault_stack()["services"]["vault-agent"]["healthcheck"]["test"][1],
        tmp_path,
    )
    wget_exe = tmp_path / "bin/wget"
    wget_exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    wget_exe.chmod(0o755)
    (root / "vault/.token").write_text("hvs.live", encoding="utf-8")

    ok = subprocess.run(
        ["sh", "-c", hc_script], env=proc_env, capture_output=True, text=True
    )
    assert ok.returncode == 0, ok.stderr

    # Mismatched CONFIGURATION_SHA256 turns healthcheck red immediately.
    bad_env = {**proc_env, "CONFIGURATION_SHA256": "other-cfg"}
    bad = subprocess.run(
        ["sh", "-c", hc_script], env=bad_env, capture_output=True, text=True
    )
    assert bad.returncode != 0
