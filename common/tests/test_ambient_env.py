"""`clear_telemetry_env` keeps the telemetry variables of a developer shell out of the app tests.

`init_service` reads the tier, the service name and the version.
The infra2-sdk retires the aliases `ENV`, `APP_ENV` and `IMAGE_TAG` (infra2#1823 N1): the SDK
does not read them, so a value of a retired name in the shell cannot change the tier or the
version.
The helper removes every variable and alias that the SDK contract declares, and every name
that starts with `OTEL_`.
It does not touch other variables, such as `REDIS_HOST` (#1209, #1238).
These tests take the names from the contract. An SDK release that adds a name needs no edit
here. A release that drops a name checked by
`test_the_contract_declares_the_names_these_tests_rely_on` needs one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from infra2_sdk.config import (
    EnvironmentTier,
    RuntimeEnvKey,
    resolve_tier,
)
from infra2_sdk.service import init_service

from common.tests import ambient_env
from common.tests.ambient_env import clear_telemetry_env, load_shared_env_contract


def _declared() -> dict[str, tuple[str, ...]]:
    """Each runtime/telemetry variable of the SDK contract with its aliases."""
    groups = load_shared_env_contract().get("groups") or {}
    return {
        variable["name"]: tuple(variable.get("aliases") or ())
        for group_name in ("runtime", "runtime_identity", "telemetry")
        for variable in (groups.get(group_name) or ())
    }


def _declared_names() -> list[str]:
    """Every variable and every alias of the SDK contract."""
    declared = _declared()
    aliases = {alias for names in declared.values() for alias in names}
    return sorted({*declared, *aliases})


_RETIRED = ("ENV", "APP_ENV", "IMAGE_TAG")


def test_the_contract_declares_the_names_these_tests_rely_on() -> None:
    """The cases below come from the contract. A read that gave no name would leave them
    with nothing to check. The contract declares no retired name, not even as an alias."""
    declared = _declared()
    assert {"ENVIRONMENT", "SERVICE_VERSION"} <= set(declared)
    assert [name for name in _RETIRED if name in _declared_names()] == []


@pytest.mark.parametrize("name", [*_declared_names(), "OTEL_NOT_IN_THE_CONTRACT"])
def test_the_helper_removes_the_name(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "from-the-shell")

    clear_telemetry_env(monkeypatch)

    assert name not in os.environ


def test_the_helper_reads_the_contract_and_keeps_no_list_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK release can add or drop names. The helper must follow the contract it gets.
    A name that this contract does not declare stays."""
    contract = {
        "schema_version": 2,
        "groups": {
            "runtime": [
                {
                    "name": "INFRA2_TEST_VARIABLE",
                    "aliases": ["INFRA2_TEST_ALIAS"],
                    "sensitive": False,
                }
            ]
        },
    }
    others = [name for name in _declared_names() if not name.startswith("OTEL_")]
    monkeypatch.setattr(ambient_env, "load_shared_env_contract", lambda: contract)
    monkeypatch.setenv("INFRA2_TEST_VARIABLE", "one")
    monkeypatch.setenv("INFRA2_TEST_ALIAS", "two")
    for name in others:
        monkeypatch.setenv(name, "kept")

    clear_telemetry_env(monkeypatch)

    assert "INFRA2_TEST_VARIABLE" not in os.environ
    assert "INFRA2_TEST_ALIAS" not in os.environ
    assert [name for name in others if os.environ.get(name) != "kept"] == []


def test_a_retired_shell_alias_cannot_change_the_tier_a_test_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `APP_ENV=production` and `ENV=production` left in the shell,
    `ENVIRONMENT=local_test` gives the tier `local_test`: the SDK reads no retired name."""
    clear_telemetry_env(monkeypatch)
    # The helper removes only contract names, so the retired names stay in the shell.
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("ENVIRONMENT", "local_test")

    assert (
        resolve_tier(os.environ.get(RuntimeEnvKey.ENVIRONMENT.value))
        is EnvironmentTier.LOCAL_TEST
    )
    from fastapi import FastAPI

    app = FastAPI()
    init_service(app, "ambient-env-tier-test")
    routes = {route.path for route in app.routes}
    assert "/health" in routes
    assert not {"/livez", "/readyz"} & routes


_VERSION_SCRIPT = """
import json, os, sys

from fastapi import FastAPI
from infra2_sdk.service import init_service
from opentelemetry import trace

app = FastAPI()
init_service(app, "ambient-env-test")
resource = getattr(trace.get_tracer_provider(), "resource", None)
version = resource.attributes.get("service.version") if resource is not None else None
routes = sorted(route.path for route in app.routes)
sys.stdout.write(json.dumps({"routes": routes, "service.version": version}) + "\\n")
sys.stdout.flush()
# the OTLP exporter points at a closed port: exit with no flush
os._exit(0)
"""


@pytest.mark.parametrize(
    ("service_version", "expected"),
    [("1.0.0", "1.0.0"), (None, "unknown")],
    ids=["service-version-set", "service-version-unset"],
)
def test_a_retired_shell_version_alias_cannot_change_the_version(
    monkeypatch: pytest.MonkeyPatch, service_version: str | None, expected: str
) -> None:
    """With the retired `IMAGE_TAG=2.0.0` in the shell, the telemetry resource states
    `service.version` from `SERVICE_VERSION`, or `unknown` without it: the SDK does not read
    `IMAGE_TAG`, not even as a fallback. OpenTelemetry sets the global providers once per
    process, so the start runs in a child process that exits with no flush."""
    clear_telemetry_env(monkeypatch)
    monkeypatch.setenv("IMAGE_TAG", "2.0.0")
    if service_version is not None:
        monkeypatch.setenv("SERVICE_VERSION", service_version)
    monkeypatch.setenv("ENVIRONMENT", "local_test")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    result = subprocess.run(
        [sys.executable, "-c", _VERSION_SCRIPT],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = [
        line for line in result.stdout.splitlines() if line.startswith('{"routes"')
    ]
    started = json.loads(lines[-1])
    assert started["service.version"] == expected
    assert "/health" in started["routes"]
    assert not {"/livez", "/readyz"} & set(started["routes"])
