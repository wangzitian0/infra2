"""Import-boundary guard for infra2 (infra2#955, #846, #847; #1823 Step 4.3).

docs/ssot/core.harness.md §5.3 defines the layers; the ranks below implement it with the SDK
checker ``infra2_sdk.rules.imports.check_import_boundaries`` (version: uv.lock) over the whole
repository. A module may import from its own layer and from lower ranks only:

| Rank | Layer | Modules |
|---|---|---|
| 0 | ``common`` | domain packages ``common.<domain>`` and the leaf module ``common.console`` |
| 1 | ``flat`` | the other flat modules ``common/<name>.py`` |
| 2 | ``tools`` | ``tools.*`` |
| 3 | ``deploy`` | ``platform.*`` and ``bootstrap.*`` |
| 4 | ``tests`` | ``common.tests.*`` |

So a domain package does not import a flat module, nothing under ``common/`` imports
``tools``, ``platform`` or ``bootstrap``, and ``tools`` does not import the deployment layers.
Imports inside functions, ``TYPE_CHECKING`` blocks, relative imports and literal
``importlib.import_module("...")`` calls are all counted. Hidden directories (``.venv``)
are not scanned.
"""

from __future__ import annotations

import ast
from pathlib import Path

from common.core.import_rules import (
    LayerRule,
    check_import_boundaries,
    scan_module_imports,
)

ROOT = Path(__file__).resolve().parents[2]

# Leaf flat modules with zero internal repo imports. Domain packages may import them
# (test_leaf_flat_modules_have_no_repo_imports keeps them leaves).
_LEAF_FLAT_MODULES = frozenset({"common.console"})


def _flat_modules(root: Path) -> tuple[str, ...]:
    """``common.<name>`` for each flat ``common/<name>.py`` that is not a leaf."""
    return tuple(
        sorted(
            f"common.{path.stem}"
            for path in (root / "common").glob("*.py")
            if path.name != "__init__.py"
            and f"common.{path.stem}" not in _LEAF_FLAT_MODULES
        )
    )


def layers(root: Path = ROOT) -> list[LayerRule]:
    return [
        LayerRule("common", ("common",), 0),
        LayerRule("flat", _flat_modules(root), 1),
        LayerRule("tools", ("tools",), 2),
        LayerRule("deploy", ("platform", "bootstrap"), 3),
        LayerRule("tests", ("common.tests",), 4),
    ]


def collect_violations(root: Path = ROOT) -> set[tuple[str, str]]:
    """Every ``(importer module, imported module)`` that breaks a layer rule."""
    return {
        (v.source_module, v.target_module)
        for v in check_import_boundaries(
            root, layers(root), forbid_cycles=False, ignore_type_checking=False
        )
    }


def test_no_import_boundary_violation() -> None:
    violations = collect_violations()
    assert violations == set(), (
        "import-boundary violations (docs/ssot/core.harness.md §5.3); fix the import:\n"
        + "\n".join(f"    {src} -> {dst}" for src, dst in sorted(violations))
    )


def test_the_scan_sees_the_real_tree() -> None:
    """GREEN-WHILE-EMPTY: a scan that finds no modules passes every rule."""
    graph = scan_module_imports(ROOT, ignore_type_checking=False)
    assert "common.deploy.steps.preview_slot" in graph
    assert "tools.pr_merge_gate" in graph
    assert not any(module.startswith((".venv", "venv")) for module in graph)
    assert sum(module.startswith("common.") for module in graph) >= 100
    assert {"common.common"} <= set(_flat_modules(ROOT))


def test_leaf_flat_modules_have_no_repo_imports() -> None:
    graph = scan_module_imports(ROOT, ignore_type_checking=False)
    for module in sorted(_LEAF_FLAT_MODULES):
        assert module in graph, f"leaf flat module missing: {module}"
        assert graph[module] == set(), (
            f"{module} must import no repo module: {graph[module]}"
        )


def test_collect_violations_on_a_synthetic_tree(tmp_path: Path) -> None:
    """End to end on a throwaway tree: each rule fires, and only where it applies."""
    common = tmp_path / "common"
    (common / "dom").mkdir(parents=True)
    (common / "tests").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "bootstrap").mkdir()
    (common / "__init__.py").write_text("")
    (common / "dom" / "__init__.py").write_text("")
    (common / "console.py").write_text("")
    (common / "flat.py").write_text("")
    (common / "other.py").write_text("from common import flat\nfrom tools import x\n")
    (common / "dom" / "good.py").write_text(
        "from common.dom import helper\nimport common.console\n"
    )
    (common / "dom" / "helper.py").write_text("")
    (common / "dom" / "bad.py").write_text(
        "from .. import flat\ndef f():\n    import bootstrap.thing\nimport platform\n"
    )
    (common / "dom" / "late.py").write_text(
        "import importlib\nimportlib.import_module('tools.x')\n"
    )
    (tmp_path / "tools" / "x.py").write_text("import bootstrap.thing\n")
    (tmp_path / "bootstrap" / "thing.py").write_text("")
    (common / "dom" / "typed.py").write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import tools.x\n"
    )
    # common/tests is the top layer: it may import everything
    (common / "tests" / "test_x.py").write_text("import common.flat\nimport tools.x\n")

    assert collect_violations(tmp_path) == {
        ("common.dom.bad", "common.flat"),
        ("common.dom.bad", "bootstrap.thing"),
        ("common.other", "tools.x"),
        ("common.dom.late", "tools.x"),
        ("common.dom.typed", "tools.x"),
        ("tools.x", "bootstrap.thing"),
    }


def _upper_layer_imports(root: Path) -> set[tuple[str, str]]:
    """Import statements in ``common/`` (not tests) whose top name is an upper layer.

    The SDK check sees an edge only when its target is a file under the root. This catches
    the rest: ``import tools``, an import of a module that does not exist (a ``try``/``except
    ImportError`` fallback), and ``__import__("tools.x")``.
    """
    upper = {"tools", "platform", "bootstrap"}
    found: set[tuple[str, str]] = set()
    for path in sorted((root / "common").rglob("*.py")):
        rel = path.relative_to(root)
        if "tests" in rel.parts or "__pycache__" in rel.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "__import__"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                names = [node.args[0].value]
            for name in names:
                if name.split(".")[0] in upper and name != "platform":
                    found.add((rel.as_posix(), name))
    return found


def test_common_names_no_upper_layer_even_without_a_target_file() -> None:
    assert _upper_layer_imports(ROOT) == set()


def test_upper_layer_imports_on_a_synthetic_tree(tmp_path: Path) -> None:
    common = tmp_path / "common"
    (common / "tests").mkdir(parents=True)
    (common / "a.py").write_text("import tools\nimport platform\n")
    (common / "b.py").write_text(
        "try:\n    from tools.gone import x\nexcept ImportError:\n    x = None\n"
    )
    (common / "c.py").write_text('m = __import__("bootstrap.thing")\n')
    (common / "tests" / "test_x.py").write_text("import tools\n")
    assert _upper_layer_imports(tmp_path) == {
        ("common/a.py", "tools"),
        ("common/b.py", "tools.gone"),
        ("common/c.py", "bootstrap.thing"),
    }


def _reachable_modules(graph: dict[str, set[str]], start: str) -> set[str]:
    visited: set[str] = set()
    stack = [start]
    while stack:
        current = stack.pop()
        for target in graph.get(current, ()):
            if target not in visited:
                visited.add(target)
                stack.append(target)
    return visited


def test_stage_card_and_page_dedup_do_not_import_common_deploy() -> None:
    """#2193: `stage_card` and `page_dedup` render/deduplicate from `StageRecord` with zero `common.deploy` imports."""
    import subprocess
    import sys

    graph = scan_module_imports(ROOT, ignore_type_checking=False)
    for mod in (
        "common.alerting.stage_card",
        "common.observability.page_dedup",
        "common.observability.issue_trail",
    ):
        assert mod in graph, f"missing module in import graph: {mod}"
        direct_deploy_deps = sorted(
            dep
            for dep in graph[mod]
            if dep == "common.deploy" or dep.startswith("common.deploy.")
        )
        assert direct_deploy_deps == [], (
            f"{mod} must not import common.deploy (found: {direct_deploy_deps})"
        )
        assert "common.deploy.reconcile_iac_inputs" not in _reachable_modules(
            graph, mod
        ), f"{mod} must not transitively import common.deploy.reconcile_iac_inputs"

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, sys\n"
                "import common.alerting.stage_card as sc\n"
                "import common.observability.page_dedup as pd\n"
                "from common.alerting import is_report_only_environment\n"
                "is_report_only_environment('staging')\n"
                "pd.resolve_stage_failure_alert([], after='v1.0.0', promote_prod=False, run_url='u')\n"
                "print(json.dumps([m for m in sorted(sys.modules) if m == 'common.deploy' or m.startswith('common.deploy.')]))\n"
            ),
        ],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "[]"
