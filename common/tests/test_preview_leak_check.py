"""Tests for the Dokploy preview leak detector + remediation (infra2-owned)."""

from __future__ import annotations

import json

from common.deploy import preview_leak_check as plc


class _FakeClient:
    def __init__(self, projects):
        self._projects = projects
        self.deleted: list[tuple[str, bool]] = []

    def list_projects(self):
        return self._projects

    def delete_compose(self, compose_id, *, delete_volumes=False):
        self.deleted.append((compose_id, delete_volumes))
        return {"ok": True}


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _opener_for(pages):
    state = {"i": 0}

    def opener(request, timeout=0):
        i = state["i"]
        state["i"] += 1
        batch = pages[i] if i < len(pages) else []
        return _Resp(json.dumps(batch).encode())

    return opener


def _raising_opener(request, timeout=0):
    raise OSError("github unreachable")


def _projects():
    # The current model: every preview compose lives under finance_report/preview,
    # named finance-report-preview-<alias>. `main` is the pre-rename bare orphan.
    return [
        {
            "name": "finance_report",
            "environments": [
                {"name": "staging", "compose": [{"name": "app", "composeId": "stg"}]},
                {
                    "name": "preview",
                    "compose": [
                        {
                            "name": "finance-report-preview-branch-main",
                            "composeId": "bm",
                        },
                        {
                            "name": "finance-report-preview-main",
                            "composeId": "mainslug",
                        },
                        {"name": "finance-report-preview-pr-5", "composeId": "pr5"},
                        {"name": "finance-report-preview-pr-777", "composeId": "pr777"},
                        {
                            "name": "finance-report-preview-canary-preview",
                            "composeId": "canary_slot",
                        },
                        {
                            "name": "finance-report-preview-pr-999",
                            "composeId": "canary",
                        },
                        {
                            "name": "finance-report-preview-tag-v1-2-3",
                            "composeId": "tag",
                        },
                        {
                            "name": "finance-report-preview-commit-1ab32d5",
                            "composeId": "commit",
                        },
                    ],
                },
            ],
        },
        {"name": "platform-signoz", "environments": []},  # unrelated, never touched
    ]


def test_collect_only_preview_env_composes() -> None:
    found = plc.collect_preview_composes(_projects())
    by_id = {c.compose_id: c.alias for c in found}
    # Only prefixed preview composes or valid-kind bare aliases are collected;
    # the staging `app` compose and the unrelated project contribute nothing.
    assert by_id == {
        "bm": "branch-main",
        "mainslug": "main",
        "pr5": "pr-5",
        "pr777": "pr-777",
        "canary_slot": "canary-preview",
        "canary": "pr-999",
        "tag": "tag-v1-2-3",
        "commit": "commit-1ab32d5",
    }


def test_select_reaps_invalid_prefix_closed_pr_and_deleted_branch() -> None:
    composes = plc.collect_preview_composes(_projects())
    orphans = plc.select_orphans(
        composes,
        open_pr_numbers={5},
        active_branches={"main"},
    )
    reaped = {c.compose_id for c, _ in orphans}
    # bare `main`, retired `canary-preview`/`tag-*`/`commit-*`, closed pr-777, closed pr-999 are reaped;
    # active branch-main and open pr-5 are kept.
    assert reaped == {"mainslug", "pr777", "canary", "canary_slot", "tag", "commit"}


def test_select_reaps_deleted_remote_branch() -> None:
    composes = plc.collect_preview_composes(_projects())
    orphans = plc.select_orphans(
        composes,
        open_pr_numbers={5, 777, 999},
        active_branches={"feat/other"},
    )
    reaped = {c.compose_id for c, _ in orphans}
    assert "bm" in reaped


def test_failsafe_keeps_prs_and_branches_when_sets_unknown_but_reaps_invalid_prefixes() -> (
    None
):
    composes = plc.collect_preview_composes(_projects())
    orphans = plc.select_orphans(composes, open_pr_numbers=None, active_branches=None)
    assert {c.compose_id for c, _ in orphans} == {
        "mainslug",
        "canary_slot",
        "tag",
        "commit",
    }


def test_orphan_reason_for_retired_and_active_kinds() -> None:
    assert plc.ALWAYS_KEEP_ALIASES == frozenset()
    assert plc.orphan_reason("canary-preview", open_pr_numbers=set()) is not None
    assert plc.orphan_reason("tag-v1-2-3", open_pr_numbers=set()) is not None
    assert plc.orphan_reason("commit-1ab32d5", open_pr_numbers=set()) is not None
    assert (
        plc.orphan_reason(
            "branch-main", open_pr_numbers=set(), active_branches={"main"}
        )
        is None
    )
    assert (
        plc.orphan_reason("branch-main", open_pr_numbers=set(), active_branches={"dev"})
        == "deleted-branch preview (branch-main)"
    )
    assert plc.orphan_reason("pr-999", open_pr_numbers={999}) is None
    assert plc.orphan_reason("pr-999", open_pr_numbers=set()) is not None


def test_fetch_open_prs_and_branches_paginate_and_failsafe() -> None:
    assert plc.fetch_open_pr_numbers(None) is None
    assert plc.fetch_remote_branches(None) is None
    got = plc.fetch_open_pr_numbers(
        "tok", opener=_opener_for([[{"number": 5}, {"number": 7}]])
    )
    assert got == {5, 7}
    got_branches = plc.fetch_remote_branches(
        "tok", opener=_opener_for([[{"name": "main"}, {"name": "feat/x"}]])
    )
    assert got_branches == {"main", "feat/x"}
    assert plc.fetch_open_pr_numbers("tok", opener=_raising_opener) is None
    assert plc.fetch_remote_branches("tok", opener=_raising_opener) is None


def _leak_opener(request, timeout=0):
    url = request.full_url
    if "/pulls" in url:
        return _Resp(json.dumps([{"number": 5}]).encode())
    if "/branches" in url:
        return _Resp(json.dumps([{"name": "main"}]).encode())
    return _Resp(b"[]")


def test_detect_reports_leaks_without_deleting() -> None:
    client = _FakeClient(_projects())
    result = plc.detect(client, token="tok", opener=_leak_opener)
    assert client.deleted == []  # detection never deletes
    assert {c.compose_id for c, _ in result["leaks"]} == {
        "mainslug",
        "pr777",
        "canary",
        "canary_slot",
        "tag",
        "commit",
    }
    assert result["open_pr_fetch"] == "ok"


def test_remediate_deletes_confirmed_leaks_with_volumes() -> None:
    client = _FakeClient(_projects())
    leaks = plc.detect(client, token="tok", opener=_leak_opener)["leaks"]
    plc.remediate(client, leaks)
    assert sorted(cid for cid, _ in client.deleted) == [
        "canary",
        "canary_slot",
        "commit",
        "mainslug",
        "pr777",
        "tag",
    ]
    assert all(delete_volumes is True for _, delete_volumes in client.deleted)


def test_main_detect_exits_nonzero_on_leak_and_never_deletes(monkeypatch) -> None:
    from common.deploy import dokploy_client as dokploy_module

    client = _FakeClient(_projects())
    monkeypatch.setattr(dokploy_module, "get_dokploy", lambda *a, **k: client)
    rc = plc.main(["--token", ""])
    assert rc == 1
    assert client.deleted == []


def test_main_remediate_deletes_and_exits_zero(monkeypatch) -> None:
    from common.deploy import dokploy_client as dokploy_module

    client = _FakeClient(_projects())
    monkeypatch.setattr(dokploy_module, "get_dokploy", lambda *a, **k: client)
    rc = plc.main(["--remediate", "--token", ""])
    assert rc == 0
    assert sorted(cid for cid, _ in client.deleted) == [
        "canary_slot",
        "commit",
        "mainslug",
        "tag",
    ]


def test_multi_project_leak_check_isolates_repos() -> None:
    projects = [
        {
            "name": "finance_report",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {"name": "finance-report-preview-pr-10", "composeId": "fr_10"},
                    ],
                }
            ],
        },
        {
            "name": "truealpha",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {"name": "truealpha-preview-pr-20", "composeId": "ta_20"},
                        {"name": "truealpha-preview-pr-30", "composeId": "ta_30"},
                    ],
                }
            ],
        },
    ]

    def opener(request, timeout=0):
        url = request.full_url
        if "finance_report" in url:
            # PR 10 open in finance_report, PR 20 is NOT
            batch = [{"number": 10}]
        elif "truealpha" in url:
            # PR 20 open in truealpha, PR 30 closed
            batch = [{"number": 20}]
        else:
            batch = []
        return _Resp(json.dumps(batch).encode())

    client = _FakeClient(projects)
    result = plc.detect(client, token="tok", opener=opener)
    leak_ids = {c.compose_id for c, _ in result["leaks"]}
    # ta_20 is kept (open in truealpha, even though not in finance_report)
    # fr_10 is kept (open in finance_report)
    # ta_30 is leaked (closed in truealpha)
    assert leak_ids == {"ta_30"}
    assert result["open_pr_fetch"] == "ok"


def test_detect_legacy_pr_compose_in_test_env_as_closed_pr() -> None:
    """Detect closed PR bare compose in test environment while ignoring non-PR composes."""
    projects = [
        {
            "name": "finance_report",
            "environments": [
                {
                    "name": "test",
                    "compose": [
                        {"name": "app", "composeId": "test_app"},
                        {"name": "e2e-runner", "composeId": "test_e2e"},
                        {"name": "pr-2656", "composeId": "DSJ7jnbs8zz39s545ahmL"},
                    ],
                },
                {
                    "name": "preview",
                    "compose": [
                        {"name": "pr-2657", "composeId": "bare_preview_pr"},
                    ],
                },
            ],
        }
    ]
    composes = plc.collect_preview_composes(projects)
    assert {(c.compose_id, c.alias) for c in composes} == {
        ("DSJ7jnbs8zz39s545ahmL", "pr-2656"),
        ("bare_preview_pr", "pr-2657"),
    }

    client = _FakeClient(projects)
    result = plc.detect(
        client,
        token="tok",
        opener=lambda req, timeout=0: _Resp(
            json.dumps([{"number": 2657}] if "/pulls" in req.full_url else []).encode()
        ),
    )
    assert [(c.compose_id, reason) for c, reason in result["leaks"]] == [
        ("DSJ7jnbs8zz39s545ahmL", "closed-PR preview (pr-2656)")
    ]


def _platform_slots():
    return [
        {
            "name": "platform",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {"name": "platform-todo-preview-pr-10", "composeId": "pt_10"},
                        {"name": "platform-todo-preview-pr-20", "composeId": "pt_20"},
                    ],
                }
            ],
        }
    ]


def test_platform_slot_is_judged_against_infra2_prs_not_an_app_repo(
    monkeypatch,
) -> None:
    from common.deploy import env_config

    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        "platform/todo",
        env_config.PreviewServiceConfig(
            project="platform",
            slug_prefix="platform-todo-preview",
            compose_path="x",
            db_name="",
            base_subdomain="todo",
        ),
    )
    seen = []

    def opener(request, timeout=0):
        url = request.full_url
        seen.append(url)
        # infra2 has PR 10 open. finance_report has PR 20 open: it must not count.
        if "/wangzitian0/infra2/" in url:
            batch = [{"number": 10}]
        elif "finance_report" in url:
            batch = [{"number": 20}]
        else:
            batch = []
        return _Resp(json.dumps(batch).encode())

    result = plc.detect(_FakeClient(_platform_slots()), token="tok", opener=opener)
    assert {c.compose_id for c, _ in result["leaks"]} == {"pt_20"}
    assert any("/wangzitian0/infra2/pulls" in u for u in seen)


def test_one_platform_prefix_per_unit_not_per_project(monkeypatch) -> None:
    from common.deploy import env_config

    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        "platform/todo",
        env_config.PreviewServiceConfig(
            project="platform",
            slug_prefix="platform-todo-preview",
            compose_path="x",
            db_name="",
            base_subdomain="todo",
        ),
    )
    other = env_config.PreviewServiceConfig(
        project="platform",
        slug_prefix="platform-other-preview",
        compose_path="x",
        db_name="",
        base_subdomain="other",
    )
    monkeypatch.setitem(env_config._PREVIEW_SERVICE_CONFIGS, "platform/other", other)
    projects = _platform_slots()
    projects[0]["environments"][0]["compose"].append(
        {"name": "platform-other-preview-pr-30", "composeId": "po_30"}
    )
    found = {c.compose_id: c.alias for c in plc.collect_preview_composes(projects)}
    assert found == {"pt_10": "pr-10", "pt_20": "pr-20", "po_30": "pr-30"}


def test_detect_flags_stale_ephemeral_branch_main_and_keeps_fresh() -> None:
    class _AgedClient(_FakeClient):
        def __init__(self, projects, deployments_by_id, compose_by_id):
            super().__init__(projects)
            self._deps = deployments_by_id
            self._comps = compose_by_id

        def get_compose_deployments(self, compose_id: str):
            return self._deps.get(compose_id, [])

        def get_compose(self, compose_id: str):
            return self._comps.get(compose_id, {})

    projects = [
        {
            "name": "finance_report",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {
                            "name": "finance-report-preview-branch-main",
                            "composeId": "bm_stale",
                        }
                    ],
                },
            ],
        },
        {
            "name": "truealpha",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {
                            "name": "truealpha-preview-branch-main",
                            "composeId": "bm_fresh",
                        }
                    ],
                },
            ],
        },
    ]
    # bm_stale: last deployed ~17.5 hours ago -> leaked even while `main` is active and token is None.
    # bm_fresh: compose created 20 days ago, but deployed 10 min ago -> kept.
    client = _AgedClient(
        projects,
        deployments_by_id={
            "bm_stale": [{"finishedAt": "2026-11-14T10:00:00Z"}],
            "bm_fresh": [{"finishedAt": "2026-11-15T03:23:20Z"}],
        },
        compose_by_id={
            "bm_stale": {"createdAt": "2026-10-19T07:46:03Z"},
            "bm_fresh": {"createdAt": "2026-10-19T07:46:03Z"},
        },
    )
    from datetime import datetime, timezone

    now_epoch = datetime(2026, 11, 15, 3, 33, 20, tzinfo=timezone.utc).timestamp()
    result = plc.detect(client, token=None, now_epoch=now_epoch)
    assert [
        (c.compose_id, "leaked ephemeral preview" in why) for c, why in result["leaks"]
    ] == [("bm_stale", True)]
    plc.remediate(client, result["leaks"])
    assert client.deleted == [("bm_stale", True)]


def test_detect_flags_orphan_preview_containers_via_dokploy_http_only(
    monkeypatch,
) -> None:
    """#2424: client.get_containers() detects orphan preview containers without SSH or flagging staging/prod."""
    from common.deploy import dokploy_client as dokploy_module

    class _ContainerClient(_FakeClient):
        def __init__(self, projects, containers):
            super().__init__(projects)
            self._containers = containers

        def get_containers(self):
            return self._containers

    projects = [
        {
            "name": "finance_report",
            "environments": [
                {
                    "name": "preview",
                    "compose": [
                        {
                            "name": "finance-report-preview-branch-main",
                            "composeId": "bm",
                        }
                    ],
                }
            ],
        }
    ]
    containers = [
        {"name": "/finance_report-backend-branch-main"},  # backed by active compose
        {"name": "/finance_report-backend-staging"},  # staging, never flagged
        {"name": "/finance_report-backend"},  # prod, never flagged
        {"name": "/finance_report-backend-pr-999"},  # orphan!
        {"name": "/truealpha-llm-sha-abc1234"},  # orphan!
    ]
    client = _ContainerClient(projects, containers)
    result = plc.detect(client, token=None)
    assert result["leaks"] == []
    assert [name for name, _why in result["orphan_containers"]] == [
        "finance_report-backend-pr-999",
        "truealpha-llm-sha-abc1234",
    ]

    monkeypatch.setattr(dokploy_module, "get_dokploy", lambda *a, **k: client)
    assert plc.main(["--token", ""]) == 1
    assert client.deleted == []


def test_main_remediate_orphan_containers_fails_closed_without_ssh_host(
    monkeypatch, capsys
) -> None:
    from common.deploy import dokploy_client as dokploy_module

    class _ContainerClient(_FakeClient):
        def get_containers(self):
            return [{"name": "/finance_report-backend-pr-999"}]

    client = _ContainerClient(
        [
            {
                "name": "finance_report",
                "environments": [{"name": "preview", "compose": []}],
            }
        ]
    )
    monkeypatch.setattr(dokploy_module, "get_dokploy", lambda *a, **k: client)
    monkeypatch.delenv("INFRA2_WATCHDOG_SSH_HOST", raising=False)
    monkeypatch.delenv("VPS_HOST", raising=False)

    rc = plc.main(["--remediate", "--token", ""])
    out = capsys.readouterr().out
    assert rc == 1
    assert "remediation failed: host cleanup incomplete" in out
    summary = json.loads(out.strip().splitlines()[-1])
    assert summary["remediated"] is False


def test_main_remediate_orphan_containers_removes_via_ssh_and_exits_zero(
    monkeypatch, capsys
) -> None:
    import shlex
    from types import SimpleNamespace
    from common.deploy import dokploy_client as dokploy_module

    class _ContainerClient(_FakeClient):
        def get_containers(self):
            return [{"name": "/finance_report-backend-pr-999"}]

    client = _ContainerClient(
        [
            {
                "name": "finance_report",
                "environments": [{"name": "preview", "compose": []}],
            }
        ]
    )
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dokploy_module, "get_dokploy", lambda *a, **k: client)
    monkeypatch.setenv("INFRA2_WATCHDOG_SSH_HOST", "vps.example")
    monkeypatch.setattr(plc.subprocess, "run", fake_run)
    monkeypatch.setattr(
        plc.schema_gate, "_ssh_args", lambda host: ["ssh", f"root@{host}"]
    )

    rc = plc.main(["--remediate", "--token", ""])
    out = capsys.readouterr().out
    assert rc == 0
    assert "REMOVED_ORPHAN_CONTAINER finance_report-backend-pr-999" in out
    summary = json.loads(out.strip().splitlines()[-1])
    assert summary["remediated"] is True
    assert len(calls) == 1
    assert shlex.split(calls[0][-1]) == [
        "docker",
        "rm",
        "-f",
        "finance_report-backend-pr-999",
    ]
