"""Pre-deploy schema gate: runs ``python -m infra2_sdk.delivery check-schema`` inside
the app's own published image, against the target env's live database (#698, #1824,
SSOT ``ops.standards.md`` Rule 7 / Infra-022 TODOWRITE:20).

Why this needs SSH to the VPS rather than running in-process: the check imports the
app's own SQLAlchemy metadata (``src.database:Base.metadata``). A real answer requires
the app's own dependencies and code AT THE EXACT COMMIT being deployed, which only exist
inside its published OCI image, not in infra2's own Python environment
(TODOWRITE:20). Physically checked 2026-09-22:

- The GitHub Actions deploy job has no docker daemon and no network path to the VPS's
  ``dokploy-network``. It holds the ``INFRA2_WATCHDOG_SSH_*`` key (``deploy.yml`` and
  ``reconcile-iac-inputs.yml``) and SSHes to the VPS.
- The iac-runner container has no docker socket (``bootstrap/06.iac_runner/README.md``).
- Only the VPS host itself runs the docker daemon AND sits on ``dokploy-network``.

So this SSHes to the VPS (the ``INFRA2_WATCHDOG_SSH_*`` convention that
``tools/secrets_reconcile_check.py`` and ``common/security/vault_self_refresh_audit.py``
also use) and:

1. Reads ``DATABASE_URL`` from the CURRENTLY RUNNING vault-agent sidecar's rendered
   ``/vault/secrets/.env``. The about-to-be-replaced old container uses the same value
   to reach this exact database (host and credentials do not change across an
   app-code deploy within one env).
2. Pulls that image with ``docker pull``, bounded by the rollout timeout. The first pull
   of a new image can take longer than the check: on 2026-12-11 the host read GHCR at
   171 kB/s, and a 157.6 MB Canary image took about 15 minutes. A check timeout that
   also holds the pull stops a correct deploy with no verdict.
3. Runs a throwaway container FROM THE IMAGE ABOUT TO BE DEPLOYED, entrypoint
   overridden to plain ``python3`` (the image's own entrypoint runs migrations and
   starts the app server -- NEVER let it run un-overridden here: an earlier live probe
   without ``--entrypoint`` booted a full extra app instance and ran migrations against
   staging), attached to ``dokploy-network``. The container runs ``_LAUNCHER``, which
   calls the SDK ``schema_check`` CLI with the service's ``SchemaCheckSpec`` and an
   explicit ``--db-url``. The URL travels on stdin, so it is not in any process
   argument list on the VPS.

The image owns the check code: infra2 sends only metadata names. An image whose
infra2-sdk lacks ``infra2_sdk.delivery`` cannot evaluate. ``_LAUNCHER`` then exits
``EXIT_NOT_EVALUATED`` and the gate blocks.

Fail-closed: exit 0 with a ``ROLLBACK_CLASS`` line is the only pass. Exit 1 (blocked),
exit 3 (not evaluated) and every other result -- an SSH or docker transport failure, a
timeout, an unparseable pass -- raise :class:`SchemaGateError`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from infra2_sdk.delivery import RuntimeHooksManifest

from common.core.constants import APP_SOURCES
from common.core.http_transport import http_get
from common.deploy.in_service import container_names

# The SDK schema check exit codes (infra2_sdk.delivery check-schema). 2 is argparse's
# usage error. Every code except EXIT_OK blocks the deploy.
EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_NOT_EVALUATED = 3

VERDICT_BLOCKED = "BLOCKED"
VERDICT_NOT_EVALUATED = "NOT EVALUATED"
VERDICT_NO_VERDICT = "NO VERDICT"


@dataclass(frozen=True)
class SchemaCheckSpec:
    """Where one service's code-side schema truth lives, as the SDK CLI options name it."""

    image_repository: str
    metadata: str | None = None
    imports: tuple[str, ...] = ()
    alembic_config: str | None = None
    ignore_tables: tuple[str, ...] = ()

    @property
    def compares_live_schema(self) -> bool:
        """Whether the check has code-side names to compare with the live database.

        An App whose migrations are raw SQL files declares neither ``metadata`` nor
        ``alembic_config``: its catalog comparison runs in its own CI (infra2-sdk#428).
        """
        return bool(self.metadata or self.alembic_config)


# Legacy fallback spec retained solely for todo_v4_15/app until its retirement (#2464).
_SCHEMA_CHECK_SPECS: dict[str, SchemaCheckSpec] = {
    "todo_v4_15/app": SchemaCheckSpec(
        image_repository="ghcr.io/wangzitian0/infra2-canary-todo",
        metadata="canary_schema:METADATA",
        imports=(),
        alembic_config="alembic.ini",
    ),
}

# Runs in the target image as ``python3 -c _LAUNCHER <spec options>``. It reads the
# database URL from stdin and invokes ``python -m infra2_sdk.delivery check-schema``
# with ``--db-url`` and ``--json``.
_LAUNCHER = f"""\
import contextlib
import importlib.util
import io
import json
import runpy
import sys
try:
    _spec = importlib.util.find_spec("infra2_sdk.delivery")
except Exception as exc:
    print(
        "NOT EVALUATED - deploy blocked: infra2_sdk.delivery "
        "does not import: " + repr(exc),
        file=sys.stderr,
    )
    sys.exit({EXIT_NOT_EVALUATED})
if _spec is None:
    print(
        "NOT EVALUATED - deploy blocked: the image has no "
        "infra2_sdk.delivery",
        file=sys.stderr,
    )
    sys.exit({EXIT_NOT_EVALUATED})
db_url = sys.stdin.readline().strip()
call_args = ["check-schema", *sys.argv[1:], "--db-url", db_url, "--json"]
out_buf = io.StringIO()
err_buf = io.StringIO()
old_argv = sys.argv
try:
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        sys.argv = ["infra2_sdk.delivery", *call_args]
        sys.modules.pop("infra2_sdk.delivery", None)
        try:
            runpy.run_module(
                "infra2_sdk.delivery",
                run_name="__main__",
                alter_sys=True,
            )
            code = 0
        except SystemExit as exc:
            code = (
                int(exc.code)
                if isinstance(exc.code, int)
                else (1 if exc.code else 0)
            )
except SystemExit:
    if out_buf.getvalue():
        sys.stdout.write(out_buf.getvalue())
    if err_buf.getvalue():
        sys.stderr.write(err_buf.getvalue())
    raise
except Exception as exc:
    if out_buf.getvalue():
        sys.stdout.write(out_buf.getvalue())
    if err_buf.getvalue():
        sys.stderr.write(err_buf.getvalue())
    print(
        "NOT EVALUATED - deploy blocked: infra2_sdk.delivery raised " + repr(exc),
        file=sys.stderr,
    )
    sys.exit({EXIT_NOT_EVALUATED})
finally:
    sys.argv = old_argv
raw_out = out_buf.getvalue()
raw_err = err_buf.getvalue()
if raw_err:
    sys.stderr.write(raw_err)
stripped = raw_out.strip()
payload = None
if stripped.startswith("{{"):
    try:
        parsed = json.loads(stripped)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and "rollback_class" in parsed:
        payload = parsed
if payload is not None:
    label = payload.get("label") or ""
    prefix = f"[{{label}}] " if label else ""
    print(
        f"{{prefix}}ROLLBACK_CLASS: {{payload['rollback_class']}} "
        f"pending={{payload.get('migrations_pending')}}"
    )
    if code != 0:
        details = {{
            k: payload[k]
            for k in (
                "dropped_tables",
                "dropped_columns",
                "enum_discrepancies",
                "precondition_failures",
                "new_tables",
                "additive_columns",
            )
            if payload.get(k)
        }}
        print(
            "SCHEMA_DIFF: " + json.dumps(details, sort_keys=True),
            file=sys.stderr,
        )
elif raw_out:
    sys.stdout.write(raw_out)
sys.exit(code)
"""

_DOKPLOY_NETWORK = "dokploy-network"
_VAULT_AGENT_SERVICE_KEY = "vault-agent"
_IMMUTABLE_REF_RE = re.compile(
    r"^(?:@?sha256:[0-9a-f]{64}|v\d+\.\d+\.\d+|(?:(?:ci-)?sha-)?[0-9a-f]{7,40})$"
)


def _ssh_control_path() -> str:
    return f"/tmp/infra2-schema-gate-{os.getpid()}-%r@%h:%p"


def _format_image_ref(image_repository: str, image_ref: str) -> str:
    """Join repository and tag or digest using `@` for `sha256:` / `@sha256:` refs."""
    ref = image_ref.strip()
    if ref.startswith("@sha256:"):
        return f"{image_repository}{ref}"
    if ref.startswith("sha256:"):
        return f"{image_repository}@{ref}"
    return f"{image_repository}:{ref}"


def _is_immutable_image_ref(image: str) -> bool:
    """True when ``image`` ends with an immutable digest, semver tag, or commit sha tag."""
    tail = image.rsplit("/", 1)[-1]
    if "@sha256:" in tail:
        ref_part = "@" + tail.split("@", 1)[1]
    elif ":" in tail:
        ref_part = tail.split(":", 1)[1]
    else:
        return False
    return bool(_IMMUTABLE_REF_RE.fullmatch(ref_part))


class SchemaGateError(RuntimeError):
    """The pre-deploy schema gate blocked, or could not run to a verdict.

    ``verdict`` is ``VERDICT_BLOCKED`` (exit 1), ``VERDICT_NOT_EVALUATED`` (exit 3) or
    ``VERDICT_NO_VERDICT`` (every other failure).
    """

    def __init__(self, message: str, *, verdict: str = VERDICT_NO_VERDICT) -> None:
        super().__init__(message)
        self.verdict = verdict


class SchemaManifestUnreadable(SchemaGateError):
    """The ``runtime-hooks.manifest.json`` of a commit could not be fetched.

    This says nothing about the commit: a caller that judges a release retries or holds, and
    does not refuse."""


def verdict_for_exit(returncode: int) -> str:
    """The gate verdict for a non-zero check exit code."""
    if returncode == EXIT_BLOCKED:
        return VERDICT_BLOCKED
    if returncode == EXIT_NOT_EVALUATED:
        return VERDICT_NOT_EVALUATED
    return VERDICT_NO_VERDICT


def schema_check_spec_from_hooks_manifest(
    raw: RuntimeHooksManifest | Mapping[str, Any], *, service: str = "<manifest>"
) -> SchemaCheckSpec | None:
    """Read an optional ``schema_check`` declaration from ``RuntimeHooksManifest``."""
    if isinstance(raw, RuntimeHooksManifest):
        parsed_spec = raw.schema_check
    else:
        block = raw.get("schema_check")
        if block is None:
            return None
        if not isinstance(block, Mapping):
            raise SchemaGateError(
                f"{service}: runtime-hooks.manifest.json schema_check must be a JSON object"
            )
        # Validate via infra2_sdk's RuntimeHooksManifest contract (supplying
        # inherit="sdk" only when a caller/test passes an empty check list).
        probe_raw: dict[str, Any] = dict(raw)
        if not probe_raw.get("checks") and not probe_raw.get("inherit"):
            probe_raw["inherit"] = "sdk"
        try:
            # Another repository's manifest, written against its own SDK version.
            manifest = RuntimeHooksManifest.from_dict(probe_raw, strict=False)
        except ValueError as exc:
            raise SchemaGateError(
                f"{service}: runtime-hooks.manifest.json schema_check invalid: {exc}"
            ) from None
        parsed_spec = manifest.schema_check
    if parsed_spec is None:
        return None
    if not parsed_spec.image_repository:
        raise SchemaGateError(
            f"{service}: runtime-hooks.manifest.json schema_check.image_repository "
            "must be a non-empty string"
        )
    return SchemaCheckSpec(
        image_repository=parsed_spec.image_repository,
        metadata=parsed_spec.metadata,
        imports=tuple(parsed_spec.imports),
        alembic_config=parsed_spec.alembic_config,
        ignore_tables=tuple(parsed_spec.ignore_tables),
    )


def resolve_schema_check_spec(
    service: str,
    *,
    source_sha: str = "",
    manifest_fetcher: Callable[[str], bytes] | None = None,
) -> SchemaCheckSpec | None:
    """Resolve ``SchemaCheckSpec`` from ``runtime-hooks.manifest.json`` at ``source_sha``,
    falling back to ``_SCHEMA_CHECK_SPECS`` when ``schema_check`` is absent."""
    if source_sha and (service in APP_SOURCES or manifest_fetcher is not None):
        from common.deploy.app_contract import app_hooks_manifest_path

        repo_slug = APP_SOURCES.get(service, "")
        if not repo_slug:
            app_prefix = service.split("/", 1)[0]
            repo_slug = APP_SOURCES.get(f"{app_prefix}/app", "")
        if repo_slug or manifest_fetcher is not None:
            hooks_path = app_hooks_manifest_path(service)
            url = (
                f"https://raw.githubusercontent.com/{repo_slug}/{source_sha}/{hooks_path}"
                if repo_slug
                else hooks_path
            )
            fetch = manifest_fetcher or http_get
            try:
                body = fetch(url)
            except SystemExit as exc:
                msg = str(exc)
                _, _, err_tail = msg.partition(" failed: ")
                if not re.search(r"\bHTTP(?:\s+Error)?\s+404\b", err_tail or msg):
                    raise SchemaManifestUnreadable(
                        f"{service}: failed to fetch {hooks_path} at {source_sha}: {exc}"
                    ) from None
            else:
                try:
                    raw = json.loads(
                        body.decode("utf-8") if isinstance(body, bytes) else body
                    )
                except (UnicodeDecodeError, ValueError) as exc:
                    raise SchemaGateError(
                        f"{service}: {hooks_path} at {source_sha} is not valid JSON: {exc}"
                    ) from None
                if not isinstance(raw, Mapping):
                    raise SchemaGateError(
                        f"{service}: {hooks_path} at {source_sha} must be a JSON object"
                    )
                declared = schema_check_spec_from_hooks_manifest(raw, service=service)
                if declared is not None:
                    return declared
    return _SCHEMA_CHECK_SPECS.get(service)


def declared_schema_check_problem(
    service: str,
    source_sha: str,
    *,
    manifest_fetcher: Callable[[str], bytes] | None = None,
) -> str:
    """The reason that the gate of ``staging.operation`` cannot run for the manifest of
    ``service`` at ``source_sha``, or ``""`` when it can.

    It reads the same file in the same way as ``evaluate_schema_gate``, with no image and no
    database: a ``schema_check`` block that is not an object, not valid, or has an empty
    ``image_repository`` is a defect of the release, found by file alone. An unreadable
    manifest raises ``SchemaManifestUnreadable`` and gives no verdict."""
    try:
        resolve_schema_check_spec(
            service, source_sha=source_sha, manifest_fetcher=manifest_fetcher
        )
    except SchemaManifestUnreadable:
        raise
    except SchemaGateError as exc:
        return str(exc)
    return ""


def gate_applies(
    service: str,
    *,
    source_sha: str = "",
    manifest_fetcher: Callable[[str], bytes] | None = None,
) -> bool:
    """Whether the pre-deploy check compares this service with its live database.

    True when the service declares a ``SchemaCheckSpec`` via ``runtime-hooks.manifest.json``
    (or the legacy ``_SCHEMA_CHECK_SPECS`` fallback) that names ``metadata`` or
    ``alembic_config``. Every other service is not gated. A service with persistent enums
    needs such a block (``docs/onboarding/07.new-service-sop.md``). A block with only
    ``image_repository`` and ``sql_migrations_dir`` (raw SQL migrations) compares nothing at
    deploy time: its catalog comparison runs in its own CI (infra2-sdk#428).
    """
    spec = resolve_schema_check_spec(
        service, source_sha=source_sha, manifest_fetcher=manifest_fetcher
    )
    return spec is not None and spec.compares_live_schema


_SCHEMA_CHECK_TIMEOUT_SECONDS = "30"


def schema_check_argv(service: str, spec: SchemaCheckSpec) -> list[str]:
    """The SDK ``schema_check`` options for ``spec``; ``_LAUNCHER`` adds ``--db-url``."""
    argv: list[str] = []
    if spec.metadata:
        argv += ["--metadata", spec.metadata]
    for module in spec.imports:
        argv += ["--import", module]
    if spec.alembic_config:
        argv += ["--alembic-config", spec.alembic_config]
    for table in spec.ignore_tables:
        argv += ["--ignore-table", table]
    return [*argv, "--label", service, "--timeout", _SCHEMA_CHECK_TIMEOUT_SECONDS]


def _ssh_args(host: str) -> list[str]:
    """The watchdog SSH convention (``tools/secrets_reconcile_check.py``,
    ``common/security/vault_self_refresh_audit.py``): explicit key/port/user when
    ``INFRA2_WATCHDOG_SSH_*`` are provisioned (a GitHub Actions runner has no ambient
    identity/known_hosts trust for the VPS), ambient SSH config otherwise (invoked from
    inside the VPS, where root's default identity already trusts itself).
    """
    args = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPersist=60s",
        "-o",
        f"ControlPath={_ssh_control_path()}",
    ]
    key_path = os.environ.get("INFRA2_WATCHDOG_SSH_KEY_PATH", "").strip()
    if key_path:
        args += [
            "-i",
            key_path,
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
        ]
    port = os.environ.get("INFRA2_WATCHDOG_SSH_PORT", "").strip()
    if port:
        args += ["-p", port]
    user = os.environ.get("INFRA2_WATCHDOG_SSH_USER", "").strip() or "root"
    return [*args, f"{user}@{host}"]


def _ssh_host() -> str:
    host = (
        os.environ.get("INFRA2_WATCHDOG_SSH_HOST", "").strip()
        or os.environ.get("VPS_HOST", "").strip()
    )
    if not host:
        raise SchemaGateError(
            "pre-deploy schema gate: no VPS host to SSH to "
            "(INFRA2_WATCHDOG_SSH_HOST or VPS_HOST)"
        )
    return host


def _vault_agent_container(service: str, compose_path: str, env_suffix: str) -> str:
    from common.deploy.compose_compile import load_stack

    # The compiled text names the vault-agent sidecar of an x-infra2 stack (infra2#1822).
    text = load_stack(compose_path).compiled
    names = container_names(text, env_suffix)
    name = names.get(_VAULT_AGENT_SERVICE_KEY)
    if not name:
        raise SchemaGateError(
            f"{service}: {compose_path} declares no {_VAULT_AGENT_SERVICE_KEY!r} "
            "service to read the deploy-time DATABASE_URL from"
        )
    return name


def _read_database_url(
    host: str, vault_agent_container: str, *, runner, timeout: float
) -> str:
    command = (
        f"docker exec {shlex.quote(vault_agent_container)} "
        "sh -lc 'cat /vault/secrets/.env 2>/dev/null'"
    )
    result = runner(
        [*_ssh_args(host), command], text=True, capture_output=True, timeout=timeout
    )
    if result.returncode != 0:
        # `result.stdout`/`result.stderr` here are whatever the remote side captured
        # for a `cat /vault/secrets/.env` invocation — the RENDERED SECRETS FILE itself
        # (DATABASE_URL, and possibly more the template renders). Unlike
        # ``run_schema_gate``'s own BLOCKED message (that one is the check script's
        # diagnostic text, which never contains a credential), this command's captured
        # output must NEVER be echoed into an exception a CI log could carry — one
        # failure here would otherwise print a secret straight into GitHub Actions'
        # public step log. Identify the failing step + exit code only; no content.
        raise SchemaGateError(
            "pre-deploy schema gate: could not read the rendered secrets from "
            f"{vault_agent_container} on {host} (ssh/docker exit {result.returncode}) "
            "-- command output withheld: this reads a rendered secrets file, and a "
            "failure must not risk echoing its content into a log"
        )
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SchemaGateError(
        f"pre-deploy schema gate: {vault_agent_container} on {host} rendered no "
        "DATABASE_URL to check the new image's ORM against"
    )


def _sidecar_absent(
    host: str, vault_agent_container: str, *, runner, timeout: float
) -> bool:
    """True when the Docker daemon of ``host`` answers that the sidecar does not exist.

    Each answer has its own evidence: the name on stdout for a container that exists,
    the daemon's "No such container" for one that does not. Any other answer raises.
    """
    command = (
        "docker container inspect --format '{{.Name}}' "
        f"{shlex.quote(vault_agent_container)}"
    )
    try:
        result = runner(
            [*_ssh_args(host), command], text=True, capture_output=True, timeout=timeout
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SchemaGateError(
            f"pre-deploy schema gate: the lookup of {vault_agent_container} "
            f"did not finish ({type(exc).__name__})"
        ) from None
    if (
        result.returncode == 0
        and (result.stdout or "").strip() == f"/{vault_agent_container}"
    ):
        return False
    if result.returncode == 1 and (result.stderr or "").strip().endswith(
        f"No such container: {vault_agent_container}"
    ):
        return True
    raise SchemaGateError(
        f"pre-deploy schema gate: the lookup of {vault_agent_container} gave no "
        f"answer (ssh/docker exit {result.returncode})"
    )


def database_url_from_store(service: str, environment: str, *, env_suffix: str) -> str:
    """Compose ``DATABASE_URL`` of ``service`` from its manifest and its secret store.

    The vault-agent sidecar renders this field from the same manifest and the same
    store. A first deploy has no sidecar to read. Each failure raises
    :class:`SchemaGateError`, and no message holds a store value.
    """
    from common.deploy.deployer import load_deployer_class
    from common.security import registry as secrets_registry

    prefix = f"pre-deploy schema gate: {service} has no sidecar, and"
    project, _, name = service.partition("/")
    registered = secrets_registry.lookup(project, name)
    deployer_cls = load_deployer_class(service)
    if registered is None or deployer_cls is None:
        raise SchemaGateError(f"{prefix} no secret manifest names the service")
    field = next(
        (
            item
            for item in secrets_registry.merged_manifest(registered).fields
            if item.env == "DATABASE_URL"
        ),
        None,
    )
    if field is None or not field.composed_keys or field.provided_by:
        raise SchemaGateError(
            f"{prefix} its manifest does not compose DATABASE_URL from its own store"
        )
    if set(field.composed_env) - {"ENV_SUFFIX"}:
        raise SchemaGateError(
            f"{prefix} its DATABASE_URL needs an environment name that the gate "
            "does not know"
        )
    try:
        backend = deployer_cls.secrets_backend(env=environment)
        values = {key: backend.get(key) or "" for key in field.composed_keys}
    except Exception as exc:  # noqa: BLE001 - a store that gives no value stops the deploy
        # The text of the error can hold what the store answered: name its type only.
        raise SchemaGateError(
            f"{prefix} the gate cannot read its secret store ({type(exc).__name__})"
        ) from None
    missing = sorted(key for key, value in values.items() if not value)
    if missing:
        raise SchemaGateError(
            f"{prefix} its secret store holds no {', '.join(missing)}"
        )
    url = field.composed_from.replace("{env:ENV_SUFFIX}", env_suffix)
    for key, value in values.items():
        url = url.replace(f"{{{key}}}", value)
    return url


_DB_PASSWORD_RE = re.compile(r"://([^:@\s]+):([^@\s]+)@")
_ROLLBACK_CLASS_RE = re.compile(r"^(?:\[[^\]]+\]\s+)?ROLLBACK_CLASS:\s*(\S+)")


def _sanitize_db_url(text: str) -> str:
    """Mask credentials in database URLs (e.g. postgresql://user:pass@host -> postgresql://user:******@host)."""
    return _DB_PASSWORD_RE.sub(r"://\1:******@", text)


def _sanitize_tail(raw: str | bytes | None, *, limit: int = 400) -> str:
    """Decode and sanitize the trailing ``limit`` chars of captured output."""
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    sanitized = _sanitize_db_url(text).strip()
    return sanitized[-limit:] if sanitized else ""


def _format_timeout_detail(exc: BaseException) -> str:
    """Return bounded, sanitized stdout/stderr tails for ``TimeoutExpired``."""
    if not isinstance(exc, subprocess.TimeoutExpired):
        return ""
    parts: list[str] = []
    out_tail = _sanitize_tail(exc.stdout)
    err_tail = _sanitize_tail(exc.stderr)
    if out_tail:
        parts.append(f"stdout={out_tail}")
    if err_tail:
        parts.append(f"stderr={err_tail}")
    return f" [{'; '.join(parts)}]" if parts else ""


_TRANSIENT_PULL_RE = re.compile(
    r"unexpected eof|\beof\b|connection reset|i/o timeout|tls handshake timeout|"
    r"context deadline exceeded|temporary failure|toomanyrequests|too many requests|"
    r"timed out|blob unknown|error pulling image configuration|\b50[234]\b",
    re.I,
)


def _pull_image(host: str, image: str, *, runner, timeout: float) -> None:
    """Pull ``image`` on the host with bounded timeout and 1 transient cold-blob retry."""
    remote_argv = [
        "timeout",
        "-k",
        "10",
        str(max(int(timeout), 1)),
        "docker",
        "pull",
        "--quiet",
        image,
    ]
    pull_cmd = shlex.join(remote_argv)
    if _is_immutable_image_ref(image):
        remote_cmd = (
            f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1 || {pull_cmd}"
        )
    else:
        remote_cmd = pull_cmd
    ssh_cmd = [*_ssh_args(host), remote_cmd]
    for attempt in range(2):
        try:
            result = runner(
                ssh_cmd,
                text=True,
                capture_output=True,
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            if attempt == 0:
                continue
            detail = _format_timeout_detail(exc)
            raise SchemaGateError(
                f"pre-deploy schema gate: the pull of {image} on {host} "
                f"did not finish ({type(exc).__name__}) within {timeout:g}s{detail}"
            ) from None
        if result.returncode == 0:
            return
        pull_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        is_transient = result.returncode == 124 or bool(
            _TRANSIENT_PULL_RE.search(pull_output)
        )
        if attempt == 0 and is_transient:
            continue
        detail = _sanitize_tail(pull_output, limit=500)
        raise SchemaGateError(
            f"pre-deploy schema gate: the pull of {image} on {host} failed "
            f"(exit {result.returncode}): {detail}"
        )


def _run_remote_check(
    host: str,
    *,
    image: str,
    service: str,
    spec: SchemaCheckSpec,
    database_url: str,
    runner,
    timeout: float,
) -> subprocess.CompletedProcess:
    docker_argv = [
        "timeout",
        "-k",
        "10",
        str(max(int(timeout), 1)),
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network",
        _DOKPLOY_NETWORK,
        "--memory=1g",
        "--cpus=1",
        "--entrypoint",
        "python3",
        image,
        "-c",
        _LAUNCHER,
        *schema_check_argv(service, spec),
    ]
    try:
        return runner(
            [*_ssh_args(host), shlex.join(docker_argv)],
            input=f"{database_url}\n",
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        detail = _format_timeout_detail(exc)
        raise SchemaGateError(
            f"pre-deploy schema gate: the check of {service} in {image} on {host} "
            f"did not finish ({type(exc).__name__}){detail}"
        ) from None


def run_schema_gate(
    service: str,
    *,
    compose_path: str,
    env_suffix: str,
    image_ref: str,
    host: str | None = None,
    runner=subprocess.run,
    timeout: float = 300,
    store_url: Callable[[], str] | None = None,
    pull_timeout: float | None = None,
    source_sha: str = "",
    manifest_fetcher: Callable[[str], bytes] | None = None,
    spec: SchemaCheckSpec | None = None,
) -> str:
    """Fail-closed pre-deploy schema gate; returns the ``ROLLBACK_CLASS`` on a pass.

    ``timeout`` bounds each SSH step and the check. ``pull_timeout`` bounds the pull of
    the image (default: ``timeout``); the rollout gives its own deploy timeout.

    The database URL comes from the vault-agent sidecar of the service. A first deploy
    has no sidecar: when the host answers that the container does not exist,
    ``store_url`` gives the URL, and the same check runs.

    Raises :class:`SchemaGateError` on ANY other outcome. Its ``verdict`` tells a
    discrepancy (exit 1, ``BLOCKED``) from a check that compared nothing (exit 3,
    ``NOT EVALUATED``: no DB URL, a code-side import failure, or an image without the
    SDK ``schema_check``) from a transport failure (``NO VERDICT``). Every one of them
    means "do not proceed". Callers only invoke this when :func:`gate_applies` is true.
    """
    resolved_spec = spec or resolve_schema_check_spec(
        service, source_sha=source_sha, manifest_fetcher=manifest_fetcher
    )
    if resolved_spec is None:
        raise SchemaGateError(
            f"{service}: pre-deploy schema gate has no registered backend image "
            "repository to run the check inside "
            "(runtime-hooks.manifest.json schema_check or common.deploy.schema_gate._SCHEMA_CHECK_SPECS)"
        )
    spec = resolved_spec
    resolved_host = host or _ssh_host()
    vault_agent = _vault_agent_container(service, compose_path, env_suffix)
    try:
        database_url = _read_database_url(
            resolved_host, vault_agent, runner=runner, timeout=timeout
        )
    except SchemaGateError:
        if store_url is None or not _sidecar_absent(
            resolved_host, vault_agent, runner=runner, timeout=timeout
        ):
            raise
        print(
            f"[schema gate] {service}: {vault_agent} does not exist (first deploy); "
            "the database URL comes from the secret store"
        )
        database_url = store_url()
    image = _format_image_ref(spec.image_repository, image_ref)
    _pull_image(
        resolved_host,
        image,
        runner=runner,
        timeout=timeout if pull_timeout is None else pull_timeout,
    )
    result = _run_remote_check(
        resolved_host,
        image=image,
        service=service,
        spec=spec,
        database_url=database_url,
        runner=runner,
        timeout=timeout,
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    # Parsed BEFORE the returncode check, on purpose: the SDK schema_check prints
    # ROLLBACK_CLASS on stdout for BOTH its passing and its blocked exit path (not for
    # NOT EVALUATED, exit 3, which never computed a comparison). The blocked case is
    # exactly when an operator most wants the class, so the exception carries it.
    rollback_class = ""
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        match = _ROLLBACK_CLASS_RE.match(line)
        if match:
            rollback_class = match.group(1).strip()
    if result.returncode != EXIT_OK:
        verdict = verdict_for_exit(result.returncode)
        suffix = f" (ROLLBACK_CLASS: {rollback_class})" if rollback_class else ""
        sanitized_output = _sanitize_db_url(output.strip()[-2000:])
        raise SchemaGateError(
            f"pre-deploy schema gate {verdict} {service} "
            f"(exit {result.returncode}){suffix}: {sanitized_output}",
            verdict=verdict,
        )
    if not rollback_class:
        # exit 0 with no parseable ROLLBACK_CLASS is not a real answer -- treat an
        # unparseable pass as blocking rather than trusting it (Rule 7's "never a
        # silent pass" applies to OUR parsing failures too).
        sanitized_output = _sanitize_db_url(output.strip()[-2000:])
        raise SchemaGateError(
            f"pre-deploy schema gate: {service} exited 0 but printed no ROLLBACK_CLASS "
            f"line: {sanitized_output}"
        )
    return rollback_class
