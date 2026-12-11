"""Single service registry derived from the IaC Deployer classes.

The `deploy.py` Deployer subclass of each service is the SINGLE source of truth
for that service's facts (subdomain, ports, prod-only, etc.). Historically those
facts were re-copied by hand into many parallel lists — INFRA_PROBE_SPECS,
watchdog-signals.yaml, wrangler targets, common.py dicts, sync_runner's
ALL_SERVICES — which drift silently (see Infra-013).

This module reads the Deployer attributes ONCE (via AST, no import side effects)
and exposes `get_*`-style accessors so every downstream config can be DERIVED
from, or audited against, the registry instead of hand-maintained.

`_LAYERS` below is the single source of truth for the layer name -> path mapping.
`common.deploy.deployer.discover_services` imports it directly (no second copy) so
`all_services()` is an exact superset-free match of the deploy fan-out list.
"""

from __future__ import annotations

import ast
import functools
from dataclasses import dataclass
from pathlib import Path

from common.core.constants import PRODUCTION, REPO_ROOT
from common.deploy.instance_names import app_layers
from common.core.stack_preset_facts import preset_defaults
from common.core.facets import (
    FACET_CLASSES,
    BackupFacet,
    Exemption,
    ProbeFacet,
    PublicRouteFacet,
    RestartAfterFacet,
    SecretsFacet,
    SignalFacet,
    StorageFacet,
)


# (layer name, layer path) — the single source of truth; common.deploy.deployer
# and tools/loader.py both derive from this instead of hand-copying it. Each App row of
# the App table gives one layer (common.deploy.instance_names.app_layers).
_LAYERS: dict[str, Path] = {"platform": REPO_ROOT / "platform", **app_layers(REPO_ROOT)}

_EXTERNAL_COMPONENT_IDS = {
    "1password-connect": "bootstrap/1password",
    "cloudflare-watchdog": "infra/cloudflare-watchdog",
    "docker": "infra/docker",
    "dokploy": "bootstrap/dokploy",
    "finance-report-api": "finance_report/app",
    "finance-report-web": "finance_report/app",
    # app-layer backing services: `postgres`/`redis` alone is ambiguous across projects
    "finance-report-postgres": "finance_report/postgres",
    "finance-report-redis": "finance_report/redis",
    "truealpha-postgres": "truealpha/postgres",
    # the path every deploy depends on (#658 recommendation 5): the runner fetches,
    # deploy_v2 compares on main, and Dokploy clones — all from github.com.
    "github": "infra/github",
    "host": "infra/host",
    # the IaC control plane itself (facet reconcile, #542) — a pseudo-id like
    # infra/host: monitored, but not a deployable service
    "iac": "infra/iac",
    "iac-runner": "bootstrap/iac-runner",
    "minio": "platform/s3",
    "vault": "bootstrap/vault",
}

_BOOTSTRAP_COMPOSE_IDS = {
    "1password-connect": "bootstrap/1password",
    "iac_runner": "bootstrap/iac-runner",
    "iac_runner_staging": "bootstrap/iac-runner",
    "vault": "bootstrap/vault",
}


@dataclass(frozen=True)
class ServiceMeta:
    """Facts a service's deploy.py Deployer declares. None = attribute unset."""

    service_id: str  # e.g. "platform/signoz"
    layer: str  # "platform" | "finance_report"
    service: str  # the `service` attribute, e.g. "signoz"
    env_shared: bool  # True -> not deployed to non-production envs
    subdomain: str | None  # public subdomain, e.g. "sso"; None = no public route
    service_port: int | None  # container port for routing
    service_name: str | None  # compose service name (multi-service composes)
    telemetry_service_name: str | None  # OTEL service.name override
    telemetry_component: str | None  # OTEL infra.component override
    project: str  # Dokploy project, defaults to "platform"
    # Deploy artifact facts (#542): the compose file this Deployer ships and the
    # persistent data root it owns (None = stateless). Literal string attrs on
    # the Deployer, read for facet derivations (vault inventory, backup
    # inventory) so those expectations track the SAME deploy-side declaration.
    compose_path: str | None = None
    data_path: str | None = None
    # Rollout state (#542): True = this service has no production deployment yet
    # (deliberately staging-scoped, e.g. truealpha's #500 rollout). Consumed by
    # tools/reconcile_iac_inputs.py's prod selection and the vault self-refresh
    # audit's production exclusion — remove the Deployer attr when the service
    # is actually promoted, and both derivations follow.
    not_yet_in_production: bool = False
    # Facet declarations (#541): typed per-service operational facts, read from
    # the same Deployer class via AST. See common/core/facets.py.
    probes: tuple[ProbeFacet, ...] = ()
    public_routes: tuple[PublicRouteFacet, ...] = ()
    signals: tuple[SignalFacet, ...] = ()
    backups: tuple[BackupFacet, ...] = ()
    secrets: tuple[SecretsFacet, ...] = ()
    exemptions: tuple[Exemption, ...] = ()
    # Dedicated product domain override (e.g. truealpha/app -> truealpha.club);
    # None = use whatever shared INTERNAL_DOMAIN the deploy request/caller passes
    # in (every service until truealpha/app). Kept last, with a default, so
    # existing ServiceMeta(**kwargs) call sites that predate this field
    # (tests, fixtures) keep constructing without knowing about it.
    domain: str | None = None
    # Dependency restarts (#726): the containers this service needs restarted after
    # another registered service is redeployed. Validated at load
    # (_validate_restart_after); consumed by restart_after_containers.
    restart_after: tuple[RestartAfterFacet, ...] = ()
    # Storage bucket facts (#822 / Phase 3 SSOT)
    storage: tuple[StorageFacet, ...] = ()
    # Upstream release manifest paths in the App repository (#1504)
    upstream_manifests: tuple[str, ...] = ()
    # Public health route path (#2306); defaults to common.core.constants.APP_HEALTH_PATH.
    health_path: str | None = None

    def exempted(self, check_id: str) -> bool:
        """True if this service explicitly opted out of facet ``check_id``."""
        return any(e.check_id == check_id for e in self.exemptions)


def service_attrs() -> dict[str, ServiceMeta]:
    """Map service_id -> ServiceMeta for every service with a deploy.py."""
    result: dict[str, ServiceMeta] = {}
    for layer, layer_path in _LAYERS.items():
        if not layer_path.exists():
            continue
        for service_dir in sorted(layer_path.iterdir()):
            if not service_dir.is_dir():
                continue
            parts = service_dir.name.split(".", 1)
            if len(parts) != 2:
                continue
            deploy_file = service_dir / "deploy.py"
            if not deploy_file.exists():
                continue
            service_name_dir = parts[1]
            result[f"{layer}/{service_name_dir}"] = _meta_from_deploy_file(
                deploy_file, service_id=f"{layer}/{service_name_dir}", layer=layer
            )
    _validate_restart_after(result)
    return result


@functools.lru_cache(maxsize=256)
def _cached_meta_from_deploy_file(
    deploy_file: Path,
    mtime_ns: int,
    file_size: int,
    where: str,
    service_id: str,
    layer: str,
    slots_mtime_ns: int = 0,
) -> ServiceMeta:
    """Build and cache one ServiceMeta from a deploy.py via AST (never imported)."""
    _ = (mtime_ns, file_size, slots_mtime_ns)
    service_name_dir = service_id.split("/", 1)[1]
    tree = ast.parse(deploy_file.read_text(encoding="utf-8"))
    service_name = _class_attr(tree, "service_name")
    probes = _facet_seq(tree, "probes", ProbeFacet, where)
    secrets = _facet_seq(tree, "secrets", SecretsFacet, where)
    slots_file = deploy_file.parent / "slots.yaml"
    if (
        service_id == "platform/todo"
        and slots_mtime_ns > 0
        and slots_file.is_file()
        and not probes
        and not secrets
    ):
        from common.deploy.canary_pin import canary_todo_facets

        derived_name, derived_probes, derived_secrets = canary_todo_facets(
            deploy_file.parents[2]
        )
        service_name = service_name or derived_name
        probes = derived_probes
        secrets = derived_secrets
    return ServiceMeta(
        service_id=service_id,
        layer=layer,
        service=_class_attr(tree, "service") or service_name_dir,
        env_shared=bool(_class_attr(tree, "env_shared") or False),
        subdomain=_class_attr(tree, "subdomain"),
        domain=_class_attr(tree, "domain"),
        service_port=_class_attr(tree, "service_port"),
        service_name=service_name,
        telemetry_service_name=_class_attr(tree, "telemetry_service_name"),
        telemetry_component=_class_attr(tree, "telemetry_component"),
        project=_class_attr(tree, "project") or "platform",
        compose_path=_class_attr(tree, "compose_path"),
        data_path=_class_attr(tree, "data_path"),
        not_yet_in_production=bool(_class_attr(tree, "not_yet_in_production") or False),
        probes=probes,
        public_routes=_facet_seq(tree, "public_routes", PublicRouteFacet, where),
        signals=_facet_seq(tree, "signals", SignalFacet, where),
        backups=_facet_seq(tree, "backups", BackupFacet, where),
        secrets=secrets,
        exemptions=_facet_seq(tree, "exemptions", Exemption, where),
        restart_after=_facet_seq(tree, "restart_after", RestartAfterFacet, where),
        storage=_facet_seq(tree, "storage", StorageFacet, where),
        upstream_manifests=_class_tuple_str_attr(tree, "upstream_manifests"),
        health_path=_class_attr(tree, "health_path"),
    )


def _meta_from_deploy_file(
    deploy_file: Path, *, service_id: str, layer: str
) -> ServiceMeta:
    """Build one ServiceMeta from a deploy.py via AST (never imported)."""
    st = deploy_file.stat()
    slots_file = deploy_file.parent / "slots.yaml"
    slots_mtime_ns = slots_file.stat().st_mtime_ns if slots_file.is_file() else 0
    where = str(deploy_file.relative_to(REPO_ROOT))
    return _cached_meta_from_deploy_file(
        deploy_file.resolve(),
        st.st_mtime_ns,
        st.st_size,
        where,
        service_id,
        layer,
        slots_mtime_ns,
    )


@functools.lru_cache(maxsize=256)
def _cached_compose_container_names(
    compose_file: Path, mtime_ns: int, file_size: int, env_suffix: str
) -> dict[str, str]:
    from common.deploy.in_service import container_names

    _ = (mtime_ns, file_size)
    compose_text = compose_file.read_text(encoding="utf-8")
    return container_names(compose_text, env_suffix)


def _compose_container_names(meta: ServiceMeta, env_suffix: str) -> dict[str, str]:
    """compose service -> container name for ``meta``'s own compose file, resolved for
    ``env_suffix`` (``common.deploy.in_service.container_names``)."""
    if not meta.compose_path:
        raise ValueError(
            f"{meta.service_id}: declares restart_after but no literal compose_path, "
            "so its container names cannot be derived"
        )
    compose_file = REPO_ROOT / meta.compose_path
    try:
        st = compose_file.stat()
        return dict(
            _cached_compose_container_names(
                compose_file.resolve(), st.st_mtime_ns, st.st_size, env_suffix
            )
        )
    except OSError as exc:
        raise ValueError(
            f"{meta.service_id}: restart_after needs {meta.compose_path}: {exc}"
        ) from exc


def _validate_restart_after(metas: dict[str, ServiceMeta]) -> None:
    """Fail closed at load (#726): a restart_after facet names a registered dependency
    other than the declaring service, and compose services that the declaring
    service's compose file declares with a ``container_name``. A typo here would
    otherwise surface only as a dependent silently left running on a dead connection.
    """
    for service_id in sorted(metas):
        meta = metas[service_id]
        for facet in meta.restart_after:
            label = f"{service_id} restart_after={facet.dependency!r}"
            if facet.dependency == service_id:
                raise ValueError(f"{label}: a service cannot restart after itself")
            if facet.dependency not in metas:
                raise ValueError(
                    f"{label}: unknown dependency — not a registered service_id"
                )
            # A tuple, not any sequence: a list would make the frozen facet mutable,
            # and a bare string would iterate as its characters.
            if (
                not isinstance(facet.services, tuple)
                or not facet.services
                or not all(isinstance(name, str) and name for name in facet.services)
            ):
                raise ValueError(
                    f"{label}: `services` must be a non-empty tuple of compose service "
                    f"keys, got {facet.services!r}"
                )
            declared = _compose_container_names(meta, "")
            unknown = [name for name in facet.services if name not in declared]
            if unknown:
                raise ValueError(
                    f"{label}: unknown dependent(s) {', '.join(unknown)} — "
                    f"{meta.compose_path} declares a container_name only for "
                    f"{', '.join(sorted(declared)) or 'nothing'}"
                )


def restart_after_containers(
    dependency: str, env: str, env_suffix: str
) -> dict[str, tuple[str, ...]]:
    """service_id -> container names to restart after ``dependency`` was redeployed in
    ``env`` (#726), resolved from each dependent's own compose for ``env_suffix``.

    Only dependents that deploy to ``env`` are listed: a ``env_shared`` dependent has
    no instance off production (OpenPanel runs once, against the production Redis).
    """
    attrs = service_attrs()
    is_prod = env == PRODUCTION
    result: dict[str, tuple[str, ...]] = {}
    for service_id in sorted(attrs):
        meta = attrs[service_id]
        if meta.env_shared and not is_prod:
            continue
        facets = [f for f in meta.restart_after if f.dependency == dependency]
        if not facets:
            continue
        names = _compose_container_names(meta, env_suffix)
        result[service_id] = tuple(
            dict.fromkeys(names[svc] for facet in facets for svc in facet.services)
        )
    return result


# Facet-only bootstrap-plane deploy.py files (#542). The bootstrap plane is
# deployed by bootstrap tooling and is deliberately OUTSIDE the registry scan —
# `_LAYERS` drives the deploy fan-out (`all_services()` / discover_services),
# and bootstrap must never enter that fan-out. But bootstrap/iac_runner's
# deploy.py is still the single declaration point for its operational facets
# (SecretsFacet, backups), so facet derivations read it through the SAME
# fail-closed AST reader without registering it as a deployable service.
_BOOTSTRAP_FACET_FILES: dict[str, Path] = {
    "bootstrap/iac_runner": REPO_ROOT / "bootstrap/06.iac_runner/deploy.py",
}


def bootstrap_facet_attrs() -> dict[str, ServiceMeta]:
    """Facet-only ServiceMetas for the bootstrap plane (NOT in service_attrs()).

    Keys never overlap `all_services()`; consumers that need the bootstrap
    plane's facets (e.g. the vault self-refresh inventory derivation) merge
    this in explicitly.
    """
    return {
        service_id: _meta_from_deploy_file(
            deploy_file, service_id=service_id, layer="bootstrap"
        )
        for service_id, deploy_file in _BOOTSTRAP_FACET_FILES.items()
    }


def all_services() -> list[str]:
    """Every service_id, sorted. Equals common.deploy.deployer.discover_services keys."""
    return sorted(service_attrs())


def shared_services() -> set[str]:
    """Service_ids that run as a single shared (prod) instance for all envs."""
    return {m.service_id for m in service_attrs().values() if m.env_shared}


def subdomains() -> dict[str, str]:
    """Service_id -> public subdomain, only for services that declare one."""
    return {m.service_id: m.subdomain for m in service_attrs().values() if m.subdomain}


def domain_for_service(service_id: str) -> str | None:
    """The service's dedicated domain override, or None if it uses the shared
    INTERNAL_DOMAIN a caller passes in (every service until truealpha/app)."""
    meta = service_attrs().get(service_id)
    return meta.domain if meta else None


def service_identity(
    service_id: str,
    environment: str,
    *,
    component: str | None = None,
    version: str = "",
    iac_ref: str = "",
):
    """Build the canonical cross-plane identity from registry-owned facts."""
    from common.core.service_identity import ServiceIdentity

    meta = service_attrs().get(service_id)
    if meta is None:
        raise ValueError(f"unknown registered service_id: {service_id}")
    return ServiceIdentity.build(
        service_id,
        environment,
        component=component or meta.service,
        service_name=meta.telemetry_service_name or meta.service,
        version=version,
        iac_ref=iac_ref,
    )


def service_id_for_component(component: str, *, signal: str = "") -> str:
    """Resolve monitoring component aliases to one canonical service ID."""
    normalized = component.strip().lower().replace("_", "-")
    if normalized in _EXTERNAL_COMPONENT_IDS:
        return _EXTERNAL_COMPONENT_IDS[normalized]

    attrs = service_attrs()
    candidates = [
        meta.service_id
        for meta in attrs.values()
        if meta.service.replace("_", "-") == normalized
    ]
    if len(candidates) == 1:
        return candidates[0]

    signal_normalized = signal.strip().lower().replace("_", "-")
    signal_prefix = signal_normalized.split("-", 1)[0]
    scoped = [
        item
        for item in candidates
        if signal_normalized.startswith(f"{item.split('/', 1)[0].replace('_', '-')}-")
        or item.split("/", 1)[0] == signal_prefix
    ]
    if len(scoped) == 1:
        return scoped[0]
    raise ValueError(
        f"component {component!r} does not resolve to one service_id "
        f"(signal={signal!r}, candidates={sorted(candidates)})"
    )


#: The (project, compose) -> service_id map, derived from the same deploy.py tree and
#: written to disk so it can travel where the tree cannot. `platform/12.alerting`'s image
#: COPYs `common` and `tools` and nothing else — measured on the running container:
#:
#:     $ docker exec platform-alerting-probes ls /app
#:     app.py  common  tools
#:     >>> len(service_attrs())            0
#:     >>> service_id_for_dokploy("finance_report", "app")     None
#:
#: so every compose the deploy-queue guard swept resolved to None, it logged one warning
#: per compose per sweep (32,236 lines in 24 h), and every alert it raised carried
#: `infra/unregistered` instead of a real service_id (#608). Regenerate with
#: `python -m common.core.gen_dokploy_identity_map`; a test fails if it drifts from the tree.
DOKPLOY_IDENTITY_MAP_PATH = REPO_ROOT / "common" / "dokploy_identity_map.json"


def _map_without_ambiguity(metas) -> dict[str, str]:
    """`"<project>/<compose>" -> service_id`, with ambiguous coordinates left out.

    Two services declaring the same (project, compose) pair cannot be told apart from a
    Dokploy coordinate, and the resolver has always answered `None` there — "nobody can
    account for this" is the honest answer, and assigning one of them would put a false
    service_id on somebody's alert. A dict comprehension would have silently kept
    whichever came last (review on #694), so collisions are removed rather than resolved.
    """
    seen: dict[str, str] = {}
    ambiguous: set[str] = set()
    for meta in metas:
        key = f"{meta.project}/{meta.service}"
        if key in seen and seen[key] != meta.service_id:
            ambiguous.add(key)
        seen[key] = meta.service_id
    for key in ambiguous:
        seen.pop(key, None)
    return seen


def dokploy_identity_map() -> dict[str, str]:
    """`"<project>/<compose>" -> service_id` from the deploy.py tree, or the baked file.

    The tree wins when it is present: a checkout is always more current than an artifact
    built from it. The file is the fallback for a container that ships neither.
    """
    from_tree = _map_without_ambiguity(service_attrs().values())
    from_tree.update(
        {f"bootstrap/{name}": sid for name, sid in _BOOTSTRAP_COMPOSE_IDS.items()}
    )
    if len(from_tree) > len(_BOOTSTRAP_COMPOSE_IDS):
        return from_tree
    if DOKPLOY_IDENTITY_MAP_PATH.is_file():
        import json

        try:
            return json.loads(DOKPLOY_IDENTITY_MAP_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Fail closed to the bootstrap-only map. This is a fallback read inside a
            # long-running watcher loop; an unreadable or malformed file must degrade
            # identity resolution, never take the watcher down with it.
            return from_tree
    return from_tree


def service_id_for_dokploy(project: str, compose_name: str) -> str | None:
    """Resolve a Dokploy project/compose coordinate without guessing globally.

    Compose names such as ``app`` and ``postgres`` are intentionally resolved
    inside their project namespace. Unknown manually-created composes return
    ``None`` so monitoring can surface them as unregistered rather than assign
    a false identity.
    """
    canonical_project = (project or "").strip().lower().replace("-", "_")
    canonical_compose = (compose_name or "").strip().lower()
    if canonical_project == "bootstrap":
        return _BOOTSTRAP_COMPOSE_IDS.get(canonical_compose)
    return dokploy_identity_map().get(f"{canonical_project}/{canonical_compose}")


def probe_container_bases() -> dict[str, ServiceMeta]:
    """Exact compose container base name (``{layer}-{service|service_name}``, BEFORE any
    ``${ENV_SUFFIX}``) -> ServiceMeta. Both ``service`` and ``service_name`` map. This is the
    EXACT-match index; to resolve a real probe/route/DNS host (which may be a longer
    sub-container name) use :func:`resolve_container_host`, not a bare ``.get`` on this dict.
    """
    bases: dict[str, ServiceMeta] = {}
    for meta in service_attrs().values():
        for name in (meta.service, meta.service_name):
            if name:
                bases[f"{meta.layer}-{name}"] = meta
    return bases


def resolve_container_host(host: str) -> ServiceMeta | None:
    """Resolve a compose container hostname (with or without ``${ENV_SUFFIX}``) to its
    ServiceMeta, so a probe / route / DNS target can be bound back to the registry.

    Tries an exact base match first, then the longest registry base that is a ``-``-delimited
    prefix — so multi-container sub-services (``platform-signoz-otel-collector``,
    ``platform-openpanel-api``, ``platform-authentik-server``) resolve to their PARENT service's
    deploy facts, which they share (same compose, same env, same ``env_shared``). The ``-``
    boundary prevents ``platform-redis`` from spuriously matching ``platform-redisX``. Returns
    None for hosts outside the platform/finance_report registry scan (e.g. bootstrap dokploy /
    vault) so callers can knowingly skip them rather than mis-resolve.
    """
    base = host.replace("${ENV_SUFFIX}", "")
    base = base.replace("finance-report-", "finance_report-")
    for suffix in ("-staging", "-preview"):
        base = base.replace(suffix, "")
    bases = probe_container_bases()
    if base in bases:
        return bases[base]
    candidates = [name for name in bases if base.startswith(f"{name}-")]
    return bases[max(candidates, key=len)] if candidates else None


def _deployer_assign(tree: ast.Module, attr_name: str) -> ast.expr | None:
    """The value node assigned to ``attr_name`` on the top-level Deployer subclass.

    Only TOP-LEVEL classes that subclass `Deployer` are considered, so a helper
    or nested class that happens to declare the same attribute name cannot shadow
    the registry (matches the docstring's "the Deployer class" guarantee).
    """
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or not _is_deployer_class(node):
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign):
                continue
            if any(isinstance(t, ast.Name) and t.id == attr_name for t in stmt.targets):
                return stmt.value
    return None


def _class_attr(tree: ast.Module, attr_name: str) -> str | int | bool | None:
    """Return the literal value of the Deployer subclass's class attribute.

    Handles str / int / bool constants. `x = None` and non-literal values
    (calls, names) read back as None — the attribute is treated as unset.
    A stack preset subclass (#1825) without the attribute reads the preset fact.
    """
    value = _deployer_assign(tree, attr_name)
    if value is None:
        return preset_defaults(tree).get(attr_name)
    if (
        value is not None
        and isinstance(value, ast.Constant)
        and isinstance(value.value, (str, int, bool))
    ):
        return value.value
    return None


def _class_tuple_str_attr(tree: ast.Module, attr_name: str) -> tuple[str, ...]:
    """Return a tuple of strings from a literal tuple/list class attribute."""
    value = _deployer_assign(tree, attr_name)
    if value is not None:
        try:
            val = ast.literal_eval(value)
            if isinstance(val, (tuple, list)):
                return tuple(str(x) for x in val)
        except (ValueError, TypeError, SyntaxError):
            pass
    return ()


def _facet_instance(node: ast.expr, facet_cls: type, where: str):
    """Build a facet instance from a LITERAL constructor Call node.

    FAIL CLOSED: anything other than ``FacetCls(<literal args>)`` raises — a
    facet the reader cannot evaluate must break CI loudly, never silently drop
    (e.g. a probe vanishing from the rendered INFRA_PROBE_SPECS)."""
    if not isinstance(node, ast.Call):
        raise ValueError(
            f"{where}: facet entries must be literal {facet_cls.__name__}(...) "
            f"constructor calls (AST-read, never imported); got {ast.dump(node)[:80]}"
        )
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    if FACET_CLASSES.get(name) is not facet_cls:
        raise ValueError(
            f"{where}: expected a {facet_cls.__name__}(...) call, got {name!r}"
        )
    for kw in node.keywords:
        if kw.arg is None:
            raise ValueError(
                f"{where}: dynamic **kwargs unpacking is not supported in "
                f"{facet_cls.__name__} facet definition"
            )
    try:
        args = [ast.literal_eval(arg) for arg in node.args]
        kwargs = {
            kw.arg: ast.literal_eval(kw.value)
            for kw in node.keywords
            if kw.arg is not None
        }
        return facet_cls(*args, **kwargs)
    except (ValueError, TypeError, SyntaxError) as exc:
        raise ValueError(
            f"{where}: {facet_cls.__name__} arguments must be literals "
            f"(no names/f-strings/expressions): {exc}"
        ) from exc


def _facet_seq(tree: ast.Module, attr_name: str, facet_cls: type, where: str) -> tuple:
    """The Deployer's ``attr_name`` facet tuple, AST-evaluated. Absent -> ().

    A stack preset subclass (#1825) without the attribute reads the preset facets.
    """
    value = _deployer_assign(tree, attr_name)
    if value is None:
        return preset_defaults(tree).get(attr_name, ())
    if not isinstance(value, (ast.Tuple, ast.List)):
        raise ValueError(
            f"{where}: `{attr_name}` must be a literal tuple/list of "
            f"{facet_cls.__name__}(...) calls"
        )
    return tuple(_facet_instance(el, facet_cls, where) for el in value.elts)


def _is_deployer_class(node: ast.ClassDef) -> bool:
    """True if the class subclasses a `*Deployer` base (e.g. `class X(Deployer)`)."""
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id.endswith("Deployer"):
            return True
        if isinstance(base, ast.Attribute) and base.attr.endswith("Deployer"):
            return True
    return False
