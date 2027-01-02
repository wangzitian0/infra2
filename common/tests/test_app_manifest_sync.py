"""The App stack manifest copies are projections of the pinned App release (#1822, #1823)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from common.security.default_bindings import minimal_binding
from common.security.manifest_model import (
    EnvironmentManifest,
    binding_of,
    render_binding,
)

from common.deploy import app_manifest_sync as sync
from common.deploy.app_contract import (
    parse_compose_contract,
    render_release_template,
    service_for_id,
)
from common.deploy.compose_compile import VAULT_TEMPLATE_LABEL, has_x_infra2
from common.security import secrets_render
from common.security.registry import ROOT, SERVICES
from common.tests.compose_env import (
    compiled_vault_template,
    compose_services,
    raw_environment,
)

APP_SHA = "f" * 40


def _body(source: str, *fields: dict[str, object]) -> bytes:
    return json.dumps(
        {"contract_version": 2, "source": source, "fields": list(fields)}
    ).encode()


_BACKEND = _body(
    "apps/backend",
    {
        "field": "secret_key",
        "env": "SECRET_KEY",
        "required": True,
        "has_default": False,
        "sensitive": True,
        "source": "runtime",
    },
    {"field": "llm_small_model", "env": "LLM_SMALL_MODEL", "description": "small"},
)
_FRONTEND = _body(
    "apps/frontend",
    {
        "field": "next_public_git_sha",
        "env": "NEXT_PUBLIC_GIT_SHA",
        "injected": True,
        "source": "release",
    },
)


def _fetcher(seen: list[str]):
    bodies = {
        "apps/app-web/required-env.manifest.json": _BACKEND,
        "apps/llm-service/required-env.generated.json": _FRONTEND,
    }

    def fetch(url: str) -> bytes:
        seen.append(url)
        for path, body in bodies.items():
            if url.endswith("/" + path):
                return body
        raise SystemExit(f"fetching {url} failed: HTTP Error 404")

    return fetch


def test_projected_services_are_each_service_of_each_app_row() -> None:
    """The secret registry and the Deployers name an upstream manifest for each one."""
    from common.deploy.instance_names import load_app_rows

    table = [f"{row.id}/{svc}" for row in load_app_rows() for svc in row.services]
    assert {"truealpha/app", "truealpha/data_engine"} <= set(table)
    assert [s.id for s in sync.projected_services()] == table


def test_upstream_paths_follow_app_upstream_manifests_plus_compose_only() -> None:
    assert sync.upstream_paths("truealpha/app") == (
        "apps/app-web/required-env.manifest.json",
        "apps/llm-service/required-env.generated.json",
    )
    assert sync.upstream_paths("truealpha/data_engine") == (
        "apps/data-engine/required-env.generated.json",
    )
    with pytest.raises(ValueError, match="no upstream manifests"):
        sync.upstream_paths("platform/todo")


def test_manifest_url_reads_a_tag_as_a_tag_ref_and_a_sha_as_is() -> None:
    assert sync.manifest_url("o/r", "v0.2.95", "a/b.json") == (
        "https://raw.githubusercontent.com/o/r/refs/tags/v0.2.95/a/b.json"
    )
    assert sync.manifest_url("o/r", APP_SHA, "a/b.json") == (
        f"https://raw.githubusercontent.com/o/r/{APP_SHA}/a/b.json"
    )


def test_project_merges_backend_then_frontend_under_the_infra2_source() -> None:
    seen: list[str] = []
    manifest = sync.project(
        service_for_id("truealpha/app"), APP_SHA, fetcher=_fetcher(seen)
    )
    assert manifest.source == "infra2/truealpha/app"
    assert [f.env for f in manifest.fields] == [
        "SECRET_KEY",
        "LLM_SMALL_MODEL",
        "NEXT_PUBLIC_GIT_SHA",
    ]
    assert [f.source for f in manifest.fields] == ["runtime", "code", "release"]
    assert seen == [
        f"https://raw.githubusercontent.com/wangzitian0/truealpha/{APP_SHA}/"
        "apps/app-web/required-env.manifest.json",
        f"https://raw.githubusercontent.com/wangzitian0/truealpha/{APP_SHA}/"
        "apps/llm-service/required-env.generated.json",
    ]


def test_project_fails_on_a_missing_upstream_manifest() -> None:
    def missing(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP Error 404")

    with pytest.raises(ValueError, match="failed to fetch manifest"):
        sync.project(service_for_id("truealpha/app"), "v0.0.1", fetcher=missing)


@pytest.mark.parametrize("service", sync.projected_services(), ids=lambda s: s.id)
def test_committed_copy_is_in_the_projection_text_form(service) -> None:
    text = (ROOT / service.manifests[0]).read_text(encoding="utf-8")
    manifest = EnvironmentManifest.from_dict(json.loads(text))
    assert manifest.source == f"infra2/{service.id}"
    assert sync.render(manifest) == text


@pytest.mark.parametrize("service", sync.projected_services(), ids=lambda s: s.id)
def test_release_template_from_the_copy_equals_the_committed_template(service) -> None:
    """When the release manifests equal the copy, the release render matches deployed."""
    copy = (ROOT / service.manifests[0]).read_text(encoding="utf-8")
    template, policy = render_release_template(
        service.id, [("release", copy)], stack_manifest_body=copy
    )
    directory = ROOT / service.directory
    assert template == compiled_vault_template(directory)
    if has_x_infra2((directory / "compose.yaml").read_text(encoding="utf-8")):
        vault_agent = compose_services(directory / "compose.yaml")["vault-agent"]
        labels = vault_agent.get("labels") or []
        want = f"{VAULT_TEMPLATE_LABEL}={hashlib.sha256(template.encode('utf-8')).hexdigest()}"
        assert want in labels
    assert policy == (directory / "vault-policy.hcl").read_text(encoding="utf-8")


def test_compiled_vault_template_fails_closed_when_x_infra2_sidecar_lacks_inline_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "compose.yaml").write_text(
        "x-infra2:\n  vault:\n    name: svc\nservices:\n  app:\n    image: a:1\n",
        encoding="utf-8",
    )
    (tmp_path / "secrets.ctmpl").write_text("stale\n", encoding="utf-8")
    monkeypatch.setattr(
        "common.tests.compose_env.compose_services",
        lambda _path: {"vault-agent": {"environment": {}}},
    )
    with pytest.raises(AssertionError, match="lacks VAULT_SECRETS_TEMPLATE"):
        compiled_vault_template(tmp_path)


def _seed(root: Path, text: str) -> None:
    for service in SERVICES:
        if "truealpha/truealpha/10.app/env.manifest.json" in service.manifests:
            (root / service.directory).mkdir(parents=True, exist_ok=True)
    (root / "truealpha/truealpha/10.app/env.manifest.json").write_text(
        text, encoding="utf-8"
    )
    # The stack compose file is an x-infra2 source, so secrets_render commits no template.
    (root / "truealpha/truealpha/10.app/compose.yaml").write_text(
        (ROOT / "truealpha/truealpha/10.app/compose.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def test_check_reports_a_drifted_copy_and_passes_an_equal_copy(tmp_path: Path) -> None:
    fetch = _fetcher([])
    services = (service_for_id("truealpha/app"),)
    projection = sync.project(services[0], "v0.2.95", fetcher=fetch)
    expected = sync.render(projection)
    tags = {"truealpha/app": "v0.2.95"}
    binding = tmp_path / sync.binding_path(services[0])

    # The App manifests are contract version 2: the binding is a projection too.
    _seed(tmp_path, expected)
    problems = sync.check(tags, root=tmp_path, services=services, fetcher=fetch)
    assert len(problems) == 1
    assert problems[0].startswith(f"--- {sync.binding_path(services[0])}")
    binding.write_text(
        render_binding(
            minimal_binding(
                services[0].id,
                binding_of(projection),
                manifest=projection.to_dict(),
            )
        ),
        encoding="utf-8",
    )

    _seed(tmp_path, expected.replace('"small"', '"stale"'))
    problems = sync.check(tags, root=tmp_path, services=services, fetcher=fetch)
    assert len(problems) == 1
    assert '-      "description": "stale",' in problems[0]
    assert '+      "description": "small",' in problems[0]

    _seed(tmp_path, expected)
    assert sync.check(tags, root=tmp_path, services=services, fetcher=fetch) == []
    assert sync.check({}, root=tmp_path, services=services, fetcher=fetch) == [
        "truealpha/app: harness/repos.yaml pins no release tag"
    ]


def test_write_copies_rewrites_the_copy_and_the_vault_files_of_each_reader(
    tmp_path: Path,
) -> None:
    fetch = _fetcher([])
    _seed(tmp_path, "{}\n")
    # the App alone: its companion projects from the same tag into its own directory
    services = (service_for_id("truealpha/app"),)
    changed = sync.write_copies(
        {"truealpha/app": APP_SHA}, root=tmp_path, services=services, fetcher=fetch
    )
    assert changed == [
        "truealpha/truealpha/10.app/env.manifest.json",
        "truealpha/truealpha/10.app/env.binding.json",
        "truealpha/truealpha/10.app/vault-policy.hcl",
    ]
    copy = tmp_path / "truealpha/truealpha/10.app/env.manifest.json"
    projection = sync.project(service_for_id("truealpha/app"), APP_SHA, fetcher=fetch)
    assert copy.read_text(encoding="utf-8") == sync.render(projection)
    binding = tmp_path / "truealpha/truealpha/10.app/env.binding.json"
    assert json.loads(binding.read_text(encoding="utf-8")) == {
        "binding_version": 1,
        "fields": {
            "NEXT_PUBLIC_GIT_SHA": {"injected": True, "source": "release"},
            "SECRET_KEY": {"source": "runtime"},
        },
    }
    # The x-infra2 stack commits neither file: the deploy compiles them.
    for name in ("secrets.ctmpl", "vault-agent.hcl"):
        assert not (tmp_path / "truealpha/truealpha/10.app" / name).exists()
    template = compiled_vault_template(ROOT / "truealpha/truealpha/10.app")
    assert 'TA_PASSWORD={{ printf "%q" . }}' in template
    preview = secrets_render.render(
        service_for_id("truealpha/app", preview=True), root=tmp_path
    )
    assert "DATABASE_URL=" not in preview["secrets.ctmpl"]
    assert '"staging"' in preview["secrets.ctmpl"]
    # A second run finds nothing to change.
    assert (
        sync.write_copies(
            {"truealpha/app": APP_SHA}, root=tmp_path, services=services, fetcher=fetch
        )
        == []
    )


def _release(*fields: dict[str, object]):
    def fetch(url: str) -> bytes:
        if "app-web" not in url:
            return _FRONTEND
        return _body("apps/backend", *fields)

    return fetch


def test_a_dropped_field_stays_in_the_copy_while_the_compose_file_sets_it(
    tmp_path: Path,
) -> None:
    """Production can run the older release, so infra2 keeps what its compose supplies (#2779).

    A field that the compose file does not set leaves the copy. So do a field that the Vault
    template renders and a field whose name the new release took over.
    """
    service = service_for_id("truealpha/app")
    stays = {"field": "a", "env": "STAYS", "injected": True}
    old = _release(
        {"field": "keep", "env": "KEPT", "injected": True},
        stays,
        {"field": "gone", "env": "GONE", "injected": True},
        {
            "field": "token",
            "env": "TOKEN",
            "source": "runtime",
            "required": True,
            "has_default": False,
            "sensitive": True,
        },
        {
            "field": "cache",
            "env": "CACHE_URL",
            "source": "runtime",
            "empty_ok": True,
            "provided_by": "platform/redis:password",
            "sensitive": True,
        },
        {
            "field": "dsn",
            "env": "DSN",
            "empty_ok": True,
            "composed_from": "pg://db{env:ENV_SUFFIX}",
        },
        {"field": "was", "env": "WAS", "aliases": ["RENAMED"], "injected": True},
    )
    new = _release(
        {"field": "keep", "env": "KEPT", "injected": True},
        {"field": "now", "env": "RENAMED", "injected": True},
    )
    directory = tmp_path / service.directory
    directory.mkdir(parents=True)
    compose = directory / "compose.yaml"
    compose.write_text(
        "services:\n  app:\n    environment:\n      STAYS: x\n      TOKEN: y\n"
        "      CACHE_URL: z\n      DSN: d\n      WAS: w\n",
        encoding="utf-8",
    )
    copy = directory / "env.manifest.json"
    tags = {"truealpha/app": "v2"}
    run = {"root": tmp_path, "services": (service,)}

    def names() -> list[str]:
        fields = json.loads(copy.read_text("utf-8"))["fields"]
        return [f["env"] for f in fields if f["env"] != "NEXT_PUBLIC_GIT_SHA"]

    sync.write_copies({"truealpha/app": "v1"}, fetcher=old, **run)
    sync.write_copies(tags, fetcher=new, **run)
    assert names() == ["KEPT", "RENAMED", "STAYS"]
    assert sync.check(tags, fetcher=new, **run) == []

    compose.write_text("services:\n  app:\n    image: a:1\n", encoding="utf-8")
    assert len(sync.check(tags, fetcher=new, **run)) == 1
    sync.write_copies(tags, fetcher=new, **run)
    assert names() == ["KEPT", "RENAMED"]


def _supplied_names(directory: Path) -> set[str]:
    """Names that the stack compose environment or the committed Vault template sets."""
    names: set[str] = set()
    for container in compose_services(directory / "compose.yaml").values():
        names |= set(raw_environment(container))
    template = compiled_vault_template(directory)
    names |= set(re.findall(r"(?m)(?:^|\}\})([A-Z_][A-Z0-9_]*)=", template))
    return names


@pytest.mark.parametrize("service", sync.projected_services(), ids=lambda s: s.id)
def test_the_stack_supplies_every_contract_field_of_the_generated_copy(service) -> None:
    """The copy comes from the release, so the deploy preflight cannot catch a gap.

    This check stays independent of the release: each field that the image needs from
    infra2 (``release``, ``decision``, ``required`` or ``injected``) must be set by the
    hand-written compose file or rendered by the Vault template.
    """
    copy = (ROOT / service.manifests[0]).read_text(encoding="utf-8")
    contract = parse_compose_contract(copy, label=service.id)
    assert contract, f"{service.id}: the copy declares no contract field"
    unsupplied = sorted(set(contract) - _supplied_names(ROOT / service.directory))
    assert unsupplied == []
