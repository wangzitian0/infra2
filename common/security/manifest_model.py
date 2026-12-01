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
import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from importlib.resources import files as _resource_files
from pathlib import Path
from typing import Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from common.core._sdk_wire import canonical_sha256, require_contract_version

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
        errors: list[str] = _check_shared_env(self)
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
            for key in f.composed_keys:
                if key not in declared and key not in (provider_key, own_key):
                    errors.append(f"{f.env}: composed_from references undeclared {key}")
            for env_ref in f.composed_env:
                if not _ENV_VAR_RE.fullmatch(env_ref):
                    errors.append(
                        f"{f.env}: composed_from env:{env_ref} must be uppercase POSIX"
                    )
        return errors

    def fingerprint(self, environ: Mapping[str, str]) -> str:
        """A SHA-256 over the values of the declared variables in ``environ``."""
        lines: list[str] = []
        for f in sorted(self.fields, key=lambda item: item.env):
            raw = environ.get(f.env)
            if isinstance(raw, str) and raw.strip():
                val = raw if f.sensitive else raw.strip()
                lines.append(f"{f.env}={hashlib.sha256(val.encode()).hexdigest()}")
        return canonical_sha256(lines)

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


__all__ = ["MANIFEST_CONTRACT_VERSION", "EnvironmentField", "EnvironmentManifest"]
