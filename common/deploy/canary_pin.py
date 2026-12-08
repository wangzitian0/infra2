"""The Canary Todo slots/pins and the SDK ranges infra2 accepts (infra2-sdk#247, #1823 Step 0).

infra2-sdk builds ``infra2-canary-todo:vX.Y.Z`` at each release tag. Active minor-series
slots live in ``platform/30.todo/slots.yaml`` and run side-by-side in
``platform/30.todo/compose.yaml`` so every active consumer minor series retains a live canary.
This module is the single reader for both ``slots.yaml`` and ``compose.yaml`` image pins.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from common.core.constants import APP_HEALTH_PATH
from common.deploy.yaml_text import safe_load_text

REPO_ROOT = Path(__file__).resolve().parents[2]
CANARY_COMPOSE_REL = "platform/30.todo/compose.yaml"
CANARY_SLOTS_REL = "platform/30.todo/slots.yaml"
CANARY_IMAGE_REPOSITORY = "ghcr.io/wangzitian0/infra2-canary-todo"
CANARY_SERVICE = "todo"

# Lower bound: the oldest SDK an app runs in staging or production (4.9.0).
# Upper bound: the next major after 4.x.
APP_SDK_RANGE: tuple[str, str] = ("4.9.0", "5.0.0")

_PIN_RE = re.compile(
    rf"^{re.escape(CANARY_IMAGE_REPOSITORY)}:v(?P<version>\d+\.\d+\.\d+)"
    r"@(?P<digest>sha256:[0-9a-f]{64})$"
)
_SLOT_ID_RE = re.compile(r"^v\d+-\d+$")
_PG_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{1,62}$")


def slot_service_version(version: str) -> str:
    """The ``service.version`` of a Canary slot: its command exports ``SERVICE_VERSION``."""
    return f"v{version}"


# The Canary image owns its schema. Each slot command runs the migrations of its image
# before the app. An image without `alembic.ini` (the 4.14 line) makes its table on its
# first database call.
SCHEMA_MIGRATION_STEP = (
    "{ [ ! -f /app/alembic.ini ] || alembic -c /app/alembic.ini upgrade head; }"
)
APP_START = "exec python /app/app.py"


@dataclass(frozen=True)
class CanarySlot:
    """One declarative Canary Todo minor-version runtime slot."""

    slot: str
    version: str
    digest: str
    compose_service: str
    container_prefix: str
    otel_service_name: str
    database: str
    pg_role: str
    redis_key_prefix: str
    s3_key_prefix: str
    primary: bool = False

    @property
    def image(self) -> str:
        return f"{CANARY_IMAGE_REPOSITORY}:v{self.version}@{self.digest}"

    @property
    def minor_series(self) -> tuple[int, int]:
        parts = _version_tuple(self.version)
        return (parts[0], parts[1])


class CanaryPinError(ValueError):
    """The Canary compose or slots manifest does not hold valid image pins."""


class CanaryImageMissing(CanaryPinError):
    """ghcr.io answers 404 for the manifest of the tag: the image is not published yet."""


def _parse_slot_mapping(raw: object) -> CanarySlot:
    if not isinstance(raw, dict):
        raise CanaryPinError(f"canary slot entry must be a mapping, got {raw!r}")
    slot = str(raw.get("slot") or "")
    if not _SLOT_ID_RE.fullmatch(slot):
        raise CanaryPinError(
            f"invalid canary slot id {slot!r}; expected v<major>-<minor>"
        )
    version = str(raw.get("version") or "")
    digest = str(raw.get("digest") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", digest
    ):
        raise CanaryPinError(f"slot {slot}: invalid pin v{version}@{digest}")
    database = str(raw.get("database") or f"todo_{slot.replace('-', '_')}")
    pg_role = str(raw.get("pg_role") or f"todo_{slot.replace('-', '_')}_app")
    if not _PG_IDENT_RE.fullmatch(database) or not _PG_IDENT_RE.fullmatch(pg_role):
        raise CanaryPinError(
            f"slot {slot}: invalid Postgres database/role {database!r}/{pg_role!r}"
        )
    return CanarySlot(
        slot=slot,
        version=version,
        digest=digest,
        compose_service=str(raw.get("compose_service") or f"todo-{slot}"),
        container_prefix=str(raw.get("container_prefix") or f"platform-todo-{slot}"),
        otel_service_name=str(raw.get("otel_service_name") or f"platform-todo-{slot}"),
        database=database,
        pg_role=pg_role,
        redis_key_prefix=str(raw.get("redis_key_prefix") or f"canary:{slot}:probe:"),
        s3_key_prefix=str(raw.get("s3_key_prefix") or f"canary/{slot}/"),
        primary=bool(raw.get("primary", False)),
    )


def slots_from_yaml_text(text: str) -> tuple[CanarySlot, ...]:
    """Parse and validate ``slots.yaml`` content without inspecting compose files."""
    try:
        data = safe_load_text(yaml, text) or {}
    except yaml.YAMLError as exc:
        raise CanaryPinError(f"{CANARY_SLOTS_REL} invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise CanaryPinError(f"{CANARY_SLOTS_REL} must be a YAML mapping")
    raw_slots = data.get("slots")
    if not isinstance(raw_slots, list) or not raw_slots:
        raise CanaryPinError(f"{CANARY_SLOTS_REL} must list at least one slot")
    slots = tuple(_parse_slot_mapping(item) for item in raw_slots)
    primaries = [s for s in slots if s.primary]
    if len(primaries) != 1:
        raise CanaryPinError(
            f"{CANARY_SLOTS_REL} must mark exactly one primary slot, found {len(primaries)}"
        )
    if len({s.slot for s in slots}) != len(slots):
        raise CanaryPinError(f"{CANARY_SLOTS_REL} contains duplicate slot ids")
    return slots


def max_canary_slot_version(repo_root: Path = REPO_ROOT) -> str | None:
    """Return the highest ``version`` declared in ``slots.yaml``, or ``None`` if absent."""
    slots_path = repo_root / CANARY_SLOTS_REL
    if not slots_path.is_file():
        return None
    slots = load_canary_slots(repo_root)
    return max((s.version for s in slots), key=_version_tuple)


def load_canary_slots(repo_root: Path = REPO_ROOT) -> tuple[CanarySlot, ...]:
    """Load and validate ``platform/30.todo/slots.yaml`` against ``compose.yaml``."""
    slots_path = repo_root / CANARY_SLOTS_REL
    if not slots_path.is_file():
        raise CanaryPinError(f"missing {CANARY_SLOTS_REL}")
    slots = slots_from_yaml_text(slots_path.read_text(encoding="utf-8"))
    compose_path = repo_root / CANARY_COMPOSE_REL
    if compose_path.is_file():
        try:
            compose_data = (
                safe_load_text(yaml, compose_path.read_text(encoding="utf-8")) or {}
            )
        except yaml.YAMLError as exc:
            raise CanaryPinError(f"{CANARY_COMPOSE_REL} invalid YAML: {exc}") from exc
        if not isinstance(compose_data, dict):
            raise CanaryPinError(f"{CANARY_COMPOSE_REL} must be a YAML mapping")
        services = compose_data.get("services") or {}
        for s in slots:
            svc = services.get(s.compose_service)
            if not isinstance(svc, dict):
                raise CanaryPinError(
                    f"{CANARY_COMPOSE_REL} missing slot service {s.compose_service!r}"
                )
            if "build" in svc:
                raise CanaryPinError(
                    f"{CANARY_COMPOSE_REL} service {s.compose_service!r} must not build"
                )
            if str(svc.get("image") or "") != s.image:
                raise CanaryPinError(
                    f"{CANARY_COMPOSE_REL} service {s.compose_service!r} image "
                    f"{svc.get('image')!r} != {s.image!r} from {CANARY_SLOTS_REL}"
                )
            raw_cmd = svc.get("command") or ""
            cmd_text = (
                " ".join(str(part) for part in raw_cmd)
                if isinstance(raw_cmd, list)
                else str(raw_cmd)
            )
            expected_sv = f'SERVICE_VERSION="{slot_service_version(s.version)}"'
            if expected_sv not in cmd_text:
                raise CanaryPinError(
                    f"{CANARY_COMPOSE_REL} service {s.compose_service!r} command missing {expected_sv}"
                )
            # The step needs the DATABASE_URL and SERVICE_VERSION of the slot: it follows them.
            tail = f"export {expected_sv} && {SCHEMA_MIGRATION_STEP} && {APP_START}"
            if not cmd_text.endswith(tail):
                raise CanaryPinError(
                    f"{CANARY_COMPOSE_REL} service {s.compose_service!r} command must end "
                    f"with {tail!r}"
                )
    return slots


def primary_canary_slot(repo_root: Path = REPO_ROOT) -> CanarySlot:
    """Return the primary active Canary slot from ``slots.yaml``."""
    return next(s for s in load_canary_slots(repo_root) if s.primary)


def canary_todo_facets(repo_root: Path = REPO_ROOT):
    """Derive ``(service_name, probes, secrets)`` for TodoDeployer from ``slots.yaml``."""
    from common.core.facets import ProbeFacet, SecretsFacet

    slots = load_canary_slots(repo_root)
    primary = next(s for s in slots if s.primary)
    probes = [
        ProbeFacet(
            name="todo-canary-status",
            kind="http",
            target=f"http://{primary.container_prefix}${{ENV_SUFFIX}}:8000/api/canary/status",
            expected="200",
            severity="error",
            timeout_seconds=15,
        )
    ]
    for slot in slots:
        if slot.primary:
            continue
        probes.append(
            ProbeFacet(
                name=f"todo-{slot.slot}-canary-status",
                kind="http",
                target=f"http://{slot.container_prefix}${{ENV_SUFFIX}}:8000/api/canary/status",
                expected="200",
                severity="error",
                timeout_seconds=15,
            )
        )
    secrets = (
        SecretsFacet(
            vault_agent_container="platform-todo-vault-agent${ENV_SUFFIX}",
            app_containers=tuple(
                f"{slot.container_prefix}${{ENV_SUFFIX}}" for slot in slots
            ),
            auth_method="approle",
        ),
    )
    return primary.compose_service, tuple(probes), secrets


def canary_image_from_compose_text(text: str) -> tuple[str, str, str]:
    """Return ``(image_ref, sdk_version, digest)`` of the primary todo service, or raise."""
    data = safe_load_text(yaml, text) or {}
    services = data.get("services") or {}
    if not isinstance(services, dict):
        raise CanaryPinError(f"{CANARY_COMPOSE_REL} has invalid services mapping")

    candidates: list[tuple[str, str, str]] = []
    preferred: tuple[str, str, str] | None = None
    slot_services = [
        (name, spec)
        for name, spec in services.items()
        if (name == CANARY_SERVICE or name.startswith(f"{CANARY_SERVICE}-"))
        and isinstance(spec, dict)
    ]
    if not slot_services:
        raise CanaryPinError(
            f"{CANARY_COMPOSE_REL} service {CANARY_SERVICE!r} image '' is not "
            f"{CANARY_IMAGE_REPOSITORY}:vX.Y.Z@sha256:<64 hex>"
        )
    for name, service in slot_services:
        if "build" in service:
            raise CanaryPinError(
                f"{CANARY_COMPOSE_REL} service {name!r} must not build: "
                "the image comes from infra2-sdk"
            )
        image = str(service.get("image") or "")
        match = _PIN_RE.match(image)
        if not match:
            raise CanaryPinError(
                f"{CANARY_COMPOSE_REL} service {name!r} image {image!r} is not "
                f"{CANARY_IMAGE_REPOSITORY}:vX.Y.Z@sha256:<64 hex>"
            )
        parsed = (image, match["version"], match["digest"])
        candidates.append(parsed)
        env = service.get("environment") or {}
        if isinstance(env, dict) and str(env.get("CANARY_DOMAIN", "")).startswith(
            "todo${"
        ):
            preferred = parsed
    if preferred is not None:
        return preferred
    # Highest semantic version wins across multi-slot compose files.
    return max(candidates, key=lambda item: _version_tuple(item[1]))


def canary_sdk_version(repo_root: Path = REPO_ROOT) -> str:
    """The primary SDK version that the Canary stack of this checkout proves."""
    return primary_canary_slot(repo_root).version


def canary_sdk_unit(repo_root: Path = REPO_ROOT) -> str:
    """Stage record unit ``sdk:<version>`` of the primary Canary image. Fail closed on error."""
    return f"sdk:{canary_sdk_version(repo_root)}"


CANARY_COMPOSE_RELS: tuple[str, ...] = (
    CANARY_COMPOSE_REL,
    "platform/30.todo/preview.compose.yaml",
)
_REGISTRY = "https://ghcr.io"
_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def resolve_canary_digest(version: str, *, opener=None) -> str:
    """The ``sha256:`` digest of ``infra2-canary-todo:v<version>`` on ghcr.io (public pull)."""
    import json
    import urllib.error
    import urllib.request

    open_url = opener or urllib.request.urlopen
    repository = CANARY_IMAGE_REPOSITORY.removeprefix("ghcr.io/")
    with open_url(
        f"{_REGISTRY}/token?scope=repository:{repository}:pull", timeout=20
    ) as reply:
        token = json.load(reply)["token"]
    request = urllib.request.Request(
        f"{_REGISTRY}/v2/{repository}/manifests/v{version}",
        method="HEAD",
        headers={"Authorization": f"Bearer {token}", "Accept": _MANIFEST_ACCEPT},
    )
    try:
        with open_url(request, timeout=20) as reply:
            digest = reply.headers.get("Docker-Content-Digest", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise CanaryImageMissing(
                f"infra2-canary-todo:v{version} is not on ghcr.io"
            ) from exc
        raise
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise CanaryPinError(f"ghcr.io gave no digest for v{version}: {digest!r}")
    return digest


def rewrite_canary_pin(text: str, version: str, digest: str) -> str:
    """Replace the Canary image pin for matching minor series (or unique pin) in compose text."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", digest
    ):
        raise CanaryPinError(f"invalid pin v{version}@{digest}")
    major, minor, _ = version.split(".")
    series_pattern = re.compile(
        rf"{re.escape(CANARY_IMAGE_REPOSITORY)}:v{re.escape(major)}\.{re.escape(minor)}\.\d+@sha256:[0-9a-f]{{64}}"
    )
    series_matches = series_pattern.findall(text)
    if len(series_matches) == 1:
        updated = series_pattern.sub(
            f"{CANARY_IMAGE_REPOSITORY}:v{version}@{digest}", text
        )
        return re.sub(
            rf'SERVICE_VERSION="v{re.escape(major)}\.{re.escape(minor)}\.\d+"',
            f'SERVICE_VERSION="{slot_service_version(version)}"',
            updated,
        )
    pattern = re.compile(
        rf"{re.escape(CANARY_IMAGE_REPOSITORY)}:v\d+\.\d+\.\d+@sha256:[0-9a-f]{{64}}"
    )
    found = pattern.findall(text)
    if len(found) != 1:
        raise CanaryPinError(f"expected one Canary image pin, found {len(found)}")
    updated = pattern.sub(f"{CANARY_IMAGE_REPOSITORY}:v{version}@{digest}", text)
    return re.sub(
        r'SERVICE_VERSION="v\d+\.\d+\.\d+"',
        f'SERVICE_VERSION="{slot_service_version(version)}"',
        updated,
    )


def _rewrite_slot_manifest(
    slots_path: Path,
    version: str,
    digest: str,
    *,
    existing_slot: CanarySlot | None,
) -> list[dict]:
    """Return updated slot entries for ``slots.yaml`` after a patch or minor bump."""
    data = safe_load_text(yaml, slots_path.read_text(encoding="utf-8")) or {}
    raw_slots = list(data.get("slots") or [])
    major, minor, _ = version.split(".")
    slot_id = f"v{major}-{minor}"
    if existing_slot is not None:
        for entry in raw_slots:
            if isinstance(entry, dict) and entry.get("slot") == slot_id:
                entry["version"] = version
                entry["digest"] = digest
        return raw_slots

    for entry in raw_slots:
        if isinstance(entry, dict):
            entry["primary"] = False
    raw_slots.append(
        {
            "slot": slot_id,
            "version": version,
            "digest": digest,
            "database": f"todo_v{major}_{minor}",
            "pg_role": f"todo_v{major}_{minor}_app",
            "primary": True,
        }
    )
    return raw_slots


def _promote_minor_compose_slot(
    compose_path: Path,
    *,
    old_primary: CanarySlot,
    version: str,
    digest: str,
) -> None:
    """Demote ``old_primary`` and add the new promoted ``todo-v<major>-<minor>`` service."""
    import copy

    major, minor, _ = version.split(".")
    new_slot = f"v{major}-{minor}"
    new_service_name = f"todo-{new_slot}"
    new_pg_role = f"todo_v{major}_{minor}_app"
    new_db = f"todo_v{major}_{minor}"
    new_otel_var = f"OTEL_SERVICE_NAME_V{major}_{minor}"
    old_otel_var = f"OTEL_SERVICE_NAME_{old_primary.slot.upper().replace('-', '_')}"

    doc = safe_load_text(yaml, compose_path.read_text(encoding="utf-8")) or {}
    services = doc.get("services") or {}
    template = copy.deepcopy(services[old_primary.compose_service])

    # Demote previous primary slot to its slot-specific subdomain only.
    old_svc = services[old_primary.compose_service]
    old_env = old_svc.get("environment") or {}
    if isinstance(old_env, dict):
        old_env["CANARY_DOMAIN"] = (
            f"todo-{old_primary.slot}${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}"
        )
    old_x_routes = old_svc.get("x-routes") or {}
    if isinstance(old_x_routes, dict):
        old_x_routes["service"] = f"platform-todo-{old_primary.slot}"
        old_x_routes["routes"] = [
            {
                "name": f"platform-todo-{old_primary.slot}-public",
                "rule": f"Host(`todo-{old_primary.slot}${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`) && Path(`{APP_HEALTH_PATH}`)",
                "tls": True,
                "priority": 100,
            },
            {
                "name": f"platform-todo-{old_primary.slot}",
                "rule": f"Host(`todo-{old_primary.slot}${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`)",
                "tls": True,
                "priority": 10,
                "sso": f"todo-{old_primary.slot}-auth",
            },
        ]

    # Configure new primary slot from template.
    template["image"] = f"{CANARY_IMAGE_REPOSITORY}:v{version}@{digest}"
    template["container_name"] = f"platform-todo-{new_slot}${{ENV_SUFFIX}}"
    cmd = template.get("command")
    if isinstance(cmd, list):
        template["command"] = [
            str(part)
            .replace(old_primary.pg_role, new_pg_role)
            .replace(f"/{old_primary.database}", f"/{new_db}")
            .replace(
                f'SERVICE_VERSION="{slot_service_version(old_primary.version)}"',
                f'SERVICE_VERSION="{slot_service_version(version)}"',
            )
            for part in cmd
        ]
    caps = template.get("x-capabilities") or {}
    if isinstance(caps, dict) and isinstance(caps.get("otel"), dict):
        caps["otel"]["service_name"] = f"platform-todo-{new_slot}"
        if "service_name_var" in caps["otel"]:
            caps["otel"]["service_name_var"] = (
                str(caps["otel"]["service_name_var"]).replace(
                    old_otel_var, new_otel_var
                )
                if old_otel_var in str(caps["otel"]["service_name_var"])
                else new_otel_var
            )
    env = template.get("environment") or {}
    if isinstance(env, dict):
        env["S3_KEY_PREFIX"] = f"canary/{new_slot}/"
        env["REDIS_KEY_PREFIX"] = f"canary:{new_slot}:probe:"
        env["CANARY_SERVICE_NAME"] = f"platform-todo-{new_slot}"
        env["CANARY_DOMAIN"] = "todo${ENV_DOMAIN_SUFFIX}.${INTERNAL_DOMAIN}"
    x_routes = template.get("x-routes") or {}
    if isinstance(x_routes, dict):
        x_routes["service"] = "platform-todo"
        x_routes["routes"] = [
            {
                "name": "platform-todo-public",
                "rule": (
                    f"(Host(`todo${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`) || "
                    f"Host(`todo-{new_slot}${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`)) && Path(`{APP_HEALTH_PATH}`)"
                ),
                "tls": True,
                "priority": 100,
            },
            {
                "name": "platform-todo",
                "rule": (
                    f"Host(`todo${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`) || "
                    f"Host(`todo-{new_slot}${{ENV_DOMAIN_SUFFIX}}.${{INTERNAL_DOMAIN}}`)"
                ),
                "tls": True,
                "priority": 10,
                "sso": "todo-auth",
            },
        ]
    services[new_service_name] = template
    compose_path.write_text(
        yaml.safe_dump(doc, sort_keys=False, width=10**6), encoding="utf-8"
    )


def sync_canary_pin_files(repo_root: Path, version: str, digest: str) -> list[str]:
    """Update Canary pin files across compose, preview compose, and ``slots.yaml``.

    Handles patch bumps to an active minor slot and promotions of a new minor series.
    Returns repository-relative paths modified on disk.
    """
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", digest
    ):
        raise CanaryPinError(f"invalid pin v{version}@{digest}")

    slots_path = repo_root / CANARY_SLOTS_REL
    slots = load_canary_slots(repo_root)
    major, minor, _ = version.split(".")
    slot_id = f"v{major}-{minor}"
    existing = next((s for s in slots if s.slot == slot_id), None)
    updated_slots = _rewrite_slot_manifest(
        slots_path, version, digest, existing_slot=existing
    )
    slots_path.write_text(
        yaml.safe_dump({"slots": updated_slots}, sort_keys=False, width=10**6),
        encoding="utf-8",
    )

    compose_path = repo_root / CANARY_COMPOSE_REL
    preview_rel = "platform/30.todo/preview.compose.yaml"
    preview_path = repo_root / preview_rel
    updated_paths = [CANARY_SLOTS_REL, CANARY_COMPOSE_REL]

    if existing is not None:
        compose_path.write_text(
            rewrite_canary_pin(
                compose_path.read_text(encoding="utf-8"), version, digest
            ),
            encoding="utf-8",
        )
        if existing.primary and preview_path.is_file():
            preview_path.write_text(
                rewrite_canary_pin(
                    preview_path.read_text(encoding="utf-8"), version, digest
                ),
                encoding="utf-8",
            )
            updated_paths.append(preview_rel)
    else:
        old_primary = next(s for s in slots if s.primary)
        _promote_minor_compose_slot(
            compose_path, old_primary=old_primary, version=version, digest=digest
        )
        if preview_path.is_file():
            preview_path.write_text(
                rewrite_canary_pin(
                    preview_path.read_text(encoding="utf-8"), version, digest
                ),
                encoding="utf-8",
            )
            updated_paths.append(preview_rel)

    load_canary_slots(repo_root)
    return updated_paths


_UV_SDK_VERSION_RE = re.compile(
    r'name\s*=\s*"infra2-sdk"\s*(?:\n[^\[]*?)*?(?:version\s*=\s*"(?P<ver>\d+\.\d+\.\d+)"|infra2_sdk-(?P<whl>\d+\.\d+\.\d+)-)',
    re.MULTILINE,
)


def can_retire_canary_slot(
    slot_version: str, lock_texts: dict[str, str]
) -> tuple[bool, tuple[str, ...]]:
    """Return ``(safe_to_retire, referencing_repos)`` across consumer ``uv.lock`` texts.

    A Canary slot minor series ``M.m.*`` is safe to retire only when zero consumer repos
    lock ``infra2-sdk`` in that ``M.m`` minor series (or if it is not the only remaining slot).
    """
    target_minor = _version_tuple(slot_version)[:2]
    users: list[str] = []
    for repo_id, lock_text in sorted(lock_texts.items()):
        for match in _UV_SDK_VERSION_RE.finditer(lock_text):
            locked_ver = match.group("ver") or match.group("whl") or ""
            if locked_ver and _version_tuple(locked_ver)[:2] == target_minor:
                if repo_id not in users:
                    users.append(repo_id)
    return (len(users) == 0, tuple(users))


def retire_canary_slot(repo_root: Path, slot_id: str) -> list[str]:
    """Remove a retired non-primary Canary slot from ``slots.yaml`` and ``compose.yaml``."""
    slots_path = repo_root / CANARY_SLOTS_REL
    compose_path = repo_root / CANARY_COMPOSE_REL
    slots = load_canary_slots(repo_root)
    target = next((s for s in slots if s.slot == slot_id), None)
    if target is None:
        raise CanaryPinError(f"{CANARY_SLOTS_REL} has no slot {slot_id!r}")
    if target.primary:
        raise CanaryPinError(f"cannot retire primary Canary slot {slot_id!r}")
    if len(slots) <= 1:
        raise CanaryPinError(f"cannot retire the only Canary slot {slot_id!r}")

    slots_doc = safe_load_text(yaml, slots_path.read_text(encoding="utf-8")) or {}
    slots_doc["slots"] = [
        entry
        for entry in (slots_doc.get("slots") or [])
        if not (isinstance(entry, dict) and entry.get("slot") == slot_id)
    ]
    slots_path.write_text(
        yaml.safe_dump(slots_doc, sort_keys=False, width=10**6), encoding="utf-8"
    )

    compose_doc = safe_load_text(yaml, compose_path.read_text(encoding="utf-8")) or {}
    services = compose_doc.get("services")
    if isinstance(services, dict):
        services.pop(target.compose_service, None)
    compose_path.write_text(
        yaml.safe_dump(compose_doc, sort_keys=False, width=10**6), encoding="utf-8"
    )

    load_canary_slots(repo_root)
    return [CANARY_SLOTS_REL, CANARY_COMPOSE_REL]


def retire_unused_canary_slots(
    repo_root: Path, lock_texts: Mapping[str, str]
) -> list[str]:
    """Retire every non-primary slot with zero referencing consumers in ``lock_texts``."""
    changed: list[str] = []
    for slot in load_canary_slots(repo_root):
        if slot.primary:
            continue
        safe, _refs = can_retire_canary_slot(slot.version, dict(lock_texts))
        if safe:
            for path in retire_canary_slot(repo_root, slot.slot):
                if path not in changed:
                    changed.append(path)
    return changed


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def in_app_sdk_range(version: str) -> bool:
    """True when ``version`` is inside ``APP_SDK_RANGE``."""
    low, high = APP_SDK_RANGE
    try:
        value = _version_tuple(version)
    except ValueError:
        return False
    return _version_tuple(low) <= value < _version_tuple(high)
