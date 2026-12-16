"""Offline unit tests for fail-closed App retirement (common.deploy.app_retire)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from common.deploy.app_retire import main, offboard_task, retire_app
from common.deploy.instance_names import AppRow


def _row(*, postgres: str = "shared", host_label: str | None = None) -> AppRow:
    return AppRow(
        id="demo_app",
        repository="wangzitian0/demo_app",
        path="demo_app/demo_app/10.app",
        stores={"postgres": postgres, "redis": "shared"},
        images=("ghcr.io/wangzitian0/demo-app",),
        companions=("worker",),
        host_label=host_label,
    )


def _mock_op_factory(secrets: dict[str, str]):
    def _factory(item: str = ""):
        return SimpleNamespace(get=lambda k: secrets.get(k))

    return _factory


def _mock_client(routes, *, base_url: str = "https://mock.test"):
    def _handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.path)
        for pat, resp in routes:
            if pat == key:
                status, body = resp(request) if callable(resp) else resp
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": f"unmatched {key}"})

    return httpx.Client(base_url=base_url, transport=httpx.MockTransport(_handler))


def _env_map(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_DOMAIN", "zitian.party")
    monkeypatch.setenv("VPS_HOST", "203.0.113.10")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.zitian.party")
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    monkeypatch.delenv("CF_ZONE_ID", raising=False)
    monkeypatch.delenv("CF_ZONE_NAME", raising=False)


def test_retire_requires_explicit_env_and_op_signin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.delenv("INFRA_ENVIRONMENT", raising=False)
    with pytest.raises(ValueError, match="App id and env"):
        retire_app(app="demo_app", row=_row())

    with pytest.raises(RuntimeError, match="1Password CLI not signed in"):
        retire_app(
            app="demo_app",
            env="staging",
            row=_row(),
            op_runner=lambda *a, **k: SimpleNamespace(returncode=1),
        )


def test_retire_refuses_wildcard_dns_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _env_map(monkeypatch)
    bad_row = AppRow(
        id="demo_app",
        repository="wangzitian0/demo_app",
        path="demo_app/demo_app/10.app",
        stores={"postgres": "shared"},
        images=("ghcr.io/wangzitian0/demo-app",),
        host_label="*.bad",
    )
    with pytest.raises(ValueError, match="wildcard DNS"):
        retire_app(
            app="demo_app",
            env="staging",
            row=bad_row,
            op_runner=lambda *a, **k: SimpleNamespace(returncode=0),
        )


def test_retire_dry_run_makes_no_mutations(monkeypatch: pytest.MonkeyPatch) -> None:
    _env_map(monkeypatch)
    dk = MagicMock()
    dk.find_compose_by_name.side_effect = [
        {"composeId": "cid-app", "name": "app"},
        {"composeId": "cid-wrk", "name": "worker"},
    ]
    dk.list_projects.return_value = [
        {
            "name": "demo_app",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {"composeId": "cid-p1", "name": "demo-app-preview-branch-a"},
                        {"composeId": "cid-other", "name": "unrelated"},
                    ],
                }
            ],
        }
    ]
    res = retire_app(
        app="demo_app",
        env="staging",
        dry_run=True,
        row=_row(),
        op_runner=lambda *a, **k: SimpleNamespace(returncode=0),
        dokploy_client=dk,
        secrets_reader=lambda p, s, e: {"S3_ACCESS_KEY": "demo_app_staging"},
    )
    assert res["dokploy"] == ["app", "worker", "demo-app-preview-branch-a"]
    assert res["vault"] == ["demo_app-staging-app", "demo_app-staging-worker"]
    assert res["postgres"] is True
    assert res["s3"] is True
    assert res["dns_deleted"] == 0
    dk.delete_compose.assert_not_called()


def test_retire_purge_data_reads_s3_before_vault_kv_and_cleans_exact_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env_map(monkeypatch)
    events: list[str] = []

    def secrets_reader(proj: str, svc: str, env: str) -> dict[str, str]:
        events.append(f"secret:{proj}/{env}/{svc}")
        if proj == "demo_app":
            return {"S3_ACCESS_KEY": "demo_ak", "S3_BUCKET": "demo-app-staging"}
        return {"root_token": "ak-root"}

    dk = MagicMock()
    dk.find_compose_by_name.side_effect = [
        {"composeId": "cid-app", "name": "app"},
        None,
    ]
    dk.list_projects.return_value = [
        {
            "name": "demo_app",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {"composeId": "cid-p1", "name": "demo-app-preview-branch-x"}
                    ],
                }
            ],
        }
    ]

    def _vault_del(req: httpx.Request) -> tuple[int, dict]:
        events.append(f"vault:{req.url.path}")
        return 204, {}

    vault_hc = _mock_client(
        [
            (("DELETE", "/v1/auth/approle/role/demo_app-staging-app"), _vault_del),
            (("DELETE", "/v1/sys/policies/acl/demo_app-staging-app"), _vault_del),
            (("DELETE", "/v1/secret/metadata/demo_app/staging/app"), _vault_del),
            (("DELETE", "/v1/auth/approle/role/demo_app-staging-worker"), _vault_del),
            (("DELETE", "/v1/sys/policies/acl/demo_app-staging-worker"), _vault_del),
            (("DELETE", "/v1/secret/metadata/demo_app/staging/worker"), _vault_del),
        ]
    )

    ak_hc = _mock_client(
        [
            (("DELETE", "/api/v3/core/applications/demo-app-staging/"), (204, {})),
            (
                ("GET", "/api/v3/providers/proxy/"),
                (200, {"results": [{"pk": 7, "name": "demo-app-staging-proxy"}]}),
            ),
            (("DELETE", "/api/v3/providers/proxy/7/"), (204, {})),
            (
                ("GET", "/api/v3/policies/expression/"),
                (
                    200,
                    {
                        "results": [
                            {"pk": "p1", "name": "demo-app-staging-require-admins"},
                            {"pk": "p2", "name": "other-policy"},
                        ]
                    },
                ),
            ),
            (("DELETE", "/api/v3/policies/expression/p1/"), (204, {})),
        ]
    )

    cf_deleted: list[str] = []

    def _cf_del(req: httpx.Request) -> tuple[int, dict]:
        cf_deleted.append(req.url.path)
        return 200, {"success": True, "result": {}}

    cf_hc = _mock_client(
        [
            (
                ("GET", "/client/v4/zones"),
                (200, {"success": True, "result": [{"id": "z1"}]}),
            ),
            (
                ("GET", "/client/v4/zones/z1/dns_records"),
                (
                    200,
                    {
                        "success": True,
                        "result": [
                            {
                                "id": "rec-wild",
                                "name": "*.demo-app-staging.zitian.party",
                            },
                            {
                                "id": "rec-exact",
                                "name": "demo-app-staging.zitian.party",
                            },
                        ],
                    },
                ),
            ),
            (("DELETE", "/client/v4/zones/z1/dns_records/rec-exact"), _cf_del),
        ],
        base_url="https://api.cloudflare.com/client/v4",
    )

    vps_calls: list[tuple[str, str]] = []

    def on_host(cmd: str, in_stream=None):
        sql_or_json = in_stream.read() if in_stream is not None else ""
        vps_calls.append((cmd, sql_or_json))
        return SimpleNamespace(failed=False, stderr="")

    res = retire_app(
        app="demo_app",
        env="staging",
        purge_data=True,
        row=_row(),
        op_runner=lambda *a, **k: SimpleNamespace(returncode=0),
        dokploy_client=dk,
        secrets_reader=secrets_reader,
        vault_token="vt-root",
        vault_client=vault_hc,
        authentik_client=ak_hc,
        cf_client=cf_hc,
        op_factory=_mock_op_factory({"CF_API_TOKEN": "cf-tok"}),
        s3_creds_fn=lambda env_name: ("root", "rootpw1234567890"),
        on_host=on_host,
    )

    assert res["dns_deleted"] == 1
    assert cf_deleted == ["/client/v4/zones/z1/dns_records/rec-exact"]
    assert events.index("secret:demo_app/staging/app") < events.index(
        "vault:/v1/secret/metadata/demo_app/staging/app"
    )
    dk.delete_compose.assert_any_call("cid-app", delete_volumes=True)
    dk.delete_compose.assert_any_call("cid-p1", delete_volumes=True)
    assert any("DROP DATABASE IF EXISTS demo_app;" in body for _, body in vps_calls)
    assert any("mc admin user remove local demo_ak" in cmd for cmd, _ in vps_calls)
    assert any("mc rb --force local/demo-app-staging" in cmd for cmd, _ in vps_calls)
    alias_payload = json.loads(vps_calls[1][1])
    assert alias_payload["accessKey"] == "root"


def test_retire_default_mode_locks_db_and_disables_s3_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env_map(monkeypatch)
    dk = MagicMock()
    dk.find_compose_by_name.return_value = None
    vps_calls: list[tuple[str, str]] = []

    def on_host(cmd: str, in_stream=None):
        vps_calls.append((cmd, in_stream.read() if in_stream is not None else ""))
        return SimpleNamespace(failed=False, stderr="")

    vault_hc = _mock_client(
        [
            (("DELETE", "/v1/auth/approle/role/demo_app-production-app"), (204, {})),
            (("DELETE", "/v1/sys/policies/acl/demo_app-production-app"), (204, {})),
            (("DELETE", "/v1/auth/approle/role/demo_app-production-worker"), (204, {})),
            (("DELETE", "/v1/sys/policies/acl/demo_app-production-worker"), (204, {})),
        ]
    )
    ak_hc = _mock_client(
        [
            (("DELETE", "/api/v3/core/applications/demo-app/"), (404, {})),
            (("GET", "/api/v3/providers/proxy/"), (200, {"results": []})),
            (("GET", "/api/v3/policies/expression/"), (200, {"results": []})),
        ]
    )
    cf_hc = _mock_client(
        [
            (
                ("GET", "/client/v4/zones/z-pin/dns_records"),
                (200, {"success": True, "result": []}),
            )
        ],
        base_url="https://api.cloudflare.com/client/v4",
    )

    res = retire_app(
        app="demo_app",
        env="production",
        purge_data=False,
        row=_row(),
        op_runner=lambda *a, **k: SimpleNamespace(returncode=0),
        dokploy_client=dk,
        secrets_reader=lambda p, s, e: {
            "S3_ACCESS_KEY": "demo_ak",
            "root_token": "ak-t",
        },
        vault_token="vt-root",
        vault_client=vault_hc,
        authentik_client=ak_hc,
        cf_client=cf_hc,
        op_factory=_mock_op_factory({"CF_API_TOKEN": "cf-tok", "CF_ZONE_ID": "z-pin"}),
        s3_creds_fn=lambda env_name: ("root", "rootpw1234567890"),
        on_host=on_host,
    )
    assert res["dns_deleted"] == 0
    assert any("ALTER ROLE demo_app_app NOLOGIN" in body for _, body in vps_calls)
    assert not any("DROP DATABASE" in body for _, body in vps_calls)
    assert any("mc admin user disable local demo_ak" in cmd for cmd, _ in vps_calls)
    assert not any("mc rb" in cmd for cmd, _ in vps_calls)


def test_cli_main_and_invoke_task(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "common.deploy.app_retire.retire_app", lambda *a, **kw: calls.append(kw) or {}
    )
    assert main(["demo_app", "--env", "staging", "--dry-run"]) == 0
    assert calls[-1] == {
        "app": "demo_app",
        "env": "staging",
        "purge_data": False,
        "dry_run": True,
    }
    offboard_task.body(None, "demo_app", env="production", purge_data=True)
    assert calls[-1]["purge_data"] is True

    monkeypatch.setattr(
        "common.deploy.app_retire.retire_app",
        MagicMock(side_effect=RuntimeError("boom")),
    )
    assert main(["demo_app", "--env", "staging"]) == 1
