"""Bootstrap service health contract tests."""

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]

CRITICAL_BOOTSTRAP_SERVICES = {
    "bootstrap/04.1password/compose.yaml": {
        "op-connect-api": {
            "healthcheck_contains": [
                "/usr/local/bin/op-connect-healthcheck",
                "sqlite:ACTIVE",
                "sync:ACTIVE",
            ],
        },
        "op-connect-sync": {
            "healthcheck_contains": [
                "/usr/local/bin/op-connect-healthcheck",
                "sync:ACTIVE",
            ],
        },
    },
    "bootstrap/05.vault/compose.yaml": {
        "vault": {
            "healthcheck_contains": [
                "vault",
                "status",
                "-address=http://127.0.0.1:8200",
            ],
        },
        "unsealer": {
            "healthcheck_contains": ["/tmp/.unsealer_ok"],
        },
    },
}


def _compose(path: str) -> dict:
    with (ROOT / path).open() as handle:
        return yaml.safe_load(handle)


def _healthcheck_test(service: dict) -> str:
    test = service.get("healthcheck", {}).get("test", [])
    if isinstance(test, str):
        return test
    return " ".join(str(part) for part in test)


def _assert_pinned_image(service_name: str, service: dict):
    image = service.get("image")
    build = service.get("build")

    assert image or build, f"{service_name} must declare an image or build"

    if image:
        assert ":latest" not in image, f"{service_name} must not use latest image tags"
        assert "${" not in image, (
            f"{service_name} image must be pinned, not env-substituted"
        )
        assert ":" in image, f"{service_name} image must include an explicit tag"

    if build:
        args = build.get("args", {}) if isinstance(build, dict) else {}
        if "1password" in service_name:
            assert args.get("OP_CONNECT_VERSION") == "1.8.2"


def test_critical_bootstrap_services_have_health_restart_logging_and_pinned_images():
    for compose_path, services in CRITICAL_BOOTSTRAP_SERVICES.items():
        compose = _compose(compose_path)
        compose_services = compose["services"]

        for service_name, expected in services.items():
            service = compose_services[service_name]

            assert service.get("restart") in {"always", "unless-stopped"}
            assert "healthcheck" in service
            assert service.get("logging", {}).get("driver") == "json-file"
            assert service.get("logging", {}).get("options", {}).get("max-size")
            assert service.get("logging", {}).get("options", {}).get("max-file")

            _assert_pinned_image(service_name, service)

            healthcheck = _healthcheck_test(service)
            for expected_part in expected["healthcheck_contains"]:
                assert expected_part in healthcheck


def test_iac_runner_services_have_log_rotation():
    """L0 iac-runner was the one compose missing log rotation -> unbounded json-file growth.
    Lock json-file + max-size + max-file on both its services. (It builds from source with a
    ${GIT_SHA} image, so it does not fit the pinned-image critical-services test above.)"""
    compose = _compose("bootstrap/06.iac_runner/compose.yaml")
    for name in ("vault-agent", "iac-runner"):
        logging = compose["services"][name].get("logging", {})
        assert logging.get("driver") == "json-file", name
        assert logging.get("options", {}).get("max-size"), name
        assert logging.get("options", {}).get("max-file"), name


def test_1password_deploy_initializes_authenticated_connect_sync() -> None:
    """Infra-011.2: Connect deploy must not stop at unauthenticated /health."""
    tasks = (ROOT / "bootstrap/04.1password/tasks.py").read_text(encoding="utf-8")

    assert "infra2.0 Access Token: infra2.0" in tasks
    assert "--fields label=credential --reveal" in tasks
    assert "/v1/vaults" in tasks
    assert "sync did not become active" in tasks
    assert "TOKEN_NEEDED" in tasks


def test_unsealer_returns_true_only_when_unsealed(monkeypatch) -> None:
    import importlib.util
    import types

    path = ROOT / "bootstrap/05.vault/unsealer.py"
    spec = importlib.util.spec_from_file_location("vault_unsealer", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Resp:
        def __init__(self, payload: dict):
            self._payload = payload

        def json(self) -> dict:
            return self._payload

    class _Client:
        def __init__(self, payload: dict):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, _url: str):
            return _Resp(self._payload)

    monkeypatch.setattr(
        mod,
        "httpx",
        types.SimpleNamespace(Client=lambda **_k: _Client({"sealed": False})),
    )
    assert mod.unseal() is True

    def _boom(**_k):
        raise RuntimeError("vault down")

    monkeypatch.setattr(mod, "httpx", types.SimpleNamespace(Client=_boom))
    assert mod.unseal() is False
