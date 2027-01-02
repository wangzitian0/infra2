"""infra2 reads an App manifest of contract version 3 with the binding of the stack (#2167).

A version 2 manifest (SDK 4.14 line) states the supply facts of each variable. A version 3
manifest (SDK 4.15 line) states the application facts only, and ``env.binding.json`` of
the stack states the supply facts. Both must give the same infra2 model and the same
Vault files.
"""

from __future__ import annotations

import json
from collections.abc import Callable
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
from common.security.default_bindings import effective_binding, minimal_binding
from common.security.manifest_model import (
    APPLICATION_KEYS,
    BINDING_KEYS,
    BindingGap,
    EnvironmentManifest,
    bind_application_manifest,
    binding_of,
    is_application_manifest,
    load_binding,
    parse_binding,
    render_binding,
)

PROJECTED = sync.projected_services()
SHA = "a" * 40
#: An infra2 release that is not ``main``: a read at another ref is then visible.
IAC_REF = "v9.9.9"

#: The text that the SDK of the 4.15 line writes for a model of two fields:
#: ``EnvironmentManifest.from_model(Settings, source="apps/backend").to_json()``.
_SDK_MANIFEST = """{
  "contract_version": 3,
  "fields": [
    {
      "description": "PostgreSQL URL.",
      "empty_ok": false,
      "env": "DATABASE_URL",
      "field": "database_url",
      "group": "postgres",
      "has_default": false,
      "required": true,
      "sensitive": true
    },
    {
      "description": "Log level.",
      "empty_ok": false,
      "env": "LOG_LEVEL",
      "field": "log_level",
      "group": "Application",
      "has_default": true,
      "required": false,
      "sensitive": false
    }
  ],
  "source": "apps/backend"
}"""


def _version_3(copy: dict[str, object]) -> dict[str, object]:
    """The application manifest that an App of the 4.15 line publishes for ``copy``."""
    return {
        "contract_version": 3,
        "source": copy["source"],
        "fields": [
            {key: entry[key] for key in APPLICATION_KEYS if key in entry}
            for entry in copy["fields"]
        ],
    }


def _copy(service) -> dict[str, object]:
    return json.loads((REPO_ROOT / service.manifests[0]).read_text(encoding="utf-8"))


def test_the_two_key_sets_partition_the_entry_fields() -> None:
    assert len(PROJECTED) >= 3
    assert {
        "field",
        "env",
        "required",
        "has_default",
        "sensitive",
        "empty_ok",
        "group",
        "description",
    } <= set(APPLICATION_KEYS)
    assert set(APPLICATION_KEYS).isdisjoint(BINDING_KEYS)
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
    raw_copy = _copy(service)
    manifest = EnvironmentManifest.from_dict(raw_copy)
    full_binding = binding_of(manifest)
    expected_minimal = minimal_binding(service.id, full_binding, manifest=raw_copy)
    committed = (REPO_ROOT / sync.binding_path(service)).read_text(encoding="utf-8")
    loaded = load_binding(committed, label=service.id)
    assert committed == render_binding(dict(sorted(loaded.items())))
    # An entry of a variable that the copy does not declare stays (#2387): lead-ahead,
    # or a release dropped it and a revert to the older release must still bind it.
    declared = {field.env for field in manifest.fields}
    assert {k: v for k, v in loaded.items() if k in declared} == expected_minimal
    merged = effective_binding(service.id, loaded, manifest=raw_copy)
    assert all(merged[k] == v for k, v in full_binding.items())
    assert full_binding, f"{service.id} binds no variable"


@pytest.mark.parametrize("service", PROJECTED, ids=lambda s: s.id)
def test_version_3_with_the_binding_gives_the_same_model_and_vault_files(
    service,
) -> None:
    copy = _copy(service)
    from_version_2 = parse_env_manifest_dict(copy)
    v3_raw = _version_3(copy)
    binding = effective_binding(
        service.id,
        load_binding(
            (REPO_ROOT / sync.binding_path(service)).read_text(encoding="utf-8"),
            label=service.id,
        ),
        manifest=v3_raw,
    )
    from_version_3 = parse_env_manifest_dict(v3_raw, binding=binding)

    assert from_version_3 == from_version_2
    assert from_version_3.to_dict() == from_version_2.to_dict()
    names = {"project": service.project, "service": service.service}
    template = render_agent_template(from_version_2, **names)
    assert "{{" in template
    assert render_agent_template(from_version_3, **names) == template
    assert render_agent_policy(from_version_3, **names) == render_agent_policy(
        from_version_2, **names
    )


def test_a_manifest_that_the_sdk_writes_joins_with_the_binding() -> None:
    raw = json.loads(_SDK_MANIFEST)
    assert is_application_manifest(_SDK_MANIFEST)
    assert sorted(raw) == ["contract_version", "fields", "source"]
    assert all(
        (set(APPLICATION_KEYS) - {"required_in"}) <= set(entry)
        for entry in raw["fields"]
    )

    binding = {"DATABASE_URL": {"source": "runtime", "store_key": "database_url"}}
    joined = parse_env_manifest_dict(raw, binding=binding)
    assert joined.source == "apps/backend"
    assert [
        (f.env, f.source, f.store_key, f.required, f.sensitive, f.group)
        for f in joined.fields
    ] == [
        ("DATABASE_URL", "runtime", "database_url", True, True, "postgres"),
        ("LOG_LEVEL", "code", "", False, False, "Application"),
    ]
    assert binding_of(joined) == binding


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
    assert not is_application_manifest(None)  # type: ignore[arg-type]


def _one(**entry: object) -> dict[str, object]:
    return {
        "contract_version": 3,
        "source": "app",
        "fields": [{"field": "a", "env": "A", **entry}],
    }


@pytest.mark.parametrize(
    ("raw", "binding", "message"),
    [
        (
            _one(source="human"),
            {},
            "key\\(s\\) that infra2 owns: \\['source'\\]",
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
        (_one(), {"A": {"scope": "zzz"}}, "binding of A: .*scope must be one of"),
        # A binding entry cannot change an application fact.
        (
            _one(required=True, has_default=False),
            {"A": {"required": False, "has_default": True}},
            "binding of A has unknown key\\(s\\): \\['has_default', 'required'\\]",
        ),
        (_one(), {"A": {"injected": "yes"}}, "binding of A: 'injected' has the wrong"),
        (_one(), {"A": []}, "binding of A must be an object"),
    ],
)
def test_an_invalid_version_3_manifest_or_binding_value_is_rejected(
    raw: dict[str, object], binding: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        bind_application_manifest(raw, binding)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "must be a JSON object"),
        (
            {"binding_version": 1, "fields": {}, "other": 1},
            "unknown environment binding key\\(s\\): \\['other'\\]",
        ),
        (
            {"binding_version": 2, "fields": {}},
            "unsupported environment binding version 2",
        ),
        ({"fields": {}}, "unsupported environment binding version None"),
        ({"binding_version": 1, "fields": []}, "'fields' must be an object"),
        (
            {"binding_version": True, "fields": {}},
            "unsupported environment binding version True",
        ),
        ({"binding_version": 1, "fields": {"a b": {}}}, "invalid variable 'a b'"),
        ({"binding_version": 1, "fields": {"A": []}}, "binding of A must be an object"),
        (
            {"binding_version": 1, "fields": {"A": {"required": True}}},
            "binding of A has unknown key\\(s\\): \\['required'\\]",
        ),
        (
            {"binding_version": 1, "fields": {"A": {"scope": "zzz"}}},
            "binding of A: .*scope must be one of",
        ),
        (
            {"binding_version": 1, "fields": {"A": {"injected": "yes"}}},
            "binding of A: 'injected' has the wrong type",
        ),
        (
            {"binding_version": 1, "fields": {"A": {"aliases": "B"}}},
            "binding of A: 'aliases' has the wrong type",
        ),
        (
            {"binding_version": 1, "fields": {"A": {"store_key": 1}}},
            "binding of A: 'store_key' has the wrong type",
        ),
    ],
)
def test_an_invalid_binding_document_is_rejected(
    document: object, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_binding(document)


def test_load_binding_names_the_file_in_an_error() -> None:
    label = "stack/env.binding.json at infra2 v1"
    for text in ("not json", "[]", '{"binding_version": 1, "fields": {"A": []}}'):
        with pytest.raises(
            ValueError, match=f"{label} is not an environment binding: "
        ):
            load_binding(text, label=label)
    binding = {"A": {"source": "human"}, "lower_name": {"injected": True}}
    assert load_binding(render_binding(binding), label=label) == binding


def test_a_variable_that_the_application_cannot_default_needs_a_supply() -> None:
    """Without the supply, the join fails before a deploy and names the variable."""

    def raw(**facts: object) -> dict[str, object]:
        return {
            "contract_version": 3,
            "source": "app",
            "fields": [
                {"field": "a", "env": "A"},
                {"field": "b", "env": "B", **facts},
            ],
        }

    head = "the version 3 manifest and the binding do not agree: "
    tail = r"\. Edit env\.binding\.json of the stack"
    no_entry = "B: is required or has no default, and has no entry"
    for facts in ({"required": True}, {"has_default": False}):
        with pytest.raises(BindingGap, match=head + no_entry + tail):
            bind_application_manifest(raw(**facts), {})
        with pytest.raises(BindingGap, match=head + no_entry + tail):
            bind_application_manifest(raw(**facts), {"A": {"ci": "allowed"}})
        # An empty entry states that the compose file supplies the value.
        joined = bind_application_manifest(raw(**facts), {"B": {}})
        assert [(f.env, f.source) for f in joined.fields] == [
            ("A", "code"),
            ("B", "code"),
        ]
        assert binding_of(joined) == {"B": {}}
        assert bind_application_manifest(raw(**facts), binding_of(joined)) == joined

    # The join applies the supply rules of the model. A secret must have a source:
    # the default of the application is not a source.
    no_source = "B: a sensitive value cannot be a code default"
    for binding in ({}, {"B": {}}, {"B": {"injected": True}}):
        with pytest.raises(BindingGap, match=head + no_source + tail):
            bind_application_manifest(raw(sensitive=True), binding)
    for facts in (
        {"injected": True, "source": "runtime"},
        {"provided_by": "platform/postgres:PASSWORD"},
        {"composed_from": "postgres://{A}@db/x"},
    ):
        joined = bind_application_manifest(raw(sensitive=True), {"B": facts})
        assert binding_of(joined) == {"B": facts}
        assert joined.supply_errors() == []

    # Other supply rules: the entry must agree with the application facts.
    for facts, rule in (
        ({"source": "release"}, "B: release value must be injected by the deployment"),
        ({"source": "human"}, "B: human value must be required, injected or empty_ok"),
    ):
        with pytest.raises(BindingGap, match=head + rule):
            bind_application_manifest(raw(), {"B": facts})

    # Another manifest of the stack can declare a composed name: the join of one
    # manifest does not apply that rule. The check of the merged copy applies it.
    composed = bind_application_manifest(raw(), {"B": {"composed_from": "x://{OTHER}"}})
    assert composed.supply_errors(composed_names=False) == []
    assert composed.supply_errors() == ["B: composed_from references undeclared OTHER"]

    # The join does not apply the shared variable rules of ``validate_offline``.
    retired = bind_application_manifest(_one(field="app_env", env="app_env"), {})
    assert retired.supply_errors() == []
    assert "app_env: retired environment variable name" in retired.validate_offline()

    # The problems of one manifest are in one error.
    with pytest.raises(BindingGap, match=head + no_entry + "; " + no_source + tail):
        bind_application_manifest(raw(sensitive=True, required=True), {})

    # An optional variable that is not a secret gets the default of the application.
    optional = bind_application_manifest(raw(), {})
    assert binding_of(optional) == {}

    # An invalid application entry is an error of the manifest, not of the binding.
    with pytest.raises(ValueError, match="field and env must be non-empty") as invalid:
        bind_application_manifest(_one(env=""), {})
    assert "binding" not in str(invalid.value)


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
_GIT_SHA_ENTRY = {"injected": True, "source": "release"}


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
        "apps/app-web/required-env.manifest.json": json.dumps(backend).encode(),
        "apps/llm-service/required-env.generated.json": json.dumps(frontend).encode(),
    }

    def fetch(url: str) -> bytes:
        for path, body in bodies.items():
            if url.endswith("/" + path):
                return body
        raise SystemExit(f"fetching {url} failed: HTTP Error 404")

    return fetch


def _truealpha_app():
    return next(s for s in PROJECTED if s.id == "truealpha/app")


def test_the_projection_of_a_version_3_release_joins_the_binding(
    tmp_path: Path,
) -> None:
    service = _truealpha_app()
    version_2 = _app_fetcher(_APP_V2, _FRONTEND_V2)
    version_3 = _app_fetcher(_to_version_3(_APP_V2), _to_version_3(_FRONTEND_V2))
    expected = sync.project(service, SHA, fetcher=version_2, root=tmp_path)

    (tmp_path / service.directory).mkdir(parents=True)
    with pytest.raises(ValueError, match="env.binding.json is missing"):
        sync.project(service, SHA, fetcher=version_3, root=tmp_path)

    binding_file = tmp_path / sync.binding_path(service)
    binding_file.write_text("not json", encoding="utf-8")
    with pytest.raises(
        ValueError,
        match=f"{sync.binding_path(service)} is not an environment binding",
    ):
        sync.project(service, SHA, fetcher=version_3, root=tmp_path)

    binding_file.write_text(render_binding(binding_of(expected)), encoding="utf-8")
    assert sync.project(service, SHA, fetcher=version_3, root=tmp_path) == expected

    # A mixed release: the backend publishes version 3, the frontend stays on version 2.
    mixed = _app_fetcher(_to_version_3(_APP_V2), _FRONTEND_V2)
    assert sync.project(service, SHA, fetcher=mixed, root=tmp_path) == expected


def test_write_keeps_the_entries_of_a_version_3_app(tmp_path: Path) -> None:
    """The projection reads the entries that infra2 wrote, and writes them again."""
    service = _truealpha_app()
    version_3 = _app_fetcher(_to_version_3(_APP_V2), _to_version_3(_FRONTEND_V2))
    (tmp_path / service.directory).mkdir(parents=True)
    binding_file = tmp_path / sync.binding_path(service)
    copy_file = tmp_path / service.manifests[0]
    # The App of version 2 said ``runtime``. infra2 now states another supply, plus a
    # lead-ahead entry for an upcoming App variable not yet in the pinned release.
    kept = {
        "NEXT_PUBLIC_GIT_SHA": _GIT_SHA_ENTRY,
        "SECRET_KEY": {"source": "human", "store_key": "secret_key"},
    }
    lead_ahead = {
        "LEAD_AHEAD_VAR": {"source": "human"},
        **kept,
    }
    binding_file.write_text(render_binding(lead_ahead), encoding="utf-8")
    refs = {"truealpha/app": SHA}

    def check() -> list[str]:
        return sync.check(refs, root=tmp_path, services=(service,), fetcher=version_3)

    # No copy yet, while the declared lead-ahead binding entry is preserved.
    (no_copy,) = check()
    assert service.manifests[0] in no_copy

    changed = sync.write_copies(
        refs, root=tmp_path, services=(service,), fetcher=version_3
    )
    assert service.manifests[0] in changed
    assert binding_file.read_text(encoding="utf-8") == render_binding(lead_ahead)
    copy = EnvironmentManifest.from_file(copy_file)
    assert {f.env: (f.source, f.store_key) for f in copy.fields} == {
        "SECRET_KEY": ("human", "secret_key"),
        "LLM_SMALL_MODEL": ("code", ""),
        "NEXT_PUBLIC_GIT_SHA": ("release", ""),
    }
    assert check() == []

    # A copy that differs from the projection is a problem in this state also.
    copy_file.write_text(
        copy_file.read_text(encoding="utf-8").replace('"small"', '"other"'),
        encoding="utf-8",
    )
    (stale_copy,) = check()
    assert service.manifests[0] in stale_copy


def test_a_version_2_manifest_of_a_mixed_stack_sets_its_own_entries(
    tmp_path: Path,
) -> None:
    """The frontend stays on version 2: a different entry for its variable is replaced."""
    service = _truealpha_app()
    mixed = _app_fetcher(_to_version_3(_APP_V2), _FRONTEND_V2)
    (tmp_path / service.directory).mkdir(parents=True)
    binding_file = tmp_path / sync.binding_path(service)
    secret = {"SECRET_KEY": {"source": "runtime"}}
    binding_file.write_text(
        render_binding({"NEXT_PUBLIC_GIT_SHA": {"source": "decision"}, **secret}),
        encoding="utf-8",
    )
    refs = {"truealpha/app": SHA}

    problems = sync.check(refs, root=tmp_path, services=(service,), fetcher=mixed)
    assert any(sync.binding_path(service) in problem for problem in problems)

    sync.write_copies(refs, root=tmp_path, services=(service,), fetcher=mixed)
    assert binding_file.read_text(encoding="utf-8") == render_binding(
        {"NEXT_PUBLIC_GIT_SHA": _GIT_SHA_ENTRY, **secret}
    )
    assert sync.check(refs, root=tmp_path, services=(service,), fetcher=mixed) == []


# --- verify_app_manifests: the release path -------------------------------------------

_NEW_FLAG = {
    "field": "new_flag",
    "env": "NEW_FLAG",
    "required": True,
    "has_default": False,
    "sensitive": False,
    "empty_ok": False,
    "group": "Application",
    "description": "",
}


def _release_fetcher(*, version: int, extra: dict[str, object] | None = None):
    def fetch(url: str) -> bytes:
        for entries in APP_UPSTREAM_MANIFESTS.values():
            for service_id, path in entries:
                if url.endswith("/" + path):
                    copy = json.loads(
                        (REPO_ROOT / service_stack_manifest(service_id)).read_text(
                            encoding="utf-8"
                        )
                    )
                    body = copy if version == 2 else _version_3(copy)
                    if extra is not None:
                        body = {**body, "fields": [*body["fields"], extra]}
                    return json.dumps(body).encode()
        raise SystemExit(f"404 {url}")

    return fetch


def _reader(
    reads: list[tuple[str, str]] | None = None,
    *,
    without_binding: bool = False,
    binding_entries: dict[str, dict[str, object]] | None = None,
) -> Callable[[str, str], str]:
    """Read the working tree as the infra2 release. Record each ``(ref, path)``."""

    def read(ref: str, path: str) -> str:
        if reads is not None:
            reads.append((ref, path))
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        if path.endswith("env.binding.json"):
            if without_binding:
                raise ValueError(f"infra2 release {ref} has no {path}")
            if binding_entries is not None:
                document = json.loads(text)
                document["fields"].update(binding_entries)
                return json.dumps(document)
        return text

    return read


@pytest.mark.parametrize("service_id", ["truealpha/app", "truealpha/data_engine"])
def test_the_release_check_renders_the_same_templates_for_both_versions(
    service_id: str,
) -> None:
    def verify(version: int, reads=None, **reader_options: bool) -> dict[str, str]:
        return verify_app_manifests(
            service_id,
            source_sha=SHA,
            deploy_type="staging",
            iac_ref=IAC_REF,
            manifest_fetcher=_release_fetcher(version=version),
            contract_reader=_reader(reads, **reader_options),
        )

    reads_2: list[tuple[str, str]] = []
    from_version_2 = verify(2, reads_2, without_binding=True)
    assert from_version_2, "the release check rendered no template"
    assert all("{{" in template for template in from_version_2.values())

    reads_3: list[tuple[str, str]] = []
    assert verify(3, reads_3) == from_version_2
    # A version 3 release adds one read for each stack: the binding at ``iac_ref``.
    bindings = {service_binding_path(stack) for stack in from_version_2}
    assert set(reads_3) - set(reads_2) == {(IAC_REF, path) for path in bindings}
    assert {ref for ref, _ in reads_3} == {IAC_REF}

    with pytest.raises(ValueError, match=sorted(bindings)[0]):
        verify(3, without_binding=True)


def test_the_release_check_reads_the_compose_contract_through_the_binding() -> None:
    """The binding of ``iac_ref`` decides if a new version 3 variable is a contract field."""
    service_id = "truealpha/app"
    binding_path = service_binding_path(service_id)

    def verify(**reader_options: object) -> dict[str, str]:
        return verify_app_manifests(
            service_id,
            source_sha=SHA,
            deploy_type="staging",
            iac_ref=IAC_REF,
            manifest_fetcher=_release_fetcher(version=3, extra=_NEW_FLAG),
            contract_reader=_reader(**reader_options),  # type: ignore[arg-type]
        )

    # No entry: the error names the variable, the binding file and the infra2 release.
    with pytest.raises(ValueError) as no_entry:
        verify()
    message = str(no_entry.value)
    assert "NEW_FLAG: is required or has no default, and has no entry" in message
    assert f"(the binding is {binding_path} at infra2 {IAC_REF})" in message
    assert "is not an App env manifest" not in message

    # The binding gives the variable to the deployer: the copy at ``iac_ref`` lacks it.
    with pytest.raises(ValueError, match=r"NEW_FLAG: missing \(source release\)"):
        verify(binding_entries={"NEW_FLAG": {"source": "release", "injected": True}})

    # An empty entry: the compose file must supply it, and the copy lacks it also.
    with pytest.raises(ValueError, match=r"NEW_FLAG: missing \(source code\)"):
        verify(binding_entries={"NEW_FLAG": {}})

    # A binding that is not JSON: the error names the file and the infra2 release.
    def broken(ref: str, path: str) -> str:
        if path.endswith("env.binding.json"):
            return "not json"
        return (REPO_ROOT / path).read_text(encoding="utf-8")

    with pytest.raises(
        ValueError,
        match=f"{binding_path} at infra2 {IAC_REF} is not an environment binding",
    ):
        verify_app_manifests(
            service_id,
            source_sha=SHA,
            deploy_type="staging",
            iac_ref=IAC_REF,
            manifest_fetcher=_release_fetcher(version=3),
            contract_reader=broken,
        )


def test_convention_defaults_shrink_todo_binding_to_custom_and_overrides() -> None:
    """#2306: standard shared_env and shared stores derive by convention, keeping only custom keys."""
    todo = next(s for s in PROJECTED if s.id == "todo_v4_18/app")
    raw_copy = _copy(todo)
    manifest = EnvironmentManifest.from_dict(raw_copy)
    minimal = minimal_binding(todo.id, binding_of(manifest), manifest=raw_copy)
    assert "LLM_API_KEY" in minimal
    for standard_key in (
        "DATABASE_URL",
        "REDIS_URL",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "INFRA_SERVICE_ID",
    ):
        assert standard_key not in minimal
    v3_copy = _version_3(raw_copy)
    joined = bind_application_manifest(
        v3_copy, effective_binding(todo.id, minimal, manifest=v3_copy)
    )
    assert joined == manifest


def test_v3_manifest_accepts_optional_preview_exclude() -> None:
    """Version 3 application entries accept optional bool ``preview_exclude`` without changing v2 to_dict."""
    raw = json.loads(_SDK_MANIFEST)
    for idx, entry in enumerate(raw["fields"]):
        entry["preview_exclude"] = idx == 0

    binding = {"DATABASE_URL": {"source": "runtime", "store_key": "database_url"}}
    joined = parse_env_manifest_dict(raw, binding=binding)
    expected = parse_env_manifest_dict(json.loads(_SDK_MANIFEST), binding=binding)
    assert joined == expected
    assert joined.to_dict() == expected.to_dict()

    bad = json.loads(_SDK_MANIFEST)
    bad["fields"][0]["preview_exclude"] = "yes"
    with pytest.raises(ValueError, match="'preview_exclude' must be a bool"):
        parse_env_manifest_dict(bad, binding=binding)


def test_v3_manifest_ignores_unknown_non_infra_fields_preserves_required_in_and_rejects_reserved() -> (
    None
):
    """Consumer v3 parsing drops unknown non-infra keys, keeps & enforces required_in, and rejects infra keys."""
    raw = json.loads(_SDK_MANIFEST)
    raw["fields"][0]["future_attr"] = "x"
    raw["fields"][1]["required_in"] = ["staging", "production"]

    binding = {"DATABASE_URL": {"source": "runtime", "store_key": "database_url"}}
    with pytest.raises(BindingGap, match="LOG_LEVEL"):
        parse_env_manifest_dict(raw, binding=binding)

    bound = {**binding, "LOG_LEVEL": {"source": "decision", "injected": True}}
    joined = parse_env_manifest_dict(raw, binding=bound)
    assert joined.fields[1].required_in == ("staging", "production")
    assert joined.to_dict()["fields"][1]["required_in"] == ["staging", "production"]
    assert "required_in" not in joined.to_dict()["fields"][0]

    for reserved_key, reserved_val in (
        ("store_key", "override"),
        ("mirror_to_1password", True),
    ):
        colliding = json.loads(_SDK_MANIFEST)
        colliding["fields"][0][reserved_key] = reserved_val
        with pytest.raises(
            ValueError, match=f"that infra2 owns: \\['{reserved_key}'\\]"
        ):
            parse_env_manifest_dict(colliding, binding=binding)


@pytest.mark.parametrize("declared", ["platform", "generated", "service", "external"])
def test_the_sdk_source_of_an_application_entry_is_not_the_infra2_supply(
    declared: str,
) -> None:
    """The SDK states who provides a value (#2779); the binding states the supply."""
    joined = parse_env_manifest_dict(
        _one(sensitive=True, required=True, has_default=False, source=declared),
        binding={"A": {"source": "human"}},
    )
    assert [f.source for f in joined.fields] == ["human"]

    unbound = parse_env_manifest_dict(_one(source=declared), binding={})
    assert [f.source for f in unbound.fields] == ["code"]


def test_required_in_enforces_reconcile_in_target_tiers_only() -> None:
    """required_in enforces non-empty vault values in matching tiers (incl. prod/production)."""
    from common.security.backends import _reconcile
    from common.security.manifest_model import EnvironmentField, EnvironmentManifest

    manifest = EnvironmentManifest(
        source="apps/test",
        fields=(
            EnvironmentField(
                field="api_key",
                env="API_KEY",
                source="human",
                empty_ok=True,
                required_in=("staging", "production"),
            ),
        ),
    )
    assert _reconcile(manifest, {}, env="preview").missing == ()
    assert _reconcile(manifest, {}, env="staging").missing == ("API_KEY",)
    assert _reconcile(manifest, {}, env="prod").missing == ("API_KEY",)
    assert _reconcile(manifest, {"API_KEY": ""}, env="prod").empty == ("API_KEY",)


def test_convention_defaults_cover_sdk_shared_secrets() -> None:
    """SDK shared_env.yaml sensitive keys resolve cleanly via default_bindings (#2769)."""
    from common.security.backends import _reconcile

    optional_sensitive = (
        "AUTH_TOKEN_SECRET",
        "GITHUB_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "LLM_API_KEY",
        "NOTIFY_URLS",
        "OPENPANEL_CLIENT_SECRET",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "REDIS_URL",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
    )
    v3_raw = {
        "contract_version": 3,
        "source": "canary/todo",
        "fields": [
            {
                "field": "database_url",
                "env": "DATABASE_URL",
                "required": True,
                "has_default": False,
                "sensitive": True,
                "empty_ok": False,
                "group": "postgres",
                "description": "",
            },
            *[
                {
                    "field": env.lower(),
                    "env": env,
                    "required": False,
                    "has_default": True,
                    "sensitive": True,
                    "empty_ok": True,
                    "group": "shared",
                    "description": "",
                }
                for env in optional_sensitive
            ],
        ],
    }
    explicit = {"LLM_API_KEY": {"source": "human", "store_key": "LLM_API_KEY"}}
    merged = effective_binding("todo_v4_19/app", explicit, manifest=v3_raw)
    joined = parse_env_manifest_dict(v3_raw, binding=merged)
    assert joined.validate_offline() == []
    sources = {f.env: f.source for f in joined.fields}
    assert sources["AUTH_TOKEN_SECRET"] == "runtime"
    for env in (
        "GITHUB_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "NOTIFY_URLS",
        "OPENPANEL_CLIENT_SECRET",
        "OTEL_EXPORTER_OTLP_HEADERS",
    ):
        assert sources[env] == "human"
    assert (
        minimal_binding("todo_v4_19/app", binding_of(joined), manifest=joined.to_dict())
        == explicit
    )
    assert _reconcile(joined, {"POSTGRES_PASSWORD": "pw"}, env="staging").ok is True
