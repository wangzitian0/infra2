from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from common.core.harness.manifest import (
    HarnessManifestError,
    check_workspace,
    load_manifest,
    validate_manifest,
)
from common.core.harness_cli import main

ROOT = Path(__file__).resolve().parents[2]


def _valid_manifest() -> dict:
    return {
        "schema_version": 1,
        "workspace": {
            "id": "test-harness",
            "focus": ["infra2"],
            "preferences": ["preference.md"],
        },
        "repositories": [
            {
                "id": "infra2",
                "path": ".",
                "checkout": "root",
                "role": "infrastructure-control-plane",
                "governance": "local",
                "source": "https://example.test/infra2",
                "release_identity": "tag",
                "authority": ["AGENTS.md"],
            },
            {
                "id": "app",
                "checkout": "remote",
                "role": "external-application",
                "governance": "autonomous",
                "source": "https://example.test/app",
                "release_identity": "image",
                "release_tag": "v0.1.0",
                "authority": ["AGENTS.md"],
            },
        ],
    }


def _workspace(tmp_path: Path) -> dict:
    (tmp_path / "preference.md").write_text("preference", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("authority", encoding="utf-8")
    return _valid_manifest()


def test_committed_inventory_is_valid_and_apps_are_autonomous() -> None:
    manifest = load_manifest(ROOT / "harness" / "repos.yaml")
    result = validate_manifest(ROOT, manifest)

    assert result.ok, result.to_dict()
    assert not result.warnings, result.to_dict()
    assert result.repository_count == 4
    assert manifest["workspace"]["focus"] == ["infra2", "infra2-sdk"]
    assert all(
        repo["checkout"] == "remote" and "path" not in repo
        for repo in manifest["repositories"]
        if repo["id"] != "infra2"
    )
    apps = [
        repo
        for repo in manifest["repositories"]
        if repo["role"] == "external-application"
    ]
    assert {repo["id"] for repo in apps} == {"finance-report", "truealpha"}
    assert {repo["governance"] for repo in apps} == {"autonomous"}

    # infra2-sdk carries its own Repo-layer AGENTS.md. A rules_layer: none
    # declaration would contradict it, and the A-layer discovery matrix in
    # dev_env fails on that contradiction.
    sdk = next(repo for repo in manifest["repositories"] if repo["id"] == "infra2-sdk")
    assert "rules_layer" not in sdk


def test_submodule_checkout_is_rejected(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][1]["checkout"] = "submodule"

    result = validate_manifest(tmp_path, manifest)

    assert not result.ok
    assert [error.code for error in result.errors] == ["checkout"]


def test_missing_root_checkout_directory_fails(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    missing_root = tmp_path / "missing-root"

    result = validate_manifest(missing_root, manifest)

    assert not result.ok
    assert {error.code for error in result.errors} >= {
        "preference-path",
        "checkout-missing",
    }


def test_remote_checkout_validates_without_path_or_local_dir(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)

    result = validate_manifest(tmp_path, manifest)

    assert result.ok, result.to_dict()
    assert not result.warnings


def test_missing_checkout_does_not_skip_authority_schema(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    app = manifest["repositories"][1]
    app["authority"] = []

    result = validate_manifest(tmp_path, manifest)

    assert {error.code for error in result.errors} >= {"authority"}


def test_duplicate_and_escaping_paths_fail(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    duplicate = dict(manifest["repositories"][0])
    duplicate["path"] = "../outside"
    manifest["repositories"].append(duplicate)

    result = validate_manifest(tmp_path, manifest)

    assert not result.ok
    assert {error.code for error in result.errors} >= {
        "duplicate-id",
        "root-checkout",
    }


def test_checkout_kind_must_match_path(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][0]["path"] = "repos/app"
    manifest["repositories"][1]["path"] = "."

    result = validate_manifest(tmp_path, manifest)

    assert {error.code for error in result.errors} >= {
        "root-checkout",
        "remote-checkout",
    }


def test_remote_checkout_rejects_escaping_path(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][1]["path"] = "../outside"

    result = validate_manifest(tmp_path, manifest)

    assert not result.ok
    assert [error.code for error in result.errors] == ["repository-path"]


def test_workspace_requires_id_one_root_and_unique_focus(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["workspace"]["id"] = ""
    manifest["workspace"]["focus"].append("infra2")
    manifest["repositories"][0]["checkout"] = "remote"
    manifest["repositories"][0].pop("path", None)

    result = validate_manifest(tmp_path, manifest)

    assert {error.code for error in result.errors} >= {
        "workspace-id",
        "root-count",
        "focus-duplicate",
    }


def test_external_application_cannot_be_coordinated_or_focused(
    tmp_path: Path,
) -> None:
    manifest = _workspace(tmp_path)
    app = manifest["repositories"][1]
    app["governance"] = "coordinated"
    manifest["workspace"]["focus"].append("app")

    result = validate_manifest(tmp_path, manifest)

    assert {error.code for error in result.errors} >= {
        "governance-role",
        "focus-autonomy",
    }


def test_unsupported_rules_layer_value_fails(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    app = next(repo for repo in manifest["repositories"] if repo["id"] == "app")
    app["rules_layer"] = "sometimes"

    result = validate_manifest(tmp_path, manifest)

    assert not result.ok
    assert [error.code for error in result.errors] == ["rules-layer"]


def test_non_string_rules_layer_value_fails_without_raising(tmp_path: Path) -> None:
    """A YAML sequence/map value must become a validation finding, not an
    uncaught TypeError from the `not in ALLOWED_RULES_LAYER` set membership
    test on an unhashable value."""
    manifest = _workspace(tmp_path)
    app = next(repo for repo in manifest["repositories"] if repo["id"] == "app")
    app["rules_layer"] = ["none"]

    result = validate_manifest(tmp_path, manifest)

    assert not result.ok
    assert [error.code for error in result.errors] == ["rules-layer"]


def test_rules_layer_none_is_accepted(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    app = next(repo for repo in manifest["repositories"] if repo["id"] == "app")
    app["rules_layer"] = "none"

    result = validate_manifest(tmp_path, manifest)

    assert result.ok, result.to_dict()


def test_missing_authority_and_invalid_preferences_fail(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["workspace"]["preferences"] = ["missing.md"]
    manifest["repositories"][0]["authority"] = ["missing.md"]

    result = validate_manifest(tmp_path, manifest)

    assert {error.code for error in result.errors} >= {
        "preference-path",
        "authority-path",
    }


def test_load_manifest_rejects_non_mapping(tmp_path: Path) -> None:
    path = tmp_path / "repos.yaml"
    path.write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    try:
        load_manifest(path)
    except HarnessManifestError as exc:
        assert "YAML mapping" in str(exc)
    else:
        raise AssertionError("expected HarnessManifestError")


def test_check_workspace_and_cli_json_report_manifest_errors(
    tmp_path: Path, capsys
) -> None:
    manifest_path = tmp_path / "broken.yaml"
    manifest_path.write_text("repositories: [", encoding="utf-8")

    result = check_workspace(tmp_path, manifest_path)
    exit_code = main(
        ["check", "--root", str(tmp_path), "--manifest", str(manifest_path), "--json"]
    )
    output = json.loads(capsys.readouterr().out)

    assert not result.ok
    assert exit_code == 1
    assert output["errors"][0]["code"] == "manifest-read"


def test_manifest_round_trip_fixture_is_yaml(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    path = tmp_path / "repos.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    result = check_workspace(tmp_path, path)

    assert result.ok


def test_cli_resolves_relative_manifest_from_requested_root(
    tmp_path: Path, capsys
) -> None:
    manifest = _workspace(tmp_path)
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    (harness_dir / "repos.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    exit_code = main(
        ["check", "--root", str(tmp_path), "--manifest", "harness/repos.yaml"]
    )

    assert exit_code == 0
    assert "harness check: PASS" in capsys.readouterr().out


def test_contract_tiering_schema_validation(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    app = manifest["repositories"][1]
    app["contract"] = "floating"

    result = validate_manifest(tmp_path, manifest)
    assert not result.ok
    assert any(error.code == "contract" for error in result.errors)

    app["contract"] = ["pinned"]
    result = validate_manifest(tmp_path, manifest)
    assert not result.ok
    assert any(error.code == "contract" for error in result.errors)

    app["contract"] = "pinned"
    result = validate_manifest(tmp_path, manifest)
    assert not any(error.code == "contract" for error in result.errors)

    app["contract"] = "snapshot"
    result = validate_manifest(tmp_path, manifest)
    assert not any(error.code == "contract" for error in result.errors)


def test_committed_inventory_specifies_contract_tiering() -> None:
    manifest = load_manifest(ROOT / "harness" / "repos.yaml")
    expected = {
        "infra2": "pinned",
        "infra2-sdk": "pinned",
        "finance-report": "snapshot",
        "truealpha": "snapshot",
    }
    actual = {repo["id"]: repo.get("contract") for repo in manifest["repositories"]}
    assert actual == expected


GOOD = {
    "staging": "https://app-staging.example.test/x",
    "production": "https://app.test/x",
}
HEALTH_CASES = [  # (health value, codes of the errors it must give)
    (GOOD, []),
    ({"production": "https://app.test/x?full=1"}, []),
    ([GOOD["production"]], ["health"]),
    ({}, ["health"]),
    ({**GOOD, "canary": GOOD["staging"]}, ["health"]),
    ({"production": "http://app.test/x"}, ["health-url"]),
    ({"production": 7}, ["health-url"]),
    ({"production": "https://u:p@app.test/x"}, ["health-url"]),
    ({"production": "https://app.test:abc/x"}, ["health-url"]),
    ({"production": "https://:/x"}, ["health-url"]),
    ({"production": "https://[::1/x"}, ["health-url"]),
    ({"production": "https://app.test/x y"}, ["health-url"]),
    ({"production": "https://app.test/x\n"}, ["health-url"]),
]
HEALTH_IDS = "good query list empty extra-key not-https not-str userinfo port no-host ipv6 space newline".split()


@pytest.mark.parametrize(("health", "codes"), HEALTH_CASES, ids=HEALTH_IDS)
def test_health_mapping_is_validated(
    tmp_path: Path, health: object, codes: list
) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][1]["health"] = health

    result = validate_manifest(tmp_path, manifest)

    assert [error.code for error in result.errors] == codes


def test_root_checkout_cannot_declare_health_urls(tmp_path: Path) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][0]["health"] = GOOD

    result = validate_manifest(tmp_path, manifest)

    assert [error.code for error in result.errors] == ["health"]
    assert "root checkout cannot declare health URLs" in result.errors[0].message


def test_committed_health_urls_equal_the_registry_health_routes(monkeypatch) -> None:
    """`status --online` reads the same public routes that the alerting probes render."""
    from common.core.environ import infra_domain
    from common.core.registry import domain_for_service
    from common.observability.probe_specs import render_public_route_spec_text

    monkeypatch.delenv("INTERNAL_DOMAIN", raising=False)
    apps = {"finance-report": "finance_report/app", "truealpha": "truealpha/app"}
    repositories = load_manifest(ROOT / "harness" / "repos.yaml")["repositories"]
    health = {repo["id"]: repo["health"] for repo in repositories if "health" in repo}
    assert set(health) == set(apps)
    for environment in ("staging", "production"):
        rendered = render_public_route_spec_text(environment, infra_domain())
        routes = [line.split("|") for line in rendered.splitlines()]
        for repository_id, service_id in apps.items():
            url = health[repository_id][environment]
            assert url.startswith("https://")
            assert url.endswith("/api/health")
            assert [r[2] for r in routes if r[7] == service_id and r[2] == url] == [url]
    # An App with its own domain is served on the bare domain in production.
    assert domain_for_service("truealpha/app") == "truealpha.club"
    assert health["truealpha"]["production"] == "https://truealpha.club/api/health"


@pytest.mark.parametrize(
    ("release_tag", "codes"),
    [
        ("v0.2.46", []),
        (None, ["release-tag"]),
        ("", ["release-tag"]),
        ("0.2.46", ["release-tag"]),
        ("v0.2", ["release-tag"]),
        ("v0.2.46-rc1", ["release-tag"]),
        (123, ["release-tag"]),
        (["v0.2.46"], ["release-tag"]),
    ],
)
def test_external_application_release_tag_is_validated(
    tmp_path: Path, release_tag: object, codes: list[str]
) -> None:
    manifest = _workspace(tmp_path)
    if release_tag is None:
        manifest["repositories"][1].pop("release_tag", None)
    else:
        manifest["repositories"][1]["release_tag"] = release_tag

    result = validate_manifest(tmp_path, manifest)

    assert [error.code for error in result.errors] == codes
    if codes:
        assert "release_tag" in result.errors[0].message


def test_non_external_application_rejects_malformed_release_tag(
    tmp_path: Path,
) -> None:
    manifest = _workspace(tmp_path)
    manifest["repositories"][0]["release_tag"] = "bad-tag"

    result = validate_manifest(tmp_path, manifest)

    assert [error.code for error in result.errors] == ["release-tag"]


def test_external_application_registry_and_health_route_binding(monkeypatch) -> None:
    monkeypatch.delenv("INTERNAL_DOMAIN", raising=False)
    manifest = load_manifest(ROOT / "harness" / "repos.yaml")

    # 1. Drifted health URL for a registered external-application -> health-registry-drift
    drifted = yaml.safe_load(yaml.safe_dump(manifest))
    fin = next(r for r in drifted["repositories"] if r["id"] == "finance-report")
    fin["health"]["production"] = "https://wrong.example.test/api/health"
    res_drift = validate_manifest(ROOT, drifted)
    assert [e.code for e in res_drift.errors] == ["health-registry-drift"]

    # 2. Unregistered external-application -> app-registry
    unreg = yaml.safe_load(yaml.safe_dump(manifest))
    unreg["repositories"].append(
        {
            "id": "ghost-app",
            "checkout": "remote",
            "role": "external-application",
            "governance": "autonomous",
            "contract": "snapshot",
            "source": "https://example.test/ghost-app",
            "release_identity": "image",
            "release_tag": "v0.1.0",
            "authority": ["AGENTS.md"],
        }
    )
    res_unreg = validate_manifest(ROOT, unreg)
    assert [e.code for e in res_unreg.errors] == ["app-registry"]


def _sdk_repository(app_releases: dict) -> dict:
    """One repository that holds two App rows, as infra2-sdk holds the Canary todo lines."""
    return {
        "id": "sdk",
        "checkout": "remote",
        "role": "sdk",
        "governance": "autonomous",
        "source": "https://example.test/sdk",
        "release_identity": "tag",
        "authority": ["AGENTS.md"],
        "app_releases": app_releases,
    }


def _app_table(tmp_path: Path) -> None:
    (tmp_path / "harness").mkdir(exist_ok=True)
    (tmp_path / "harness" / "apps.yaml").write_text(
        "apps:\n"
        "  - {id: todo_a, repository: sdk, path: canary/todo, stores: {}, images: [t]}\n"
        "  - {id: todo_b, repository: sdk, path: canary/todo, stores: {}, images: [t]}\n"
        "  - {id: shop, repository: app, path: ., stores: {}, images: [s]}\n",
        encoding="utf-8",
    )


def _release(health: dict | None = None) -> dict:
    return {"release_tag": "v1.2.3", **({"health": health} if health else {})}


def test_release_rows_and_their_health_routes_follow_the_app_table(
    monkeypatch, tmp_path: Path
) -> None:
    """#2518 slice 1.6: the `app_releases` keys and their `health` URLs were checked for form
    only; a hand copy could drift from `harness/apps.yaml`."""
    monkeypatch.setenv("INTERNAL_DOMAIN", "example.party")
    manifest = _workspace(tmp_path)
    _app_table(tmp_path)
    good = {
        "todo_a/app": _release(
            {
                "staging": "https://todo-a-staging.example.party/api/health",
                "production": "https://todo-a.example.party/api/health",
            }
        ),
        "todo_b/app": _release(),
    }
    manifest["repositories"].append(_sdk_repository(good))
    codes = {f.code for f in validate_manifest(tmp_path, manifest).findings}
    assert not codes & {"app-table-drift", "health-app-table-drift"}

    drifted = {
        "todo_a/app": _release({"staging": "https://todo-a.example.party/api/health"}),
        "shop/app": _release(),
    }
    manifest["repositories"][-1] = _sdk_repository(drifted)
    found = [
        f.message
        for f in validate_manifest(tmp_path, manifest).findings
        if f.code in {"app-table-drift", "health-app-table-drift"}
    ]
    assert found == [
        "sdk app_releases lacks ['todo_b/app']: harness/apps.yaml names them for this repository",
        "sdk app_releases has ['shop/app']: no row of harness/apps.yaml names this repository for them",
        "sdk app_releases.todo_a/app.health.staging 'https://todo-a.example.party/api/health' "
        "is not 'https://todo-a-staging.example.party/api/health', the route of the App table",
    ]


def test_the_committed_release_rows_follow_the_app_table() -> None:
    manifest = load_manifest(ROOT / "harness" / "repos.yaml")
    codes = [f.code for f in validate_manifest(ROOT, manifest).findings]
    assert "app-table-drift" not in codes
    assert "health-app-table-drift" not in codes
