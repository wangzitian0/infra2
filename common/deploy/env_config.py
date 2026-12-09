#!/usr/bin/env python3
"""Per-environment deploy config — the env REGIME each deploy_v2 ``type`` derives.

deploy_v2's coordinate is ``(service, type, version_ref, iac_ref)``; ``env`` is NOT an
input axis — it is derived from ``type`` (e.g. ``prod`` -> env ``prod``, ``preview/*`` ->
env ``preview``). This module owns that derived env regime and what it implies:

    type     -> deploy_contract.DEPLOY_TYPES (which env a type maps to)
    env      -> THIS module                  (which compose, URL, suffix, data default, gates)
    data_lane -> EnvConfig.data_default       (derived; not a deploy_v2 input axis)

This module owns the env regime: each deploy environment maps to the Dokploy compose
it targets, its public URL pattern, the container/domain suffix, the default data
source, and prod gating. Single source so the deploy primitive, docs, and the contract
test all derive from here instead of re-stating per-env values across workflows.

No deploy is performed here — like the resolver, this is pure, importable config.

Names: the App table (``common.deploy.instance_names``) gives the host, the Dokploy
project, environment and compose name, and the preview names of each App. This module
holds no compose id: ``common.deploy.compose_id_drift.resolve_compose_id`` reads it from
Dokploy by name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from common.core.environ import normalize_env_name

# PREVIEW_KINDS is re-exported: host hygiene, the leak check and alerting read it to
# recognize the names of Preview stacks on the host. It keeps `pr` until #2321 slice 2b.
from common.core.constants import APP_HEALTH_PATH, PREVIEW_KINDS  # noqa: F401
from common.deploy.instance_names import AppRow, instance_names, load_app_rows

# data default per env. Non-prod defaults to `staging` data (operator choice); prod is
# always real prod data. A PR sha never runs on prod data and prod data never leaves
# prod un-anonymized (the G2 / RL-DATA red lines, finance_report#877). deploy_v2 derives
# data_lane from this value and enforces the red lines before any side effect.
_DATA_STAGING = "staging"
_DATA_PROD = "prod"


@dataclass(frozen=True)
class EnvConfig:
    name: str
    env_suffix: str
    data_default: str
    # The public URL of an App service; contains {domain}.
    # ``app_compose_env_config`` sets it. A bare ``env_config(env)`` has none.
    app_url_pattern: str = ""
    gates_prod: bool = False  # prod must deploy here first (staging)
    requires_staging_first: bool = False  # this env (prod) requires a staging deploy
    dynamic: bool = (
        False  # per alias; the compose and the suffix are resolved at deploy time
    )
    # R17 (#750): the short-swap promote — deterministic (tag/iac_ref-hashed) vault-agent
    # cache-bust and migrations applied before the swap. The truealpha app sidecar has no
    # fast healthcheck start interval since #1822 Slice 3: the SDK sidecar sets none.
    # Opted in per service and env (``_FAST_SWAP``); the owner put it on
    # staging only (2026-09-17: "先在 staging 做吧，prod 回头再说").
    fast_swap: bool = False

    def app_url(self, *, domain: str) -> str:
        """Concrete public URL: fill {domain}."""
        if not self.app_url_pattern:
            raise ValueError(
                f"env {self.name!r} has no App URL: use app_compose_env_config(service, env)"
            )
        return self.app_url_pattern.format(domain=domain)


_ENVIRONMENTS: dict[str, EnvConfig] = {
    "staging": EnvConfig(
        name="staging",
        env_suffix="-staging",
        data_default=_DATA_STAGING,
        gates_prod=True,
    ),
    "prod": EnvConfig(
        name="prod",
        env_suffix="",
        data_default=_DATA_PROD,
        requires_staging_first=True,
    ),
    "preview": EnvConfig(
        name="preview",
        env_suffix="",  # actually -<alias> (preview_alias), set at deploy time
        data_default=_DATA_STAGING,
        dynamic=True,
    ),
}

ENVIRONMENTS = tuple(_ENVIRONMENTS)


def env_config(env: str) -> EnvConfig:
    """Return the EnvConfig for a deploy env. Raises ValueError for an unknown env."""
    normalized = "prod" if env in ("prod", "production") else env
    try:
        return _ENVIRONMENTS[normalized]
    except KeyError:
        raise ValueError(
            f"unknown deploy env {env!r}: expected one of {sorted(_ENVIRONMENTS)}"
        ) from None


# The short-swap promote of ``EnvConfig.fast_swap``: (service, env) pairs that opted in.
_FAST_SWAP: frozenset[tuple[str, str]] = frozenset({("truealpha/app", "staging")})


def _app_service_row(service: str) -> AppRow:
    """The App row of the service ``<id>/app``. Raises ValueError for each other service."""
    for row in load_app_rows():
        if service == f"{row.id}/app":
            return row
    raise ValueError(
        f"no compose target for service {service!r}: "
        "it is not the service 'app' of a row of the App table"
    )


def _app_url_pattern(row: AppRow, env: EnvConfig) -> str:
    """The URL pattern of an App in ``env``, from the host of ``instance_names()``.

    On preview it is the host of the slot ``branch-main``. ``{domain}`` stands for the
    domain of the App: the platform domain, or the domain of the row. The caller gives it
    (``common.core.environ.domain_for_service``).
    """
    alias = preview_alias("branch").alias if env.dynamic else None
    host = instance_names(row, env.name, alias, platform_domain="{domain}").host
    if row.domain and host == row.domain:
        host = "{domain}"
    elif row.domain and host.endswith(f".{row.domain}"):
        host = host.removesuffix(row.domain) + "{domain}"
    return f"https://{host}"


def app_compose_env_config(service: str, env: str) -> EnvConfig:
    """The EnvConfig of the App service ``<id>/app`` in ``env`` (#500).

    The env regime is ``env_config(env)``. The URL pattern comes from the App row.
    Raises ValueError for a service that is not the service ``app`` of an App row.
    """
    base = env_config(env)
    row = _app_service_row(service)
    return replace(
        base,
        app_url_pattern=_app_url_pattern(row, base),
        fast_swap=(service, base.name) in _FAST_SWAP,
    )


@dataclass(frozen=True)
class ComposeTarget:
    """The Dokploy compose of an App service in a fixed environment, by name."""

    service: str  # e.g. "finance_report/app", "truealpha/app"
    env: str  # deploy env key, e.g. "staging", "prod"
    project_name: str  # Dokploy project name
    compose_name: str  # Dokploy compose display name
    dokploy_env_name: str  # Dokploy environment name (normalize_env_name'd)


def app_compose_target(service: str, env: str) -> ComposeTarget:
    """The compose of the App service ``<id>/app`` in the fixed environment ``env``."""
    base = env_config(env)
    if base.dynamic:
        raise ValueError(f"{env!r} is a per-alias dynamic env with no fixed compose")
    names = instance_names(_app_service_row(service), base.name, platform_domain="")
    return ComposeTarget(
        service=service,
        env=base.name,
        project_name=names.dokploy_project,
        compose_name=names.dokploy_compose("app"),
        dokploy_env_name=normalize_env_name(names.dokploy_environment),
    )


def app_compose_targets() -> tuple[ComposeTarget, ...]:
    """The compose of each App service in staging and in prod, in the order of the table."""
    from common.core.registry import service_attrs

    attrs = service_attrs()
    targets: list[ComposeTarget] = []
    for row in load_app_rows():
        service = f"{row.id}/app"
        meta = attrs.get(service)
        envs = (
            ("staging",)
            if (meta and meta.not_yet_in_production)
            else ("staging", "prod")
        )
        for env in envs:
            targets.append(app_compose_target(service, env))
    return tuple(targets)


# ---------------------------------------------------------------------------
# Preview alias model (multi-alias, manually-deployed PREVIEW environment)
# ---------------------------------------------------------------------------
#
# The `preview` env above is a single *taxonomy* row: it says "preview is a
# dynamic, per-alias env on staging-default data". This section owns the next
# level down — the deterministic mapping from a concrete preview *alias*
# (kind, value) to the names/suffixes/URLs a single Dokploy compose stack uses.
#
# One alias kind, `branch`, with its OWN compose stack + OWN ephemeral DB. Every
# alias is uniformly <kind>-<value> (no bare special case), so downstream parses them the
# same way:
#   branch-<name>   -> <base>-branch-<name>.<domain> (App main: its tip or a main commit)
# where <base> is the deploying service's ``base_subdomain`` (``report`` for
# finance_report/app, ``truealpha`` for truealpha/app — common.deploy.contract.ServiceSpec).
#
# This is PURE config: no Dokploy calls, no resolution. common/deploy/preview.py
# turns the slug/suffix/url here into actual create_compose/deploy calls, and
# common.deploy.git_refs turns `code` into the sha that the stack runs.
# The `deployment_environment` label mirrors the telemetry identity contract in
# docs/ssot/core.environments.md §4.5 (value branch-<name>).

# A Dokploy compose appName / container suffix must be DNS/label-safe. We validate so a
# bad alias fails fast (a bad suffix would silently produce an unroutable Host() rule or
# a name collision).
_BRANCH_VALUE_RE = re.compile(r"\A[A-Za-z0-9._/-]+\Z")  # a git branch name (e.g. main)


# The Dokploy ENVIRONMENT name every service's preview stacks live under (kept distinct
# from staging/prod composes; the lifecycle find-or-creates this environment). Shared
# across services — each service's preview composes live in ITS OWN Dokploy PROJECT
# (see PreviewServiceConfig.project below), so a shared environment name never collides.
PREVIEW_ENVIRONMENT = "preview"


@dataclass(frozen=True)
class PreviewReadinessProbe:
    """One public preview surface and the JSON fields that carry its version.

    An empty ``version_fields`` tuple means HTTP 200 is the service's current public
    contract. Services that expose deploy identity list their accepted field names and
    whether the surface proves the runtime image ref or resolved source SHA, so stale
    routes cannot satisfy readiness with a response from the replaced stack.
    """

    path: str
    version_fields: tuple[str, ...] = ()
    version_source: str = "runtime"


@dataclass(frozen=True)
class PreviewServiceConfig:
    """Per-service knobs the preview slot lifecycle needs.

    Generalizes what was, pre-#522, a set of module-level constants hardwired to
    finance_report/app — the ONLY previously-supported service. Each registered service
    gets its own Dokploy project (composes never collide across services), compose
    slug prefix, preview compose template path, and ephemeral-DB name. ``base_subdomain``
    must match the service's ``common.deploy.contract.ServiceSpec.base_subdomain`` (the
    preview URL is ``https://<base_subdomain>-<alias>.<domain>``); duplicated here rather
    than imported to avoid a preview<->contract import cycle (deploy_contract already
    imports this module for the fixed-env regime).
    """

    project: str  # Dokploy project name (e.g. "finance_report", "truealpha")
    slug_prefix: (
        str  # compose display-name / appName prefix, e.g. "finance-report-preview"
    )
    compose_path: (
        str  # the preview compose template infra2 path, github-sourced by Dokploy
    )
    db_name: str  # default PREVIEW_DB_NAME (the ephemeral postgres database name)
    base_subdomain: (
        str  # e.g. "report" / "truealpha" — must match ServiceSpec.base_subdomain
    )
    readiness_probes: tuple[PreviewReadinessProbe, ...] = (
        PreviewReadinessProbe(APP_HEALTH_PATH),
    )
    secret_env: str = "staging"  # which env's Vault app-secrets path a preview borrows (no per-alias path)
    # Names of secrets the render generates for each slot. A non-empty tuple marks an
    # infra2 platform unit: its Preview reads no Vault, and the values die with the slot.
    throwaway_secrets: tuple[str, ...] = ()


# The readiness probes of an App Preview that differ from the default probe.
_PREVIEW_READINESS_PROBES: dict[str, tuple[PreviewReadinessProbe, ...]] = {
    "finance_report/app": (
        PreviewReadinessProbe(APP_HEALTH_PATH, ("git_sha", "version")),
        PreviewReadinessProbe(
            "/frontend-version.json",
            ("git_sha", "version"),
            version_source="source",
        ),
    ),
}


def _app_preview_configs() -> dict[str, PreviewServiceConfig]:
    """The Preview config of ``<id>/app`` for each App row.

    Each App has its own Dokploy project and its own ephemeral database, compiled from
    ``<id>/<id>/10.app/compose.yaml`` with mode ``preview`` (#522).
    """
    configs: dict[str, PreviewServiceConfig] = {}
    from common.core.registry import service_attrs

    attrs = service_attrs()
    for row in load_app_rows():
        key = f"{row.id}/app"
        meta = attrs.get(key)
        health_path = (
            meta.health_path if meta is not None else None
        ) or APP_HEALTH_PATH
        config = PreviewServiceConfig(
            project=row.id,
            slug_prefix=row.preview_slug,
            compose_path=f"{row.stack_directory('app')}/compose.yaml",
            db_name=row.id,
            base_subdomain=row.label,
            readiness_probes=(PreviewReadinessProbe(health_path),),
        )
        if key in _PREVIEW_READINESS_PROBES:
            config = replace(config, readiness_probes=_PREVIEW_READINESS_PROBES[key])
        configs[key] = config
    return configs


_PREVIEW_SERVICE_CONFIGS: dict[str, PreviewServiceConfig] = {
    **_app_preview_configs(),
    # T3a (#1647): the Canary Todo carries its own Redis, Postgres and S3 in the slot.
    # The Preview reads no Vault: the render generates each secret below for the slot.
    "platform/todo": PreviewServiceConfig(
        project="platform",
        slug_prefix="platform-todo-preview",
        compose_path="platform/30.todo/preview.compose.yaml",
        db_name="",
        base_subdomain="todo",
        throwaway_secrets=(
            "REDIS_PASSWORD",
            "POSTGRES_ADMIN_PASSWORD",
            "TODO_POSTGRES_PASSWORD",
            "S3_ACCESS_KEY",
            "S3_SECRET_KEY",
        ),
    ),
}


def preview_service_config(service: str) -> PreviewServiceConfig:
    """Return the :class:`PreviewServiceConfig` for a preview-capable service.

    Raises ``ValueError`` for a service with no registered preview config — the same
    fail-closed shape as ``app_compose_env_config`` for the fixed-env overlay. Callers
    use it as the one capability check: a service is Preview-capable if and only if it has
    an entry here.
    """
    config = _PREVIEW_SERVICE_CONFIGS.get(service)
    if config is None:
        raise ValueError(
            f"no preview config registered for service {service!r}: expected one of "
            f"{sorted(_PREVIEW_SERVICE_CONFIGS)}"
        )
    return config


@dataclass(frozen=True)
class PreviewAlias:
    """A single preview stack's deterministic identity.

    kind/value are the human surface (``branch`` / ``main``); everything else is derived
    once, here, so the lifecycle, the compose env, the Traefik Host() rule, and the
    telemetry label all agree by construction instead of being re-formatted per call.
    """

    kind: str
    value: str
    alias: str  # the canonical alias token, e.g. branch-main
    env_suffix: str  # ENV_SUFFIX / ENV_DOMAIN_SUFFIX, e.g. -branch-main
    domain_suffix: str  # same value; named separately to mirror the two compose vars
    compose_name: str  # Dokploy compose display name + appName slug
    deployment_environment: str  # telemetry display value (core.environments §4.5)

    def app_url(self, *, domain: str, base_subdomain: str = "report") -> str:
        """Concrete public URL for this alias: https://<base_subdomain><suffix>.<domain>.

        ``base_subdomain`` defaults to ``"report"`` (finance_report/app, the original
        preview-capable service) so every pre-#522 call site is unchanged; a caller
        deploying a different service passes its ``ServiceSpec.base_subdomain`` /
        ``PreviewServiceConfig.base_subdomain`` explicitly.
        """
        return f"https://{base_subdomain}{self.env_suffix}.{domain}"


def _normalize_alias(kind: str, value: int | str | None) -> tuple[str, str]:
    """Validate (kind, value) and return the (kind, canonical-value) pair.

    `branch` takes a branch name (default `main`). Raises ValueError on bad input — an
    invalid alias must fail loudly, never silently produce an unroutable stack.
    """
    if kind == "branch":
        text = (str(value).strip() if value is not None else "") or "main"
        if not _BRANCH_VALUE_RE.match(text):
            raise ValueError(f"preview branch alias needs a branch name, got {value!r}")
        return "branch", text
    raise ValueError(f"unknown preview kind {kind!r}: expected 'branch'")


_DEFAULT_PREVIEW_SLUG_PREFIX = _PREVIEW_SERVICE_CONFIGS[
    "finance_report/app"
].slug_prefix


def preview_alias(
    kind: str,
    value: int | str | None = None,
    *,
    slug_prefix: str = _DEFAULT_PREVIEW_SLUG_PREFIX,
) -> PreviewAlias:
    """Map a preview (kind, value) to its full deterministic identity.

    Pure and total over the validated surface; the single source the lifecycle and
    the tests both derive from. Every alias is uniformly ``<kind>-<slug>``. Example:

        preview_alias("branch", "main") -> alias branch-main,     suffix -branch-main

    ``slug_prefix`` defaults to finance_report/app's (the original preview-capable
    service) so every pre-#522 call site is unchanged; a caller deploying a different
    service passes its ``PreviewServiceConfig.slug_prefix`` explicitly.
    """
    norm_kind, norm_value = _normalize_alias(kind, value)
    # The URL/compose slug must be a single DNS label: a branch's dots and slashes
    # become dashes (branch-main). norm_value keeps the canonical value
    # (main) for the image ref + telemetry.
    slug = norm_value.lower().replace(".", "-").replace("/", "-")
    alias = f"{norm_kind}-{slug}"
    suffix = f"-{alias}"
    return PreviewAlias(
        kind=norm_kind,
        value=norm_value,
        alias=alias,
        env_suffix=suffix,
        domain_suffix=suffix,
        compose_name=f"{slug_prefix}-{alias}",
        deployment_environment=alias,
    )


# ---------------------------------------------------------------------------
# OTLP-collector CORS allowed-origins — derived from the FE origins (#368)
# ---------------------------------------------------------------------------
#
# The browser frontend POSTs OTLP traces to the public ingest domain
# (otel.<domain>), so the collector must echo CORS for exactly the FE origins.
# That allow-list used to be a hand-maintained literal in
# platform/11.signoz/otel-collector-config.yaml — which can silently drift from
# the FE domains it is supposed to mirror. It is now DERIVED here from the same
# env URL patterns + preview alias convention the deploy paths already use, and
# the collector config is rendered from this single source at deploy time.
#
# Local browser dev origin (the Next.js dev server). Not an infra-deployed env,
# so it is named here rather than synthesized from an EnvConfig.
_LOCAL_DEV_ORIGIN = "http://localhost:3000"

# Branch aliases with a public, CORS-eligible preview URL (currently just main).
_PREVIEW_CORS_BRANCHES = ("main",)


def _append_origin(origins: list[str], origin: str) -> None:
    if origin not in origins:
        origins.append(origin)


def cors_allowed_origins(domain: str) -> list[str]:
    """The OTLP collector's CORS allow-list, derived from every App in ``apps.yaml``.

    Non-canary Apps get fixed (production, staging) and Preview (branch-main)
    origins; Canary lines get their fixed (staging, production) origins; local dev
    origin is appended last.
    """
    from common.deploy.canary_lines import canary_lines

    origins: list[str] = []
    for row in load_app_rows():
        if row.release_line:
            for env_name in ("staging", "production"):
                host = instance_names(row, env_name, platform_domain=domain).host
                _append_origin(origins, f"https://{host}")
            continue
        for env_name in ("production", "staging"):
            host = instance_names(row, env_name, platform_domain=domain).host
            _append_origin(origins, f"https://{host}")
        for branch in _PREVIEW_CORS_BRANCHES:
            host = instance_names(
                row, "preview", f"branch-{branch}", platform_domain=domain
            ).host
            _append_origin(origins, f"https://{host}")
    for line in canary_lines():
        for env_name in ("staging", "production"):
            for host in (line.host(env_name), line.sso_host(env_name)):
                if not host:
                    continue
                if domain != "zitian.party" and host.endswith(".zitian.party"):
                    host = host.removesuffix(".zitian.party") + f".{domain}"
                _append_origin(origins, f"https://{host}")
    _append_origin(origins, _LOCAL_DEV_ORIGIN)
    return origins


def otel_ingest_endpoint(*, domain: str) -> str:
    """The public browser-OTLP traces endpoint for FE compose env (#368).

    Delegates to common.core.environ.otel_ingest_endpoint (the single construction
    point SigNoz's deploy.py also uses), so the FE endpoint and the ingest
    domain SigNoz registers can never disagree. The ingest domain is shared
    across envs (no env suffix) — only the base domain varies.
    """
    from common.core.environ import otel_ingest_endpoint as _build

    return _build({"INTERNAL_DOMAIN": domain})


def otel_env(*, domain: str) -> dict[str, str]:
    """The OTLP compose-env contribution injected by every FE deploy path (#368).

    Single source for ``NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`` so the two compose
    files consume the value instead of each re-constructing the URL inline.
    """
    return {
        "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT": otel_ingest_endpoint(domain=domain)
    }
