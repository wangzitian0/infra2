"""A Canary line graduates to production by mechanical edits that ride the release of its App."""

from __future__ import annotations

from pathlib import Path

import pytest

from common.deploy import canary_graduation as grad
from common.deploy import pin_sync_bot
from common.deploy.instance_names import load_app_rows

ROOT = Path(__file__).resolve().parents[2]

_DEPLOYER = """class AppDeployer(Deployer):
    service = "app"
    health_path = "/health"
    # A new Canary line starts in Staging only, until its promotion (onboarding SOP).
    not_yet_in_production = True

    probes = ()
"""
_REGISTRY = """SERVICES = (
    Service(
        "todo_v4_8/todo_v4_8/10.app",
        "todo_v4_8",
        "app",
        ("todo_v4_8/todo_v4_8/10.app/env.manifest.json",),
        store_only_keys=("S3_BUCKET",),
    ),
    Service(
        "todo_v4_9/todo_v4_9/10.app",
        "todo_v4_9",
        "app",
        ("todo_v4_9/todo_v4_9/10.app/env.manifest.json",),
        environments=("staging",),
        store_only_keys=("S3_BUCKET",),
    ),
)
"""
_ALERTS = """{
  "rules": [
    {
      "alert_name": "TodoV49AppTelemetryAbsent",
      "environments": ["staging"],
      "severity": "error"
    }
  ]
}
"""
_SIGNALS = """signals:
  - signal_id: production.todo-v4-8-api.public-route
    environment: production
    severity: error
    renotify_window_sec: 0

  - signal_id: staging.todo-v4-9-api.public-route
    environment: staging
    component: app
    severity: warning
    renotify_window_sec: 0

  - signal_id: staging.other.public-route
    environment: staging
"""


def _tree(tmp_path: Path, *, deployer: str = _DEPLOYER) -> Path:
    files = {
        grad.deployer_path("todo_v4_9"): deployer,
        grad.alert_rules_path("todo_v4_9"): _ALERTS,
        grad.REGISTRY_PATH: _REGISTRY,
        grad.WATCHDOG_SIGNALS_PATH: _SIGNALS,
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8")


def test_the_four_edits_are_exactly_the_hand_made_graduation(tmp_path) -> None:
    root = _tree(tmp_path)
    assert grad.is_staging_only("todo_v4_9/app", repo_root=root)

    changed = grad.graduate_canary_line("todo_v4_9/app", repo_root=root)

    assert sorted(changed) == sorted(
        [
            grad.deployer_path("todo_v4_9"),
            grad.alert_rules_path("todo_v4_9"),
            grad.REGISTRY_PATH,
            grad.WATCHDOG_SIGNALS_PATH,
        ]
    )
    assert not grad.is_staging_only("todo_v4_9/app", repo_root=root)
    assert _read(root, grad.deployer_path("todo_v4_9")) == (
        'class AppDeployer(Deployer):\n    service = "app"\n'
        '    health_path = "/health"\n\n    probes = ()\n'
    )
    registry = _read(root, grad.REGISTRY_PATH)
    assert registry == _REGISTRY.replace('        environments=("staging",),\n', "")
    assert "environments" not in _read(root, grad.alert_rules_path("todo_v4_9"))
    signals = _read(root, grad.WATCHDOG_SIGNALS_PATH)
    assert signals == _SIGNALS.replace(
        "  - signal_id: staging.todo-v4-9-api.public-route\n",
        "  - signal_id: production.todo-v4-9-api.public-route\n"
        "    environment: production\n    component: app\n    severity: error\n"
        "    renotify_window_sec: 0\n\n"
        "  - signal_id: staging.todo-v4-9-api.public-route\n",
    )


def test_a_graduated_line_is_left_alone_and_a_second_call_changes_nothing(
    tmp_path,
) -> None:
    root = _tree(tmp_path)
    assert grad.graduate_canary_line("todo_v4_9/app", repo_root=root)
    before = {
        rel: _read(root, rel)
        for rel in (grad.REGISTRY_PATH, grad.WATCHDOG_SIGNALS_PATH)
    }

    assert grad.graduate_canary_line("todo_v4_9/app", repo_root=root) == []

    assert before == {rel: _read(root, rel) for rel in before}


@pytest.mark.parametrize(
    "broken",
    [
        ("registry", _REGISTRY.replace('        "todo_v4_9/todo_v4_9/10.app",\n', "")),
        ("signals", _SIGNALS.replace("staging.todo-v4-9-api", "staging.renamed")),
        ("signals", _SIGNALS.replace("severity: warning", "severity: info")),
    ],
)
def test_an_unexpected_shape_writes_nothing(tmp_path, broken) -> None:
    root = _tree(tmp_path)
    which, text = broken
    rel = grad.REGISTRY_PATH if which == "registry" else grad.WATCHDOG_SIGNALS_PATH
    (root / rel).write_text(text, encoding="utf-8")
    before = {p: _read(root, p) for p in (grad.deployer_path("todo_v4_9"), rel)}

    with pytest.raises(ValueError):
        grad.graduate_canary_line("todo_v4_9/app", repo_root=root)

    assert before == {p: _read(root, p) for p in before}


def test_a_service_that_is_not_an_app_id_is_refused(tmp_path) -> None:
    with pytest.raises(ValueError):
        grad.graduate_canary_line("platform/postgres", repo_root=tmp_path)


def test_the_sync_graduates_the_line_that_a_moved_app_locks(
    tmp_path, monkeypatch
) -> None:
    root = _tree(tmp_path)

    class _Line:
        service = "todo_v4_9/app"

    monkeypatch.setattr(pin_sync_bot, "canary_lines", lambda _root: ["line"])
    monkeypatch.setattr(
        pin_sync_bot,
        "canary_line_for_version",
        lambda sdk, _lines: _Line() if sdk.startswith("4.9.") else None,
    )

    found = pin_sync_bot._graduate_lines_of(
        root, {"finance_report/app": "4.9.2", "truealpha/app": "4.3.0", "x/app": ""}
    )

    assert list(found) == ["todo_v4_9/app"]
    apps, paths = found["todo_v4_9/app"]
    assert apps == ["finance_report/app"]
    assert grad.REGISTRY_PATH in paths
    assert not grad.is_staging_only("todo_v4_9/app", repo_root=root)
    # a second sync of an App on the same line finds nothing left to graduate
    assert pin_sync_bot._graduate_lines_of(root, {"truealpha/app": "4.9.5"}) == {}


def test_every_staging_only_line_of_the_tree_graduates_into_a_consistent_set(
    tmp_path,
) -> None:
    """On a copy of the real files: the edits of each flagged line leave no Staging-only mark."""
    flagged = [
        f"{row.id}/app"
        for row in load_app_rows()
        if row.release_line and grad.is_staging_only(f"{row.id}/app", repo_root=ROOT)
    ]
    if not flagged:
        pytest.skip("every Canary line of the App table is in production")
    for service in flagged:
        app_id = service.partition("/")[0]
        for rel in (
            grad.deployer_path(app_id),
            grad.alert_rules_path(app_id),
            grad.REGISTRY_PATH,
            grad.WATCHDOG_SIGNALS_PATH,
        ):
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                (ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8"
            )
        assert grad.graduate_canary_line(service, repo_root=tmp_path)
        assert not grad.is_staging_only(service, repo_root=tmp_path)
        slug = app_id.replace("_", "-")
        signals = (tmp_path / grad.WATCHDOG_SIGNALS_PATH).read_text(encoding="utf-8")
        assert f"signal_id: production.{slug}-api.public-route" in signals
        assert f'"{app_id}/{app_id}/10.app"' in (
            tmp_path / grad.REGISTRY_PATH
        ).read_text(encoding="utf-8")
        assert 'environments=("staging",)' not in _block(
            (tmp_path / grad.REGISTRY_PATH).read_text(encoding="utf-8"), app_id
        )


def _block(registry: str, app_id: str) -> str:
    start = registry.index(f'        "{app_id}/{app_id}/10.app",\n')
    return registry[start : registry.index("\n    ),\n", start)]


def test_the_pull_request_names_the_edits_and_the_production_step() -> None:
    body = "\n".join(
        pin_sync_bot._graduation_section(
            "todo_v4_9/app", ["truealpha/app"], ["a/b.py", "c.yaml"]
        )
    )

    assert "### Graduates Canary `todo_v4_9/app` to production" in body
    assert "`truealpha/app`" in body and "`a/b.py`, `c.yaml`" in body
    assert (
        "DEPLOY_ENV=production invoke vault.setup-approle --project=todo_v4_9 "
        "--service=app" in body
    )


def test_a_line_in_an_unexpected_shape_is_warned_about_and_does_not_stop_the_sync(
    tmp_path, monkeypatch, capsys
) -> None:
    root = _tree(tmp_path)
    (root / grad.WATCHDOG_SIGNALS_PATH).write_text(
        _SIGNALS.replace("staging.todo-v4-9-api", "staging.renamed"), encoding="utf-8"
    )

    class _Line:
        service = "todo_v4_9/app"

    monkeypatch.setattr(pin_sync_bot, "canary_lines", lambda _root: ["line"])
    monkeypatch.setattr(
        pin_sync_bot, "canary_line_for_version", lambda _sdk, _lines: _Line()
    )

    assert pin_sync_bot._graduate_lines_of(root, {"truealpha/app": "4.9.2"}) == {}

    assert "todo_v4_9/app is not graduated" in capsys.readouterr().err
    assert grad.is_staging_only("todo_v4_9/app", repo_root=root)
