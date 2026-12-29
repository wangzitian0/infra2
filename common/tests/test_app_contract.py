"""Contract preflight, Vault Agent template rendering, and SDK hook scheduling tests (#1297, #1320, #1416)."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest

from common.deploy import app_contract
from common.deploy.release_markers import newest_release_tag, production_marker
from common.deploy.evidence import DeployRequest
from common.deploy.stage_hooks import HookRunResult
from common.security.manifest_model import EnvironmentField, EnvironmentManifest
from infra2_sdk.delivery import RuntimeHooksManifest

TA_REPO = "wangzitian0/truealpha"
FR_REPO = "wangzitian0/finance_report"
RELEASE_SHA = "dd066f62" + "0" * 32
UPSTREAM_PATH = "apps/data-engine/required-env.generated.json"
APP_WEB_UPSTREAM = "apps/app-web/required-env.manifest.json"
LLM_UPSTREAM = "apps/llm-service/required-env.generated.json"
FR_UPSTREAM = "common/runtime/required-env.generated.json"
STACK_PATH = "truealpha/truealpha/20.data_engine/env.manifest.json"
APP_STACK_PATH = "truealpha/truealpha/10.app/env.manifest.json"
FR_STACK_PATH = "finance_report/finance_report/10.app/env.manifest.json"
RELEASE_URL = (
    f"https://raw.githubusercontent.com/{TA_REPO}/{RELEASE_SHA}/{UPSTREAM_PATH}"
)
APP_WEB_URL = (
    f"https://raw.githubusercontent.com/{TA_REPO}/{RELEASE_SHA}/{APP_WEB_UPSTREAM}"
)
LLM_URL = f"https://raw.githubusercontent.com/{TA_REPO}/{RELEASE_SHA}/{LLM_UPSTREAM}"
FR_RELEASE_URL = (
    f"https://raw.githubusercontent.com/{FR_REPO}/{RELEASE_SHA}/{FR_UPSTREAM}"
)

TA_APP_POLICY = (
    'path "secret/data/truealpha/{{env}}/app" { capabilities = ["read"] }\n'
    'path "secret/metadata/truealpha/{{env}}/app" { capabilities = ["read", "list"] }\n'
    'path "secret/data/truealpha/staging/app" { capabilities = ["read"] }\n'
    'path "secret/metadata/truealpha/staging/app" { capabilities = ["read", "list"] }\n'
    'path "secret/data/truealpha/{{env}}/data_engine" { capabilities = ["read"] }\n'
    'path "secret/metadata/truealpha/{{env}}/data_engine" { capabilities = ["read", "list"] }\n'
    'path "auth/token/renew-self" { capabilities = ["update"] }\n'
    'path "auth/token/lookup-self" { capabilities = ["read"] }\n'
)
FR_POLICY = (
    'path "secret/data/finance_report/{{env}}/app" { capabilities = ["read"] }\n'
    'path "secret/metadata/finance_report/{{env}}/app" { capabilities = ["read", "list"] }\n'
    'path "secret/data/finance_report/staging/app" { capabilities = ["read"] }\n'
    'path "secret/metadata/finance_report/staging/app" { capabilities = ["read", "list"] }\n'
    'path "auth/token/renew-self" { capabilities = ["update"] }\n'
    'path "auth/token/lookup-self" { capabilities = ["read"] }\n'
)


def _field(env: str, source: str = "code", **overrides) -> EnvironmentField:
    return EnvironmentField(field=env.lower(), env=env, source=source, **overrides)


def _manifest(*fields: EnvironmentField) -> bytes:
    manifest = EnvironmentManifest(source=UPSTREAM_PATH, fields=tuple(fields))
    return (json.dumps(manifest.to_dict(), indent=2) + "\n").encode()


DATABASE = _field("DATABASE_URL", "human")
BEARER = _field("MCP_BEARER_TOKEN", "runtime", sensitive=True)
DECISION_FLAG = _field("ENABLE_REALTIME_QUOTES", "decision")


def _git(root: Path, *args: str) -> None:
    command = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*command, *args], check=True, capture_output=True)


def _infra2_checkout(
    root: Path,
    releases: list[tuple[bytes | None, tuple[str, ...]]],
    *,
    app_stack: bytes | None = None,
    policy: str = TA_APP_POLICY,
    annotated: tuple[str, ...] = (),
):
    """Build a git checkout whose commits carry the stack manifests and Vault policies."""
    _git(root, "init", "-q", "-b", "main")
    default_app_stack = app_stack if app_stack is not None else _manifest(DATABASE)
    for index, (stack_bytes, tags_here) in enumerate(releases):
        if stack_bytes is not None:
            for path, content in (
                (STACK_PATH, stack_bytes),
                (APP_STACK_PATH, default_app_stack),
                (FR_STACK_PATH, _manifest(DATABASE)),
            ):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            for policy_path, text in (
                ("truealpha/truealpha/10.app/vault-policy.hcl", policy),
                ("truealpha/truealpha/20.data_engine/vault-policy.hcl", policy),
                ("finance_report/finance_report/10.app/vault-policy.hcl", FR_POLICY),
            ):
                target = root / policy_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        (root / "marker.txt").write_text(str(index), encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", f"release {index}")
        for tag in tags_here:
            _git(
                root,
                *(("tag", "-a", tag, "-m", tag) if tag in annotated else ("tag", tag)),
            )
    return root


def _request(*, production: bool = False, **overrides) -> dict:
    repo = str(overrides.get("source_repository", TA_REPO))
    base = {
        "contract_version": 1,
        "request_id": "req-12345678",
        "operation": "deploy",
        "service": "truealpha/app",
        "deploy_type": "prod" if production else "staging",
        "version_ref": "v0.2.13",
        "source_repository": repo,
        "source_sha": RELEASE_SHA,
        "evidence": {
            "source_run_url": f"https://github.com/{repo}/actions/runs/100",
            "source_run_id": "100",
            "staging_run_url": f"https://github.com/{repo}/actions/runs/101"
            if production
            else "",
            "reviewed_change_url": f"https://github.com/{repo}/pull/10"
            if production
            else "",
        },
    }
    base.update(overrides)
    return base


def _manifest_map(
    release: bytes,
    *,
    app_web: bytes | None = None,
    llm: bytes | None = None,
    fr: bytes | None = None,
) -> dict[str, bytes]:
    return {
        RELEASE_URL: release,
        APP_WEB_URL: app_web if app_web is not None else _manifest(DATABASE),
        LLM_URL: llm if llm is not None else _manifest(DATABASE),
        FR_RELEASE_URL: fr if fr is not None else _manifest(DATABASE),
    }


def _select_ref(root: Path, deploy_type: str) -> str:
    if deploy_type not in ("staging", "prod", "production"):
        return "main"
    if deploy_type in ("prod", "production"):
        return production_marker(repo_root=root)
    return newest_release_tag(repo_root=root)


def _preflight(
    root: Path,
    release: bytes,
    *,
    production: bool = False,
    app_web: bytes | None = None,
    llm: bytes | None = None,
    fr: bytes | None = None,
    **overrides,
) -> tuple[str, dict[str, str]]:
    bodies = _manifest_map(release, app_web=app_web, llm=llm, fr=fr)
    req_dict = _request(production=production, **overrides)
    request = DeployRequest.from_dict(req_dict)
    iac_ref = _select_ref(root, request.deploy_type.value)
    rendered = app_contract.verify_app_manifests(
        request,
        repo_root=root,
        iac_ref=iac_ref,
        manifest_fetcher=bodies.__getitem__,
    )
    return iac_ref, rendered


def test_preflight_ignores_a_release_change_in_code_fields(tmp_path: Path) -> None:
    """Staging v0.2.29 was refused because truealpha#1461 removed a ``code`` field."""
    root = _infra2_checkout(
        tmp_path,
        [(_manifest(DATABASE, _field("MOOMOO_MONTHLY_CALL_BUDGET")), ("v1.0.0",))],
    )
    release = _manifest(
        DATABASE,
        _field("MOOMOO_KLINE_QUOTA", description="renamed", group="Quota"),
    )
    iac_ref, _ = _preflight(root, release)
    assert iac_ref == "v1.0.0"


def test_preflight_passes_when_infra2_supplies_more_than_the_release_needs(
    tmp_path: Path,
) -> None:
    """Staging v0.2.28 predates a stack field. infra2 supplies it extra."""
    root = _infra2_checkout(
        tmp_path, [(_manifest(DATABASE, DECISION_FLAG), ("v1.0.0",))]
    )
    iac_ref, _ = _preflight(root, _manifest(DATABASE))
    assert iac_ref == "v1.0.0"


def test_replay_2026_10_19_sec_user_agent_renders_into_vault_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay of 2026-10-19 (#1320): truealpha#1382 tightened SEC_USER_AGENT in the release
    manifest without a manual sync in infra2. The Vault Agent template renders SEC_USER_AGENT
    directly from the deployed release manifest and set_template_env exports VAULT_SECRETS_TEMPLATE."""
    stack_before_sync = _manifest(
        DATABASE,
        _field("SEC_USER_AGENT", "human", empty_ok=True),
    )
    root = _infra2_checkout(tmp_path, [(stack_before_sync, ("v1.0.0",))])
    release_1382 = _manifest(
        DATABASE,
        _field("SEC_USER_AGENT", "human", empty_ok=False),
    )
    iac_ref, rendered = _preflight(root, release_1382)
    assert iac_ref == "v1.0.0"
    de_template = rendered["truealpha/data_engine"]
    assert 'SEC_USER_AGENT={{ printf "%q" .Data.data.SEC_USER_AGENT }}' in de_template

    monkeypatch.delenv("VAULT_SECRETS_TEMPLATE", raising=False)
    app_contract.set_template_env(de_template)
    raw_b64 = os.environ.get("VAULT_SECRETS_TEMPLATE", "")
    decoded = base64.b64decode(raw_b64).decode("utf-8")
    assert "SEC_USER_AGENT" in decoded
    app_contract.set_template_env(None)
    assert "VAULT_SECRETS_TEMPLATE" not in os.environ


@pytest.mark.parametrize(
    "service, repo, secret_name",
    [
        ("truealpha/app", TA_REPO, "TA_NEW_VAULT_SECRET"),
        ("finance_report/app", FR_REPO, "FR_NEW_VAULT_SECRET"),
    ],
)
def test_release_manifest_adding_vault_variable_renders_without_manual_sync(
    tmp_path: Path, service: str, repo: str, secret_name: str
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    added = _manifest(DATABASE, _field(secret_name, "human"))
    _, rendered = _preflight(
        root,
        _manifest(DATABASE),
        app_web=added if service == "truealpha/app" else None,
        fr=added if service == "finance_report/app" else None,
        service=service,
        source_repository=repo,
    )
    assert secret_name in rendered[service]


def test_preflight_refuses_when_release_manifest_needs_vault_path_outside_policy(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    redis_secret = _manifest(
        DATABASE,
        _field(
            "REDIS_PASSWORD",
            "runtime",
            provided_by="truealpha/redis:REDIS_PASSWORD",
        ),
    )
    with pytest.raises(
        ValueError,
        match=r"secret/data/truealpha/\{\{env\}\}/redis.*vault-policy\.hcl",
    ):
        _preflight(root, redis_secret)


def test_preflight_reads_vault_policy_at_iac_ref_not_head(tmp_path: Path) -> None:
    root = _infra2_checkout(
        tmp_path,
        [(_manifest(DATABASE), ("v1.2.46", "production/v1.2.46"))],
    )
    extended_policy = (
        TA_APP_POLICY
        + 'path "secret/data/truealpha/{{env}}/redis" { capabilities = ["read"] }\n'
        + 'path "secret/metadata/truealpha/{{env}}/redis" { capabilities = ["read", "list"] }\n'
    )
    (root / "truealpha/truealpha/20.data_engine/vault-policy.hcl").write_text(
        extended_policy, encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "grant redis path on main")
    _git(root, "tag", "v1.2.47")
    redis_secret = _manifest(
        DATABASE,
        _field(
            "REDIS_PASSWORD",
            "runtime",
            provided_by="truealpha/redis:REDIS_PASSWORD",
        ),
    )
    with pytest.raises(
        ValueError,
        match=r"secret/data/truealpha/\{\{env\}\}/redis.*vault-policy\.hcl",
    ):
        _preflight(root, redis_secret, production=True)
    staging_ref, rendered = _preflight(root, redis_secret)
    assert staging_ref == "v1.2.47"
    assert "REDIS_PASSWORD" in rendered["truealpha/data_engine"]


def test_preflight_refuses_a_compose_field_that_infra2_does_not_supply(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    release = _manifest(DATABASE, DECISION_FLAG)
    with pytest.raises(ValueError) as refusal:
        _preflight(root, release)
    message = str(refusal.value)
    assert "ENABLE_REALTIME_QUOTES" in message
    assert "DATABASE_URL" not in message
    assert STACK_PATH in message
    assert UPSTREAM_PATH in message
    assert "env.manifest.json" in message
    assert "--sync" not in message


def test_preflight_counts_a_variable_that_a_stack_manifest_supplies(
    tmp_path: Path,
) -> None:
    wanted = _field("RELEASE_MANIFEST_ID", "release", injected=True)
    (tmp_path / "with").mkdir()
    (tmp_path / "bare").mkdir()
    supplied = _infra2_checkout(
        tmp_path / "with",
        [(_manifest(DATABASE, wanted), ("v1.0.0",))],
    )
    iac_ref, _ = _preflight(supplied, _manifest(DATABASE, wanted))
    assert iac_ref == "v1.0.0"
    bare = _infra2_checkout(tmp_path / "bare", [(_manifest(DATABASE), ("v1.0.0",))])
    with pytest.raises(ValueError, match="RELEASE_MANIFEST_ID"):
        _preflight(bare, _manifest(DATABASE, wanted))


@pytest.mark.parametrize(
    "attribute, theirs, ours",
    [
        ("source", "release", "decision"),
        ("empty_ok", True, False),
        ("store_key", "OTHER", ""),
        ("scope", "project", "env"),
        ("injected", True, False),
        ("aliases", ("OLD_NAME",), ()),
    ],
)
def test_preflight_refuses_a_compose_field_whose_supply_attribute_differs(
    tmp_path: Path, attribute: str, theirs: object, ours: object
) -> None:
    kept = _field(
        "APP_TOGGLE", "decision", **({} if attribute == "source" else {attribute: ours})
    )
    changed = _field("APP_TOGGLE", "release" if attribute == "source" else "decision")
    if attribute != "source":
        changed = _field("APP_TOGGLE", "decision", **{attribute: theirs})
    root = _infra2_checkout(tmp_path, [(_manifest(kept), ("v1.0.0",))])
    with pytest.raises(ValueError, match=f"APP_TOGGLE.*{attribute}"):
        _preflight(root, _manifest(changed))


@pytest.mark.parametrize(
    "attribute, theirs",
    [
        ("description", "now documented"),
        ("group", "analytics"),
        ("sensitive", True),
        ("has_default", False),
        ("ci", "allowed"),
    ],
)
def test_preflight_ignores_attributes_infra2_never_reads(
    tmp_path: Path, attribute: str, theirs: object
) -> None:
    root = _infra2_checkout(
        tmp_path, [(_manifest(_field("APP_TOGGLE", "decision")), ("v1.0.0",))]
    )
    release = _manifest(_field("APP_TOGGLE", "decision", **{attribute: theirs}))
    iac_ref, _ = _preflight(root, release)
    assert iac_ref == "v1.0.0"


@pytest.mark.parametrize("attribute", ["injected", "required"])
def test_preflight_refuses_a_code_field_that_the_image_cannot_start_without(
    tmp_path: Path, attribute: str
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    release = _manifest(DATABASE, _field("NEW_ENDPOINT", **{attribute: True}))
    with pytest.raises(ValueError, match="NEW_ENDPOINT"):
        _preflight(root, release)
    plain = _manifest(DATABASE, _field("NEW_ENDPOINT"))
    iac_ref, _ = _preflight(root, plain)
    assert iac_ref == "v1.0.0"


def test_a_lagging_production_marker_asks_for_a_promotion_not_a_sync(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(
        tmp_path,
        [
            (_manifest(DATABASE), ("v1.2.46", "production/v1.2.46")),
            (_manifest(DATABASE, DECISION_FLAG), ("v1.2.47",)),
        ],
    )
    with pytest.raises(ValueError) as refusal:
        _preflight(root, _manifest(DATABASE, DECISION_FLAG), production=True)
    message = str(refusal.value)
    assert "ENABLE_REALTIME_QUOTES" in message
    assert "v1.2.46" in message
    assert "promote infra2 to production" in message
    assert "Reconcile IaC Inputs with promote_prod" in message
    assert "--sync" not in message
    assert "secrets_render" not in message


def test_a_lagging_staging_release_asks_for_a_release_not_a_sync(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(
        tmp_path,
        [
            (_manifest(DATABASE), ("v1.2.46",)),
            (_manifest(DATABASE, DECISION_FLAG), ()),
        ],
    )
    with pytest.raises(ValueError) as refusal:
        _preflight(root, _manifest(DATABASE, DECISION_FLAG))
    message = str(refusal.value)
    assert "ENABLE_REALTIME_QUOTES" in message
    assert "cut an infra2 release" in message.lower()
    assert "--sync" not in message


def test_preflight_runs_at_the_marker_not_at_main(tmp_path: Path) -> None:
    root = _infra2_checkout(
        tmp_path,
        [
            (_manifest(DATABASE, DECISION_FLAG), ("v1.2.46", "production/v1.2.46")),
            (_manifest(DATABASE), ("v1.2.47",)),
        ],
        annotated=("v1.2.46",),
    )
    prod_ref, _ = _preflight(root, _manifest(DATABASE, DECISION_FLAG), production=True)
    assert prod_ref == "v1.2.46"
    staging_ref, _ = _preflight(root, _manifest(DATABASE))
    assert staging_ref == "v1.2.47"


def test_preflight_at_main_reads_the_checkout(tmp_path: Path) -> None:
    from common.security.manifest_model import BindingGap

    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    preview = {"deploy_type": "preview/branch", "version_ref": "main"}
    iac_ref, _ = _preflight(root, _manifest(DATABASE), **preview)
    assert iac_ref == "main"
    with pytest.raises(BindingGap, match="ENABLE_REALTIME_QUOTES"):
        _preflight(root, _manifest(DATABASE, DECISION_FLAG), **preview)


def test_a_rollback_is_checked_and_a_removal_is_not(tmp_path: Path) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    unmet = _manifest(DATABASE, DECISION_FLAG)
    with pytest.raises(ValueError, match="ENABLE_REALTIME_QUOTES"):
        _preflight(root, unmet, operation="rollback")
    removal = {
        "operation": "remove",
        "deploy_type": "preview/branch",
        "version_ref": "main",
    }
    iac_ref, rendered = _preflight(root, b"never fetched", **removal)
    assert iac_ref == "main"
    assert rendered == {}


def test_preflight_checks_every_manifest_of_the_app(tmp_path: Path) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    with pytest.raises(ValueError) as refusal:
        _preflight(
            root,
            _manifest(DATABASE),
            llm=_manifest(DATABASE, _field("LLM_MODEL_TIER", "decision")),
        )
    message = str(refusal.value)
    assert LLM_UPSTREAM in message and "LLM_MODEL_TIER" in message
    assert UPSTREAM_PATH not in message


def test_preflight_refuses_a_release_manifest_that_cannot_be_fetched(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])

    def unreachable(url: str) -> bytes:
        raise SystemExit(f"fetching {url} failed: HTTP 404")

    with pytest.raises(ValueError, match="failed to fetch manifest"):
        app_contract.verify_app_manifests(
            DeployRequest.from_dict(_request()),
            repo_root=root,
            iac_ref="v1.0.0",
            manifest_fetcher=unreachable,
        )


def test_preflight_fails_closed_when_the_infra2_release_has_no_stack_manifest(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(
        tmp_path,
        [(None, ("v1.2.46",)), (_manifest(DATABASE), ())],
    )
    with pytest.raises(ValueError, match=r"v1\.2\.46.*env\.manifest\.json"):
        _preflight(root, _manifest(DATABASE))


@pytest.mark.parametrize(
    "release",
    [b"", b"not json", b'{"vars": ["APP_URL"]}\n', _manifest()],
    ids=["empty", "not-json", "not-a-manifest", "no-fields"],
)
def test_preflight_refuses_a_release_manifest_that_is_not_a_manifest(
    tmp_path: Path, release: bytes
) -> None:
    root = _infra2_checkout(tmp_path, [(_manifest(DATABASE), ("v1.0.0",))])
    with pytest.raises(
        ValueError, match=r"apps/data-engine/required-env\.generated\.json"
    ):
        _preflight(root, release)


def test_preflight_refuses_an_infra2_stack_manifest_that_is_not_a_manifest(
    tmp_path: Path,
) -> None:
    root = _infra2_checkout(tmp_path, [(b'{"vars": []}\n', ("v1.0.0",))])
    with pytest.raises(ValueError, match=STACK_PATH):
        _preflight(root, _manifest(DATABASE))


def test_first_diagnostic_line_skips_python_warning_noise() -> None:
    from common.deploy.stage_hooks import _first_diagnostic_line

    stderr = (
        "/app/.venv/lib/python3.12/site-packages/pkg.py:12: DeprecationWarning: old api\n"
        "  warnings.warn('old', DeprecationWarning)\n"
        "PytestDeprecationWarning: pytest-asyncio config unset\n"
        "AssertionError: staging smoke health returned 503\n"
        "extra traceback context\n"
    )
    assert (
        _first_diagnostic_line(stderr, "", "fallback")
        == "AssertionError: staging smoke health returned 503"
    )
    assert (
        _first_diagnostic_line("UserWarning: heads up\n", "", "fallback")
        == "UserWarning: heads up"
    )


def test_first_diagnostic_line_names_the_failed_route_of_a_smoke_walk() -> None:
    """#2518: the record of a red `walk_tree` said `3 route(s) failed live smoke checks` and
    named no route (single-gate runs 50214890374, 50217391105, 50228440282). The walk prints
    a `FAIL <what>` line on stdout for each failed route, as jest does for a failed file."""
    from common.deploy.stage_hooks import _first_diagnostic_line

    stdout = (
        "ok   [member] /panel/coverage\n"
        "FAIL [member] /library/reports — status 504; console.error: fetch failed\n"
        "FAIL [admin] /admin/datahub — no heading within 15 s\n"
    )
    stderr = "3 route(s) failed live smoke checks\n"
    assert (
        _first_diagnostic_line(stderr, stdout, "fallback")
        == "FAIL [member] /library/reports — status 504; console.error: fetch failed"
    )
    # An error line still comes first, and a word that only starts with FAIL is not one.
    assert _first_diagnostic_line("Error: boom\n", stdout, "fallback") == "Error: boom"
    assert _first_diagnostic_line("FAILURES: 0 of 3\n", "", "x") == "FAILURES: 0 of 3"


def test_fetch_and_execute_app_hook_slot(tmp_path: Path) -> None:
    raw_hooks = {
        "schema_version": 3,
        "service": "truealpha/app",
        "checks": [
            {
                "id": slot,
                "argv": ["python3", "-c", "print('ok')"],
                "needs": ["code", "running_service"],
                "writes": False,
                "accepts_scale": False,
                "timeout_seconds": 30,
            }
            for slot in app_contract.HOOK_SLOTS
        ],
    }
    manifest_bytes = json.dumps(raw_hooks).encode("utf-8")
    manifest = app_contract.fetch_hooks_manifest(
        "truealpha/app",
        RELEASE_SHA,
        manifest_fetcher=lambda _url: manifest_bytes,
    )
    assert isinstance(manifest, RuntimeHooksManifest)
    assert tuple(check.id for check in manifest.checks) == app_contract.HOOK_SLOTS

    result = app_contract.execute_app_hook_slot(
        manifest,
        "smoke",
        app_url="https://truealpha-staging.zitian.party",
        environment="staging",
        version_ref="v0.2.77",
        cwd=tmp_path,
    )
    assert isinstance(result, HookRunResult)
    assert result.status == "pass"
    assert result.exit_code == 0


def test_execute_app_hook_slot_passes_the_segment_checks_to_run_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2545: ``only`` reaches ``run_cell``, which runs that subset of the cell."""
    manifest = RuntimeHooksManifest.from_dict(
        {
            "schema_version": 3,
            "service": "svc/app",
            "checks": [
                {
                    "id": check_id,
                    "argv": ["python3", "-c", "print('ok')"],
                    "needs": ["running_service"],
                    "timeout_seconds": 30,
                    "cells": ["scheduled_audit"],
                }
                for check_id in ("a", "b")
            ],
        }
    )
    seen: dict[str, object] = {}

    def fake_run_cell(_manifest, slot, **kwargs):
        seen.update(kwargs, slot=slot)
        return "ran"

    monkeypatch.setattr(app_contract, "run_cell", fake_run_cell)
    monkeypatch.setattr(app_contract, "app_hook_sdk_requirement", lambda *_a: "")
    result = app_contract.execute_app_hook_slot(
        manifest,
        "scheduled_audit",
        app_url="https://svc-staging.example.test",
        cwd=tmp_path,
        only=("b",),
    )
    assert result == "ran"
    assert seen["slot"] == "scheduled_audit"
    assert seen["only"] == ("b",)


def test_unmet_rejects_unmigrated_legacy_primary_names_and_attribute_mismatch() -> None:
    provided = [
        app_contract.parse_contract(
            _manifest(
                _field("LLM_PROVIDER", "code", injected=True, aliases=("AI_PROVIDER",)),
                _field("ENVIRONMENT", "code", injected=True, aliases=("APP_ENV",)),
            ),
            label="infra2",
        )
    ]
    pre_migration = app_contract.parse_contract(
        _manifest(
            _field("AI_PROVIDER", "code", injected=True),
            _field("APP_ENV", "code", injected=True),
        ),
        label="old-release",
    )
    assert [g.env for g in app_contract.unmet(pre_migration, provided)] == [
        "AI_PROVIDER",
        "APP_ENV",
    ]

    mismatched_source = app_contract.parse_contract(
        _manifest(_field("LLM_PROVIDER", "human", injected=True)),
        label="bad-release",
    )
    assert [g.env for g in app_contract.unmet(mismatched_source, provided)] == [
        "LLM_PROVIDER"
    ]


def test_render_release_template_renders_canonical_release_field() -> None:
    stack_manifest = EnvironmentManifest(
        source="infra2/finance_report/app",
        fields=(
            DATABASE,
            _field(
                "LLM_API_KEY",
                "human",
                store_key="LLM_API_KEY",
                empty_ok=True,
                sensitive=True,
            ),
        ),
    )
    post_migration = _manifest(
        DATABASE,
        _field(
            "LLM_API_KEY",
            "human",
            store_key="LLM_API_KEY",
            empty_ok=True,
            sensitive=True,
        ),
    )
    post_tpl, _ = app_contract.render_release_template(
        "finance_report/app",
        [("fr-post", post_migration)],
        stack_manifest_body=stack_manifest,
        committed_policy=FR_POLICY,
    )
    assert "LLM_API_KEY=" in post_tpl
    assert "AI_API_KEY=" not in post_tpl


def test_render_release_template_preview_substitutes_env_placeholder_in_committed_policy() -> (
    None
):
    """Preview checks a {{env}}-templated vault-policy.hcl against source_env ('staging')."""
    manifest_path = app_contract.ROOT / "todo_v4_16/todo_v4_16/10.app/env.manifest.json"
    policy_path = app_contract.ROOT / "todo_v4_16/todo_v4_16/10.app/vault-policy.hcl"
    binding_path = app_contract.ROOT / "todo_v4_16/todo_v4_16/10.app/env.binding.json"
    manifest_body = manifest_path.read_text(encoding="utf-8")
    committed_policy = policy_path.read_text(encoding="utf-8")
    binding = json.loads(binding_path.read_text(encoding="utf-8")).get("fields")

    tpl, rendered_policy = app_contract.render_release_template(
        "todo_v4_16/app",
        [("todo-release", manifest_body)],
        stack_manifest_body=manifest_body,
        committed_policy=committed_policy,
        preview=True,
        binding=binding,
    )
    assert '"secret/data/todo_v4_16/%s/app" "staging"' in tpl
    assert 'path "secret/data/todo_v4_16/staging/app"' in rendered_policy

    raw = json.loads(manifest_body)
    raw["fields"].append(
        {
            "field": "extra_s3_root",
            "env": "EXTRA_S3_ROOT",
            "source": "runtime",
            "sensitive": True,
            "provided_by": "platform/s3:root_password",
        }
    )
    with pytest.raises(ValueError, match="not granted by"):
        app_contract.render_release_template(
            "todo_v4_16/app",
            [("todo-ungranted", json.dumps(raw))],
            stack_manifest_body=manifest_body,
            committed_policy=committed_policy,
            preview=True,
            binding=binding,
        )


def test_parse_manifest_rejects_retired_mirror_to_1password_and_registry_owns_mirror_keys() -> (
    None
):
    """Manifest parsing unconditionally rejects retired mirror_to_1password."""
    from common.core._sdk_wire import parse_env_manifest_dict
    from common.security.backends import SecretsResolver, WriteResult
    from common.security.registry import SERVICES

    retired_body = json.dumps(
        {
            "contract_version": 2,
            "source": "truealpha/app",
            "fields": [
                {
                    "field": "mcp_bearer_token",
                    "env": "MCP_BEARER_TOKEN",
                    "source": "runtime",
                    "sensitive": True,
                    "mirror_to_1password": True,
                },
            ],
        }
    )
    with pytest.raises(ValueError, match="mirror_to_1password"):
        app_contract.parse_manifest(retired_body, label="retired-pinned", strict=True)
    with pytest.raises(ValueError, match="mirror_to_1password"):
        app_contract.parse_manifest(retired_body, label="retired-unstrict")
    with pytest.raises(ValueError, match="mirror_to_1password"):
        parse_env_manifest_dict(json.loads(retired_body))

    clean_body = json.dumps(
        {
            "contract_version": 2,
            "source": "truealpha/app",
            "fields": [
                {
                    "field": "mcp_bearer_token",
                    "env": "MCP_BEARER_TOKEN",
                    "source": "runtime",
                    "sensitive": True,
                },
                {
                    "field": "other_runtime",
                    "env": "OTHER_RUNTIME_SECRET",
                    "source": "runtime",
                    "sensitive": True,
                },
            ],
        }
    )
    manifest = app_contract.parse_manifest(clean_body, label="clean-upstream")
    assert [f.env for f in manifest.fields] == [
        "MCP_BEARER_TOKEN",
        "OTHER_RUNTIME_SECRET",
    ]
    mirrored = {
        s.id: s.mirror_to_1password_keys for s in SERVICES if s.mirror_to_1password_keys
    }
    assert mirrored == {
        "bootstrap/iac_runner": ("WEBHOOK_SECRET",),
        "platform/minio": ("root_password",),
        "platform/authentik": ("bootstrap_password",),
        "truealpha/app": ("MCP_BEARER_TOKEN",),
    }

    class _Mem:
        def __init__(self, data=None):
            self.data = dict(data or {})
            self.written = {}

        def read(self, _path):
            return dict(self.data)

        def write(self, _path, vals):
            self.written.update(vals)
            self.data.update(vals)
            return WriteResult(changed=tuple(vals))

    human = _Mem()
    resolver = SecretsResolver(
        manifest,
        project="truealpha",
        service="app",
        env="staging",
        store=_Mem({"MCP_BEARER_TOKEN": "tok-1", "OTHER_RUNTIME_SECRET": "tok-2"}),
        human=human,
        mirror_keys=("MCP_BEARER_TOKEN",),
    )
    rep = resolver.mirror()
    assert rep.changed == ("MCP_BEARER_TOKEN",)
    assert human.written == {"MCP_BEARER_TOKEN": "tok-1"}

    with pytest.raises(ValueError, match="contract_version"):
        app_contract.parse_manifest(
            json.dumps(
                {
                    "source": "app",
                    "fields": [{"field": "x", "env": "X", "source": "runtime"}],
                }
            ),
            label="missing-version",
        )


@pytest.mark.usefixtures("finance_report_attached")
def test_app_hook_sdk_requirement_reads_the_lock_of_the_checkout(
    tmp_path: Path,
) -> None:
    """#2194: an App gate runs on the SDK that the App locks, read from its checkout."""
    from common.core._sdk_wire import sdk_requirement_from_lock_text

    lock_text = (Path(__file__).resolve().parents[2] / "uv.lock").read_text("utf-8")
    (tmp_path / "apps/backend").mkdir(parents=True)
    (tmp_path / "apps/backend/uv.lock").write_text(lock_text, "utf-8")
    expected = sdk_requirement_from_lock_text(lock_text)
    assert expected.startswith("infra2-sdk @ https://") and "#sha256=" in expected
    assert (
        app_contract.app_hook_sdk_requirement("finance_report/app", tmp_path)
        == expected
    )
    # No App lock for the service, no checkout, or no lock file: the runner Python.
    assert app_contract.app_hook_sdk_requirement("platform/todo", tmp_path) == ""
    assert app_contract.app_hook_sdk_requirement("finance_report/app", None) == ""
    assert app_contract.app_hook_sdk_requirement("truealpha/app", tmp_path) == ""


def test_an_app_hook_runs_in_its_own_venv_with_the_locked_sdk(tmp_path: Path) -> None:
    """#2194: Staging v3.2.101 ran the finance_report gate on infra2's SDK in the shared
    runner Python, and App gates run at the same time. With a requirement, the venv is
    made first, the SDK goes into it, and the bootstrap and the checks find it first.

    ### Mutation evidence
    - No venv on PATH, or the requirement not installed, fails this test.
    """
    from common.deploy import stage_hooks

    calls: list[tuple[list[str], dict[str, str]]] = []

    def runner(argv, *, env, **_kwargs):
        calls.append((list(argv), dict(env)))
        return subprocess.CompletedProcess(argv, 0, "", "")

    raw = {
        "schema_version": 3,
        "service": "finance_report/app",
        "checks": [
            {
                "id": "staging_gate",
                "argv": ["python", "-m", "pytest", "tests/e2e"],
                "needs": ["code", "running_service"],
                "writes": False,
                "accepts_scale": False,
                "timeout_seconds": 30,
                "bootstrap": 'uv pip install --python "$(command -v python)" -r r.txt',
            }
        ],
    }
    manifest = stage_hooks.parse_hooks_manifest(raw)
    requirement = "infra2-sdk @ https://example.invalid/sdk-fixture.whl#sha256=00"
    venv = tmp_path / stage_hooks.HOOK_VENV_DIR
    result = stage_hooks.run_cell(
        manifest,
        "staging_gate",
        app_url="https://report-staging.example",
        environment="staging",
        version_ref="v0.3.19",
        cwd=tmp_path,
        ambient_env={"PATH": "/usr/bin:/bin", "HOME": "/home/x"},
        runner=runner,
        sdk_requirement=requirement,
    )
    assert result.status == "pass"
    argvs = [argv for argv, _env in calls]
    assert argvs[0][:2] == ["uv", "venv"] and "--system-site-packages" in argvs[0]
    assert argvs[0][-1] == str(venv)
    assert argvs[1][:2] == ["sh", "-c"] and argvs[1][3:] == [
        requirement,
        str(venv / "bin" / "python"),
    ]
    assert argvs[2][:2] == ["sh", "-lc"] and argvs[3] == raw["checks"][0]["argv"]
    for _argv, env in calls[2:]:
        assert env["PATH"].split(os.pathsep)[0] == str(venv / "bin")
        assert env["VIRTUAL_ENV"] == str(venv)

    calls.clear()
    stage_hooks.run_cell(
        manifest,
        "staging_gate",
        app_url="https://report-staging.example",
        environment="staging",
        version_ref="v0.3.19",
        cwd=tmp_path,
        ambient_env={"PATH": "/usr/bin:/bin", "HOME": "/home/x"},
        runner=runner,
    )
    assert [argv[:2] for argv, _env in calls] == [["sh", "-lc"], ["python", "-m"]]
    assert "VIRTUAL_ENV" not in calls[0][1]


def test_hook_venv_inherits_parent_runner_venv_via_pth(tmp_path: Path) -> None:
    """scheduled-app-audit: .hook-venv sees parent runner .venv packages via _runner_venv.pth
    even though uv venv --system-site-packages only exposes sys.base_prefix."""
    import shutil
    import subprocess
    import sys
    import sysconfig

    from common.deploy import stage_hooks

    if not shutil.which("uv"):
        pytest.skip("uv binary required")

    parent_venv = tmp_path / "runner-venv"
    subprocess.run(
        ["uv", "venv", "--quiet", "--python", sys.executable, str(parent_venv)],
        check=True,
    )
    parent_py = parent_venv / "bin" / "python"
    parent_site = Path(
        subprocess.check_output(
            [
                str(parent_py),
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            text=True,
        ).strip()
    )
    (parent_site / "parent_only_pkg.py").write_text(
        "VALUE = 'from-parent'\n", encoding="utf-8"
    )
    (parent_site / "shadow_pkg.py").write_text(
        "VALUE = 'from-parent'\n", encoding="utf-8"
    )

    # Fake uv shim: delegates `uv venv` to real uv, short-circuits `uv pip install` cleanly offline.
    bin_dir = tmp_path / "shim-bin"
    bin_dir.mkdir()
    real_uv = shutil.which("uv")
    (bin_dir / "uv").write_text(
        f'#!/bin/sh\nif [ "$1" = "pip" ] && [ "$2" = "install" ]; then\n'
        f'  hook_py="$5"\n'
        f'  hook_site="$("$hook_py" -c "import sysconfig; print(sysconfig.get_path(\'purelib\'))")" || exit 1\n'
        f'  printf "VALUE = \'from-hook\'\\n" > "$hook_site/shadow_pkg.py"\n'
        f"  exit 0\n"
        f"fi\n"
        f'exec "{real_uv}" "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "uv").chmod(0o755)
    # Put parent_venv/bin after shim-bin so python3 -> parent_venv/bin/python3.
    env_path = f"{bin_dir}:{parent_venv / 'bin'}:{os.environ['PATH']}"

    work_dir = tmp_path / "hook-cwd"
    work_dir.mkdir()
    raw = {
        "schema_version": 3,
        "service": "truealpha/app",
        "checks": [
            {
                "id": "staging_gate",
                "argv": [
                    "python3",
                    "-c",
                    "import parent_only_pkg, shadow_pkg; "
                    "assert parent_only_pkg.VALUE == 'from-parent'; "
                    "assert shadow_pkg.VALUE == 'from-hook'",
                ],
                "needs": ["code", "running_service"],
                "writes": False,
                "accepts_scale": False,
                "timeout_seconds": 30,
            }
        ],
    }
    manifest = stage_hooks.parse_hooks_manifest(raw)
    result = stage_hooks.run_cell(
        manifest,
        "staging_gate",
        app_url="https://truealpha-staging.truealpha.club",
        environment="staging",
        cwd=work_dir,
        ambient_env={"PATH": env_path, "HOME": str(tmp_path)},
        sdk_requirement="infra2-sdk @ https://example.invalid/sdk-fixture.whl#sha256=00",
    )
    assert result.status == "pass", result.stderr_tail or result.summary
    assert sysconfig.get_path("purelib")  # sanity: module imported cleanly


def test_canary_app_hook_context_manifest_path_and_sdk_requirement(
    tmp_path: Path, monkeypatch
) -> None:
    """#2239 Slice 5: INFRA_SERVICE_ID, nested hooks path, and Canary App SDK req."""
    assert "INFRA_SERVICE_ID" in app_contract.HOOK_RUNNER_CONTEXT_ENV
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v4_16\n"
        "    repository: sdk-repo\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "    release_line: v4.16\n",
        encoding="utf-8",
    )
    assert (
        app_contract.app_hooks_manifest_path("todo_v4_16/app", tmp_path)
        == "canary/todo/runtime-hooks.manifest.json"
    )
    monkeypatch.setattr(
        "common.deploy.instance_names.APPS_YAML",
        harness / "apps.yaml",
    )
    assert app_contract.app_hook_sdk_requirement("todo_v4_16/app", tmp_path) == ""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "infra2-sdk"\n', encoding="utf-8"
    )
    assert (
        app_contract.app_hook_sdk_requirement("todo_v4_16/app", tmp_path)
        == f"infra2-sdk @ {tmp_path.resolve().as_uri()}"
    )

    manifest = app_contract.parse_hooks_manifest(
        {
            "schema_version": 3,
            "service": "todo/app",
            "checks": [
                {
                    "id": "staging_gate",
                    "argv": ["true"],
                    "needs": ["running_service"],
                    "writes": False,
                    "accepts_scale": False,
                    "required_env": ["APP_URL", "INFRA_SERVICE_ID"],
                }
            ],
        }
    )
    _, ambient = app_contract.hook_env_for_slot(
        manifest,
        "staging_gate",
        app_url="https://todo-v4-16-staging.zitian.party",
        environment="staging",
        version_ref="v9.8.7",
        ambient_env={"PATH": "/usr/bin:/bin"},
        service_id="todo_v4_16/app",
    )
    assert ambient["INFRA_SERVICE_ID"] == "todo_v4_16/app"


def test_unmet_uses_one_way_required_supply_implication_and_keeps_other_attrs_strict() -> (
    None
):
    """#2394: App required=True is satisfied by supplied/injected/required infra2 fields."""
    base_attrs = {
        "env": "X_VAR",
        "source": "decision",
        "scope": "runtime",
        "provided_by": "",
        "composed_from": "",
        "store_key": "",
        "empty_ok": False,
        "required": False,
        "injected": False,
        "aliases": (),
    }

    # App requires X_VAR (`required=True`); infra2 supplies it via non-code source (`decision`) -> ok
    release_req_decision = {"X_VAR": {**base_attrs, "required": True}}
    infra_decision = {"X_VAR": {**base_attrs, "required": False}}
    assert app_contract.unmet(release_req_decision, [infra_decision]) == []

    # App has required=False; infra2 has required=True -> ok
    assert app_contract.unmet(infra_decision, [release_req_decision]) == []

    # App requires code var (`source="code", required=True`); infra2 marks `injected=True` -> ok
    release_code_req = {
        "X_VAR": {**base_attrs, "source": "code", "required": True, "injected": True}
    }
    infra_code_injected = {
        "X_VAR": {**base_attrs, "source": "code", "required": False, "injected": True}
    }
    assert app_contract.unmet(release_code_req, [infra_code_injected]) == []

    # App requires code var (`required=True, injected=False`), infra2 has neither required/injected nor non-code source -> Gap
    release_unsupplied = {
        "X_VAR": {**base_attrs, "source": "code", "required": True, "injected": False}
    }
    infra_unsupplied = {
        "X_VAR": {**base_attrs, "source": "code", "required": False, "injected": False}
    }
    gaps = app_contract.unmet(release_unsupplied, [infra_unsupplied])
    assert len(gaps) == 1
    assert "required: release True, infra2 False" in gaps[0].detail

    # Other attributes like empty_ok remain strict.
    infra_empty_ok = {"X_VAR": {**base_attrs, "empty_ok": True}}
    strict_gaps = app_contract.unmet(release_req_decision, [infra_empty_ok])
    assert len(strict_gaps) == 1
    assert "empty_ok: release False, infra2 True" in strict_gaps[0].detail


def test_unmet_ignores_presentation_group_relabeling() -> None:
    """Presentation metadata (`group`) renames do not trigger manifest contract deadlocks."""
    release_body = _manifest(
        _field("OPENPANEL_CLIENT_ID", "decision", group="analytics")
    )
    stack_body = _manifest(
        _field("OPENPANEL_CLIENT_ID", "decision", group="frontend_telemetry")
    )
    gaps = app_contract.unmet(
        app_contract.parse_contract(release_body, label="release"),
        [app_contract.parse_contract(stack_body, label="stack")],
    )
    assert gaps == []


def test_app_commit_sha_propagates_to_hook_env() -> None:
    """build_hook_env and run_cell export APP_COMMIT_SHA (fallback version_ref)."""
    from common.deploy import stage_hooks

    env = stage_hooks.build_hook_env(
        slot="staging_gate",
        app_url="https://report-staging.example",
        environment="staging",
        version_ref="v0.3.19",
        artifacts_dir=".artifacts/hooks",
        ambient_env={"PATH": "/usr/bin:/bin"},
        commit_sha="a" * 40,
    )
    assert env["APP_VERSION_REF"] == "v0.3.19"
    assert env["APP_COMMIT_SHA"] == "a" * 40

    fallback = stage_hooks.build_hook_env(
        slot="staging_gate",
        app_url="https://report-staging.example",
        environment="staging",
        version_ref="v0.3.19",
        artifacts_dir=".artifacts/hooks",
        ambient_env={"PATH": "/usr/bin:/bin"},
    )
    assert fallback["APP_COMMIT_SHA"] == "v0.3.19"
