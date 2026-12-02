"""Tests for common/deploy/facet_reconcile.py (#542 task 4) — pure wiring, no live calls."""

from __future__ import annotations

import pytest

from common.deploy import facet_reconcile as fr


def _section(**kw):
    base = dict(name="x", report="r", blockers=[], confirmed=[], skipped="")
    base.update(kw)
    return fr.Section(**base)


def test_combined_report_contains_every_section_and_counts():
    sections = [
        _section(name="compose-id", report="A ok"),
        _section(name="dns", report="B drift", blockers=["b1"], confirmed=["b1"]),
    ]
    text = fr.combined_report(sections)
    assert "compose-id" in text and "dns" in text
    assert "blockers 1" in text and "confirmed 1" in text
    assert "A ok" in text and "B drift" in text


def test_confirmed_findings_are_section_tagged():
    sections = [_section(name="dns", confirmed=["rec X missing"])]
    assert fr.confirmed_findings(sections) == ["[dns] rec X missing"]


def test_transient_blocker_fails_job_but_never_pages():
    # the #524 discipline, preserved across absorption: a lookup error is a
    # blocker (job goes red, retried next schedule) but NOT a confirmed finding
    sections = [_section(name="compose-id", blockers=["error"], confirmed=[])]
    assert any(s.blockers for s in sections)
    assert fr.confirmed_findings(sections) == []


def test_dns_section_skips_cleanly_when_unconfigured(monkeypatch):
    for var in ("CF_API_TOKEN", "CF_ZONE_ID", "CF_ZONE_NAME", "INTERNAL_DOMAIN"):
        monkeypatch.delenv(var, raising=False)
    section = fr.run_dns_section()
    assert section.skipped
    assert not section.blockers  # not-yet-configured is never a red


def test_main_delivers_report_even_when_clean(monkeypatch, capsys):
    monkeypatch.setattr(fr, "run_all", lambda: [_section(name="compose-id")])
    import common.alerting as alerting

    delivered = {}
    monkeypatch.setattr(
        alerting,
        "deliver_infra2_report",
        lambda text: delivered.setdefault("t", text) or True,
    )
    assert fr.main() == 0
    assert "facet reconcile" in delivered["t"]  # self-proving delivery (#425)


def test_main_exits_nonzero_on_any_blocker(monkeypatch):
    monkeypatch.setattr(
        fr, "run_all", lambda: [_section(name="dns", blockers=["x"], confirmed=["x"])]
    )
    import common.alerting as alerting

    monkeypatch.setattr(alerting, "deliver_infra2_report", lambda text: True)
    assert fr.main() == 1


def test_section_import_failure_degrades_to_blocker(monkeypatch):
    """v1 live lesson: the first real run crashed whole-runner on a missing
    dependency inside ONE section's import chain. A section import failure must
    become that section's blocker; the other sections and the self-proving
    report delivery must still happen."""
    import builtins

    real_import = builtins.__import__

    def failing_import(name, *args, **kwargs):
        if name.startswith(("tools.dns_drift_report", "common.deploy.dns_drift")):
            raise ModuleNotFoundError("No module named 'invoke'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setenv("CF_API_TOKEN", "x")
    monkeypatch.setenv("CF_ZONE_ID", "x")
    monkeypatch.setenv("INTERNAL_DOMAIN", "example.test")
    monkeypatch.setattr(builtins, "__import__", failing_import)
    section = fr.run_dns_section()
    assert section.blockers and "invoke" in section.blockers[0]
    assert section.confirmed == []  # an import failure is transient-class, never pages


def test_section_systemexit_degrades_to_blocker(monkeypatch):
    """Second live-run lesson: dokploy_config_drift raises SystemExit('no v*
    release tag found') on a tagless checkout — SystemExit is not an Exception,
    so it escaped the section isolation and crashed the runner before the
    report went out. Sections must catch it as a blocker."""
    import common.deploy.config_drift as cd

    monkeypatch.setattr(
        cd,
        "_production_target_tag",
        lambda: (_ for _ in ()).throw(SystemExit("no v* release tag found")),
    )
    section = fr.run_config_drift_section()
    assert section.blockers and "no v* release tag" in section.blockers[0]
    assert section.confirmed == []  # environment problem, never pages


@pytest.mark.parametrize(
    "error_msg",
    [
        "Cloudflare API returned an error reading DNS records: 401 Unauthorized",
        "Cloudflare DNS record observation failed",
        "could not resolve Cloudflare zone (CF_ZONE_ID / CF_ZONE_NAME)",
        "Cloudflare DNS record observation returned a non-list result",
    ],
)
def test_dns_section_degrades_to_blocked_on_cloudflare_api_auth_error(
    monkeypatch, error_msg: str
):
    """Issue #658 recommendation 2: Cloudflare API 401/403 or observation failure
    must be reported as blocked, never as a job blocker. Real compose-id and config-hash
    drift must remain legible, and the report must be delivered cleanly."""
    monkeypatch.setenv("CF_API_TOKEN", "expired-or-revoked-token")
    monkeypatch.setenv("CF_ZONE_ID", "dummy-zone")
    monkeypatch.setenv("INTERNAL_DOMAIN", "example.test")

    import common.deploy.dns_drift as ddr

    monkeypatch.setattr(ddr, "_dns_tasks", lambda: "dummy")
    monkeypatch.setattr(ddr, "_expected_records", lambda dns: ["rec-a"])
    monkeypatch.setattr(
        ddr,
        "_actual_records",
        lambda dns: (_ for _ in ()).throw(RuntimeError(error_msg)),
    )
    section = fr.run_dns_section()
    assert not section.blockers
    assert not section.confirmed
    assert "blocked" in section.report
    assert section.skipped and "Cloudflare API observation blocked" in section.skipped


def test_dns_section_fails_job_on_confirmed_drift(monkeypatch):
    """When records are truly missing in Cloudflare, it is confirmed drift and
    blocks the job."""
    monkeypatch.setenv("CF_API_TOKEN", "valid-token")
    monkeypatch.setenv("CF_ZONE_ID", "dummy-zone")
    monkeypatch.setenv("INTERNAL_DOMAIN", "example.test")

    import common.deploy.dns_drift as ddr

    monkeypatch.setattr(ddr, "_dns_tasks", lambda: "dummy")
    monkeypatch.setattr(ddr, "_expected_records", lambda dns: ["rec-a", "rec-b"])
    monkeypatch.setattr(ddr, "_actual_records", lambda dns: ["rec-a"])

    section = fr.run_dns_section()
    assert section.blockers == ["rec-b"]
    assert section.confirmed == ["rec-b"]
    assert not section.skipped


def test_the_entry_point_keeps_every_name_a_workflow_imports() -> None:
    """#1823 Step 4.3 moved the logic to common/deploy. Inline Python in the
    workflows still imports names from `tools.facet_reconcile`; each must resolve
    there, or the alert and resolve steps fail at run time."""
    import re
    from pathlib import Path

    import tools.facet_reconcile as entry

    root = Path(__file__).resolve().parents[2]
    pattern = re.compile(
        r"from tools\.facet_reconcile import (?:\(([^)]*)\)|([^\n(]*))"
    )
    imported: set[str] = set()
    for workflow in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        for match in pattern.finditer(workflow.read_text(encoding="utf-8")):
            names = match.group(1) or match.group(2)
            imported |= {n.strip() for n in names.split(",") if n.strip()}
    assert imported >= {"run_all", "read_unevaluated"}
    assert [name for name in sorted(imported) if not hasattr(entry, name)] == []


def test_write_observation_persists_confirmed_pairs_for_alert_step(
    monkeypatch, tmp_path
) -> None:
    """#2193: main() writes confirmed_pairs so the workflow alert step does not re-run run_all()."""
    obs_path = tmp_path / "facet-observation.json"
    monkeypatch.setenv(fr.OBSERVATION_ENV, str(obs_path))
    monkeypatch.setattr(
        fr,
        "run_all",
        lambda: [
            _section(name="compose-id", skipped="Cloudflare unavailable"),
            _section(name="dns", confirmed=["drift-1"], blockers=["drift-1"]),
        ],
    )
    import common.alerting as alerting

    monkeypatch.setattr(alerting, "deliver_infra2_report", lambda _text: True)
    assert fr.main() == 1
    assert fr.read_unevaluated({fr.OBSERVATION_ENV: str(obs_path)}) == [
        "compose-id:",
        "dns:",
    ]
    assert fr.read_confirmed_pairs({fr.OBSERVATION_ENV: str(obs_path)}) == [
        ("dns:drift-1", "[dns] drift-1")
    ]
    assert fr.read_confirmed_pairs({}) is None
