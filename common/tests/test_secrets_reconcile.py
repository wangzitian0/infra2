"""tools/secrets_reconcile + its CI wrapper: names only, findings gate, paging policy."""

from __future__ import annotations

import json
import types
from pathlib import Path

import yaml

from common.observability.capacity import CapacityReading
from common.security.backends import SecretsError, WriteResult, op_item, vault_path

from common.security.registry import SERVICES, Service, lookup
from common.security import secrets_reconcile
from tools import secrets_reconcile_check

ROOT = Path(__file__).resolve().parents[2]


class MemoryBackend:
    def __init__(self, items=None, *, fail: str | None = None):
        self.items = {k: dict(v) for k, v in (items or {}).items()}
        self.fail = fail

    def read(self, path):
        if self.fail:
            raise SecretsError(self.fail)
        return dict(self.items.get(path, {}))

    def write(self, path, values):
        current = self.items.setdefault(path, {})
        changed = tuple(k for k, v in values.items() if current.get(k) != v)
        current.update(values)
        return WriteResult(changed=changed)


def _service(tmp_path) -> Service:
    manifest = {
        "contract_version": 2,
        "source": "t",
        "fields": [
            {"field": "mode", "env": "ALERT_DELIVERY_MODE", "source": "human"},
            {
                "field": "tok",
                "env": "BRIDGE_TOKEN",
                "source": "runtime",
                "sensitive": True,
            },
        ],
    }
    (tmp_path / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
    return Service(
        str(tmp_path),
        "platform",
        "alerting",
        (str(tmp_path / "m.json"),),
        environments=("staging",),
    )


def test_reconcile_rows_carry_names_only_and_flag_drift(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))
    store = MemoryBackend(
        {
            vault_path("platform", "staging", "alerting"): {
                "ALERT_DELIVERY_MODE": "feishu_webhook",
                "BRIDGE_TOKEN": "t",
                "LEFTOVER": "x",
            }
        }
    )
    human = MemoryBackend(
        {
            op_item("platform", "staging", "alerting"): {
                "ALERT_DELIVERY_MODE": "feishu_app"
            }
        }
    )
    rows = secrets_reconcile.reconcile_stores(
        services=(service,), store=store, human=human
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["service"] == "platform/alerting" and row["env"] == "staging"
    assert row["ok"] is False
    assert "LEFTOVER" in row["unclassified"] and "ALERT_DELIVERY_MODE" in row["stale"]
    assert "feishu" not in json.dumps(rows)  # values never leave the store


def test_reconcile_survives_1password_outage_with_a_note(tmp_path, monkeypatch) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))
    store = MemoryBackend(
        {
            vault_path("platform", "staging", "alerting"): {
                "ALERT_DELIVERY_MODE": "feishu_webhook",
                "BRIDGE_TOKEN": "t",
            }
        }
    )
    rows = secrets_reconcile.reconcile_stores(
        services=(service,), store=store, human=MemoryBackend(fail="op: not signed in")
    )
    assert rows[0]["ok"] is True
    assert "1Password unavailable" in rows[0]["note"]


def test_previews_are_skipped_and_bootstrap_is_production_only(
    tmp_path, monkeypatch
) -> None:
    runner = next(s for s in SERVICES if s.id == "bootstrap/iac_runner")
    assert runner.environments == ("production",)
    preview = lookup("finance_report", "app", preview=True)
    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))
    rows = secrets_reconcile.reconcile_stores(
        services=(preview,), store=MemoryBackend(), human=MemoryBackend()
    )
    assert rows == []  # a preview reads another environment's path; nothing of its own


def test_capacity_report_uses_readings_and_flags_exceeded() -> None:
    from common.observability.capacity import CLOUDFLARE_FREE_TIER

    limit = next(entry for entry in CLOUDFLARE_FREE_TIER if entry.window == "day")
    used = limit.limit + 500
    report = secrets_reconcile.capacity_report(
        readings=lambda: (CapacityReading(limit.name, used),)
    )
    assert [i.name for i in report.at_level("exceeded")] == [limit.name]
    assert (
        f"{limit.name} {used}/{limit.limit}/day exceeded"
        in secrets_reconcile.render([], report)
    )


# --- the KV write trend beside the verdict (2026-09-15: 1198/1000 with no history) ------

# Cloudflare's per-day KV puts for the account, 2026-09-09 .. 2026-09-16 10:00Z.
MEASURED_KV_WRITES = {
    "2026-09-09": 288,
    "2026-09-10": 298,
    "2026-09-11": 286,
    "2026-09-12": 288,
    "2026-09-13": 284,
    "2026-09-14": 290,
    "2026-09-15": 1198,
    "2026-09-16": 1157,
}


def _measured_fetch(calls):
    import datetime as dt

    def fetch(day: dt.date):
        calls.append(day.isoformat())
        used = MEASURED_KV_WRITES.get(day.isoformat())
        if used is None:
            return ()  # Cloudflare answered no account row
        return (
            CapacityReading("cloudflare.kv.read", 5300),
            CapacityReading("cloudflare.kv.write", used),
            CapacityReading("cloudflare.workers.requests", 6000),
        )

    return fetch


def test_capacity_section_reports_the_write_trend_around_the_verdict() -> None:
    import datetime as dt

    calls: list[str] = []
    report, trend, error = secrets_reconcile.capacity_section(
        today=dt.date(2026, 9, 16), fetch=_measured_fetch(calls)
    )
    assert error is None
    assert [i.name for i in report.at_level("exceeded")] == ["cloudflare.kv.write"]
    assert trend["name"] == "cloudflare.kv.write" and trend["limit"] == 1000
    assert [row["date"] for row in trend["days"]] == sorted(MEASURED_KV_WRITES)
    assert [row["used"] for row in trend["days"]] == [
        MEASURED_KV_WRITES[day] for day in sorted(MEASURED_KV_WRITES)
    ]
    assert [row["partial"] for row in trend["days"]] == [False] * 7 + [True]
    # one analytics query per day: yesterday's serves the verdict and the trend
    assert sorted(calls) == sorted(MEASURED_KV_WRITES)
    assert trend["rendered"] == (
        "cloudflare.kv.write/day (limit 1000; ! = over): 09-09 288 · 09-10 298 · "
        "09-11 286 · 09-12 288 · 09-13 284 · 09-14 290 · 09-15 1198! · "
        "09-16 1157! so far"
    )
    text = secrets_reconcile.render([], report, None, trend)
    assert "capacity: cloudflare.kv.write 1198/1000/day exceeded" in text
    assert "  cloudflare.kv.write/day (limit 1000; ! = over): 09-09 288" in text


def test_trend_tells_no_answer_from_no_writes() -> None:
    import datetime as dt

    def fetch(day):
        if day == dt.date(2026, 9, 14):
            return ()
        return (CapacityReading("cloudflare.workers.requests", 1),)

    rows = secrets_reconcile.reading_trend(fetch, today=dt.date(2026, 9, 16), days=2)
    assert [(row["date"], row["used"]) for row in rows] == [
        ("2026-09-14", None),
        ("2026-09-15", 0),
        ("2026-09-16", 0),
    ]
    rendered = secrets_reconcile.render_trend(
        {"name": "cloudflare.kv.write", "limit": 1000, "days": rows}
    )
    assert rendered.endswith("09-14 ? · 09-15 0 · 09-16 0 so far")


def test_an_unreadable_trend_never_hides_the_verdict() -> None:
    import datetime as dt

    measured = _measured_fetch([])

    def fetch(day):
        if day == dt.date(2026, 9, 10):
            raise RuntimeError("Cloudflare analytics failed with HTTP 429")
        return measured(day)

    report, trend, error = secrets_reconcile.capacity_section(
        today=dt.date(2026, 9, 16), fetch=fetch
    )
    assert report.at_level("exceeded") and trend is None
    assert error == "Cloudflare analytics failed with HTTP 429"
    text = secrets_reconcile.render([], report, None, None, error)
    assert "capacity: cloudflare.kv.write 1198/1000/day exceeded" in text
    assert "cloudflare.kv.write/day trend unavailable (Cloudflare analytics" in text


def test_build_report_carries_the_trend(monkeypatch) -> None:
    import datetime as dt

    monkeypatch.setattr(secrets_reconcile, "reconcile_stores", lambda: [])
    section = secrets_reconcile.capacity_section(
        today=dt.date(2026, 9, 15), fetch=_measured_fetch([])
    )
    monkeypatch.setattr(secrets_reconcile, "capacity_section", lambda: section)
    report = secrets_reconcile.build_report()
    assert report["ok"] is True  # 09-14 (290) is yesterday here
    assert report["capacity_trend"]["days"][-1] == {
        "date": "2026-09-15",
        "used": 1198,
        "partial": True,
    }
    assert report["capacity_trend_error"] is None
    assert "capacity: ok" in report["rendered"]
    assert "09-15 1198! so far" in report["rendered"]
    json.dumps(report)  # the ops-check job reads it back as JSON


def test_render_lists_findings_per_row() -> None:
    rows = [
        {
            "service": "platform/alerting",
            "env": "staging",
            "missing": ["FEISHU_APP_ID"],
            "empty": [],
            "unclassified": [],
            "stale": [],
            "ok": False,
        },
        {
            "service": "platform/redis",
            "env": "staging",
            "missing": [],
            "empty": [],
            "unclassified": [],
            "stale": [],
            "ok": True,
        },
    ]
    text = secrets_reconcile.render(rows, None, "cloudflare token unreadable")
    assert text.splitlines()[0] == "secrets reconcile: 1 ok, 1 with findings"
    assert "platform/alerting staging: missing=['FEISHU_APP_ID']" in text
    assert "capacity: unavailable (cloudflare token unreadable)" in text


def _resolver_for_root(root):
    from common.security.backends import SecretsResolver

    from common.security.registry import merged_manifest

    def resolver_for(service, env, *, store=None, human=None):
        return SecretsResolver(
            merged_manifest(service, root=Path("/")),
            project=service.project,
            service=service.service,
            env=env,
            store=store,
            human=human,
        )

    return resolver_for


# --- the CI wrapper -----------------------------------------------------------------


def test_check_runs_the_reconcile_inside_the_runner_over_its_env() -> None:
    args = secrets_reconcile_check.ssh_args(
        {
            "INFRA2_WATCHDOG_SSH_HOST": "vps",
            "INFRA2_WATCHDOG_SSH_KEY_PATH": "/k",
            "INFRA2_WATCHDOG_SSH_PORT": "2222",
        }
    )
    assert args[:2] == ["ssh", "-o"] and "-i" in args and "2222" in args
    assert args[-2] == "root@vps"
    assert args[-1].startswith("docker exec iac-runner sh -c ")
    assert (
        ". /secrets/.env" in args[-1]
        and "tools/secrets_reconcile.py --json" in args[-1]
    )


def test_check_returns_a_transport_error_when_ssh_fails() -> None:
    def runner(args, **kwargs):
        return types.SimpleNamespace(
            returncode=255, stdout="", stderr="ssh: connect failed"
        )

    report = secrets_reconcile_check.run({"VPS_HOST": "vps"}, runner=runner)
    assert report["ok"] is False and "connect failed" in report["transport_error"]
    assert (
        secrets_reconcile_check.page_worthy_summary(report) == ""
    )  # hiccups never page


def test_check_parses_the_remote_json_and_pages_only_on_confirmed_findings() -> None:
    payload = {
        "ok": False,
        "stores": [
            {
                "service": "platform/alerting",
                "env": "staging",
                "missing": ["FEISHU_APP_ID"],
                "empty": [],
                "unclassified": [],
                "stale": [],
                "ok": False,
            },
            {
                "service": "platform/redis",
                "env": "staging",
                "missing": [],
                "empty": [],
                "unclassified": [],
                "stale": [],
                "ok": True,
            },
        ],
        "capacity": {
            "ok": False,
            "items": [
                {
                    "name": "kv_writes",
                    "used": 1200,
                    "limit": 1000,
                    "window": "day",
                    "level": "exceeded",
                },
                {
                    "name": "kv_reads",
                    "used": 50,
                    "limit": 100000,
                    "window": "day",
                    "level": "ok",
                },
            ],
        },
        "rendered": "x",
    }

    def runner(args, **kwargs):
        return types.SimpleNamespace(
            returncode=1, stdout="warning: noise\n" + json.dumps(payload), stderr=""
        )

    report = secrets_reconcile_check.run({"VPS_HOST": "vps"}, runner=runner)
    summary = secrets_reconcile_check.page_worthy_summary(report)
    assert "- platform/alerting staging: missing=['FEISHU_APP_ID']" in summary
    assert "- quota kv_writes 1200/1000 per day exceeded" in summary
    assert "kv_reads" not in summary and "platform/redis" not in summary


def test_an_exceeded_quota_pages_with_its_trend() -> None:
    report = {
        "ok": False,
        "stores": [],
        "capacity": {
            "ok": False,
            "items": [
                {
                    "name": "cloudflare.kv.write",
                    "used": 1198,
                    "limit": 1000,
                    "window": "day",
                    "level": "exceeded",
                },
                {
                    "name": "cloudflare.kv.delete",
                    "used": 1,
                    "limit": 1000,
                    "window": "day",
                    "level": "ok",
                },
            ],
        },
        "capacity_trend": {
            "name": "cloudflare.kv.write",
            "limit": 1000,
            "days": [],
            "rendered": "cloudflare.kv.write/day (limit 1000; ! = over): 09-15 1198!",
        },
    }
    assert secrets_reconcile_check.page_worthy_summary(report) == (
        "- quota cloudflare.kv.write 1198/1000 per day exceeded\n"
        "  cloudflare.kv.write/day (limit 1000; ! = over): 09-15 1198!"
    )
    # a report from a runner without the trend still pages the quota line alone
    del report["capacity_trend"]
    assert secrets_reconcile_check.page_worthy_summary(report) == (
        "- quota cloudflare.kv.write 1198/1000 per day exceeded"
    )


def test_ops_checks_schedules_the_reconcile_and_alerts_out_of_band() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ops-checks.yml").read_text(encoding="utf-8")
    )
    assert {"cron": "27 8 * * *"} in workflow["on"]["schedule"]
    assert (
        "secrets-reconcile"
        in workflow["on"]["workflow_dispatch"]["inputs"]["task"]["options"]
    )
    job = workflow["jobs"]["secrets-reconcile"]
    assert "27 8 * * *" in job["if"]
    steps = {step["name"]: step for step in job["steps"]}
    assert (
        "python -m tools.secrets_reconcile_check"
        in steps["Run the secrets reconcile inside the iac-runner"]["run"]
    )
    alert = steps["Alert on confirmed findings"]
    assert (
        "common.observability.page_dedup alert" in alert["run"]
        and "--preset secrets-reconcile" in alert["run"]
    )
    assert (
        "'27 8 * * *' && 'infra2-secrets-reconcile'" in workflow["concurrency"]["group"]
    )


def test_runner_requirements_hold_no_unhashed_sdk_wheel() -> None:
    """The runner image installs the locked SDK wheel through tools/sdk_requirement.py.

    test_sdk_requirement.py holds the Dockerfile side. Here only requirements.txt is
    checked: a wheel URL in it would install the SDK with no hash.
    """
    requirements = (ROOT / "bootstrap/06.iac_runner/requirements.txt").read_text(
        encoding="utf-8"
    )
    assert "infra2-sdk @" not in requirements, (
        "requirements.txt must not contain an unhashed wheel URL"
    )


def test_unclassified_leftovers_are_reported_but_never_page() -> None:
    report = {
        "ok": False,
        "stores": [
            {
                "service": "platform/prefect",
                "env": "staging",
                "missing": [],
                "empty": [],
                "unclassified": ["postgres_password"],
                "stale": [],
                "ok": False,
            },
            {
                "service": "truealpha/data_engine",
                "env": "staging",
                "missing": [],
                "empty": [],
                "unclassified": ["RELEASE_MANIFEST_ID"],
                "stale": ["SEC_USER_AGENT"],
                "ok": False,
            },
        ],
        "capacity": {"ok": True, "items": []},
    }
    summary = secrets_reconcile_check.page_worthy_summary(report)
    assert "platform/prefect" not in summary
    assert "truealpha/data_engine staging: stale=['SEC_USER_AGENT']" in summary
    assert "RELEASE_MANIFEST_ID" not in summary


# --- an application credential is never the object store's root credential (#677) -------


def test_over_privileged_finds_a_root_credential_in_an_application_store() -> None:
    # fixture values, built rather than written out, so no line in this file has the
    # shape of a credential assignment
    prod, stg, scoped = (f"fixture-{name}" for name in ("a", "b", "c"))
    roots = {
        "production": {"root_user": "admin", "root_password": prod},
        "staging": {"root_user": "admin", "root_password": stg},
    }
    documents = {
        # the object store's own path legitimately holds it
        "platform/minio|production": {"root_user": "admin", "root_password": prod},
        # an application holding the root credential, twice, under different names
        "finance_report/app|staging": {
            "S3_ACCESS_KEY": "admin",
            "S3_SECRET_KEY": prod,
            "S3_PUBLIC_SECRET_KEY": prod,
            "SECRET_KEY": "unrelated",
        },
        # a scoped credential is fine
        "truealpha/app|production": {
            "S3_ACCESS_KEY": "truealpha_raw",
            "S3_SECRET_KEY": scoped,
        },
    }
    findings = secrets_reconcile.over_privileged(documents, roots)
    assert findings == {
        "finance_report/app|staging": [
            "S3_ACCESS_KEY",
            "S3_PUBLIC_SECRET_KEY",
            "S3_SECRET_KEY",
        ]
    }
    # names only: no value from any store appears in the finding
    assert prod not in json.dumps(findings)


def test_over_privileged_pages_and_reads_as_its_own_finding() -> None:
    report = {
        "ok": False,
        "stores": [
            {
                "service": "finance_report/app",
                "env": "staging",
                "missing": [],
                "empty": [],
                "unclassified": [],
                "stale": [],
                "over_privileged": ["S3_SECRET_KEY"],
                "ok": False,
            }
        ],
        "capacity": {"ok": True, "items": []},
    }
    summary = secrets_reconcile_check.page_worthy_summary(report)
    assert "finance_report/app staging: over_privileged=['S3_SECRET_KEY']" in summary


def test_reconcile_stores_intersects_environments_with_service_environments(
    tmp_path, monkeypatch
) -> None:
    manifest = {"contract_version": 2, "source": "t", "fields": []}
    (tmp_path / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
    prod_only = Service(
        str(tmp_path),
        "bootstrap",
        "iac_runner",
        (str(tmp_path / "m.json"),),
        environments=("production",),
    )
    staging_only = Service(
        str(tmp_path),
        "platform",
        "alerting",
        (str(tmp_path / "m.json"),),
        environments=("staging",),
    )
    both = Service(
        str(tmp_path),
        "finance_report",
        "app",
        (str(tmp_path / "m.json"),),
        environments=("production", "staging"),
    )
    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))

    rows = secrets_reconcile.reconcile_stores(
        services=(prod_only, staging_only, both),
        environments=("staging",),
        store=MemoryBackend(),
        human=MemoryBackend(),
    )

    assert [(r["service"], r["env"]) for r in rows] == [
        ("platform/alerting", "staging"),
        ("finance_report/app", "staging"),
    ]


def test_check_runs_prod_and_staging_in_separate_runners_and_merges(
    monkeypatch,
) -> None:
    calls: list[list[str]] = []

    def fake_runner(args, **_kwargs):
        calls.append(list(args))
        cmd = args[-1]
        if "iac-runner-staging" in cmd:
            assert "--env staging --no-capacity" in cmd
            assert "svcs = tuple(s for s in SERVICES" in cmd
            payload = {
                "ok": True,
                "stores": [{"service": "todo_v4_16/app", "env": "staging", "ok": True}],
                "capacity": None,
                "rendered": "stg ok",
            }
        else:
            assert "docker exec iac-runner " in cmd
            assert "--env production" in cmd
            payload = {
                "ok": False,
                "stores": [
                    {
                        "service": "platform/redis",
                        "env": "production",
                        "missing": ["REDIS_PASSWORD"],
                        "empty": [],
                        "unclassified": [],
                        "stale": [],
                        "ok": False,
                    }
                ],
                "capacity": {"ok": True, "items": []},
                "rendered": "prod fail",
            }
        return types.SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr=""
        )

    report = secrets_reconcile_check.run({"VPS_HOST": "vps"}, runner=fake_runner)

    assert len(calls) == 2
    assert report["ok"] is False
    assert [(r["service"], r["env"]) for r in report["stores"]] == [
        ("platform/redis", "production"),
        ("todo_v4_16/app", "staging"),
    ]
    assert "- platform/redis production: missing=['REDIS_PASSWORD']" in (
        secrets_reconcile_check.page_worthy_summary(report)
    )


def test_reconcile_excludes_production_for_not_yet_in_production_services(
    tmp_path, monkeypatch
) -> None:
    """#2314/#2464: todo_v4_16/app includes production; any service with not_yet_in_production=True skips production."""
    todo_v4_16 = next(s for s in SERVICES if s.id == "todo_v4_16/app")
    assert todo_v4_16.environments == ("production", "staging")

    manifest = {"contract_version": 2, "source": "t", "fields": []}
    (tmp_path / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
    unpromoted = Service(
        str(tmp_path),
        "todo_v4_16",
        "app",
        (str(tmp_path / "m.json"),),
        environments=("production", "staging"),
    )
    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))
    monkeypatch.setattr(
        secrets_reconcile,
        "_not_yet_in_production_ids",
        lambda: frozenset({"todo_v4_16/app"}),
    )

    rows = secrets_reconcile.reconcile_stores(
        services=(unpromoted,),
        store=MemoryBackend(),
        human=MemoryBackend(),
    )
    assert [(r["service"], r["env"]) for r in rows] == [("todo_v4_16/app", "staging")]


def test_reconcile_vault_read_error_emits_structured_finding_without_retry(
    tmp_path, monkeypatch
) -> None:
    """#2437: Vault HTTP 403 on store.read() emits an error finding instead of retrying
    resolver.reconcile() as if 1Password failed and crashing uncaught."""
    service = _service(tmp_path)
    reconcile_calls = 0

    class TrackingResolver:
        def __init__(self, *args, **kwargs):
            self.human = kwargs.get("human")

        def reconcile(self):
            nonlocal reconcile_calls
            reconcile_calls += 1
            raise AssertionError(
                "resolver.reconcile() must not run after store.read fails"
            )

    monkeypatch.setattr(secrets_reconcile, "resolver_for", TrackingResolver)
    vault_403 = MemoryBackend(
        fail="Vault read of platform/staging/alerting failed with HTTP 403"
    )
    rows = secrets_reconcile.reconcile_stores(
        services=(service,), store=vault_403, human=MemoryBackend()
    )
    assert reconcile_calls == 0
    assert len(rows) == 1
    row = rows[0]
    assert row["ok"] is False
    assert "HTTP 403" in str(row["error"])
    assert row["missing"] == []

    rendered = secrets_reconcile.render(rows, None)
    assert (
        "platform/alerting staging: error=Vault read of platform/staging/alerting failed with HTTP 403"
        in rendered
    )
    report = {"ok": False, "stores": rows, "capacity": {"ok": True, "items": []}}
    assert "platform/alerting staging: error=Vault read" in (
        secrets_reconcile_check.page_worthy_summary(report)
    )
    assert "store:platform/alerting:staging:error:" in (
        secrets_reconcile_check.page_worthy_keys(report)
    )


def test_reconcile_vault_error_inside_resolver_reconcile_does_not_crash(
    tmp_path, monkeypatch
) -> None:
    """If the initial pre-read succeeds and a subsequent store.read fails inside
    resolver.reconcile(), emit a structured error finding instead of crashing uncaught."""
    service = _service(tmp_path)

    class FlakyStore(MemoryBackend):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def read(self, path):
            self.calls += 1
            if self.calls >= 2:
                raise SecretsError(f"Vault read of {path} failed with HTTP 403")
            return {}

    monkeypatch.setattr(secrets_reconcile, "resolver_for", _resolver_for_root(tmp_path))
    rows = secrets_reconcile.reconcile_stores(
        services=(service,), store=FlakyStore(), human=MemoryBackend()
    )
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert "HTTP 403" in str(rows[0]["error"])


def test_not_yet_in_production_ids_fails_closed(monkeypatch) -> None:
    """Registry lookup errors must fail closed instead of masking prod exclusions."""
    import common.core.registry as core_registry
    import pytest

    monkeypatch.setattr(
        core_registry,
        "service_attrs",
        lambda: (_ for _ in ()).throw(RuntimeError("registry broken")),
    )
    with pytest.raises(RuntimeError, match="registry broken"):
        secrets_reconcile._not_yet_in_production_ids()
