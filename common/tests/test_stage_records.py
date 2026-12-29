"""Stage records: the writer, the CI post record, the reader and the reminder (#1645)."""

from __future__ import annotations

import io
import dataclasses
import json
import subprocess
import urllib.error
import urllib.parse
import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest
import yaml
from common.deploy.canary_lines import canary_lines
from common.deploy.stage_record import StageRecord

import common.deploy.reconcile_iac_inputs as reconcile
from common.deploy import stage_record as writer
from common.deploy import stage_record_reader as stage_records

ROOT = Path(__file__).resolve().parents[2]
RUN_URL = "https://github.com/o/r/actions/runs/777"
RECONCILE = ".github/workflows/reconcile-iac-inputs.yml"
TAG_COMMIT = "c" * 40
#: The App pins of `harness/repos.yaml` at the tags that the soak tests name. A CI checkout
#: (fetch-depth 1) has no such tag, and `load_app_release_tags` then reads the working tree,
#: whose pins change at each App release (#2323 pinned the Canary there).
TAGGED_APP_PINS = {
    "v3.1.22": {"finance_report/app": "v0.2.47", "truealpha/app": "v0.2.80"},
    "v3.1.23": {"finance_report/app": "v0.2.47", "truealpha/app": "v0.2.81"},
    "v3.1.24": {"finance_report/app": "v0.2.48", "truealpha/app": "v0.2.82"},
}


# -- the writer ---------------------------------------------------------------------------


def _drive_staging_reconcile(
    monkeypatch,
    tmp_path,
    *,
    returncode=0,
    expect_rc=None,
    changed_file="platform/12.alerting/compose.yaml",
    deployed: list[str] | None = None,
) -> Path:
    """Run `main` for a staging soak of v3.1.23 with fake deploys and one fake hook.

    ``deployed`` gets the service of each deploy command that ran.
    """
    records = tmp_path / "records"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v3.1.23")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "777")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    read_pins = reconcile.load_app_release_tags
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda root=reconcile.REPO_ROOT, *, rev=None, **kw: (
            dict(TAGGED_APP_PINS[rev])
            if rev in TAGGED_APP_PINS
            else read_pins(root, rev=rev, **kw)
        ),
    )

    def _deploy(cmds, **_k):
        if deployed is not None:
            deployed.extend(c.service for c in cmds)
        return [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": returncode,
                "stdout": "{}",
                "stderr": "boom" if returncode else "",
                "attempts": [{"n": 1, "cause": None, "at": "t"}],
                "seconds": 12.5,
            }
            for c in cmds
        ]

    monkeypatch.setattr(reconcile, "run_deploy_commands", _deploy)
    monkeypatch.setattr(
        reconcile,
        "run_post_deploy_app_hooks",
        lambda *_a, services=None, slot, **_k: [
            {
                "service": svc,
                "slot": slot,
                "status": "pass",
                "summary": "ok",
                "version_ref": "v3.1.23",
                "duration_seconds": 3.0,
            }
            for svc in (
                sorted(services)
                if services is not None
                else ("platform/alerting", "todo_v4_16/app")
            )
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda **_k: (True, "canary_verify passed (staging, sdk=4.9.1)"),
    )
    rc = reconcile.main(
        [
            "--before",
            "v3.1.22",
            "--after",
            "v3.1.23",
            "--env",
            "staging",
            "--changed-file",
            changed_file,
        ]
    )
    assert rc == (expect_rc if expect_rc is not None else (1 if returncode else 0))
    return records


def test_writer_emits_three_valid_records(monkeypatch, tmp_path) -> None:
    records = _drive_staging_reconcile(monkeypatch, tmp_path)
    files = sorted(p.name for p in records.iterdir())
    assert files == [
        "stage-staging.release_validation-operation-tag-v3.1.23.json",
        "stage-staging.release_validation-post-tag-v3.1.23.json",
        "stage-staging.release_validation-pre-tag-v3.1.23.json",
    ]
    loaded = {
        p.name.split("-")[2]: StageRecord.from_dict(json.loads(p.read_text()))
        for p in records.iterdir()
    }
    assert set(loaded) == {"pre", "operation", "post"}
    assert {r.subject for r in loaded.values()} == {"tag:v3.1.23"}
    assert {r.event for r in loaded.values()} == {"tag"}
    assert {r.run_url for r in loaded.values()} == {RUN_URL}
    assert [c.name for c in loaded["pre"].checks] == [
        "contract",
        "provenance",
        "public_edge",
        "origin_reachable",
        "app_pins",
        "observability_dry_run",
    ]
    # `hook_env` needs the secret values, which only the `operation` job holds (#1646)
    lines = canary_lines()
    tail = len(lines) + 1
    assert [(c.name, c.seconds) for c in loaded["operation"].checks][4:-tail] == [
        ("staging:platform/alerting", 12.5),
        # The fake deploy result names no digest for the image of platform/alerting:
        # its digest check is not evaluated, never absent (#2518).
        ("digest:platform/alerting:ghcr.io/wangzitian0/infra2-alerting", 0.0),
        ("platform/alerting:smoke", 3.0),
        ("todo_v4_16/app:smoke", 3.0),
    ]
    digest = loaded["operation"].checks[5]
    assert (digest.ok, digest.skipped) == (False, True)
    # Each Canary line gets its own canary_verify check (#2239).
    verify = loaded["operation"].checks[-tail:-1]
    assert [c.name for c in verify] == [line.check("canary_verify") for line in lines]
    assert all(c.ok for c in verify)
    # the result of the deploy on the public path comes last (#2194)
    assert loaded["operation"].checks[-1].name == f"{lines[0].service}:public_ingress"
    assert loaded["operation"].checks[-1].ok is True
    assert loaded["operation"].checks[0].name == "hook_env"
    # the runner SDK check runs before the first deploy unit (#1822)
    assert loaded["operation"].checks[1].name == "runner_sdk"
    # the Canary lines of the release are read before the first deploy unit (#2239)
    assert loaded["operation"].checks[2].name == "canary_lines"
    # each App of the deploy has its compose and AppRole credentials before the first unit (#2517)
    assert loaded["operation"].checks[3].name == "app_provisioned"
    # the changed service and each Canary line run the gate (#2239)
    canaries = sorted(line.service for line in lines)
    assert "todo_v4_16/app" in canaries
    assert [(c.name, c.seconds) for c in loaded["post"].checks] == [
        ("platform/alerting:staging_gate", 3.0),
        *((f"{service}:staging_gate", 3.0) for service in canaries),
    ]
    # the gate hook records the version it checked: the production guard reads it back (#1563)
    assert loaded["post"].checks[0].detail == "[v3.1.23] ok"
    assert "infra:platform/alerting" in loaded["post"].units
    assert loaded["post"].uncovered == ()
    # The line version lives in each Canary check name, not in an sdk unit (#2239).
    assert not [u for u in loaded["post"].units if u.startswith("sdk:")]
    assert {r.verdict for r in loaded.values()} == {"pass"}


def test_failed_operation_writes_a_red_operation_record_and_a_post_record_by_unit(
    monkeypatch, tmp_path
) -> None:
    """A red Staging operation still writes its post record (#2520): the unit whose deploy
    failed is not evaluated there, and the live Canary lines keep their own gate."""
    records = _drive_staging_reconcile(monkeypatch, tmp_path, returncode=1)
    names = sorted(p.name.split("-")[2] for p in records.iterdir())
    assert names == ["operation", "post", "pre"]
    operation = StageRecord.from_dict(
        json.loads(next(p for p in records.glob("*-operation-*")).read_text())
    )
    assert operation.verdict == "fail"
    deploy = next(c for c in operation.checks if c.name.startswith("staging:"))
    assert deploy.detail == "boom"
    post = StageRecord.from_dict(
        json.loads(next(p for p in records.glob("*-post-*")).read_text())
    )
    red = next(c for c in post.checks if c.name == "platform/alerting:post")
    assert red.skipped and not red.ok and "its deploy failed" in red.detail
    assert "infra:platform/alerting" in post.uncovered
    # The reader of a post record (``read_record``) passes it only when every check is ok.
    assert not all(c.ok for c in post.checks)
    assert {c.name for c in post.checks if c.ok} == {
        f"{line.service}:staging_gate" for line in canary_lines()
    }


def test_a_failed_guard_writes_a_red_pre_record_and_reraises(
    monkeypatch, tmp_path
) -> None:
    def refuse(*_a, **_k):
        raise SystemExit("::error::tag is not on main")

    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "r"))
    monkeypatch.setattr(reconcile, "assert_after_on_main", refuse)
    with pytest.raises(SystemExit):
        reconcile.main(
            ["--after", "v3.1.23", "--env", "staging", "--changed-file", "x.md"]
        )
    (path,) = (tmp_path / "r").iterdir()
    record = StageRecord.from_dict(json.loads(path.read_text()))
    assert record.phase == "pre" and record.verdict == "fail"
    assert [(c.name, c.ok) for c in record.checks] == [
        ("contract", True),
        ("provenance", False),
    ]
    assert "not on main" in record.checks[1].detail


def test_a_dry_run_writes_no_record(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("STAGE_RECORD_DIR", str(tmp_path / "r"))
    reconcile.main(
        [
            "--after",
            "v3.1.23",
            "--dry-run",
            "--changed-file",
            "platform/12.alerting/compose.yaml",
        ]
    )
    assert not (tmp_path / "r").exists()


def test_the_writer_names_each_upload_step_variable(monkeypatch, tmp_path) -> None:
    env_file = tmp_path / "github_env"
    monkeypatch.setenv("GITHUB_ENV", str(env_file))
    writer.write_stage_record(
        env="prod.release_integrity",
        phase="pre",
        subject="tag:v1.0.0",
        ref="refs/tags/v1.0.0",
        event="dispatch",
        run_url=RUN_URL,
        started_at="2026-11-01T00:00:00Z",
        checks=[writer.CheckVerdict("contract", True)],
        directory=tmp_path,
    )
    assert env_file.read_text() == (
        "STAGE_RECORD_PRE=stage-prod.release_integrity-pre-tag-v1.0.0\n"
    )
    assert (tmp_path / "stage-prod.release_integrity-pre-tag-v1.0.0.json").is_file()


def test_each_reconcile_upload_step_reads_the_variable_the_writer_sets() -> None:
    """Each train job uploads the record of its own phase (#1646), and operation uploads prod post too."""
    jobs = yaml.safe_load((ROOT / RECONCILE).read_text())["jobs"]
    expected_steps = {
        "pre": {"Upload stage record pre": "STAGE_RECORD_PRE"},
        "operation": {
            "Upload stage record operation": "STAGE_RECORD_OPERATION",
            "Upload stage record post (prod)": "STAGE_RECORD_POST",
        },
        "post": {"Upload stage record post": "STAGE_RECORD_POST"},
    }
    for phase, expected in expected_steps.items():
        uploads = {
            s["name"]: s
            for s in jobs[phase]["steps"]
            if s.get("name", "").startswith("Upload stage record")
        }
        assert set(uploads) == set(expected)
        for step_name, var in expected.items():
            step = uploads[step_name]
            assert step["if"] == f"always() && env.{var} != ''"
            assert step.get("continue-on-error") is not True
            assert step["with"]["name"] == f"${{{{ env.{var} }}}}"
            assert step["with"]["path"] == f"stage-records/${{{{ env.{var} }}}}.json"


# -- the CI post record of main -----------------------------------------------------------


def _blocking_infra_ci_jobs() -> set[str]:
    inventory = yaml.safe_load((ROOT / "docs/ssot/ci-gate-inventory.yaml").read_text())
    return {
        g["job"]
        for g in inventory["gates"]
        if g["workflow"] == ".github/workflows/infra-ci.yml" and g["blocks_merge"]
    }


def _ci_env(needs: dict) -> dict:
    return {
        "NEEDS_JSON": json.dumps({k: {"result": v} for k, v in needs.items()}),
        "GITHUB_SHA": "a" * 40,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "777",
    }


def test_infra_ci_main_push_writes_one_ci_post_record(tmp_path) -> None:
    needs = {job: "success" for job in sorted(_blocking_infra_ci_jobs())}
    needs["lint-python"] = "failure"
    needs["validate-compose"] = "skipped"
    record = writer.ci_post_record(_ci_env(needs), tmp_path)
    (path,) = tmp_path.iterdir()
    assert path.name == f"stage-github_ci.merge_authority-post-sha-{'a' * 40}.json"
    loaded = StageRecord.from_dict(json.loads(path.read_text()))
    assert loaded == record
    assert (loaded.env, loaded.phase, loaded.event) == (
        "github_ci.merge_authority",
        "post",
        "push",
    )
    assert loaded.verdict == "fail"
    assert {c.name: c.status for c in loaded.checks} == {
        **{job: "pass" for job in needs},
        "lint-python": "fail",
        "validate-compose": "skipped",
    }


def test_a_skipped_ci_job_is_not_evaluated_never_a_pass(tmp_path) -> None:
    """#2519 (R2): a job that GitHub skipped is a check that is not evaluated, not a green one.

    It is never red by itself, so the other green jobs still pass; a record in which no job
    ran has no evaluated check and does not pass (``detect-changes`` failed or a docs-only push).
    """
    needs = {job: "success" for job in sorted(_blocking_infra_ci_jobs())}
    needs["validate-compose"] = "skipped"
    record = writer.ci_post_record(_ci_env(needs), tmp_path / "one")
    by_name = {c.name: c for c in record.checks}
    skipped = by_name["validate-compose"]
    assert (skipped.ok, skipped.skipped, skipped.detail, skipped.seconds) == (
        False,
        True,
        "skipped: not evaluated",
        0.0,
    )
    assert all(c.ok and not c.skipped for n, c in by_name.items() if n != skipped.name)
    assert record.verdict == "pass"

    none_ran = writer.ci_post_record(
        _ci_env({job: "skipped" for job in needs}), tmp_path / "none"
    )
    assert all(c.skipped and not c.ok for c in none_ran.checks)
    assert none_ran.verdict == "fail"


def test_a_cancelled_ci_run_writes_no_record(tmp_path) -> None:
    needs = {job: "success" for job in _blocking_infra_ci_jobs()}
    needs["lint-python"] = "cancelled"
    assert writer.ci_post_record(_ci_env(needs), tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_stage_record_imports_ci_env_without_cell_policies_ci_post(monkeypatch) -> None:
    """Import-time CI_ENV stays decoupled from CELL_POLICIES['ci.post']."""
    import importlib
    import infra2_sdk.delivery as sdk_delivery

    reduced = {k: v for k, v in sdk_delivery.CELL_POLICIES.items() if k != "ci.post"}
    monkeypatch.setattr(sdk_delivery, "CELL_POLICIES", reduced)
    reloaded = importlib.reload(writer)
    try:
        assert reloaded.CI_ENV == "github_ci.merge_authority"
    finally:
        monkeypatch.undo()
        importlib.reload(writer)


def test_the_record_job_needs_every_blocking_job_and_runs_on_a_push_to_main_only() -> (
    None
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra-ci.yml").read_text())
    job = workflow["jobs"]["record"]
    assert set(job["needs"]) == _blocking_infra_ci_jobs()
    assert job["if"] == (
        "always() && github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )
    assert workflow[True]["push"]["branches"] == ["main"]
    upload = job["steps"][-1]
    assert upload["if"] == "always() && env.STAGE_RECORD_POST != ''"
    assert upload["with"]["name"] == "${{ env.STAGE_RECORD_POST }}"


# -- the reader ---------------------------------------------------------------------------


def _record(
    env="staging.release_validation", phase="post", subject="tag:v1.0.0", run=777
):
    return {
        "schema": 1,
        "env": env,
        "phase": phase,
        "subject": subject,
        "ref": "refs/tags/v1.0.0",
        "event": "tag",
        "run_url": f"https://github.com/o/r/actions/runs/{run}",
        "started_at": "2026-11-01T00:00:00Z",
        "finished_at": "2026-11-01T00:01:00Z",
        "checks": [{"name": "c", "ok": True, "detail": "", "seconds": 1.0}],
        "units": ["app:x"],
        "uncovered": [],
        "verdict": "pass",
    }


class FakeGitHub:
    """Serves artifacts, runs and zips. `add` takes the knobs that each provenance check reads."""

    def __init__(self) -> None:
        self.artifacts: list[dict] = []
        self.runs: dict[int, dict] = {}
        self.zips: dict[str, bytes] = {}
        self.auth_to_signed_host: list[str | None] = []
        #: the commit of every tag and the answer of ``compare/main...<sha>``
        self.commit = TAG_COMMIT
        self.compare_status = "behind"
        self.compare_urls: list[str] = []
        self.fail_on: str | None = None

    def add(
        self,
        record,
        *,
        run=777,
        path=RECONCILE,
        event="push",
        expired=False,
        repository_id=1,
        head_repository_id=1,
        name=None,
        created="2026-11-02T00:00:00Z",
        head_branch=None,
        head_sha=None,
    ):
        kind, _, ident = record["subject"].partition(":")
        # What a run of the right commit looks like: main for a commit, the tag for a tag push.
        branch = head_branch or (ident if kind == "tag" and event == "push" else "main")
        sha = head_sha or (self.commit if kind == "tag" else ident)
        name = name or stage_records.PREFIX + (
            f"{record['env']}-{record['phase']}-{record['subject'].replace(':', '-')}"
        )
        url = f"https://api.github.com/artifacts/{len(self.artifacts)}/zip"
        self.artifacts.append(
            {
                "name": name,
                "expired": expired,
                "created_at": created,
                "archive_download_url": url,
                "workflow_run": {
                    "id": run,
                    "repository_id": repository_id,
                    "head_repository_id": head_repository_id,
                },
            }
        )
        self.runs[run] = {
            "path": path,
            "event": event,
            "head_branch": branch,
            "head_sha": sha,
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(f"{name}.json", json.dumps(record))
        self.zips[url] = buffer.getvalue()

    def __call__(self, request, timeout=0):
        url = request.full_url
        if self.fail_on and self.fail_on in url:
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)
        if "/compare/" in url:
            assert "/compare/main..." in url, (
                f"expected base=main in compare url, got {url}"
            )
            self.compare_urls.append(url)
            body = {"status": self.compare_status}
        elif url.startswith("https://api.github.com/repos/o/r/actions/artifacts"):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            wanted = query.get("name", [""])[0]
            body = {
                "artifacts": sorted(
                    (a for a in self.artifacts if not wanted or a["name"] == wanted),
                    key=lambda a: a["created_at"],
                    reverse=True,
                )
            }
        elif "/repos/o/r/commits/" in url:
            body = {"sha": self.commit}
        elif "/actions/runs/" in url:
            body = self.runs[int(url.rsplit("/", 1)[1])]
        elif url in self.zips:  # the API answers 302 to the signed host
            headers = {"Location": "https://signed.example/" + url.rsplit("/", 2)[1]}
            raise urllib.error.HTTPError(url, 302, "Found", headers, None)
        elif url.startswith("https://signed.example/"):
            self.auth_to_signed_host.append(request.get_header("Authorization"))
            index = url.rsplit("/", 1)[1]
            body = self.zips[f"https://api.github.com/artifacts/{index}/zip"]
            return _Raw(body)
        else:
            raise AssertionError(url)
        return _Raw(json.dumps(body).encode())


class _Raw:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self) -> bytes:
        return self.data


def _list(gh, **kw):
    return stage_records.list_records("o/r", "tok", opener=gh, **kw)


def test_list_returns_a_record_that_passes_every_provenance_check() -> None:
    gh = FakeGitHub()
    gh.add(_record())
    (found,) = _list(gh, env="staging")
    assert found["subject"] == "tag:v1.0.0"
    assert gh.auth_to_signed_host == [None]  # the signed host gets no token


@pytest.mark.parametrize(
    "knob",
    [
        {"expired": True},
        {"head_repository_id": 2},
        {"path": "not-the-writer"},
        {"event": "pull_request"},
        {"name": "stage-staging.release_validation-post-tag-v9.9.9"},
    ],
    ids=["expired", "fork", "workflow", "event", "name"],
)
def test_list_skips_an_artifact_that_fails_a_provenance_check(knob) -> None:
    gh = FakeGitHub()
    gh.add(_record(subject="tag:v1.0.0", run=1), run=1)  # the control: it must stay
    gh.add(_record(subject="tag:v2.0.0", run=2), run=2, **knob)
    assert [r["subject"] for r in _list(gh)] == ["tag:v1.0.0"]


@pytest.mark.parametrize(
    ("subject", "knob"),
    [
        # a branch push that uploads a green record for another SHA
        ("sha:" + "d" * 40, {"head_branch": "feature", "head_sha": "e" * 40}),
        # the right SHA on a branch that is not main
        ("sha:" + "d" * 40, {"head_branch": "feature"}),
        # main, but the run built another commit
        ("sha:" + "d" * 40, {"head_sha": "e" * 40}),
        # a tag push whose run built another commit than the tag
        ("tag:v2.0.0", {"head_sha": "e" * 40}),
        # a tag record from a branch push
        ("tag:v2.0.0", {"head_branch": "feature"}),
        # a dispatch from a branch other than main
        ("tag:v2.0.0", {"event": "workflow_dispatch", "head_branch": "feature"}),
    ],
    ids=[
        "branch-other-sha",
        "branch-right-sha",
        "main-other-sha",
        "tag-other-commit",
        "tag-branch",
        "dispatch-branch",
    ],
)
def test_list_refuses_a_record_that_its_run_did_not_build(subject, knob) -> None:
    gh = FakeGitHub()
    env = (
        "github_ci.merge_authority"
        if subject.startswith("sha")
        else "staging.release_validation"
    )
    path = ".github/workflows/infra-ci.yml" if subject.startswith("sha") else RECONCILE
    gh.add(
        _record(
            env=env,
            subject="sha:" + "a" * 40 if subject.startswith("sha") else "tag:v1.0.0",
            run=1,
        ),
        run=1,
        path=path,
    )
    gh.add(_record(env=env, subject=subject, run=2), run=2, path=path, **knob)
    kept = {r["subject"] for r in _list(gh)}
    assert subject not in kept and kept  # the control stays


def test_list_accepts_a_dispatched_tag_record_from_main() -> None:
    gh = FakeGitHub()
    gh.add(_record(subject="tag:v2.0.0"), event="workflow_dispatch")
    assert [r["subject"] for r in _list(gh)] == ["tag:v2.0.0"]


def test_list_skips_a_record_whose_run_url_names_another_run() -> None:
    gh = FakeGitHub()
    gh.add(_record(run=555), run=777)
    assert _list(gh) == []


def test_list_filters_by_stage_phase_subject_and_keeps_the_last_subjects() -> None:
    gh = FakeGitHub()
    for i, day in enumerate(("01", "02", "03")):
        for phase in ("pre", "operation", "post"):
            gh.add(
                _record(phase=phase, subject=f"tag:v1.0.{i}", run=10 + i),
                run=10 + i,
                created=f"2026-11-{day}T00:00:00Z",
            )
    gh.add(
        _record(env="prod.release_integrity", subject="tag:v0.9.0", run=99),
        run=99,
        created="2026-11-04T00:00:00Z",
    )
    assert {r["subject"] for r in _list(gh, env="staging", last=1)} == {"tag:v1.0.2"}
    assert len(_list(gh, env="staging", last=1)) == 3
    assert {r["env"] for r in _list(gh, env="prod")} == {"prod.release_integrity"}
    assert [
        r["phase"] for r in _list(gh, env="staging.release_validation", phase="post")
    ] == ["post"] * 3
    assert len(_list(gh, subject="tag:v1.0.0")) == 3


def _read(gh, **kw):
    kw = {
        "env": "staging.release_validation",
        "subject": "tag:v1.0.0",
        "event": "push",
    } | kw
    return stage_records.read_record("o/r", "tok", opener=gh, **kw)


def test_read_passes_a_green_record_of_a_tag_push_run_on_main() -> None:
    gh = FakeGitHub()
    gh.add(_record())
    reading = _read(gh)
    assert (reading.exit_code, reading.ok) == (0, True)
    assert "pass" in reading.detail and reading.record["subject"] == "tag:v1.0.0"


@pytest.mark.parametrize(
    ("knob", "reason"),
    [
        ({"expired": True}, "expired"),
        ({"head_repository_id": 2}, "fork"),
        ({"path": "not-the-writer"}, "workflow that owns the env"),
        ({"event": "pull_request"}, "event 'pull_request' is not allowed"),
        ({"event": "workflow_dispatch", "head_branch": "main"}, "not 'push'"),
        ({"head_sha": "e" * 40}, "did not build the commit"),
        ({"name": "stage-staging.release_validation-post-tag-v9.9.9"}, "no artifact"),
    ],
    ids=["expired", "fork", "workflow", "pull-request", "dispatch", "head-sha", "name"],
)
def test_reader_refuses_forged_or_stale(knob, reason) -> None:
    """AC11 (#1645, #1646): each of these records makes `read` exit 1, with the reason."""
    gh = FakeGitHub()
    gh.add(_record(), **knob)
    reading = _read(gh)
    assert reading.exit_code == 1, reading.detail
    assert reason in reading.detail


def test_reader_refuses_forged_or_stale_other_tag_and_forged_verdict() -> None:
    # a record for another tag
    gh = FakeGitHub()
    gh.add(_record(subject="tag:v2.0.0"))
    assert _read(gh).exit_code == 1
    # a verdict that says pass over a failed check: `read` judges the checks
    gh = FakeGitHub()
    forged = _record()
    forged["checks"] = [{"name": "truealpha/app:staging_gate", "ok": False}]
    assert forged["verdict"] == "pass"
    gh.add(forged)
    reading = _read(gh)
    assert reading.exit_code == 1 and "truealpha/app:staging_gate" in reading.detail
    # a record with no check at all
    gh = FakeGitHub()
    empty = _record()
    empty["checks"] = []
    gh.add(empty)
    assert _read(gh).exit_code == 1
    # a tag commit that is not on main
    gh = FakeGitHub()
    gh.compare_status = "diverged"
    gh.add(_record())
    reading = _read(gh)
    assert reading.exit_code == 1 and "not on main" in reading.detail


def test_reader_compares_against_main_base_so_older_main_commits_pass() -> None:
    """``compare/main...<sha>`` returns ``behind`` for older main commits (#1811)."""
    for status, expected_exit in (
        ("behind", 0),
        ("identical", 0),
        ("ahead", 1),
        ("diverged", 1),
    ):
        gh = FakeGitHub()
        gh.compare_status = status
        gh.add(_record())
        reading = _read(gh)
        assert reading.exit_code == expected_exit, status
        assert gh.compare_urls == [
            f"https://api.github.com/repos/o/r/compare/main...{TAG_COMMIT}"
        ]
        if expected_exit == 1:
            assert "not on main" in reading.detail


def test_reader_refuses_forged_or_stale_api_failure_is_exit_four() -> None:
    for broken in ("/actions/artifacts", "/actions/runs/", "/compare/"):
        gh = FakeGitHub()
        gh.add(_record())
        gh.fail_on = broken
        reading = _read(gh)
        assert reading.exit_code == 4, broken
        assert "cannot read" in reading.detail


def test_read_skips_a_newer_dispatch_run_and_judges_the_push_run_below_it() -> None:
    gh = FakeGitHub()
    gh.add(_record(run=1), run=1, created="2026-11-01T00:00:00Z")
    gh.add(
        _record(run=2),
        run=2,
        event="workflow_dispatch",
        head_branch="main",
        created="2026-11-02T00:00:00Z",
    )
    reading = _read(gh)
    assert reading.exit_code == 0 and reading.record["run_url"].endswith("/runs/1")


def test_read_judges_the_newest_record_of_a_rerun() -> None:
    red = _record(run=1)
    red["checks"] = [{"name": "c", "ok": False, "detail": "", "seconds": 1.0}]
    gh = FakeGitHub()
    gh.add(red, run=1, created="2026-11-01T00:00:00Z")
    gh.add(_record(run=2), run=2, created="2026-11-02T00:00:00Z")
    assert _read(gh).exit_code == 0


def test_the_read_command_maps_the_verdict_to_the_exit_code(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    argv = ["read", "--repo", "o/r", "--env", "staging.release_validation",
            "--subject", "tag:v1.0.0", "--event", "push"]  # fmt: skip
    for code in (0, 1, 4):
        monkeypatch.setattr(
            stage_records,
            "read_record",
            lambda *_a, _code=code, **_k: stage_records.Reading(
                _code, f"detail {_code}"
            ),
        )
        assert stage_records.main(argv) == code
        assert f"detail {code}" in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_TOKEN")
    assert stage_records.main(argv) == 2


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        ([], "missing staging_gate for finance_report@v1.2.9"),
        (
            [("finance_report:smoke", "[v1.2.9] ok", True)],
            "missing staging_gate for finance_report@v1.2.9",
        ),
        (
            [("finance_report:staging_gate", "[v1.2.8] ok", True)],
            "missing staging_gate for finance_report@v1.2.9",
        ),
        (
            [("finance_report:staging_gate", "[v1.2.9] boom", False)],
            "failed staging_gate for finance_report@v1.2.9",
        ),
        (
            [
                ("finance_report:staging_gate", "[v1.2.9] ok", True),
                ("finance_report:staging_gate", "[v1.2.9] boom", False),
            ],
            "failed staging_gate for finance_report@v1.2.9",
        ),
    ],
    ids=["empty", "only-smoke", "wrong-version", "failed", "mixed"],
)
def test_the_staging_gate_verdict_refuses_a_missing_or_failed_release(
    checks, expected
) -> None:
    """The cases of the old `judge_staging_gate` (#1493, #1563), on post records."""
    record = {"checks": [{"name": n, "detail": d, "ok": ok} for n, d, ok in checks]}
    ok, detail = stage_records.staging_gates_verdict(
        [record], {"finance_report": "v1.2.9"}
    )
    assert ok is False and expected in detail


def test_a_record_written_before_the_line_checks_passes_each_line_as_the_old_rule_did() -> (
    None
):
    """A tag staged before #2239 slice 4 has only `platform/todo:staging_gate` (the primary
    slot). Its promotion needs that one check, as the old rule did. A record that names a
    line check never takes this path.

    ### Mutation evidence
    - A verdict that ignores the unlined check refuses the first promotion after the merge.
    - A verdict that reads the unlined check of a record with line checks passes a missing line.
    """
    required = {
        "platform/todo:staging_gate#4.17.6": "v3.2.116",
        "platform/todo:staging_gate#4.16.4": "v3.2.116",
    }

    def legacy(ok: bool, ref: str = "v3.2.116") -> dict:
        return {
            "subject": f"tag:{ref}",
            "checks": [
                {
                    "name": "platform/todo:staging_gate",
                    "detail": f"[{ref}] ok",
                    "ok": ok,
                }
            ],
        }

    ok, detail = stage_records.staging_gates_verdict([legacy(True)], required)
    assert ok is True, detail
    ok, detail = stage_records.staging_gates_verdict([legacy(False)], required)
    assert (
        ok is False
        and "failed staging_gate for platform/todo#4.16.4@v3.2.116" in detail
    )
    ok, detail = stage_records.staging_gates_verdict(
        [legacy(True, "v3.2.115")], required
    )
    assert ok is False and "missing staging_gate" in detail
    # A new record has line checks: a missing line stays missing.
    new = {
        "subject": "tag:v3.2.116",
        "checks": [
            {
                "name": "platform/todo:staging_gate",
                "detail": "[v3.2.116] ok",
                "ok": True,
            },
            {
                "name": "platform/todo:staging_gate#4.17.6",
                "detail": "[v3.2.116] ok",
                "ok": True,
            },
        ],
    }
    ok, detail = stage_records.staging_gates_verdict([new], required)
    assert ok is False and detail == (
        "missing staging_gate for platform/todo#4.16.4@v3.2.116"
    )


def test_the_staging_gate_verdict_passes_a_green_release_and_an_empty_requirement() -> (
    None
):
    record = {
        "checks": [
            {"name": "finance_report:smoke", "detail": "[v1.2.9] ok", "ok": True},
            {
                "name": "finance_report:staging_gate",
                "detail": "[v1.2.9] ok",
                "ok": True,
            },
        ]
    }
    ok, detail = stage_records.staging_gates_verdict(
        [record], {"finance_report": "v1.2.9"}
    )
    assert ok is True and "staging_gate passed for finance_report@v1.2.9" in detail
    assert stage_records.staging_gates_verdict([], {})[0] is True


def test_stage_records_reader_has_no_third_party_import() -> None:
    """Only the standard library and the one GET helper of ``common.deploy``."""
    source = (ROOT / "common/deploy/stage_record_reader.py").read_text()
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
    }
    stdlib = set(__import__("sys").stdlib_module_names)
    assert imports <= stdlib | {"common"}
    with pytest.raises(SystemExit):  # `read` needs an env and a subject
        stage_records.main(["read"])
    assert "\t" not in source.split("def main")[1]


def test_the_reminder_job_runs_at_2100_utc_plus_8_and_reads_only() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/watchdog.yml").read_text())
    assert {"cron": "0 13 * * *"} in workflow["on"]["schedule"]
    digest = workflow["jobs"]["digest"]
    board_step = next(
        s for s in digest["steps"] if s["name"] == "Send the delivery board"
    )
    assert "0 13 * * *" in board_step["if"]
    assert (
        digest["permissions"]["contents"] == digest["permissions"]["actions"] == "read"
    )


@pytest.fixture(autouse=True)
def _lines_of_the_checkout(monkeypatch) -> None:
    """The release tags of these tests hold no slot manifest: read the Canary lines of the
    checkout. test_reconcile_iac_inputs.py tests the reader of the deployed release."""
    monkeypatch.setattr(
        reconcile, "deployed_canary_lines", lambda _after, root: canary_lines(root)
    )


@pytest.fixture(autouse=True)
def _no_github_compare_call(monkeypatch) -> None:
    """The App ref check calls the GitHub compare API. These tests run offline: an
    anonymous call from CI meets the 60/hour budget of the runner IP and fails at random.
    test_deploy_v2.py tests the check itself."""
    monkeypatch.setattr(
        reconcile, "assert_app_version_ref_on_main", lambda *_a, **_k: None
    )


def test_the_train_reads_the_canary_lines_of_the_release_that_it_deploys(
    monkeypatch, tmp_path
) -> None:
    """`pre`, the `canary_verify` checks and `public_ingress` ask for the lines of `--after`.

    A production run checks out `main` and deploys an older tag (#2239).

    ### Mutation evidence
    - `check_public_edge` or `check_origin_reachable` of `pre` with no `after=` fails this test.
    - A `canary_verify` loop that reads the lines of the checkout fails this test.
    """
    lines = _lines()
    asked: list[str] = []
    edge: list[str] = []
    origin: list[str] = []
    ingress: list[str] = []

    def _release_lines(after: str, _root: Path):
        asked.append(after)
        return lines[:1]  # the release holds one line; the checkout holds more

    monkeypatch.setattr(reconcile, "canary_lines", lambda *_a, **_k: lines)
    monkeypatch.setattr(reconcile, "deployed_canary_lines", _release_lines)
    monkeypatch.setattr(
        reconcile,
        "check_public_edge",
        lambda _env, _root, *, after="": edge.append(after) or "edge",
    )
    monkeypatch.setattr(
        reconcile,
        "check_origin_reachable",
        lambda _env, _root, *, after="": origin.append(after) or "origin",
    )
    monkeypatch.setattr(
        reconcile,
        "check_public_ingress",
        lambda _env, _root, *, after="": ingress.append(after) or "ingress",
    )
    records = _drive_staging_reconcile(monkeypatch, tmp_path)
    operation = StageRecord.from_dict(
        json.loads(
            (
                records / "stage-staging.release_validation-operation-tag-v3.1.23.json"
            ).read_text()
        )
    )
    assert edge == ["v3.1.23"]
    assert origin == ["v3.1.23"]
    assert ingress == ["v3.1.23"]
    assert asked and set(asked) == {"v3.1.23"}
    assert [c.name for c in operation.checks if "canary_verify" in c.name] == [
        lines[0].check("canary_verify")
    ]


@pytest.mark.parametrize(
    ("changed_file", "error"),
    [
        ("platform/12.alerting/compose.yaml", ValueError("no harness/apps.yaml")),
        # No Canary deploy: `public_ingress` still reads the lines after this deploy.
        (
            "finance_report/finance_report/01.postgres/compose.yaml",
            ValueError("no harness/apps.yaml"),
        ),
        # A git read that does not end is an unreadable manifest too.
        ("platform/12.alerting/compose.yaml", subprocess.TimeoutExpired("git", 30)),
        ("platform/12.alerting/compose.yaml", OSError("git is not installed")),
    ],
)
def test_an_unreadable_slot_manifest_stops_the_operation_before_the_deploy(
    monkeypatch, tmp_path, changed_file, error
) -> None:
    """A release with no readable Canary manifest fails `canary_lines` and deploys nothing (#2239).

    ### Mutation evidence
    - A `canary_lines` check that runs only when Canary deploys fails the second case.
    - A deploy command before the checks fails `deployed == []`.
    - A check that catches only `ValueError` raises the git error, not `SystemExit`, in the last two cases.
    """

    def _no_manifest(_after: str, _root: Path):
        raise error

    monkeypatch.setattr(reconcile, "deployed_canary_lines", _no_manifest)
    records = tmp_path / "records"
    deployed: list[str] = []
    with pytest.raises(SystemExit, match="cannot read the Canary lines of v3.1.23"):
        _drive_staging_reconcile(
            monkeypatch, tmp_path, changed_file=changed_file, deployed=deployed
        )
    assert deployed == []
    operation = StageRecord.from_dict(
        json.loads(
            (
                records / "stage-staging.release_validation-operation-tag-v3.1.23.json"
            ).read_text()
        )
    )
    assert [(c.name, c.ok) for c in operation.checks][-1] == ("canary_lines", False)
    # No deploy command ran: the record holds no deploy check.
    assert not any(c.name.startswith("staging:") for c in operation.checks)


# -- the post record follows the production marker; a record never turns a deploy red ---------


def _drive_prod_promotion(monkeypatch, tmp_path, marker):
    records = tmp_path / "records"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(reconcile, "require_upstream_post", lambda *_a, **_k: None)
    # Its only reader is the stub above; the real one reads the lines at a release tag.
    monkeypatch.setattr(reconcile, "required_staging_gates", lambda *_a, **_k: {})
    monkeypatch.setattr(
        reconcile, "assert_production_marker_advances", lambda *_a, **_k: "v3.1.22"
    )
    monkeypatch.setattr(reconcile, "record_production_marker", marker)
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_k: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": "{}",
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", lambda *_a, **_k: [])
    monkeypatch.setattr(
        reconcile, "run_canary_reality_gate", lambda *_a, **_k: (True, "ok")
    )
    argv = [
        "--before", "v3.1.22", "--after", "v3.1.23", "--promote-prod",
        "--changed-file", "platform/12.alerting/compose.yaml",
    ]  # fmt: skip
    return records, argv


def _operation_of(records: Path) -> StageRecord:
    return StageRecord.from_dict(
        json.loads(next(records.glob("*-operation-*")).read_text())
    )


def test_the_operation_record_follows_a_recorded_production_marker(
    monkeypatch, tmp_path
) -> None:
    order: list[str] = []
    records, argv = _drive_prod_promotion(
        monkeypatch,
        tmp_path,
        lambda tag, *_a, **_k: order.append("marker") or f"production/{tag}",
    )
    real_emit = reconcile.StageRun.emit
    monkeypatch.setattr(
        reconcile.StageRun,
        "emit",
        lambda self, phase, *a, **k: (
            order.append(phase) or real_emit(self, phase, *a, **k)
        ),
    )
    assert reconcile.main(argv) == 0
    # the marker is written by the operation, before its record; operation then writes the post record
    assert order == ["pre", "marker", "operation", "post"]
    operation = _operation_of(records)
    assert operation.verdict == "pass"
    assert [(c.name, c.ok, c.detail) for c in operation.checks][-1] == (
        "production_marker", True, "production/v3.1.23",
    )  # fmt: skip


def test_a_rejected_production_marker_gives_a_failed_operation_record(
    monkeypatch, tmp_path
) -> None:
    def rejected(tag, *_a, **_k):
        raise reconcile.ProductionMarkerRejected("GitHub App push refused")

    records, argv = _drive_prod_promotion(monkeypatch, tmp_path, rejected)
    with pytest.raises(
        reconcile.ProductionMarkerRejected, match="GitHub App push refused"
    ):
        reconcile.main(argv)
    operation = _operation_of(records)
    assert operation.verdict == "fail"
    marker = operation.checks[-1]
    assert (marker.name, marker.ok) == ("production_marker", False)
    assert "GitHub App push refused" in marker.detail
    assert not [f for f in records.iterdir() if "-post-" in f.name]


def test_a_crashing_production_marker_writes_the_failed_operation_record_then_raises(
    monkeypatch, tmp_path
) -> None:
    def crash(tag, *_a, **_k):
        raise SystemExit("cannot push production marker")

    records, argv = _drive_prod_promotion(monkeypatch, tmp_path, crash)
    with pytest.raises(SystemExit, match="cannot push production marker"):
        reconcile.main(argv)
    operation = _operation_of(records)
    assert operation.verdict == "fail"
    assert operation.checks[-1].name == "production_marker"
    assert "cannot push production marker" in operation.checks[-1].detail


def test_the_sdk_unit_never_raises(monkeypatch, capsys) -> None:
    def missing(_name):
        raise writer.PackageNotFoundError

    monkeypatch.setattr(writer, "version", missing)
    assert writer.sdk_unit() == "sdk:unknown"
    assert "::warning::" in capsys.readouterr().out


def test_reconcile_record_upload_steps_fail_closed() -> None:
    expected_counts = {"pre": 1, "operation": 2, "post": 1}
    for job, count in expected_counts.items():
        steps = yaml.safe_load((ROOT / RECONCILE).read_text())["jobs"][job]["steps"]
        uploads = [s for s in steps if "STAGE_RECORD_" in str(s.get("if", ""))]
        assert len(uploads) == count, (RECONCILE, job)
        assert all(s.get("continue-on-error") is not True for s in uploads), (
            RECONCILE,
            job,
        )

    ci_steps = yaml.safe_load((ROOT / ".github/workflows/infra-ci.yml").read_text())[
        "jobs"
    ]["record"]["steps"]
    ci_uploads = [s for s in ci_steps if "STAGE_RECORD_" in str(s.get("if", ""))]
    assert len(ci_uploads) == 1
    assert all(s.get("continue-on-error") is True for s in ci_uploads)


def test_one_github_get_helper_and_one_card_publish_flow() -> None:
    import tools.ci_tree_reuse as reuse
    from common.alerting import stage_card
    from common.deploy import github_api

    assert reuse.get_json is github_api.get_json
    assert stage_records.get_json is github_api.get_json
    assert callable(stage_card.publish_card)
    assert callable(stage_card.bounded)
    assert not (ROOT / "common/alerting/release_card.py").exists()
    for name in ("_headers",):
        assert not hasattr(stage_records, name)


def _line_record(
    tag: str, checks: dict[str, bool], *, phase: str = "post", run: int = 777
) -> dict:
    record = _record(subject=f"tag:{tag}", phase=phase, run=run)
    record["units"] = ["infra:platform/todo"]
    record["checks"] = [{"name": n, "ok": ok} for n, ok in checks.items()]
    return record


class _CountingGitHub(FakeGitHub):
    """A FakeGitHub that counts the run reads: one run read for each record it checks."""

    def __init__(self) -> None:
        super().__init__()
        self.run_reads = 0

    def __call__(self, request, timeout=0):
        if "/actions/runs/" in request.full_url:
            self.run_reads += 1
        return super().__call__(request, timeout)


def _lines():
    from common.deploy.canary_lines import CanaryLine

    return (
        CanaryLine(
            "4.17", "4.17.5", "platform/todo", "v4-17", "p-v4-17", "s17", "t17", "d"
        ),
        CanaryLine(
            "4.16", "4.16.4", "platform/todo", "v4-16", "p-v4-16", "s16", "t16", "d"
        ),
    )


_G17, _G16 = "platform/todo:staging_gate#4.17.5", "platform/todo:staging_gate#4.16.4"
_V17, _V16 = "platform/todo:canary_verify#4.17.5", "platform/todo:canary_verify#4.16.4"
_TAGS = ["v1.0.4", "v1.0.3", "v1.0.2", "v1.0.1"]


def _proof(gh, versions, tags=_TAGS) -> dict[str, tuple[bool, str]]:
    from common.deploy.canary_lines import sdk_pin_verdicts

    return sdk_pin_verdicts(
        versions, stage_records.canary_proof_records("o/r", "tok", tags, gh), _lines()
    )


def test_the_proof_scan_reads_records_by_tag_and_stops_when_each_line_is_decided() -> (
    None
):
    """#2239: the newest record of a tag decides both lines; the scan reads no older tag."""
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: True, _G16: True}, run=104), run=104)
    gh.add(_line_record("v1.0.3", {_G17: False, _G16: False}, run=103), run=103)
    found = _proof(gh, ["4.17.5", "4.16.4"])
    assert found["4.17.5"][0] is True and found["4.16.4"][0] is True, found
    assert gh.run_reads == 1
    # An older pin of the line is proved by a newer release of the same line.
    assert _proof(_CountingGitHub(), []) == {}
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: True, _G16: True}, run=104), run=104)
    assert _proof(gh, ["4.17.3"])["4.17.3"][0] is True
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: True, _G16: True}, run=104), run=104)
    ok, reason = _proof(gh, ["4.17.6"])["4.17.6"]
    assert ok is False and "older than 4.17.6" in reason


def test_a_red_check_of_one_line_does_not_touch_the_proof_of_another_line() -> None:
    """#2239: a red 4.17 gate revokes only the 4.17 pins; the 4.16 pins keep their proof."""
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: False, _G16: True}, run=104), run=104)
    gh.add(_line_record("v1.0.3", {_G17: True, _G16: True}, run=103), run=103)
    found = _proof(gh, ["4.17.5", "4.16.4"])
    assert found["4.17.5"][0] is False and "red checks" in found["4.17.5"][1]
    assert "staging_gate#4.17.5" in found["4.17.5"][1]
    assert found["4.16.4"][0] is True, found
    assert gh.run_reads == 1  # the red check decides: no older pass counts


def test_a_post_record_that_follows_a_red_operation_does_not_hide_its_red_checks() -> (
    None
):
    """#2520 slice 3.1: since a Staging `post` also follows a red `operation`, a `post` with a
    not-evaluated check does not stop the scan from reading the `operation` record; the red
    `canary_verify` check there revokes the older proof of the line."""
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {"platform/todo:post": False}, run=104), run=104)
    gh.add(
        _line_record("v1.0.4", {_V17: False, _V16: True}, phase="operation", run=104),
        run=104,
    )
    gh.add(_line_record("v1.0.3", {_G17: True, _G16: True}, run=103), run=103)
    found = _proof(gh, ["4.17.5", "4.16.4"])
    assert found["4.17.5"][0] is False and "canary_verify#4.17.5" in found["4.17.5"][1]
    assert found["4.16.4"][0] is True and "v1.0.3" in found["4.16.4"][1], found
    # A fully green `post` still decides alone: the operation record is not read.
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: True, _G16: True}, run=104), run=104)
    assert _proof(gh, ["4.17.5", "4.16.4"])["4.17.5"][0] is True
    assert gh.run_reads == 1


def test_an_operation_record_decides_only_when_it_is_red() -> None:
    """With no post record, a red operation check decides; a green one reads on (#2239)."""
    gh = _CountingGitHub()
    gh.add(
        _line_record("v1.0.4", {_V17: False, _V16: True}, phase="operation", run=104),
        run=104,
    )
    gh.add(
        _line_record("v1.0.3", {_V17: True, _V16: True}, phase="operation", run=103),
        run=103,
    )
    gh.add(_line_record("v1.0.2", {_G17: True, _G16: True}, run=102), run=102)
    found = _proof(gh, ["4.17.5", "4.16.4"])
    assert found["4.17.5"][0] is False and "canary_verify#4.17.5" in found["4.17.5"][1]
    assert found["4.16.4"][0] is True and "v1.0.2" in found["4.16.4"][1], found


def test_a_tag_with_a_post_record_gets_no_operation_read() -> None:
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.4", {_G17: True, _G16: True}, run=104), run=104)
    gh.add(
        _line_record("v1.0.4", {_V17: False}, phase="operation", run=204),
        run=204,
    )
    assert _proof(gh, ["4.17.5"])["4.17.5"][0] is True
    assert gh.run_reads == 1


def test_a_fork_record_and_a_schedule_record_never_decide() -> None:
    gh = _CountingGitHub()
    gh.add(
        _line_record("v1.0.4", {_G17: False, _G16: False}, run=104),
        run=104,
        head_repository_id=2,
    )
    schedule = _line_record("v1.0.3", {_G17: False, _G16: False}, run=103)
    schedule["event"] = "schedule"
    gh.add(schedule, run=103)
    gh.add(_line_record("v1.0.2", {_G17: True, _G16: True}, run=102), run=102)
    found = _proof(gh, ["4.17.5", "4.16.4"])
    assert found["4.17.5"][0] is True and found["4.16.4"][0] is True, found


def test_the_proof_scan_reads_at_most_max_proof_tags(monkeypatch) -> None:
    monkeypatch.setattr(stage_records, "MAX_PROOF_TAGS", 2)
    gh = _CountingGitHub()
    gh.add(_line_record("v1.0.1", {_G17: True, _G16: True}, run=101), run=101)
    found = _proof(gh, ["4.17.5"])
    assert found["4.17.5"][0] is False, found
    assert gh.run_reads == 0


def test_an_unread_record_stops_the_proof_scan_and_a_404_skips_one_record(
    monkeypatch,
) -> None:
    """A read that GitHub does not answer is not an absent record: the scan stops with an error."""
    from common.deploy import github_api

    monkeypatch.setattr(github_api, "_sleep", lambda _seconds: None)

    class _Refuses(_CountingGitHub):
        def __init__(self, part, error) -> None:
            super().__init__()
            self.part, self.error = part, error

        def __call__(self, request, timeout=0):
            if self.part in request.full_url:
                raise self.error
            return super().__call__(request, timeout)

    def window(error, part="/actions/runs/104") -> _Refuses:
        gh = _Refuses(part, error)
        gh.add(_line_record("v1.0.4", {_G17: False}, run=104), run=104)
        gh.add(_line_record("v1.0.1", {_G17: True}, run=101), run=101)
        return gh

    for unread in (_http(403), _http(429), _http(502), urllib.error.URLError("reset")):
        with pytest.raises(RuntimeError, match="post-tag-v1.0.4 is unread"):
            _proof(window(unread), ["4.17.5"])
        listing = "name=stage-staging.release_validation-post-tag-v1.0.4"
        with pytest.raises(RuntimeError, match="the listing of .* is unread"):
            _proof(window(unread, part=listing), ["4.17.5"])
    # A 404 of the run skips the red record of v1.0.4: the pass of v1.0.1 decides.
    assert _proof(window(_http(404)), ["4.17.5"])["4.17.5"][0] is True


# -- a GitHub GET that fails with 5xx is sent again (#1645) -------------------------------------


class _Flaky:
    """Raise each error of ``errors`` in turn, then answer ``body``."""

    def __init__(self, errors, body=b'{"ok": true}') -> None:
        self.errors = list(errors)
        self.body = body
        self.calls = 0

    def __call__(self, request, timeout=0):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return _Raw(self.body)


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "x", {}, None)


def test_get_json_repeats_a_5xx_or_network_error_and_returns_the_answer(
    monkeypatch,
) -> None:
    from common.deploy import github_api

    waits: list[float] = []
    monkeypatch.setattr(github_api, "_sleep", waits.append)
    flaky = _Flaky([_http(502), urllib.error.URLError("reset"), _http(503)])
    assert github_api.get_json("/x", "tok", flaky, "a") == {"ok": True}
    assert flaky.calls == 4
    assert waits == [1.0, 2.0, 4.0]


def test_get_json_raises_the_last_5xx_after_the_bounded_attempts() -> None:
    from common.deploy import github_api

    flaky = _Flaky([_http(502)] * 10)
    with pytest.raises(urllib.error.HTTPError) as raised:
        github_api.get_json("/x", "tok", flaky, "a")
    assert raised.value.code == 502
    assert flaky.calls == len(github_api.RETRY_DELAYS) + 1 == 4


@pytest.mark.parametrize("code", [302, 401, 404, 422])
def test_get_json_does_not_repeat_a_non_5xx_error(code) -> None:
    from common.deploy import github_api

    flaky = _Flaky([_http(code)])
    with pytest.raises(urllib.error.HTTPError):
        github_api.get_json("/x", "tok", flaky, "a")
    assert flaky.calls == 1


def test_list_reads_a_record_when_the_api_and_the_signed_host_fail_once() -> None:
    """The v3.1.154 failure: one HTTP 502 of the GitHub API. A repeat reads the record."""

    class _FailOnce(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.failed: list[str] = []

        def __call__(self, request, timeout=0):
            url = request.full_url
            for part in ("/actions/artifacts", "/actions/runs/", "signed.example"):
                if part in url and part not in self.failed:
                    self.failed.append(part)
                    raise _http(502)
            return super().__call__(request, timeout)

    gh = _FailOnce()
    gh.add(_record())
    (found,) = _list(gh, env="staging")
    assert found["subject"] == "tag:v1.0.0"
    assert gh.failed == ["/actions/artifacts", "/actions/runs/", "signed.example"]


# -- a production run writes its post record in `operation` (#1646) -----------------------------


def _prod_run_with_gate(monkeypatch, tmp_path, *, gate_ok: bool):
    """Drive a production promotion whose hook runner returns smoke and prod_gate results."""
    records, argv = _drive_prod_promotion(
        monkeypatch, tmp_path, lambda tag, *_a, **_k: f"production/{tag}"
    )

    def hooks(plan, applied, *, slot, **_kw):
        return [
            {
                "service": "platform/alerting",
                "slot": one,
                "status": "fail" if one == "prod_gate" and not gate_ok else "pass",
                "summary": "boom" if one == "prod_gate" and not gate_ok else "ok",
                "version_ref": "v3.1.23",
                "duration_seconds": 1.0,
            }
            for one in slot.split(",")
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", hooks)
    code = reconcile.main(argv)
    loaded = [
        StageRecord.from_dict(json.loads(f.read_text())) for f in records.iterdir()
    ]
    return code, loaded


def test_a_passing_production_run_writes_a_post_record_and_the_card_says_passed(
    monkeypatch, tmp_path
) -> None:
    from common.alerting.stage_card import render_stage_card

    code, loaded = _prod_run_with_gate(monkeypatch, tmp_path, gate_ok=True)
    assert code == 0
    post = [r for r in loaded if r.phase == "post"]
    assert len(post) == 1 and post[0].verdict == "pass"
    assert [c.name for c in post[0].checks] == ["platform/alerting:prod_gate"]
    assert "Passed" in render_stage_card(loaded)["header"]["title"]["content"]


def test_a_red_prod_gate_writes_a_red_post_record_and_no_marker(
    monkeypatch, tmp_path
) -> None:
    from common.alerting.stage_card import render_stage_card

    code, loaded = _prod_run_with_gate(monkeypatch, tmp_path, gate_ok=False)
    assert code == 1
    post = [r for r in loaded if r.phase == "post"]
    assert len(post) == 1 and post[0].verdict == "fail"
    assert "Failed" in render_stage_card(loaded)["header"]["title"]["content"]
    operation = next(r for r in loaded if r.phase == "operation")
    assert "production_marker" not in [c.name for c in operation.checks]


def test_the_digest_counts_a_passing_production_run(monkeypatch, tmp_path) -> None:
    from common.observability.delivery_section import summarize_delivery

    _, loaded = _prod_run_with_gate(monkeypatch, tmp_path, gate_ok=True)
    dicts = [r.to_dict() for r in loaded]
    assert {d["phase"] for d in dicts} == {"pre", "operation", "post"}
    assert summarize_delivery(dicts)["prod"]["all"]["passed"] == 1


def test_hookless_production_promotion_writes_post_record_and_card_passes(
    monkeypatch, tmp_path
) -> None:
    """A hookless production promotion still writes a passing `post` record so stage_card ends Passed."""
    from common.alerting.stage_card import render_stage_card

    records, argv = _drive_prod_promotion(
        monkeypatch, tmp_path, lambda tag, *_a, **_k: f"production/{tag}"
    )
    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", lambda *_a, **_k: [])
    assert reconcile.main(argv) == 0
    loaded = [
        StageRecord.from_dict(json.loads(f.read_text())) for f in records.iterdir()
    ]
    post = [r for r in loaded if r.phase == "post"]
    assert len(post) == 1 and post[0].verdict == "pass"
    assert post[0].checks[0].name == "post_plan" and post[0].checks[0].ok is True
    assert render_stage_card(loaded)["header"]["title"]["content"].endswith("Passed")


def test_staging_provider_regression_writer_and_scheduled_audit_stage_record(
    monkeypatch, tmp_path
) -> None:
    """scheduled_audit emits a valid staging.provider_regression StageRecord and WRITERS trusts ops-checks.yml."""
    assert stage_records.WRITERS[writer.SCHEDULED_AUDIT_ENV] == (
        ".github/workflows/ops-checks.yml",
        frozenset({"schedule", "workflow_dispatch"}),
    )

    empty_checks = reconcile._scheduled_audit_stage_checks([])
    assert len(empty_checks) == 1
    assert empty_checks[0].ok is False

    expanded = reconcile._scheduled_audit_stage_checks(
        [
            {
                "service": "finance_report/app",
                "slot": "scheduled_audit",
                "status": "fail",
                "checks": [
                    {
                        "name": "audit_replay",
                        "ok": False,
                        "seconds": 12.0,
                        "detail": "failed",
                    },
                    {
                        "name": "audit_replay",
                        "ok": True,
                        "seconds": 1.0,
                        "skipped": True,
                        "detail": "skipped",
                    },
                ],
            }
        ]
    )
    assert [c.name for c in expanded] == [
        "finance_report/app:audit_replay",
        "finance_report/app:audit_replay#1",
    ]
    assert expanded[0].ok is False
    assert expanded[1].skipped is True and expanded[1].ok is False

    record_dir = tmp_path / "stage-records"
    github_env = tmp_path / "github_env"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(record_dir))
    monkeypatch.setenv("GITHUB_ENV", str(github_env))
    monkeypatch.setenv("GITHUB_SHA", TAG_COMMIT)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "wangzitian0/infra2")
    monkeypatch.setenv("GITHUB_RUN_ID", "888")
    monkeypatch.setattr(reconcile, "sdk_unit", lambda: "sdk:4.6.0")

    record = reconcile._emit_scheduled_audit_stage_record(
        [
            {
                "service": "finance_report/app",
                "slot": "scheduled_audit",
                "status": "pass",
                "checks": [
                    {
                        "name": "pdf_corpus_oracle",
                        "ok": True,
                        "seconds": 4.2,
                        "detail": "ok",
                    }
                ],
            }
        ],
        repo_root=tmp_path,
        started_at="2026-11-25T02:37:00Z",
    )
    assert record is not None
    expected_name = f"stage-staging.provider_regression-post-sha-{TAG_COMMIT}"
    record_file = record_dir / f"{expected_name}.json"
    assert record_file.is_file()
    loaded = StageRecord.from_dict(json.loads(record_file.read_text(encoding="utf-8")))
    assert loaded.env == "staging.provider_regression"
    assert loaded.phase == "post"
    assert loaded.event == "schedule"
    assert loaded.subject == f"sha:{TAG_COMMIT}"
    assert loaded.verdict == "pass"
    assert [c.name for c in loaded.checks] == ["finance_report/app:pdf_corpus_oracle"]
    assert f"STAGE_RECORD_POST={expected_name}" in github_env.read_text(
        encoding="utf-8"
    )


def test_first_diagnostic_line_skips_multiline_warning_block() -> None:
    """Multi-line pytest warnings on stderr do not hide the real error line on stdout."""
    from common.deploy.stage_hooks import _first_diagnostic_line

    stderr = (
        "/tmp/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: "
        'The configuration option "asyncio_default_fixture_loop_scope" is unset.\n'
        "The event loop scope for asynchronous fixtures will default to fixture.\n"
        "  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))\n"
    )
    stdout = (
        "--- stdout ---\nsome setup output\nE   Failed: PDF fixture generation failed\n"
    )
    assert (
        _first_diagnostic_line(stderr, stdout, "run exited with code 1")
        == "E   Failed: PDF fixture generation failed"
    )


@pytest.mark.parametrize(
    ("stderr", "stdout", "expected"),
    [
        pytest.param(
            "file:///tmp/hook/e2e/navigation.mjs:92\n"
            "  throw new Error(`gotoStable: ${route} failed twice.`);\n"
            "        ^\n\n"
            "Error: gotoStable: /research failed twice. attempt 1: page.goto: Timeout\n"
            "    at gotoStable (file:///tmp/hook/e2e/navigation.mjs:92:9)\n"
            "Node.js v22.23.4\n",
            "ok   [administrator] /login\n",
            "Error: gotoStable: /research failed twice. attempt 1: page.goto: Timeout",
            id="node-uncaught-error",
        ),
        pytest.param(
            "node:internal/modules/run_main:123\n"
            "    triggerUncaughtException(\n"
            "    ^\n\n"
            "apiRequestContext.post: Timeout 30000ms exceeded.\n"
            "Call log:\n"
            "    at /tmp/hook/e2e/walk-tree.mjs:272:43\n",
            "",
            "apiRequestContext.post: Timeout 30000ms exceeded.",
            id="node-internal-location",
        ),
        pytest.param(
            "",
            "========================================\n"
            "Running smoke tests against https://staging.example\n"
            "✓ Ready: API Health (200)\n"
            "✗ Git SHA Mismatch!\n"
            "========================================\n"
            "Some smoke tests failed!\n",
            "✗ Git SHA Mismatch!",
            id="shell-smoke-separator",
        ),
        pytest.param(
            "",
            "========================================\nSome smoke tests failed!\n",
            "Some smoke tests failed!",
            id="separator-first",
        ),
        pytest.param(
            "",
            "tests/e2e/conftest.py:206: in authenticated_page\n"
            "    except httpx.RequestError as e: pytest.fail(str(e))\n"
            "                                    ^^^^^^^^^^^^^^^^^^^\n"
            "E   Failed: Failed to connect to backend for user registration:\n"
            "FAILED tests/e2e/test_upload.py::test_upload[chromium]\n",
            "E   Failed: Failed to connect to backend for user registration:",
            id="pytest-frame-then-error",
        ),
        pytest.param(
            "",
            "FAILED tests/e2e/test_version_check.py::test_deployed_version\n"
            "E   AssertionError: Version mismatch! Expected: v0.2.92, Got: v0.2.91\n",
            "E   AssertionError: Version mismatch! Expected: v0.2.92, Got: v0.2.91",
            id="error-statement-before-test-id",
        ),
        pytest.param(
            "2026-12-03T10:15:30\nE   Failed: db down\n",
            "",
            "E   Failed: db down",
            id="time-is-no-location",
        ),
        pytest.param(
            "http://localhost:8080\nError: connect ECONNREFUSED\n",
            "",
            "Error: connect ECONNREFUSED",
            id="url-is-no-location",
        ),
        pytest.param(
            "Error:123\nUpload rejected\n",
            "done\n",
            "Error:123",
            id="error-code-is-no-location",
        ),
        pytest.param(
            "src/app.py:12\n✗ API health failed\n",
            "",
            "✗ API health failed",
            id="diagnostic-after-location-is-no-source-line",
        ),
        pytest.param(
            "",
            "tests/conftest.py:206: in fixture\n    page.goto(url)\nSome tests failed\n",
            "Some tests failed",
            id="pytest-frame-head-without-error",
        ),
        pytest.param(
            "at gotoStable (file:///x.mjs:92:9)\nat new Promise (<anonymous>)\n"
            "backend unreachable\n",
            "",
            "backend unreachable",
            id="node-stack-frames",
        ),
        pytest.param(
            "at least one route failed\nok\n",
            "",
            "at least one route failed",
            id="prose-that-starts-with-at",
        ),
        pytest.param(
            "ConnectionError: retrying (1/3)\n",
            "E   AssertionError: final status 500\n",
            "E   AssertionError: final status 500",
            id="pytest-error-before-retry-log",
        ),
        pytest.param(
            "requests.exceptions.HTTPError: 502 Server Error, retrying\n",
            "E       assert 500 == 200\nFAILED tests/a.py::test_health\n",
            "E       assert 500 == 200",
            id="pytest-long-assert",
        ),
        pytest.param(
            "Using Python 3.12.3 environment at: .hook-venv\n"
            "  × No solution found when resolving dependencies:\n",
            "",
            "× No solution found when resolving dependencies:",
            id="uv-resolution-error",
        ),
        pytest.param(
            "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'playwright'\n",
            "ConnectionError: retrying (1/3)\n",
            "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'playwright'",
            id="node-coded-error",
        ),
        pytest.param(
            "ERROR:root:retrying upload (1/3)\n",
            "E   AssertionError: final status 500\n",
            "E   AssertionError: final status 500",
            id="pytest-error-before-python-log",
        ),
    ],
)
def test_first_diagnostic_line_names_the_error_not_a_location_or_separator(
    stderr: str, stdout: str, expected: str
) -> None:
    """#2180: 13 of 32 stored check details were a warning, a source location or a
    separator. The chooser returns the line that states the error.

    ### Mutation evidence
    - The first location rule ``\\S+:\\d+`` fails ``error-code-is-no-location``. With
      it, a skip of each next line (the first version) also fails
      ``time-is-no-location`` and ``url-is-no-location``.
    - A location that also drops a diagnostic next line fails
      ``diagnostic-after-location-is-no-source-line``.
    - Without the pytest frame head, ``pytest-frame-head-without-error`` returns it.
    - Without the stack frame rule, ``node-stack-frames`` returns the first frame; with
      ``at \\S.*`` as that rule, ``prose-that-starts-with-at`` returns ``ok``.
    - Exception lines in rank 0 fail ``pytest-error-before-retry-log``.
    - ``E {3}\\S`` in place of ``E {3,}\\S`` fails ``pytest-long-assert``; without
      ``×``, ``uv-resolution-error`` returns the ``Using Python`` line.
    - Without the separator rule, ``node-internal-location`` returns the caret line.
    - Without the space before Node's ``[ERR_CODE]``, ``node-coded-error`` returns the
      retry line; with ``re.I`` on ``error:``, ``pytest-error-before-python-log`` returns
      the ``ERROR:root:`` line.
    """
    from common.deploy.stage_hooks import _first_diagnostic_line

    assert _first_diagnostic_line(stderr, stdout, "run exited with code 1") == expected


def test_the_runner_redacts_each_env_name_that_a_github_secret_fills() -> None:
    """#2180: a check detail goes to the post ``StageRecord``, an artifact of a public
    repository. The runner redacts it by env name; each name of
    ``HOOK_RUNNER_SECRET_NAMES`` must match that name rule.

    ### Mutation evidence
    - Without ``EMAIL`` in ``_SECRET_ENV_NAME``, ``TA_EMAIL`` and ``TA_MEMBER_EMAIL``
      do not match and the value stays in the detail.
    """
    from common.core._sdk_wire import redact_text
    from common.deploy.app_contract import HOOK_RUNNER_SECRET_NAMES
    from common.deploy.stage_hooks import _SECRET_ENV_NAME

    assert [n for n in HOOK_RUNNER_SECRET_NAMES if not _SECRET_ENV_NAME.search(n)] == []
    env = {"TA_EMAIL": "member@example.test", "HOOK_SLOT": "staging_gate"}
    assert (
        redact_text("login failed for member@example.test", env, _SECRET_ENV_NAME)
        == "login failed for ***"
    )


def test_a_red_public_ingress_after_the_deploy_fails_the_operation(
    monkeypatch, tmp_path, capsys
) -> None:
    """#2194: the result check on the public path runs after the deploy and stops the
    run when it is red; the edge check of `pre` passed.

    ### Mutation evidence
    - An operation that records `public_ingress` red but still returns 0 fails this test.
    """

    seen_after: list[str] = []

    def red(_env, _repo_root=None, *, after=""):
        seen_after.append(after)
        raise SystemExit("::error::public ingress check failed: todo-staging: 502")

    monkeypatch.setattr(reconcile, "check_public_ingress", red)
    records = _drive_staging_reconcile(monkeypatch, tmp_path, expect_rc=1)
    operation = next(p for p in records.iterdir() if "-operation-" in p.name)
    loaded = StageRecord.from_dict(json.loads(operation.read_text()))
    last = loaded.checks[-1]
    lines = canary_lines()
    assert (last.name, last.ok) == (f"{lines[0].service}:public_ingress", False)
    assert "502" in last.detail
    # The ingress check reads the lines of the release that the run deployed (#2239).
    assert seen_after == ["v3.1.23"]
    # The alert names the red check, not a crash before any deploy result.
    payloads = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith('{"alert_text"')
    ]
    alert = next(p["alert_text"] for p in payloads if p.get("phase") == "operation")
    assert "public_ingress" in alert and "502" in alert, alert


def test_the_reads_of_one_record_run_at_the_same_time() -> None:
    """#2194: the App pins scan of `pre` took 68.1 s on Staging v3.2.102. The run, the
    archive and the commit of a tag record are independent reads; they run at the same
    time, and each record still reads its run once.

    ### Mutation evidence
    - The old reads one after the other take 5 calls x 1.0 s and fail the bound.
    """
    import time as _time

    class _Slow(_CountingGitHub):
        def __call__(self, request, timeout=0):
            _time.sleep(1.0)
            return super().__call__(request, timeout)

    gh = _Slow()
    gh.add(_line_record("v1.0.4", {_G17: True}, run=104), run=104)
    began = _time.monotonic()
    assert _proof(gh, ["4.17.5"])["4.17.5"][0] is True
    seconds = _time.monotonic() - began
    assert gh.run_reads == 1
    # A listing call, then the run, the commit and the archive (an API call and its
    # signed 302 target) at once: about 3.0 s; one after the other: about 5.0 s.
    assert seconds < 4.0, seconds


def test_deploy_outcomes_from_results_parses_app_and_batch_skips() -> None:
    """#2193: deploy_outcomes_from_results extracts per-service skipped/deployed/failed outcomes."""
    outcomes = reconcile.deploy_outcomes_from_results(
        [
            {
                "service": "platform/alerting,platform/portal",
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "results": [
                            {"service": "platform/alerting", "action": "deployed"},
                            {"service": "platform/portal", "action": "skipped"},
                        ]
                    }
                ),
            },
            {
                "service": "truealpha/app",
                "returncode": 0,
                "stdout": json.dumps({"ok": True, "skipped": True}),
            },
            {
                "service": "finance_report/app",
                "returncode": 1,
                "stdout": "{}",
            },
        ]
    )
    assert outcomes == {
        "platform/alerting": "deployed",
        "platform/portal": "skipped",
        "truealpha/app": "skipped",
        "finance_report/app": "failed",
    }


#: The ``post`` record of the train before (``tag:v9.9.1``) that a hash-skipped unit carries.
EARLIER_RUN_URL = "https://github.com/o/r/actions/runs/800"
GATE_OF_TA = {
    "name": "truealpha/app:staging_gate",
    "ok": True,
    "detail": "[v0.3.25] staging_gate passed",
    "seconds": 9.0,
}


#: The release tags before v9.9.2, newest first (``prior_release_tags``).
PRIOR_TAGS = ("v9.9.1", "v9.9.0", "v9.8.9")
NO_RECORD = stage_records.Reading(stage_records.EXIT_REFUSED, "no record that counts")
NONE_IN_SCAN = (
    "no post record of v9.9.1..v9.8.9 holds a staging_gate of truealpha/app@v0.3.25"
)


def _earlier_reading(
    *checks: dict,
    exit_code: int = stage_records.EXIT_PASS,
    tag: str = "v9.9.1",
    run_url: str = EARLIER_RUN_URL,
):
    record = {
        "env": "staging.release_validation",
        "phase": "post",
        "subject": f"tag:{tag}",
        "run_url": run_url,
        "checks": list(checks),
    }
    return stage_records.Reading(exit_code, f"tag:{tag} post", record)


def _hash_skip_train(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    earlier: stage_records.Reading | Mapping[str, stage_records.Reading] | None,
    token: str = "t",
    tags: tuple[str, ...] = PRIOR_TAGS,
    skipped: tuple[str, ...] = ("truealpha/app",),
    changed: tuple[str, ...] = ("truealpha/truealpha/10.app/compose.yaml",),
) -> tuple[list, list, StageRecord, StageRecord]:
    """Run ``operation`` and ``post`` of a Staging train of v9.9.2 (before v9.9.1) in which
    the deploy of each unit of ``skipped`` is hash-skipped. ``earlier`` is what
    ``read_record`` answers for each tag (a single reading is the one of v9.9.1); a tag
    that it does not name has no record. ``tags`` are the release tags before v9.9.2.

    Returns the hook calls of ``post``, the ``read_record`` calls, and the two records.
    """
    records = tmp_path / "records"
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v9.9.2")
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "901")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(reconcile, "_rev_exists", lambda *_a, **_k: True)
    monkeypatch.setattr(
        reconcile, "canary_lines", lambda root, *, ref="": canary_lines(root)
    )
    # The hash-skip rules are about one App unit: leave its companion out of the train.
    real_spec = reconcile.service_spec
    monkeypatch.setattr(
        reconcile,
        "service_spec",
        lambda service: (
            dataclasses.replace(real_spec(service), companions=())
            if service == "truealpha/app"
            else real_spec(service)
        ),
    )
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda *_a, **_k: {"truealpha/app": "v0.3.25"},
    )
    monkeypatch.setattr(
        reconcile, "audit_app_hooks", lambda *_a, **_k: {"ok": True, "errors": []}
    )
    monkeypatch.setattr(
        reconcile,
        "assert_runner_sdk_covers_ref",
        lambda *_a, **_k: "runner ok",
    )
    monkeypatch.setattr(
        reconcile,
        "run_deploy_commands",
        lambda cmds, **_k: [
            {
                "service": c.service,
                "type": c.deploy_type,
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "results": [
                            {"service": svc, "action": "skipped"} for svc in skipped
                        ]
                    }
                ),
                "stderr": "",
                "seconds": 1.2,
            }
            for c in cmds
        ],
    )
    monkeypatch.setattr(
        reconcile,
        "run_canary_reality_gate",
        lambda **_k: (True, "canary_verify passed (staging, sdk=4.17.8)"),
    )
    hook_calls: list[tuple[list[str], str]] = []

    def _post_hook(_plan, applied, *, slot, services=None, **_kw):
        target_svcs = sorted(
            services if services is not None else reconcile.applied_services(applied)
        )
        hook_calls.append((target_svcs, slot))
        return [
            {
                "service": svc,
                "slot": slot,
                "status": "pass",
                "summary": "ok",
                "version_ref": _plan.app_release_tags.get(svc) or "v9.9.2",
                "duration_seconds": 0.5,
            }
            for svc in target_svcs
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _post_hook)
    common_argv = [
        "--before",
        "v9.9.1",
        "--after",
        "v9.9.2",
        "--env",
        "staging",
        *(arg for path in changed for arg in ("--changed-file", path)),
    ]
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert reconcile.main(["--phase", "operation", *common_argv]) == 0
    hook_calls.clear()
    reads: list[dict] = []

    by_tag = (
        dict(earlier)
        if isinstance(earlier, Mapping)
        else {"v9.9.1": earlier}
        if earlier is not None
        else {}
    )

    def _read_record(repo, tok, **kw):
        reads.append({"repo": repo, "token": tok, **kw})
        return by_tag.get(kw["subject"].removeprefix("tag:"), NO_RECORD)

    monkeypatch.setattr(reconcile, "read_record", _read_record)
    monkeypatch.setattr(
        reconcile, "prior_release_tags", lambda *_a, **_k: list(tags), raising=False
    )
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    assert reconcile.main(["--phase", "post", *common_argv]) == 0

    def _record(phase: str) -> StageRecord:
        path = next(records.glob(f"*-{phase}-*.json"))
        return StageRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))

    return hook_calls, reads, _record("operation"), _record("post")


def test_staging_post_skips_hooks_and_emits_hash_skip_verdict_when_operation_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2193/#2262/#2265: an App with unchanged pin hash-skips in post, while Canary never skips.

    #2519: the ``hash_skip`` names the record that it carries, the ``post`` record of
    ``tag:<before>`` in which the gate of the same App release is green.
    """
    hook_calls, reads, op_rec, post_rec = _hash_skip_train(
        monkeypatch, tmp_path, earlier=_earlier_reading(GATE_OF_TA)
    )
    # truealpha/app was hash-skipped in post, while Canaries still ran staging_gate (#2265/#2239).
    canaries = sorted(line.service for line in canary_lines())
    assert "todo_v4_16/app" in canaries
    assert hook_calls == [(canaries, "staging_gate")]

    assert op_rec.deploy_outcomes == {"truealpha/app": "skipped"}
    assert any("canary_verify" in c.name for c in op_rec.checks)

    assert post_rec.verdict == "pass"
    by_name = {c.name: c for c in post_rec.checks}
    assert by_name["truealpha/app:hash_skip"].ok is True
    assert (
        by_name["truealpha/app:hash_skip"].detail
        == "[v0.3.25] unchanged config/image hash; deploy and gate skipped; "
        f"carried from tag:v9.9.1 {EARLIER_RUN_URL}"
    )
    assert reads == [
        {
            "repo": "o/r",
            "token": "t",
            "env": "staging.release_validation",
            "subject": "tag:v9.9.1",
            "phase": "post",
            "event": "push",
        }
    ]
    assert stage_records.staging_gates_verdict(
        [post_rec.to_dict()], {"truealpha/app": "v0.3.25"}
    )[0]
    assert by_name["todo_v4_16/app:staging_gate"].ok is True
    assert post_rec.uncovered == ()


def test_a_hash_skip_carries_a_hash_skip_only_when_that_one_names_a_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2519: a chain of unchanged trains carries the gate one record at a time."""
    carried = {
        "name": "truealpha/app:hash_skip",
        "ok": True,
        "detail": f"[v0.3.25] {reconcile.HASH_SKIP_DETAIL}; carried from tag:v9.9.0 "
        "https://github.com/o/r/actions/runs/700",
        "seconds": 0.0,
    }
    *_, post_rec = _hash_skip_train(
        monkeypatch, tmp_path, earlier=_earlier_reading(carried)
    )
    check = {c.name: c for c in post_rec.checks}["truealpha/app:hash_skip"]
    assert check.ok is True
    assert check.detail.endswith(f"carried from tag:v9.9.1 {EARLIER_RUN_URL}")


def _assert_gated_again(hook_calls, post_rec, capsys, why: str) -> None:
    """The hash-skipped App ran its own gate: a real verdict of its release, no hash_skip."""
    assert any("truealpha/app" in services for services, _slot in hook_calls)
    by_name = {c.name: c for c in post_rec.checks}
    assert "truealpha/app:hash_skip" not in by_name
    gate = by_name["truealpha/app:staging_gate"]
    assert (gate.ok, gate.skipped) == (True, False)
    assert gate.detail.startswith("[v0.3.25] ")
    assert "app:truealpha/app" not in post_rec.uncovered
    assert stage_records.staging_gates_verdict(
        [post_rec.to_dict()], {"truealpha/app": "v0.3.25"}
    )[0]
    out = capsys.readouterr().out
    assert "truealpha/app has no green gate to carry; its gate runs" in out
    assert why in out


CANARY_ONLY = {
    "name": "todo_v4_16/app:staging_gate#4.16.13",
    "ok": True,
    "detail": "[v4.16.13] staging_gate passed",
    "seconds": 1.0,
}
OLDER_RUN_URL = "https://github.com/o/r/actions/runs/700"


@pytest.mark.parametrize(
    ("earlier", "tags", "carried", "n_reads", "why"),
    [
        pytest.param(
            {
                "v9.9.1": _earlier_reading(CANARY_ONLY),
                "v9.9.0": _earlier_reading(
                    GATE_OF_TA, tag="v9.9.0", run_url=OLDER_RUN_URL
                ),
            },
            PRIOR_TAGS,
            True,
            2,
            f"carried from tag:v9.9.0 {OLDER_RUN_URL}",
            id="green-two-tags-back",
        ),
        pytest.param(
            {
                "v9.9.1": _earlier_reading(CANARY_ONLY),
                "v9.9.0": _earlier_reading(
                    {**GATE_OF_TA, "ok": False},
                    exit_code=stage_records.EXIT_REFUSED,
                    tag="v9.9.0",
                    run_url=OLDER_RUN_URL,
                ),
            },
            PRIOR_TAGS,
            False,
            2,
            f"tag:v9.9.0 post ({OLDER_RUN_URL}) has a red staging_gate",
            id="red-two-tags-back",
        ),
        pytest.param(
            {"v9.9.1": _earlier_reading(CANARY_ONLY)},
            PRIOR_TAGS,
            False,
            3,
            NONE_IN_SCAN,
            id="absent-everywhere",
        ),
        pytest.param(
            {"v9.8.0": _earlier_reading(GATE_OF_TA, tag="v9.8.0")},
            tuple(f"v9.8.{n}" for n in range(11, -1, -1)),
            False,
            10,
            "no post record of v9.8.11..v9.8.2 holds a staging_gate",
            id="beyond-the-scan",
        ),
    ],
)
def test_a_hash_skip_carries_the_newest_record_with_a_gate_of_its_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    earlier: dict,
    tags: tuple[str, ...],
    carried: bool,
    n_reads: int,
    why: str,
) -> None:
    """#2519: the previous passing tag usually did not touch the App. The post records of the
    release tags before this one (those that ``_staging_before_tag`` scans, newest first) are
    read until one holds a gate of the same release. A green one is carried and the gate is
    skipped; a red one, or none within the scan, runs the gate again (evaluate, else carry)."""
    hook_calls, reads, _, post_rec = _hash_skip_train(
        monkeypatch, tmp_path, earlier=earlier, tags=tags
    )
    assert [r["subject"] for r in reads] == [f"tag:{t}" for t in tags[:n_reads]]
    if not carried:
        _assert_gated_again(hook_calls, post_rec, capsys, why)
        return
    assert not any("truealpha/app" in services for services, _ in hook_calls)
    check = {c.name: c for c in post_rec.checks}["truealpha/app:hash_skip"]
    assert (check.ok, check.skipped) == (True, False)
    assert check.detail.startswith("[v0.3.25] unchanged config/image hash")
    assert why in check.detail


def test_a_hash_skipped_unit_with_no_gate_gets_no_check_and_stays_uncovered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2519: only an App unit has a gate in ``post``. A hash-skipped infra unit has none to
    carry: it gets no ``hash_skip`` check and is listed in ``uncovered``, as a deployed
    infra unit is, so it neither claims a gate nor blocks the record."""
    *_, op_rec, post_rec = _hash_skip_train(
        monkeypatch,
        tmp_path,
        earlier=_earlier_reading(GATE_OF_TA),
        skipped=("truealpha/app", "platform/portal"),
        changed=(
            "truealpha/truealpha/10.app/compose.yaml",
            "platform/21.portal/compose.yaml",
        ),
    )
    assert op_rec.deploy_outcomes["platform/portal"] == "skipped"
    carried = [c for c in post_rec.checks if c.name.endswith(":hash_skip")]
    assert [(c.name, c.ok, c.skipped) for c in carried] == [
        ("truealpha/app:hash_skip", True, False)
    ]
    assert not any(c.name.startswith("platform/portal:") for c in post_rec.checks)
    assert "infra:platform/portal" in post_rec.uncovered
    assert "app:truealpha/app" not in post_rec.uncovered


@pytest.mark.parametrize(
    ("earlier", "token", "n_reads", "why"),
    [
        pytest.param(None, "", 0, "no GitHub token", id="no-token"),
        pytest.param(
            stage_records.Reading(
                stage_records.EXIT_UNREADABLE, "cannot read (HTTPError: 502)"
            ),
            "t",
            1,
            "cannot read (HTTPError: 502)",
            id="unreadable",
        ),
        pytest.param(NO_RECORD, "t", 3, NONE_IN_SCAN, id="no-record"),
        pytest.param(
            _earlier_reading({**GATE_OF_TA, "detail": "[v0.3.24] staging_gate passed"}),
            "t",
            3,
            NONE_IN_SCAN,
            id="other-release",
        ),
        pytest.param(
            _earlier_reading(
                {**GATE_OF_TA, "ok": False},
                exit_code=stage_records.EXIT_REFUSED,
            ),
            "t",
            1,
            f"tag:v9.9.1 post ({EARLIER_RUN_URL}) has a red staging_gate of "
            "truealpha/app@v0.3.25",
            id="red-gate",
        ),
        pytest.param(
            _earlier_reading(
                {
                    "name": "truealpha/app:hash_skip",
                    "ok": True,
                    "detail": f"[v0.3.25] {reconcile.HASH_SKIP_DETAIL}",
                    "seconds": 0.0,
                }
            ),
            "t",
            3,
            NONE_IN_SCAN,
            id="hash-skip-that-names-no-record",
        ),
    ],
)
def test_a_hash_skipped_app_with_no_green_gate_to_carry_runs_its_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    earlier: stage_records.Reading | None,
    token: str,
    n_reads: int,
    why: str,
) -> None:
    """#2519 (R2): a hash-skipped App whose earlier records cannot be read, or hold no green
    gate of the same release, is gated again in ``post``: its record holds a fresh verdict,
    not a carried one and not a ``hash_skip`` that is not evaluated. Its deploy stays
    hash-skipped in ``operation``."""
    hook_calls, reads, op_rec, post_rec = _hash_skip_train(
        monkeypatch, tmp_path, earlier=earlier, token=token
    )
    assert op_rec.deploy_outcomes == {"truealpha/app": "skipped"}
    assert len(reads) == n_reads
    _assert_gated_again(hook_calls, post_rec, capsys, why)


def test_service_hash_skip_allowed_fails_closed_on_missing_rev_or_empty_before_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2193 review: missing git rev or empty before_tags fails closed; empty GITHUB_REPOSITORY falls back."""
    plan = reconcile.build_plan(
        ["harness/repos.yaml"],
        app_release_tags={"truealpha/app": "v0.3.20"},
    )
    train = reconcile.TrainPlan(
        plan=plan,
        commands=[],
        applied=[],
        slots="staging_gate",
        before="v0.0.0-nonexistent-tag",
    )
    # 0. Empty or zero-SHA train.before fails closed (False, #2485)
    for bad_before in ("", "0" * 40):
        assert (
            reconcile._service_hash_skip_allowed(
                "truealpha/app",
                outcomes={"truealpha/app": "skipped"},
                train=reconcile.TrainPlan(
                    plan=plan,
                    commands=[],
                    applied=[],
                    slots="staging_gate",
                    before=bad_before,
                ),
                after="v9.9.2",
                repo_root=ROOT,
            )
            is False
        )

    # 1. Missing git revision in repo_root -> fail closed (False)
    assert (
        reconcile._service_hash_skip_allowed(
            "truealpha/app",
            outcomes={"truealpha/app": "skipped"},
            train=train,
            after="v0.0.1-nonexistent-tag",
            repo_root=ROOT,
        )
        is False
    )
    assert (
        reconcile._service_hash_skip_allowed(
            "todo_v4_16/app",
            outcomes={"todo_v4_16/app": "skipped"},
            train=train,
            after="v0.0.1-nonexistent-tag",
            repo_root=ROOT,
        )
        is False
    )

    # 2. Existing revisions, but load_app_release_tags returns {} at train.before -> fail closed (False)
    monkeypatch.setattr(reconcile, "_rev_exists", lambda *_a, **_k: True)
    monkeypatch.setattr(reconcile, "load_app_release_tags", lambda *_a, **_k: {})
    assert (
        reconcile._service_hash_skip_allowed(
            "truealpha/app",
            outcomes={"truealpha/app": "skipped"},
            train=train,
            after="v9.9.2",
            repo_root=ROOT,
        )
        is False
    )

    # 3. Empty or whitespace GITHUB_REPOSITORY falls back cleanly to wangzitian0/infra2
    monkeypatch.setenv("GITHUB_REPOSITORY", "   ")
    assert reconcile.default_github_repository() == "wangzitian0/infra2"


def test_canary_never_hash_skips_even_when_manifests_match(monkeypatch) -> None:
    """#2262/#2265: Canary lines always run their Staging gates and never hash-skip."""
    monkeypatch.setattr(reconcile, "_rev_exists", lambda *_a, **_k: True)
    train = reconcile.TrainPlan(
        plan=reconcile.build_plan(["platform/12.alerting/compose.yaml"]),
        commands=[],
        applied=[],
        slots="staging_gate",
        before="v9.9.1",
    )
    assert (
        reconcile._service_hash_skip_allowed(
            "todo_v4_16/app",
            outcomes={"todo_v4_16/app": "skipped"},
            train=train,
            after="v9.9.2",
            repo_root=ROOT,
        )
        is False
    )


def test_staging_post_runs_gate_when_app_pin_advanced_even_if_operation_reported_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2193 guard: if an App release_tag advanced since before, post never hash-skips staging_gate."""
    records = tmp_path / "records"
    records.mkdir()
    writer.write_stage_record(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v9.9.2",
        ref="refs/tags/v9.9.2",
        event="tag",
        run_url=RUN_URL,
        started_at="2026-12-01T00:00:00Z",
        checks=[writer.CheckVerdict("staging:truealpha/app", True)],
        deploy_outcomes={"truealpha/app": "skipped"},
        directory=records,
    )
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v9.9.2")
    monkeypatch.setattr(reconcile, "assert_after_on_main", lambda *_a, **_k: None)
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda _root, rev=None, **_k: (
            {"truealpha/app": "v0.2.9"}
            if rev == "v9.9.1"
            else {"truealpha/app": "v0.3.0"}
        ),
    )
    ran_services: list[str] = []

    def _run_hooks(_plan, applied, *, slot, services=None, **_kw):
        target_svcs = sorted(
            services if services is not None else reconcile.applied_services(applied)
        )
        ran_services.extend(target_svcs)
        return [
            {
                "service": svc,
                "slot": slot,
                "status": "pass",
                "summary": "ok",
                "version_ref": "v0.3.0",
                "duration_seconds": 2.0,
            }
            for svc in target_svcs
        ]

    monkeypatch.setattr(reconcile, "run_post_deploy_app_hooks", _run_hooks)
    assert (
        reconcile.main(
            [
                "--phase",
                "post",
                "--before",
                "v9.9.1",
                "--after",
                "v9.9.2",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
        == 0
    )
    assert "truealpha/app" in ran_services
    post_rec = StageRecord.from_dict(
        json.loads(next(records.glob("*-post-*.json")).read_text(encoding="utf-8"))
    )
    assert any(c.name == "truealpha/app:staging_gate" for c in post_rec.checks)


def test_the_proof_scan_and_staging_gates_verdict_with_hash_skip() -> None:
    """#2193: staging_gates_verdict scopes <service>:hash_skip to [<version_ref>] (and subject for platform/todo),
    and the proof scan reads past hash_skip tags to an older platform/todo:staging_gate."""
    # 1a. Stale App version_ref in hash_skip detail must NOT satisfy a newer App release
    stale_app_record = {
        "subject": "tag:v3.2.104",
        "checks": [
            {
                "name": "truealpha/app:hash_skip",
                "ok": True,
                "detail": f"[v0.3.19] {reconcile.HASH_SKIP_DETAIL}",
                "seconds": 0.0,
            }
        ],
    }
    ok_stale, detail_stale = stage_records.staging_gates_verdict(
        [stale_app_record], {"truealpha/app": "v0.3.20"}
    )
    assert (
        ok_stale is False
        and "missing staging_gate for truealpha/app@v0.3.20" in detail_stale
    )

    # 1b. Matching App version_ref in hash_skip detail passes
    matching_app_record = {
        "subject": "tag:v3.2.105",
        "checks": [
            {
                "name": "truealpha/app:hash_skip",
                "ok": True,
                "detail": f"[v0.3.20] {reconcile.HASH_SKIP_DETAIL}",
                "seconds": 0.0,
            }
        ],
    }
    ok_match, detail_match = stage_records.staging_gates_verdict(
        [stale_app_record, matching_app_record], {"truealpha/app": "v0.3.20"}
    )
    assert ok_match is True and "truealpha/app@v0.3.20" in detail_match

    # 1c. #2485: changed_gates refuses hash_skip for changed versions and allows unchanged ones
    ok_changed_skip, detail_changed_skip = stage_records.staging_gates_verdict(
        [matching_app_record],
        {"truealpha/app": "v0.3.20"},
        changed_gates={"truealpha/app"},
    )
    assert (
        ok_changed_skip is False
        and "missing staging_gate for truealpha/app@v0.3.20" in detail_changed_skip
    )
    real_gate_record = {
        "subject": "tag:v3.2.105",
        "checks": [
            {
                "name": "truealpha/app:staging_gate",
                "ok": True,
                "detail": "[v0.3.20] gate ok",
                "seconds": 5.0,
            }
        ],
    }
    ok_changed_real, _ = stage_records.staging_gates_verdict(
        [matching_app_record, real_gate_record],
        {"truealpha/app": "v0.3.20"},
        changed_gates={"truealpha/app"},
    )
    assert ok_changed_real is True

    # Canary line changed vs unchanged: changed line rejects hash_skip, unchanged line accepts it.
    canary_mixed_record = {
        "subject": "tag:v3.2.106",
        "checks": [
            {
                "name": "todo_v4_16/app:hash_skip",
                "ok": True,
                "detail": "[v4.16.6] skipped",
                "seconds": 0.0,
            },
            {
                "name": "todo_v4_17/app:hash_skip",
                "ok": True,
                "detail": "[v4.17.1] skipped",
                "seconds": 0.0,
            },
        ],
    }
    canary_req = {
        "todo_v4_16/app:staging_gate#4.16.6": "v4.16.6",
        "todo_v4_17/app:staging_gate#4.17.1": "v4.17.1",
    }
    ok_canary_skip, detail_canary_skip = stage_records.staging_gates_verdict(
        [canary_mixed_record],
        canary_req,
        changed_gates={"todo_v4_16/app:staging_gate#4.16.6"},
    )
    assert (
        ok_canary_skip is False
        and "missing staging_gate for todo_v4_16/app#4.16.6@v4.16.6"
        in detail_canary_skip
    )
    ok_canary_unchanged, _ = stage_records.staging_gates_verdict(
        [canary_mixed_record],
        canary_req,
        changed_gates=set(),
    )
    assert ok_canary_unchanged is True

    # 2. The proof scan reads past the hash_skip of v3.2.100 to the gate of v3.2.98
    gh = FakeGitHub()
    gh.add(
        {
            **_record(subject="tag:v3.2.98", run=98),
            "units": ["infra:todo_v4_16/app"],
            "checks": [
                {
                    "name": "todo_v4_16/app:staging_gate#4.16.2",
                    "ok": True,
                    "detail": "[v4.16.2] ok",
                    "seconds": 12.0,
                }
            ],
        },
        run=98,
        created="2026-12-01T01:00:00Z",
    )
    gh.add(
        {
            **_record(subject="tag:v3.2.100", run=100),
            "units": ["infra:todo_v4_16/app"],
            "checks": [
                {
                    "name": "todo_v4_16/app:hash_skip",
                    "ok": True,
                    "detail": f"[v4.16.2] {reconcile.HASH_SKIP_DETAIL}",
                    "seconds": 0.0,
                }
            ],
        },
        run=100,
        created="2026-12-01T02:00:00Z",
    )
    from common.deploy.canary_lines import sdk_pin_verdicts

    found = sdk_pin_verdicts(
        ["4.16.2"],
        stage_records.canary_proof_records("o/r", "tok", ["v3.2.100", "v3.2.98"], gh),
        _lines(),
    )
    assert found["4.16.2"][0] is True, found


def test_check_post_caches_counts_a_hash_skipped_app_that_may_run_its_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """#2193, #2519: --check-post-caches prints true when an App may run its gate. A
    hash-skipped App runs it when it has no green gate to carry, which ``post`` decides
    from the records, so the caches stay on for it."""
    records = tmp_path / "records"
    records.mkdir()
    monkeypatch.setenv("STAGE_RECORD_DIR", str(records))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v9.9.2")
    monkeypatch.setattr(reconcile, "assert_release_ref", lambda *_a, **_k: None)
    monkeypatch.setattr(reconcile, "_rev_exists", lambda *_a, **_k: True)
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda _root, rev=None, **_k: {"truealpha/app": "v0.3.41"},
    )
    monkeypatch.setattr(
        reconcile,
        "build_plan",
        lambda *_a, **_k: reconcile.ReconcilePlan(
            changed_files=["harness/repos.yaml"],
            selected={"truealpha/app": "test"},
            ignored={},
            dropped=[],
            staging_services=["truealpha/app"],
            prod_services=["truealpha/app"],
            not_yet_in_production=[],
            app_release_tags={"truealpha/app": "v0.3.41"},
        ),
    )

    # 1. No operation StageRecord -> fail open (true)
    assert (
        reconcile.main(
            [
                "--check-post-caches",
                "--before",
                "v9.9.1",
                "--after",
                "v9.9.2",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "true"

    # 2. All truealpha services hash-skipped, pin unchanged -> true: the App may run its gate
    writer.write_stage_record(
        env="staging.release_validation",
        phase="operation",
        subject="tag:v9.9.2",
        ref="refs/tags/v9.9.2",
        event="tag",
        run_url=RUN_URL,
        started_at="2026-12-01T00:00:00Z",
        checks=[writer.CheckVerdict("staging:truealpha/app", True)],
        deploy_outcomes={
            "truealpha/app": "skipped",
            "truealpha/data_engine": "skipped",
        },
        directory=records,
    )
    assert (
        reconcile.main(
            [
                "--check-post-caches",
                "--before",
                "v9.9.1",
                "--after",
                "v9.9.2",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "true"

    # 3. Pin advanced since before -> true even if operation StageRecord said skipped
    monkeypatch.setattr(
        reconcile,
        "load_app_release_tags",
        lambda _root, rev=None, **_k: (
            {"truealpha/app": "v0.3.40"}
            if rev == "v9.9.1"
            else {"truealpha/app": "v0.3.41"}
        ),
    )
    assert (
        reconcile.main(
            [
                "--check-post-caches",
                "--before",
                "v9.9.1",
                "--after",
                "v9.9.2",
                "--env",
                "staging",
                "--changed-file",
                "harness/repos.yaml",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "true"


def test_read_preview_ancestor_record_reads_only_the_record_of_the_commit() -> None:
    """The verdict of a commit comes from its own record, never from a later commit.

    Replay of 2026-12-16: a release commit S had no record, its descendant T1 had a failed
    one, and two Staging trains refused S "via descendant". S has no verdict in that state."""
    from common.tests.test_stage_records import FakeGitHub, _record

    s_sha = "1" * 40
    t1_sha = "2" * 40
    t2_sha = "3" * 40
    gh = FakeGitHub()
    artifact_calls: list[str] = []
    app_compare_status = "ahead"

    def opener(request, timeout=0):
        url = request.full_url
        if "/repos/wangzitian0/finance_report/compare/" in url:
            if app_compare_status != "ahead":
                return _Raw(
                    json.dumps(
                        {
                            "status": app_compare_status,
                            "merge_base_commit": {"sha": "9" * 40},
                            "commits": [],
                        }
                    ).encode()
                )
            base_sha = url.rsplit("/compare/", 1)[1].split("...", 1)[0]
            commits = (
                [{"sha": t1_sha}, {"sha": t2_sha}]
                if base_sha == s_sha
                else [{"sha": t2_sha}]
            )
            return _Raw(
                json.dumps(
                    {
                        "status": "ahead",
                        "merge_base_commit": {"sha": base_sha},
                        "commits": commits,
                    }
                ).encode()
            )
        if "/repos/o/r/actions/artifacts" in url:
            artifact_calls.append(url)
        return gh(request, timeout=timeout)

    def _preview_rec(sha: str, *, run: int, ok: bool) -> dict:
        rec = _record(
            env="preview.runtime", phase="post", subject=f"sha:{sha}", run=run
        )
        rec["ref"] = "refs/heads/main"
        rec["event"] = "dispatch"
        rec["units"] = [f"app:finance_report@{sha}"]
        rec["checks"] = [
            {"name": "deploy", "ok": True},
            {"name": "preview_gate", "ok": ok},
            {"name": "teardown", "ok": True},
        ]
        return rec

    def read(sha: str, cache: list[dict] | None = None):
        return stage_records.read_preview_ancestor_record(
            "o/r",
            "wangzitian0/finance_report",
            sha,
            "tok",
            artifacts_cache=cache,
            opener=opener,
        )

    def add(sha: str, *, run: int, ok: bool, created: str) -> None:
        gh.add(
            _preview_rec(sha, run=run, ok=ok),
            run=run,
            path=".github/workflows/deploy.yml",
            event="workflow_dispatch",
            head_branch="main",
            head_sha="a" * 40,
            created=created,
        )

    # 1. S has no record and T1 failed: S has no verdict. The failure of T1 is not named.
    add(t1_sha, run=101, ok=False, created="2026-12-16T11:41:49Z")
    cache: list[dict] = []
    unjudged = read(s_sha, cache)
    assert unjudged.exit_code == stage_records.EXIT_REFUSED
    assert "no record that counts" in unjudged.detail
    assert "failed check" not in unjudged.detail and t1_sha[:12] not in unjudged.detail
    # One listing, then one read by the name of S.
    assert len(artifact_calls) == 2

    # T1 is still judged by its own record, from the cached listing.
    direct = read(t1_sha, cache)
    assert direct.exit_code == stage_records.EXIT_REFUSED
    assert "failed check preview_gate" in direct.detail
    assert len(artifact_calls) == 2

    # 2. S has no record and T1 passed (a newer record): a passing descendant does not pass S.
    add(t1_sha, run=102, ok=True, created="2026-12-16T12:41:49Z")
    assert read(t1_sha).ok
    still_unjudged = read(s_sha)
    assert still_unjudged.exit_code == stage_records.EXIT_REFUSED
    assert "no record that counts" in still_unjudged.detail

    # 3. S failed: refused by its own record, whatever T1 says.
    add(s_sha, run=100, ok=False, created="2026-12-16T12:50:00Z")
    refused = read(s_sha)
    assert refused.exit_code == stage_records.EXIT_REFUSED
    assert "failed check preview_gate" in refused.detail

    # 4. S passed (a newer record) and T2 failed: S passes by its own record.
    add(s_sha, run=103, ok=True, created="2026-12-16T13:00:00Z")
    add(t2_sha, run=104, ok=False, created="2026-12-16T13:10:00Z")
    passed = read(s_sha)
    assert passed.exit_code == stage_records.EXIT_PASS
    assert passed.record is not None and passed.record["subject"] == f"sha:{s_sha}"

    # 4b. The own record of S lies outside the listing that the caller holds (a cache that
    # holds only the failed record of T2): the record is read by name, and T2 does not decide
    # for S.
    stale = [
        a
        for a in gh.artifacts
        if a["name"] == f"stage-preview.runtime-post-sha-{t2_sha}"
    ]
    assert stale, "the failed record of T2 is in the listing"
    by_name_only = read(s_sha, list(stale))
    assert by_name_only.exit_code == stage_records.EXIT_PASS
    assert by_name_only.record is not None
    assert by_name_only.record["subject"] == f"sha:{s_sha}"

    # 5. Off-main commit (diverged) is refused without touching artifacts
    app_compare_status = "diverged"
    off_main = stage_records.read_preview_ancestor_record(
        "o/r",
        "wangzitian0/finance_report",
        s_sha,
        "tok",
        opener=opener,
    )
    assert off_main.exit_code == stage_records.EXIT_REFUSED
    assert "not an ancestor" in off_main.detail
