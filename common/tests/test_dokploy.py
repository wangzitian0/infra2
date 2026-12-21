"""Unit tests for common/deploy/dokploy_client.py."""

import os
import threading
import time
from unittest.mock import patch

import httpx
import pytest

from common.deploy import dokploy_client as dokploy
from common.deploy.dokploy_client import (
    DokployClient,
    ensure_project,
    get_dokploy,
)


class FakeResponse:
    def __init__(self, payload=None, *, content=b"{}", status_error=None):
        self._payload = payload if payload is not None else {}
        self.content = content
        self._status_error = status_error
        self.status_code = (
            status_error.response.status_code
            if status_error and getattr(status_error, "response", None) is not None
            else 200
        )
        self.reason_phrase = "OK"
        self.headers = {}

    def raise_for_status(self):
        if self._status_error:
            raise self._status_error

    def json(self):
        return self._payload


class FakeHttpClient:
    def __init__(self, response=None, request_error=None):
        self.response = response or FakeResponse({"ok": True})
        self.request_error = request_error
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.request_error:
            raise self.request_error
        return self.response


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://cloud.example.test/api/x")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(str(code), request=request, response=response)


class _SequencedHttpClient:
    """Returns the next queued FakeResponse per request() call (drives retry tests).

    The patched ``httpx.Client(...)`` factory hands back this same instance on every
    ``with`` block, so calls accumulate across _request's retry attempts.
    """

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return self._responses[len(self.calls) - 1]


class _SequencedRaisingClient:
    """Like _SequencedHttpClient, but a queued Exception is RAISED at request() time.

    Drives the RequestError (read-timeout / connect) retry path, where the failure
    surfaces from ``client.request(...)`` itself rather than ``raise_for_status()``.
    """

    def __init__(self, items):
        self._items = list(items)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        item = self._items[len(self.calls) - 1]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def dokploy_env(monkeypatch):
    monkeypatch.setenv("DOKPLOY_API_KEY", "test-key")
    monkeypatch.delenv("DOKPLOY_URL", raising=False)
    monkeypatch.setenv("INTERNAL_DOMAIN", "example.test")


class TestDokployClient:
    """Test DokployClient methods"""

    def test_default_base_url_uses_internal_domain(self, dokploy_env):
        client = DokployClient()

        assert client.base_url == "https://cloud.example.test/api"

    def test_api_key_falls_back_to_1password(self, monkeypatch):
        class FakeOpSecrets:
            def __init__(self, item):
                assert item == "bootstrap-dokploy"

            def get(self, key):
                assert key == "DOKPLOY_API_KEY"
                return "op-key"

        monkeypatch.delenv("DOKPLOY_API_KEY", raising=False)
        monkeypatch.setattr("common.security.store.OpSecrets", FakeOpSecrets)

        client = DokployClient(base_url="https://cloud.example.test/api")

        assert client.api_key == "op-key"

    def test_missing_api_key_raises(self, monkeypatch):
        class FakeEmptyOpSecrets:
            def __init__(self, item):
                pass

            def get(self, key):
                raise KeyError(key)

        monkeypatch.delenv("DOKPLOY_API_KEY", raising=False)
        monkeypatch.delenv("DOKPLOY_URL", raising=False)
        monkeypatch.setattr("common.security.store.OpSecrets", FakeEmptyOpSecrets)

        with pytest.raises(ValueError, match="DOKPLOY_API_KEY not set"):
            DokployClient(base_url="https://cloud.example.test/api")

    def test_request_merges_headers_and_returns_empty_body(
        self, monkeypatch, dokploy_env
    ):
        fake = FakeHttpClient(FakeResponse(content=b""))
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        result = client._request("GET", "project.all", headers={"x-extra": "1"})

        assert result == {}
        method, url, kwargs = fake.calls[0]
        assert method == "GET"
        assert url == "https://cloud.example.test/api/project.all"
        assert kwargs["headers"]["x-api-key"] == "test-key"
        assert kwargs["headers"]["x-extra"] == "1"

    def test_request_wraps_http_status_errors(self, monkeypatch, dokploy_env):
        request = httpx.Request("GET", "https://cloud.example.test/api/project.all")
        response = httpx.Response(500, request=request)
        fake = FakeHttpClient(
            FakeResponse(
                status_error=httpx.HTTPStatusError(
                    "boom", request=request, response=response
                )
            )
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(
            httpx.HTTPStatusError, match="status code 500 Internal Server Error"
        ):
            client._request("GET", "project.all")

    def test_request_wraps_transport_errors(self, monkeypatch, dokploy_env):
        request = httpx.Request("GET", "https://cloud.example.test/api/project.all")
        fake = FakeHttpClient(
            request_error=httpx.ConnectTimeout("timeout", request=request)
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(
            httpx.RequestError, match="Error while performing Dokploy API request"
        ):
            client._request("GET", "project.all", _sleep=lambda *_: None)
        assert len(fake.calls) == 3  # one try and two retries of a safe GET

    def test_request_retries_transient_5xx_get_then_succeeds(
        self, monkeypatch, dokploy_env
    ):
        # a 502/503/504 gateway blip on a GET self-heals on retry (the red-herring failure
        # mode that surfaced when the canary polled compose.one)
        fake = _SequencedHttpClient(
            [
                FakeResponse(status_error=_status_error(502)),
                FakeResponse({"ok": True}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        result = client._request("GET", "compose.one", _sleep=lambda *_: None)
        assert result == {"ok": True}
        assert len(fake.calls) == 2  # retried once

    def test_request_gives_up_after_retries(self, monkeypatch, dokploy_env):
        fake = _SequencedHttpClient(
            [FakeResponse(status_error=_status_error(503)) for _ in range(5)]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(httpx.HTTPStatusError, match="status code 503"):
            client._request("GET", "compose.one", _sleep=lambda *_: None)
        assert len(fake.calls) == 3  # 1 attempt + 2 retries

    def test_request_does_not_retry_post_on_5xx(self, monkeypatch, dokploy_env):
        # a POST may have reached the backend before the gateway 502'd — never double-act
        fake = _SequencedHttpClient(
            [
                FakeResponse(status_error=_status_error(502)),
                FakeResponse({"ok": True}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(httpx.HTTPStatusError, match="status code 502"):
            client._request("POST", "compose.create", _sleep=lambda *_: None)
        assert len(fake.calls) == 1  # not retried

    def test_request_retries_idempotent_post_on_read_timeout(
        self, monkeypatch, dokploy_env
    ):
        # a read-timeout from a churning control plane (#252) self-heals on a POST the
        # caller marked idempotent — re-applying a set-desired-state write is a no-op
        request = httpx.Request("POST", "https://cloud.example.test/api/compose.update")
        fake = _SequencedRaisingClient(
            [
                httpx.ReadTimeout("timed out", request=request),
                FakeResponse({"ok": True}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        result = client._request(
            "POST", "compose.update", idempotent=True, _sleep=lambda *_: None
        )
        assert result == {"ok": True}
        assert len(fake.calls) == 2  # retried once after the read-timeout

    def test_request_does_not_retry_non_idempotent_post_on_read_timeout(
        self, monkeypatch, dokploy_env
    ):
        # compose.create may have acted server-side before the timeout — never repeat it
        request = httpx.Request("POST", "https://cloud.example.test/api/compose.create")
        fake = _SequencedRaisingClient(
            [
                httpx.ReadTimeout("timed out", request=request),
                FakeResponse({"ok": True}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(
            httpx.RequestError, match="Error while performing Dokploy API request"
        ):
            client._request("POST", "compose.create", _sleep=lambda *_: None)
        assert len(fake.calls) == 1  # not retried

    def test_update_compose_threads_idempotent_so_it_retries(
        self, monkeypatch, dokploy_env
    ):
        # the public update_compose path is what marks the write idempotent — prove the
        # read-timeout that used to hard-fail the route-canary now self-heals end to end
        request = httpx.Request("POST", "https://cloud.example.test/api/compose.update")
        fake = _SequencedRaisingClient(
            [
                httpx.ReadTimeout("timed out", request=request),
                FakeResponse({"composeId": "c1"}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        monkeypatch.setattr(dokploy.time, "sleep", lambda *_: None)
        client = DokployClient(base_url="https://cloud.example.test/api")

        result = client.update_compose("c1", compose_file="services: {}")
        assert result == {"composeId": "c1"}
        assert (
            len(fake.calls) == 2
        )  # update_compose passed idempotent=True → retried once

    def test_deploy_compose_and_project_create_never_retried_on_failures(
        self, monkeypatch, dokploy_env
    ):
        # Non-idempotent operations must never be retried on 5xx or timeouts
        request = httpx.Request("POST", "https://cloud.example.test/api/compose.deploy")
        fake = _SequencedRaisingClient(
            [
                httpx.ReadTimeout("timed out", request=request),
                FakeResponse({"ok": True}),
            ]
        )
        monkeypatch.setattr(dokploy, "create_http_client", lambda *_a, **_kw: fake)
        monkeypatch.setattr(dokploy.time, "sleep", lambda *_: None)
        client = DokployClient(base_url="https://cloud.example.test/api")

        with pytest.raises(httpx.RequestError):
            client.deploy_compose("c1")
        assert len(fake.calls) == 1  # exactly 1 attempt, zero retries

    @patch("common.deploy.dokploy_client.DokployClient._request")
    def test_list_git_providers(self, mock_request):
        # Setup valid client
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_request.return_value = [
                {"githubId": "123", "gitProvider": {"providerType": "github"}}
            ]

            providers = client.list_git_providers()

            assert providers == [
                {"githubId": "123", "gitProvider": {"providerType": "github"}}
            ]
            mock_request.assert_called_with("GET", "github.githubProviders")

    @patch("common.deploy.dokploy_client.DokployClient._request")
    def test_get_compose_deployments(self, mock_request):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_request.return_value = [{"deploymentId": "d1"}]

            deployments = client.get_compose_deployments("c1")

            assert deployments == [{"deploymentId": "d1"}]
            mock_request.assert_called_with(
                "GET", "deployment.allByCompose?composeId=c1"
            )

    @patch("common.deploy.dokploy_client.DokployClient._request")
    def test_get_compose_deployments_accepts_wrapped_response(self, mock_request):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_request.return_value = {"deployments": [{"deploymentId": "d1"}]}

            deployments = client.get_compose_deployments("c1")

            assert deployments == [{"deploymentId": "d1"}]

    @patch("common.deploy.dokploy_client.DokployClient.get_compose")
    @patch("common.deploy.dokploy_client.DokployClient._request")
    def test_get_compose_deployments_falls_back_to_compose_snapshot(
        self, mock_request, mock_get_compose
    ):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_request.side_effect = RuntimeError("endpoint unavailable")
            mock_get_compose.return_value = {"deployments": [{"deploymentId": "d1"}]}

            deployments = client.get_compose_deployments("c1")

            assert deployments == [{"deploymentId": "d1"}]
            mock_get_compose.assert_called_with("c1")

    @patch("common.deploy.dokploy_client.DokployClient.get_compose_deployments")
    def test_get_latest_deployment(self, mock_get_depls):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_get_depls.return_value = [
                {"deploymentId": "d1"},
                {"deploymentId": "d2"},
            ]

            latest = client.get_latest_deployment("c1")

            assert latest == {"deploymentId": "d1"}

    @patch("common.deploy.dokploy_client.DokployClient.get_compose")
    @patch("common.deploy.dokploy_client.DokployClient.list_projects")
    def test_get_deployment_log_path(self, mock_list_projects, mock_get_compose):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_list_projects.return_value = [
                {"environments": [{"compose": [{"composeId": "c1"}]}]}
            ]
            mock_get_compose.return_value = {
                "deployments": [{"deploymentId": "target", "logPath": "/path/to/log"}]
            }

            log_path = client.get_deployment_log_path("target")

            assert log_path == "/path/to/log"

    @patch("common.deploy.dokploy_client.DokployClient.get_compose_deployments")
    def test_get_deployment_log_path_with_hints(self, mock_get_depls):
        with patch.dict(os.environ, {"DOKPLOY_API_KEY": "test-key"}):
            client = DokployClient()
            mock_get_depls.return_value = [
                {"deploymentId": "target", "logPath": "/hinted/path"}
            ]

            # Using compose_id hint should trigger optimized path
            log_path = client.get_deployment_log_path("target", compose_id="c1")

            assert log_path == "/hinted/path"
            mock_get_depls.assert_called_with("c1")

    def test_ensure_environment_reuses_normalized_existing_env(self, dokploy_env):
        client = DokployClient()
        client.list_projects = lambda: [
            {
                "name": "platform",
                "environments": [{"name": "Staging", "environmentId": "env-1"}],
            }
        ]

        env, created = client.ensure_environment("platform", "staging")

        assert env["environmentId"] == "env-1"
        assert created is False

    def test_ensure_environment_creates_missing_env(self, dokploy_env):
        client = DokployClient()
        client.list_projects = lambda: [
            {"name": "platform", "projectId": "project-1", "environments": []}
        ]
        client.create_environment = lambda project_id, name, description: {
            "projectId": project_id,
            "name": name,
            "description": description,
            "environmentId": "env-new",
        }

        env, created = client.ensure_environment("platform", "preview")

        assert env == {
            "projectId": "project-1",
            "name": "preview",
            "description": "preview env",
            "environmentId": "env-new",
        }
        assert created is True

    def test_ensure_environment_requires_env_name(self, dokploy_env):
        client = DokployClient()

        with pytest.raises(ValueError, match="env_name is required"):
            client.ensure_environment("platform", "")

    def test_find_compose_by_name_filters_project_and_env(self, dokploy_env):
        client = DokployClient()
        client.list_projects = lambda: [
            {
                "name": "platform",
                "environments": [
                    {
                        "name": "production",
                        "compose": [{"name": "app", "composeId": "prod"}],
                    },
                    {
                        "name": "staging",
                        "compose": [{"name": "app", "composeId": "staging"}],
                    },
                ],
            }
        ]

        # find_compose_by_name re-fetches the full compose via compose.one,
        # because project.all returns a truncated object without `env`.
        client.get_compose = lambda cid: {
            "composeId": cid,
            "env": "CONFIGURATION_SHA256=abc123",
        }

        result = client.find_compose_by_name("app", "platform", env_name="staging")
        assert result["composeId"] == "staging"
        # full object (with env), not the truncated project.all entry
        assert result["env"] == "CONFIGURATION_SHA256=abc123"

    def test_find_compose_by_name_propagates_get_compose_errors(self, dokploy_env):
        """A compose.one failure must propagate, not silently fall back to the
        truncated project.all object — that would reintroduce the 'hash reads as
        none' bug and hide real API/auth errors from callers."""
        client = DokployClient()
        client.list_projects = lambda: [
            {
                "name": "platform",
                "environments": [
                    {"name": "staging", "compose": [{"name": "app", "composeId": "s"}]}
                ],
            }
        ]

        def boom(_cid):
            raise RuntimeError("compose.one 503")

        client.get_compose = boom
        with pytest.raises(RuntimeError, match="compose.one 503"):
            client.find_compose_by_name("app", "platform", env_name="staging")

    def test_find_compose_by_name_fails_closed_when_composeId_missing(
        self, dokploy_env
    ):
        """A matched compose with no composeId can't be re-fetched; returning the
        truncated object (no `env`) would read CONFIGURATION_SHA256 as 'none' and
        reintroduce the very bug the re-fetch fixes. Fail closed instead."""
        client = DokployClient()
        client.list_projects = lambda: [
            {
                "name": "platform",
                "environments": [
                    {"name": "staging", "compose": [{"name": "app"}]}  # no composeId
                ],
            }
        ]
        with pytest.raises(RuntimeError, match="no .*composeId"):
            client.find_compose_by_name("app", "platform", env_name="staging")

    def test_get_environment_id_falls_back_for_production_only(self, dokploy_env):
        client = DokployClient()
        client.list_projects = lambda: [
            {
                "name": "platform",
                "environments": [{"name": "default", "environmentId": "env-default"}],
            }
        ]

        assert client.get_environment_id("platform", "production") == "env-default"
        assert client.get_environment_id("platform", "preview") is None

    def test_ensure_domains_skips_conflicts_and_records_create_errors(
        self, dokploy_env
    ):
        client = DokployClient()
        client.get_compose = lambda compose_id: {
            "domains": [
                {"host": "ok.example.test", "port": 8080},
                {"host": "conflict.example.test", "port": 9000},
            ]
        }

        def fake_create_domain(**kwargs):
            if kwargs["host"] == "bad.example.test":
                raise RuntimeError("create failed")
            return {"domainId": kwargs["host"]}

        client.create_domain = fake_create_domain

        result = client.ensure_domains(
            "compose-1",
            [
                {"host": "ok.example.test", "port": 8080},
                {"host": "conflict.example.test", "port": 8080},
                {"host": "new.example.test", "port": 8080},
                {"host": "bad.example.test", "port": 8080},
            ],
        )

        assert result == {
            "created": 1,
            "skipped": 1,
            "conflicts": [
                {
                    "host": "conflict.example.test",
                    "existing_port": 9000,
                    "desired_port": 8080,
                }
            ],
            "errors": ["create bad.example.test: create failed"],
        }

    def test_delete_domain_calls_api(self, dokploy_env):
        client = DokployClient()
        calls = []
        client._request = lambda method, endpoint, **kwargs: (
            calls.append((method, endpoint, kwargs))
            or {"domainId": kwargs.get("json", {}).get("domainId")}
        )
        res = client.delete_domain("domain-123")
        assert res == {"domainId": "domain-123"}
        assert calls == [
            ("POST", "domain.delete", {"json": {"domainId": "domain-123"}})
        ]

    def test_update_compose_env_merges_existing_values(self, dokploy_env):
        client = DokployClient()
        client.get_compose_env = lambda compose_id: "A=1\n# comment\nB=old\nINVALID"
        calls = []
        client.update_compose = lambda compose_id, env: (
            calls.append((compose_id, env)) or {"composeId": compose_id}
        )

        result = client.update_compose_env(
            "compose-1", env_vars={"B": "new", "C": "3"}, replace=False
        )

        assert result == {"composeId": "compose-1"}
        assert calls == [("compose-1", "A=1\nB=new\nC=3")]

    def test_update_compose_env_replace_removes_stale_keys_and_preserves_runtime_creds(
        self, dokploy_env
    ):
        client = DokployClient()
        client.get_compose_env = lambda compose_id: (
            "PRIMARY_MODEL=glm-5.2\n"
            "STALE=old\n"
            "VAULT_ROLE_ID=role-1\n"
            "VAULT_SECRET_ID=sec-1\n"
            "VAULT_ADDR=https://vault.zitian.party\n"
        )
        calls = []
        client.update_compose = lambda compose_id, env: (
            calls.append((compose_id, env)) or {"composeId": compose_id}
        )

        result = client.update_compose_env(
            "compose-1",
            env_vars={"ENV": "staging", "IMAGE_TAG": "abc1234"},
        )

        assert result == {"composeId": "compose-1"}
        assert calls == [
            (
                "compose-1",
                "ENV=staging\n"
                "IMAGE_TAG=abc1234\n"
                "VAULT_ROLE_ID=role-1\n"
                "VAULT_SECRET_ID=sec-1\n"
                "VAULT_ADDR=https://vault.zitian.party",
            )
        ]

    def test_update_compose_env_serializes_concurrent_read_modify_write(
        self, dokploy_env
    ):
        """infra2#525: DokployClient.update_compose_env() does a plain GET-merge-POST
        with no version/etag/CAS. Two concurrent callers merging into the SAME
        compose_id must not lose either write — the second caller's GET must observe
        the first caller's POST, not a stale snapshot.

        This forces the actual race window open (a caller's GET happens, then a real
        delay before its POST) so that WITHOUT the common.deploy.compose_lock serialization the
        second caller's GET would race in during that delay, read the stale env, and
        its later POST would silently discard the first caller's key — reproducing the
        exact "whichever POST lands last silently wins" lost-update infra2#525
        describes. With the fix, the second caller's whole update_compose_env() call
        (its GET included) is blocked until the first caller's POST has landed.
        """
        client = DokployClient()
        store = {"env": "A=1"}
        call_log: list[str] = []
        first_get_started = threading.Event()

        def fake_get_compose_env(compose_id):
            call_log.append("get")
            if call_log.count("get") == 1:
                # This is the FIRST caller's GET. Signal readiness, then hold the
                # window open long enough for a racing second caller to run its own
                # GET+POST if it is not blocked by the lock.
                first_get_started.set()
                time.sleep(0.2)
            return store["env"]

        def fake_update_compose(compose_id, env):
            call_log.append("post")
            store["env"] = env
            return {"composeId": compose_id}

        client.get_compose_env = fake_get_compose_env
        client.update_compose = fake_update_compose

        def worker(key, value):
            client.update_compose_env("compose-1", env_vars={key: value}, replace=False)

        t1 = threading.Thread(target=worker, args=("B", "1"))
        t1.start()
        assert first_get_started.wait(timeout=2.0), "first caller's GET never started"
        t2 = threading.Thread(target=worker, args=("C", "2"))
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive() and not t2.is_alive()

        final = dict(line.split("=", 1) for line in store["env"].split("\n") if line)
        # Both concurrent writers' keys survive -- neither's POST silently discarded
        # the other's.
        assert final == {"A": "1", "B": "1", "C": "2"}
        # The lock forces the second caller's GET to happen strictly after the first
        # caller's POST landed (get, post, get, post) -- never interleaved.
        assert call_log == ["get", "post", "get", "post"]

    def test_get_github_provider_id_falls_back_to_existing_compose(self, dokploy_env):
        client = DokployClient()
        client.list_git_providers = lambda: (_ for _ in ()).throw(
            RuntimeError("api down")
        )
        client.list_projects = lambda: [
            {
                "environments": [
                    {"compose": [{"githubId": ""}, {"githubId": "github-provider"}]}
                ]
            }
        ]

        assert client.get_github_provider_id() == "github-provider"

    def test_get_github_provider_id_reads_github_providers_endpoint(self, dokploy_env):
        """Method 1 must return the `githubId` from the github.githubProviders
        shape. The old code queried the wrong endpoint and read the wrong field,
        so it silently fell through even when a configured provider existed —
        which broke every deploy with 'No GitHub provider found'."""
        client = DokployClient()
        client.list_git_providers = lambda: [
            {
                "githubId": "126refcRlCoWj6pmPXElU",
                "gitProvider": {"providerType": "github", "name": "Infra2-linker"},
            }
        ]
        client.list_projects = lambda: (_ for _ in ()).throw(
            AssertionError("Method 2 should not be reached when a provider exists")
        )

        assert client.get_github_provider_id() == "126refcRlCoWj6pmPXElU"


class TestGetDokployFactory:
    """Test factory function"""

    @patch("common.deploy.dokploy_client.DokployClient")
    def test_get_dokploy_defaults(self, mock_cls):
        get_dokploy()
        mock_cls.assert_called_with(base_url=None)

    @patch("common.deploy.dokploy_client.DokployClient")
    def test_get_dokploy_with_host(self, mock_cls):
        get_dokploy(host="my.host.com")
        mock_cls.assert_called_with(base_url="https://my.host.com/api")


def test_ensure_project_rejects_missing_required_environment(monkeypatch):
    class FakeClient:
        def list_projects(self):
            return [{"name": "platform", "projectId": "project-1"}]

        def get_environment_id(self, project_name, env_name, require=False):
            return None

    monkeypatch.setattr(dokploy, "get_dokploy", lambda host=None: FakeClient())

    with pytest.raises(ValueError, match="Environment 'staging' not found"):
        ensure_project("platform", env_name="staging", require_env=True)


def test_ensure_project_rejects_invalid_create_response(monkeypatch):
    class FakeClient:
        def list_projects(self):
            return []

        def create_project(self, name, description):
            return {"project": {}}

    monkeypatch.setattr(dokploy, "get_dokploy", lambda host=None: FakeClient())

    with pytest.raises(ValueError, match="Failed to create project platform"):
        ensure_project("platform")


def test_wait_for_deployment_attaches_deployment_metadata_on_rollout_error():
    from common.deploy.rollout import RolloutError, wait_for_deployment

    record = {
        "deploymentId": "dep-1366",
        "status": "error",
        "createdAt": "2026-10-28T03:36:39Z",
        "errorMessage": "pull rate limit exceeded",
        "logPath": "/etc/dokploy/logs/app-staging/dep-1366.log",
    }
    with pytest.raises(RolloutError) as excinfo:
        wait_for_deployment(
            lambda: [record],
            set(),
            timeout_seconds=5,
            interval_seconds=1,
            raise_on_error=True,
        )
    err = excinfo.value
    assert err.deployment == record
    msg = str(err)
    assert "dep-1366" in msg
    assert "2026-10-28T03:36:39Z" in msg
    assert "pull rate limit exceeded" in msg
    assert "/etc/dokploy/logs/app-staging/dep-1366.log" in msg


def test_read_deployment_log_tail_reads_local_file_and_rejects_unsafe_paths(
    tmp_path, monkeypatch
):
    from common.deploy.dokploy_adapter import read_deployment_log_tail

    log_file = tmp_path / "dokploy-error.log"
    lines = [f"line-{idx}: pulling layer" for idx in range(40)]
    lines.append("Error response from daemon: manifest unknown")
    log_file.write_text("\n".join(lines), encoding="utf-8")

    tail = read_deployment_log_tail(
        {"logPath": str(log_file)},
        max_lines=5,
        max_chars=500,
        allowed_prefixes=(str(tmp_path),),
    )
    assert "Error response from daemon: manifest unknown" in tail
    assert "line-36: pulling layer" in tail
    assert "line-0: pulling layer" not in tail

    assert read_deployment_log_tail({"logPath": str(log_file)}) == ""
    assert (
        read_deployment_log_tail(
            {"logPath": str(log_file)},
            max_lines=0,
            allowed_prefixes=(str(tmp_path),),
        )
        == ""
    )
    assert (
        read_deployment_log_tail(
            {"logPath": str(log_file)},
            max_chars=0,
            allowed_prefixes=(str(tmp_path),),
        )
        == ""
    )
    assert read_deployment_log_tail(None) == ""
    assert read_deployment_log_tail({}) == ""
    assert read_deployment_log_tail({"logPath": "/etc/dokploy/logs/../passwd"}) == ""
    assert read_deployment_log_tail({"logPath": "/nonexistent/other/file.log"}) == ""


def test_read_deployment_log_tail_uses_ssh_fallback_and_swallows_errors(monkeypatch):
    import subprocess
    from common.deploy import dokploy_adapter

    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_HOST", "10.0.0.9")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="step 1\nError: compose pull failed\n", stderr=""
        )

    monkeypatch.setattr(dokploy_adapter.subprocess, "run", fake_run)
    tail = dokploy_adapter.read_deployment_log_tail(
        {"logPath": "/etc/dokploy/logs/truealpha-staging/dep-99.log"},
        max_lines=10,
    )
    assert "Error: compose pull failed" in tail
    assert len(calls) == 1
    assert "root@10.0.0.9" in calls[0]
    assert "/etc/dokploy/logs/truealpha-staging/dep-99.log" in calls[0][-1]

    def raising_run(cmd, **kwargs):
        raise OSError("ssh unreachable")

    monkeypatch.setattr(dokploy_adapter.subprocess, "run", raising_run)
    assert (
        dokploy_adapter.read_deployment_log_tail(
            {"logPath": "/etc/dokploy/logs/truealpha-staging/dep-99.log"}
        )
        == ""
    )


def test_wait_for_new_deployment_record_surfaces_log_tail_on_error(
    tmp_path, monkeypatch
):
    from common.deploy import dokploy_adapter
    from common.deploy.dokploy_adapter import (
        read_deployment_log_tail,
        wait_for_new_deployment_record,
    )

    monkeypatch.setattr(
        dokploy_adapter,
        "read_deployment_log_tail",
        lambda dep, **kw: read_deployment_log_tail(
            dep, allowed_prefixes=(str(tmp_path),), **kw
        ),
    )

    log_file = tmp_path / "dep-err.log"
    log_file.write_text(
        "Pulling backend...\nError: Head https://ghcr.io/v2/x: 502 Bad Gateway\n",
        encoding="utf-8",
    )

    class FakeClient:
        def get_compose_deployments(self, compose_id):
            return [
                {
                    "deploymentId": "dep-err-1",
                    "status": "error",
                    "createdAt": "2026-10-28T03:36:39Z",
                    "errorMessage": None,
                    "logPath": str(log_file),
                }
            ]

    with pytest.raises(RuntimeError) as excinfo:
        wait_for_new_deployment_record(
            FakeClient(),
            "compose-1",
            set(),
            timeout_seconds=5,
            interval_seconds=1,
        )
    msg = str(excinfo.value)
    assert msg.startswith("Dokploy deployment record entered error")
    assert "deploymentId=dep-err-1" in msg
    assert f"logPath={log_file}" in msg
    assert "502 Bad Gateway" in msg


def test_the_default_op_runner_cannot_reach_an_op_binary_on_path(tmp_path, monkeypatch):
    """#1470: default OnePasswordBackend raises FileNotFoundError and honours explicit runner."""
    import subprocess
    from common.security.backends import OP_VAULT_ID, OnePasswordBackend

    marker = tmp_path / "op-ran"
    script = tmp_path / "op"
    script.write_text(f"#!/bin/sh\ntouch '{marker}'\necho '{{}}'\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    with pytest.raises(FileNotFoundError):
        OnePasswordBackend(OP_VAULT_ID).read("init/env_vars")
    assert not marker.exists(), "the real op binary ran inside a unit test"
    calls: list[list[str]] = []
    ok = subprocess.CompletedProcess(["op"], 0, stdout='{"fields": []}', stderr="")
    runner = lambda argv, **_: calls.append(argv) or ok  # noqa: E731
    assert OnePasswordBackend(OP_VAULT_ID, runner=runner).read("init/env_vars") == {}
    assert calls and calls[0][:3] == ["op", "item", "get"]
    assert f"--vault={OP_VAULT_ID}" in calls[0]


def test_dokploy_client_pools_http_clients_when_unpatched_and_closes_pool(
    monkeypatch, dokploy_env
):
    import infra2_sdk.http as sdk_http

    dokploy.close_http_client_pool()
    monkeypatch.setattr(dokploy, "create_http_client", None)

    created: list[object] = []

    class PoolableFakeClient:
        def __init__(self):
            self.is_closed = False
            self.closed = False
            self.calls = []

        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            return FakeResponse({"ok": True})

        def close(self):
            self.is_closed = True
            self.closed = True

    def fake_sdk_factory(**_kw):
        c = PoolableFakeClient()
        created.append(c)
        return c

    monkeypatch.setattr(sdk_http, "create_http_client", fake_sdk_factory)

    c1 = DokployClient(base_url="https://cloud.example.test/api", api_key="key-1")
    assert c1._request("GET", "project.all") == {"ok": True}
    assert c1._request("GET", "project.all") == {"ok": True}
    assert len(created) == 1
    assert created[0].closed is False

    # Different api_key gets its own pooled client.
    c2 = DokployClient(base_url="https://cloud.example.test/api", api_key="key-2")
    assert c2._request("GET", "project.all") == {"ok": True}
    assert len(created) == 2

    # A closed client in pool is replaced transparently.
    created[0].close()
    assert c1._request("GET", "project.all") == {"ok": True}
    assert len(created) == 3

    dokploy.close_http_client_pool()
    assert created[1].closed is True
    assert created[2].closed is True


def test_dokploy_client_isolates_non_idempotent_post_from_pooled_clients(
    monkeypatch, dokploy_env
):
    import infra2_sdk.http as sdk_http

    dokploy.close_http_client_pool()
    monkeypatch.setattr(dokploy, "create_http_client", None)
    monkeypatch.setattr(dokploy, "_sdk_create_http_client", None)

    created: list[object] = []

    class TrackedClient:
        def __init__(self):
            self.is_closed = False
            self.closed = False
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            return FakeResponse({"ok": True})

        def close(self):
            self.is_closed = True
            self.closed = True

    def fake_sdk_factory(**_kw):
        c = TrackedClient()
        created.append(c)
        return c

    monkeypatch.setattr(sdk_http, "create_http_client", fake_sdk_factory)

    client = DokployClient(base_url="https://cloud.example.test/api", api_key="key-1")
    try:
        assert client._request("GET", "project.all") == {"ok": True}
        assert client._request("POST", "compose.update", idempotent=True) == {
            "ok": True
        }
        assert len(created) == 1
        assert created[0].closed is False

        assert client._request("POST", "compose.deploy") == {"ok": True}
        assert len(created) == 2
        assert created[1].closed is True
        assert created[0].closed is False

        # Subsequent safe GET still reuses the intact pooled client.
        assert client._request("GET", "compose.one") == {"ok": True}
        assert len(created) == 2
        assert [c[0] for c in created[0].calls] == ["GET", "POST", "GET"]
        assert [c[0] for c in created[1].calls] == ["POST"]
    finally:
        dokploy.close_http_client_pool()
