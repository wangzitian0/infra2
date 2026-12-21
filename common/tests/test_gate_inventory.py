"""The gate inventory reads the code: an entry point that moves fails, a known gate is listed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.deploy import gate_inventory as gi

ROOT = Path(__file__).resolve().parents[2]


def test_the_train_phases_reach_sites_and_the_listing_names_each_entry_point(
    capsys,
) -> None:
    sites = gi.inventory(ROOT)
    reached = {(s.stage, s.phase) for s in sites}
    for phase in ("pre", "operation", "post"):
        assert ("staging+prod", phase) in reached
    assert ("prod", "pre") in reached and ("preview", "post") in reached
    out = gi.render(sites)
    for stage, phase, *_ in gi.ENTRY_POINTS:
        assert f"== {stage} {phase}:" in out


@pytest.mark.parametrize(
    ("stage", "phase", "kind", "name"),
    [
        ("staging+prod", "operation", "check", "'hook_env'"),
        ("staging+prod", "operation", "check", "'canary_lines'"),
        ("staging+prod", "post", "check", "'operation:post'"),
        ("preview", "post", "check", "'preview_gate'"),
        ("prod", "pre", "refusal", "f'staging_gate: {gates}'"),
    ],
)
def test_a_known_gate_is_listed_with_its_line(stage, phase, kind, name) -> None:
    hits = [
        s
        for s in gi.inventory(ROOT)
        if (s.stage, s.phase, s.kind, s.name) == (stage, phase, kind, name)
    ]
    assert hits, f"{kind} {name} of {stage} {phase} is not listed"
    line = (ROOT / hits[0].file).read_text().splitlines()[hits[0].line - 1]
    window = "\n".join(
        (ROOT / hits[0].file)
        .read_text()
        .splitlines()[hits[0].line - 1 : hits[0].line + 3]
    )
    assert any(
        call in line or call in window
        for call in ("CheckVerdict", "timed_check", "refusals.append", "SystemExit")
    )


def test_a_moved_entry_point_fails_the_command(monkeypatch) -> None:
    monkeypatch.setattr(
        gi,
        "ENTRY_POINTS",
        (("staging+prod", "pre", "common/deploy/reconcile_iac_inputs.py", "run_nope"),),
    )
    with pytest.raises(SystemExit, match="entry point run_nope"):
        gi.inventory(ROOT)


def test_the_command_prints_a_count_and_json(capsys) -> None:
    assert gi.main([], root=ROOT) == 0
    assert "distinct sites" in capsys.readouterr().out
    assert gi.main(["--json"], root=ROOT) == 0
    assert json.loads(capsys.readouterr().out)[0]["file"].endswith(".py")
