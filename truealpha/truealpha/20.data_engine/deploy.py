# Rollout trigger: deploy truealpha v0.3.20 data_engine alongside truealpha/app.
import hashlib
import http.client
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

from invoke.exceptions import CommandTimedOut
from common.common import check_service
from common.console import error, success
from common.deploy.git_refs import classify_ref
from common.deploy.deployer import Deployer, make_tasks
from common.core.facets import BackupFacet, Exemption, SecretsFacet

DAEMON_HEALTH_COMMAND = (
    'sh -c ". /secrets/.env; export '
    'DAGSTER_POSTGRES_URL=\\"\\$DATABASE_URL?options=-csearch_path%3Ddagster\\"; '
    'dagster-daemon liveness-check"'
)
CODE_SERVER_HEALTH_COMMAND = (
    "dagster api grpc-health-check --socket /var/lib/dagster/code-server.sock"
)

_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE = "ghcr.io/wangzitian0/truealpha-data-engine"
# A registry lookup that never got an answer (a dropped connection, a timeout, a reset) is
# retried; an answer — 404, 401/403, a malformed digest — is final and fails the deploy.
# 2026-09-17: the v0.0.83 staging deploy failed on one "Remote end closed connection
# without response" from ghcr.io while every other step was green.
_PIN_RESOLVE_BACKOFF_SECONDS = (2.0, 5.0)
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)


_FULL_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_TRUEALPHA_REPO = "https://github.com/wangzitian0/truealpha.git"


def _resolve_truealpha_sha(ref: str) -> str:
    from common.deploy.git_refs import resolve_to_sha

    return resolve_to_sha(ref, repo=_TRUEALPHA_REPO)


def _registry_digest(image: str, ref: str) -> str:
    """``registry/owner/name`` + tag (or digest) → ``sha256:…`` via infra2-sdk."""
    from common.deploy.git_refs import resolve_image_digest

    registry, _, name = image.partition("/")
    return resolve_image_digest(image=name, reference=ref, registry=registry)


_RELEASE_ID = re.compile(r"^release-manifest:[0-9a-f]{64}$")


class DataEngineDeployer(Deployer):
    """TrueAlpha Dagster control plane and real-source execution runtime."""

    service = "data_engine"
    compose_path = "truealpha/truealpha/20.data_engine/compose.yaml"
    upstream_manifests = ("apps/data-engine/required-env.generated.json",)
    data_path = "/data/truealpha/dagster"

    # Backup facts (#542): the backup inventory derives from these
    # (formerly the ops.backup-inventory YAML, deleted).
    backups = (
        BackupFacet(
            method="dagster_artifact_archive",
            restore_command="restore optional Dagster compute logs/IO artifacts; authoritative run metadata and raw evidence recover from Postgres and S3.",
        ),
    )
    uid = "10001"
    gid = "10001"
    secret_key = ""
    project = "truealpha"

    subdomain = None
    service_port = 3001
    # No network probe on purpose: the stack runs on host network and exposes no
    # public HTTP endpoint; container healthchecks and breakdown watch cover liveness.
    exemptions = (
        Exemption(
            check_id="probes",
            reason="host-network stack without webserver route — covered by "
            "daemon/code-server container healthchecks and breakdown watch",
        ),
    )
    service_name = "dagster-daemon"
    telemetry_service_name = "truealpha-data-engine"

    # Values sourced from the independently released TrueAlpha artifact/runtime
    # approval plane affect deployment idempotence, but cannot be reconstructed
    # from an infra2 release.  Declaring them forces a separate secret-free
    # source identity instead of letting the drift runner read Vault.
    runtime_only_config_keys = frozenset(
        {
            "IMAGE_DIGEST",
            "RELEASE_ID",
            "CAPTURE_APPROVED_BY",
            "GIT_COMMIT_SHA",
            "CONFIGURATION_SHA256",
        }
    )

    # Rollout state: graduated to production 2026-07-27 (owner-approved,
    # CAPTURE_APPROVED_BY recorded in secret/truealpha/production/data_engine).
    # The former `not_yet_in_production = True` staging scope (#500/#522/#542)
    # is removed — prod reconcile fan-out and the Vault self-refresh audit now
    # include this service, mirroring truealpha/01.postgres's graduation.

    # Vault self-refresh facts (#542): the audit inventory derives from this
    # (AppRole auth from day one).
    secrets = (
        SecretsFacet(
            vault_agent_container="truealpha-data-engine-vault-agent${ENV_SUFFIX}",
            app_containers=(
                "truealpha-dagster-daemon${ENV_SUFFIX}",
                "truealpha-dagster-code-server${ENV_SUFFIX}",
            ),
            auth_method="approle",
        ),
    )

    _POSTGRES_PORTS = {"staging": "15432", "production": "15433"}
    # MinIO's S3 host-loopback publish (platform/03.minio `_S3_HOST_PORTS`, #602).
    # This service runs `network_mode: host` for OpenD, so it reaches platform
    # services only through the host loopback, never the dokploy overlay. Mirrored
    # rather than imported: the two stacks deploy independently, and a shared
    # constant would imply an ordering that does not exist. A test asserts they agree.
    _MINIO_S3_PORTS = {"staging": "19000", "production": "19001"}
    # S3_ENDPOINT is deliberately absent: the template does not read it (#637, #1279).
    # SEC_USER_AGENT is optional: the template renders it from the data_engine path when
    # the key is present. Requiring a Vault key nothing consumes is worse than
    # not requiring it — it invites someone to "fix" the value there and observe no effect.
    _REQUIRED_SECRET_KEYS = (
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "S3_BUCKET",
        "CAPTURE_APPROVED_BY",
    )

    @classmethod
    def resolve_release_env(
        cls,
        version_ref: str,
        *,
        resolve=None,
        resolve_sha=None,
        sleep=time.sleep,
    ) -> dict[str, str]:
        """Resolve immutable data-engine release coordinates in memory without Vault writes."""
        candidate = str(version_ref).strip()
        try:
            form = classify_ref(candidate)
        except ValueError as exc:
            raise ValueError(
                f"DEPLOY_VERSION_REF must be a vX.Y.Z tag or a commit sha, got {version_ref!r}"
            ) from exc
        if form not in ("tag", "sha"):
            raise ValueError(
                f"DEPLOY_VERSION_REF must be a vX.Y.Z tag or a commit sha, got {version_ref!r}"
            )
        if form == "sha":
            candidate = candidate.lower()
        git_sha = (
            candidate
            if _FULL_SHA_RE.fullmatch(candidate)
            else (resolve_sha or _resolve_truealpha_sha)(candidate)
        )
        resolver = resolve or _registry_digest
        attempts = len(_PIN_RESOLVE_BACKOFF_SECONDS) + 1
        for attempt in range(1, attempts + 1):
            try:
                digest = resolver(_IMAGE, candidate)
                break
            except _TRANSPORT_ERRORS as exc:
                if attempt == attempts:
                    raise
                delay = _PIN_RESOLVE_BACKOFF_SECONDS[attempt - 1]
                error(
                    f"{cls.service}: registry lookup for {candidate} got no answer "
                    f"(attempt {attempt}/{attempts}: {exc}); retrying in {delay:g}s"
                )
                sleep(delay)
        if not _IMAGE_DIGEST.fullmatch(digest):
            raise ValueError(
                f"registry returned a malformed digest for {candidate}: {digest!r}"
            )
        release_id = f"release-manifest:{hashlib.sha256(f'{candidate}:{digest}'.encode()).hexdigest()}"
        success(
            f"{cls.service}: resolved release {candidate} -> {digest[:19]}… ({release_id[:31]}…)"
        )
        return {
            "IMAGE_DIGEST": digest,
            "GIT_COMMIT_SHA": git_sha,
            "RELEASE_ID": release_id,
        }

    @classmethod
    def ensure_runtime_secrets(cls, c=None, *, env: str | None = None) -> bool:
        secrets = cls.secrets_backend(env=env)
        version_ref = (os.environ.get("DEPLOY_VERSION_REF") or "").strip()
        if version_ref:
            try:
                cls.resolve_release_env(version_ref)
            except Exception as exc:  # noqa: BLE001 - every failure here must stop the deploy
                error(
                    f"{cls.service}: could not resolve release {version_ref!r}: {exc}"
                )
                return False
        missing = [
            key for key in cls._REQUIRED_SECRET_KEYS if not (secrets.get(key) or "")
        ]
        if missing:
            error(f"Missing TrueAlpha data-engine Vault fields: {', '.join(missing)}")
            return False
        return True

    @classmethod
    def _remote_release_env(cls, env: dict | None) -> dict[str, str]:
        """Read existing release identity from remote Dokploy compose when DEPLOY_VERSION_REF is unset."""
        try:
            compose = cls._find_remote_compose(env or cls.env())
            if isinstance(compose, dict) and compose.get("composeId"):
                from common.deploy.dokploy_client import get_dokploy
                from common.deploy.env_util import _parse_env_text

                domain = (env or {}).get("INTERNAL_DOMAIN") or ""
                host = f"cloud.{domain}" if domain else None
                raw_env = get_dokploy(host=host).get_compose_env(compose["composeId"])
                parsed = _parse_env_text(raw_env or "")
                return {
                    k: parsed[k]
                    for k in ("IMAGE_DIGEST", "GIT_COMMIT_SHA", "RELEASE_ID")
                    if parsed.get(k)
                }
        except Exception:  # noqa: BLE001
            return {}
        return {}

    @classmethod
    def compose_env_base(cls, env: dict | None = None) -> dict[str, str]:
        base = super().compose_env_base(env)
        secrets = cls.secrets_backend()
        environment = base.get("ENV", "production")
        version_ref = (os.environ.get("DEPLOY_VERSION_REF") or "").strip()
        release_env = cls.resolve_release_env(version_ref) if version_ref else {}
        if not release_env:
            release_env = cls._remote_release_env(env)
        image_digest = (
            release_env.get("IMAGE_DIGEST") or secrets.get("IMAGE_DIGEST") or ""
        )
        release_id = release_env.get("RELEASE_ID") or secrets.get("RELEASE_ID") or ""
        git_sha = (
            release_env.get("GIT_COMMIT_SHA")
            or secrets.get("GIT_COMMIT_SHA")
            or "unknown"
        )
        approved_by = secrets.get("CAPTURE_APPROVED_BY") or ""
        if not _IMAGE_DIGEST.fullmatch(image_digest):
            raise ValueError("IMAGE_DIGEST must be configured before deployment")
        if not _RELEASE_ID.fullmatch(release_id):
            raise ValueError("RELEASE_ID must be configured before deployment")
        if not approved_by:
            raise ValueError("CAPTURE_APPROVED_BY must be configured before deployment")

        base.update(cls._release_recomputable_env(environment))
        base.update(
            {
                "IMAGE_DIGEST": image_digest,
                "RELEASE_ID": release_id,
                "CAPTURE_APPROVED_BY": approved_by,
                "GIT_COMMIT_SHA": git_sha,
            }
        )
        compiled = cls._compiled_compose()
        # The compiled sidecar embeds its template and ignores VAULT_SECRETS_TEMPLATE
        # (#1822 Slice 3). A release template that is not the compiled one stops here,
        # matching app stacks; an equal one adds nothing.
        vault_template = (env if env is not None else cls.env()).get(
            "VAULT_SECRETS_TEMPLATE", ""
        )
        if vault_template:
            cls._assert_release_template(vault_template, compiled)
        base["CONFIGURATION_SHA256"] = cls._configuration_sha256(base, compiled)
        return base

    @classmethod
    def _compiled_compose(cls) -> str:
        """The compiled text of compose.yaml: the text that the deploy uploads as raw."""
        from common.deploy.compose_compile import load_stack

        return load_stack(cls.compose_path).compiled

    @classmethod
    def _assert_release_template(cls, encoded: str, compiled: str) -> None:
        """Raise ValueError when the base64 release template is not the compiled one."""
        import base64

        from common.deploy.compose_compile import vault_template_label

        try:
            release = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"{cls.service}: VAULT_SECRETS_TEMPLATE is not base64 UTF-8 text: {exc}"
            ) from None
        label = vault_template_label(compiled)
        got = hashlib.sha256(release.encode("utf-8")).hexdigest()
        if not label or got != label:
            raise ValueError(
                f"{cls.service}: the release Vault template (sha256 {got[:12]}) is not "
                f"the compiled template of {cls.compose_path} (sha256 "
                f"{label[:12] or 'none'}). Regenerate env.manifest.json from the release "
                "tag (tools/app_manifest_sync.py --write), merge, then deploy again"
            )

    #: Where the governed moomoo origins run (truealpha#854, #874).
    _MOOMOO_ORIGIN_ENVIRONMENTS = ("staging", "production")

    @classmethod
    def _release_recomputable_env(cls, environment: str) -> dict[str, str]:
        return {
            "TA_POSTGRES_PORT": cls._POSTGRES_PORTS.get(environment, "0"),
            "TA_MINIO_S3_PORT": cls._MINIO_S3_PORTS.get(environment, "0"),
            # truealpha#854: the moomoo origins soaked on staging and were proven on a
            # manual forced TOPT tick there (2026-09-16 11:08Z, truealpha#874). Production
            # turns them on through this reviewed change (part of CONFIGURATION_SHA256: a
            # new configuration identity, never an ambient env edit). Any other
            # environment stays off.
            "MOOMOO_KLINE_ORIGIN_ENABLED": "true"
            if environment in cls._MOOMOO_ORIGIN_ENVIRONMENTS
            else "false",
            "MOOMOO_FINANCIALS_ORIGIN_ENABLED": "true"
            if environment in cls._MOOMOO_ORIGIN_ENVIRONMENTS
            else "false",
        }

    @classmethod
    def source_config_env_base(cls, env: dict | None = None) -> dict[str, str]:
        """Build infra release identity without reading TrueAlpha runtime secrets."""
        base = super().compose_env_base(env)
        base.update(cls._release_recomputable_env(base.get("ENV", "production")))
        return base

    @classmethod
    def _configuration_sha256(
        cls, public_env: dict[str, str], compiled: str | None = None
    ) -> str:
        """Hash the compiled compose, the Vault policy and the public env (#1822).

        The compiled text holds the vault-agent config and template and runs the image
        dagster-entrypoint.sh, so no other stack file is deployed.
        """
        text = cls._compiled_compose() if compiled is None else compiled
        policy = Path(__file__).resolve().parent / "vault-policy.hcl"
        artifacts = [
            ("compose.compiled.yaml", hashlib.sha256(text.encode("utf-8")).hexdigest()),
            ("vault-policy.hcl", hashlib.sha256(policy.read_bytes()).hexdigest()),
        ]
        payload = {
            "public_env": dict(sorted(public_env.items())),
            "artifacts": artifacts,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    #: A first pull of the ~1 GB data-engine image took longer than the original 90 s
    #: window on 2026-07-27 and again on 2026-09-04 (#595): the sync reported the OLD
    #: digest while the pull was still in flight, and the containers came up on the new
    #: one seconds later. So the verification first pulls the promoted digest itself
    #: (Docker shares layers with the pull compose already started; the call returns when
    #: the image is local), then expects the containers to switch, then waits for their
    #: healthchecks: a deploy is applied when the promoted build is RUNNING, not merely
    #: recorded.
    PULL_DEADLINE_SECONDS = 600
    SWITCH_DEADLINE_SECONDS = 180
    HEALTH_DEADLINE_SECONDS = 300
    POLL_INTERVAL_SECONDS = 5

    @classmethod
    def verify_runtime_applied(cls, c, env_vars: dict[str, str]) -> str | None:
        expected_digest = env_vars["IMAGE_DIGEST"]
        expected_image = f"ghcr.io/wangzitian0/truealpha-data-engine@{expected_digest}"
        e = cls.env()
        host = e.get("VPS_HOST")
        if not host:
            return "VPS_HOST is unavailable for runtime image verification"
        ssh_user = e.get("VPS_SSH_USER") or "root"
        suffix = e.get("ENV_SUFFIX") or ""
        containers = (
            f"truealpha-dagster-daemon{suffix}",
            f"truealpha-dagster-code-server{suffix}",
        )

        def remote(command: str, timeout: int | None = None):
            try:
                return c.run(
                    "ssh -o BatchMode=yes -o ConnectTimeout=10 "
                    "-o ControlMaster=auto -o ControlPersist=60s "
                    "-o ControlPath=/tmp/infra2-data-engine-%r@%h:%p "
                    f'{ssh_user}@{host} "{command}"',
                    warn=True,
                    hide=True,
                    timeout=timeout,
                )
            except CommandTimedOut as timed_out:
                return SimpleNamespace(
                    ok=False,
                    stdout="",
                    stderr=f"timed out after {timed_out.timeout}s",
                    returncode=124,
                )

        # invoke raises CommandTimedOut when `timeout=` elapses instead of returning a
        # failed Result (review on #645); both shapes become the same fail-closed string.
        try:
            pulled = remote(
                f"docker image inspect {expected_image} >/dev/null 2>&1 || "
                f"timeout -k 10 {cls.PULL_DEADLINE_SECONDS} docker pull -q {expected_image}",
                timeout=cls.PULL_DEADLINE_SECONDS,
            )
        except CommandTimedOut as timed_out:
            pulled = None
            detail = [f"timed out after {timed_out.timeout}s"]
        else:
            detail = (pulled.stderr or pulled.stdout or "").strip().splitlines()
        if pulled is None or not pulled.ok:
            return (
                f"promoted image {expected_digest[:19]}… could not be pulled on {host} within "
                f"{cls.PULL_DEADLINE_SECONDS}s: {detail[-1] if detail else 'no output'}"
            )

        deadline = time.monotonic() + cls.SWITCH_DEADLINE_SECONDS
        last_error = "containers did not expose the promoted image"
        while True:
            mismatches = []
            for container in containers:
                result = remote(
                    f"docker inspect -f '{{{{.Config.Image}}}}' {container}",
                    timeout=15,
                )
                actual = (result.stdout or "").strip()
                if not result.ok or actual != expected_image:
                    mismatches.append(f"{container}={actual or 'unavailable'}")
            if not mismatches:
                break
            last_error = ", ".join(mismatches)
            if time.monotonic() >= deadline:
                return f"promoted image digest was not applied: {last_error}"
            time.sleep(cls.POLL_INTERVAL_SECONDS)

        deadline = time.monotonic() + cls.HEALTH_DEADLINE_SECONDS
        while True:
            unhealthy = []
            for container in containers:
                result = remote(
                    f"docker inspect -f '{{{{if .State.Health}}}}{{{{.State.Health.Status}}}}"
                    f"{{{{else}}}}{{{{.State.Status}}}}{{{{end}}}}' {container}",
                    timeout=15,
                )
                status = (result.stdout or "").strip()
                if not result.ok or status not in {"healthy", "running"}:
                    unhealthy.append(f"{container}={status or 'unavailable'}")
            if not unhealthy:
                return None
            if time.monotonic() >= deadline:
                return (
                    f"promoted image is running but not healthy after "
                    f"{cls.HEALTH_DEADLINE_SECONDS}s: {', '.join(unhealthy)}"
                )
            time.sleep(cls.POLL_INTERVAL_SECONDS)


def _check_status(c):
    """Check the persistent daemon heartbeat and code server."""
    daemon = check_service(
        c,
        "truealpha-dagster-daemon",
        DAEMON_HEALTH_COMMAND,
    )
    code_server = check_service(
        c,
        "truealpha-dagster-code-server",
        CODE_SERVER_HEALTH_COMMAND,
    )
    return {
        "is_ready": daemon["is_ready"] and code_server["is_ready"],
        "details": f"daemon={daemon['details']}, code_server={code_server['details']}",
    }


_tasks = make_tasks(DataEngineDeployer, SimpleNamespace(status=_check_status))
status = _tasks["status"]
sync = _tasks["sync"]
