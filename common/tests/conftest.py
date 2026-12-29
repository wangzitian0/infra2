"""Shared test setup for common/tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def load_repo_module(rel_path: str | Path, module_name: str):
    """Load any repo module (including digit-prefixed platform dirs) cleanly."""
    target = Path(rel_path)
    path = target if target.is_absolute() else _REPO_ROOT / target
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader, f"Cannot load module {module_name!r} from {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def second_app(monkeypatch):
    """Register a second App repository, ``alpha_lab``, next to truealpha.

    For tests of the release machinery that need two App repositories: one App's red run,
    pin or Preview must not change the other's. It has registry entries, a service spec,
    a row for the deploy target and a Preview config, and no stack directory.
    """
    import dataclasses

    from common.core import constants
    from common.deploy import (
        contract,
        env_config,
        instance_names,
        preview_leak_check,
        reconcile_iac_inputs,
        v2,
    )

    repo = "wangzitian0/alpha_lab"
    service = "alpha_lab/app"
    entries = (
        (constants.APP_SOURCES, service, repo),
        (constants.APP_REPO_ID_TO_SERVICE, "alpha-lab", service),
        (constants.APP_SDK_LOCKS, service, "apps/backend/uv.lock"),
        (constants.PROJECT_REPOS, "alpha_lab", repo),
    )
    saved = [(mapping, dict(mapping)) for mapping, _, _ in entries]
    for mapping, key, value in entries:
        rows = {key: value, **mapping}
        mapping.clear()
        mapping.update(rows)
    images = ("alpha_lab-backend", "alpha_lab-frontend")
    monkeypatch.setitem(
        contract.SERVICES,
        service,
        dataclasses.replace(
            contract.SERVICES["truealpha/app"],
            key=service,
            base_subdomain="alpha",
            image_repositories=tuple(f"ghcr.io/wangzitian0/{i}" for i in images),
            identity_service_name="alpha_lab-app",
            worker_identity_service_name="",
            companions=(),
        ),
    )
    row = instance_names.AppRow(
        id="alpha_lab",
        repository="alpha-lab",
        path=".",
        stores={"postgres": "own", "redis": "own"},
        images=images,
        host_label="alpha",
    )
    load_app_rows = env_config.load_app_rows
    monkeypatch.setattr(env_config, "load_app_rows", lambda: (*load_app_rows(), row))
    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        service,
        dataclasses.replace(
            env_config._PREVIEW_SERVICE_CONFIGS["truealpha/app"],
            project="alpha_lab",
            slug_prefix="alpha-lab-preview",
        ),
    )
    # These three copy a registry mapping when they are imported.
    monkeypatch.setitem(preview_leak_check.PROJECT_REPOS, "alpha_lab", repo)
    monkeypatch.setitem(v2._SERVICE_REPOS, service, f"https://github.com/{repo}.git")
    monkeypatch.setitem(
        reconcile_iac_inputs.SERVICE_TO_APP_REPO_ID, service, "alpha-lab"
    )
    yield service
    for mapping, rows in saved:
        mapping.clear()
        mapping.update(rows)


def evaluate_keyed_ratchet(
    actual: dict[str, list[str]],
    baseline: dict[str, list[str]],
    keys: tuple[str, ...],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return (new_regressions, stale_baseline_entries) across ratchet keys."""
    regressions: dict[str, list[str]] = {}
    stale: dict[str, list[str]] = {}
    for key in keys:
        actual_set = set(actual.get(key, []))
        base_set = set(baseline.get(key, []))
        added = sorted(actual_set - base_set)
        removed = sorted(base_set - actual_set)
        if added:
            regressions[key] = added
        if removed:
            stale[key] = removed
    return regressions, stale


# The variables that choose the deployment environment of a process. ``get_env`` has no
# default (#1039), so a test that needs an environment sets it, and no test inherits one
# from the developer shell or from an earlier test in the same worker.
_ENVIRONMENT_VARIABLES = (
    "INFRA_ENVIRONMENT",
    "DEPLOY_ENV",
    "ENV_SUFFIX",
    "ENV_DOMAIN_SUFFIX",
)


@pytest.fixture(autouse=True)
def _no_ambient_deployment_environment(monkeypatch):
    from common.core import environ

    for name in _ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    environ.reset_env_cache()
    yield
    environ.reset_env_cache()


def _op_cli_is_absent(argv, *_args, **_kwargs):
    """A runner that behaves as a machine without the ``op`` binary."""
    raise FileNotFoundError(2, "the op CLI is not available in unit tests", argv[0])


@pytest.fixture(autouse=True)
def _stage_records_off_the_worktree(monkeypatch, tmp_path):
    """A test that runs a reconcile writes its stage records into its own directory (#1645)."""
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "stage-records"))


@pytest.fixture(autouse=True)
def _no_github_retry_wait(monkeypatch):
    """A fake GitHub 5xx is sent again without the real backoff wait of ``github_api``."""
    from common.deploy import github_api

    monkeypatch.setattr(github_api, "_sleep", lambda _seconds: None)


@pytest.fixture(autouse=True)
def _no_ambient_op_cli(monkeypatch):
    """Keep unit tests off the 1Password CLI of the developer shell.

    CI has no ``op`` binary, so ``OpSecrets`` reads an empty item there. A shell with ``op``
    made the same tests read the real vault and wait up to 30 s each (#1453). A backend
    built with its own ``runner`` is unchanged."""
    from common.security.backends import OnePasswordBackend

    real_init = OnePasswordBackend.__init__

    def init(self, *args, runner=None, **kwargs):
        runner = _op_cli_is_absent if runner is None else runner
        real_init(self, *args, runner=runner, **kwargs)

    monkeypatch.setattr(OnePasswordBackend, "__init__", init)


@pytest.fixture
def fake_iac_ref_reads_the_working_tree(monkeypatch):
    """promote reads the stack file at iac_ref (#1822 Slice 3, deploy provenance). The
    fake ref ``"b" * 40`` reads the working tree; every other ref reads git."""
    import common.deploy.config_drift as config_drift

    real = config_drift.contents_at_ref
    root = Path(__file__).resolve().parents[2]

    def contents_at_ref(ref, paths):
        if ref != "b" * 40:
            return real(ref, paths)
        return {p: (root / p).read_bytes() for p in paths if (root / p).is_file()}

    monkeypatch.setattr(config_drift, "contents_at_ref", contents_at_ref)


@pytest.fixture(autouse=True)
def _no_live_runner_sdk_check(request, monkeypatch):
    """A reconcile test does not read the live IaC runner ``/health`` (#1822).

    ``common/tests/test_reconcile_runner_sdk.py`` tests the real check; a test whose
    name contains ``runner_sdk`` keeps it."""
    if "runner_sdk" in request.node.name or "runner_sdk" in request.path.name:
        return
    import common.deploy.reconcile_iac_inputs as reconcile

    monkeypatch.setattr(
        reconcile,
        "assert_runner_sdk_covers_ref",
        lambda *_a, **_k: "runner SDK check stubbed in unit tests",
    )


@pytest.fixture(autouse=True)
def _no_live_served_release_read(request, monkeypatch):
    """A reconcile test does not read the health route of an App (#2545): each App serves
    its pin in ``harness/repos.yaml`` of the repo root of the call. A test whose name
    contains ``served_release`` keeps the real read and fakes the GET itself."""
    if "served_release" in request.node.name:
        return
    import common.deploy.reconcile_iac_inputs as reconcile

    def served(repo_root, services, **_kwargs):
        pins = reconcile.load_app_release_tags(repo_root)
        return {
            s: (pins.get(s, ""), "" if pins.get(s) else "no pin in the test")
            for s in services
        }

    monkeypatch.setattr(reconcile, "served_release_tags", served)


@pytest.fixture(autouse=True)
def _no_live_public_path_checks(request, monkeypatch):
    """A reconcile test does not reach the public Canary domain (#2194): neither the edge
    check of `pre` nor the result check after a deploy.

    A test whose name or file name contains ``public_edge``, ``origin_reachable`` or
    ``public_ingress`` keeps the real check."""
    import common.deploy.reconcile_iac_inputs as reconcile

    names = f"{request.node.name} {request.path.name}"
    if "public_edge" not in names:
        monkeypatch.setattr(
            reconcile,
            "check_public_edge",
            lambda *_a, **_k: "public edge check stubbed in unit tests",
        )
    if "origin_reachable" not in names:
        monkeypatch.setattr(
            reconcile,
            "check_origin_reachable",
            lambda *_a, **_k: "origin check stubbed in unit tests",
        )
    if "app_provisioned" not in names:
        monkeypatch.setattr(
            reconcile,
            "check_apps_provisioned",
            lambda *_a, **_k: "app provisioning check stubbed in unit tests",
        )
    if "public_ingress" not in names:
        monkeypatch.setattr(
            reconcile,
            "check_public_ingress",
            lambda *_a, **_k: "public ingress check stubbed in unit tests",
        )
    if "env_shared_parity" not in names:
        monkeypatch.setattr(
            reconcile,
            "check_env_shared_staging_parity",
            lambda *_a, **_k: [],
        )
