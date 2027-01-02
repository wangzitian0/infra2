"""The environment manifest model of infra2: contract version 2 (#2167).

infra2 reads each application environment manifest with this model. The installed
infra2-sdk version does not decide which manifest infra2 can parse. The model began as
a copy of the contract version 2 ``EnvironmentManifest`` of the infra2-sdk 4.x line (the
same fields, defaults, validators and ``to_dict`` key order). infra2 owns it from here:
it does not follow a later SDK model. ``validate_offline`` reads the shared variable
table of the installed SDK. An entry holds the application facts (``field``, ``env``,
``required``, ``has_default``, ``sensitive``, ``empty_ok``, ``group``, ``description``)
and the supply facts of infra2 (``source``, ``provided_by``, ``composed_from``,
``store_key``, ``scope``, ``ci``, ``injected``, ``aliases``).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Collection, Mapping, Sequence
from importlib.resources import files as _resource_files
from pathlib import Path
from typing import Any, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    field_validator,
    model_validator,
)

from common.core._sdk_wire import require_contract_version

MANIFEST_CONTRACT_VERSION: Final[int] = 2
_RETIRED_ENV_NAMES: Final[frozenset[str]] = frozenset(
    {"app_env", "image_tag", "service_name"}
)
_STORE_BACKED_SOURCES = frozenset({"human", "runtime"})
_COMPOSE_SOURCES = frozenset({"release", "decision"})
_FIELD_SCOPES = frozenset({"env", "project"})
_CI_POLICIES = frozenset({"forbidden", "allowed"})
_PROVIDED_BY_RE = re.compile(
    r"\A[a-z][a-z0-9_]*/[a-z][a-z0-9_-]*:[A-Za-z_][A-Za-z0-9_]*\Z"
)
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ENV_PLACEHOLDER_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_ENV_VAR_RE = re.compile(r"\A[A-Z][A-Z0-9_]*\Z")
_VALID_TIERS = frozenset(
    {"local_dev", "local_test", "github_ci", "preview", "staging", "production"}
)
_DEPLOYED_TIERS = frozenset({"preview", "staging", "production"})
#: The attributes that decide how one variable renders. ``merge`` compares them.
_RENDER_KEYS = (
    "source",
    "provided_by",
    "composed_from",
    "store_key",
    "empty_ok",
    "scope",
    "sensitive",
    "required",
)


class _ContractModel(BaseModel):
    """Strict, frozen base of a versioned contract."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Self:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{cls.__name__} requires a mapping")
        return cls.model_validate(raw)


@functools.cache
def _shared_env_contract() -> dict[str, Any]:
    """The shared variable table of the installed infra2-sdk (``data/shared_env.yaml``)."""
    import yaml

    source = _resource_files("infra2_sdk").joinpath("data/shared_env.yaml")
    data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
        raise ValueError("shared_env.yaml: 'groups' must be a mapping")
    return data


def _check_shared_env(manifest: EnvironmentManifest) -> list[str]:
    """The names of ``manifest`` that disagree with the shared table or use a retired name."""
    canonical_by_lower: dict[str, tuple[str, bool]] = {}
    for entries in _shared_env_contract()["groups"].values():
        for entry in entries:
            canonical = str(entry["name"])
            canonical_by_lower[canonical.lower()] = (
                canonical,
                bool(entry.get("sensitive", False)),
            )

    issues: list[str] = []
    for fld in manifest.fields:
        if fld.env.lower() in _RETIRED_ENV_NAMES:
            issues.append(f"{fld.env}: retired environment variable name")
        if not _ENV_VAR_RE.fullmatch(fld.env):
            issues.append(f"{fld.env}: must be uppercase POSIX identifier")
        matched = canonical_by_lower.get(fld.env.lower())
        if matched is not None:
            canonical, expected_sensitive = matched
            if fld.env != canonical:
                issues.append(f"{fld.env}: use canonical spelling {canonical}")
            if expected_sensitive and not fld.sensitive:
                issues.append(
                    f"{fld.env}: shared variable must be marked sensitive=True"
                )
    return issues


class EnvironmentField(_ContractModel):
    """One environment variable of an application, with the supply facts of infra2."""

    field: str
    env: str
    aliases: tuple[str, ...] = ()
    required: bool = False
    injected: bool = False
    has_default: bool = True
    sensitive: bool = False
    group: str = "Application"
    description: str = ""
    source: Literal["bootstrap", "human", "runtime", "release", "decision", "code"] = (
        "code"
    )
    empty_ok: bool = False
    scope: str = "env"
    provided_by: str = ""
    composed_from: str = ""
    store_key: str = ""
    ci: str = "forbidden"
    required_in: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _check_required_in_type(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "required_in" in data:
            req_in = data["required_in"]
            if isinstance(req_in, str | bytes) or not isinstance(req_in, Sequence):
                raise ValueError("required_in must be a list of environment tier names")
        return data

    def to_dict(self) -> dict[str, Any]:
        dumped = super().to_dict()
        if not self.required_in:
            dumped.pop("required_in", None)
        return dumped

    @model_validator(mode="after")
    def _validate_field(self) -> EnvironmentField:
        if not self.field or not self.env:
            raise ValueError("field and env must be non-empty")
        names = (self.env, *self.aliases)
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate environment alias for {self.field}")
        if self.scope not in _FIELD_SCOPES:
            raise ValueError(
                f"{self.field}: scope must be one of {sorted(_FIELD_SCOPES)}"
            )
        if self.ci not in _CI_POLICIES:
            raise ValueError(f"{self.field}: ci must be one of {sorted(_CI_POLICIES)}")
        if unknown_tiers := sorted(set(self.required_in) - _VALID_TIERS):
            raise ValueError(
                f"{self.field}: unknown tier(s) in required_in: {unknown_tiers}"
            )
        if self.provided_by and not _PROVIDED_BY_RE.match(self.provided_by):
            raise ValueError(
                f"{self.field}: provided_by must look like project/service:KEY"
            )
        if self.required and self.empty_ok:
            raise ValueError(f"{self.field}: a required field cannot be empty_ok")
        if self.store_key and not _IDENT_RE.fullmatch(self.store_key):
            raise ValueError(f"{self.field}: store_key must be an identifier")
        if self.composed_from and not (
            _PLACEHOLDER_RE.search(self.composed_from)
            or _ENV_PLACEHOLDER_RE.search(self.composed_from)
        ):
            raise ValueError(
                f"{self.field}: composed_from needs a {{KEY}} or {{env:NAME}} placeholder"
            )
        return self

    @property
    def store_backed(self) -> bool:
        return self.source in _STORE_BACKED_SOURCES and not self.provided_by

    @property
    def composed_keys(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_PLACEHOLDER_RE.findall(self.composed_from)))

    @property
    def composed_env(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_ENV_PLACEHOLDER_RE.findall(self.composed_from)))


class EnvironmentManifest(_ContractModel):
    """The environment contract of one application or stack, contract version 2."""

    source: str
    fields: tuple[EnvironmentField, ...]

    def to_dict(self) -> dict[str, Any]:
        dumped = super().to_dict()
        dumped["fields"] = [fld.to_dict() for fld in self.fields]
        return dumped

    contract_version: int = MANIFEST_CONTRACT_VERSION

    @field_validator("contract_version", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        return require_contract_version(
            value,
            MANIFEST_CONTRACT_VERSION,
            description="environment manifest version",
        )

    @model_validator(mode="after")
    def _validate_manifest(self) -> EnvironmentManifest:
        if not self.source:
            raise ValueError("source is required")
        owners: dict[str, str] = {}
        for fld in self.fields:
            for env_name in (fld.env, *fld.aliases):
                if (owner := owners.get(env_name)) is not None:
                    raise ValueError(
                        f"environment variable {env_name!r} is shared "
                        f"by {owner!r} and {fld.field!r}"
                    )
                owners[env_name] = fld.field
        return self

    def store_backed(self) -> tuple[EnvironmentField, ...]:
        return tuple(f for f in self.fields if f.store_backed)

    def validate_offline(self) -> list[str]:
        """The contract violations of this manifest. It reads no external system."""
        return [*_check_shared_env(self), *self.supply_errors()]

    def supply_errors(self, *, composed_names: bool = True) -> list[str]:
        """The supply facts that break a supply rule. It reads this manifest only.

        ``composed_names=False`` omits the rule that each ``composed_from`` key is a
        declared variable. One manifest of a stack can compose a variable that another
        manifest of the stack declares, so that rule is for the merged manifest.
        """
        errors: list[str] = []
        declared = {f.env for f in self.fields}
        for f in self.fields:
            settled = f.empty_ok or f.required or f.injected
            if f.store_backed and f.has_default and not settled:
                errors.append(
                    f"{f.env}: {f.source} value must be required, injected or empty_ok"
                )
            if f.source in _COMPOSE_SOURCES and not f.injected:
                errors.append(
                    f"{f.env}: {f.source} value must be injected by the deployment"
                )
            if (
                f.sensitive
                and f.source == "code"
                and not f.provided_by
                and not f.composed_from
            ):
                errors.append(f"{f.env}: a sensitive value cannot be a code default")
            if f.source == "bootstrap":
                errors.append(
                    f"{f.env}: bootstrap values never enter an application manifest"
                )
            provider_key = f.provided_by.split(":", 1)[1] if f.provided_by else ""
            own_key = (
                f.store_key if f.store_key and f.store_backed and not f.empty_ok else ""
            )
            for key in f.composed_keys if composed_names else ():
                if key not in declared and key not in (provider_key, own_key):
                    errors.append(f"{f.env}: composed_from references undeclared {key}")
            for env_ref in f.composed_env:
                if not _ENV_VAR_RE.fullmatch(env_ref):
                    errors.append(
                        f"{f.env}: composed_from env:{env_ref} must be uppercase POSIX"
                    )
        return errors

    @classmethod
    def from_file(cls, path: str | Path) -> EnvironmentManifest:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def merge(
        cls,
        manifests: Sequence[tuple[str, EnvironmentManifest]],
        *,
        source: str,
        exclude: Collection[str] = (),
    ) -> EnvironmentManifest:
        """Merge manifests in order. A variable that renders differently is an error."""
        excluded = set(exclude)
        fields: dict[str, EnvironmentField] = {}
        for label, manifest in manifests:
            for entry in manifest.fields:
                if entry.env in excluded:
                    continue
                existing = fields.get(entry.env)
                if existing is None:
                    fields[entry.env] = entry
                    continue
                for key in _RENDER_KEYS:
                    if getattr(existing, key) != getattr(entry, key):
                        raise ValueError(
                            f"{source}: {entry.env}.{key} declared differently in {label}"
                        )
        return cls(source=source, fields=tuple(fields.values()))


#: The contract version of an application manifest of the SDK 4.15 line. It holds the
#: application facts only; infra2 joins it with the binding of the stack.
APPLICATION_CONTRACT_VERSION: Final[int] = 3
BINDING_VERSION: Final[int] = 1
#: The binding file of a stack. It is next to the stack ``env.manifest.json``.
BINDING_FILE_NAME: Final[str] = "env.binding.json"
#: The application facts of one variable: the keys of a version 3 entry.
APPLICATION_KEYS: Final[tuple[str, ...]] = (
    "field",
    "env",
    "required",
    "has_default",
    "sensitive",
    "empty_ok",
    "group",
    "description",
    "required_in",
)
#: The supply facts of one variable. infra2 owns them for a version 3 manifest.
BINDING_KEYS: Final[tuple[str, ...]] = tuple(
    name for name in EnvironmentField.model_fields if name not in APPLICATION_KEYS
)
#: Infra-owned keys that a version 3 application entry must never declare.
_RESERVED_INFRA_KEYS: Final[frozenset[str]] = frozenset(BINDING_KEYS) | frozenset(
    {"mirror_to_1password"}
)
#: The values of the SDK application fact ``source``: who provides the value (infra2-sdk#680).
#: infra2 takes its own ``source`` from the binding, so it drops these.
_APPLICATION_SOURCES: Final[tuple[str, ...]] = (
    "platform",
    "generated",
    "service",
    "external",
)


class BindingGap(ValueError):
    """A version 3 variable needs a supply that the binding of the stack does not state."""


def _needs_supply(entry: EnvironmentField) -> bool:
    """True when the application needs supply in code defaults or deployed tiers."""
    return (
        entry.required
        or not entry.has_default
        or bool(set(entry.required_in) & _DEPLOYED_TIERS)
    )


def binding_of(manifest: EnvironmentManifest) -> dict[str, dict[str, Any]]:
    """The supply facts of ``manifest`` that differ from the defaults, by variable name.

    A variable that is required or has no default always gets an entry. An empty entry
    states that the compose file of the stack supplies the value.
    """
    defaults = EnvironmentField(field="x", env="X").to_dict()
    binding: dict[str, dict[str, Any]] = {}
    for entry in manifest.fields:
        dumped = entry.to_dict()
        facts = {
            key: dumped[key] for key in BINDING_KEYS if dumped[key] != defaults[key]
        }
        if facts or _needs_supply(entry):
            binding[entry.env] = facts
    return dict(sorted(binding.items()))


def render_binding(binding: Mapping[str, Mapping[str, Any]]) -> str:
    """The committed text of a binding file (``env.binding.json``)."""
    document = {"binding_version": BINDING_VERSION, "fields": binding}
    return json.dumps(document, indent=2) + "\n"


def _check_binding_entry(env: str, facts: Any) -> None:
    """Reject an entry that holds a key, a type or a value that is not a supply fact."""
    if not isinstance(facts, Mapping):
        raise ValueError(f"environment binding of {env} must be an object")
    if unknown := sorted(set(facts) - set(BINDING_KEYS)):
        raise ValueError(f"environment binding of {env} has unknown key(s): {unknown}")
    for key, value in facts.items():
        if key == "injected":
            valid = isinstance(value, bool)
        elif key == "aliases":
            valid = isinstance(value, list | tuple) and all(
                isinstance(alias, str) for alias in value
            )
        else:
            valid = isinstance(value, str)
        if not valid:
            raise ValueError(
                f"environment binding of {env}: {key!r} has the wrong type"
            )
    try:
        EnvironmentField(field=env, env=env, **facts)
    except ValidationError as exc:
        raise ValueError(
            f"environment binding of {env}: {exc.errors()[0]['msg']}"
        ) from None


def parse_binding(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate the binding document of one stack. Return the supply facts by variable name."""
    if not isinstance(raw, Mapping):
        raise ValueError("environment binding must be a JSON object")
    if unknown := sorted(set(raw) - {"binding_version", "fields"}):
        raise ValueError(f"unknown environment binding key(s): {unknown}")
    version = raw.get("binding_version")
    if type(version) is not int or version != BINDING_VERSION:
        raise ValueError(f"unsupported environment binding version {version!r}")
    fields = raw.get("fields")
    if not isinstance(fields, Mapping):
        raise ValueError("environment binding 'fields' must be an object")
    binding: dict[str, dict[str, Any]] = {}
    for env, facts in fields.items():
        if not isinstance(env, str) or not _IDENT_RE.fullmatch(env):
            raise ValueError(f"environment binding names an invalid variable {env!r}")
        _check_binding_entry(env, facts)
        binding[env] = dict(facts)
    return binding


def load_binding(text: str | bytes, *, label: str) -> dict[str, dict[str, Any]]:
    """Parse the text of a binding file. ``label`` names the file in an error."""
    try:
        return parse_binding(json.loads(text))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{label} is not an environment binding: {exc}") from None


def bind_application_manifest(
    raw: Mapping[str, Any], binding: Mapping[str, Mapping[str, Any]]
) -> EnvironmentManifest:
    """Join a contract version 3 application manifest with the infra2 binding.

    The application manifest states which variables the application reads. The binding
    states how infra2 supplies each one. The result is the infra2 model. A variable
    with no entry gets the default of the application. ``BindingGap`` is raised when a
    variable that is required or has no default has no entry, and when the joined
    manifest breaks a supply rule of one variable (``supply_errors``): for example, a
    secret whose only source is a code default. The shared variable rules of
    ``validate_offline`` are not applied here.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("environment manifest must be a JSON object")
    if unknown := sorted(set(raw) - {"contract_version", "source", "fields"}):
        raise ValueError(f"unknown environment manifest key(s): {unknown}")
    require_contract_version(
        raw.get("contract_version"),
        APPLICATION_CONTRACT_VERSION,
        description="application environment manifest version",
    )
    entries = raw.get("fields")
    if not isinstance(entries, list | tuple):
        raise ValueError("environment manifest 'fields' must be a list")
    joined: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("an environment manifest entry must be an object")
        declared = set(entry) & _RESERVED_INFRA_KEYS
        if entry.get("source") in _APPLICATION_SOURCES:
            declared.discard("source")
        if reserved := sorted(declared):
            raise ValueError(
                f"version 3 entry {entry.get('env')!r} has key(s) that infra2 owns: "
                f"{reserved}"
            )
        if "preview_exclude" in entry and not isinstance(
            entry["preview_exclude"], bool
        ):
            raise ValueError(
                f"version 3 entry {entry.get('env')!r}: 'preview_exclude' must be a bool"
            )
        env = str(entry.get("env"))
        facts: Mapping[str, Any] = {}
        if env in binding:
            facts = binding[env]
            _check_binding_entry(env, facts)
        app_entry = {
            key: value for key, value in entry.items() if key in APPLICATION_KEYS
        }
        joined.append({**app_entry, **facts})
    manifest = EnvironmentManifest.from_dict(
        {"source": raw.get("source", ""), "fields": joined}
    )
    problems = [
        f"{entry.env}: is required or has no default, and has no entry"
        for entry in manifest.fields
        if _needs_supply(entry) and entry.env not in binding
    ]
    # The stack check (``secrets_render``) applies the composed names rule to the merge.
    problems += manifest.supply_errors(composed_names=False)
    if problems:
        raise BindingGap(
            f"the version 3 manifest and the binding do not agree: {'; '.join(problems)}. "
            f"Edit {BINDING_FILE_NAME} of the stack"
        )
    return manifest


def is_application_manifest(body: str | bytes) -> bool:
    """True when ``body`` is JSON of an environment manifest of contract version 3."""
    try:
        raw = json.loads(body)
    except (ValueError, TypeError):
        return False
    return (
        isinstance(raw, Mapping)
        and type(raw.get("contract_version")) is int
        and raw["contract_version"] == APPLICATION_CONTRACT_VERSION
    )


def assert_env(
    manifest: EnvironmentManifest | str | Path,
    environ: Mapping[str, str] | None = None,
    *,
    require_injected: bool = False,
) -> None:
    """Fail closed when ``environ`` misses required or injected contract v2 variables."""
    if isinstance(manifest, EnvironmentManifest):
        loaded = manifest
        label = loaded.source
    else:
        path = Path(manifest)
        if not path.is_file():
            raise RuntimeError(f"environment manifest {path} is missing")
        loaded = EnvironmentManifest.from_file(path)
        label = str(path)
    import os as _os

    env = _os.environ if environ is None else environ
    missing = [
        fld.env
        for fld in loaded.fields
        if (fld.required or (require_injected and fld.injected))
        and not (
            isinstance(val := env.get(fld.env), str) and (fld.empty_ok or val.strip())
        )
    ]
    if missing:
        names = ", ".join(sorted(missing))
        raise RuntimeError(f"{label}: missing {len(missing)} variable(s): {names}")


__all__ = [
    "APPLICATION_CONTRACT_VERSION",
    "APPLICATION_KEYS",
    "BINDING_FILE_NAME",
    "BINDING_KEYS",
    "BINDING_VERSION",
    "MANIFEST_CONTRACT_VERSION",
    "BindingGap",
    "EnvironmentField",
    "EnvironmentManifest",
    "assert_env",
    "bind_application_manifest",
    "binding_of",
    "is_application_manifest",
    "load_binding",
    "parse_binding",
    "render_binding",
]
