"""Canonical domain and routing SSOT."""

from __future__ import annotations

import re
from dataclasses import dataclass

from infra2_sdk.config import EnvironmentTier, resolve_tier

CANARY_SLOT = "canary-preview"
_PREVIEW_ALIAS_RE = re.compile(
    r"\A(?:branch-[a-z0-9][a-z0-9_-]*|commit-[0-9a-f]{7,40}|tag-v[0-9]+-[0-9]+-[0-9]+)\Z"
)
_UNDERSCORE_PREVIEW_PREFIX_RE = re.compile(
    r"\A(?P<prefix>branch|commit|tag)_(?P<rest>[a-z0-9][a-z0-9._-]*)\Z"
)


def _canonicalize_preview_alias(cleaned: str) -> str:
    if cleaned == "canary_preview":
        return CANARY_SLOT
    match = _UNDERSCORE_PREVIEW_PREFIX_RE.match(cleaned)
    if match is not None:
        rest = (
            match["rest"].replace("_", "-")
            if match["prefix"] == "tag"
            else match["rest"]
        )
        return f"{match['prefix']}-{rest}"
    return cleaned


def is_preview_alias(value: str) -> bool:
    """Return True when ``value`` is a canonical or underscore preview slot alias."""
    cleaned = str(value).strip().lower()
    if not cleaned:
        return False
    alias = _canonicalize_preview_alias(cleaned)
    return alias == CANARY_SLOT or bool(_PREVIEW_ALIAS_RE.match(alias))


def to_environment_tier(value: str | EnvironmentTier) -> EnvironmentTier:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned.startswith("preview/"):
            return EnvironmentTier.PREVIEW
        if cleaned in (
            "stg",
            "canary",
            "canary-preview",
            "canary_preview",
            "preview-env",
            "preview_env",
        ):
            from common.core.environ import normalize_env_name

            norm = normalize_env_name(cleaned)
            return (
                EnvironmentTier.PREVIEW
                if norm == "canary_preview"
                else resolve_tier(norm, github_actions=False)
            )
    return resolve_tier(value, github_actions=False)


#: The CPU weight (``cpu_shares``) of each tier on the shared host (``ops.standards.md`` §5.2).
#: A compose reads it as ``${TIER_CPU_SHARES}``; every deploy path sets it from this table.
CPU_SHARES_BY_TIER: dict[EnvironmentTier, int] = {
    EnvironmentTier.PRODUCTION: 1024,
    EnvironmentTier.STAGING: 512,
    EnvironmentTier.PREVIEW: 256,
}


def tier_cpu_shares(env: str | EnvironmentTier) -> int | None:
    """The CPU weight of ``env``, or ``None`` for a tier that does not run on the host."""
    try:
        return CPU_SHARES_BY_TIER.get(to_environment_tier(env))
    except ValueError:
        return None


OOM_SCORE_ADJ_BY_TIER: dict[EnvironmentTier, int] = {
    EnvironmentTier.PRODUCTION: 0,
    EnvironmentTier.STAGING: 500,
    EnvironmentTier.PREVIEW: 800,
}

#: Staging CPU core caps per compose path; ``0`` leaves all other stacks/tiers uncapped.
STAGING_CPU_LIMIT_BY_COMPOSE_PATH: dict[str, str] = {
    "platform/03.s3/compose.yaml": "1.0",
    "truealpha/truealpha/01.postgres/compose.yaml": "2.0",
    "finance_report/finance_report/01.postgres/compose.yaml": "2.0",
    "truealpha/truealpha/20.data_engine/compose.yaml": "1.5",
    "platform/23.prefect/compose.yaml": "1.5",
}


def tier_oom_score_adj(env: str | EnvironmentTier) -> int | None:
    """The kernel ``oom_score_adj`` of ``env``, or ``None`` for unknown tiers."""
    try:
        return OOM_SCORE_ADJ_BY_TIER.get(to_environment_tier(env))
    except ValueError:
        return None


def tier_cpu_limit(env: str | EnvironmentTier, compose_path: str | None) -> str | None:
    """The Compose ``cpus`` limit for ``(env, compose_path)``; ``"0"`` leaves CPU uncapped."""
    try:
        tier = to_environment_tier(env)
    except ValueError:
        return None
    if tier is EnvironmentTier.STAGING and compose_path:
        normalized = str(compose_path).strip().lstrip("./").replace("\\", "/")
        return STAGING_CPU_LIMIT_BY_COMPOSE_PATH.get(normalized, "0")
    return "0"


_DEFAULT_BASE_DOMAIN = "zitian.party"
_SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]*\Z")


def resolve_app_hostname(
    slug: str,
    tier: EnvironmentTier | str,
    *,
    base_domain: str = _DEFAULT_BASE_DOMAIN,
    slot_id: str | int | None = None,
    custom_prod_domain: str | None = None,
    is_canary: bool = False,
) -> str:
    slug = str(slug).strip().lower()
    if not _SLUG_RE.match(slug):
        raise ValueError(f"invalid slug {slug!r}")

    raw_tier = (
        str(tier).strip().lower()
        if not isinstance(tier, EnvironmentTier)
        else tier.value
    )
    if is_canary or raw_tier == "canary":
        return f"{slug}-{CANARY_SLOT}.{base_domain}"
    if slot_id is not None and str(slot_id).strip().lower() == CANARY_SLOT:
        return f"{slug}-{CANARY_SLOT}.{base_domain}"
    if is_preview_alias(raw_tier):
        return f"{slug}-{_canonicalize_preview_alias(raw_tier)}.{base_domain}"

    canonical_tier = to_environment_tier(tier)
    if canonical_tier is EnvironmentTier.PRODUCTION:
        return (
            custom_prod_domain.strip().lower()
            if custom_prod_domain
            else f"{slug}.{base_domain}"
        )
    if canonical_tier is EnvironmentTier.STAGING:
        return f"{slug}-staging.{base_domain}"
    if canonical_tier is EnvironmentTier.PREVIEW:
        if slot_id is not None:
            clean_slot = str(slot_id).strip().lower()
            if is_preview_alias(clean_slot):
                return f"{slug}-{_canonicalize_preview_alias(clean_slot)}.{base_domain}"
            return f"{slug}-preview-{clean_slot}.{base_domain}"
        return f"{slug}-preview.{base_domain}"
    return f"{slug}-{canonical_tier.value.replace('_', '-')}.{base_domain}"


def resolve_service_url(
    slug: str,
    tier: EnvironmentTier | str,
    *,
    base_domain: str = _DEFAULT_BASE_DOMAIN,
    path: str = "/",
    slot_id: str | int | None = None,
    is_canary: bool = False,
    scheme: str = "https",
) -> str:
    host = resolve_app_hostname(
        slug, tier, base_domain=base_domain, slot_id=slot_id, is_canary=is_canary
    )
    return f"{scheme}://{host}{path if path.startswith('/') else f'/{path}'}"


@dataclass(frozen=True)
class PreviewStackCoordinates:
    slug: str
    tier: EnvironmentTier
    deployment_environment: str
    env_suffix: str
    env_domain_suffix: str
    app_host: str
    preview_url: str
    cpu_shares: int
    network_suffix: str
    ephemeral_database_url: str


def derive_preview_coordinates(
    slug: str,
    tier: EnvironmentTier | str,
    *,
    base_domain: str = _DEFAULT_BASE_DOMAIN,
    slot_id: str | int | None = None,
    custom_prod_domain: str | None = None,
    is_canary: bool = False,
    scheme: str = "https",
) -> PreviewStackCoordinates:
    app_host = resolve_app_hostname(
        slug,
        tier,
        base_domain=base_domain,
        slot_id=slot_id,
        custom_prod_domain=custom_prod_domain,
        is_canary=is_canary,
    )
    raw_tier = (
        str(tier).strip().lower()
        if not isinstance(tier, EnvironmentTier)
        else tier.value
    )
    slot_str = str(slot_id).strip().lower() if slot_id is not None else None

    if is_canary or raw_tier == "canary" or slot_str == CANARY_SLOT:
        canonical_tier, deployment_environment, suffix, cpu_shares = (
            EnvironmentTier.PREVIEW,
            CANARY_SLOT,
            f"-{CANARY_SLOT}",
            CPU_SHARES_BY_TIER[EnvironmentTier.PREVIEW],
        )
    else:
        canonical_tier = to_environment_tier(tier)
        if canonical_tier is EnvironmentTier.PRODUCTION:
            deployment_environment, suffix = "production", ""
        elif canonical_tier is EnvironmentTier.STAGING:
            deployment_environment, suffix = "staging", "-staging"
        else:
            if is_preview_alias(raw_tier):
                slot_label = _canonicalize_preview_alias(raw_tier)
            elif slot_str and is_preview_alias(slot_str):
                slot_label = _canonicalize_preview_alias(slot_str)
            elif slot_str:
                slot_label = f"preview-{slot_str}"
            else:
                slot_label = "preview"
            deployment_environment, suffix = slot_label, f"-{slot_label}"
        # A local or CI tier does not run on the host; it keeps the Preview weight.
        cpu_shares = CPU_SHARES_BY_TIER.get(
            canonical_tier, CPU_SHARES_BY_TIER[EnvironmentTier.PREVIEW]
        )

    db_name = re.sub(r"[^a-z0-9_]", "_", slug.lower()) + "_preview"
    return PreviewStackCoordinates(
        slug=slug,
        tier=canonical_tier,
        deployment_environment=deployment_environment,
        env_suffix=suffix,
        env_domain_suffix=suffix,
        app_host=app_host,
        preview_url=f"{scheme}://{app_host}",
        cpu_shares=cpu_shares,
        network_suffix=suffix,
        ephemeral_database_url=f"postgresql://ephemeral:ephemeral@postgres:5432/{db_name}",
    )


__all__ = [
    "CANARY_SLOT",
    "PreviewStackCoordinates",
    "derive_preview_coordinates",
    "resolve_app_hostname",
    "resolve_service_url",
]
