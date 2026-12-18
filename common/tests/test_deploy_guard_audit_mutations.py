"""Mutation-verified tests for #1123 config_hash and deploy_guard_audit blind spots.

Covers the 7 required mutation scenarios (1123-R4 / O1):
  1. Wildcard COPY (`COPY pyproject.t* /tmp/`) and multi-line `\\` continuations.
  2. `${VAR:-default}` and `${VAR-default}` in build context and bind-mount sources.
  3. `dockerfile:` pointing to a missing file raises FileNotFoundError / fails audit.
  4. Renaming `platform/12.alerting` to `platform/12_alerting` (unmapped compose + floor drop).
  5. Truncating `_SERVICE_ROOTS = ('bootstrap',)` fails audit on missing roots and floors.
  6. Rewriting `./` bind mounts and `context:` to bare `${VAR}` fails audit on input floor and Dockerfile canary.
  7. `main()` prints per-service-root compose and input counts on stdout.
"""

from __future__ import annotations

from pathlib import Path
import shutil

import pytest

from common.deploy import config_hash, deploy_guard_audit
from common.deploy.dependencies import fanout_coverage_violations


def _make_service_tree(
    root: Path,
    compose_text: str,
    dockerfile_text: str | None = None,
    extra_files: tuple[str, ...] = (),
) -> Path:
    service_dir = root / "platform" / "99.ghost"
    service_dir.mkdir(parents=True, exist_ok=True)
    compose = service_dir / "compose.yaml"
    compose.write_text(compose_text, encoding="utf-8")
    if dockerfile_text is not None:
        (service_dir / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    for rel in extra_files:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("payload\n", encoding="utf-8")
    return compose


def test_wildcard_copy_and_backslash_continuation_resolve_and_fail_on_unmatched_glob(
    tmp_path: Path,
) -> None:
    """Case 1: Wildcard COPY (`COPY pyproject.t* /tmp/`) and `\\` continuation resolve real files,
    flag undeclared repo-root fan-out violations, and fail closed when a glob matches 0 files."""
    compose = _make_service_tree(
        tmp_path,
        "services:\n"
        "  ghost:\n"
        "    build:\n"
        "      context: ../..\n"
        "      dockerfile: platform/99.ghost/Dockerfile\n",
        "FROM python:3.11-slim\n"
        "COPY \\\n"
        "  # comment inside continuation\n"
        "  pyproject.t* \\\n"
        "  common/a?.py \\\n"
        "  /tmp/\n",
        extra_files=("pyproject.toml", "common/a1.py"),
    )
    artifacts = config_hash._compose_artifact_files(
        str(compose), compose.read_text(encoding="utf-8")
    )
    assert (tmp_path / "pyproject.toml").resolve() in artifacts
    assert (tmp_path / "common/a1.py").resolve() in artifacts

    violations = fanout_coverage_violations([compose], manifest={}, root=tmp_path)
    assert violations == [
        "platform/ghost: common/a1.py",
        "platform/ghost: pyproject.toml",
    ]

    # Unmatched glob must fail closed rather than silently returning [].
    (tmp_path / "platform/99.ghost/Dockerfile").write_text(
        "FROM python:3.11-slim\nCOPY nonexistent_*.toml /tmp/\n",
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match="nonexistent_\\*\\.toml"):
        config_hash._compose_artifact_files(
            str(compose), compose.read_text(encoding="utf-8")
        )


def test_env_substituted_context_and_bind_mount_with_defaults_resolve_inputs(
    tmp_path: Path,
) -> None:
    """Case 2: `${VAR:-default}` and `${VAR-default}` in build context, dockerfile, and bind mounts
    resolve the default path and flag undeclared fan-out inputs."""
    compose = _make_service_tree(
        tmp_path,
        "services:\n"
        "  ghost:\n"
        "    build:\n"
        "      context: ${BUILD_CTX:-../..}\n"
        "      dockerfile: ${DOCKERFILE_PATH-platform/99.ghost/Dockerfile}\n"
        "    volumes:\n"
        "      - ${CONF_PATH:-../../common/shared.yaml}:/etc/shared.yaml:ro\n"
        "      - type: bind\n"
        "        source: ${LOCAL_PATH-./local.yaml}\n"
        "        target: /etc/local.yaml\n",
        "FROM python:3.11-slim\nCOPY ${LOCK_FILE:-uv.lock} /tmp/uv.lock\n",
        extra_files=("uv.lock", "common/shared.yaml", "platform/99.ghost/local.yaml"),
    )
    artifacts = config_hash._compose_artifact_files(
        str(compose), compose.read_text(encoding="utf-8")
    )
    assert (tmp_path / "uv.lock").resolve() in artifacts
    assert (tmp_path / "common/shared.yaml").resolve() in artifacts
    assert (tmp_path / "platform/99.ghost/local.yaml").resolve() in artifacts

    violations = fanout_coverage_violations([compose], manifest={}, root=tmp_path)
    assert violations == [
        "platform/ghost: common/shared.yaml",
        "platform/ghost: uv.lock",
    ]


def test_missing_explicit_dockerfile_raises_and_fails_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Case 3: A `dockerfile:` that points to a missing file raises FileNotFoundError and makes
    both `audit()` and `main()` fail closed."""
    compose = _make_service_tree(
        tmp_path,
        "services:\n"
        "  ghost:\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: Dockerfile.missing\n",
    )
    with pytest.raises(FileNotFoundError, match="Dockerfile.missing"):
        config_hash._compose_artifact_files(
            str(compose), compose.read_text(encoding="utf-8")
        )

    violations = deploy_guard_audit.audit(root=tmp_path)
    assert any("Dockerfile.missing" in v for v in violations)
    assert deploy_guard_audit.main(root=tmp_path) == 1
    assert "Dockerfile.missing" in capsys.readouterr().out


def test_renaming_service_dir_without_dot_fails_unmapped_and_floor_guards(
    tmp_path: Path,
) -> None:
    """Case 4: Renaming `platform/12.alerting` to `platform/12_alerting` is caught by both
    `find_unmapped_composes` and the `platform` per-root compose/input floor."""
    alerting_dir = tmp_path / "platform" / "12_alerting"
    alerting_dir.mkdir(parents=True)
    (alerting_dir / "compose.yaml").write_text(
        "services:\n  alerting:\n    image: alpine:3.19\n",
        encoding="utf-8",
    )
    unmapped = deploy_guard_audit.find_unmapped_composes(root=tmp_path)
    assert unmapped == ["platform/12_alerting/compose.yaml"]

    violations = deploy_guard_audit.floor_violations([], root=tmp_path)
    assert (
        "platform/12_alerting/compose.yaml: compose file does not map to a service key in service_key_from_path"
        in violations
    )
    platform_compose_floor = deploy_guard_audit._SERVICE_ROOT_FLOORS["platform"][0]
    assert any(
        v.startswith(
            f"platform: found 0 compose files, below floor {platform_compose_floor}"
        )
        for v in violations
    )
    platform_floor = deploy_guard_audit._SERVICE_ROOT_FLOORS["platform"][1]
    assert any(
        # `${DATA_PATH}` template mounts still count as inputs (#1438), so not exactly 0.
        v.startswith("platform: read ")
        and v.endswith(f"config-hash inputs, below floor {platform_floor}")
        for v in violations
    )


def test_truncating_service_roots_fails_audit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Case 5: Setting `_SERVICE_ROOTS = ('bootstrap',)` or emptying `_SERVICE_ROOT_FLOORS` fails `audit()` and `main()`."""
    monkeypatch.setattr(deploy_guard_audit, "_SERVICE_ROOTS", ("bootstrap",))
    violations = deploy_guard_audit.audit()
    assert any(
        "_SERVICE_ROOTS is missing required service roots" in v for v in violations
    )
    assert any(
        v.startswith("platform: found 0 compose files, below floor") for v in violations
    )
    assert deploy_guard_audit.main() == 1
    out = capsys.readouterr().out
    assert "_SERVICE_ROOTS is missing required service roots" in out

    monkeypatch.setattr(
        deploy_guard_audit,
        "_SERVICE_ROOTS",
        ("platform", "finance_report", "truealpha", "bootstrap"),
    )
    monkeypatch.setattr(deploy_guard_audit, "_SERVICE_ROOT_FLOORS", {})
    floor_errs = deploy_guard_audit.audit()
    assert any(
        "_SERVICE_ROOT_FLOORS is missing required service roots" in v
        for v in floor_errs
    )
    assert deploy_guard_audit.main() == 1

    # Zeroed floor values `(0, 0)` are also rejected so the guard cannot be vacuously neutralized.
    monkeypatch.setattr(
        deploy_guard_audit,
        "_SERVICE_ROOT_FLOORS",
        {
            "platform": (0, 0),
            "finance_report": (4, 8),
            "truealpha": (4, 9),
            "bootstrap": (4, 12),
        },
    )
    zero_floor_errs = deploy_guard_audit.audit()
    assert any(
        "_SERVICE_ROOT_FLOORS has non-positive floors: platform" in v
        for v in zero_floor_errs
    )

    # Truncating `_REQUIRED_SERVICE_ROOTS` itself is also caught.
    monkeypatch.setattr(
        deploy_guard_audit,
        "_SERVICE_ROOT_FLOORS",
        {
            "platform": (13, 350),
            "finance_report": (4, 8),
            "truealpha": (4, 9),
            "bootstrap": (4, 12),
        },
    )
    monkeypatch.setattr(deploy_guard_audit, "_REQUIRED_SERVICE_ROOTS", ("bootstrap",))
    req_errs = deploy_guard_audit.audit()
    assert any(
        "_REQUIRED_SERVICE_ROOTS is missing canonical roots" in v for v in req_errs
    )


def test_a_new_app_row_gets_its_floor_from_the_app_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor of an App root is one compose file for each stack directory of its row."""
    from common.deploy import dependencies
    from common.deploy.instance_names import load_app_rows

    table = tmp_path / "harness" / "apps.yaml"
    table.parent.mkdir()
    table.write_text(
        "schema_version: 1\napps:\n"
        "  - id: todo_v9_99\n"
        "    repository: infra2-sdk\n"
        "    path: canary/todo\n"
        "    stores: {postgres: shared, redis: shared}\n"
        "    images: [infra2-canary-todo]\n"
        "  - id: shop\n"
        "    repository: shop\n"
        "    path: .\n"
        "    stores: {postgres: own}\n"
        "    images: [shop-app]\n"
        "    companions: [worker]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dependencies, "_ROOT", tmp_path)
    roots = dependencies.canonical_service_roots()
    assert roots == ("platform", "todo_v9_99", "shop", "bootstrap")
    # The audit reads the roots when it is imported: read them again from this table.
    for name in (
        "_CANONICAL_SERVICE_ROOTS",
        "_SERVICE_ROOTS",
        "_REQUIRED_SERVICE_ROOTS",
    ):
        monkeypatch.setattr(deploy_guard_audit, name, roots)
    monkeypatch.setattr(
        deploy_guard_audit, "load_app_rows", lambda: load_app_rows(table)
    )

    floors = deploy_guard_audit.service_root_floors()
    assert floors["todo_v9_99"] == (1, 0)
    assert floors["shop"] == (3, 0)  # postgres, app, worker
    empty = deploy_guard_audit.floor_violations([], root=tmp_path)
    assert "todo_v9_99: found 0 compose files, below floor 1" in empty
    assert "shop: found 0 compose files, below floor 3" in empty
    assert not any("_SERVICE_ROOT_FLOORS is missing" in v for v in empty)

    for stack in (
        "todo_v9_99/todo_v9_99/10.app",
        "shop/shop/10.app",
        "shop/shop/01.postgres",
    ):
        compose = tmp_path / stack / "compose.yaml"
        compose.parent.mkdir(parents=True)
        compose.write_text(
            "services:\n  app:\n    image: alpine:3.20\n", encoding="utf-8"
        )
    composes = deploy_guard_audit.find_service_composes(root=tmp_path)
    assert len(composes) == 3
    present = deploy_guard_audit.floor_violations(composes, root=tmp_path)
    assert not any(v.startswith("todo_v9_99") for v in present)
    # Two of the three stack directories of `shop` hold a compose file.
    assert "shop: found 2 compose files, below floor 3" in present


def test_app_floors_have_no_entry_to_delete_and_infra_roots_need_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from common.deploy.instance_names import load_app_rows

    rows = load_app_rows()
    floors = deploy_guard_audit.service_root_floors()
    assert set(floors) == set(deploy_guard_audit._CANONICAL_SERVICE_ROOTS)
    assert set(deploy_guard_audit._SERVICE_ROOT_FLOORS) == {"platform", "bootstrap"}
    for row in rows:
        assert floors[row.id] == (len(row.owners), 0)

    # An App with more than one stack directory fails when one compose file is gone.
    larger = next(row for row in rows if len(row.owners) > 1)
    counts = dict(floors)
    counts[larger.id] = (len(larger.owners) - 1, 0)
    assert (
        f"{larger.id}: found {len(larger.owners) - 1} compose files, "
        f"below floor {len(larger.owners)}"
    ) in deploy_guard_audit.floor_violations([], root=tmp_path, counts=counts)

    # `platform` and `bootstrap` are not Apps: without an entry they are missing.
    monkeypatch.setattr(deploy_guard_audit, "_SERVICE_ROOT_FLOORS", {})
    violations = deploy_guard_audit.floor_violations([], root=tmp_path)
    assert (
        "_SERVICE_ROOT_FLOORS is missing required service roots: platform, bootstrap"
        in violations
    )
    assert not any(v.startswith(("platform:", "bootstrap:")) for v in violations)
    # The floor of an App does not come from an entry, so it is still checked.
    assert (
        f"{larger.id}: found 0 compose files, below floor {len(larger.owners)}"
        in violations
    )


def test_an_app_directory_with_no_row_is_a_finding(tmp_path: Path) -> None:
    """The audit reads the roots of the App table: a directory it would skip is reported."""
    for stack in ("ghost/ghost/10.app", "notes/notes/drafts", "tools/other/10.app"):
        compose = tmp_path / stack / "compose.yaml"
        compose.parent.mkdir(parents=True)
        compose.write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")

    assert deploy_guard_audit.unlisted_app_roots(tmp_path) == ["ghost"]
    assert deploy_guard_audit.unlisted_app_roots() == []
    violations = deploy_guard_audit.floor_violations([], root=tmp_path)
    assert any(v.startswith("ghost: laid out as an App") for v in violations)


def test_rewriting_mounts_and_contexts_to_bare_var_fails_dockerfile_canary_and_floors(
    tmp_path: Path,
) -> None:
    """Case 6: Rewriting `./` bind mounts and `context:` to bare `${VAR}` (no default) drops inputs
    to 0 and triggers both `dockerfile_canary_violations` and per-root input floor failures."""
    for sr in ("platform", "finance_report", "truealpha", "bootstrap"):
        shutil.copytree(
            deploy_guard_audit.ROOT / sr,
            tmp_path / sr,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )

    composes = deploy_guard_audit.find_service_composes(root=tmp_path)
    for compose in composes:
        text = compose.read_text(encoding="utf-8")
        mutated = (
            text.replace("context: ../..", "context: ${UNSET_CTX}")
            .replace("context: .", "context: ${UNSET_CTX}")
            .replace("build: .", "build: ${UNSET_CTX}")
            .replace("- ./", "- ${UNSET_MOUNT}/")
        )
        compose.write_text(mutated, encoding="utf-8")

    canary_hits = deploy_guard_audit.dockerfile_canary_violations(
        composes, root=tmp_path
    )
    # Alerting has no `build:`: the hash reads the inputs of its CI-built image (#1822).
    assert not any(h.startswith("platform/12.alerting:") for h in canary_hits)
    assert (
        "bootstrap/06.iac_runner: has Dockerfile but config hash reads 0 inputs"
        in canary_hits
    )

    violations = deploy_guard_audit.floor_violations(composes, root=tmp_path)
    platform_floor = deploy_guard_audit._SERVICE_ROOT_FLOORS["platform"][1]
    assert any(
        # `${DATA_PATH}` template mounts still count as inputs (#1438), so not exactly 0.
        v.startswith("platform: read ")
        and v.endswith(f"config-hash inputs, below floor {platform_floor}")
        for v in violations
    )
    assert deploy_guard_audit.main(root=tmp_path) == 1

    # Also verify a service with a custom `dockerfile: Dockerfile.custom` (and no literal `Dockerfile`) is caught by the canary when its context is unresolvable.
    custom_dir = tmp_path / "platform" / "98.custom_build"
    custom_dir.mkdir(parents=True)
    (custom_dir / "Dockerfile.custom").write_text(
        "FROM alpine:3.19\n", encoding="utf-8"
    )
    custom_compose = custom_dir / "compose.yaml"
    custom_compose.write_text(
        "services:\n  custom:\n    build:\n      context: ${UNSET_CTX}\n      dockerfile: Dockerfile.custom\n",
        encoding="utf-8",
    )
    assert deploy_guard_audit.dockerfile_canary_violations(
        [custom_compose], root=tmp_path
    ) == ["platform/98.custom_build: has Dockerfile but config hash reads 0 inputs"]
    assert deploy_guard_audit.dockerfile_canary_violations([], root=tmp_path) == [
        "dockerfile canary checked 0 composes; nothing to scan"
    ]


def test_audit_cli_includes_vault_agent_template_and_prints_per_root_breakdown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Case 7: `find_service_composes()` includes `bootstrap/templates/vault-agent.compose.yaml`,
    and `main()` exits 0 while printing each service root's counts."""
    composes = deploy_guard_audit.find_service_composes()
    rels = {c.relative_to(deploy_guard_audit.ROOT).as_posix() for c in composes}
    assert "bootstrap/templates/vault-agent.compose.yaml" in rels
    assert "finance_report/finance_report/10.app/compose.yaml" in rels
    assert "truealpha/truealpha/10.app/compose.yaml" in rels
    assert deploy_guard_audit.find_unmapped_composes() == []

    assert deploy_guard_audit.main() == 0
    out = capsys.readouterr().out
    for sr in ("platform", "finance_report", "truealpha", "bootstrap"):
        assert f"  {sr}: " in out
        assert "compose files," in out
        assert "inputs" in out


def test_recorded_check_cli_corrupt_report_and_scheduled_audit_crash_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1590/#2193: `cli()` records pass/fail/skipped checks, corrupt or missing reports remain
    unevaluated (`['']` / `observed_all_clean=False`), and a crashed `--run-scheduled-audit`
    step without a `staging.provider_regression` `StageRecord` surfaces `guard:scheduled-app-audit`."""
    import json
    import sys
    from common.core._sdk_wire import CheckVerdict, StageRecord

    guard_report = tmp_path / "guard-report.json"
    stage_dir = tmp_path / "stage-records"
    env = {
        deploy_guard_audit.REPORT_ENV: str(guard_report),
        "STAGE_RECORD_DIR": str(stage_dir),
    }
    monkeypatch.setenv(deploy_guard_audit.REPORT_ENV, str(guard_report))
    monkeypatch.setenv("STAGE_RECORD_DIR", str(stage_dir))

    # Both missing -> nothing observed, all unevaluated (`[""]`)
    assert deploy_guard_audit.unevaluated_prefixes(env) == [""]
    assert deploy_guard_audit.observed_all_clean(env) is False

    # Corrupt JSON in both -> treated safely as empty/unreadable, never clean
    guard_report.write_text("{corrupt", encoding="utf-8")
    stage_dir.mkdir(exist_ok=True)
    corrupt_record = stage_dir / "stage-staging.provider_regression-post-sha-abc.json"
    corrupt_record.write_text("{corrupt", encoding="utf-8")
    assert deploy_guard_audit.unevaluated_prefixes(env) == [""]
    assert deploy_guard_audit.observed_all_clean(env) is False

    # `--skip-check` records skipped status and keeps that guard prefix unevaluated
    assert (
        deploy_guard_audit.cli(
            ["--skip-check", "guard:dokploy-autodeploy", "missing-api-key"]
        )
        == 0
    )
    assert "guard:dokploy-autodeploy" in deploy_guard_audit.unevaluated_prefixes(env)

    # `--record-check` forwards non-zero exit code and records `exited <code>` on empty output
    rc = deploy_guard_audit.cli(
        [
            "--record-check",
            "guard:scheduled-app-audit",
            "scheduled App runtime audits",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(3)",
        ]
    )
    assert rc == 3
    # When `StageRecord` is corrupt/missing, the crashed runner step itself surfaces
    pairs = deploy_guard_audit.confirmed_finding_pairs(env)
    assert pairs == [
        (
            "guard:scheduled-app-audit",
            "- guard:scheduled-app-audit: scheduled App runtime audits: exited 3",
        )
    ]

    # Once `StageRecord` contains a concrete failing `app-hook:*` check, granular key wins
    rec = StageRecord(
        env="staging.provider_regression",
        phase="post",
        subject="sha:abc",
        ref="refs/heads/main",
        event="schedule",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/8",
        started_at="2026-11-01T00:00:00Z",
        finished_at="2026-11-01T00:01:00Z",
        checks=(
            CheckVerdict(
                "finance_report/app:scheduled_audit",
                False,
                "[v0.1.0] smoke failed",
            ),
        ),
    )
    corrupt_record.write_text(json.dumps(rec.to_dict()), encoding="utf-8")
    assert deploy_guard_audit.confirmed_finding_pairs(env) == [
        (
            "app-hook:finance_report/app:scheduled_audit:staging",
            "- finance_report/app [scheduled_audit @ v0.1.0]: smoke failed",
        )
    ]


def test_hook_items_from_stage_record_does_not_drop_services_after_non_colon_check() -> (
    None
):
    """A non-colon check must not return early and hide subsequent failing services."""
    from common.core._sdk_wire import CheckVerdict, StageRecord

    rec = StageRecord(
        env="staging.provider_regression",
        phase="post",
        subject="sha:abc",
        ref="refs/heads/main",
        event="schedule",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/9",
        started_at="2026-11-01T00:00:00Z",
        finished_at="2026-11-01T00:01:00Z",
        checks=(
            CheckVerdict("scheduled_audit", False, "runner precheck failed"),
            CheckVerdict(
                "truealpha/app:ai_provider",
                False,
                "[v0.3.57] provider timeout",
            ),
        ),
    )
    items = deploy_guard_audit._hook_items_from_stage_record(rec)
    assert [i["service"] for i in items] == ["scheduled_audit", "truealpha/app"]
    assert all(i["status"] == "fail" for i in items)


def test_app_hook_pair_surfaces_multiple_failed_checks_without_skipped() -> None:
    """Multiple failed sub-checks appear together as failed=[...] while skipped checks stay out."""
    key, detail = deploy_guard_audit.app_hook_pair(
        {
            "service": "finance_report/app",
            "slot": "scheduled_audit",
            "environment": "staging",
            "version_ref": "v0.2.99",
            "summary": "scheduled_audit partial pass",
            "checks": [
                {"name": "audit_replay", "ok": False, "skipped": False},
                {"name": "core_journey", "ok": True, "skipped": False},
                {"name": "pdf_corpus_oracle", "ok": False, "skipped": False},
                {"name": "financial_scenario_benchmark", "ok": False, "skipped": True},
            ],
        }
    )
    assert key == "app-hook:finance_report/app:scheduled_audit:staging"
    assert (
        detail
        == "- finance_report/app [scheduled_audit @ v0.2.99]: failed=[audit_replay, pdf_corpus_oracle]; scheduled_audit partial pass"
    )


def test_recorded_check_findings_are_the_identity_of_a_page(tmp_path: Path) -> None:
    """#2181: each red part is one finding key. A check that names no part keeps its key."""
    import json
    import sys

    report = tmp_path / "guard.json"
    env = {deploy_guard_audit.REPORT_ENV: str(report)}
    key = "guard:canary-verify-staging"
    write = (
        "import sys; sys.path.insert(0, {root!r});"
        "from common.deploy.deploy_guard_audit import write_findings;"
        "write_findings({findings!r}); raise SystemExit({code})"
    )

    def run(findings: dict[str, str], code: int) -> list[tuple[str, str]]:
        source = write.format(
            root=str(deploy_guard_audit.ROOT), findings=findings, code=code
        )
        rc = deploy_guard_audit.run_recorded_check(
            key, "canary", [sys.executable, "-c", source], env=env
        )
        assert rc == code
        return deploy_guard_audit.confirmed_finding_pairs(env, include_hooks=False)

    assert run({"v4-15:llm": "no provider", "v4-14:logs": ""}, 1) == [
        (f"{key}:v4-14:logs", f"- {key}:v4-14:logs: {key}:v4-14:logs"),
        (f"{key}:v4-15:llm", f"- {key}:v4-15:llm: no provider"),
    ]
    (only,) = run({}, 1)
    assert only[0] == key
    assert "findings" not in json.loads(report.read_text())["checks"][key]
    assert run({"v4-15:llm": "stale"}, 0) == []


def test_run_recorded_check_streams_and_captures_live_subprocess(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Default subprocess runner streams via _tee_run and records non-zero exit tails."""
    import json
    import sys

    guard_report = tmp_path / "guard-stream.json"
    env = {deploy_guard_audit.REPORT_ENV: str(guard_report)}

    rc_ok = deploy_guard_audit.run_recorded_check(
        "guard:stream-ok",
        "stream check",
        [
            sys.executable,
            "-c",
            "import sys; print('stream-out'); print('stream-err', file=sys.stderr)",
        ],
        env=env,
    )
    assert rc_ok == 0
    captured_ok = capsys.readouterr()
    assert "stream-out" in captured_ok.out
    assert "stream-err" in captured_ok.err

    rc_fail = deploy_guard_audit.run_recorded_check(
        "guard:stream-fail",
        "failing stream check",
        [
            sys.executable,
            "-c",
            "import sys; print('boom-err', file=sys.stderr); raise SystemExit(2)",
        ],
        env=env,
    )
    assert rc_fail == 2
    saved = json.loads(guard_report.read_text(encoding="utf-8"))
    assert saved["checks"]["guard:stream-ok"] == {
        "status": "pass",
        "summary": "stream check",
    }
    assert saved["checks"]["guard:stream-fail"] == {
        "status": "fail",
        "summary": "failing stream check: boom-err",
    }


def test_ops_checks_audit_job_records_staging_canary_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4: ops-checks.yml audit job invokes tools.canary_verify via --record-check
    and deploy_guard_audit surfaces fail/skip outcomes for guard:canary-verify-staging."""
    import sys

    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    wf = yaml.safe_load(
        (repo_root / ".github/workflows/ops-checks.yml").read_text(encoding="utf-8")
    )
    audit_job = wf["jobs"]["audit"]
    assert "INFRA2_WATCHDOG_SSH_HOST" not in audit_job["env"]
    # A segment of the audit holds no SSH key; the report job verifies Canary (#2545).
    assert "INFRA2_WATCHDOG_SSH_HOST" not in wf["jobs"]["scheduled-app-audit"]["env"]
    scheduled_app_audit_job = wf["jobs"]["scheduled-app-audit-report"]
    env = scheduled_app_audit_job["env"]
    assert env["INFRA2_WATCHDOG_SSH_HOST"] == "${{ secrets.INFRA2_WATCHDOG_SSH_HOST }}"
    assert env["INFRA2_WATCHDOG_SSH_USER"] == "${{ secrets.INFRA2_WATCHDOG_SSH_USER }}"
    assert (
        env["INFRA2_WATCHDOG_SSH_PRIVATE_KEY"]
        == "${{ secrets.INFRA2_WATCHDOG_SSH_PRIVATE_KEY }}"
    )
    steps = scheduled_app_audit_job["steps"]
    verify_step = next(
        s for s in steps if s.get("name") == "Verify Canary Todo reality (staging)"
    )
    run_script = verify_step["run"]
    assert (
        "--record-check guard:canary-verify-staging" in run_script
        and "python -m tools.canary_verify --env staging --require-platform-deps"
        in run_script
    )
    assert "--skip-check guard:canary-verify-staging missing-ssh-key" in run_script

    assert "guard:canary-verify-staging" in deploy_guard_audit.ALL_GUARD_KEYS
    guard_report = tmp_path / "guard-canary-report.json"
    report_env = {deploy_guard_audit.REPORT_ENV: str(guard_report)}
    monkeypatch.setenv(deploy_guard_audit.REPORT_ENV, str(guard_report))

    assert (
        deploy_guard_audit.cli(
            ["--skip-check", "guard:canary-verify-staging", "missing-ssh-key"]
        )
        == 0
    )
    assert "guard:canary-verify-staging" in deploy_guard_audit.unevaluated_prefixes(
        report_env
    )

    rc = deploy_guard_audit.cli(
        [
            "--record-check",
            "guard:canary-verify-staging",
            "Canary Todo staging reality verification",
            "--",
            sys.executable,
            "-c",
            "import sys; print('logs pillar failed', file=sys.stderr); raise SystemExit(1)",
        ]
    )
    assert rc == 1
    assert "guard:canary-verify-staging" not in deploy_guard_audit.unevaluated_prefixes(
        report_env
    )
    assert deploy_guard_audit.observed_all_clean(report_env) is False
    assert deploy_guard_audit.confirmed_finding_pairs(report_env) == [
        (
            "guard:canary-verify-staging",
            "- guard:canary-verify-staging: Canary Todo staging reality verification: logs pillar failed",
        )
    ]


def _segment_record(*checks):
    from common.core._sdk_wire import StageRecord

    return StageRecord(
        env="staging.provider_regression",
        phase="post",
        subject="sha:abc",
        ref="refs/heads/main",
        event="schedule",
        run_url="https://github.com/wangzitian0/infra2/actions/runs/9",
        started_at="2026-11-01T00:00:00Z",
        finished_at="2026-11-01T00:01:00Z",
        checks=checks,
    )


def test_hook_results_read_every_segment_record_of_the_run(tmp_path: Path) -> None:
    """#2545: the report job downloads one record per segment, each into its own directory
    and with one file name; the findings of all segments count, not only the last file."""
    import json

    from common.core._sdk_wire import CheckVerdict

    name = "stage-staging.provider_regression-post-sha-abc.json"
    first = tmp_path / f"{name[:-5]}-0" / name
    second = tmp_path / f"{name[:-5]}-1" / name
    for path, record in (
        (
            first,
            _segment_record(CheckVerdict("svc/app:a", False, "[v1.0.0] a broke")),
        ),
        (
            second,
            _segment_record(
                CheckVerdict("svc/app:b", True, "[v1.0.0] ok"),
                CheckVerdict("other/app:c", False, "[v2.0.0] c broke"),
            ),
        ),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    items = deploy_guard_audit._load_hook_results(hook_result_path=tmp_path)
    by_service = {item["service"]: item for item in items or ()}
    assert sorted(by_service) == ["other/app", "svc/app"]
    assert [c["name"] for c in by_service["svc/app"]["checks"]] == ["a", "b"]
    assert by_service["svc/app"]["status"] == "fail"
    assert by_service["svc/app"]["summary"] == "a broke"
    assert by_service["other/app"]["status"] == "fail"

    # One unreadable record makes the whole view unknown, so no page resolves on half of it.
    second.write_text("{corrupt", encoding="utf-8")
    assert deploy_guard_audit._load_hook_results(hook_result_path=tmp_path) is None


def test_merge_reports_fails_a_check_that_any_segment_failed(tmp_path: Path) -> None:
    """#2545: one report from the segment reports; a fail of any segment wins, and the
    summaries and findings of each segment stay."""
    import json

    first = {
        "checks": {
            "guard:scheduled-app-audit": {"status": "pass", "summary": "audits"},
            "guard:x": {"status": "skipped", "summary": "missing-key"},
        }
    }
    second = {
        "checks": {
            "guard:scheduled-app-audit": {
                "status": "fail",
                "summary": "audits: exited 1",
                "findings": {"svc/app": "a broke"},
            },
        }
    }
    third = {
        "checks": {
            "guard:scheduled-app-audit": {
                "status": "fail",
                "summary": "audits: exited 2",
                "findings": {"other/app": "c broke"},
            },
        }
    }
    merged = deploy_guard_audit.merge_reports({"s0": first, "s1": second, "s2": third})
    entry = merged["checks"]["guard:scheduled-app-audit"]
    assert entry["status"] == "fail"
    assert entry["summary"] == "audits: exited 1; audits: exited 2"
    assert entry["findings"] == {"svc/app": "a broke", "other/app": "c broke"}
    assert sorted(entry["segments"]) == ["s0", "s1", "s2"]
    assert entry["segments"]["s0"]["status"] == "pass"
    assert merged["checks"]["guard:x"]["status"] == "skipped"
    passing = deploy_guard_audit.merge_reports({"s0": first, "s1": first})
    assert passing["checks"]["guard:scheduled-app-audit"]["status"] == "pass"

    # The merge step writes the merged report where the page steps read it.
    env, plan = _planned_run(tmp_path, {0: first, 1: second}, records={0, 1})
    assert deploy_guard_audit.merge_report_files(*_dirs(tmp_path), plan, env=env) == 0
    saved = json.loads(Path(env[deploy_guard_audit.REPORT_ENV]).read_text("utf-8"))
    assert saved["checks"]["guard:scheduled-app-audit"]["status"] == "fail"
    assert "unevaluated" not in saved
    assert deploy_guard_audit.confirmed_finding_pairs(
        env, keys=("guard:scheduled-app-audit",), include_hooks=False
    ) == [
        (
            "guard:scheduled-app-audit:svc/app",
            "- guard:scheduled-app-audit:svc/app: a broke",
        )
    ]


def _dirs(root: Path) -> tuple[Path, Path]:
    return root / "segments", root / "stage-records"


def _planned_run(
    root: Path, reports: dict, *, records: set[int], attempt: int = 1
) -> tuple[dict[str, str], str]:
    """Two planned segments, of `a/app` and `b/app`; ``reports`` and ``records`` say what
    arrived of each in run attempt ``attempt``, by plan position, as the report job
    downloads it."""
    import json

    segments_dir, records_dir = _dirs(root)
    plan = [
        {"service": "a/app", "label": "a/app 1", "position": 0, "checks": ["x"]},
        {"service": "b/app", "label": "b/app 1", "position": 1, "checks": ["y"]},
    ]
    for position, report in reports.items():
        folder = (
            segments_dir
            / f"{deploy_guard_audit.SEGMENT_ARTIFACT_PREFIX}{position}-{attempt}"
        )
        folder.mkdir(parents=True)
        (folder / "deploy-guard-audit-report.json").write_text(
            report if isinstance(report, str) else json.dumps(report), encoding="utf-8"
        )
    from common.core._sdk_wire import CheckVerdict

    name = "stage-staging.provider_regression-post-sha-abc"
    for position in records:
        folder = records_dir / f"{name}-{position}-{attempt}"
        folder.mkdir(parents=True)
        service = plan[position % 2]["service"]
        record = _segment_record(CheckVerdict(f"{service}:x", True, "[v1.0.0] ok"))
        (folder / f"{name}.json").write_text(
            json.dumps(record.to_dict()), encoding="utf-8"
        )
    target = root / "deploy-guard-audit-report.json"
    env = {
        deploy_guard_audit.REPORT_ENV: str(target),
        "STAGE_RECORD_DIR": str(records_dir),
    }
    return env, json.dumps(plan)


@pytest.mark.parametrize(
    ("arrived", "records", "lost", "missing"),
    [
        ({0: "ok"}, {0, 1}, "b/app#1", "report"),  # no report: timeout, lost runner
        ({0: "ok", 1: "{corrupt"}, {0, 1}, "b/app#1", "report"),
        ({0: "ok", 1: "ok"}, {0}, "b/app#1", "stage record"),
        ({0: "ok", 1: "ok"}, {1, 11}, "a/app#1", "stage record"),  # 11 is not 1
    ],
)
def test_a_planned_segment_that_sent_nothing_fails_and_stays_unevaluated(
    tmp_path: Path, arrived: dict, records: set[int], lost: str, missing: str
) -> None:
    """#2545: the report of a lost segment never reads as a pass. The audit check fails
    with a finding that names the segment, and its App hook key stays unevaluated, so a
    page of that service cannot resolve on the other segments alone."""
    import json

    green = {
        "checks": {"guard:scheduled-app-audit": {"status": "pass", "summary": "ok"}}
    }
    reports = {k: (green if v == "ok" else v) for k, v in arrived.items()}
    env, plan = _planned_run(tmp_path, reports, records=records)
    assert deploy_guard_audit.merge_report_files(*_dirs(tmp_path), plan, env=env) == 1
    saved = json.loads(Path(env[deploy_guard_audit.REPORT_ENV]).read_text("utf-8"))
    entry = saved["checks"]["guard:scheduled-app-audit"]
    assert entry["status"] == "fail"
    # The Canary step of the report job then records its own check.
    deploy_guard_audit.record_check("guard:canary-verify-staging", "pass", env=env)
    service = lost.split("#")[0]
    assert entry["findings"] == {
        lost: f"segment {service} 1: no readable {missing} arrived"
    }
    assert saved["unevaluated"] == sorted(
        [f"app-hook:{service}:", "guard:scheduled-app-audit"]
    )
    keys = deploy_guard_audit.RUNTIME_GUARD_KEYS
    # Only the lost segment is unknown: the arrived records still count.
    assert deploy_guard_audit.unevaluated_prefixes(env, keys=keys) == [
        "app-hook:" + service + ":",
        "guard:scheduled-app-audit",
    ]
    assert ("guard:scheduled-app-audit:" + lost) in dict(
        deploy_guard_audit.confirmed_finding_pairs(env, keys=keys)
    )
    assert deploy_guard_audit.observed_all_clean(env, keys=keys) is False


@pytest.mark.parametrize("plan", ["", "[]", "{corrupt"])
def test_a_failed_or_empty_plan_leaves_everything_unevaluated(
    tmp_path: Path, plan: str
) -> None:
    import json

    env, _plan = _planned_run(tmp_path, {}, records=set())
    assert deploy_guard_audit.merge_report_files(*_dirs(tmp_path), plan, env=env) == 1
    saved = json.loads(Path(env[deploy_guard_audit.REPORT_ENV]).read_text("utf-8"))
    assert saved["unevaluated"] == [""]
    assert saved["checks"]["guard:scheduled-app-audit"]["status"] == "fail"
    assert "" in deploy_guard_audit.unevaluated_prefixes(
        env, keys=deploy_guard_audit.RUNTIME_GUARD_KEYS
    )
    assert deploy_guard_audit.confirmed_finding_pairs(
        env, keys=deploy_guard_audit.RUNTIME_GUARD_KEYS
    ) == [
        (
            "guard:scheduled-app-audit:plan",
            "- guard:scheduled-app-audit:plan: the plan of the audit segments failed or is empty",
        )
    ]


def test_a_rerun_reads_only_the_artifacts_of_its_own_attempt(tmp_path: Path) -> None:
    """#2545: attempt 1 of segment `b/app 1` sent its files; attempt 2 sent none. The merge
    of attempt 2 never reads the old files: the segment is lost."""
    import json

    green = {"checks": {"guard:scheduled-app-audit": {"status": "pass"}}}
    _planned_run(tmp_path, {0: green, 1: green}, records={0, 1}, attempt=1)
    env, plan = _planned_run(tmp_path, {0: green}, records={0}, attempt=2)
    merge = deploy_guard_audit.merge_report_files
    assert merge(*_dirs(tmp_path), plan, attempt="1", env=env) == 0
    assert merge(*_dirs(tmp_path), plan, attempt="2", env=env) == 1
    saved = json.loads(Path(env[deploy_guard_audit.REPORT_ENV]).read_text("utf-8"))
    assert saved["checks"]["guard:scheduled-app-audit"]["findings"] == {
        "b/app#1": "segment b/app 1: no readable report arrived"
    }
    assert "app-hook:b/app:" in saved["unevaluated"]


def test_a_segment_whose_release_moved_is_unevaluated_and_not_red(
    tmp_path: Path,
) -> None:
    """#2545: the pin of `b/app` moved before its segment ran. The segment wrote no stage
    record and marked `b/app` unevaluated: the merge passes, names no finding, and keeps
    `b/app` unevaluated, so neither a page nor a resolve follows from it."""
    import json

    green = {"checks": {"guard:scheduled-app-audit": {"status": "pass"}}}
    env, plan = _planned_run(tmp_path, {0: green, 1: green}, records={0})
    moved_report = (
        _dirs(tmp_path)[0]
        / f"{deploy_guard_audit.SEGMENT_ARTIFACT_PREFIX}1-1"
        / "deploy-guard-audit-report.json"
    )
    reason = "release moved from v1.0.0 to v1.0.1 during the audit"
    deploy_guard_audit.record_unevaluated(
        {"b/app": reason}, env={deploy_guard_audit.REPORT_ENV: str(moved_report)}
    )
    assert deploy_guard_audit.merge_report_files(*_dirs(tmp_path), plan, env=env) == 0
    saved = json.loads(Path(env[deploy_guard_audit.REPORT_ENV]).read_text("utf-8"))
    assert saved["checks"]["guard:scheduled-app-audit"] == {
        "status": "pass",
        "summary": "",
        "segments": {"a/app 1": {"status": "pass"}, "b/app 1": {"status": "pass"}},
    }
    assert saved["unevaluated"] == ["app-hook:b/app:", "guard:scheduled-app-audit"]
    assert saved["unevaluated_reasons"] == {"b/app": reason}
    deploy_guard_audit.record_check("guard:canary-verify-staging", "pass", env=env)
    keys = deploy_guard_audit.RUNTIME_GUARD_KEYS
    assert deploy_guard_audit.confirmed_finding_pairs(env, keys=keys) == []
    assert deploy_guard_audit.unevaluated_prefixes(env, keys=keys) == [
        "app-hook:b/app:",
        "guard:scheduled-app-audit",
    ]
