"""infra2 reads an App manifest of contract version 3 with the binding of the stack (#2167).

A version 2 manifest (SDK 4.14 line) states the supply facts of each variable. A version 3
manifest (SDK 4.15 line) states the application facts only, and ``env.binding.json`` of
the stack states the supply facts. Both must give the same infra2 model and the same
Vault files.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.core._sdk_wire import parse_env_manifest_dict
from common.core.constants import REPO_ROOT
from common.deploy import app_manifest_sync as sync
from common.deploy.app_contract import (
    APP_UPSTREAM_MANIFESTS,
    service_binding_path,
    service_stack_manifest,
    verify_app_manifests,
)
from common.security.backends import render_agent_policy, render_agent_template
from common.security.manifest_model import (
    APPLICATION_KEYS,
    BINDING_KEYS,
    EnvironmentManifest,
    bind_application_manifest,
    binding_of,
    is_application_manifest,
    parse_binding,
    render_binding,
)

PROJECTED = sync.projected_services()
SHA = "a" * 40


def _version_3(copy: dict[str, object]) -> dict[str, object]:
    """The application manifest that an App of the 4.15 line publishes for ``copy``."""
    return {
        "contract_version": 3,
        "source": copy["source"],
        "fields": [
            {key: entry[key] for key in APPLICATION_KEYS} for entry in copy["fields"]
        ],
    }


def _copy(service) -> dict[str, object]:
    return json.loads((REPO_ROOT / service.manifests[0]).read_text(encoding="utf-8"))


def test_the_two_key_sets_are_the_16_fields_of_an_entry() -> None:
    assert len(PROJECTED) >= 3
    assert len(APPLICATION_KEYS) == 8
    assert BINDING_KEYS == (
        "aliases",
        "injected",
        "source",
        "scope",
        "provided_by",
        "composed_from",
        "store_key",
        "ci",
    )


@pytest.mark.parametrize("service", PROJECTED, ids=lambda s: s.id)
def test_the_committed_binding_is_the_projection_of_the_copy(service) -> None:
    """The Apps publish version 2 today, so each binding file follows its copy."""
    manifest = EnvironmentManifest.from_dict(_copy(service))
    committed = (REPO_ROOT / sync.binding_path(service)).read_text(encoding="utf-8")
    assert committed == render_binding(binding_of(manifest))
    assert parse_binding(json.loads(committed)) == binding_of(manifest)
    assert binding_of(manifest), f"{service.id} binds no variable"


@pytest.mark.parametrize("service", PROJECTED, ids=lambda s: s.id)
def test_version_3_with_the_binding_gives_the_same_model_and_vault_files(
    service,
) -> None:
    copy = _copy(service)
    from_version_2 = parse_env_manifest_dict(copy)
    binding = parse_binding(
        json.loads((REPO_ROOT / sync.binding_path(service)).read_text(encoding="utf-8"))
    )
    from_version_3 = parse_env_manifest_dict(_version_3(copy), binding=binding)

    assert from_version_3 == from_version_2
    assert from_version_3.to_dict() == from_version_2.to_dict()
    names = {"project": service.project, "service": service.service}
    template = render_agent_template(from_version_2, **names)
    assert "{{" in template
    assert render_agent_template(from_version_3, **names) == template
    assert render_agent_policy(from_version_3, **names) == render_agent_policy(
        from_version_2, **names
    )


def test_a_version_3_manifest_needs_the_binding() -> None:
    raw = {
        "contract_version": 3,
        "source": "app",
        "fields": [{"field": "a", "env": "A", "required": True, "has_default": False}],
    }
    with pytest.raises(ValueError, match="needs the infra2 binding of its stack"):
        parse_env_manifest_dict(raw)

    plain = parse_env_manifest_dict(raw, binding={"A": {}})
    assert [(f.env, f.source, f.required) for f in plain.fields] == [
        ("A", "code", True)
    ]

    bound = parse_env_manifest_dict(
        raw, binding={"A": {"source": "human", "store_key": "a_key"}}
    )
    assert [(f.source, f.store_key, f.store_backed) for f in bound.fields] == [
        ("human", "a_key", True)
    ]
    assert is_application_manifest(json.dumps(raw))
    assert not is_application_manifest(json.dumps({**raw, "contract_version": 2}))
    assert not is_application_manifest("not json")


@pytest.mark.parametrize(
    ("raw", "binding", "message"),
    [
        (
            {
                "contract_version": 3,
                "source": "app",
                "fields": [{"field": "a", "env": "A", "source": "human"}],
            },
            {},
            "key\\(s\\) that infra2 owns or does not know: \\['source'\\]",
        ),
        (
            {"contract_version": 3, "source": "app", "fields": [], "extra": 1},
            {},
            "unknown environment manifest key\\(s\\): \\['extra'\\]",
        ),
        (
            {"contract_version": 3, "source": "app", "fields": "x"},
            {},
            "'fields' must be a list",
        ),
        (
            {"contract_version": 4, "source": "app", "fields": []},
            {},
            "unsupported application environment manifest version 4",
        ),
        (
            {
                "contract_version": 3,
                "source": "app",
                "fields": [{"field": "a", "env": "A"}],
            },
            {"A": {"scope": "zzz"}},
            "scope must be one of",
        ),
    ],
)
def test_an_invalid_version_3_manifest_or_binding_value_is_rejected(
    raw: dict[str, object], binding: dict[str, dict[str, object]], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        bind_application_manifest(raw, binding)


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "must be a JSON object"),
        (
            {"binding_version": 2, "fields": {}},
            "unsupported environment binding version 2",
        ),
        (
            {"binding_version": True, "fields": {}},
            "unsupported environment binding version",
        ),
        ({"fields": {}}, "unsupported environment binding version None"),
        ({"binding_version": 1, "fields": []}, "'fields' must be an object"),
        (
            {"binding_version": 1, "fields": {}, "x": 1},
            "unknown environment binding key",
        ),
        ({"binding_version": 1, "fields": {"a b": {}}}, "invalid variable 'a b'"),
        ({"binding_version": 1, "fields": {"A": []}}, "binding of A must be an object"),
        (
            {"binding_version": 1, "fields": {"A": {"required": True}}},
            "binding of A has unknown key\\(s\\): \\['required'\\]",
        ),
    ],
)
def test_an_invalid_binding_document_is_rejected(
    document: object, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_binding(document)


def test_a_variable_that_the_application_cannot_default_needs_an_entry() -> None:
    """Without an entry, no source supplies the value: the join fails before a deploy."""

    def raw(**facts: object) -> dict[str, object]:
        return {
            "contract_version": 3,
            "source": "app",
            "fields": [
                {"field": "a", "env": "A"},
                {"field": "b", "env": "B", **facts},
            ],
        }

    message = (
        r"version 3 variable\(s\) \['B'\] are required or have no default: "
        "add an entry for each to env.binding.json of the stack"
    )
    for facts in ({"required": True}, {"has_default": False}):
        with pytest.raises(ValueError, match=message):
            bind_application_manifest(raw(**facts), {})
        with pytest.raises(ValueError, match=message):
            bind_application_manifest(raw(**facts), {"A": {"source": "human"}})
        # An empty entry states that the compose file supplies the value.
        joined = bind_application_manifest(raw(**facts), {"B": {}})
        assert [(f.env, f.source) for f in joined.fields] == [
            ("A", "code"),
            ("B", "code"),
        ]
        assert binding_of(joined) == {"B": {}}
        assert bind_application_manifest(raw(**facts), binding_of(joined)) == joined

    optional = bind_application_manifest(raw(), {})
    assert binding_of(optional) == {}


# --- app_manifest_sync: the projection of a version 3 App release ----------------------

_APP_V2 = {
    "contract_version": 2,
    "source": "apps/backend",
    "fields": [
        {
            "field": "secret_key",
            "env": "SECRET_KEY",
            "required": True,
            "has_default": False,
            "sensitive": True,
            "source": "runtime",
        },
        {"field": "llm_small_model", "env": "LLM_SMALL_MODEL", "description": "small"},
    ],
}
_FRONTEND_V2 = {
    "contract_version": 2,
    "source": "apps/frontend",
    "fields": [
        {
            "field": "next_public_git_sha",
            "env": "NEXT_PUBLIC_GIT_SHA",
            "injected": True,
            "source": "release",
        }
    ],
}


def _to_version_3(manifest: dict[str, object]) -> dict[str, object]:
    return {
        "contract_version": 3,
        "source": manifest["source"],
        "fields": [
            {key: value for key, value in entry.items() if key in APPLICATION_KEYS}
            for entry in manifest["fields"]
        ],
    }


def _app_fetcher(backend: dict[str, object], frontend: dict[str, object]):
    bodies = {
        "common/runtime/required-env.generated.json": json.dumps(backend).encode(),
        "apps/frontend/required-env.manifest.json": json.dumps(frontend).encode(),
    }

    def fetch(url: str) -> bytes:
        for path, body in bodies.items():
            if url.endswith("/" + path):
                return body
        raise SystemExit(f"fetching {url} failed: HTTP Error 404")

    return fetch


def _finance_report():
    return next(s for s in PROJECTED if s.id == "finance_report/app")


def test_the_projection_of_a_version_3_release_joins_the_binding(
    tmp_path: Path,
) -> None:
    service = _finance_report()
    version_2 = _app_fetcher(_APP_V2, _FRONTEND_V2)
    version_3 = _app_fetcher(_to_version_3(_APP_V2), _to_version_3(_FRONTEND_V2))
    expected = sync.project(service, SHA, fetcher=version_2, root=tmp_path)

    (tmp_path / service.directory).mkdir(parents=True)
    with pytest.raises(ValueError, match="env.binding.json is missing"):
        sync.project(service, SHA, fetcher=version_3, root=tmp_path)

    binding_file = tmp_path / sync.binding_path(service)
    binding_file.write_text(render_binding(binding_of(expected)), encoding="utf-8")
    assert sync.project(service, SHA, fetcher=version_3, root=tmp_path) == expected

    # A mixed release: the backend publishes version 3, the frontend stays on version 2.
    mixed = _app_fetcher(_to_version_3(_APP_V2), _FRONTEND_V2)
    assert sync.project(service, SHA, fetcher=mixed, root=tmp_path) == expected


def test_write_and_check_leave_a_binding_that_infra2_owns(tmp_path: Path) -> None:
    service = _finance_report()
    version_3 = _app_fetcher(_to_version_3(_APP_V2), _to_version_3(_FRONTEND_V2))
    (tmp_path / service.directory).mkdir(parents=True)
    binding_file = tmp_path / sync.binding_path(service)
    owned = {
        "binding_version": 1,
        "fields": {
            "NEXT_PUBLIC_GIT_SHA": {"injected": True, "source": "release"},
            "OLD_NAME": {"source": "human"},
            "SECRET_KEY": {"source": "runtime"},
        },
    }
    text = json.dumps(owned, indent=2) + "\n"
    binding_file.write_text(text, encoding="utf-8")
    refs = {"finance_report/app": SHA}

    changed = sync.write_copies(
        refs, root=tmp_path, services=(service,), fetcher=version_3
    )
    assert sync.binding_path(service) not in changed
    assert binding_file.read_text(encoding="utf-8") == text

    problems = sync.check(refs, root=tmp_path, services=(service,), fetcher=version_3)
    assert problems == [
        f"{sync.binding_path(service)} names variables that the App release {SHA} "
        "does not declare: OLD_NAME"
    ]


# --- verify_app_manifests: the release path -------------------------------------------


def _release_fetcher(*, version: int):
    def fetch(url: str) -> bytes:
        for entries in APP_UPSTREAM_MANIFESTS.values():
            for service_id, path in entries:
                if url.endswith("/" + path):
                    copy = json.loads(
                        (REPO_ROOT / service_stack_manifest(service_id)).read_text(
                            encoding="utf-8"
                        )
                    )
                    return json.dumps(
                        copy if version == 2 else _version_3(copy)
                    ).encode()
        raise SystemExit(f"404 {url}")

    return fetch


def _reader(*, without_binding: bool = False):
    def read(ref: str, path: str) -> str:
        if without_binding and path.endswith("env.binding.json"):
            raise ValueError(f"infra2 release {ref} has no {path}")
        return (REPO_ROOT / path).read_text(encoding="utf-8")

    return read


@pytest.mark.parametrize("service_id", ["finance_report/app", "truealpha/app"])
def test_the_release_check_renders_the_same_templates_for_both_versions(
    service_id: str,
) -> None:
    def verify(version: int, **reader_options: bool) -> dict[str, str]:
        return verify_app_manifests(
            service_id,
            source_sha=SHA,
            deploy_type="staging",
            iac_ref="main",
            manifest_fetcher=_release_fetcher(version=version),
            contract_reader=_reader(**reader_options),
        )

    from_version_2 = verify(2, without_binding=True)
    assert from_version_2, "the release check rendered no template"
    assert all("{{" in template for template in from_version_2.values())
    assert verify(3) == from_version_2

    binding_path = service_binding_path(next(iter(from_version_2)))
    with pytest.raises(ValueError, match=binding_path):
        verify(3, without_binding=True)
