"""Infra-009 / truealpha#921 (D8): teardown-convergence invariant.

The orphan-proof property the unified primitive must hold: a preview alias is
**created under, and pruned by, the same stable key** — the Dokploy compose *record
name* (``compose_name``). Root incident infra2#310 leaked containers because the OLD
path tore a stack down with a direct ``docker compose -p <project> down`` whose project
key DIVERGED from what the stack actually ran under, so the Dokploy record vanished while
the containers (and volumes) survived as untraceable orphans.

REALITY the test must model (observed live): Dokploy does NOT honor the requested
``app_name`` verbatim — it assigns ``appName = <name>-<random-suffix>`` (e.g.
``truealpha-preview-branch-main-02gcji``). So **name != appName**. The teardown is
nonetheless orphan-proof because ``down`` keys off the stable record ``name`` →
``composeId`` and calls Dokploy's ``delete_compose(composeId)``; Dokploy prunes the docker
project under the (suffixed) appName IT assigned. Teardown is therefore appName-agnostic —
nothing keys it off the bare name, which is exactly what avoids the #310 divergence.

An earlier version of this test modelled ``name == appName`` and gave FALSE confidence;
this version models the real suffix so it cannot pass while a real divergence leaks.

No live Dokploy/HTTP: the stateful fake records calls, the http getter is faked.
"""

from __future__ import annotations

import functools

import pytest

from common.deploy.steps import preview_slot as pl
from common.deploy.steps.preview_slot import PreviewSlotDeps as PreviewDeps
from common.deploy.steps.preview_slot import PreviewSlotOptions

SERVICE = "truealpha/app"
PreviewOptions = functools.partial(PreviewSlotOptions, service=SERVICE)

FULL_SHA = "1af32e6daf17e2c58383dd2c0bfaea13bc11e517"
SHORT_SHA = FULL_SHA[:7]


@pytest.fixture(autouse=True)
def _stub_resolver(monkeypatch):
    monkeypatch.setattr(pl, "resolve_to_sha", lambda code, repo=None: FULL_SHA)
    monkeypatch.setattr(
        pl,
        "resolve_service_image_digest",
        lambda *_a, **_k: "sha256:" + "d" * 64,
    )
    # Teardown always polls the inventory twice; no test waits for the backoff.
    monkeypatch.setattr(pl.time, "sleep", lambda _s: None)


class ConvergenceFakeDokploy:
    """A stateful Dokploy double modelling the two layers of the infra2#310 leak.

    - ``records``: Dokploy compose records keyed by ``name`` — the stable key ``down``
      searches via ``find_compose_by_name``.
    - ``docker_projects``: the docker project a deployed compose runs under, keyed by the
      ``appName`` Dokploy ASSIGNS at create — which is ``name`` + a random suffix, NOT the
      requested ``app_name``. ``delete_compose`` (by composeId) prunes the project under
      that assigned appName, mirroring how Dokploy's own teardown works.

    A leak (#310) appears as a ``docker_projects`` entry that survives ``down`` — which
    happens only if teardown keys off something other than the composeId/assigned-appName.
    """

    def __init__(self, *, environment_id="env-preview", github_id="gh-1"):
        self._environment_id = environment_id
        self._github_id = github_id
        self.records: dict[str, dict] = {}  # name -> {composeId, appName(suffixed)}
        self.docker_projects: dict[str, str] = {}  # assigned appName -> composeId
        self.volumes: dict[
            str, str
        ] = {}  # assigned appName -> composeId (ephemeral DB)
        self._seq = 0
        self._deployed = False

    def get_containers(self):
        return []  # the container inventory is empty once Dokploy pruned the project

    # --- read side ---------------------------------------------------------
    def get_github_provider_id(self):
        return self._github_id

    def get_environment_id(self, project, env_name=None):
        return self._environment_id

    def ensure_environment(self, project, env_name, description=""):
        return {"environmentId": self._environment_id, "name": env_name}, False

    def find_compose_by_name(self, name, project_name=None, env_name=None):
        # The source env's app compose supplies the AppRole creds previews reuse.
        if name == "app" and env_name == "staging":
            return {"composeId": "cmp-source-app"}
        return self.records.get(name)

    def get_compose_env(self, compose_id):
        if compose_id == "cmp-source-app":
            return "VAULT_ADDR=https://v\nVAULT_ROLE_ID=r\nVAULT_SECRET_ID=s\n"
        return ""

    # --- write side --------------------------------------------------------
    def create_compose(self, environment_id, name, *, app_name=None, **kwargs):
        self._seq += 1
        compose_id = f"cmp-{self._seq}"
        # FAITHFUL to live Dokploy: ignore the requested app_name's exactness and assign
        # appName = name + a suffix. name != appName by construction — the very thing the
        # old test failed to model.
        assigned_app_name = f"{name}-{self._seq:02d}sfx"
        self.records[name] = {"composeId": compose_id, "appName": assigned_app_name}
        self.docker_projects[assigned_app_name] = compose_id
        self.volumes[assigned_app_name] = compose_id  # the alias's ephemeral DB volume
        return {"composeId": compose_id}

    def update_compose(self, compose_id, **kwargs):
        return {}

    def update_compose_env(
        self, compose_id, env_vars=None, env_str=None, *, replace=False
    ):
        return {}

    def deploy_compose(self, compose_id):
        self._deployed = True
        return {}

    def get_compose_deployments(self, compose_id):
        records = [{"deploymentId": "dep-old", "status": "done"}]
        if self._deployed:
            records.append({"deploymentId": "dep-new", "status": "done"})
        return records

    def get_compose(self, compose_id):
        return {"composeId": compose_id, "composeStatus": "done"}

    def delete_compose(self, compose_id, *, delete_volumes=False):
        # Dokploy deletes by composeId and prunes the docker project under the appName IT
        # assigned — so teardown is agnostic to the name/appName divergence. The
        # project/containers come down ALWAYS; `delete_volumes` only additionally removes
        # the named volume (the ephemeral DB), so model the two layers separately.
        for name, rec in list(self.records.items()):
            if rec["composeId"] == compose_id:
                self.docker_projects.pop(rec["appName"], None)  # containers: always
                if delete_volumes:
                    self.volumes.pop(rec["appName"], None)  # volume: only when asked
                del self.records[name]
                break

    # --- assertions --------------------------------------------------------
    def survivors(self) -> dict[str, str]:
        """Docker projects still running — non-empty means a leaked orphan."""
        return dict(self.docker_projects)


def _ok_get(url, timeout):
    return (
        200,
        f'{{"status":"healthy","git_sha":"{SHORT_SHA}","version":"{SHORT_SHA}"}}',
    )


_ALIASES = [("branch", "main")]


@pytest.mark.parametrize("kind,value", _ALIASES)
def test_record_keyed_by_stable_name_while_dokploy_mangles_appname(kind, value):
    # AC #921.1: the Dokploy record is created under the stable `compose_name`, while the
    # docker project runs under Dokploy's SUFFIXED appName (name != appName, per reality).
    client = ConvergenceFakeDokploy()
    pl.execute_preview_up(
        kind,
        value,
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
        options=PreviewOptions(),
    )

    alias = pl.preview_alias(kind, value)
    assert alias.compose_name in client.records  # record under the stable name
    rec = client.records[alias.compose_name]
    # Dokploy mangled the appName — it is NOT equal to the compose_name (the old test's
    # false assumption), but it IS derived from it (suffix), and there is exactly one
    # running docker project, under that assigned appName.
    assert rec["appName"] != alias.compose_name
    assert rec["appName"].startswith(alias.compose_name + "-")
    assert client.docker_projects == {rec["appName"]: rec["composeId"]}


@pytest.mark.parametrize("kind,value", _ALIASES)
def test_down_leaves_zero_orphans_despite_appname_suffix(kind, value):
    # AC #921.2: down finds by the stable name -> composeId and deletes via Dokploy, which
    # prunes the suffixed docker project. Zero survivors at BOTH layers, even though
    # name != appName — the real orphan-proof guarantee.
    client = ConvergenceFakeDokploy()
    pl.execute_preview_up(
        kind,
        value,
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
        options=PreviewOptions(),
    )
    pl.execute_preview_down(
        kind, value, domain="zitian.party", client=client, service=SERVICE
    )

    assert client.records == {}  # Dokploy record gone
    assert client.survivors() == {}  # no orphaned docker project — the #310 guarantee
    assert client.volumes == {}  # ephemeral DB volume gone (down passes delete_volumes)


def test_teardown_is_composeid_based_not_name_based():
    # The guarantee is that teardown routes through composeId (appName-agnostic), NOT a
    # direct `docker -p <compose_name> down`. Prove the harness has teeth: a stray project
    # under the BARE compose_name (what the #310 direct-docker path would have used) is
    # NOT what the current stack runs under, so it would survive — i.e. keying teardown
    # off the bare name (the #310 bug) leaks. The real lifecycle never does this.
    client = ConvergenceFakeDokploy()
    pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        deps=PreviewDeps(client=client, domain="zitian.party", http_get=_ok_get),
        options=PreviewOptions(),
    )
    bare_name = pl.preview_alias("branch", "main").compose_name
    client.docker_projects[bare_name] = "cmp-stray"  # a #310-style divergent project
    pl.execute_preview_down(
        "branch", "main", domain="zitian.party", client=client, service=SERVICE
    )

    # the real (suffixed) project is gone; the bare-name stray survives — proving the
    # model distinguishes the two keys and that composeId-teardown is what saves us.
    assert client.survivors() == {bare_name: "cmp-stray"}


class ContainerListFakeDokploy:
    """Fake Dokploy client with configurable container list."""

    def __init__(self, containers_sequence: list[list[dict]] | None = None):
        self._seq = list(containers_sequence or [[]])
        self.call_count = 0

    def get_containers(self) -> list[dict]:
        self.call_count += 1
        if self._seq:
            return self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]
        return []

    def find_compose_by_name(self, name, project_name=None, env_name=None):
        return None

    def delete_compose(self, compose_id, *, delete_volumes=False):
        pass


def test_check_containers_absent_returns_true_when_empty():
    client = ContainerListFakeDokploy([[]])
    absent, survivors = pl.check_containers_absent(
        client, "truealpha/app", "-canary-preview"
    )
    assert absent is True
    assert survivors == []


def test_check_containers_absent_detects_survivor_containers():
    client = ContainerListFakeDokploy(
        [
            [
                {"name": "/todo-v4-18-preview-canary-preview"},
                {"name": "/todo_v4_18-canary-preview"},
                {"name": "/other-service-main"},
            ]
        ]
    )
    absent, survivors = pl.check_containers_absent(
        client, "todo_v4_18/app", "-canary-preview"
    )
    assert absent is False
    assert survivors == [
        "/todo-v4-18-preview-canary-preview",
        "/todo_v4_18-canary-preview",
    ]


def test_down_verifies_physical_container_absence():
    # Sequence: first read sees a container, next two reads see empty (2 consecutive clean reads)
    client = ContainerListFakeDokploy(
        [
            [{"name": "/truealpha-branch-main"}],
            [],
            [],
        ]
    )
    result = pl.execute_preview_down(
        "branch",
        "main",
        domain="zitian.party",
        client=client,
        attempts=5,
        _sleep=lambda _: None,
        service=SERVICE,
    )
    assert result.containers_cleared is True
    assert client.call_count >= 3


def test_down_detects_container_survivors():
    # Container never disappears
    client = ContainerListFakeDokploy([[{"name": "/truealpha-branch-main"}]])
    result = pl.execute_preview_down(
        "branch",
        "main",
        domain="zitian.party",
        client=client,
        attempts=3,
        _sleep=lambda _: None,
        service=SERVICE,
    )
    assert result.containers_cleared is False
    assert client.call_count == 3


def test_down_cleans_orphan_preview_containers_via_ssh_with_strict_regex(monkeypatch):
    """#2424: --down removes matching -branch-/-pr-/-sha- containers via SSH and never touches staging/prod."""
    import shlex
    from types import SimpleNamespace

    calls: list[list[str]] = []

    def fake_runner(argv, **_kwargs):
        calls.append(list(argv))
        if "docker ps -a" in argv[-1]:
            stdout = "\n".join(
                [
                    "finance_report-backend-branch-main",
                    "finance_report-frontend-branch-main",
                    "finance_report-backend-staging",
                    "finance_report-backend",
                    "finance_report-backend-pr-77",
                    "truealpha-llm-branch-main",
                ]
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("VPS_HOST", "vps.example")
    monkeypatch.setattr(pl.subprocess, "run", fake_runner)
    monkeypatch.setattr(
        pl.schema_gate,
        "_ssh_args",
        lambda host: ["ssh", f"root@{host}"],
    )

    alias = pl.preview_alias("branch", "main", slug_prefix="finance-report-preview")
    removed = pl.cleanup_orphan_preview_containers(
        "finance_report/app", alias, runner=fake_runner
    )
    assert removed == [
        "finance_report-backend-branch-main",
        "finance_report-frontend-branch-main",
    ]
    assert len(calls) == 2
    rm_argv = shlex.split(calls[1][-1])
    assert rm_argv == [
        "docker",
        "rm",
        "-f",
        "finance_report-backend-branch-main",
        "finance_report-frontend-branch-main",
    ]

    # When VPS_HOST and INFRA2_WATCHDOG_SSH_HOST are unset -> clean no-op.
    calls.clear()
    monkeypatch.delenv("VPS_HOST", raising=False)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_HOST", raising=False)
    assert (
        pl.cleanup_orphan_preview_containers(
            "finance_report/app", alias, runner=fake_runner
        )
        == []
    )
    assert calls == []


def test_up_precleans_orphans_on_new_compose_and_retries_rollout_error_with_cleanup(
    monkeypatch,
):
    """Pre-clean orphan containers before creating a new compose, and retry once with orphan cleanup on rollout error."""
    cleanup_calls: list[tuple[str, str]] = []

    def fake_cleanup(service, alias, **_kwargs):
        cleanup_calls.append((service, alias.alias))
        return []

    monkeypatch.setattr(pl, "cleanup_orphan_preview_containers", fake_cleanup)

    class _RolloutRetryFakeDokploy(ConvergenceFakeDokploy):
        def __init__(self):
            super().__init__()
            self._deploy_count = 0

        def deploy_compose(self, compose_id):
            self._deploy_count += 1
            self._deployed = True
            return {}

        def get_compose_deployments(self, compose_id):
            records = [{"deploymentId": "dep-old", "status": "done"}]
            if self._deploy_count == 1:
                records.append({"deploymentId": "dep-1", "status": "error"})
            elif self._deploy_count >= 2:
                records.append({"deploymentId": "dep-1", "status": "error"})
                records.append({"deploymentId": "dep-2", "status": "done"})
            return records

    client = _RolloutRetryFakeDokploy()
    result = pl.execute_preview_up(
        "branch",
        "main",
        code="main",
        deps=PreviewDeps(
            client=client,
            domain="zitian.party",
            http_get=_ok_get,
            sleep=lambda _s: None,
        ),
        options=PreviewOptions(),
    )
    assert result.healthy is True
    assert client._deploy_count == 2
    assert cleanup_calls == [
        ("truealpha/app", "branch-main"),
        ("truealpha/app", "branch-main"),
    ]


def test_down_skips_ssh_orphan_cleanup_when_already_cleared(monkeypatch):
    """execute_preview_down skips SSH orphan cleanup when wait_for_containers_absent already confirmed 0 containers."""
    cleanup_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pl,
        "cleanup_orphan_preview_containers",
        lambda service, alias, **_kwargs: (
            cleanup_calls.append((service, alias.alias)) or []
        ),
    )
    client = ContainerListFakeDokploy([[], []])
    result = pl.execute_preview_down(
        "branch",
        "main",
        domain="zitian.party",
        client=client,
        attempts=3,
        _sleep=lambda _: None,
        service=SERVICE,
    )
    assert result.containers_cleared is True
    assert cleanup_calls == []
