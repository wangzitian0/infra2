"""Focused unit tests for common.deploy.stage_record_reader (preview.runtime provenance)."""

from __future__ import annotations

import pytest

from common.deploy import stage_record_reader as reader
from common.tests.test_stage_records import FakeGitHub, _record

APP_SHA = "a" * 40
INFRA2_HEAD_SHA = "b" * 40
DEPLOY_WORKFLOW = ".github/workflows/deploy.yml"


def _preview_record(
    sha: str = APP_SHA, *, units: list[str] | None = None, run: int = 888
) -> dict:
    rec = _record(
        env="preview.runtime",
        phase="post",
        subject=f"sha:{sha}",
        run=run,
    )
    rec["ref"] = "refs/heads/main"
    rec["event"] = "dispatch"
    rec["units"] = [f"app:truealpha@{sha}", "sdk:4.15.15"] if units is None else units
    return rec


def test_preview_runtime_is_registered_in_writers_and_verified() -> None:
    assert reader.WRITERS["preview.runtime"] == (
        DEPLOY_WORKFLOW,
        frozenset({"workflow_dispatch"}),
    )
    gh = FakeGitHub()
    gh.add(
        _preview_record(),
        run=888,
        path=DEPLOY_WORKFLOW,
        event="workflow_dispatch",
        head_branch="main",
        head_sha=INFRA2_HEAD_SHA,
    )
    reading = reader.read_record(
        "o/r",
        "tok",
        env="preview.runtime",
        subject=f"sha:{APP_SHA}",
        phase="post",
        event="workflow_dispatch",
        opener=gh,
    )
    assert reading.ok is True, reading.detail
    assert reading.record is not None
    assert reading.record["units"][0] == f"app:truealpha@{APP_SHA}"


@pytest.mark.parametrize(
    ("branch", "sha", "units"),
    [
        ("feature", APP_SHA, [f"app:truealpha@{APP_SHA}"]),
        ("main", "not-40-hex", ["app:truealpha@not-40-hex"]),
        ("main", "A" * 40, [f"app:truealpha@{'A' * 40}"]),
        ("main", APP_SHA, [f"app:truealpha@{'c' * 40}"]),
        ("main", APP_SHA, []),
    ],
    ids=[
        "non-main-branch",
        "non-hex-ident",
        "uppercase-hex",
        "mismatched-unit-sha",
        "empty-units",
    ],
)
def test_preview_runtime_rejects_invalid_branch_ident_or_units(
    branch: str, sha: str, units: list[str]
) -> None:
    gh = FakeGitHub()
    gh.add(
        _preview_record(sha=sha, units=units, run=889),
        run=889,
        path=DEPLOY_WORKFLOW,
        event="workflow_dispatch",
        head_branch=branch,
        head_sha=INFRA2_HEAD_SHA,
    )
    reading = reader.read_record(
        "o/r",
        "tok",
        env="preview.runtime",
        subject=f"sha:{sha}",
        phase="post",
        event="workflow_dispatch",
        opener=gh,
    )
    assert reading.ok is False
    assert "did not build the commit of the subject" in reading.detail


def test_non_preview_sha_subject_still_requires_matching_run_head_sha() -> None:
    assert (
        reader._run_is_the_subject(
            {"head_branch": "main", "head_sha": INFRA2_HEAD_SHA},
            f"sha:{APP_SHA}",
            "o/r",
            "tok",
            lambda *_a, **_k: None,
            env="github_ci.merge_authority",
            record={"units": [f"app:truealpha@{APP_SHA}"]},
        )
        is False
    )
    assert (
        reader._run_is_the_subject(
            {"head_branch": "main", "head_sha": APP_SHA},
            f"sha:{APP_SHA}",
            "o/r",
            "tok",
            lambda *_a, **_k: None,
            env="github_ci.merge_authority",
        )
        is True
    )
