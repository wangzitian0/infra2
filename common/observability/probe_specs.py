"""INFRA_PROBE_SPECS: registry-derived rendering + live-runner verification.

Rendering (#541): the probe lines are DERIVED from the ProbeFacet declarations
on each service's Deployer class via ``common.core.registry.service_attrs()``
— :func:`render_probe_spec_text` is the single aggregation point the alerting
deployer feeds into Dokploy's compose env (``compose_env_base``, NOT
``pre_compose`` — the iac-runner's sync path skips pre_compose entirely).

Verification: the deploy hash gate proves "the intended config changed and was
recorded", not "the running container actually carries it". The pure helpers
below let a deployer compare the source `INFRA_PROBE_SPECS` against what a live
container reports, so a deploy that silently failed to recreate the container
can be caught instead of being reported as a success while the catalog claims
the probes are "Live".
"""

from __future__ import annotations

# The literal placeholder ProbeFacet targets keep for per-environment hosts.
# The alerting deployer resolves it at render time (compose no longer sees it).
ENV_SUFFIX_PLACEHOLDER = "${ENV_SUFFIX}"


def render_probe_spec_text(attrs=None, *, env: str | None = None) -> str:
    """Aggregate every registry service's ProbeFacets into the canonical
    ``INFRA_PROBE_SPECS`` text (one 8-field line per probe, ``${ENV_SUFFIX}``
    placeholders intact, no comments).

    Deterministic: services in sorted service_id order, probes in declaration
    order within each service. Duplicate probe names across services fail
    closed — two facets silently overwriting one runner probe is exactly the
    drift class #541 exists to kill.
    """
    if attrs is None:
        from common.core.registry import service_attrs

        attrs = service_attrs()
    lines: list[str] = []
    seen: dict[str, str] = {}
    for service_id in sorted(attrs):
        meta = attrs[service_id]
        if env == "production" and meta.not_yet_in_production:
            continue
        for probe in meta.probes:
            if probe.name in seen:
                raise ValueError(
                    f"duplicate ProbeFacet name {probe.name!r} declared by both "
                    f"{seen[probe.name]} and {service_id}"
                )
            seen[probe.name] = service_id
            lines.append(probe.spec_line(default_service_id=service_id))
    if not lines:
        # Fail-closed (#541): an empty render means the registry walk itself
        # broke (bad glob, import failure swallowed upstream, ...) — this repo
        # always declares probes, so "no probes" is never a deployable state.
        # Raising here stops compose_env_base cold instead of shipping an empty
        # env value that would leave the whole fleet silently unmonitored.
        raise ValueError(
            "render_probe_spec_text produced ZERO probes — the ProbeFacet "
            "registry walk found nothing, which is never a valid state; "
            "refusing to render an empty INFRA_PROBE_SPECS"
        )
    return "\n".join(lines)


def resolve_env_suffix(specs_text: str, env_suffix: str) -> str:
    """Substitute the ``${ENV_SUFFIX}`` placeholders with the deploy env's
    actual suffix ('' on production). This used to be docker compose's
    interpolation job when the specs lived inside compose.yaml; the renderer
    resolves it explicitly so the env-var transport needs no second
    interpolation pass."""
    return specs_text.replace(ENV_SUFFIX_PLACEHOLDER, env_suffix)


# Line separator for the single-line env transport. Chosen to be inert through
# EVERY layer the value crosses (Dokploy env storage -> .env writer -> compose
# dotenv parse -> container env): plain ASCII, no backslashes, no quotes, no $.
# The original double-quote + \n-escape encoding was proven wrong LIVE
# (v1.1.33 staging deploy, 2026-07-19): Dokploy's .env writer expands \n
# escapes into REAL newlines, splitting the value across lines and crashing
# compose's dotenv parse ('unexpected character "|" in variable name').
SPECS_LINE_SEPARATOR = ";;"


def encode_specs_env_value(specs_text: str) -> str:
    """Encode multi-line spec text as ONE dotenv-safe env value.

    Joins lines with :data:`SPECS_LINE_SEPARATOR` — no quoting, no escape
    sequences, nothing any env layer re-interprets. Internal spaces are fine
    (dotenv preserves them in unquoted values; ``command`` probe targets need
    them). Fails closed on content that could break the transport:
    quote/backslash/``$`` (dotenv quoting and interpolation), ``#`` (starts an
    inline comment in an unquoted dotenv value), an embedded separator token,
    and an unresolved ``${ENV_SUFFIX}`` placeholder (call
    :func:`resolve_env_suffix` first; caught by the ``$`` check).
    """
    for forbidden in ('"', "\\", "$", "#", SPECS_LINE_SEPARATOR):
        if forbidden in specs_text:
            raise ValueError(
                f"probe spec text contains {forbidden!r}, which the env-value "
                "transport cannot carry safely"
            )
    return specs_text.replace("\n", SPECS_LINE_SEPARATOR)


def normalize_specs_text(specs_text: str) -> str:
    """Undo the env-value transport encoding, tolerantly.

    Accepts plain multi-line text, the current ``;;``-separated single-line
    transport form, AND the retired quoted/``\\n``-escaped form (still decoded
    so a container carrying the old encoding is read correctly during the
    transition), so the runner and the runtime verification behave identically
    no matter which form they observe."""
    text = specs_text.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    return text.replace(SPECS_LINE_SEPARATOR, "\n").replace("\\n", "\n")


def parse_probe_names(specs_text: str) -> set[str]:
    """Extract probe names (the first `|`-delimited field) from an
    INFRA_PROBE_SPECS block. Blank, comment, and malformed lines are ignored."""
    names: set[str] = set()
    for raw in normalize_specs_text(specs_text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        name = line.split("|", 1)[0].strip()
        if name:
            names.add(name)
    return names


def missing_probe_names(source_specs: str, running_specs: str) -> list[str]:
    """Probe names declared in the source specs but absent from what is actually
    running. Empty list means the running specs are a superset of the source."""
    return sorted(parse_probe_names(source_specs) - parse_probe_names(running_specs))


def normalized_probe_fields(specs_text: str) -> list[list[str]]:
    """Order-normalized field-level view of a specs block for equivalence
    proofs: comments/blanks stripped, each line split on ``|`` with fields
    stripped, rows sorted. Two blocks with equal output declare the same probes
    field-for-field regardless of ordering or commentary."""
    rows: list[list[str]] = []
    for raw in normalize_specs_text(specs_text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        rows.append([field.strip() for field in line.split("|")])
    return sorted(rows)


def public_route_host(meta, facet, *, domain: str, domain_suffix: str) -> str:
    """Host that serves one PublicRouteFacet in one environment (#543, #1467).

    ``domain_suffix`` is "" in production and "-<env>" elsewhere. The in-band
    public-route probes and the Homer portal links both call this function, so
    they cannot disagree on a host.
    """
    sub = facet.subdomain or (meta.subdomain or "")
    if not sub:
        raise ValueError(
            f"{meta.service_id}: PublicRouteFacet needs a subdomain (the "
            "Deployer declares none and the facet does not override it)"
        )
    if meta.domain and not domain_suffix:
        # A product domain (truealpha.club) is the bare host in production;
        # non-production keeps the prefix: truealpha-staging.truealpha.club
        # (truealpha#474 — the formula the deploy ships as APP_HOST).
        return meta.domain
    host_suffix = "" if (meta.env_shared or facet.env_shared) else domain_suffix
    return f"{sub}{host_suffix}.{meta.domain or domain}"


def render_public_route_spec_text(env: str, domain: str, attrs=None) -> str:
    """Aggregate every service's PublicRouteFacets into the runner's
    ``PUBLIC_ROUTE_PROBE_SPECS`` text for one deploy environment (#543,
    reversing #209's internal-public-probes-off decision).

    Environment rules derive from registry facts, never repeated per-facet:
    ``env_shared`` services render for production only (their staging host does
    not exist — a permanent false positive otherwise), and every non-production
    render is downgraded to ``warning`` severity (a broken staging route is not
    a page-worthy production incident). The probe name is
    ``{facet.name or service-part + '-public-route'}`` and MUST match a
    registered ``*-public-route`` signal in watchdog-signals.yaml — enforced by
    test, so an unregistered public probe cannot ship.

    The route of an App row at ``APP_HEALTH_PATH`` renders as a ``health`` probe:
    HTTP 200 says only that the process answers, and the verdict is the body
    ``status``. Each other route renders as an ``http`` probe.
    """
    if attrs is None:
        from common.core.registry import service_attrs

        attrs = service_attrs()
    from common.core.constants import APP_HEALTH_PATH
    from common.deploy.instance_names import app_layers

    is_production = env == "production"
    domain_suffix = "" if is_production else f"-{env}"
    app_layer_names = set(app_layers())
    lines: list[str] = []
    seen: dict[str, str] = {}
    for owner_id in sorted(attrs):
        meta = attrs[owner_id]
        if is_production and meta.not_yet_in_production:
            continue
        for facet in meta.public_routes:
            service_id = facet.service_id or owner_id
            env_shared = meta.env_shared
            if env_shared and not is_production:
                continue
            host = public_route_host(
                meta, facet, domain=domain, domain_suffix=domain_suffix
            )
            name = facet.name or f"{service_id.split('/', 1)[-1]}-public-route"
            if name in seen:
                raise ValueError(
                    f"duplicate public-route probe name {name!r} declared by "
                    f"both {seen[name]} and {owner_id}"
                )
            seen[name] = owner_id
            severity = facet.severity if is_production else "warning"
            # domain resolved at render time (the $-free transport rejects
            # placeholders — the Dokploy .env lesson, #541)
            target = f"https://{host}{facet.path}"
            # The health route of an App is judged by its body, not by HTTP 200 alone.
            # A platform service does not follow the App health contract.
            is_app_health = (
                meta.layer in app_layer_names and facet.path == APP_HEALTH_PATH
            )
            lines.append(
                "|".join(
                    [
                        name,
                        "health" if is_app_health else "http",
                        target,
                        facet.expected,
                        severity,
                        str(facet.timeout_seconds),
                        "",
                        service_id,
                    ]
                )
            )
    return "\n".join(lines)
