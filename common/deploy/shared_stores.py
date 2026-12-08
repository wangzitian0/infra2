"""Provision shared Postgres databases/roles and S3 buckets for App rows (#2239)."""

from __future__ import annotations

import io
import json
import re
import shlex
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from common.console import error, info, success, warning
from common.core.environ import get_env
from common.security.store import generate_password, get_secrets
from common.security.supply import write_store_keys

PG_ATTEMPTS = 6
PG_RETRY_SECONDS = 5.0
PG_CONNECTION_LIMIT = 20

# token_urlsafe(32), the runtime generator, yields only these characters.
_PG_PASSWORD = re.compile(r"[A-Za-z0-9_-]{16,128}")
_PG_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*")


class _WholeText(io.StringIO):
    """Give invoke the whole text on its first read (#2194)."""

    def read(self, _size: int | None = -1, /) -> str:
        return super().read(-1)


def redact_password(text: str, password: str) -> str:
    """Remove password literals and SQL PASSWORD clauses before printing."""
    if password:
        text = text.replace(password, "<redacted>")
    return re.sub(r"(?i)(PASSWORD\s+)'[^']*'", r"\1<redacted>", text)


def shared_postgres_sql(
    pairs: Sequence[tuple[str, str]],
    password: str,
    *,
    connection_limit: int = PG_CONNECTION_LIMIT,
) -> str:
    """Return idempotent SQL to ensure shared Postgres roles, databases, and table ownership."""
    if not _PG_PASSWORD.fullmatch(password or ""):
        raise ValueError(
            "shared Postgres password must be 16-128 characters from [A-Za-z0-9_-]"
        )
    if not pairs:
        raise ValueError(
            "shared_postgres_sql requires at least one (role, database) pair"
        )
    for role, db in pairs:
        if not _PG_IDENTIFIER.fullmatch(role) or not _PG_IDENTIFIER.fullmatch(db):
            raise ValueError(f"invalid Postgres identifier pair: ({role!r}, {db!r})")

    attributes = (
        "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
        f"CONNECTION LIMIT {connection_limit}"
    )
    parts: list[str] = [
        "SET log_min_error_statement = 'panic';\n",
        "SET log_statement = 'none';\n",
        "SET log_min_duration_statement = -1;\n",
    ]
    for role, db in pairs:
        parts.append(
            "DO $do$\nBEGIN\n"
            f"  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN\n"
            f"    CREATE ROLE {role} {attributes};\n"
            "  END IF;\n"
            "END\n$do$;\n"
            f"ALTER ROLE {role} WITH {attributes} PASSWORD '{password}';\n"
        )
        if db != "postgres":
            parts.append(
                f"SELECT 'CREATE DATABASE {db} OWNER {role}' "
                f"WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '{db}')\\gexec\n"
            )
    for role, db in pairs:
        if db == "postgres":
            continue
        parts.append(
            f"\\connect {db}\n"
            "DO $own$\nDECLARE stmt text;\nBEGIN\n"
            "  FOR stmt IN\n"
            f"    SELECT format('ALTER TABLE %I.%I OWNER TO %I', schemaname, tablename, '{role}')\n"
            f"    FROM pg_tables WHERE schemaname = 'public' AND tableowner <> '{role}'\n"
            "    UNION ALL\n"
            f"    SELECT format('ALTER TYPE %I.%I OWNER TO %I', n.nspname, t.typname, '{role}')\n"
            "    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace\n"
            f"    WHERE n.nspname = 'public' AND t.typtype = 'e' AND t.typowner <> '{role}'::regrole\n"
            "  LOOP\n    EXECUTE stmt;\n  END LOOP;\nEND\n$own$;\n"
            "\\connect postgres\n"
        )
    return "".join(parts)


def _run_on_vps(
    c: Any,
    e: Mapping[str, Any],
    command: str,
    *,
    on_host: Callable[..., Any] | None = None,
    in_stream: Any = None,
) -> Any:
    """Execute ``command`` on the VPS host via ``on_host`` or ``c.run(ssh ...)``."""
    if on_host is not None:
        if in_stream is None:
            return on_host(command)
        return on_host(command, in_stream=in_stream)
    host = str(e.get("VPS_HOST") or "").strip()
    if not host:
        raise RuntimeError(f"VPS_HOST unset; cannot run remote command: {command}")
    user = str(e.get("VPS_SSH_USER") or "root").strip() or "root"
    dest = shlex.quote(f"{user}@{host}")
    kwargs: dict[str, Any] = {"hide": True, "warn": True}
    if in_stream is not None:
        kwargs["in_stream"] = in_stream
    return c.run(f"ssh {dest} {shlex.quote(command)}", **kwargs)


def ensure_shared_postgres(
    c: Any,
    *,
    env: str | None,
    pairs: Sequence[tuple[str, str]],
    password: str,
    label: str = "shared-postgres",
    on_host: Callable[..., Any] | None = None,
    attempts: int = PG_ATTEMPTS,
    retry_seconds: float = PG_RETRY_SECONDS,
    env_dict: Mapping[str, Any] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    error_fn: Callable[[str], Any] = error,
    info_fn: Callable[[str], Any] = info,
) -> bool:
    """Create or refresh shared Postgres roles and databases on platform-postgres."""
    e = env_dict if env_dict is not None else (get_env(env) if env else get_env())
    try:
        sql = shared_postgres_sql(pairs, password)
    except ValueError as exc:
        error_fn(f"{label}: {exc}")
        return False

    container = f"platform-postgres{e.get('ENV_SUFFIX') or ''}"
    cmd = f"docker exec -i {container} psql -U postgres -v ON_ERROR_STOP=1 -q"
    result: Any = None
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            result = _run_on_vps(c, e, cmd, on_host=on_host, in_stream=_WholeText(sql))
        except RuntimeError as exc:
            error_fn(f"{label}: {exc}")
            return False
        if not getattr(result, "failed", False) or attempt == attempts:
            break
        info_fn(
            f"{label}: psql in {container} failed (attempt {attempt} of {attempts}); "
            f"retrying in {retry_seconds:g} s"
        )
        sleep_fn(retry_seconds)

    if result is None or getattr(result, "failed", False):
        stderr_clean = redact_password(
            (getattr(result, "stderr", "") or "").strip(), password
        )
        roles = ", ".join(role for role, _ in pairs)
        error_fn(
            f"{label}: could not provision Postgres role(s) {roles}: {stderr_clean}"
        )
        return False

    roles = ", ".join(role for role, _ in pairs)
    info_fn(f"{label}: Postgres role(s) {roles} present and current")
    return True


def _s3_root_credentials(env_name: str) -> tuple[str, str] | None:
    normalized = "production" if env_name == "prod" else env_name
    root_env = normalized if normalized in ("staging", "production") else "staging"
    s3_secrets: Any = None
    for service_key in ("s3", "minio"):
        try:
            candidate = get_secrets("platform", service_key, root_env)
            if candidate.get("root_password"):
                s3_secrets = candidate
                break
        except Exception:  # noqa: BLE001 - try fallback service key
            continue
    if s3_secrets is None:
        return None
    root_user = str(s3_secrets.get("root_user") or "admin").strip() or "admin"
    root_password = str(s3_secrets.get("root_password") or "").strip()
    if not root_password:
        return None
    return root_user, root_password


def _ensure_s3_scoped_account(
    c: Any,
    e: Mapping[str, Any],
    *,
    container_name: str,
    bucket: str,
    access_key: str,
    secret_key: str,
    on_host: Callable[..., Any] | None = None,
) -> bool:
    """Create or update scoped S3 credentials and attach a read/write bucket policy."""
    cred_payload = f"{access_key}\n{secret_key}\n"
    user_cmd = f"docker exec -i {shlex.quote(container_name)} sh -c " + shlex.quote(
        "IFS= read -r ak && IFS= read -r sk && "
        '(mc admin user add local "$ak" "$sk" || '
        '{ mc admin user remove local "$ak" >/dev/null 2>&1 || true; '
        'mc admin user add local "$ak" "$sk"; })'
    )
    user_res = _run_on_vps(
        c, e, user_cmd, on_host=on_host, in_stream=_WholeText(cred_payload)
    )
    if getattr(user_res, "failed", False):
        stderr_clean = redact_password(
            (getattr(user_res, "stderr", "") or "").strip(), secret_key
        )
        error(f"s3: failed to provision scoped user {access_key}: {stderr_clean}")
        return False

    safe_bucket = "".join(ch if ch.isalnum() else "_" for ch in bucket)
    policy_name = f"{safe_bucket}_readwrite"
    policy_doc = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetBucketLocation", "s3:ListBucket"],
                    "Resource": [f"arn:aws:s3:::{bucket}"],
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:DeleteObject", "s3:GetObject", "s3:PutObject"],
                    "Resource": [f"arn:aws:s3:::{bucket}/*"],
                },
            ],
        }
    )
    policy_path = f"/tmp/{policy_name}.json"
    policy_cmd = f"docker exec -i {shlex.quote(container_name)} sh -c " + shlex.quote(
        f"cat > {shlex.quote(policy_path)} && "
        f"(mc admin policy create local {shlex.quote(policy_name)} {shlex.quote(policy_path)} || true)"
    )
    policy_res = _run_on_vps(
        c, e, policy_cmd, on_host=on_host, in_stream=_WholeText(policy_doc)
    )
    if getattr(policy_res, "failed", False):
        warning(
            f"s3: failed to register bucket policy {policy_name}: "
            f"{(getattr(policy_res, 'stderr', '') or '').strip()}"
        )

    attach_cmd = (
        f"docker exec {shlex.quote(container_name)} "
        f"mc admin policy attach local {shlex.quote(policy_name)} "
        f"--user {shlex.quote(access_key)}"
    )
    attach_res = _run_on_vps(c, e, attach_cmd, on_host=on_host)
    if getattr(attach_res, "failed", False):
        error(
            f"s3: failed to attach policy {policy_name} to {access_key}: "
            f"{(getattr(attach_res, 'stderr', '') or '').strip()}"
        )
        return False
    return True


def ensure_shared_s3_bucket(
    c: Any,
    *,
    env: str | None,
    bucket: str,
    vault_project: str,
    vault_service: str,
    on_host: Callable[..., Any] | None = None,
    public_download: bool = False,
) -> tuple[bool, tuple[str, ...]]:
    """Ensure shared S3 bucket and scoped credentials exist; return ``(ok, changed_keys)``."""
    e = get_env(env) if env else get_env()
    raw_env = env or str(e.get("ENV") or "production")
    env_name = "production" if raw_env == "prod" else raw_env
    env_suffix = str(e.get("ENV_SUFFIX") or "")
    container_name = f"platform-s3{env_suffix}"

    app_store = get_secrets(project=vault_project, service=vault_service, env=env_name)
    try:
        access_key = str(app_store.get("S3_ACCESS_KEY") or "").strip()
        secret_key = str(app_store.get("S3_SECRET_KEY") or "").strip()
        stored_bucket = str(app_store.get("S3_BUCKET") or "").strip()
    except Exception:  # noqa: BLE001 - treat unreadable store key as missing
        access_key = ""
        secret_key = ""
        stored_bucket = ""

    creds = _s3_root_credentials(env_name)
    if creds is None:
        error(
            f"{vault_project}/{vault_service}: S3 root_password missing in platform/{env_name}/s3"
        )
        return False, ()
    root_user, root_password = creds

    alias_payload = json.dumps(
        {
            "url": "http://127.0.0.1:9000",
            "accessKey": root_user,
            "secretKey": root_password,
            "api": "s3v4",
            "path": "auto",
        }
    )
    alias_cmd = (
        f"docker exec -i {shlex.quote(container_name)} mc alias import local /dev/stdin"
    )
    try:
        alias_res = _run_on_vps(
            c, e, alias_cmd, on_host=on_host, in_stream=_WholeText(alias_payload)
        )
    except RuntimeError as exc:
        error(f"{vault_project}/{vault_service}: {exc}")
        return False, ()
    if getattr(alias_res, "failed", False):
        error(
            f"{vault_project}/{vault_service}: failed to configure mc admin alias on {container_name}: "
            f"{redact_password((getattr(alias_res, 'stderr', '') or '').strip(), root_password)}"
        )
        return False, ()

    mb_cmd = f"docker exec {shlex.quote(container_name)} mc mb local/{shlex.quote(bucket)} --ignore-existing"
    mb_res = _run_on_vps(c, e, mb_cmd, on_host=on_host)
    if getattr(mb_res, "failed", False):
        error(
            f"{vault_project}/{vault_service}: failed to ensure bucket {bucket!r}: "
            f"{(getattr(mb_res, 'stderr', '') or '').strip()}"
        )
        return False, ()

    anon_mode = "download" if public_download else "none"
    anon_cmd = (
        f"docker exec {shlex.quote(container_name)} "
        f"mc anonymous set {anon_mode} local/{shlex.quote(bucket)}"
    )
    anon_res = _run_on_vps(c, e, anon_cmd, on_host=on_host)
    if getattr(anon_res, "failed", False):
        warning(
            f"{vault_project}/{vault_service}: failed to set bucket anonymous {anon_mode}: "
            f"{(getattr(anon_res, 'stderr', '') or '').strip()}"
        )

    updates: dict[str, str] = {}
    if not access_key or not secret_key:
        access_key = access_key or bucket.replace("-", "_")
        secret_key = secret_key or generate_password(32)
        if not _ensure_s3_scoped_account(
            c,
            e,
            container_name=container_name,
            bucket=bucket,
            access_key=access_key,
            secret_key=secret_key,
            on_host=on_host,
        ):
            return False, ()
        updates["S3_ACCESS_KEY"] = access_key
        updates["S3_SECRET_KEY"] = secret_key
        updates["S3_BUCKET"] = bucket
    elif stored_bucket != bucket:
        updates["S3_BUCKET"] = bucket

    if updates:
        if not write_store_keys(app_store, updates):
            error(
                f"{vault_project}/{vault_service}: failed to persist {sorted(updates)} to Vault"
            )
            return False, ()
        success(
            f"{vault_project}/{vault_service}: provisioned shared S3 bucket {bucket!r}"
        )
    return True, tuple(sorted(updates))


__all__ = [
    "PG_ATTEMPTS",
    "PG_CONNECTION_LIMIT",
    "PG_RETRY_SECONDS",
    "ensure_shared_postgres",
    "ensure_shared_s3_bucket",
    "redact_password",
    "shared_postgres_sql",
]
