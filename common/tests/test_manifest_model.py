"""The infra2 environment manifest model: contract version 2 (#2167).

infra2 reads each application manifest with ``common.security.manifest_model``. These
tests state the contract of that model. They use no class of the installed infra2-sdk.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from common.core._sdk_wire import parse_env_manifest_dict
from common.core.constants import REPO_ROOT
from common.deploy import app_manifest_sync
from common.security.manifest_model import (
    MANIFEST_CONTRACT_VERSION,
    EnvironmentField,
    EnvironmentManifest,
)
from common.security.registry import SERVICES

COPIES = sorted(
    {REPO_ROOT / path for service in SERVICES for path in service.manifests}
)
PROJECTED = sorted(
    REPO_ROOT / service.manifests[0]
    for service in app_manifest_sync.projected_services()
)


def _manifest(*fields: dict[str, object], **extra: object) -> dict[str, object]:
    return {"source": "test", "fields": list(fields), **extra}


def test_the_registry_names_committed_copies() -> None:
    assert len(COPIES) >= 10
    assert len(PROJECTED) >= 3
    assert set(PROJECTED) <= set(COPIES)


@pytest.mark.parametrize("path", COPIES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_each_committed_copy_parses_and_is_stable(path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    manifest = parse_env_manifest_dict(raw)
    assert isinstance(manifest, EnvironmentManifest)
    assert manifest.contract_version == MANIFEST_CONTRACT_VERSION == 2
    assert manifest.fields, f"{path} declares no field"
    again = EnvironmentManifest.from_dict(manifest.to_dict())
    assert again == manifest
    assert again.to_dict() == manifest.to_dict()


@pytest.mark.parametrize("path", PROJECTED, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_a_projected_copy_renders_byte_equal(path: Path) -> None:
    """``app_manifest_sync.render`` wrote these files. The model must write them again."""
    text = path.read_text(encoding="utf-8")
    manifest = EnvironmentManifest.from_dict(json.loads(text))
    assert app_manifest_sync.render(manifest) == text


def test_the_entry_has_the_canonical_fields_in_order() -> None:
    expected_fields = [
        "field",
        "env",
        "aliases",
        "required",
        "injected",
        "has_default",
        "sensitive",
        "group",
        "description",
        "source",
        "empty_ok",
        "scope",
        "provided_by",
        "composed_from",
        "store_key",
        "ci",
    ]
    actual_fields = list(EnvironmentField.model_fields)
    # Canonical fields appear in order without locking out future non-breaking fields.
    positions = [actual_fields.index(name) for name in expected_fields]
    assert positions == sorted(positions)
    entry = EnvironmentField(field="a", env="A")
    dumped = entry.to_dict()
    expected_defaults = {
        "field": "a",
        "env": "A",
        "aliases": [],
        "required": False,
        "injected": False,
        "has_default": True,
        "sensitive": False,
        "group": "Application",
        "description": "",
        "source": "code",
        "empty_ok": False,
        "scope": "env",
        "provided_by": "",
        "composed_from": "",
        "store_key": "",
        "ci": "forbidden",
    }
    for key, val in expected_defaults.items():
        assert dumped[key] == val


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_manifest(contract_version=3), "unsupported environment manifest version 3"),
        (_manifest(contract_version=True), "contract_version must be an integer"),
        ({"source": "", "fields": []}, "source is required"),
        (_manifest({"field": "a", "env": "A", "scope": "zzz"}), "scope must be one of"),
        (
            _manifest({"field": "a", "env": "A", "provided_by": "bad"}),
            "provided_by must look like project/service:KEY",
        ),
        (
            _manifest({"field": "a", "env": "A", "required": True, "empty_ok": True}),
            "a required field cannot be empty_ok",
        ),
        (
            _manifest({"field": "a", "env": "A", "composed_from": "plain"}),
            "composed_from needs a {KEY} or {env:NAME} placeholder",
        ),
        (
            _manifest({"field": "a", "env": "A", "store_key": "1bad"}),
            "store_key must be an identifier",
        ),
        (_manifest({"field": "a", "env": "A", "ci": "maybe"}), "ci must be one of"),
        (
            _manifest({"field": "a", "env": "A", "aliases": ["A"]}),
            "duplicate environment alias",
        ),
        (
            _manifest({"field": "a", "env": "A"}, {"field": "b", "env": "A"}),
            "environment variable 'A' is shared by 'a' and 'b'",
        ),
        (_manifest({"field": "a", "env": "A", "unknown": 1}), "Extra inputs"),
    ],
)
def test_an_invalid_manifest_is_rejected(raw: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message.replace("{", r"\{")):
        EnvironmentManifest.from_dict(raw)


def test_the_supply_properties_of_an_entry() -> None:
    human = EnvironmentField(field="a", env="A", source="human")
    provided = EnvironmentField(
        field="b", env="B", source="runtime", provided_by="platform/postgres:PASSWORD"
    )
    composed = EnvironmentField(
        field="c", env="C", composed_from="postgres://{USER}:{PASSWORD}@{env:DB_HOST}/x"
    )
    code = EnvironmentField(field="d", env="D")
    assert [f.store_backed for f in (human, provided, composed, code)] == [
        True,
        False,
        False,
        False,
    ]
    assert composed.composed_keys == ("USER", "PASSWORD")
    assert composed.composed_env == ("DB_HOST",)
    manifest = EnvironmentManifest(
        source="test", fields=(human, provided, composed, code)
    )
    assert [f.env for f in manifest.store_backed()] == ["A"]


def test_validate_offline_names_each_supply_violation() -> None:
    manifest = EnvironmentManifest.from_dict(
        _manifest(
            {"field": "a", "env": "A_TOKEN", "source": "human"},
            {"field": "b", "env": "B_TAG", "source": "release"},
            {"field": "c", "env": "C_SECRET", "sensitive": True},
            {"field": "d", "env": "D_ROOT", "source": "bootstrap"},
            {"field": "e", "env": "E_URL", "composed_from": "x://{MISSING}"},
            {"field": "f", "env": "app_env"},
        )
    )
    assert manifest.validate_offline() == [
        "app_env: retired environment variable name",
        "app_env: must be uppercase POSIX identifier",
        "A_TOKEN: human value must be required, injected or empty_ok",
        "B_TAG: release value must be injected by the deployment",
        "C_SECRET: a sensitive value cannot be a code default",
        "D_ROOT: bootstrap values never enter an application manifest",
        "E_URL: composed_from references undeclared MISSING",
    ]


def test_merge_keeps_the_first_entry_and_rejects_a_render_difference() -> None:
    first = EnvironmentManifest.from_dict(
        _manifest({"field": "a", "env": "A", "source": "human", "required": True})
    )
    same = EnvironmentManifest.from_dict(
        _manifest(
            {
                "field": "a",
                "env": "A",
                "source": "human",
                "required": True,
                "description": "another text",
            },
            {"field": "b", "env": "B"},
        )
    )
    merged = EnvironmentManifest.merge(
        [("one", first), ("two", same)], source="stack", exclude={"B"}
    )
    assert merged.source == "stack"
    assert [f.env for f in merged.fields] == ["A"]
    assert merged.fields[0].description == ""

    other = EnvironmentManifest.from_dict(
        _manifest({"field": "a", "env": "A", "source": "runtime", "required": True})
    )
    with pytest.raises(ValueError, match="stack: A.source declared differently in two"):
        EnvironmentManifest.merge([("one", first), ("two", other)], source="stack")


def test_the_fingerprint_follows_the_declared_values_only() -> None:
    manifest = EnvironmentManifest.from_dict(
        _manifest(
            {"field": "a", "env": "A"},
            {
                "field": "s",
                "env": "S",
                "sensitive": True,
                "source": "human",
                "required": True,
            },
        )
    )
    base = manifest.fingerprint({"A": "1", "S": "x"})
    assert base == manifest.fingerprint({"A": " 1 ", "S": "x", "OTHER": "ignored"})
    assert base != manifest.fingerprint({"A": "2", "S": "x"})
    assert base != manifest.fingerprint({"A": "1", "S": " x"})


def test_the_model_is_frozen() -> None:
    entry = EnvironmentField(field="a", env="A")
    with pytest.raises(ValidationError):
        entry.env = "B"  # type: ignore[misc]
