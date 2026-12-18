"""The reality probe: what each environment serves, next to its newest deploy in the ledger
(#2518 slice 1.3)."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path

import pytest

from common.delivery import reality
from common.delivery.ledger import Window

NOW = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
STAGING = "staging.release_validation"
PROD = "prod.release_integrity"
FR = "finance_report/app"
BACKEND = "ghcr.io/wangzitian0/finance_report-backend"
FRONTEND = "ghcr.io/wangzitian0/finance_report-frontend"
MANIFEST = {
    "repositories": [
        {
            "id": "finance-report",
            "health": {
                "staging": "https://report-staging.example/api/health",
                "production": "https://report.example/api/health",
            },
        },
        {
            "id": "infra2-sdk",
            "app_releases": {
                "todo_v4_16/app": {
                    "release_tag": "v4.16.10",
                    "health": {"staging": "https://todo-staging.example/api/health"},
                }
            },
        },
    ]
}
APPS = [
    ("finance_report", "finance-report"),
    ("todo_v4_16", "infra2-sdk"),
    ("lost", "x"),
]


def _check(name: str, detail: str = "", ok: bool = True) -> dict:
    return {"name": name, "ok": ok, "skipped": False, "seconds": 1.0, "detail": detail}


def _entry(
    run_id: int,
    env: str,
    checks: list[dict],
    *,
    deployed: tuple[str, ...] = (FR,),
    at: str = "2026-12-17T16:10:00Z",
    attempt: int = 1,
) -> dict:
    record = {
        "env": env,
        "phase": "operation",
        "subject": "tag:v4.10.42",
        "verdict": "pass" if all(c["ok"] for c in checks) else "fail",
        "checks": checks,
        "deploy_outcomes": {unit: "deployed" for unit in deployed},
        "started_at": at,
        "finished_at": at,
    }
    return {
        "workflow": "reconcile-iac-inputs.yml",
        "run_id": run_id,
        "run_attempt": attempt,
        "run_created_at": at,
        "finished_at": at,
        "conclusion": "success",
        "records": [{"fresh": True, "record": record}],
        "records_complete": True,
    }


def _deploy(
    run_id: int, release: str, backend: str, *, env: str = STAGING, at: str
) -> dict:
    return _entry(
        run_id,
        env,
        [
            _check(f"staging:{FR}"),
            _check(f"digest:{FR}:{BACKEND}", backend),
            _check(f"digest:{FR}:{FRONTEND}", "sha256:" + "f" * 64),
            _check(f"{FR}:smoke", f"[{release}] smoke passed"),
        ],
        at=at,
    )


def test_each_app_gets_the_route_of_its_release_row_or_of_its_repository() -> None:
    urls = reality.health_urls(MANIFEST, APPS)
    assert urls == {
        "finance_report": {
            "staging": "https://report-staging.example/api/health",
            "production": "https://report.example/api/health",
        },
        "todo_v4_16": {"staging": "https://todo-staging.example/api/health"},
        "lost": {},
    }


def test_the_newest_deploy_of_a_unit_names_its_release_and_its_digests() -> None:
    old = _deploy(1, "v0.3.62", "sha256:" + "1" * 64, at="2026-12-16T10:00:00Z")
    new = _deploy(2, "v0.3.63", "sha256:" + "2" * 64, at="2026-12-17T16:10:00Z")
    rerun = _deploy(2, "v0.3.63", "sha256:" + "3" * 64, at="2026-12-17T17:00:00Z")
    rerun["run_attempt"] = 2
    deploys, empty = reality.newest_deploys([new, old, rerun], [FR])
    deploy = deploys["staging", FR]
    assert (deploy.run_id, deploy.attempt, deploy.release) == (2, 2, "v0.3.63")
    assert deploy.digests[BACKEND] == "sha256:" + "3" * 64
    assert empty == []
    assert ("production", FR) not in deploys


def test_a_deploy_with_no_digest_or_an_empty_one_is_listed() -> None:
    no_digest = _entry(
        5, PROD, [_check(f"prod:{FR}"), _check(f"{FR}:smoke", "[v0.3.61] smoke")]
    )
    blank = _entry(
        6, STAGING, [_check(f"digest:{FR}:{BACKEND}", "  ")], at="2026-12-17T18:00:00Z"
    )
    other = _entry(
        7, STAGING, [_check("staging:platform/s3")], deployed=("platform/s3",)
    )
    deploys, empty = reality.newest_deploys([no_digest, blank, other], [FR])
    assert [(e.environment, e.run_id, e.image) for e in empty] == [
        ("production", 5, "-"),
        ("staging", 6, BACKEND),
    ]
    # Only the units of the App table: an infra unit has no digest to report.
    assert all(e.unit == FR for e in empty)
    assert deploys["production", FR].release == "v0.3.61"
    assert deploys["staging", FR].digests == {BACKEND: ""}


def test_critical_reds_are_red_checks_and_red_entries_that_mark_themselves_critical() -> (
    None
):
    body = {
        "status": "healthy",
        "checks": {"database": {"ok": True}, "mcp": {"ok": False}},
        "advisory_checks": {"llm": {"ok": False, "required": False}},
        "nightly_verdicts": [
            {"check": "job_run_health", "ok": False, "kind": "critical"},
            {"check": "theme_purity", "ok": False, "kind": "fact"},
            {"check": "macro_freshness", "ok": True, "kind": "critical"},
        ],
    }
    assert reality.critical_reds(body) == (
        "checks.mcp",
        "nightly_verdicts.job_run_health",
    )


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "no", Message(), io.BytesIO(body))


def test_a_health_body_is_read_from_a_non_2xx_answer_too() -> None:
    def fetcher(url, _timeout):
        if "down" in url:
            raise _http_error(503, json.dumps({"status": "unhealthy"}).encode())
        if "html" in url:
            raise _http_error(502, b"<html>bad gateway</html>")
        raise OSError("refused")

    assert reality.read_health("https://down", fetcher) == ({"status": "unhealthy"}, "")
    assert reality.read_health("https://html", fetcher) == (None, "HTTP 502")
    assert reality.read_health("https://gone", fetcher) == (
        None,
        "unreachable (OSError)",
    )


def test_a_row_compares_the_body_with_the_newest_deploy() -> None:
    backend = "sha256:" + "2" * 64
    deploys, _ = reality.newest_deploys(
        [_deploy(2, "v0.3.63", backend, at="2026-12-17T16:10:00Z")], [FR]
    )
    bodies = {
        "https://report-staging.example/api/health": {
            "status": "healthy",
            "version": "v0.3.63",
            "image_digest": backend,
        },
        "https://report.example/api/health": {
            "status": "healthy",
            "version": "v0.3.61",
            "image_digest": "sha256:" + "9" * 64,
        },
        "https://todo-staging.example/api/health": {
            "status": "healthy",
            "version": "v4.16.10",
        },
    }
    rows = reality.probe(
        APPS, reality.health_urls(MANIFEST, APPS), deploys, lambda url, _t: bodies[url]
    )
    by = {(row.environment, row.app): row for row in rows}
    assert len(rows) == 3
    staging = by["staging", "finance_report"]
    assert (staging.version_match, staging.digest_match) == (True, True)
    # No production deploy in the window: nothing to compare.
    prod = by["production", "finance_report"]
    assert (prod.deploy, prod.version_match, prod.digest_match) == (None, None, None)
    todo = by["staging", "todo_v4_16"]
    assert (todo.version_match, todo.digest_match) == (None, None)

    lines = reality.render(rows, [], NOW)
    assert lines[1].split()[:7] == [
        "staging", "finance_report", "healthy", "v0.3.63", "222222222222",
        "v0.3.63", "222222222222,ffffffffffff",
    ]  # fmt: skip
    assert lines[1].endswith("run 2/1, 14 h ago")
    assert "none in the window" in lines[2]
    assert lines[-1] == "deploy records with an empty digest: 0 units in 0 runs"


def test_a_served_release_that_differs_from_the_ledger_is_a_diff() -> None:
    deploys, _ = reality.newest_deploys(
        [_deploy(2, "v0.3.62", "sha256:" + "2" * 64, at="2026-12-17T16:10:00Z")], [FR]
    )
    served = {
        "status": "healthy",
        "version": "v0.3.63",
        "image_digest": "sha256:" + "3" * 64,
    }
    rows = reality.probe(
        [APPS[0]],
        {"finance_report": {"staging": "https://s"}},
        deploys,
        lambda *_: served,
    )
    assert (rows[0].version_match, rows[0].digest_match) == (False, False)
    lines = reality.render(rows, [], NOW)
    assert "DIFF     DIFF" in lines[1]
    assert lines[2].startswith("DIFF: the body differs from the newest deploy")


def test_the_command_prints_one_row_for_each_environment_and_app(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness/repos.yaml").write_text(json.dumps(MANIFEST), encoding="utf-8")
    (tmp_path / "harness/apps.yaml").write_text(
        "apps:\n"
        "  - {id: finance_report, repository: finance-report, path: ., stores: {}, images: [a]}\n",
        encoding="utf-8",
    )
    entry = _deploy(2, "v0.3.63", "sha256:" + "2" * 64, at="2026-12-17T16:10:00Z")
    reads: list[tuple[bool, bool]] = []

    def fake_window(_root, _since, *, fetch, lazy):
        reads.append((fetch, lazy))
        return Window(entries=(entry,), tip="abc1234def", notes=(), git_reads=1)

    monkeypatch.setattr(reality, "read_window", fake_window)
    served = {
        "status": "healthy",
        "version": "v0.3.63",
        "image_digest": "sha256:" + "2" * 64,
    }
    assert (
        reality.main(["--root", str(tmp_path), "--offline"], fetcher=lambda *_: served)
        == 0
    )
    out = capsys.readouterr().out.splitlines()
    assert reads == [(False, False)]
    assert out[0].startswith("reality probe at ")
    assert (
        "it gates nothing" in out[0] and "newest entry 2026-12-17T16:10:00Z" in out[0]
    )
    assert [line.split()[:2] for line in out[2:4]] == [
        ["staging", "finance_report"],
        ["production", "finance_report"],
    ]

    assert (
        reality.main(
            ["--root", str(tmp_path), "--offline", "--json"], fetcher=lambda *_: served
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [(r["environment"], r["version_match"]) for r in payload["rows"]] == [
        ("staging", True),
        ("production", None),
    ]


@pytest.mark.parametrize("argv", [["reality", "--help"]])
def test_the_harness_command_runs_the_probe(argv, capsys) -> None:
    from common.core import harness_cli

    with pytest.raises(SystemExit) as stop:
        harness_cli.main(argv)
    assert stop.value.code == 0
    assert "python -m tools.harness reality" in capsys.readouterr().out
