"""Infra-009: unified deploy front door (deploy_v2) — the (type × version_ref) matrix.

Tests routing / form-gating / image_ref threading / gates / data-lane red lines. The
network resolvers (resolve_image_ref / resolve_to_sha) and the backends
(common.deploy.preview.up, common.deploy.promote.deploy) are monkeypatched, so NO git/Dokploy/HTTP
call happens — classify_ref stays real, so form validation is exercised for real.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import json
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import pytest

import common.deploy.v2 as dv2
from common.deploy import preflight as _preflight
from common.deploy.iac_runner_client import (
    RunnerLostDeploymentError,
    status_poll_attempts,
    status_poll_delays,
)
from common.deploy.steps.preview_slot import (
    PreviewSlotDeps as PreviewDeps,
    PreviewSlotOptions as PreviewOptions,
)
from common.deploy.v2 import (
    DeployDeps,
    DeployOptions,
    DeployV2Result,
    assert_iac_ref_on_main,
    deploy_v2,
    enforce_data_lane_red_lines,
    resolve_data_lane,
)
from common.deploy.git_refs import ResolvedRef, classify_ref

SHA_CODE = "c" * 40
SHA_IAC = "d" * 40


@pytest.fixture(autouse=True)
def _stub_iac_on_main_guard(monkeypatch):
    # The #465 / #1500 on-main and train guards call GitHub's compare API or read harness/repos.yaml.
    # Stub them module-wide so routing tests (app and platform) never network; each guard's
    # own behavior is covered by dedicated unit tests below, which call the real imported
    # functions directly (local names unaffected by this monkeypatch on dv2 module attributes).
    monkeypatch.setattr(dv2, "assert_iac_ref_on_main", lambda *a, **k: None)
    monkeypatch.setattr(dv2, "assert_app_version_ref_on_main", lambda *a, **k: None)
    monkeypatch.setattr(
        dv2, "assert_app_version_ref_matches_train", lambda *a, **k: None
    )
    monkeypatch.delenv("IAC_WEBHOOK_SECRET", raising=False)


def _fake_resolve_image_ref(ref, **_kw):
    """Resolve like the real one (form via real classify_ref) but with no network.

    A release pulls its tag (image_ref == the tag); code pulls the short sha. A bare sha
    passes through as-is (mirrors resolve_to_sha — short shas are NOT expanded), so the
    front door's full-sha guard (CF4) is exercised for real.
    """
    form = classify_ref(ref)
    if form == "tag":
        return ResolvedRef(sha=SHA_CODE, image_ref=ref.strip(), form=form)
    if form == "sha":
        s = ref.strip().lower()
        return ResolvedRef(sha=s, image_ref=s[:7], form=form)
    return ResolvedRef(sha=SHA_CODE, image_ref=SHA_CODE[:7], form=form)


@dataclass
class _PreviewResult:
    alias: str
    compose_id: str
    sha: str
    url: str
    healthy: bool | None


@dataclass
class _Plan:
    env: str
    sha: str
    compose_id: str
    data: str
    env_vars: dict
    rollback_class: str | None = None


@pytest.fixture
def calls(monkeypatch):
    """Record backend invocations + stub the resolvers — no git, no Dokploy."""
    rec = {"preview": None, "fixed": None, "image_waits": []}

    def fake_up(kind, value, *, code, options=None, deps=None):
        flat = {
            "kind": kind,
            "value": value,
            "code": code,
            **(asdict(options) if options else {}),
            **(asdict(deps) if deps else {}),
        }
        rec["preview"] = flat
        alias = "main" if kind == "main" else f"{kind}-{value}"
        return _PreviewResult(
            alias=alias,
            compose_id="cmp-preview",
            sha=code,
            url=f"https://report-x.{flat['domain']}",
            healthy=True,
        )

    def fake_deploy(env, code, *, options=None, deps=None):
        rec["fixed"] = {
            "env": env,
            "code": code,
            **(asdict(options) if options else {}),
            **(asdict(deps) if deps else {}),
        }
        return _Plan(env=env, sha=code, compose_id=f"cmp-{env}", data="x", env_vars={})

    def fake_wait(spec, image_ref, **kw):
        rec["image_waits"].append(
            {
                "service": spec.key,
                "repositories": spec.image_repositories,
                "image_ref": image_ref,
                **kw,
            }
        )

    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_preview_up",
        classmethod(lambda cls, *a, **kw: fake_up(*a, **kw)),
    )
    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_fixed",
        classmethod(lambda cls, *a, **kw: fake_deploy(*a, **kw)),
    )
    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", fake_wait)
    monkeypatch.setattr(dv2, "resolve_image_ref", _fake_resolve_image_ref)
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    monkeypatch.setattr(dv2, "verify_app_manifests", lambda *a, **kw: {})
    return rec


def _deploy(
    *,
    service: str = "finance_report/app",
    deploy_type: str = "staging",
    version_ref="",
    iac_ref: str | None = None,
    options: DeployOptions | None = None,
    deps: DeployDeps | None = None,
):
    effective_iac = (
        iac_ref
        if iac_ref is not None
        else ("v0.0.0" if deploy_type in ("staging", "prod") else "main")
    )
    effective_deps = (
        deps if deps is not None else DeployDeps(client=object(), domain="zitian.party")
    )
    return deploy_v2(
        service=service,
        deploy_type=deploy_type,
        version_ref=version_ref,
        iac_ref=effective_iac,
        options=options,
        deps=effective_deps,
    )


@pytest.mark.parametrize(
    ("template", "deploy_type", "verified"),
    [
        (None, "staging", True),
        # An empty value is no template: it does not stand for a verification (#2519 G7).
        ("", "staging", True),
        ("", "prod", True),
        ("Sy0x", "staging", False),
        ("Sy0x", "prod", False),
    ],
)
def test_the_manifests_are_verified_unless_a_caller_passed_the_verified_template(
    monkeypatch, calls, template, deploy_type, verified
):
    """The variable is set to the rendered template by the process that verified the manifests,
    for the nested call. An external empty string skipped the verification before."""
    seen: list[str] = []
    monkeypatch.setattr(
        dv2, "verify_app_manifests", lambda *a, **kw: seen.append("verify") or {}
    )
    if template is None:
        monkeypatch.delenv("VAULT_SECRETS_TEMPLATE", raising=False)
    else:
        monkeypatch.setenv("VAULT_SECRETS_TEMPLATE", template)

    _deploy(
        deploy_type=deploy_type,
        version_ref="v0.0.3",
        options=DeployOptions(
            verify_manifests=True, staging_validated=True, code_reviewed=True
        ),
    )

    assert (seen == ["verify"]) is verified


# --- per-service source repo resolution (truealpha's first-ever v0.0.3 staging deploy
# resolved its tag against finance_report's repo — the sole hardcoded default — colliding
# with finance_report's own unrelated, ancient v0.0.3 tag) ------------------


def test_repo_for_service_maps_known_services():
    assert dv2._repo_for_service("finance_report/app") == dv2._APP_REPO
    assert (
        dv2._repo_for_service("truealpha/app")
        == "https://github.com/wangzitian0/truealpha.git"
    )


def test_repo_for_service_falls_back_to_app_repo_for_unknown_service():
    assert dv2._repo_for_service("some/unregistered-service") == dv2._APP_REPO


@pytest.mark.parametrize(
    ("service", "repo", "expected_repo"),
    [
        ("truealpha/app", None, "https://github.com/wangzitian0/truealpha.git"),
        (
            "finance_report/app",
            "https://example.invalid/other.git",
            "https://example.invalid/other.git",
        ),
    ],
)
def test_deploy_version_ref_repo_resolution(
    monkeypatch, calls, service, repo, expected_repo
):
    seen_repos = []

    def recording_resolve_image_ref(ref, **kw):
        seen_repos.append(kw.get("repo"))
        return _fake_resolve_image_ref(ref, **kw)

    monkeypatch.setattr(dv2, "resolve_image_ref", recording_resolve_image_ref)
    _deploy(
        service=service,
        deploy_type="staging",
        version_ref="v0.0.3",
        deps=DeployDeps(client=object(), domain="zitian.party", repo=repo),
    )
    assert seen_repos == [expected_repo]


# --- #465: app→infra on-main compatibility guard (assert_iac_ref_on_main) ---


class _CmpResp:
    def __init__(self, status, code=200, headers=None, text=""):
        self._status = status
        self.status_code = code
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "err",
                request=httpx.Request("GET", "http://x"),
                response=httpx.Response(self.status_code),
            )

    def json(self):
        return {"status": self._status}


def _cmp_transport(status, code=200):
    def transport(url, **_kw):
        return _CmpResp(status, code)

    return transport


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_iac_ref_on_main_accepts_reachable(status):
    # tag reachable from infra2 main -> ok (no raise)
    assert_iac_ref_on_main("v1.2.3", "prod", token="", transport=_cmp_transport(status))


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_iac_ref_off_main_refused(status):
    with pytest.raises(ValueError, match="not on infra2 main"):
        assert_iac_ref_on_main(
            "v1.2.3", "prod", token="", transport=_cmp_transport(status)
        )


def test_iac_ref_on_main_exempt_for_preview():
    # preview/canary clone live refs -> the API is never called
    called = []

    def transport(url, **_kw):
        called.append(url)
        return _CmpResp("behind")

    assert_iac_ref_on_main("main", "preview/branch", token="", transport=transport)
    assert called == []


def test_iac_ref_on_main_fail_closed_on_api_error(empty_checkout):
    # a transport/API failure with no local proof must raise (fail-closed), not let an
    # unverified ref through; the API error stays reachable as the exception cause
    with pytest.raises(RuntimeError, match="compare API failed.*local git") as raised:
        assert_iac_ref_on_main(
            "v1.2.3",
            "prod",
            token="",
            transport=_cmp_transport("behind", code=502),
            sleep=lambda _s: None,
        )
    assert isinstance(raised.value.__cause__, httpx.HTTPStatusError)


def test_iac_ref_on_main_sends_the_workflow_token(monkeypatch):
    """2026-09-07: two prod promotes died on `403 rate limit exceeded` from the compare API
    because deploy.yml never exported GITHUB_TOKEN, so the call was anonymous (60/hour per
    runner IP). The token from the environment must reach the request (#635)."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test")
    seen = []

    def transport(url, headers, **_kw):
        seen.append(headers.get("Authorization"))
        return _CmpResp("behind")

    assert_iac_ref_on_main("v1.2.3", "prod", transport=transport)
    assert seen == ["Bearer ghs_test"]


def test_iac_ref_on_main_waits_out_a_short_rate_limit_then_succeeds():
    answers = [
        _CmpResp(
            "",
            code=403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1005"},
        ),
        _CmpResp("behind"),
    ]
    slept = []
    assert_iac_ref_on_main(
        "v1.2.3",
        "prod",
        token="t",
        transport=lambda url, **_kw: answers.pop(0),
        sleep=slept.append,
        now=lambda: 1000.0,
    )
    assert slept == [5.0] and answers == []


def test_iac_ref_on_main_fails_closed_and_names_the_missing_token_when_anonymous(
    empty_checkout,
):
    # an anonymous budget resets on the hour: far beyond what a deploy should block on
    resp = _CmpResp(
        "",
        code=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4600"},
        text="API rate limit exceeded",
    )
    slept = []
    with pytest.raises(RuntimeError, match="UNAUTHENTICATED.*GITHUB_TOKEN"):
        assert_iac_ref_on_main(
            "v1.2.3",
            "prod",
            token="",
            transport=lambda url, **_kw: resp,
            sleep=slept.append,
            now=lambda: 1000.0,
        )
    assert slept == []


def test_iac_ref_on_main_gives_up_after_bounded_attempts(empty_checkout):
    resp = _CmpResp("", code=429, headers={"Retry-After": "2"})
    slept = []
    with pytest.raises(RuntimeError, match="budget is spent"):
        assert_iac_ref_on_main(
            "v1.2.3",
            "prod",
            token="t",
            transport=lambda url, **_kw: resp,
            sleep=slept.append,
            now=lambda: 0.0,
        )
    assert slept == [2.0, 2.0]


# --- #616 item 3: local-git fallback when the compare API cannot answer ---------------
#
# These tests use REAL git (no fake runner): the property under test is what git itself
# says about a full clone, a shallow clone and an empty checkout.

_GIT_IDENTITY = [
    "-c",
    "user.name=test",
    "-c",
    "user.email=test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
]


def _git(cwd, *args):
    subprocess.run(
        ["git", *_GIT_IDENTITY, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit(cwd, name):
    (cwd / name).write_text(name)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", name)


@pytest.fixture
def empty_checkout(tmp_path, monkeypatch):
    """A git repo with no commits: local git cannot answer for any ref."""
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    monkeypatch.setattr(_preflight, "REPO_ROOT", repo)
    return repo


@pytest.fixture
def infra2_origin(tmp_path):
    """Origin history: v1.0.0 -> c2 -> c3 (main); side branch c4 carries off-main v9.9.9."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "c1")
    _git(origin, "tag", "v1.0.0")
    _commit(origin, "c2")
    _commit(origin, "c3")
    _git(origin, "checkout", "-q", "-b", "side")
    _commit(origin, "c4")
    _git(origin, "tag", "v9.9.9")
    _git(origin, "checkout", "-q", "main")
    return origin


@pytest.fixture
def full_clone(infra2_origin, tmp_path, monkeypatch):
    clone = tmp_path / "full"
    _git(tmp_path, "clone", "-q", f"file://{infra2_origin}", str(clone))
    monkeypatch.setattr(_preflight, "REPO_ROOT", clone)
    return clone


@pytest.fixture
def shallow_clone(infra2_origin, tmp_path, monkeypatch):
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{infra2_origin}", str(clone))
    monkeypatch.setattr(_preflight, "REPO_ROOT", clone)
    return clone


def test_iac_ref_on_main_local_git_proves_ancestry_when_the_api_errors(full_clone):
    """Case (a): the compare API answers 502 and the full clone proves v1.0.0 is an
    ancestor of origin/main, so the guard passes (#616 item 3)."""
    assert_iac_ref_on_main(
        "v1.0.0",
        "prod",
        token="",
        transport=_cmp_transport("behind", code=502),
        sleep=lambda _s: None,
    )


def test_iac_ref_on_main_local_git_proves_ancestry_when_the_transport_raises(
    full_clone,
):
    def transport(url, **_kw):
        raise httpx.ConnectError("network down")

    assert_iac_ref_on_main(
        "v1.0.0",
        "staging",
        token="",
        transport=transport,
        sleep=lambda _s: None,
    )


def test_iac_ref_on_main_refused_when_api_errors_and_local_git_says_not_ancestor(
    full_clone,
):
    """Case (b): v9.9.9 exists locally but sits only on the side branch."""
    with pytest.raises(
        RuntimeError, match="compare API failed.*local git.*not reachable"
    ):
        assert_iac_ref_on_main(
            "v9.9.9",
            "prod",
            token="",
            transport=_cmp_transport("behind", code=502),
            sleep=lambda _s: None,
        )


def test_iac_ref_on_main_refused_when_api_errors_and_the_commit_is_missing_locally(
    full_clone,
):
    """Case (c): a tag that is absent locally cannot be proven, so it is refused."""
    with pytest.raises(
        RuntimeError, match="compare API failed.*local git.*cannot resolve"
    ):
        assert_iac_ref_on_main(
            "v7.7.7",
            "prod",
            token="",
            transport=_cmp_transport("behind", code=502),
            sleep=lambda _s: None,
        )


def test_iac_ref_on_main_shallow_clone_is_not_trusted_by_accident(shallow_clone):
    """Case (c): the depth-1 clone has origin/main but not the v1.0.0 commit. The answer
    must be a refusal that names both failures, never a silent pass."""
    local_tags = subprocess.run(
        ["git", "tag", "--list"], cwd=shallow_clone, capture_output=True, text=True
    ).stdout.split()
    assert "v1.0.0" not in local_tags  # the fixture really lacks the commit
    with pytest.raises(RuntimeError) as raised:
        assert_iac_ref_on_main(
            "v1.0.0",
            "prod",
            token="",
            transport=_cmp_transport("behind", code=502),
            sleep=lambda _s: None,
        )
    message = str(raised.value)
    assert "compare API failed" in message
    assert "local git" in message
    assert "cannot resolve 'v1.0.0'" in message


def test_iac_ref_on_main_refused_when_origin_main_is_missing_locally(empty_checkout):
    with pytest.raises(RuntimeError, match="compare API failed.*local git"):
        assert_iac_ref_on_main(
            "v1.0.0",
            "prod",
            token="",
            transport=_cmp_transport("behind", code=502),
            sleep=lambda _s: None,
        )


def test_iac_ref_on_main_api_verdict_stays_authoritative_over_local_git(full_clone):
    """Case (d): the API answered `ahead`, so local git (which would pass v1.0.0) is not
    consulted to overturn it."""
    with pytest.raises(ValueError, match="not on infra2 main"):
        assert_iac_ref_on_main(
            "v1.0.0", "prod", token="", transport=_cmp_transport("ahead")
        )


def test_iac_ref_on_main_local_git_covers_an_exhausted_rate_limit(full_clone):
    resp = _CmpResp("", code=429, headers={"Retry-After": "2"})
    slept = []
    assert_iac_ref_on_main(
        "v1.0.0",
        "prod",
        token="t",
        transport=lambda url, **_kw: resp,
        sleep=slept.append,
        now=lambda: 0.0,
    )
    assert slept == [2.0, 2.0]


def test_iac_ref_on_main_does_not_touch_local_git_when_the_api_answers(
    tmp_path, monkeypatch
):
    # REPO_ROOT points at a directory that does not exist: any git call would fail loudly
    monkeypatch.setattr(dv2, "REPO_ROOT", tmp_path / "missing", raising=False)
    assert_iac_ref_on_main(
        "v1.0.0", "prod", token="", transport=_cmp_transport("behind")
    )


# --- prod: release-only, pulls the TAG (the headline deliverable) ----------


def test_prod_tag_routes_fixed_and_pulls_the_tag_not_the_sha(calls):
    res = _deploy(
        deploy_type="prod",
        version_ref="v1.2.3",
        options=DeployOptions(staging_validated=True, code_reviewed=True),
    )
    assert res.backend == "sync-pipeline"
    # truealpha#447: iac_ref must reach the fixed-compose backend as a re-assertable
    # branch/tag, not just get recorded on the target — this is what the backend passes
    # to update_compose(..., branch=...) so the compose's OWN git source stays current.
    assert calls["fixed"]["branch"] == "v0.0.0"  # _deploy's default fixed-env iac_ref
    assert calls["fixed"]["env"] == "prod"
    assert calls["fixed"]["code"] == SHA_CODE  # identity is the commit
    # the WHOLE point: prod pulls the retained tag, not the pruned short sha
    assert calls["fixed"]["image_ref"] == "v1.2.3"
    assert res.detail["image_ref"] == "v1.2.3"
    assert calls["preview"] is None


@pytest.mark.parametrize("bad", ["main", "deadbeef", "c" * 40, "release/0.1"])
def test_prod_rejects_non_tag_version_ref_fail_closed(calls, bad):
    # prod accepts a release TAG only; a code ref (or the retired release-branch form)
    # fails closed before any backend. release/0.1 is now an unrecognized ref entirely.
    with pytest.raises(ValueError, match="does not accept|unrecognized"):
        _deploy(
            deploy_type="prod",
            version_ref=bad,
            options=DeployOptions(staging_validated=True, code_reviewed=True),
        )
    assert calls["fixed"] is None  # fails before any backend


# --- staging: mirrors prod — release TAG only (promote-not-rebuild) --------


def test_staging_accepts_tag_and_pulls_it(calls):
    res = _deploy(deploy_type="staging", version_ref="v1.2.3")
    assert res.backend == "sync-pipeline"
    assert calls["fixed"]["env"] == "staging"
    assert calls["fixed"]["image_ref"] == "v1.2.3"
    assert calls["image_waits"][-1]["image_ref"] == "v1.2.3"


# --- #698 / Infra-022 T3.2: promote.deploy()'s ROLLBACK_CLASS must reach deploy_v2's --
# own detail, not be computed by the schema gate and silently discarded ----------------


def test_deploy_v2_carries_rollback_class_into_detail(monkeypatch, calls):
    """The pre-deploy schema gate's ROLLBACK_CLASS (infra2_sdk.runtime.schema_check.
    classify_rollback, parsed by common.deploy.schema_gate.run_schema_gate) must land in
    deploy_v2's own JSON result -- the thing an operator and the GitHub Actions step
    summary actually see -- not just get computed inside promote.deploy() and dropped."""

    def fake_deploy_with_rollback_class(env, code, **kw):
        return _Plan(
            env=env,
            sha=code,
            compose_id=f"cmp-{env}",
            data="x",
            env_vars={},
            rollback_class="C",
        )

    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_fixed",
        classmethod(lambda cls, *a, **kw: fake_deploy_with_rollback_class(*a, **kw)),
    )
    res = _deploy(deploy_type="staging", version_ref="v1.2.3")
    assert res.detail["rollback_class"] == "C"


def test_deploy_v2_rollback_class_is_none_when_the_gate_never_ran(calls):
    """A service the schema gate doesn't apply to (or a fixture that never wires
    rollback_class) must report None explicitly -- not omit the key, and not fabricate
    a class deploy_v2 itself has no basis for."""
    res = _deploy(deploy_type="staging", version_ref="v1.2.3")
    assert "rollback_class" in res.detail
    assert res.detail["rollback_class"] is None


@pytest.mark.parametrize("bad", ["main", "c" * 40, "release/0.1"])
def test_staging_rejects_code_forms_fail_closed(calls, bad):
    with pytest.raises(ValueError, match="does not accept|unrecognized"):
        _deploy(deploy_type="staging", version_ref=bad)
    assert calls["fixed"] is None


# --- preview slots: main / pr / commit / tag ------------------------------


def test_preview_branch(calls):
    res = _deploy(deploy_type="preview/branch", version_ref="main")
    assert res.backend == "sync-pipeline"
    assert res.target.sub_domain == "report-branch-main"
    assert calls["preview"]["kind"] == "branch" and calls["preview"]["value"] == "main"
    assert calls["preview"]["image_ref"] == SHA_CODE[:7]
    assert calls["image_waits"][-1]["repositories"] == (
        "ghcr.io/wangzitian0/finance_report-backend",
        "ghcr.io/wangzitian0/finance_report-frontend",
    )


SHA_MAIN_COMMIT = "a" * 40


@pytest.mark.parametrize("deploy_type", ["preview", "preview/branch"])
def test_preview_deploys_a_commit_of_app_main_into_the_main_slot(
    calls, monkeypatch, deploy_type
):
    """#2321: a Preview takes one App main commit; it shares slot branch-main with main."""
    checked = []
    monkeypatch.setattr(
        dv2,
        "assert_app_version_ref_on_main",
        lambda ref, deploy_type, **kw: checked.append(
            (ref, deploy_type, kw["service"])
        ),
    )
    res = _deploy(deploy_type=deploy_type, version_ref=SHA_MAIN_COMMIT)
    assert res.target.sub_domain == "report-branch-main"
    assert (calls["preview"]["kind"], calls["preview"]["value"]) == ("branch", "main")
    assert calls["preview"]["code"] == SHA_MAIN_COMMIT
    assert calls["image_waits"][-1]["image_ref"] == SHA_MAIN_COMMIT[:7]
    assert checked == [(SHA_MAIN_COMMIT, "preview/branch", "finance_report/app")]


def test_preview_refuses_a_commit_off_app_main_before_side_effects(calls, monkeypatch):
    def off_main(ref, deploy_type, **kw):
        raise ValueError(
            f"version_ref {ref!r} is not on wangzitian0/finance_report main"
        )

    monkeypatch.setattr(dv2, "assert_app_version_ref_on_main", off_main)
    with pytest.raises(ValueError, match="is not on wangzitian0/finance_report main"):
        _deploy(deploy_type="preview", version_ref=SHA_MAIN_COMMIT)
    assert calls["preview"] is None
    assert calls["image_waits"] == []


def test_platform_preview_refuses_a_commit_sha(calls, monkeypatch):
    from common.deploy import env_config

    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        "platform/alerting",
        env_config.PreviewServiceConfig(
            project="platform",
            slug_prefix="platform-alerting-preview",
            compose_path="platform/12.alerting/compose.yaml",
            db_name="",
            base_subdomain="alerting",
        ),
    )
    with pytest.raises(ValueError, match="deploys its iac_ref"):
        _deploy(
            service="platform/alerting",
            deploy_type="preview",
            version_ref=SHA_MAIN_COMMIT,
        )
    assert calls["preview"] is None


def test_preview_branch_expected_sha_allows_matching_main(calls):
    res = _deploy(
        deploy_type="preview/branch",
        version_ref="main",
        options=DeployOptions(expected_sha=SHA_CODE),
    )

    assert res.target.code_version == SHA_CODE
    assert calls["preview"]["code"] == SHA_CODE


def test_preview_branch_expected_sha_rejects_mismatch_before_side_effect(calls):
    with pytest.raises(ValueError, match="not expected sha"):
        _deploy(
            deploy_type="preview/branch",
            version_ref="main",
            options=DeployOptions(expected_sha="e" * 40),
        )

    assert calls["preview"] is None
    assert calls["image_waits"] == []


@pytest.mark.parametrize(
    ("deploy_type", "version_ref"),
    [("preview/branch", "main"), ("staging", "v1.2.3")],
)
def test_image_readiness_failure_stops_before_side_effects(
    calls, monkeypatch, deploy_type, version_ref
):
    def boom(*_args, **_kw):
        raise RuntimeError("required image artifacts")

    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", boom)

    with pytest.raises(RuntimeError, match="required image artifacts"):
        _deploy(deploy_type=deploy_type, version_ref=version_ref)

    assert calls["preview"] is None and calls["fixed"] is None


def test_preview_branch_defaults_version_ref_to_main(calls):
    # CF2: branch is definitionally a tip — version_ref omitted defaults to main
    res = _deploy(deploy_type="preview/branch", version_ref="")
    assert res.target.sub_domain == "report-branch-main"


@pytest.mark.parametrize("retired_type", ["preview/commit", "preview/tag", "canary"])
def test_retired_preview_and_canary_types_rejected(calls, retired_type):
    # #1500: preview/commit, preview/tag, and canary are retired; only preview and
    # preview/branch remain (#2321).
    with pytest.raises(ValueError, match="unknown deploy type"):
        _deploy(deploy_type=retired_type, version_ref="main")
    assert calls["preview"] is None


# --- iac_ref drives the clone (bare 40-hex SHA rejected in preview) --------


def test_iac_branch_ref_is_cloned_verbatim(calls):
    _deploy(deploy_type="preview/branch", version_ref="main", iac_ref="v1.2.3")
    assert calls["preview"]["branch"] == "v1.2.3"


@pytest.mark.parametrize("preview_type", ["preview", "preview/branch"])
def test_preview_rejects_bare_sha_iac_ref(calls, preview_type):
    # #1500 (AC4): preview requires a branch or release-tag iac_ref; bare 40-hex SHAs cannot be cloned by git clone -b
    with pytest.raises(ValueError, match="requires a branch or release-tag iac_ref"):
        _deploy(deploy_type=preview_type, version_ref="main", iac_ref="d" * 40)
    assert calls["preview"] is None


@pytest.mark.parametrize("bad_iac", ["main", "d" * 40])
def test_fixed_env_rejects_non_tag_iac_ref(calls, bad_iac):
    # staging/prod pin IaC to a release tag; a branch/sha iac_ref fails closed BEFORE any
    # backend (the gap that let a main-sha reconcile auto-deploy platform to prod).
    with pytest.raises(ValueError, match="requires a release-tag iac_ref"):
        _deploy(
            deploy_type="prod",
            version_ref="v1.2.3",
            iac_ref=bad_iac,
            options=DeployOptions(staging_validated=True, code_reviewed=True),
        )
    assert calls["fixed"] is None


@pytest.mark.parametrize("bad_iac", ["main", "d" * 40])
def test_platform_batch_rejects_non_tag_iac_ref_before_resolving_it(
    calls, monkeypatch, bad_iac
):
    # #1628: the multi-service batch (the reconcile's shape) resolved a branch to its tip
    # sha and posted it to the runner; it must fail closed like the single-service path.
    resolved: list[str] = []
    monkeypatch.setattr(
        dv2, "resolve_to_sha", lambda ref, **_kw: resolved.append(ref) or "0" * 40
    )
    with pytest.raises(ValueError, match="requires a release-tag iac_ref"):
        dv2._deploy_platform_batch(
            ["platform/redis", "platform/alerting"],
            "staging",
            bad_iac,
            options=DeployOptions(code_reviewed=True, wait=True, timeout=120),
            deps=DeployDeps(
                iac_runner_url="https://iac.example", iac_webhook_secret="s"
            ),
        )
    assert resolved == []


# --- gates ------------------------------------------------------------------


def test_prod_requires_staging_first(calls):
    with pytest.raises(ValueError, match="requires a prior staging"):
        _deploy(
            deploy_type="prod",
            version_ref="v1.2.3",
            options=DeployOptions(code_reviewed=True),
        )
    assert calls["fixed"] is None


@pytest.mark.parametrize("site", ["platform", "batch"])
def test_platform_prod_requires_staging_first(calls, monkeypatch, site):
    """#2181: a platform service follows the same rule as an App, alone and in a batch."""
    posted = []
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "assert_iac_ref_on_main", lambda *a, **k: None)
    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: posted.append(kw["services"]) or {},
    )

    def deploy(service, **options):
        opt = DeployOptions(code_reviewed=True, wait=False, **options)
        if site == "platform":
            return _deploy(
                service=service, deploy_type="prod", version_ref="", options=opt
            )
        return dv2._deploy_platform_batch(
            [service], "prod", version_ref="v0.0.0", options=opt
        )

    with pytest.raises(ValueError, match="prior staging deploy of 'platform/redis'"):
        deploy("platform/redis")
    assert posted == []
    deploy("platform/redis", staging_validated=True)
    # A service that only production runs has no Staging deploy.
    deploy("platform/signoz")
    assert posted == [["platform/redis"], ["platform/signoz"]]


def test_prod_break_glass_bypasses_staging_first(calls):
    res = _deploy(
        deploy_type="prod",
        version_ref="v1.2.3",
        options=DeployOptions(break_glass=True, code_reviewed=True),
    )
    assert res.backend == "sync-pipeline"


@pytest.mark.parametrize("code_reviewed", [False, None])
def test_prod_data_fails_closed_without_positive_review(calls, code_reviewed):
    with pytest.raises(ValueError, match="RL-DATA-1"):
        _deploy(
            deploy_type="prod",
            version_ref="v1.2.3",
            options=DeployOptions(staging_validated=True, code_reviewed=code_reviewed),
        )
    assert calls["fixed"] is None


def test_unknown_type_rejected(calls):
    with pytest.raises(ValueError, match="unknown deploy type"):
        _deploy(deploy_type="bogus", version_ref="main")
    assert calls["fixed"] is None and calls["preview"] is None


def test_truealpha_staging_routes_fixed_with_its_own_service(calls):
    # #500: a second bespoke SERVICES entry routes through the same fixed-compose path,
    # carrying its own service key through to the backend (not finance_report's).
    res = _deploy(
        service="truealpha/app",
        deploy_type="staging",
        version_ref="v0.0.2",
        iac_ref="v0.0.0",
    )
    assert calls["fixed"]["service"] == "truealpha/app"
    assert calls["preview"] is None
    assert res.target.service == "truealpha/app"


def test_truealpha_preview_routes_to_preview_backend_with_its_own_service(calls):
    # #522: truealpha/app now has its own preview compose (deploy_env_config.preview_service_config("truealpha/app")) — it must route
    # through the SAME preview backend as finance_report/app, but carrying its own
    # service key so the backend resolves truealpha's project/compose/DB, never
    # finance_report's internals.
    _deploy(
        service="truealpha/app",
        deploy_type="preview/branch",
        version_ref="main",
    )
    assert calls["fixed"] is None
    assert calls["preview"]["service"] == "truealpha/app"


def test_unknown_service_rejected(calls):
    # platform/postgres is now a KNOWN (derived) service — use one with no deploy.py
    with pytest.raises(ValueError, match="unknown service"):
        _deploy(
            service="platform/does-not-exist", deploy_type="staging", version_ref="main"
        )
    assert calls["fixed"] is None


# --- data lane / red-line helpers (unchanged contract) ---------------------


def test_resolve_data_lane_by_env():
    from common.deploy.contract import make_deploy_target

    def t(env, **kw):
        return make_deploy_target(
            service="finance_report/app",
            env=env,
            code_version=SHA_CODE,
            iac_ref=SHA_IAC,
            **kw,
        )

    assert resolve_data_lane(t("prod")) == "prod"
    assert resolve_data_lane(t("staging")) == "staging"
    assert (
        resolve_data_lane(t("preview", alias_kind="branch", alias_value="main"))
        == "staging"
    )


def test_enforce_returns_data_lane():
    from common.deploy.contract import make_deploy_target

    target = make_deploy_target(
        service="finance_report/app", env="prod", code_version=SHA_CODE, iac_ref=SHA_IAC
    )
    assert enforce_data_lane_red_lines(target, code_reviewed=True) == "prod"


def test_enforce_data_lane_snapshot_freshness_warning(monkeypatch, tmp_path, caplog):
    import json
    import logging
    from datetime import datetime, timezone, timedelta
    from common.deploy.contract import make_deploy_target

    old_time = (datetime.now(timezone.utc) - timedelta(days=8)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"generated_at": old_time}), encoding="utf-8")

    target = make_deploy_target(
        service="finance_report/app",
        env="staging",
        code_version=SHA_CODE,
        iac_ref=SHA_IAC,
    )
    with monkeypatch.context() as m:
        orig_path = _preflight.Path

        def fake_path(p):
            return (
                manifest
                if str(p) == "/data/backups/anonymized/manifest.json"
                else orig_path(p)
            )

        m.setattr(_preflight, "Path", fake_path)
        with caplog.at_level(logging.WARNING, logger="deploy_v2"):
            lane = enforce_data_lane_red_lines(target)
            assert lane == "staging"
            assert "older than 7 days" in caplog.text


# --- CLI entry (the cutover seam) ------------------------------------------


@pytest.fixture
def cli(monkeypatch):
    """Drive deploy_v2.main with client + deploy_v2 faked — no resolve, no Dokploy."""
    import json

    from common.deploy.contract import make_target

    rec = {}
    import common.deploy.dokploy_client as dk

    monkeypatch.setattr(dk, "get_dokploy", lambda host: f"client@{host}")

    def fake_deploy_v2(**kw):
        from dataclasses import asdict

        rec.update(kw)
        if kw.get("options") is not None:
            rec.update(asdict(kw["options"]))
        if kw.get("deps") is not None:
            rec.update(asdict(kw["deps"]))
        target = make_target(
            kw["deploy_type"], service=kw["service"], version=SHA_CODE, iac_ref=SHA_IAC
        )
        return DeployV2Result(target, "staging", "sync-pipeline", {"sha": SHA_CODE})

    monkeypatch.setattr(dv2, "deploy_v2", fake_deploy_v2)
    return rec, json


def test_cli_passes_surface_through(cli, capsys, monkeypatch):
    monkeypatch.delenv("INTERNAL_DOMAIN", raising=False)
    rec, json = cli
    rc = dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
        ]
    )
    assert rc == 0
    assert rec["deploy_type"] == "staging"
    assert rec["version_ref"] == "main" and rec["iac_ref"] == "main"
    # Dokploy control-plane host is the ONE shared zone (infra_domain()), never --domain
    # (the app's own routing domain) — "zp.io" here only ever flows through as rec["domain"].
    assert rec["client"] == "client@cloud.zitian.party"
    assert rec["image_wait_seconds"] is None
    assert rec["image_poll_seconds"] is None
    out = json.loads(capsys.readouterr().out)
    assert out["env"] == "staging" and out["backend"] == "sync-pipeline"


def test_cli_platform_preview_builds_the_dokploy_client_and_reaches_preview_up(
    monkeypatch, calls, capsys
):
    # #1676 review: main() gave an iac_pinned unit no client, so the Preview command
    # crashed. The real deploy_v2 runs here; only the factory and the backend are stubbed.
    import common.deploy.dokploy_client as dk

    class _Client:
        pass

    made = []
    monkeypatch.setattr(dk, "get_dokploy", lambda host: made.append(host) or _Client())
    rc = dv2.main(
        [
            "--service",
            "todo_v4_16/app",
            "--type",
            "preview/branch",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zitian.party",
        ]
    )
    assert rc == 0
    assert made == ["cloud.zitian.party"]
    assert isinstance(calls["preview"]["client"], _Client)
    assert calls["preview"]["service"] == "todo_v4_16/app"


def test_cli_platform_staging_builds_no_dokploy_client(monkeypatch):
    import common.deploy.dokploy_client as dk

    monkeypatch.setattr(
        dk, "get_dokploy", lambda host: pytest.fail("staging goes through the runner")
    )
    sent = {}
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: sent.update(kw) or {"status": "accepted", "deployment_id": "d1"},
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    rc = dv2.main(
        [
            "--service",
            "platform/redis",
            "--type",
            "staging",
            "--iac-ref",
            "v0.0.0",
            "--domain",
            "zitian.party",
            "--no-wait",
        ]
    )
    assert rc == 0 and sent["services"] == ["platform/redis"]


def test_cli_dokploy_host_ignores_a_per_service_domain_override(cli, monkeypatch):
    # #550 regression: truealpha/app's own public --domain (truealpha.club) must never
    # redirect the Dokploy CONTROL-PLANE host — there is exactly one Dokploy instance,
    # always reachable via INTERNAL_DOMAIN (org-wide, set by both deploy workflows,
    # never per-service-overridden). --domain still flows through as the app's own
    # public domain (rec["domain"]) — only the Dokploy client host is decoupled from it.
    rec, _json = cli
    monkeypatch.setenv("INTERNAL_DOMAIN", "zitian.party")
    rc = dv2.main(
        [
            "--service",
            "truealpha/app",
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "truealpha.club",
        ]
    )
    assert rc == 0
    assert rec["client"] == "client@cloud.zitian.party"
    assert rec["domain"] == "truealpha.club"


def test_cli_dokploy_host_falls_back_to_the_known_org_domain_without_internal_domain(
    cli, monkeypatch
):
    # Local/manual runs that don't export INTERNAL_DOMAIN get the same known-good
    # literal every other INTERNAL_DOMAIN-reading call site falls back to
    # (infra_domain()) — never the caller's own --domain (that was the #550/#561 bug).
    rec, _json = cli
    monkeypatch.delenv("INTERNAL_DOMAIN", raising=False)
    rc = dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
        ]
    )
    assert rc == 0
    assert rec["client"] == "client@cloud.zitian.party"


def test_cli_passes_image_wait_overrides(cli):
    rec, _json = cli
    rc = dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
            "--image-wait-seconds",
            "42",
            "--image-poll-seconds",
            "3",
        ]
    )

    assert rc == 0
    assert rec["image_wait_seconds"] == 42
    assert rec["image_poll_seconds"] == 3


def test_cli_code_reviewed_flag_maps_to_true_else_none(cli):
    rec, _ = cli
    dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "m",
            "--iac-ref",
            "m",
            "--domain",
            "zp.io",
        ]
    )
    assert rec["code_reviewed"] is None  # omitted stays deny-by-default
    dv2.main(
        [
            "--type",
            "prod",
            "--version-ref",
            "v1.0.0",
            "--iac-ref",
            "m",
            "--domain",
            "zp.io",
            "--staging-validated",
            "--code-reviewed",
        ]
    )
    assert rec["code_reviewed"] is True  # explicit positive signal


def test_cli_reports_deploy_failure(monkeypatch, capsys):
    def boom(**kw):
        raise ValueError("does not accept a 'branch' version_ref")

    import common.deploy.dokploy_client as dk

    monkeypatch.setattr(dk, "get_dokploy", lambda host: object())
    monkeypatch.setattr(dv2, "deploy_v2", boom)
    rc = dv2.main(
        [
            "--type",
            "prod",
            "--version-ref",
            "main",
            "--iac-ref",
            "m",
            "--domain",
            "zp.io",
        ]
    )
    assert rc == 1
    assert "deploy_v2 failed" in capsys.readouterr().err


# --- prod parity: config verification + model overrides ---------------------------


def test_fixed_deploy_verifies_config_and_smoke_by_default(calls):
    # parity with the retired bash dokploy_deploy.sh: the unified path must KEEP the
    # post-deploy CONFIGURATION_SHA256 check + #569 smoke check (default-ON).
    _deploy(deploy_type="staging", version_ref="v1.2.3")
    assert "verify_vault" not in calls["fixed"]
    assert calls["fixed"]["verify_config"] is True
    assert calls["fixed"]["verify_smoke"] is True
    assert "model_overrides" not in calls["fixed"]


def test_fixed_deploy_verify_can_be_disabled(calls):
    _deploy(
        deploy_type="staging",
        version_ref="v1.2.3",
        options=DeployOptions(verify_config=False, verify_smoke=False),
    )
    assert calls["fixed"]["verify_config"] is False
    assert calls["fixed"]["verify_smoke"] is False


# --- teardown: the --down flag folds in the retired preview-lifecycle `down` ------


def _fake_down_result(kind, value, *, domain, client, cleared=True):
    from types import SimpleNamespace

    return SimpleNamespace(
        action="down",
        alias=f"{kind}-{value}",
        compose_id="cmp-1",
        url=f"https://report-{kind}-{value}.{domain}",
        containers_cleared=cleared,
    )


def test_cli_down_exits_nonzero_when_slot_containers_survive(monkeypatch, capsys):
    import common.deploy.dokploy_client as dk

    monkeypatch.delenv("IAC_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(dk, "get_dokploy", lambda host: "client")
    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_preview_down",
        classmethod(
            lambda cls, kind, value, *, domain, client, service: _fake_down_result(
                kind, value, domain=domain, client=client, cleared=False
            )
        ),
    )
    argv = ["--type", "preview/branch", "--version-ref", "main", "--iac-ref", "main"]
    rc = dv2.main([*argv, "--domain", "zp.io", "--down"])
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["containers_cleared"] is False


def test_cli_down_of_a_main_commit_removes_the_main_slot(monkeypatch, capsys):
    """#2321: a Preview of a main commit runs in branch-main, so --down removes that slot."""
    import common.deploy.dokploy_client as dk

    downs = []
    monkeypatch.delenv("IAC_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(dk, "get_dokploy", lambda host: "client")
    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_preview_down",
        classmethod(
            lambda cls, kind, value, *, domain, client, service: (
                downs.append((kind, value))
                or _fake_down_result(kind, value, domain=domain, client=client)
            )
        ),
    )
    argv = ["--type", "preview", "--version-ref", SHA_MAIN_COMMIT, "--iac-ref", "main"]
    assert dv2.main([*argv, "--domain", "zp.io", "--down"]) == 0
    assert downs == [("branch", "main")]


def test_platform_preview_reads_a_blank_version_ref_as_main(calls, monkeypatch):
    from common.deploy import env_config

    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        "platform/alerting",
        env_config.PreviewServiceConfig(
            project="platform",
            slug_prefix="platform-alerting-preview",
            compose_path="platform/12.alerting/compose.yaml",
            db_name="",
            base_subdomain="alerting",
        ),
    )
    _deploy(service="platform/alerting", deploy_type="preview", version_ref="  ")
    assert (calls["preview"]["kind"], calls["preview"]["value"]) == ("branch", "main")


def test_cli_down_via_iac_runner_fails_closed_when_runner_fails_or_empty(
    monkeypatch, capsys
):
    monkeypatch.setenv("IAC_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(
        dv2, "resolve_iac_runner_url", lambda env: "https://runner.zp.io"
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, repo=None: "a" * 40)
    monkeypatch.setattr(
        dv2,
        "_trigger_and_poll",
        lambda *a, **kw: (
            {"status": "started"},
            {"status": "failed", "results": [{"stdout": ""}]},
        ),
    )

    rc = dv2.main(
        ["--type", "preview/branch", "--version-ref", "main", "--domain", "zp.io"]
        + ["--down"]
    )
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["containers_cleared"] is False


def test_walk_env_passes_the_three_names_only_when_a_check_asks(monkeypatch):
    """#2321: a Preview check gives its walk accounts to the App; nothing else does."""
    for name in ("TA_EMAIL", "TA_MEMBER_EMAIL", "TA_PASSWORD"):
        monkeypatch.setenv(name, f"value-of-{name}")
    assert dv2.preview_walk_env(dv2.DeployOptions()) == {}
    assert dv2.preview_walk_env(dv2.DeployOptions(walk_env=True)) == {
        "TA_EMAIL": "value-of-TA_EMAIL",
        "TA_MEMBER_EMAIL": "value-of-TA_MEMBER_EMAIL",
        "TA_PASSWORD": "value-of-TA_PASSWORD",
    }
    monkeypatch.delenv("TA_PASSWORD")
    with pytest.raises(ValueError, match="TA_PASSWORD"):
        dv2.preview_walk_env(dv2.DeployOptions(walk_env=True))


@pytest.mark.parametrize(
    "task_success, cached, rc", [(True, False, 0), (False, False, 1), (True, True, 1)]
)
def test_cli_down_via_iac_runner_reads_the_task_result_of_the_public_reply(
    monkeypatch, capsys, task_success, cached, rc
):
    """The public status reply has no task stdout (run 48274364985). A cached reply is a
    down that ran earlier, not now."""
    monkeypatch.setenv("IAC_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setattr(
        dv2, "resolve_iac_runner_url", lambda env: "https://runner.zp.io"
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, repo=None: "a" * 40)
    reply = {
        "status": "completed",
        "result": {
            "results": [
                {"service": "truealpha/app", "success": task_success, "verdict": []}
            ]
        },
    }
    monkeypatch.setattr(
        dv2,
        "_trigger_and_poll",
        lambda *a, **kw: ({"status": "completed", "cached": cached}, reply),
    )

    argv = ["--type", "preview", "--version-ref", "main", "--domain", "zp.io"]
    assert dv2.main([*argv, "--down"]) == rc
    assert json.loads(capsys.readouterr().out)["containers_cleared"] is (rc == 0)


def test_run_sync_spec_fixed_summarizes_real_app_rollout_plan(monkeypatch):
    from common.deploy.steps.app_rollout import AppRolloutPlan
    import common.deploy.sync_pipeline as sp

    real_plan = AppRolloutPlan(
        env="staging",
        sha="a" * 40,
        compose_id="cmp-123",
        data="strict-app-image",
        env_vars={"SECRET_TEMPLATE": "huge-secret-blob"},
        rollback_class="A",
        force_promote=False,
        pause_rollback=False,
        max_rollback_attempts=2,
    )
    monkeypatch.setattr(sp, "_supply_fixed_service_secrets", lambda svc, env: None)
    monkeypatch.setattr(
        sp.SyncPipeline, "run_fixed", classmethod(lambda cls, *a, **kw: real_plan)
    )
    out = sp.run_sync_spec(
        {
            "mode": "fixed",
            "action": "up",
            "service": "finance_report/app",
            "env": "staging",
            "code": "v1.0.0",
        },
        client=object(),
        expected_env="staging",
    )
    assert out == {
        "mode": "fixed",
        "action": "up",
        "skipped": False,
        "env": "staging",
        "sha": "a" * 40,
        "compose_id": "cmp-123",
        "data": "strict-app-image",
        "rollback_class": "A",
        "force_promote": False,
        "pause_rollback": False,
        "max_rollback_attempts": 2,
    }
    assert "env_vars" not in out

    skipped_plan = AppRolloutPlan(
        env="staging",
        sha="a" * 40,
        compose_id="cmp-123",
        data="strict-app-image",
        env_vars={"SECRET_TEMPLATE": "huge-secret-blob"},
        rollback_class="A",
        force_promote=False,
        pause_rollback=False,
        max_rollback_attempts=2,
        skipped=True,
    )
    monkeypatch.setattr(
        sp.SyncPipeline, "run_fixed", classmethod(lambda cls, *a, **kw: skipped_plan)
    )
    out_skipped = sp.run_sync_spec(
        {
            "mode": "fixed",
            "action": "up",
            "service": "finance_report/app",
            "env": "staging",
            "code": "v1.0.0",
        },
        client=object(),
        expected_env="staging",
    )
    assert out_skipped["action"] == "skipped"
    assert out_skipped["skipped"] is True


def test_cli_down_tears_down_the_selected_preview_alias(monkeypatch, capsys):
    # --down resolves the SAME alias (kind from --type, value from --version-ref) and
    # routes to the preview backend's down(); it never resolves a ref or deploys.
    monkeypatch.delenv("INTERNAL_DOMAIN", raising=False)
    monkeypatch.delenv("IAC_WEBHOOK_SECRET", raising=False)
    rec = {}

    def fake_down(kind, value, *, domain, client, service):
        rec.update(
            kind=kind, value=value, domain=domain, client=client, service=service
        )
        return _fake_down_result(kind, value, domain=domain, client=client)

    import common.deploy.dokploy_client as dk

    monkeypatch.setattr(dk, "get_dokploy", lambda host: f"client@{host}")
    monkeypatch.setattr(
        dv2.SyncPipeline,
        "run_preview_down",
        classmethod(lambda cls, *a, **kw: fake_down(*a, **kw)),
    )
    # deploy_v2 must NOT be called on the teardown path.
    monkeypatch.setattr(
        dv2,
        "deploy_v2",
        lambda **kw: pytest.fail("deploy_v2 must not run for --down"),
    )

    rc = dv2.main(
        [
            "--type",
            "preview/branch",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
            "--down",
        ]
    )

    assert rc == 0
    assert rec == {
        "kind": "branch",
        "value": "main",
        "domain": "zp.io",
        "client": "client@cloud.zitian.party",
        "service": "finance_report/app",
    }
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "down" and out["alias"] == "branch-main"


@pytest.mark.parametrize(
    ("deploy_type", "version_ref", "domain", "expected_error"),
    [
        ("staging", "v1.2.3", "zp.io", "--down only tears down preview"),
        ("preview/branch", "main", "bad domain", "invalid domain"),
        # #2321: each Preview type checks the form of its version_ref.
        ("preview/branch", "typo-branch", "zp.io", "unrecognized deploy ref"),
    ],
)
def test_cli_down_rejects_invalid_targets_before_client(
    monkeypatch, capsys, deploy_type, version_ref, domain, expected_error
):
    import common.deploy.dokploy_client as dk

    monkeypatch.setattr(
        dk,
        "get_dokploy",
        lambda host: pytest.fail("must not build a client for an invalid --down"),
    )
    monkeypatch.setattr(
        dv2,
        "_trigger_and_poll",
        lambda *a, **kw: pytest.fail("must not call the runner for an invalid --down"),
    )
    rc = dv2.main(
        [
            "--type",
            deploy_type,
            "--version-ref",
            version_ref,
            "--iac-ref",
            version_ref,
            "--domain",
            domain,
            "--down",
        ]
    )
    assert rc == 1
    assert expected_error in capsys.readouterr().err


def test_cli_verify_flags_default_on_and_flip(cli):
    rec, _ = cli
    dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
        ]
    )
    assert rec["verify_config"] is True and rec["verify_smoke"] is True
    dv2.main(
        [
            "--type",
            "staging",
            "--version-ref",
            "main",
            "--iac-ref",
            "main",
            "--domain",
            "zp.io",
            "--no-verify-config",
            "--no-verify-smoke",
        ]
    )
    assert rec["verify_config"] is False and rec["verify_smoke"] is False


# --- platform services route to the iac_runner webhook (iac_pinned) ---------


def _platform(
    monkeypatch,
    *,
    poll_status="completed",
    service="platform/redis",
    deploy_type="staging",
    version_ref="v0.0.0",
    iac_ref="",
    options: DeployOptions | None = None,
    deps: DeployDeps | None = None,
):
    sent = {}
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: sent.update(kw) or {"status": "accepted", "deployment_id": "d1"},
    )
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: {"status": poll_status, "deployment_id": "d1"},
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    return sent, deploy_v2(
        service=service,
        deploy_type=deploy_type,
        version_ref=version_ref,
        iac_ref=iac_ref,
        options=options,
        deps=deps
        if deps is not None
        else DeployDeps(client=object(), domain="zitian.party"),
    )


def test_platform_service_routes_to_iac_runner(monkeypatch):
    sent, res = _platform(monkeypatch)
    assert res.backend == "iac-runner"
    assert sent["env"] == "staging"
    assert sent["ref"] == SHA_IAC  # deploy ref IS the iac_ref sha
    assert sent["services"] == ["platform/redis"]
    assert res.detail["iac_runner"]["status"] == "accepted"
    assert (
        res.target.code_version == SHA_IAC
    )  # platform version identity = the iac commit


def test_platform_wait_uses_timeout_budget_for_status_poll(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: {"status": "accepted", "deployment_id": "d1"},
    )
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: seen.update(kw) or {"status": "completed", "deployment_id": "d1"},
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")

    deploy_v2(
        service="platform/redis",
        deploy_type="staging",
        version_ref="v0.0.0",
        options=DeployOptions(timeout=120),
        deps=DeployDeps(client=object(), domain="zitian.party"),
    )

    # truealpha#860: the poll starts at 2 s and grows to 10 s; the attempt count is the
    # fewest polls whose pauses still cover the whole 120 s budget.
    assert (seen["interval"], seen["backoff"], seen["max_interval"]) == (
        2.0,
        1.25,
        10.0,
    )
    pauses = list(
        itertools.islice(
            status_poll_delays(seen["interval"], seen["backoff"], seen["max_interval"]),
            seen["attempts"],
        )
    )
    assert sum(pauses) >= 120 > sum(pauses[:-1])
    assert seen["attempts"] == 17  # a fixed 10 s interval needed 12 for the same budget
    assert "deploy_timeout" not in seen


def test_platform_wait_passes_deploy_timeout_to_trigger_without_status_poll(
    monkeypatch,
):
    triggered = {}
    polled = {}
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: (
            triggered.update(kw) or {"status": "accepted", "deployment_id": "d1"}
        ),
    )
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: (
            polled.update(kw) or {"status": "completed", "deployment_id": "d1"}
        ),
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", lambda *_a, **_k: None)

    deploy_v2(
        service="truealpha/data_engine",
        deploy_type="staging",
        version_ref="v0.0.83",
        options=DeployOptions(timeout=1800),
        deps=DeployDeps(client=object(), domain="zitian.party"),
    )

    assert triggered["deploy_timeout"] == 1800
    assert "sync_spec" not in triggered
    assert "deploy_timeout" not in polled


def test_every_runner_wait_uses_the_short_first_poll_schedule(calls, monkeypatch):
    """The secret supply is the short operation the schedule is for: it finished 7.1 s
    after its trigger on 2026-09-16 and was seen at the 10 s poll (truealpha#860)."""
    order = _runner_fakes(monkeypatch)
    _deploy(
        deploy_type="staging",
        version_ref="v1.2.3",
        deps=DeployDeps(
            client=None,
            domain="zitian.party",
            iac_runner_url="https://iac.example",
            iac_webhook_secret="s",
        ),
    )
    polls = [kw for kind, kw in order if kind == "poll"]
    assert polls and all(
        (kw["interval"], kw["backoff"], kw["max_interval"]) == (2.0, 1.25, 10.0)
        and kw["attempts"] == dv2._poll_attempts_for_timeout(600)
        for kw in polls
    )


def test_status_poll_schedule_reaches_a_short_verdict_sooner_and_keeps_the_long_rate():
    pauses = list(itertools.islice(status_poll_delays(2.0, 1.25, 10.0), 12))
    polled_at = list(itertools.accumulate(pauses))
    # a 7.1 s secret supply is seen at the third pause (7.6 s), not at 10 s
    assert next(t for t in polled_at if t >= 7.1) < 8
    # past ~40 s the pause is the old 10 s: a long sync polls exactly as often as before
    assert pauses[8:] == [10.0] * 4
    assert status_poll_attempts(600, initial=10, backoff=1, maximum=10) == 60
    assert status_poll_attempts(600) - 60 <= 5


def test_deploy_phases_report_their_duration_on_stderr(calls, monkeypatch, capsys):
    _runner_fakes(monkeypatch)
    _deploy(
        deploy_type="staging",
        version_ref="v1.2.3",
        deps=DeployDeps(
            client=None,
            domain="zitian.party",
            iac_runner_url="https://iac.example",
            iac_webhook_secret="s",
        ),
    )
    err = capsys.readouterr().err
    assert (
        "deploy_v2 progress: iac-runner SyncPipeline of finance_report/app to staging: completed after"
        in err
    )
    # never mistaken for the verdict line or the runner record reconcile parses
    assert "deploy_v2 failed:" not in err
    assert "ended '" not in err


def test_platform_batch_cli_routes_services_once(monkeypatch, capsys):
    sent = {}
    waits = []
    monkeypatch.setattr(
        dv2,
        "_wait_for_image_dependencies",
        lambda spec, ref, **kw: waits.append((spec.key, ref, kw)),
    )
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: sent.update(kw) or {"status": "accepted", "deployment_id": "d1"},
    )
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: {"status": "completed", "deployment_id": "d1"},
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")

    rc = dv2.main(
        [
            "--service",
            "platform/redis,platform/alerting",
            "--type",
            "staging",
            "--version-ref",
            "v0.0.0",
            "--iac-ref",
            "v0.0.0",
            "--domain",
            "zitian.party",
            "--timeout",
            "120",
            "--image-wait-seconds",
            "7",
            "--image-poll-seconds",
            "2",
        ]
    )

    assert rc == 0
    assert sent["services"] == ["platform/redis", "platform/alerting"]
    # The CLI passes its image wait flags to the batch.
    from common.deploy.platform_images import PLATFORM_IMAGES, expected_tag

    assert waits == [
        (
            "platform/alerting",
            expected_tag(PLATFORM_IMAGES["alerting"]),
            {"timeout": 7, "poll_seconds": 2},
        )
    ]
    output = json.loads(capsys.readouterr().out)
    assert output["service"] == ["platform/redis", "platform/alerting"]
    assert output["backend"] == "iac-runner"


def test_platform_prod_maps_to_env_production(monkeypatch):
    sent, _res = _platform(
        monkeypatch,
        deploy_type="prod",
        version_ref="",
        options=DeployOptions(staging_validated=True, code_reviewed=True),
    )
    assert sent["env"] == "production"


def test_platform_prod_requires_code_reviewed(monkeypatch):
    # RL-DATA-1 is deny-by-default for platform prod too (postgres/etc. sit on prod data)
    with pytest.raises(ValueError, match="RL-DATA-1"):
        _platform(monkeypatch, deploy_type="prod", version_ref="")


def test_platform_preview_routes_to_runner_preview(monkeypatch, calls):
    # T3a (#1647): a registered platform unit reaches the Preview lifecycle, never the
    # staging/prod webhook. The code is the infra2 iac_ref; version_ref names the slot only.
    from common.deploy import env_config

    monkeypatch.setitem(
        env_config._PREVIEW_SERVICE_CONFIGS,
        "platform/alerting",
        env_config.PreviewServiceConfig(
            project="platform",
            slug_prefix="platform-alerting-preview",
            compose_path="platform/12.alerting/compose.yaml",
            db_name="",
            base_subdomain="alerting",
        ),
    )
    trigger = []
    monkeypatch.setattr(
        dv2, "trigger_platform_deploy", lambda **kw: trigger.append(kw) or {}
    )
    res = _deploy(
        service="platform/alerting", deploy_type="preview/branch", version_ref=""
    )
    assert trigger == []
    assert res.backend == "sync-pipeline"
    preview = calls["preview"]
    assert (preview["service"], preview["kind"], str(preview["value"])) == (
        "platform/alerting",
        "branch",
        "main",
    )
    assert preview["code"] == SHA_IAC and preview["repo"] == dv2._INFRA2_REPO


def test_platform_preview_without_registry_entry_fails_before_side_effects(calls):
    # The registry is the capability: platform/redis has no Preview entry.
    with pytest.raises(ValueError, match="no preview config registered"):
        _deploy(service="platform/redis", deploy_type="preview/branch", version_ref="")
    assert calls["preview"] is None


def test_platform_staging_still_rejects_a_non_deployable_env(monkeypatch):
    with pytest.raises(ValueError, match="staging/prod only"):
        dv2._deploy_platform(
            "platform/redis",
            "preview/branch",
            "main",
            options=DeployOptions(wait=False, timeout=1, triggered_by="t"),
            deps=DeployDeps(iac_runner_url="", iac_webhook_secret=""),
        )


def test_platform_infra2_service_uses_single_version_ref_and_rejects_conflict(
    monkeypatch,
):
    # Pure infra2 services accept a single version_ref (without iac_ref), never resolve
    # app refs, and fail closed when conflicting version_ref and iac_ref are passed.
    def boom(*a, **k):
        raise AssertionError("platform must not resolve app version_ref")

    monkeypatch.setattr(dv2, "resolve_image_ref", boom)
    sent, _res = _platform(monkeypatch, version_ref="v0.0.0")
    assert sent["ref"] == SHA_IAC
    assert sent.get("version_ref") is None
    with pytest.raises(ValueError, match="conflicting"):
        _platform(monkeypatch, version_ref="v0.0.1", iac_ref="v0.0.2")


def test_platform_skips_app_image_readiness(monkeypatch):
    def boom(*_args, **_kw):
        raise AssertionError("platform deploys must not wait on app images")

    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", boom)
    sent, res = _platform(monkeypatch)
    assert sent["services"] == ["platform/redis"]
    assert res.backend == "iac-runner"


ALERTING_IMAGE = "ghcr.io/wangzitian0/infra2-alerting"


def test_platform_alerting_waits_for_its_commit_image_before_the_runner(monkeypatch):
    """The alerting compose runs `infra2-alerting:${INFRA_ALERTING_IMAGE_TAG:?}` (#1822)."""
    from common.deploy.platform_images import PLATFORM_IMAGES, expected_tag

    expected_alerting_tag = expected_tag(PLATFORM_IMAGES["alerting"])
    order = []

    def fake_wait(spec, image_ref, **kw):
        order.append(("wait", spec.key, spec.image_repositories, image_ref))

    monkeypatch.setattr(dv2, "_wait_for_image_dependencies", fake_wait)
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: {"status": "completed", "deployment_id": "d1"},
    )
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    monkeypatch.setattr(
        dv2,
        "trigger_platform_deploy",
        lambda **kw: order.append(("trigger", kw["ref"])) or {"status": "accepted"},
    )
    deploy_v2(
        service="platform/alerting",
        deploy_type="staging",
        version_ref="v0.0.0",
        deps=DeployDeps(client=object(), domain="zitian.party"),
    )
    assert order == [
        ("wait", "platform/alerting", (ALERTING_IMAGE,), expected_alerting_tag),
        ("trigger", SHA_IAC),
    ]


def test_platform_alerting_fails_closed_without_its_commit_image(monkeypatch):
    """A missing input_auto tag stops the deploy before the runner gets a request."""
    from common.deploy.platform_images import PLATFORM_IMAGES, expected_tag

    expected_alerting_tag = expected_tag(PLATFORM_IMAGES["alerting"])
    trigger = []
    seen = []

    def missing(image, image_ref):
        seen.append((image, image_ref))
        return False

    monkeypatch.setattr(_preflight, "_image_manifest_exists", missing)
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "newest_release_tag", lambda **kw: "v0.0.0")
    monkeypatch.setattr(
        dv2, "trigger_platform_deploy", lambda **kw: trigger.append(kw) or {}
    )
    with pytest.raises(
        RuntimeError, match=f"missing {ALERTING_IMAGE}:{expected_alerting_tag}"
    ):
        deploy_v2(
            service="platform/alerting",
            deploy_type="staging",
            version_ref="v0.0.0",
            options=DeployOptions(image_wait_seconds=0, image_poll_seconds=0),
            deps=DeployDeps(client=object(), domain="zitian.party"),
        )
    assert seen == [(ALERTING_IMAGE, expected_alerting_tag)]
    assert trigger == []


def test_platform_batch_waits_for_alerting_before_any_service(monkeypatch):
    from common.deploy.platform_images import PLATFORM_IMAGES, expected_tag

    expected_alerting_tag = expected_tag(PLATFORM_IMAGES["alerting"])
    trigger = []
    waits = []
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "assert_iac_ref_on_main", lambda *a, **k: None)
    monkeypatch.setattr(
        dv2,
        "_wait_for_image_dependencies",
        lambda spec, ref, **kw: waits.append((spec.key, ref, kw)),
    )
    monkeypatch.setattr(
        dv2, "trigger_platform_deploy", lambda **kw: trigger.append(kw) or {}
    )
    dv2._deploy_platform_batch(
        services=["platform/redis", "platform/alerting"],
        deploy_type="staging",
        version_ref="v0.0.0",
        options=DeployOptions(wait=False, image_wait_seconds=7, image_poll_seconds=2),
    )
    assert waits == [
        (
            "platform/alerting",
            expected_alerting_tag,
            {"timeout": 7, "poll_seconds": 2},
        )
    ]
    assert [t["services"] for t in trigger] == [["platform/redis", "platform/alerting"]]


def test_platform_batch_fails_closed_without_the_alerting_image(monkeypatch):
    trigger = []
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "assert_iac_ref_on_main", lambda *a, **k: None)
    monkeypatch.setattr(_preflight, "_image_manifest_exists", lambda *a: False)
    monkeypatch.setattr(
        dv2, "trigger_platform_deploy", lambda **kw: trigger.append(kw) or {}
    )
    with pytest.raises(RuntimeError, match="infra2-alerting"):
        dv2._deploy_platform_batch(
            services=["platform/redis", "platform/alerting"],
            deploy_type="staging",
            version_ref="v0.0.0",
            options=DeployOptions(image_wait_seconds=0, image_poll_seconds=0),
        )
    assert trigger == []


def test_platform_wait_polls_and_records_final(monkeypatch):
    _sent, res = _platform(monkeypatch, poll_status="completed")
    assert res.detail["iac_runner_final"]["status"] == "completed"


def test_platform_wait_raises_on_failed_deploy(monkeypatch):
    with pytest.raises(RuntimeError, match="ended 'failed'"):
        _platform(monkeypatch, poll_status="failed")


def test_platform_batch_rejects_app_sourced_companion(monkeypatch):
    monkeypatch.setattr(dv2, "resolve_to_sha", lambda ref, **kw: SHA_IAC)
    monkeypatch.setattr(dv2, "assert_iac_ref_on_main", lambda *a, **k: None)
    with pytest.raises(ValueError, match="artifact_source='app'"):
        dv2._deploy_platform_batch(
            services=["platform/redis", "truealpha/data_engine"],
            deploy_type="staging",
            version_ref="v0.0.0",
        )


def test_a_service_with_no_image_repository_logs_that_the_image_is_not_evaluated(
    caplog,
):
    """#2519 R6: no declared image repository proved nothing and said nothing."""
    spec = dv2.service_spec("platform/postgres")
    assert not spec.image_repositories
    with caplog.at_level("WARNING", logger="deploy_v2"):
        assert dv2._wait_for_image_dependencies(spec, "abcdef0") == {}
    assert "platform/postgres at abcdef0 not evaluated" in caplog.text


def test_wait_for_image_dependencies_retries_until_all_artifacts_exist(monkeypatch):
    spec = dv2.service_spec("finance_report/app")
    attempts = {"backend": 0, "frontend": 0}
    sleeps = []

    def exists(image, image_ref):
        assert image_ref == "abcdef0"
        if image.endswith("-backend"):
            attempts["backend"] += 1
            return True
        attempts["frontend"] += 1
        return attempts["frontend"] >= 2

    monkeypatch.setattr(_preflight, "_image_manifest_exists", exists)
    monkeypatch.setattr(
        _preflight.time, "sleep", lambda seconds: sleeps.append(seconds)
    )

    dv2._wait_for_image_dependencies(spec, "abcdef0", timeout=30, poll_seconds=1)

    assert attempts == {"backend": 2, "frontend": 2}
    assert sleeps == [1]


def test_wait_for_image_dependencies_reports_missing_artifact(monkeypatch):
    spec = dv2.service_spec("finance_report/app")

    monkeypatch.setattr(
        _preflight, "_image_manifest_exists", lambda *_args, **_kw: False
    )

    with pytest.raises(RuntimeError, match="not published after 0s"):
        dv2._wait_for_image_dependencies(spec, "abcdef0", timeout=0, poll_seconds=0)


@pytest.mark.parametrize(
    "timeout,poll_seconds",
    [(float("nan"), 1), (float("inf"), 1), (1, float("nan")), (1, float("inf"))],
)
def test_wait_for_image_dependencies_rejects_non_finite_overrides(
    timeout, poll_seconds
):
    spec = dv2.service_spec("finance_report/app")

    with pytest.raises(ValueError, match="must be finite"):
        dv2._wait_for_image_dependencies(
            spec, "abcdef0", timeout=timeout, poll_seconds=poll_seconds
        )


def test_wait_for_image_dependencies_rejects_non_finite_env(monkeypatch):
    spec = dv2.service_spec("finance_report/app")

    monkeypatch.setenv("DEPLOY_V2_IMAGE_WAIT_SECONDS", "nan")
    with pytest.raises(ValueError, match="must be finite"):
        dv2._wait_for_image_dependencies(spec, "abcdef0")


# --- per-service domain override (truealpha#474's deploy_v2 head: the workflow's
# default --domain zitian.party leaked into INTERNAL_DOMAIN/APP_HOST for an app
# that owns its dedicated domain, so a v1.1.45 staging deploy still served on
# truealpha-staging.zitian.party while the canonical truealpha.club host 404'd.
# #586 fixed the App-repo request path only; deploy_v2 must apply the same
# domain_for_service override) --------------------------------------------------


def test_fixed_deploy_uses_the_services_own_domain_over_the_caller_input(calls):
    _deploy(service="truealpha/app", deploy_type="staging", version_ref="v0.0.10")
    assert calls["fixed"] is not None
    assert calls["fixed"]["domain"] == "truealpha.club"


def test_fixed_deploy_keeps_the_shared_domain_for_services_without_an_override(calls):
    _deploy(deploy_type="staging", version_ref="v0.0.10")
    assert calls["fixed"] is not None
    assert calls["fixed"]["domain"] == "zitian.party"


def test_platform_forwards_only_an_app_release_as_version_ref(monkeypatch):
    """truealpha#712 / #1781: truealpha/data_engine has artifact_source='app' and forwards
    its app release version_ref to the runner; pure infra2 services never forward one."""
    sent, _res = _platform(
        monkeypatch,
        service="truealpha/data_engine",
        version_ref="v0.0.47",
        iac_ref="v0.0.0",
    )
    assert sent["version_ref"] == "v0.0.47"
    # Even if app tag and iac_ref happen to match string-wise, artifact_source='app' forwards it.
    sent, _res = _platform(
        monkeypatch,
        service="truealpha/data_engine",
        version_ref="v0.0.47",
        iac_ref="v0.0.47",
    )
    assert sent["version_ref"] == "v0.0.47"
    # Infra-only sync of truealpha/data_engine omits version_ref -> runner keeps Vault digest.
    sent, _res = _platform(
        monkeypatch,
        service="truealpha/data_engine",
        version_ref="",
        iac_ref="v0.0.0",
    )
    assert sent.get("version_ref") is None
    # Pure infra2 service (platform/redis) rejects a non-tag or conflicting ref.
    with pytest.raises(ValueError, match="does not accept a 'branch' version_ref"):
        _platform(
            monkeypatch,
            service="truealpha/data_engine",
            version_ref="main",
            iac_ref="v0.0.0",
        )


def test_orthogonal_preview_type_resolves_branch_and_defaults_iac_ref(
    calls, monkeypatch
):
    """#1781: callers can pass deploy_type='preview' with version_ref='main'."""
    res_branch = deploy_v2(
        service="finance_report/app",
        deploy_type="preview",
        version_ref="main",
        deps=DeployDeps(client=object()),
    )
    assert res_branch.target.sub_domain == "report-branch-main"
    assert calls["preview"]["kind"] == "branch" and calls["preview"]["value"] == "main"

    res_todo = deploy_v2(
        service="todo_v4_16/app",
        deploy_type="preview",
        version_ref="main",
        deps=DeployDeps(client=object()),
    )
    assert res_todo.backend == "sync-pipeline"
    assert calls["preview"]["service"] == "todo_v4_16/app"
    assert calls["preview"]["value"] == "main"


def test_deploy_v2_signature_collapsed_rejects_flat_legacy_kwargs(calls):
    sig = inspect.signature(deploy_v2)
    assert list(sig.parameters) == [
        "service",
        "deploy_type",
        "version_ref",
        "iac_ref",
        "options",
        "deps",
    ]
    assert not hasattr(dv2, "_resolve_options_and_deps")

    for bad_kw in (
        {"wait": False},
        {"client": object()},
        {"domain": "zitian.party"},
        {"force_promote": True},
        {"iac_runner_url": "https://iac.example"},
    ):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            deploy_v2("finance_report/app", "staging", "v1.2.3", **bad_kw)

    res = deploy_v2(
        "finance_report/app",
        "prod",
        "v1.2.3",
        iac_ref="v1.0.0",
        options=DeployOptions(
            staging_validated=True,
            code_reviewed=True,
            force_promote=True,
            wait=False,
        ),
        deps=DeployDeps(client=object(), domain="zitian.party"),
    )
    assert calls["fixed"]["force_promote"] is True
    assert calls["fixed"]["wait"] is False
    assert res.detail["force_promote"] is True


# --- app-stack secret supply through the runner before a Dokploy promote (#649) --------


def _runner_fakes(monkeypatch, *, final_status="completed"):
    order: list = []

    def fake_trigger(**kw):
        order.append(("trigger", kw))
        return {"status": "accepted", "deployment_id": "d" * 16}

    def fake_poll(**kw):
        order.append(("poll", kw))
        return {"status": final_status, "deployment_id": "d" * 16}

    monkeypatch.setattr(dv2, "trigger_platform_deploy", fake_trigger)
    monkeypatch.setattr(dv2, "poll_platform_deploy_status", fake_poll)
    return order


def test_fixed_app_deploy_routes_through_runner_when_client_is_none(calls, monkeypatch):
    order = _runner_fakes(monkeypatch)
    result = _deploy(
        deploy_type="staging",
        version_ref="v1.2.3",
        deps=DeployDeps(
            client=None,
            domain="zitian.party",
            iac_runner_url="https://iac.example",
            iac_webhook_secret="s",
        ),
    )
    kinds = [k for k, _ in order]
    assert kinds == ["trigger", "poll"]
    trigger_kw = order[0][1]
    assert trigger_kw["action"] == "up"
    assert trigger_kw["services"] == ["finance_report/app"]
    assert trigger_kw["env"] == "staging"
    assert trigger_kw["sync_spec"]["mode"] == "fixed"
    assert order[1][1]["action"] == "up"
    assert result.backend == "iac-runner"
    assert calls["fixed"] is None


def test_fixed_app_deploy_fails_closed_when_runner_deploy_fails(calls, monkeypatch):
    _runner_fakes(monkeypatch, final_status="failed")
    with pytest.raises(RuntimeError, match="app deploy of finance_report/app"):
        _deploy(
            deploy_type="staging",
            version_ref="v1.2.3",
            deps=DeployDeps(
                client=None,
                domain="zitian.party",
                iac_runner_url="https://iac.example",
                iac_webhook_secret="s",
            ),
        )
    assert calls["fixed"] is None


def test_fixed_app_deploy_without_runner_credentials_runs_in_process_sync_pipeline(
    calls, monkeypatch
):
    order = _runner_fakes(monkeypatch)
    monkeypatch.delenv("IAC_RUNNER_URL", raising=False)
    monkeypatch.delenv("IAC_WEBHOOK_SECRET", raising=False)
    result = _deploy(deploy_type="staging", version_ref="v1.2.3")
    assert order == []
    assert result.backend == "sync-pipeline"
    assert calls["fixed"] is not None


# --- a lost runner request: staging re-submits once, production fails at once (#666) ----


_LOST_MESSAGE = (
    "iac_runner answered not_found for 100s while polling deploy dddddddddddd to staging "
    "(deployment {id}): the runner has no record of this deployment; it was probably "
    "recreated between the request and the first poll (#666)"
)
_RUNNER_SITES = ["platform", "fixed-app", "batch"]


def _lost(deployment_id="unknown"):
    return RunnerLostDeploymentError(_LOST_MESSAGE.format(id=deployment_id))


def _scripted_runner(monkeypatch, polls):
    """Fake runner: each trigger gets a fresh id (``...01``, ``...02``); each poll plays the
    next scripted outcome (an exception to raise, or a status dict to return)."""
    rec = {"triggers": [], "polls": []}

    def fake_trigger(**kw):
        rec["triggers"].append(kw)
        # a runaway re-submit loop must fail the test, not hang it
        assert len(rec["triggers"]) <= 4, "runaway re-submit loop"
        return {"status": "accepted", "deployment_id": f"{len(rec['triggers']):016x}"}

    def fake_poll(**kw):
        rec["polls"].append(kw)
        assert len(rec["polls"]) <= len(polls), (
            f"unexpected poll {len(rec['polls'])}: the script holds {len(polls)} outcome(s)"
        )
        outcome = polls[len(rec["polls"]) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(dv2, "trigger_platform_deploy", fake_trigger)
    monkeypatch.setattr(dv2, "poll_platform_deploy_status", fake_poll)
    return rec


def _run_runner_site(site, env_type):
    """Enter deploy_v2 at one of the three places that talk to the runner.

    platform   -> _deploy_platform  (one iac-pinned service)
    fixed-app  -> _deploy_fixed_v2  (fixed app rollout via iac-runner)
    batch      -> _deploy_platform_batch  (``--service a,b``, the reconcile's shape)
    """
    prod = env_type == "prod"
    if site == "platform":
        return _deploy(
            service="platform/redis",
            deploy_type=env_type,
            version_ref="",
            options=DeployOptions(staging_validated=prod, code_reviewed=True),
        )
    if site == "fixed-app":
        return _deploy(
            deploy_type=env_type,
            version_ref="v1.2.3",
            options=DeployOptions(staging_validated=prod, code_reviewed=True),
            deps=DeployDeps(
                client=None,
                domain="zitian.party",
                iac_runner_url="https://iac.example",
                iac_webhook_secret="s",
            ),
        )
    assert site == "batch"
    return dv2._deploy_platform_batch(
        ["platform/redis", "platform/alerting"],
        env_type,
        "v0.0.0",
        options=DeployOptions(
            triggered_by="deploy_v2",
            staging_validated=prod,
            code_reviewed=True,
            wait=True,
            timeout=120,
        ),
        deps=DeployDeps(
            iac_runner_url="https://iac.example",
            iac_webhook_secret="s",
        ),
    )


@pytest.mark.parametrize("site", _RUNNER_SITES)
def test_staging_resubmits_a_lost_request_once_and_succeeds(
    calls, monkeypatch, capsys, site
):
    rec = _scripted_runner(
        monkeypatch, [_lost(), {"status": "completed", "deployment_id": "x"}]
    )
    _run_runner_site(site, "staging")
    assert len(rec["triggers"]) == 2
    assert len(rec["polls"]) == 2
    # the second poll follows the second request's id, not the lost one
    assert rec["polls"][0]["deployment_id"] == f"{1:016x}"
    assert rec["polls"][1]["deployment_id"] == f"{2:016x}"
    err = capsys.readouterr().err
    assert err.count("lost; re-submitting once") == 1
    assert "deploy_v2 failed:" not in err and "ended '" not in err


@pytest.mark.parametrize("site", _RUNNER_SITES)
def test_staging_fails_when_the_resubmitted_request_is_lost_too(
    calls, monkeypatch, site
):
    # the script has more losses than the code may consume: a third request would find one
    rec = _scripted_runner(monkeypatch, [_lost(f"{n:016x}") for n in range(1, 5)])
    with pytest.raises(RunnerLostDeploymentError) as excinfo:
        _run_runner_site(site, "staging")
    assert len(rec["triggers"]) == 2  # exactly one re-submit, never a third request
    assert len(rec["polls"]) == 2
    message = str(excinfo.value)
    assert f"{1:016x}" in message and f"{2:016x}" in message
    assert "no record of this deployment" in message  # the cause survives
    assert isinstance(excinfo.value.__cause__, RunnerLostDeploymentError)


@pytest.mark.parametrize("site", _RUNNER_SITES)
def test_production_fails_at_once_on_a_lost_request(calls, monkeypatch, capsys, site):
    original = _lost(f"{1:016x}")
    # later losses stand ready: a production re-submit would find one and the test would see it
    rec = _scripted_runner(
        monkeypatch, [original] + [_lost(f"{n:016x}") for n in range(2, 5)]
    )
    with pytest.raises(RunnerLostDeploymentError) as excinfo:
        _run_runner_site(site, "prod")
    assert len(rec["triggers"]) == 1
    assert len(rec["polls"]) == 1
    assert excinfo.value is original  # the original error, not a re-wrapped one
    assert "re-submitting" not in capsys.readouterr().err


@pytest.mark.parametrize("site", _RUNNER_SITES)
@pytest.mark.parametrize(
    ("outcome", "raised", "match"),
    [
        (
            TimeoutError("did not settle within 17 polls"),
            TimeoutError,
            "did not settle",
        ),
        # a gateway failure is a RuntimeError too, but not a lost request: the runner may
        # still hold the deploy, so a second request could run beside it
        (
            RuntimeError("iac_runner unreachable for 200s while polling deploy"),
            RuntimeError,
            "unreachable",
        ),
        ({"status": "failed", "details": "boom"}, RuntimeError, "ended 'failed'"),
    ],
    ids=["timeout", "gateway-down", "failed-status"],
)
def test_staging_does_not_resubmit_any_other_failure(
    calls, monkeypatch, site, outcome, raised, match
):
    rec = _scripted_runner(monkeypatch, [outcome])
    with pytest.raises(raised, match=match) as excinfo:
        _run_runner_site(site, "staging")
    assert not isinstance(excinfo.value, RunnerLostDeploymentError)
    assert len(rec["triggers"]) == 1
    assert len(rec["polls"]) == 1


class _RunnerAnswer:
    def __init__(self, payload, status_code):
        self._payload = payload
        self.status_code = status_code
        self.content = b"x"

    def json(self):
        return self._payload

    def raise_for_status(self):
        assert self.status_code < 400, f"unexpected HTTP {self.status_code}"


@pytest.mark.parametrize("site", ["fixed-app", "batch"])
@pytest.mark.parametrize(
    ("env_type", "resubmits"), [("staging", True), ("prod", False)]
)
def test_the_real_client_loss_error_drives_the_resubmit_decision(
    calls, monkeypatch, site, env_type, resubmits
):
    """Join the two halves: the REAL poll function, on a runner that answers ``not_found``
    to the first request, must make deploy_v2 re-submit (staging) or stop (production)."""
    from common.deploy import iac_runner_client as iac_runner_client

    real_poll = iac_runner_client.poll_platform_deploy_status
    moment = [1700000000.0]
    sent = []

    def fake_trigger(**kw):
        sent.append(kw)
        assert len(sent) <= 4, "runaway re-submit loop"
        return {"status": "accepted", "deployment_id": f"{len(sent):016x}"}

    def runner_transport(url, *, content, headers, timeout):
        # the runner of request 1 was recreated and forgot it; request 2 is a fresh runner's
        if len(sent) == 1:
            return _RunnerAnswer({"status": "not_found"}, 404)
        return _RunnerAnswer({"status": "completed"}, 200)

    def sleep(seconds):
        moment[0] += seconds

    monkeypatch.setattr(dv2, "trigger_platform_deploy", fake_trigger)
    monkeypatch.setattr(
        dv2,
        "poll_platform_deploy_status",
        lambda **kw: real_poll(
            **kw, now=lambda: moment[0], sleep=sleep, transport=runner_transport
        ),
    )
    if resubmits:
        _run_runner_site(site, env_type)
        assert len(sent) == 2
    else:
        with pytest.raises(RunnerLostDeploymentError, match="no record of this"):
            _run_runner_site(site, env_type)
        assert len(sent) == 1


def test_a_request_that_is_not_awaited_is_sent_once_and_never_polled(monkeypatch):
    rec = _scripted_runner(monkeypatch, [])
    response, final = dv2._trigger_and_poll(
        env="staging",
        ref=SHA_IAC,
        services=["platform/redis"],
        url="https://iac.example",
        secret="s",
        triggered_by="deploy_v2",
        wait=False,
        timeout=120,
        started=0.0,
    )
    assert response["deployment_id"] == f"{1:016x}" and final is None
    assert len(rec["triggers"]) == 1 and rec["polls"] == []


def test_the_runner_is_called_only_from_the_shared_trigger_and_poll_function():
    """A fourth call site would carry no lost-request rule. Walk the module's syntax tree
    (not its text): every call to the two client functions must sit inside
    ``_trigger_and_poll``."""
    client_functions = {"trigger_platform_deploy", "poll_platform_deploy_status"}
    tree = ast.parse(Path(dv2.__file__).read_text())
    callers: dict[str, set[str]] = {}
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in client_functions
            ):
                callers.setdefault(node.func.id, set()).add(function.name)
    # not green-while-empty: both functions are called, and only by the shared one
    assert callers == {name: {"_trigger_and_poll"} for name in client_functions}


def test_image_manifest_exists_success(monkeypatch):
    import common.deploy.preflight as preflight

    monkeypatch.setattr(
        preflight,
        "resolve_image_digest",
        lambda *, image, reference, registry: "sha256:1234567890abcdef",
    )
    assert preflight._image_manifest_exists("ghcr.io/org/repo", "v1.0.0") is True


def test_image_manifest_exists_not_found(monkeypatch):
    from common.deploy.git_refs import ReleaseError
    import common.deploy.preflight as preflight

    def fake_resolve(*, image, reference, registry):
        raise ReleaseError(
            f"image {image}:{reference} does not exist in the registry (status 404)"
        )

    monkeypatch.setattr(preflight, "resolve_image_digest", fake_resolve)
    assert preflight._image_manifest_exists("ghcr.io/org/repo", "v1.0.0") is False


def test_image_manifest_exists_error_raises_runtime_error(monkeypatch):
    from common.deploy.git_refs import ReleaseError
    import common.deploy.preflight as preflight

    def fake_resolve(*, image, reference, registry):
        raise ReleaseError("network timeout or auth failure")

    monkeypatch.setattr(preflight, "resolve_image_digest", fake_resolve)
    with pytest.raises(RuntimeError, match="registry refused manifest check"):
        preflight._image_manifest_exists("ghcr.io/org/repo", "v1.0.0")


def test_image_manifest_exists_os_error_raises_runtime_error(monkeypatch):
    import common.deploy.preflight as preflight

    def fake_resolve(*, image, reference, registry):
        raise OSError("connection reset by peer")

    monkeypatch.setattr(preflight, "resolve_image_digest", fake_resolve)
    with pytest.raises(RuntimeError, match="registry connection failed"):
        preflight._image_manifest_exists("ghcr.io/org/repo", "v1.0.0")


def test_cli_threads_force_promote_pause_rollback_and_max_rollback_attempts(
    monkeypatch, calls, capsys
):
    """#722: CLI flags --force-promote, --pause-rollback, and --max-rollback-attempts thread
    through deploy_v2 into promote.deploy and leave an audit trail."""
    monkeypatch.setattr(
        "common.deploy.dokploy_client.get_dokploy", lambda **_kw: object()
    )
    rc = dv2.main(
        [
            "--service",
            "finance_report/app",
            "--type",
            "prod",
            "--version-ref",
            "v0.1.99",
            "--iac-ref",
            "v1.2.3",
            "--domain",
            "zitian.party",
            "--code-reviewed",
            "--force-promote",
            "--pause-rollback",
            "--max-rollback-attempts",
            "3",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "[AUDIT] deploy_v2 force_promote=True" in captured.err
    assert "[AUDIT] deploy_v2 pause_rollback=True" in captured.err
    assert calls["fixed"]["force_promote"] is True
    assert calls["fixed"]["pause_rollback"] is True
    assert calls["fixed"]["max_rollback_attempts"] == 3
    payload = json.loads(captured.out)
    assert payload["detail"]["force_promote"] is True
    assert payload["detail"]["pause_rollback"] is True
    assert payload["detail"]["max_rollback_attempts"] == 3


@pytest.mark.usefixtures("finance_report_attached")
def test_preview_and_promote_derive_repo_when_repo_is_none(monkeypatch):
    """#1416: preview_slot and app_rollout pass non-empty repo to resolve_to_sha."""
    import common.deploy.steps.app_rollout as promote_mod
    import common.deploy.steps.preview_slot as preview_mod

    seen_repos: list[str] = []

    def fake_resolve_to_sha(ref, *, repo):
        assert isinstance(repo, str) and repo.endswith(".git")
        seen_repos.append(repo)
        return SHA_CODE

    monkeypatch.setattr(preview_mod, "resolve_to_sha", fake_resolve_to_sha)
    monkeypatch.setattr(promote_mod, "resolve_to_sha", fake_resolve_to_sha)

    sha, _cfg, _data, _env = promote_mod.validate_fixed_preconditions(
        "finance_report/app",
        "staging",
        "zitian.party",
        SHA_CODE,
        None,
        staging_validated=False,
        break_glass=False,
    )
    assert sha == SHA_CODE
    assert seen_repos == ["https://github.com/wangzitian0/finance_report.git"]

    monkeypatch.setattr(
        preview_mod,
        "source_app_vault_creds",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("stop-after-resolve")),
    )
    with pytest.raises(RuntimeError, match="stop-after-resolve"):
        preview_mod.execute_preview_up(
            "branch",
            "main",
            code=SHA_CODE,
            options=PreviewOptions(service="truealpha/app"),
            deps=PreviewDeps(client=object(), domain="zitian.party", repo=None),
        )
    assert seen_repos[-1] == "https://github.com/wangzitian0/truealpha.git"

    with pytest.raises(
        ValueError, match="has no registered source repository in APP_SOURCES"
    ):
        promote_mod.validate_fixed_preconditions(
            "unknown/service",
            "staging",
            "zitian.party",
            SHA_CODE,
            None,
            staging_validated=False,
            break_glass=False,
        )


# --- #1500 AC1: Deployer._checkout_ref() prefers vX.Y.Z over production/vX.Y.Z ---


def test_deployer_checkout_ref_prefers_release_tag_over_production_marker(monkeypatch):
    """#1500 (AC1): when HEAD carries both production/v3.1.24 and v3.1.24, git describe
    --tags --exact-match can return production/v3.1.24 (invalid iac_ref). _checkout_ref()
    must inspect git tag --points-at HEAD and return the release tag v3.1.24."""
    from common.deploy.deployer import Deployer

    calls_seen: list[list[str]] = []

    def fake_run(cmd, *, capture_output=True, text=True, check=False):
        calls_seen.append(list(cmd))
        if cmd[:3] == ["git", "tag", "--points-at"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="production/v3.1.24\nv3.1.24\nv3.1.9\n", stderr=""
            )
        raise AssertionError(f"unexpected git call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert Deployer._checkout_ref() == "v3.1.24"
    assert calls_seen == [["git", "tag", "--points-at", "HEAD"]]


def test_deployer_checkout_ref_falls_back_when_no_release_tag_points_at_head(
    monkeypatch,
):
    """#1500 (AC1): when HEAD has only a non-release tag or no tag, _checkout_ref() falls
    back to commit SHA, never returning production/vX.Y.Z."""
    from common.deploy.deployer import Deployer

    def fake_run(cmd, *, capture_output=True, text=True, check=False):
        if cmd[:3] == ["git", "tag", "--points-at"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="production/v3.1.24\n", stderr=""
            )
        if cmd[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=SHA_IAC + "\n", stderr="")
        raise AssertionError(f"unexpected git call: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert Deployer._checkout_ref() == SHA_IAC


# --- #1500 AC2: assert_app_version_ref_on_main guard ------------------------


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_assert_app_version_ref_on_main_accepts_reachable_commit(status):
    from common.deploy.preflight import assert_app_version_ref_on_main

    def fake_transport(url, *, headers, timeout):
        assert (
            url
            == "https://api.github.com/repos/wangzitian0/truealpha/compare/main...v0.2.80"
        )
        return httpx.Response(
            200,
            json={"status": status},
            request=httpx.Request("GET", url),
        )

    assert_app_version_ref_on_main(
        "v0.2.80",
        "staging",
        service="truealpha/app",
        repo="https://github.com/wangzitian0/truealpha.git",
        transport=fake_transport,
    )


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_assert_app_version_ref_on_main_rejects_off_main_commit(status):
    from common.deploy.preflight import assert_app_version_ref_on_main

    def fake_transport(url, *, headers, timeout):
        return httpx.Response(
            200,
            json={"status": status},
            request=httpx.Request("GET", url),
        )

    with pytest.raises(ValueError, match="is not on wangzitian0/truealpha main"):
        assert_app_version_ref_on_main(
            "v0.2.99-rc1",
            "staging",
            service="truealpha/app",
            repo="https://github.com/wangzitian0/truealpha.git",
            transport=fake_transport,
        )


def test_assert_app_version_ref_on_main_checks_a_preview_commit_only():
    """#2321: a Preview of a commit needs the compare API; a Preview of main does not."""
    from common.deploy.preflight import assert_app_version_ref_on_main

    asked = []

    def fake_transport(url, *, headers, timeout):
        asked.append(url)
        return httpx.Response(
            200, json={"status": "ahead"}, request=httpx.Request("GET", url)
        )

    assert_app_version_ref_on_main(
        "main", "preview/branch", service="truealpha/app", transport=fake_transport
    )
    assert asked == []
    with pytest.raises(ValueError, match="is not on wangzitian0/truealpha main"):
        assert_app_version_ref_on_main(
            "b" * 40,
            "preview/branch",
            service="truealpha/app",
            repo="https://github.com/wangzitian0/truealpha.git",
            transport=fake_transport,
        )
    assert asked[0].endswith("/compare/main..." + "b" * 40)


def test_assert_app_version_ref_on_main_falls_back_to_local_git_on_api_error(
    monkeypatch, tmp_path
):
    from common.deploy.preflight import assert_app_version_ref_on_main

    def fake_transport(url, *, headers, timeout):
        return httpx.Response(
            502,
            text="Bad Gateway",
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(
        _preflight,
        "assert_after_on_main",
        lambda ref, root: (_ for _ in ()).throw(SystemExit("::error::off-main")),
    )
    with pytest.raises(
        RuntimeError,
        match="cannot prove version_ref 'v0.2.47' is on wangzitian0/finance_report main",
    ):
        assert_app_version_ref_on_main(
            "v0.2.47",
            "staging",
            service="finance_report/app",
            repo="https://github.com/wangzitian0/finance_report.git",
            transport=fake_transport,
            sleep=lambda _s: None,
            max_attempts=1,
            repo_root=tmp_path,
        )


@pytest.mark.parametrize("transient_code", [500, 502, 503, 504])
def test_github_compare_status_retries_transient_5xx_then_succeeds(transient_code):
    """#1583: transient GitHub compare 5xx responses retry with exponential backoff."""
    from common.deploy.preflight import (
        _github_compare_status,
        assert_app_version_ref_on_main,
    )

    answers = [
        _CmpResp("", code=transient_code, text="Internal Server Error"),
        _CmpResp("behind", code=200),
    ]
    slept: list[float] = []
    assert_app_version_ref_on_main(
        "v0.2.58",
        "staging",
        service="finance_report/app",
        repo="https://github.com/wangzitian0/finance_report.git",
        token="tok",
        transport=lambda _url, **_kw: answers.pop(0),
        sleep=slept.append,
        now=lambda: 0.0,
        max_attempts=3,
    )
    assert slept == [1.0]
    assert answers == []

    # Non-5xx HTTP 404 is deterministic and must NOT retry
    not_found_slept: list[float] = []
    with pytest.raises(httpx.HTTPStatusError):
        _github_compare_status(
            "https://api.github.com/repos/o/r/compare/main...v1.0.0",
            {},
            anonymous=False,
            transport=lambda _url, **_kw: _CmpResp("", code=404),
            sleep=not_found_slept.append,
            now=lambda: 0.0,
            max_attempts=3,
        )
    assert not_found_slept == []


def test_github_compare_status_fails_closed_after_persistent_500():
    """#1583: persistent HTTP 500 caps backoff at 8s and raises HTTPStatusError."""
    from common.deploy.preflight import _github_compare_status

    slept: list[float] = []
    calls = 0

    def always_500(_url, **_kw):
        nonlocal calls
        calls += 1
        return _CmpResp("", code=500, text="Internal Server Error")

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        _github_compare_status(
            "https://api.github.com/repos/o/r/compare/main...v1.0.0",
            {},
            anonymous=False,
            transport=always_500,
            sleep=slept.append,
            now=lambda: 0.0,
            max_attempts=6,
        )
    assert exc_info.value.response.status_code == 500
    assert calls == 6
    assert slept == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_github_compare_status_retries_transient_transport_error_and_fails_closed_when_persistent():
    """#1583: transient httpx.TransportError retries; persistent TransportError raises."""
    from common.deploy.preflight import _github_compare_status

    # 1. Transient ConnectError followed by 200 succeeds
    events: list[object] = [
        httpx.ConnectError("connection reset"),
        _CmpResp("identical", code=200),
    ]
    slept: list[float] = []

    def flaky_transport(_url, **_kw):
        nxt = events.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    status = _github_compare_status(
        "https://api.github.com/repos/o/r/compare/main...v1.0.0",
        {},
        anonymous=False,
        transport=flaky_transport,
        sleep=slept.append,
        now=lambda: 0.0,
        max_attempts=3,
    )
    assert status == "identical"
    assert slept == [1.0]
    assert events == []

    # 2. Persistent ConnectError across all max_attempts raises
    slept_fail: list[float] = []
    with pytest.raises(httpx.ConnectError, match="network unreachable"):
        _github_compare_status(
            "https://api.github.com/repos/o/r/compare/main...v1.0.0",
            {},
            anonymous=False,
            transport=lambda _url, **_kw: (_ for _ in ()).throw(
                httpx.ConnectError("network unreachable")
            ),
            sleep=slept_fail.append,
            now=lambda: 0.0,
            max_attempts=3,
        )
    assert slept_fail == [1.0, 2.0]


# --- #1500 AC3: App fixed-env train SSOT (harness/repos.yaml + --bootstrap) ---


def test_assert_app_version_ref_matches_train_enforces_repos_yaml(tmp_path):
    from common.deploy.preflight import assert_app_version_ref_matches_train

    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: finance-report\n"
        "    role: external-application\n"
        "    release_tag: v0.2.47\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.80\n",
        encoding="utf-8",
    )

    # Matching tag passes
    assert_app_version_ref_matches_train(
        "truealpha/app", "v0.2.80", "staging", repo_root=tmp_path
    )

    # Mismatched tag fails closed without --bootstrap
    with pytest.raises(
        ValueError, match="does not match harness/repos.yaml release_tag"
    ):
        assert_app_version_ref_matches_train(
            "truealpha/app", "v0.2.79", "staging", repo_root=tmp_path
        )

    # Mismatched tag passes with bootstrap=True
    assert_app_version_ref_matches_train(
        "truealpha/app",
        "v0.2.79",
        "staging",
        bootstrap=True,
        repo_root=tmp_path,
    )


def test_assert_app_version_ref_matches_train_reads_iac_ref_from_git_history(
    tmp_path,
) -> None:
    """#1533: when iac_ref is an older tag/commit, assert_app_version_ref_matches_train
    reads harness/repos.yaml from that iac_ref rather than the newer working tree."""
    import subprocess
    from common.deploy.preflight import assert_app_version_ref_matches_train

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    repos_yaml = tmp_path / "harness" / "repos.yaml"
    repos_yaml.parent.mkdir(parents=True, exist_ok=True)
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.104\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "v3.1.35"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "tag", "v3.1.35"], cwd=tmp_path, check=True, capture_output=True
    )

    # Advance working tree to v0.2.105
    repos_yaml.write_text(
        "schema_version: 1\n"
        "repositories:\n"
        "  - id: truealpha\n"
        "    role: external-application\n"
        "    release_tag: v0.2.105\n",
        encoding="utf-8",
    )

    # Promoting v0.2.104 at iac_ref=v3.1.35 succeeds even though working tree is at v0.2.105
    assert_app_version_ref_matches_train(
        "truealpha/app",
        "v0.2.104",
        "prod",
        iac_ref="v3.1.35",
        repo_root=tmp_path,
    )
    # Promoting v0.2.105 at iac_ref=v3.1.35 fails because v3.1.35 sets release_tag to v0.2.104
    with pytest.raises(
        ValueError, match="does not match harness/repos.yaml release_tag 'v0.2.104'"
    ):
        assert_app_version_ref_matches_train(
            "truealpha/app",
            "v0.2.105",
            "prod",
            iac_ref="v3.1.35",
            repo_root=tmp_path,
        )


def test_deploy_v2_defaults_app_version_ref_from_repos_yaml_and_threads_bootstrap(
    monkeypatch, calls, capsys
):
    """#1500 (AC3): omitting --version-ref on staging/prod App deploy defaults to
    harness/repos.yaml release_tag, and --bootstrap threads through CLI -> deploy_v2."""
    monkeypatch.setattr(dv2, "default_version_ref", lambda svc: "v0.2.80")
    recorded_train_checks: list[tuple[str, str, str, bool]] = []

    def fake_train_guard(svc, vref, dtype, *, bootstrap=False, **_kw):
        recorded_train_checks.append((svc, vref, dtype, bootstrap))

    monkeypatch.setattr(dv2, "assert_app_version_ref_matches_train", fake_train_guard)
    monkeypatch.setattr(
        "common.deploy.dokploy_client.get_dokploy", lambda **_kw: object()
    )

    # 1. Default version_ref when omitted
    res = _deploy(service="truealpha/app", deploy_type="staging", version_ref="")
    assert res.detail["image_ref"] == "v0.2.80"
    assert calls["fixed"]["image_ref"] == "v0.2.80"
    assert recorded_train_checks[-1] == ("truealpha/app", "v0.2.80", "staging", False)

    # 2. CLI --bootstrap flag threads bootstrap=True
    rc = dv2.main(
        [
            "--service",
            "truealpha/app",
            "--type",
            "staging",
            "--version-ref",
            "v0.2.79",
            "--iac-ref",
            "v1.2.3",
            "--domain",
            "zitian.party",
            "--bootstrap",
        ]
    )
    assert rc == 0
    assert recorded_train_checks[-1] == ("truealpha/app", "v0.2.79", "staging", True)
    assert "[AUDIT] deploy_v2 bootstrap=True" in capsys.readouterr().err


def test_deploy_yml_retires_prod_dispatch_and_verifies_bootstrap_main_ancestry() -> (
    None
):
    """#1877: deploy.yml rejects direct prod dispatch fail-closed while preserving the
    production contract selector, and bootstrap checks origin/main ancestry before SSH."""
    import yaml

    wf = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2] / ".github/workflows/deploy.yml"
        ).read_text(encoding="utf-8")
    )
    on_block = wf.get("on", wf.get(True))
    type_input = on_block["workflow_dispatch"]["inputs"]["type"]
    assert type_input["options"] == ["staging", "preview"]
    assert "prod" not in type_input["options"]

    deploy_job = wf["jobs"]["deploy"]
    assert (
        deploy_job["environment"]
        == "${{ inputs.type == 'prod' && 'production' || 'staging' }}"
    )
    first_step = deploy_job["steps"][0]
    assert first_step.get("if") == "${{ inputs.type == 'prod' }}"
    assert "exit 1" in first_step["run"]
    assert "reconcile-iac-inputs.yml" in first_step["run"]

    bootstrap_steps = wf["jobs"]["bootstrap"]["steps"]
    checkout = next(
        s
        for s in bootstrap_steps
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout.get("with", {}).get("fetch-depth") == 0
    step_names = [s.get("name", "") for s in bootstrap_steps]
    ancestry_idx = next(
        i
        for i, s in enumerate(bootstrap_steps)
        if 'git merge-base --is-ancestor "$GITHUB_SHA" origin/main'
        in str(s.get("run", ""))
    )
    ssh_idx = next(
        i
        for i, name in enumerate(step_names)
        if "bootstrap" in name.lower() and i > ancestry_idx
    )
    assert ancestry_idx < ssh_idx


def test_component_digest_resolution_and_compose_compilation(monkeypatch):
    """#2373 Slice 1: _wait_for_image_dependencies collects digests and compose compilation pins @sha256 without hybrid tags."""
    import common.deploy.preflight as preflight
    from common.deploy.steps import app_rollout

    digest = "sha256:" + "e" * 64
    monkeypatch.setattr(
        preflight,
        "resolve_image_digest",
        lambda *, image, reference, registry: digest,
    )

    class _Spec:
        key = "todo_v4_16/app"
        image_repositories = ("ghcr.io/wangzitian0/infra2-canary-todo",)

    digests = preflight._wait_for_image_dependencies(
        _Spec(), "v4.16.9", timeout=0, poll_seconds=0
    )
    assert digests == {"ghcr.io/wangzitian0/infra2-canary-todo": digest}

    fields = app_rollout.rollout_source_fields(
        "todo_v4_16/app",
        branch="main",
        iac_ref="HEAD",
        component_digests=digests,
    )
    raw = fields["compose_file"]
    assert f"ghcr.io/wangzitian0/infra2-canary-todo@{digest}" in raw
    assert ":${IMAGE_TAG" not in raw
    assert "@sha256:" in raw

    assert app_rollout.service_exposes_health_digest("todo_v4_16/app") is True
    assert app_rollout.service_exposes_health_digest("todo_v4_17/app") is True
    assert app_rollout.service_exposes_health_digest("truealpha/app") is True
    assert app_rollout.service_exposes_health_digest("finance_report/app") is True
    # A Canary line below 4.16 does not expose the digest (the version threshold).
    assert app_rollout.service_exposes_health_digest("todo_v4_14/app") is False
