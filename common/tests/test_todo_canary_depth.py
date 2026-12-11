"""Canary depth for todo_v4_15/app (#991, #2239): the deploy-declaration side.

The app side of these checks lives in infra2-sdk canary/todo/tests/test_canary_depth.py (#247).
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from common.core import registry as reg
from common.observability.probe_specs import render_probe_spec_text
from common.tests.ambient_env import clear_telemetry_env
from common.tests.compose_env import compose_services, resolve
from common.tests.conftest import load_repo_module
from common.tests.traefik_rules import routers_from_labels, serving_router

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    return load_repo_module(path, name)


@pytest.fixture(autouse=True)
def _no_ambient_telemetry_env(monkeypatch):
    """The app starts telemetry while it loads. The shell of a developer must not decide
    whether it loads (#1209)."""
    clear_telemetry_env(monkeypatch)


def test_todo_declares_a_probe_on_the_internal_canary_status() -> None:
    app_attrs = reg.service_attrs()["todo_v4_15/app"]
    assert not any(e.check_id == "probes" for e in app_attrs.exemptions)
    app_by_name = {probe.name: probe for probe in app_attrs.probes}
    assert set(app_by_name) == {"todo-v4-15-app-http"}
    probe = app_by_name["todo-v4-15-app-http"]
    assert probe.kind == "http"
    assert probe.expected == "200"
    assert probe.severity == "error"
    assert probe.depends_on == ""
    assert probe.service_id == ""


def test_probe_renders_into_the_probe_runner_specs() -> None:
    lines = [
        line
        for line in render_probe_spec_text().splitlines()
        if line.startswith("todo-v4-15-app-http|")
    ]
    assert lines == [
        "todo-v4-15-app-http|http|http://todo_v4_15-app${ENV_SUFFIX}:8000/api/canary/status"
        "|200|error|15||todo_v4_15/app",
    ]
    assert "todo-v4-15-app-http|" in render_probe_spec_text(env="production")


def test_todo_signal_is_a_debounced_minute_alert() -> None:
    from common.observability.signal_entries import render_internal_signal_entries

    entries = [
        entry
        for entry in render_internal_signal_entries()
        if entry["signal"] == "todo-v4-15-app-http"
    ]
    assert {(e["environment"], e["signal"]) for e in entries} == {
        ("production", "todo-v4-15-app-http"),
        ("staging", "todo-v4-15-app-http"),
    }
    for entry in entries:
        assert entry["severity"] == "error"
        assert entry["tier"] == "minute" and entry["type"] == "alert"
        assert entry["consecutive_failures"] == 3
        assert entry["renotify_window_sec"] == 0


def test_public_router_does_not_name_the_canary_status() -> None:
    """A second guard on the label itself: the public rule must not mention the path."""
    services = compose_services(ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml")
    labels = services["app"]["labels"]
    public_rules = [
        label
        for label in labels
        if "-public" in label and label.split("=", 1)[0].endswith(".rule")
    ]
    assert len(public_rules) == 1
    assert "canary" not in public_rules[0]


def test_portal_config_template_contains_canary_todo() -> None:
    portal_config = ROOT / "platform/21.portal/config.yml.tmpl"
    parsed = yaml.safe_load(portal_config.read_text(encoding="utf-8"))
    platform_services = next(
        s for s in parsed["services"] if s["name"] == "Platform Services"
    )
    items = {item["name"]: item for item in platform_services["items"]}
    assert "Canary Todo" in items
    assert items["Canary Todo"]["url"] == (
        "https://todo-v4-15{{ENV_DOMAIN_SUFFIX}}.{{INTERNAL_DOMAIN}}"
    )
    assert items["Canary Todo"]["tag"] == "canary"


# ------------------------------------------------------- deploy side of the app contract
# The app side of these contracts lives in infra2-sdk canary/todo/tests/test_canary_depth.py
# (#247). Both sides pin the same values; the staging canary_verify run proves them end to end.
SERVED_PATHS = {
    "/",
    "/index.html",
    "/api/health",
    "/api/canary/status",
    "/api/todos",
    "/api/todos/{todo_id}",
    "/api/todos/summary",
    "/api/auth/me",
}


def test_probe_target_matches_the_compose_container_port_and_app_route() -> None:
    v15_services = compose_services(ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml")
    by_name = {
        probe.name: probe for probe in reg.service_attrs()["todo_v4_15/app"].probes
    }
    probe = by_name["todo-v4-15-app-http"]
    target = urlsplit(probe.target.replace("${ENV_SUFFIX}", "-staging"))
    service = v15_services["app"]
    assert target.scheme == "http", "the probe stays on the Docker network"
    assert target.hostname == service["container_name"].replace(
        "${ENV_SUFFIX}", "-staging"
    )
    assert target.port == int(resolve(service["environment"]["PORT"], {}))
    assert target.path == "/api/canary/status"
    assert target.path in SERVED_PATHS


@pytest.mark.parametrize(
    ("file", "name"),
    [
        ("todo_v4_15/todo_v4_15/10.app/compose.yaml", "app"),
    ],
)
def test_a_4_15_service_names_its_llm_provider_and_model(file, name) -> None:
    """#2181: the 4.15 line of the SDK has no default provider and no default model."""
    env = compose_services(ROOT / file)[name]["environment"]
    assert resolve(env["LLM_PROVIDER"], {}) == "zai"
    assert resolve(env["LLM_SMALL_MODEL"], {}) == "glm-5.3-flash"


@pytest.mark.parametrize(
    ("domain_suffix", "env_suffix"), [("", ""), ("-staging", "-staging")]
)
def test_only_the_health_path_is_served_without_sso(domain_suffix, env_suffix) -> None:
    """Resolve the real routing decision for every path the app serves (Traefik rule
    language and priority order, not substring checks)."""
    service = compose_services(ROOT / "todo_v4_15/todo_v4_15/10.app/compose.yaml")[
        "app"
    ]
    issued = {
        "ENV_DOMAIN_SUFFIX": domain_suffix,
        "ENV_SUFFIX": env_suffix,
        "INTERNAL_DOMAIN": "zitian.party",
    }
    labels = [resolve(label, issued) for label in service["labels"]]
    routers = routers_from_labels(labels)
    host = f"todo-v4-15{domain_suffix}.zitian.party"

    forward_auth = {
        label.split("=", 1)[0].split(".")[3]
        for label in labels
        if ".forwardauth.address=" in label
    }
    assert forward_auth, "the SSO middleware must be declared"

    candidates = sorted(
        SERVED_PATHS
        | {
            "/api/todos/1",
            "/api/canary/status/",
            "/api/canary/status/extra",
            "/api/health/extra",
            "/api/healthz",
            "/api/canary",
        }
    )
    unauthenticated = set()
    for path in candidates:
        router = serving_router(routers, host=host, path=path)
        assert router is not None, (
            f"no router serves {path}; the SSO router must catch all"
        )
        if not any(m.split("@")[0] in forward_auth for m in router.middlewares):
            unauthenticated.add(path)
    assert unauthenticated == {"/api/health"}


def test_the_probe_runner_sees_the_gap_in_its_observed_text() -> None:
    """The runner keeps the first 128 bytes of the body. The canary status document puts
    its classification first (infra2-sdk canary/todo pins that side)."""
    from common.observability.probes import ProbeSpec, run_probe

    body = (
        '{"ok":false,"failed":[],"unconfigured":["s3"],'
        '"gating":["postgres","redis","s3"],"checks":{}}'
    )
    spec = ProbeSpec(
        name="todo-canary-status",
        kind="http",
        target="http://127.0.0.1/api/canary/status",
        expected="200",
        severity="warning",
        timeout_seconds=5,
    )
    result = run_probe(spec, http_get=lambda _url, _timeout: (503, body[:128]))
    assert result.ok is False, "the gap keeps the probe red"
    assert '"unconfigured":["s3"]' in result.observed
    assert '"failed":[]' in result.observed
    assert '"ok":false' in result.observed


def test_todo_v4_15_app_compose_env_overrides_preview_uses_staging_bucket() -> None:
    """PR #2293: Preview envs share the staging bucket and Staging Authentik endpoint."""
    deploy_mod = _load(
        "todo_v4_15_app_deploy",
        ROOT / "todo_v4_15/todo_v4_15/10.app/deploy.py",
    )
    deployer = deploy_mod.AppDeployer()
    assert deployer.compose_env_overrides(
        env="branch-main", domain="zitian.party", env_suffix="-branch-main"
    ) == {
        "S3_BUCKET": "todo-v4-15-staging",
        "AUTHENTIK_ENDPOINT": "http://platform-authentik-server-staging:9000/-/health/live/",
    }
    assert deployer.compose_env_overrides(
        env="staging", domain="zitian.party", env_suffix="-staging"
    ) == {"S3_BUCKET": "todo-v4-15-staging"}
    assert deployer.compose_env_overrides(
        env="production", domain="zitian.party", env_suffix=""
    ) == {"S3_BUCKET": "todo-v4-15"}
