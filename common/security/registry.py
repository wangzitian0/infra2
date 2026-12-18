"""Which manifests describe each deployed service (plan PR-D/E).

One registry for everything derived from a service's environment manifest: the Vault
Agent template and policy (common/security/secrets_render.py), the secret supply on deploy
(common/security/supply.py) and the daily reconcile (tools/secrets_reconcile.py).
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from common.core._sdk_wire import field_store_key, parse_env_manifest_dict
from common.core.constants import REPO_ROOT

# The SERVICES table is plain data and is read by contexts without the SDK (the ops-checks
# vault audit installs neither the SDK nor a manifest loader); only manifest loading needs
# infra2_sdk, so it is imported where it is used.
if TYPE_CHECKING:
    from common.security.manifest_model import EnvironmentManifest

ROOT = REPO_ROOT
ENVIRONMENTS = ("production", "staging")


@dataclass(frozen=True)
class Service:
    directory: str
    project: str
    service: str
    manifests: tuple[str, ...]
    source_env: str | None = None
    exclude_groups: tuple[str, ...] = ()
    # Variables the stack supplies another way (a preview's ephemeral database DSN).
    exclude_envs: tuple[str, ...] = ()
    # Fixed environments the service deploys to; the reconcile walks these.
    environments: tuple[str, ...] = ENVIRONMENTS
    # Store keys an operator task reads directly and the Vault Agent template never
    # renders (they must not reach the container). Declared here so the reconcile can
    # tell "documented, ops-only" from "nobody knows what this is", and so the prune
    # keeps them. Each entry names its reader.
    store_only_keys: tuple[str, ...] = ()
    # Hand-written files stay authoritative until the service is migrated: while
    # ``generated`` is False the manifest is still rendered and gated (so it cannot
    # rot), but the files on disk are neither compared nor rewritten.
    generated: bool = True
    # The IaC runner's policy is its *writer* identity (create/update on every project),
    # a bootstrap concern that no manifest describes; its template is still generated.
    policy: bool = True
    # Store keys mirrored back to 1Password when generated at runtime (owned by infra2).
    mirror_to_1password_keys: tuple[str, ...] = ()
    # Ephemeral preview overrides on the canonical 10.app stack (mode="preview").
    preview_source_env: str | None = None
    preview_exclude_envs: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.project}/{self.service}"

    @property
    def preview(self) -> bool:
        return self.source_env is not None


SERVICES: tuple[Service, ...] = (
    Service(
        "bootstrap/06.iac_runner",
        "bootstrap",
        "iac_runner",
        ("bootstrap/06.iac_runner/env.manifest.json",),
        policy=False,
        environments=("production",),
        mirror_to_1password_keys=("WEBHOOK_SECRET",),
    ),
    Service(
        "platform/01.postgres",
        "platform",
        "postgres",
        ("platform/01.postgres/env.manifest.json",),
    ),
    Service(
        "platform/02.redis",
        "platform",
        "redis",
        ("platform/02.redis/env.manifest.json",),
    ),
    Service(
        "platform/03.s3",
        "platform",
        "minio",
        ("platform/03.s3/env.manifest.json",),
        mirror_to_1password_keys=("root_password",),
    ),
    Service(
        "platform/10.authentik",
        "platform",
        "authentik",
        ("platform/10.authentik/env.manifest.json",),
        # platform/10.authentik/shared_tasks.py reads root_token for the admin API; it is
        # an operator credential and deliberately never rendered into the container.
        store_only_keys=("root_token",),
        mirror_to_1password_keys=("bootstrap_password",),
    ),
    Service(
        "platform/12.alerting",
        "platform",
        "alerting",
        ("platform/12.alerting/env.manifest.json",),
    ),
    Service(
        "platform/23.prefect",
        "platform",
        "prefect",
        ("platform/23.prefect/env.manifest.json",),
    ),
    Service(
        "platform/24.openpanel",
        "platform",
        "openpanel",
        ("platform/24.openpanel/env.manifest.json",),
    ),
    Service(
        "finance_report/finance_report/01.postgres",
        "finance_report",
        "postgres",
        ("finance_report/finance_report/01.postgres/env.manifest.json",),
    ),
    Service(
        "finance_report/finance_report/02.redis",
        "finance_report",
        "redis",
        ("finance_report/finance_report/02.redis/env.manifest.json",),
    ),
    Service(
        "truealpha/truealpha/01.postgres",
        "truealpha",
        "postgres",
        ("truealpha/truealpha/01.postgres/env.manifest.json",),
    ),
    # App stacks: the stack baseline manifest lives in the stack directory (#1320);
    # at deploy time the receiver merges the deployed release manifest on top of it
    # to render the Vault Agent template. Environment-specific config (S3 endpoint,
    # rate limits, telemetry) lives in the compose file / Deployer, not in the template.
    Service(
        "finance_report/finance_report/10.app",
        "finance_report",
        "app",
        ("finance_report/finance_report/10.app/env.manifest.json",),
        # _ensure_s3_bucket reads the bucket name back to decide whether the scoped
        # user already exists; the compose supplies the same name to the container.
        store_only_keys=("S3_BUCKET",),
        preview_source_env="staging",
        preview_exclude_envs=("DATABASE_URL", "REDIS_URL", "PREVIEW_DATABASE_URL"),
    ),
    Service(
        "truealpha/truealpha/10.app",
        "truealpha",
        "app",
        ("truealpha/truealpha/10.app/env.manifest.json",),
        # same bucket-provisioning read as finance_report/app
        store_only_keys=("S3_BUCKET",),
        mirror_to_1password_keys=("MCP_BEARER_TOKEN",),
        preview_source_env="staging",
        preview_exclude_envs=(
            "DATABASE_URL",
            "MIGRATIONS_DATABASE_URL",
            "PREVIEW_DATABASE_URL",
            "TA_EMAIL",
            "TA_MEMBER_EMAIL",
            "TA_PASSWORD",
        ),
    ),
    Service(
        "truealpha/truealpha/20.data_engine",
        "truealpha",
        "data_engine",
        ("truealpha/truealpha/20.data_engine/env.manifest.json",),
        # Capture governance approval and bucket name remain in Vault until migrated
        # to the release/decision plane; immutable release coordinates (IMAGE_DIGEST,
        # GIT_COMMIT_SHA, RELEASE_ID) resolve at deploy time from DEPLOY_VERSION_REF.
        store_only_keys=(
            "CAPTURE_APPROVED_BY",
            "S3_BUCKET",
        ),
    ),
    Service(
        "todo_v4_15/todo_v4_15/10.app",
        "todo_v4_15",
        "app",
        ("todo_v4_15/todo_v4_15/10.app/env.manifest.json",),
        store_only_keys=("S3_BUCKET",),
        preview_source_env="staging",
        preview_exclude_envs=("DATABASE_URL", "REDIS_URL"),
    ),
    Service(
        "todo_v4_16/todo_v4_16/10.app",
        "todo_v4_16",
        "app",
        ("todo_v4_16/todo_v4_16/10.app/env.manifest.json",),
        store_only_keys=("S3_BUCKET",),
        preview_source_env="staging",
        preview_exclude_envs=("DATABASE_URL", "REDIS_URL"),
    ),
    Service(
        "todo_v4_17/todo_v4_17/10.app",
        "todo_v4_17",
        "app",
        ("todo_v4_17/todo_v4_17/10.app/env.manifest.json",),
        environments=("staging",),
        store_only_keys=("S3_BUCKET",),
        preview_source_env="staging",
        preview_exclude_envs=("DATABASE_URL", "REDIS_URL"),
    ),
)


def manifest_file(path: str, *, root: Path = ROOT) -> Path:
    """The file that holds the manifest ``path`` names, under ``root``."""
    return root / path


def load_manifest(path: str, *, root: Path = ROOT) -> EnvironmentManifest:
    """Read one manifest from its stack directory under ``root``."""
    return parse_env_manifest_dict(
        json.loads(manifest_file(path, root=root).read_text(encoding="utf-8"))
    )


def merged_manifest(
    service: Service, *, root: Path = ROOT, preview: bool = False
) -> EnvironmentManifest:
    """Union of a service's manifests (``common.security.manifest_merge``).

    Two apps in one stack may declare the same variable (both truealpha apps read
    DATABASE_URL); they must agree on how it is produced and rendered, and the first
    declaration wins for the rest (requiredness, description).
    """
    from common.security.manifest_merge import merge_manifests

    exclude = (
        service.preview_exclude_envs
        if (preview and service.preview_exclude_envs)
        else service.exclude_envs
    )
    return merge_manifests(
        [(path, load_manifest(path, root=root)) for path in service.manifests],
        source=service.id,
        exclude=exclude,
    )


def lookup(project: str, service: str, *, preview: bool = False) -> Service | None:
    """The registered service for a Deployer (fixed environments) or a preview stack."""
    for candidate in SERVICES:
        if candidate.project != project or candidate.service != service:
            continue
        if candidate.preview == preview:
            return candidate
        if preview and candidate.preview_source_env is not None:
            return dataclasses.replace(
                candidate,
                source_env=candidate.preview_source_env,
                exclude_envs=candidate.preview_exclude_envs,
            )
    return None


def store_keys(service: Service, *, root: Path = ROOT) -> frozenset[str]:
    """Every key this service's Vault path is allowed to hold.

    The manifest's own store-backed fields (what the Vault Agent template renders) plus
    the declared operator-only keys. A value a *consumer* composes from this service —
    ``provided_by: "platform/postgres:root_password"`` — is a store-backed field of the
    provider's own manifest, so it is already in this set on the provider's path.
    """
    manifest = merged_manifest(service, root=root)
    return frozenset(
        {field_store_key(field) for field in manifest.store_backed()}
        | set(service.store_only_keys)
    )
