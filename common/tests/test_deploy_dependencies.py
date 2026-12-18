"""Tests for the deploy dependency graph (fan-out + necessity audit).

Covers #267 / #261 P2: common/ must NOT fan out to all services, own-dir and
declared deps must select exactly the right services, and the autoDeploy audit
must flag non-allowlisted Dokploy-native triggers.
"""

import pytest

from common.deploy.dependencies import (
    autodeploy_violations,
    config_hash_input_count,
    explain_fanout,
    fanout_coverage_violations,
    load_dependency_manifest,
    match_changed_services,
    service_key_from_path,
)


def test_service_key_from_path_layouts():
    assert (
        service_key_from_path("platform/24.openpanel/compose.yaml")
        == "platform/openpanel"
    )
    assert (
        service_key_from_path("finance_report/finance_report/10.app/compose.yaml")
        == "finance_report/app"
    )
    # the missing truealpha branch made v1.1.23's reconcile drop
    # truealpha/truealpha/10.app/* changes on the floor (no auto-promotion)
    assert (
        service_key_from_path("truealpha/truealpha/10.app/vault-policy.hcl")
        == "truealpha/app"
    )
    assert (
        service_key_from_path("truealpha/truealpha/01.postgres/compose.yaml")
        == "truealpha/postgres"
    )
    # bootstrap dirs use dashes in the service key
    assert (
        service_key_from_path("bootstrap/01.dokploy_install/x.sh")
        == "bootstrap/dokploy-install"
    )
    # tooling / shared / root paths own no service
    assert service_key_from_path("common/deploy/deployer.py") is None
    assert service_key_from_path("tools/x.py") is None
    assert service_key_from_path("common/foo.py") is None
    assert service_key_from_path("moon.yml") is None


def test_libs_change_fans_out_to_nothing():
    # The whole point: a shared-tooling change must NOT redeploy every service.
    assert match_changed_services(["common/deploy/deployer.py"], manifest={}) == set()
    assert match_changed_services(["tools/dokploy_env.py"], manifest={}) == set()


def test_own_dir_change_selects_only_that_service():
    affected = match_changed_services(
        ["platform/24.openpanel/env.manifest.json"], manifest={}
    )
    assert affected == {"platform/openpanel"}


def test_markdown_docs_never_fan_out_to_services():
    assert service_key_from_path("platform/12.alerting/README.md") is None
    assert (
        service_key_from_path("finance_report/finance_report/10.app/NOTES.MD") is None
    )
    assert (
        match_changed_services(
            [
                "platform/12.alerting/README.md",
                "finance_report/finance_report/10.app/README.md",
                "docs/ssot/README.md",
            ],
            manifest={},
        )
        == set()
    )
    decision = explain_fanout(
        ["platform/12.alerting/README.md", "platform/12.alerting/compose.yaml"],
        manifest={},
    )
    assert set(decision.selected) == {"platform/alerting"}
    assert decision.dropped == ["platform/12.alerting/README.md"]


def test_multiple_own_dir_changes():
    affected = match_changed_services(
        [
            "platform/24.openpanel/compose.yaml",
            "platform/23.prefect/deploy.py",
            "finance_report/finance_report/10.app/compose.yaml",
        ],
        manifest={},
    )
    assert affected == {"platform/openpanel", "platform/prefect", "finance_report/app"}


def test_declared_dependency_fans_out_to_declarer_only():
    manifest = {"platform/openpanel": ["common/contracts/analytics.py"]}
    # a change to the declared shared file selects openpanel...
    assert match_changed_services(
        ["common/contracts/analytics.py"], manifest=manifest
    ) == {"platform/openpanel"}
    # ...but an unrelated common/ file selects nobody
    assert match_changed_services(["common/other.py"], manifest=manifest) == set()


def test_declared_dependency_glob():
    manifest = {"platform/signoz": ["common/clickhouse/*.xml"]}
    assert match_changed_services(
        ["common/clickhouse/users.xml"], manifest=manifest
    ) == {"platform/signoz"}
    assert (
        match_changed_services(["common/clickhouse/readme.md"], manifest=manifest)
        == set()
    )


def test_shipped_manifest_fans_libs_and_tools_to_alerting():
    # platform/alerting's Dockerfile bakes its runtime common subpackages and probe
    # tools into its image, so changes to those MUST redeploy it, while changes to
    # tests or unrelated deploy/CLI tooling fan out to nothing for alerting.
    manifest = load_dependency_manifest()
    assert "platform/alerting" in match_changed_services(
        ["common/alerting/card.py"], manifest=manifest
    )
    assert "platform/alerting" in match_changed_services(
        ["tools/infra_probe_runner.py"], manifest=manifest
    )
    assert "platform/alerting" not in match_changed_services(
        ["common/tests/test_alerting.py"], manifest=manifest
    )
    assert "platform/alerting" not in match_changed_services(
        ["common/deploy/deployer.py"], manifest=manifest
    )
    assert "platform/alerting" not in match_changed_services(
        ["tools/dokploy_env.py"], manifest=manifest
    )
    assert "platform/openpanel" not in match_changed_services(
        ["common/alerting/card.py"], manifest=manifest
    )


def test_autodeploy_violations():
    composes = [
        {"name": "openpanel", "autoDeploy": True},  # iac-managed -> violation
        {"name": "postgres", "autoDeploy": False},  # ok
        {"name": "vault", "autoDeploy": True},  # allowlisted -> ok
    ]
    allow = {"vault"}
    assert autodeploy_violations(composes, allow) == ["openpanel"]
    # with no allowlist, both true ones are violations
    assert autodeploy_violations(composes, set()) == ["openpanel", "vault"]
    # missing or None autoDeploy fails closed as unreadable (no GREEN-WHILE-EMPTY)
    assert autodeploy_violations(
        [
            {"name": "truncated"},
            {"name": "nulled", "autoDeploy": None},
            {"name": "vault"},  # allowlisted -> skipped even if omitted
        ],
        allow,
    ) == ["nulled (autoDeploy unreadable)", "truncated (autoDeploy unreadable)"]
    # all off -> clean
    assert autodeploy_violations([{"name": "x", "autoDeploy": False}], allow) == []


def test_audit_autodeploy_empty_allowlist_and_hydrates_truncated_composes(monkeypatch):
    from invoke import Context
    from invoke.exceptions import Exit
    import pytest

    from tools import dokploy_env

    assert dokploy_env.AUTODEPLOY_ALLOWLIST == set()

    class _FakeDokploy:
        def __init__(self, projects, details):
            self._projects = projects
            self._details = details
            self.hydrated: list[str] = []

        def list_projects(self):
            return self._projects

        def get_compose(self, compose_id: str):
            self.hydrated.append(compose_id)
            return self._details[compose_id]

    projects = [
        {
            "name": "platform",
            "environments": [
                {
                    "name": "prod",
                    "compose": [
                        {
                            "name": "vault",
                            "composeId": "cmp-vault",
                        },  # omitted autoDeploy
                        {
                            "name": "postgres",
                            "composeId": "cmp-pg",
                            "autoDeploy": False,
                        },
                    ],
                }
            ],
        }
    ]

    # When hydration reveals autoDeploy=False, audit succeeds and only hydrated cmp-vault.
    clean_client = _FakeDokploy(projects, {"cmp-vault": {"autoDeploy": False}})
    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: clean_client)
    dokploy_env.audit_autodeploy(Context())
    assert clean_client.hydrated == ["cmp-vault"]

    # When hydration reveals autoDeploy=True on vault, empty allowlist fails closed.
    dirty_client = _FakeDokploy(projects, {"cmp-vault": {"autoDeploy": True}})
    monkeypatch.setattr(dokploy_env, "get_dokploy", lambda host=None: dirty_client)
    with pytest.raises(Exit) as exc_info:
        dokploy_env.audit_autodeploy(Context())
    assert exc_info.value.code == 1


# --- Observability -----------------------------------------------------------


def test_explain_fanout_records_reasons_and_drops():
    manifest = {"platform/alerting": ["common/**", "tools/**"]}
    decision = explain_fanout(
        [
            "platform/24.openpanel/compose.yaml",  # own-dir
            "common/deploy/deployer.py",  # declared dep of alerting; drop for openpanel
            "docs/notes.md",  # owned by nobody -> dropped
        ],
        manifest=manifest,
    )
    assert decision.selected["platform/openpanel"].startswith("own-dir")
    assert decision.selected["platform/alerting"].startswith("declared dep")
    # common/ matched alerting's declared dep, so only the truly-ownerless file drops
    assert decision.dropped == ["docs/notes.md"]


def test_explain_fanout_agrees_with_match_changed_services():
    files = ["platform/24.openpanel/compose.yaml", "common/x.py"]
    manifest = {"platform/alerting": ["common/**"]}
    assert set(
        explain_fanout(files, manifest=manifest).selected
    ) == match_changed_services(files, manifest=manifest)


def _service(root, compose: str, dockerfile: str | None = None, files=()):
    """A service directory platform/99.ghost under a temporary repo root."""
    service_dir = root / "platform" / "99.ghost"
    service_dir.mkdir(parents=True)
    (service_dir / "compose.yaml").write_text(compose, encoding="utf-8")
    if dockerfile is not None:
        (service_dir / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    return [service_dir / "compose.yaml"]


_REPO_ROOT_CONTEXT = (
    "services:\n"
    "  ghost:\n"
    "    build:\n"
    "      context: ../..\n"
    "      dockerfile: platform/99.ghost/Dockerfile\n"
)


def test_fanout_coverage_flags_an_undeclared_repo_root_file(tmp_path):
    """#1117: `COPY uv.lock` changes the config hash; without a depends_on entry a
    change to uv.lock selects no service. The tree-only guard never looked at it."""
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY uv.lock /tmp/uv.lock\nCOPY platform/99.ghost /app/\n",
        files=("uv.lock", "platform/99.ghost/app.py"),
    )
    assert fanout_coverage_violations(composes, manifest={}, root=tmp_path) == [
        "platform/ghost: uv.lock"
    ]
    declared = {"platform/ghost": ["uv.lock"]}
    assert fanout_coverage_violations(composes, manifest=declared, root=tmp_path) == []


def test_fanout_coverage_flags_an_undeclared_shared_tree(tmp_path):
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY common /app/common\nCOPY --from=builder /out /usr/bin/\n",
        files=("common/a.py", "common/sub/b.py"),
    )
    assert fanout_coverage_violations(composes, manifest={}, root=tmp_path) == [
        "platform/ghost: common/a.py",
        "platform/ghost: common/sub/b.py",
    ]
    declared = {"platform/ghost": ["common/**"]}
    assert fanout_coverage_violations(composes, manifest=declared, root=tmp_path) == []


def test_fanout_coverage_flags_an_undeclared_bind_mount(tmp_path):
    composes = _service(
        tmp_path,
        "services:\n"
        "  ghost:\n"
        "    image: x\n"
        "    volumes:\n"
        "      - ../../common/conf.yaml:/etc/conf.yaml:ro\n"
        "      - ./own.yaml:/etc/own.yaml:ro\n",
        files=("common/conf.yaml", "platform/99.ghost/own.yaml"),
    )
    assert fanout_coverage_violations(composes, manifest={}, root=tmp_path) == [
        "platform/ghost: common/conf.yaml"
    ]


def test_fanout_coverage_resolves_sources_against_the_build_context(tmp_path):
    """A service whose build context is its own directory may COPY a local `tools/`
    folder; that is own-dir input, not the repo-root tools/ tree."""
    composes = _service(
        tmp_path,
        "services:\n  ghost:\n    build:\n      context: .\n",
        "FROM x\nCOPY tools/run.py /app/\n",
        files=("platform/99.ghost/tools/run.py",),
    )
    assert fanout_coverage_violations(composes, manifest={}, root=tmp_path) == []


def test_fanout_coverage_refuses_an_unreadable_compose(tmp_path):
    import pytest
    import yaml

    composes = _service(tmp_path, "services: [unclosed\n")
    with pytest.raises(yaml.YAMLError):
        fanout_coverage_violations(composes, manifest={}, root=tmp_path)


def test_fanout_coverage_flags_an_input_outside_the_repository(tmp_path):
    """A bind mount that leaves the repository changes the hash, yet no changed-file
    path can name it, so nothing fans out to the service."""
    repo = tmp_path / "repo"
    (tmp_path / "outside.yaml").write_text("x\n", encoding="utf-8")
    composes = _service(
        repo,
        "services:\n"
        "  ghost:\n"
        "    image: x\n"
        "    volumes:\n"
        "      - ../../../outside.yaml:/etc/outside.yaml:ro\n",
    )
    violations = fanout_coverage_violations(composes, manifest={}, root=repo)
    assert len(violations) == 1
    assert violations[0].startswith("platform/ghost: ")
    assert violations[0].endswith("(outside the repository)")


def test_fanout_coverage_flags_an_input_in_another_service_directory(tmp_path):
    """A COPY from a file under another service's directory is not own-directory
    input: a change to it selects the other service, not this one."""
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY platform/98.other/shared.hcl /app/shared.hcl\n",
        files=("platform/98.other/shared.hcl",),
    )
    assert fanout_coverage_violations(composes, manifest={}, root=tmp_path) == [
        "platform/ghost: platform/98.other/shared.hcl"
    ]
    declared = {"platform/ghost": ["platform/98.other/**"]}
    assert fanout_coverage_violations(composes, manifest=declared, root=tmp_path) == []


def test_fanout_coverage_ignores_a_glob_declared_for_another_service(tmp_path):
    """A depends_on glob fans out to the service that declares it, not to every
    service: a COPY of uv.lock stays unguarded when only another service lists it."""
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY uv.lock /tmp/uv.lock\n",
        files=("uv.lock",),
    )
    # ghost declares a glob too, so a leak of "any glob hit selects every service in
    # the manifest" would still cover uv.lock for ghost and hide the violation.
    manifest = {"platform/other": ["uv.lock"], "platform/ghost": ["docs/unrelated.md"]}
    assert fanout_coverage_violations(composes, manifest=manifest, root=tmp_path) == [
        "platform/ghost: uv.lock"
    ]


def test_fanout_coverage_follows_a_symlink_to_its_target(tmp_path):
    """The config hash reads the bytes behind a symlink and labels the input by the
    target. A link under a declared tree must not hide a target that no glob covers."""
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY common /app/common\n",
        files=("docs/other.md", "common/a.py"),
    )
    (tmp_path / "common" / "link.md").symlink_to(tmp_path / "docs" / "other.md")
    declared = {"platform/ghost": ["common/**"]}
    assert fanout_coverage_violations(composes, manifest=declared, root=tmp_path) == [
        "platform/ghost: docs/other.md"
    ]
    covered = {"platform/ghost": ["common/**", "docs/other.md"]}
    assert fanout_coverage_violations(composes, manifest=covered, root=tmp_path) == []


def test_fanout_coverage_refuses_a_compose_outside_a_service_directory(tmp_path):
    import pytest

    compose = tmp_path / "docs" / "compose.yaml"
    compose.parent.mkdir()
    compose.write_text("services:\n  x:\n    image: y\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not in a service directory"):
        fanout_coverage_violations([compose], manifest={}, root=tmp_path)


def test_the_audit_scans_every_service_root():
    """Each service root holds deployed composes (platform, the runner under
    bootstrap, and each App). A scan that drops one leaves its inputs unguarded."""
    from common.deploy import deploy_guard_audit
    from common.deploy.dependencies import canonical_service_roots

    roots = {
        compose.relative_to(deploy_guard_audit.ROOT).parts[0]
        for compose in deploy_guard_audit.find_service_composes()
    }
    assert {"platform", "bootstrap", "finance_report", "truealpha"} <= roots
    assert set(canonical_service_roots()) == roots
    assert deploy_guard_audit._SERVICE_ROOTS == canonical_service_roots()
    assert deploy_guard_audit._REQUIRED_SERVICE_ROOTS == canonical_service_roots()


def _root_with_app_table(root, *app_ids, release_lines=None):
    """Write ``harness/apps.yaml`` under ``root`` with one row for each id.

    ``release_lines`` maps an id to its ``release_line``: that row is a Canary App.
    """
    lines = release_lines or {}
    (root / "harness").mkdir()
    (root / "harness" / "apps.yaml").write_text(
        "schema_version: 1\napps:\n"
        + "".join(
            f"  - id: {app_id}\n"
            "    repository: infra2-sdk\n"
            "    path: canary/todo\n"
            "    stores: {postgres: shared, redis: shared}\n"
            "    images: [infra2-canary-todo]\n"
            + (f"    release_line: {lines[app_id]}\n" if app_id in lines else "")
            for app_id in app_ids
        ),
        encoding="utf-8",
    )
    return root


def test_canonical_service_roots_follow_the_app_table(tmp_path, monkeypatch):
    """A new App row is a service root with no other edit, in the order of the table."""
    from common.deploy import dependencies as deps_mod

    root = _root_with_app_table(tmp_path, "zeta_app", "todo_v9_99")
    monkeypatch.setattr(deps_mod, "_ROOT", root)
    assert deps_mod.canonical_service_roots() == (
        "platform",
        "zeta_app",
        "todo_v9_99",
        "bootstrap",
    )
    rel = "todo_v9_99/todo_v9_99/10.app/compose.yaml"
    assert service_key_from_path(rel) == "todo_v9_99/app"
    assert (
        service_key_from_path("todo_v9_99/todo_v9_99/preview/compose.yaml")
        == "todo_v9_99/preview"
    )
    # An id that is not a row of this table owns no service.
    assert (
        service_key_from_path("finance_report/finance_report/10.app/compose.yaml")
        is None
    )
    compose = root / rel
    compose.parent.mkdir(parents=True)
    compose.write_text(
        "x-infra2: {}\nservices:\n  app:\n    image: alpine:3.20\n", encoding="utf-8"
    )
    assert deps_mod.x_infra2_stacks(root) == {"todo_v9_99/app": rel}


def test_app_placeholders_expand_to_the_rows_of_the_app_table(tmp_path, monkeypatch):
    """A new App row or Canary line needs no edit of deploy-dependencies.yaml."""
    from common.deploy import dependencies as deps_mod

    root = _root_with_app_table(
        tmp_path,
        "zeta_app",
        "todo_v9_98",
        "todo_v9_99",
        release_lines={"todo_v9_98": "v9.98", "todo_v9_99": "v9.99"},
    )
    monkeypatch.setattr(deps_mod, "_ROOT", root)
    manifest = deps_mod.manifest_from_raw(
        {
            "services": {
                "platform/alerting": {
                    "depends_on": ["harness/apps.yaml", "{app}/{app}/*/deploy.py"]
                },
                "{canary}/app": {"depends_on": ["platform/**", "{canary}/extra.txt"]},
            }
        }
    )
    assert manifest == {
        "platform/alerting": [
            "harness/apps.yaml",
            "zeta_app/zeta_app/*/deploy.py",
            "todo_v9_98/todo_v9_98/*/deploy.py",
            "todo_v9_99/todo_v9_99/*/deploy.py",
        ],
        "todo_v9_98/app": ["platform/**", "todo_v9_98/extra.txt"],
        "todo_v9_99/app": ["platform/**", "todo_v9_99/extra.txt"],
    }
    assert deps_mod.matches_service_dependencies(
        "platform/alerting",
        ["todo_v9_99/todo_v9_99/10.app/deploy.py"],
        manifest=manifest,
    )
    assert not deps_mod.matches_service_dependencies(
        "todo_v9_98/app", ["todo_v9_99/extra.txt"], manifest=manifest
    )


def test_a_service_from_a_placeholder_and_by_hand_is_refused(tmp_path, monkeypatch):
    from common.deploy import dependencies as deps_mod

    root = _root_with_app_table(
        tmp_path, "todo_v9_99", release_lines={"todo_v9_99": "v9.99"}
    )
    monkeypatch.setattr(deps_mod, "_ROOT", root)
    with pytest.raises(ValueError, match="todo_v9_99/app.*declared twice"):
        deps_mod.manifest_from_raw(
            {
                "services": {
                    "{canary}/app": {"depends_on": ["uv.lock"]},
                    "todo_v9_99/app": {"depends_on": ["uv.lock"]},
                }
            }
        )


def test_a_placeholder_takes_the_id_of_its_row_and_is_never_left(tmp_path, monkeypatch):
    """`{canary}` in a glob is the id of the expanded row, wherever the key puts it."""
    from common.deploy import dependencies as deps_mod

    root = _root_with_app_table(
        tmp_path, "todo_v9_99", release_lines={"todo_v9_99": "v9.99"}
    )
    monkeypatch.setattr(deps_mod, "_ROOT", root)
    assert deps_mod.manifest_from_raw(
        {"services": {"x/{canary}": {"depends_on": ["{canary}/f.txt"]}}}
    ) == {"x/todo_v9_99": ["todo_v9_99/f.txt"]}
    for services in (
        {"platform/p": {"depends_on": ["{canary}/f.txt"]}},
        {"{app}/app": {"depends_on": ["uv.lock"]}},
    ):
        with pytest.raises(ValueError, match="placeholder left"):
            deps_mod.manifest_from_raw({"services": services})


def test_a_changed_canary_entry_selects_each_canary_app(tmp_path, monkeypatch):
    """The diff of deploy-dependencies.yaml between two refs names service keys."""
    import subprocess

    from common.deploy import dependencies as deps_mod

    root = _root_with_app_table(
        tmp_path,
        "zeta_app",
        "todo_v9_98",
        "todo_v9_99",
        release_lines={"todo_v9_98": "v9.98", "todo_v9_99": "v9.99"},
    )
    monkeypatch.setattr(deps_mod, "_ROOT", root)
    texts = {
        "before": "services:\n  '{canary}/app':\n    depends_on: [uv.lock]\n"
        "  platform/portal:\n    depends_on: ['{app}/{app}/*/deploy.py']\n",
        "after": "services:\n  '{canary}/app':\n    depends_on: [uv.lock, platform/**]\n"
        "  platform/portal:\n    depends_on: ['{app}/{app}/*/deploy.py']\n",
    }

    def runner(cmd, **_kwargs):
        rev = cmd[2].split(":", 1)[0]
        return subprocess.CompletedProcess(cmd, 0, stdout=texts[rev], stderr="")

    changed, after = deps_mod.diff_manifest_changed_services(
        root, before="before", after="after", runner=runner
    )
    assert changed == ["todo_v9_98/app", "todo_v9_99/app"]
    assert after["todo_v9_99/app"] == ["uv.lock", "platform/**"]


def test_the_shipped_manifest_names_no_canary_line_by_hand():
    """Each App row has its deploy.py glob, each Canary row its block, from the App table."""
    from pathlib import Path

    from common.deploy.instance_names import load_app_rows

    root = Path(__file__).resolve().parents[2]
    rows = load_app_rows(root / "harness" / "apps.yaml")
    manifest = load_dependency_manifest()
    assert "todo_v4_16/todo_v4_16/*/deploy.py" in manifest["platform/alerting"]
    assert "common/deploy/**" in manifest["todo_v4_16/app"]
    for row in rows:
        for service in ("platform/alerting", "platform/portal"):
            assert f"{row.id}/{row.id}/*/deploy.py" in manifest[service]
        if row.release_line:
            assert "common/deploy/**" in manifest[f"{row.id}/app"]
    text = (root / "docs" / "ssot" / "deploy-dependencies.yaml").read_text(
        encoding="utf-8"
    )
    named = [row.id for row in rows if row.release_line and row.id in text]
    assert not named, f"{named}: use {{canary}} or {{app}}, not the id"


def test_the_module_imports_without_pyyaml_and_reads_the_app_table_late():
    """`instance_names` needs PyYAML. This module must import without both."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    code = (
        "import sys\n"
        "sys.modules['yaml'] = None\n"
        "import common.deploy.dependencies as d\n"
        "assert 'common.deploy.instance_names' not in sys.modules\n"
        "key = d.service_key_from_path('platform/01.postgres/compose.yaml')\n"
        "assert key == 'platform/postgres', key\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env={"PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_config_hash_input_count_counts_every_file_the_hash_reads(tmp_path):
    """Dockerfile, compose file, own-directory source and a repo-root COPY."""
    composes = _service(
        tmp_path,
        _REPO_ROOT_CONTEXT,
        "FROM x\nCOPY uv.lock /tmp/uv.lock\nCOPY platform/99.ghost /app/\n",
        files=("uv.lock", "platform/99.ghost/app.py"),
    )
    assert config_hash_input_count(composes, root=tmp_path) == 4


def test_config_hash_input_count_is_zero_for_a_service_that_reads_no_file(tmp_path):
    composes = _service(tmp_path, "services:\n  ghost:\n    image: x\n")
    assert config_hash_input_count(composes, root=tmp_path) == 0


def test_the_audit_exits_1_and_names_each_violation(monkeypatch, capsys):
    """This exit code is the infra-ci gate and the ops-checks monitor signal."""
    from common.deploy import deploy_guard_audit

    monkeypatch.setattr(
        deploy_guard_audit,
        "fanout_coverage_violations",
        lambda composes: ["platform/ghost: uv.lock"],
    )
    assert deploy_guard_audit.main() == 1
    assert "platform/ghost: uv.lock" in capsys.readouterr().out


def test_the_audit_refuses_a_tree_with_no_service_compose(monkeypatch, capsys):
    """A scan that finds no compose file reads no input. It must fail, not pass."""
    from common.deploy import deploy_guard_audit

    monkeypatch.setattr(deploy_guard_audit, "find_service_composes", lambda: [])
    assert deploy_guard_audit.main() == 1
    assert "no service compose file found" in capsys.readouterr().out


def test_the_audit_refuses_compose_files_that_yield_no_input(monkeypatch, capsys):
    """Composes that exist but yield no config-hash input leave nothing to check."""
    from common.deploy import deploy_guard_audit

    monkeypatch.setattr(deploy_guard_audit, "config_hash_input_count", lambda c: 0)
    assert deploy_guard_audit.main() == 1
    assert "yield no config-hash input" in capsys.readouterr().out


def test_the_audit_reports_how_many_files_it_read(capsys):
    from common.deploy import deploy_guard_audit

    composes = deploy_guard_audit.find_service_composes()
    inputs = config_hash_input_count(composes)
    assert len(composes) > 0 and inputs > 0
    assert deploy_guard_audit.main() == 0
    assert f"({len(composes)} compose files, {inputs} inputs)" in (
        capsys.readouterr().out
    )


def test_shipped_manifest_has_no_fanout_coverage_violations():
    from common.deploy.deploy_guard_audit import audit, find_service_composes

    composes = find_service_composes()
    alerting = [c for c in composes if c.parent.name == "12.alerting"]
    # The audit reads repo-root inputs: alerting COPYs common/ and tools/ (#267, #1270).
    assert fanout_coverage_violations(alerting, manifest={}), (
        "the audit found no repo-root input for alerting, so it checks nothing"
    )
    assert audit() == []


def test_alerting_dockerfile_copies_common_and_tools():
    """#1270, #967, #2193: alerting's image must install base PyPI dependencies before COPY uv.lock
    and copy only the runtime common subpackages/helpers and probe-runner tools (never common/tests)."""
    from pathlib import Path

    dockerfile = (
        Path(__file__).resolve().parents[2] / "platform/12.alerting/Dockerfile"
    ).read_text(encoding="utf-8")
    for required in (
        "COPY common/alerting /app/common/alerting",
        "COPY common/core /app/common/core",
        "COPY common/observability /app/common/observability",
        "COPY common/security /app/common/security",
        "tools/infra_probe_runner.py",
        "tools/observability_roundtrip_probe.py",
    ):
        assert required in dockerfile
    assert "COPY common /app/common" not in dockerfile
    assert "COPY tools /app/tools" not in dockerfile
    assert "common/tests" not in dockerfile
    assert "COPY libs" not in dockerfile
    base_pip_idx = dockerfile.index("RUN pip install --no-cache-dir httpx")
    copy_lock_idx = dockerfile.index("COPY uv.lock tools/sdk_requirement.py /tmp/sdk/")
    assert base_pip_idx < copy_lock_idx, (
        "base PyPI dependencies must be installed before COPY uv.lock so lockfile bumps reuse the layer cache (#967)"
    )


def test_explain_fanout_compile_equivalence_filters_uv_lock_and_compiler_modules(
    monkeypatch,
):
    from common.deploy import dependencies as deps_mod

    # 1. uv.lock and tools/sdk_requirement.py are NOT x-infra2 compiler inputs
    # (compose_rules is 100% local); without explicit manifest deps they drop cleanly.
    for non_compiler in ("uv.lock", "tools/sdk_requirement.py"):
        decision = explain_fanout(
            [non_compiler],
            manifest={},
            before_ref="1" * 40,
            after_ref="2" * 40,
        )
        assert decision.selected == {}
        assert decision.dropped == [non_compiler]

    # 2. common/security/registry.py changed without changing any compiled YAML -> zero extra stacks.
    monkeypatch.setattr(
        deps_mod,
        "_compiled_hashes_at_ref",
        lambda _ref, rels, **_kw: {rel: f"hash:{rel}" for rel in rels},
    )
    decision_reg = explain_fanout(
        ["common/security/registry.py"],
        manifest={},
        before_ref="1" * 40,
        after_ref="2" * 40,
    )
    assert decision_reg.selected == {}
    assert decision_reg.dropped == ["common/security/registry.py"]

    # 4. Compiled output changed only for platform/alerting -> only platform/alerting selected.
    monkeypatch.setattr(
        deps_mod,
        "_compiled_hashes_at_ref",
        lambda ref, rels, **_kw: {
            rel: (
                f"changed:{ref}"
                if rel == "platform/12.alerting/compose.yaml"
                else f"same:{rel}"
            )
            for rel in rels
        },
    )
    decision_one = explain_fanout(
        ["common/security/registry.py"],
        manifest={},
        before_ref="1" * 40,
        after_ref="2" * 40,
    )
    assert list(decision_one.selected) == ["platform/alerting"]
    assert decision_one.dropped == []

    # 5. Subprocess failure (None) falls back conservatively to all x-infra2 stacks.
    monkeypatch.setattr(
        deps_mod,
        "_compiled_hashes_at_ref",
        lambda *_a, **_kw: None,
    )
    decision_fallback = explain_fanout(
        ["common/security/registry.py"],
        manifest={},
        before_ref="1" * 40,
        after_ref="2" * 40,
    )
    assert "todo_v4_16/app" in decision_fallback.selected
    assert len(decision_fallback.selected) > 1


def test_explain_fanout_real_git_repo_compiles_before_ref_with_before_code(tmp_path):
    """Unmocked git test: editing registry.py between two commits selects only the changed x-infra2 stack."""
    import subprocess

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    for rel, content in {
        "common/__init__.py": "",
        "common/core/__init__.py": "",
        "common/deploy/__init__.py": "",
        "common/security/__init__.py": "",
        "common/security/registry.py": 'VALUES = {"alpha": "v1", "beta": "v1"}\n',
        "common/deploy/compose_compile.py": (
            "from common.security.registry import VALUES\n"
            "def vault_template_for(rel, text):\n"
            "    return None\n"
            "def compile_stack(text, *, vault_template=None, mode='deploy'):\n"
            "    name = 'alpha' if 'alpha' in text else 'beta'\n"
            "    return f'{name}:{VALUES[name]}\\n'\n"
        ),
        "platform/10.alpha/compose.yaml": "x-infra2:\n  service: alpha\n",
        "platform/20.beta/compose.yaml": "x-infra2:\n  service: beta\n",
    }.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    git("add", ".")
    git("commit", "-m", "initial")
    before_sha = git("rev-parse", "HEAD")

    (tmp_path / "common/security/registry.py").write_text(
        'VALUES = {"alpha": "v2", "beta": "v1"}\n',
        encoding="utf-8",
    )
    git("add", "common/security/registry.py")
    git("commit", "-m", "update alpha only")
    after_sha = git("rev-parse", "HEAD")

    decision = explain_fanout(
        ["common/security/registry.py"],
        manifest={},
        before_ref=before_sha,
        after_ref=after_sha,
        repo_root=tmp_path,
    )
    assert list(decision.selected) == ["platform/alpha"]
    assert decision.dropped == []

    # Non-existent before_ref must fall back conservatively to all stacks.
    fallback = explain_fanout(
        ["common/security/registry.py"],
        manifest={},
        before_ref="deadbeef" * 5,
        after_ref=after_sha,
        repo_root=tmp_path,
    )
    assert set(fallback.selected) == {"platform/alpha", "platform/beta"}
