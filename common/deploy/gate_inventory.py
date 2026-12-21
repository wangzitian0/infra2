"""Print every gate of the release chain, per stage, from the code (#2519 slice 0).

``stages.yaml`` declares a few names for each stage; the code that runs a stage holds many more
places that stop it. This command lists them, so "how many gates" is the output of a command and
not a hand-written list. It reads source files only (``ast``): it runs no train, reads no record
and calls no network.

A site is one of:

* ``check``: ``CheckVerdict(<name>, ...)`` or ``timed_check(<checks>, <name>)``: a check that a
  record can hold, written with the name that its first argument shows;
* ``refusal``: ``refusals.append(...)``, a reason that a guard collects before it stops;
* ``stop``: ``raise SystemExit(...)``, a phase that ends with an error.

Each entry point below is a function. The command follows the calls of that function through
the modules of this repository (a call by name or through an imported module) and lists the
sites of every function it reaches. The reach is by name, so it can list a site that a given
stage never runs (``run_pre`` serves Staging and production); it never omits a called function.
A renamed entry point fails the command, not the count. The three site kinds are the ones that
the code uses to write a check or to stop a phase; a stop of another form (a returned exit code,
an exception class other than ``SystemExit``) is not listed, so the total is a lower bound.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from common.core.constants import REPO_ROOT

#: (stage, phase, module file, function): where the walk of each phase starts.
ENTRY_POINTS: tuple[tuple[str, str, str, str], ...] = (
    ("pin", "pr", "common/deploy/app_pin_check.py", "check_pins"),
    ("pin", "sync", "common/deploy/pin_sync_bot.py", "main"),
    ("preview", "post", "common/deploy/preview_train.py", "check"),
    ("preview", "plan", "common/deploy/preview_train.py", "plan"),
    ("preview", "audit", "common/deploy/preview_train.py", "audit_tips"),
    ("staging+prod", "pre", "common/deploy/reconcile_iac_inputs.py", "run_pre"),
    (
        "staging+prod",
        "operation",
        "common/deploy/reconcile_iac_inputs.py",
        "run_operation",
    ),
    ("staging+prod", "post", "common/deploy/reconcile_iac_inputs.py", "run_post"),
    ("prod", "pre", "common/deploy/promotion_guard.py", "require_upstream_post"),
)

KINDS = ("check", "refusal", "stop")


@dataclass(frozen=True)
class Site:
    stage: str
    phase: str
    kind: str
    name: str
    file: str
    line: int
    function: str


class _Module:
    """The functions of one source file and the names that it imports."""

    def __init__(self, root: Path, rel: str) -> None:
        self.rel = rel
        tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
        self.functions: dict[str, ast.AST] = {}
        #: name -> (module file, original name); original name "" for a module itself
        self.imports: dict[str, tuple[str, str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.setdefault(node.name, node)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    target = _module_file(root, node.module)
                    sub = _module_file(root, f"{node.module}.{alias.name}")
                    if sub:
                        self.imports[alias.asname or alias.name] = (sub, "")
                    elif target:
                        self.imports[alias.asname or alias.name] = (target, alias.name)


def _module_file(root: Path, dotted: str) -> str:
    rel = dotted.replace(".", "/") + ".py"
    return rel if (root / rel).is_file() else ""


def _call_target(
    module: _Module, call: ast.Call, load: "dict[str, _Module]", root: Path
) -> tuple[str, str] | None:
    """``(module file, function name)`` of a call that stays in this repository, or None."""
    func = call.func
    if isinstance(func, ast.Name):
        if func.id in module.functions:
            return module.rel, func.id
        imported = module.imports.get(func.id)
        if imported and imported[1]:
            return imported
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        imported = module.imports.get(func.value.id)
        if imported and not imported[1]:
            return imported[0], func.attr
    return None


def _name(node: ast.expr | None) -> str:
    return ast.unparse(node) if node is not None else "?"


def _sites_of(function: ast.AST) -> list[tuple[str, str, int]]:
    """``(kind, name, line)`` of each gate site in the body of one function."""
    found: list[tuple[str, str, int]] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            func = node.func
            callee = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            )
            if callee == "CheckVerdict" and node.args:
                found.append(("check", _name(node.args[0]), node.lineno))
            elif callee == "timed_check" and len(node.args) >= 2:
                found.append(("check", _name(node.args[1]), node.lineno))
            elif (
                callee == "append"
                and isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "refusals"
            ):
                found.append(("refusal", _name(node.args[0])[:70], node.lineno))
        elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            callee = getattr(node.exc.func, "id", "")
            if callee == "SystemExit" and node.exc.args:
                found.append(("stop", _name(node.exc.args[0])[:70], node.lineno))
    return found


def inventory(root: Path = REPO_ROOT) -> list[Site]:
    """Every gate site that each entry point reaches, once for each (stage, phase)."""
    modules: dict[str, _Module] = {}

    def module(rel: str) -> _Module:
        if rel not in modules:
            modules[rel] = _Module(root, rel)
        return modules[rel]

    sites: list[Site] = []
    for stage, phase, rel, name in ENTRY_POINTS:
        if name not in module(rel).functions:
            raise SystemExit(f"::error::entry point {name} is not in {rel}")
        seen: set[tuple[str, str]] = set()
        queue: deque[tuple[str, str]] = deque([(rel, name)])
        while queue:
            current = queue.popleft()
            if current in seen:
                continue
            seen.add(current)
            mod = module(current[0])
            function = mod.functions.get(current[1])
            if function is None:
                continue
            for kind, label, line in _sites_of(function):
                sites.append(
                    Site(stage, phase, kind, label, current[0], line, current[1])
                )
            for node in ast.walk(function):
                if isinstance(node, ast.Call):
                    target = _call_target(mod, node, modules, root)
                    if target and target not in seen:
                        queue.append(target)
    unique = {(s.stage, s.phase, s.file, s.line, s.kind): s for s in sites}
    return sorted(unique.values(), key=lambda s: (s.stage, s.phase, s.file, s.line))


def render(sites: list[Site]) -> str:
    lines: list[str] = []
    for stage, phase in sorted({(st, ph) for st, ph, *_ in ENTRY_POINTS}):
        here = [s for s in sites if (s.stage, s.phase) == (stage, phase)]
        lines.append(f"\n== {stage} {phase}: {len(here)} sites")
        if not here:
            lines.append(
                "  (no site of the three kinds: its stops are of another form)"
            )
        lines.extend(
            f"  {s.kind:<7} {s.name}  {s.file}:{s.line}  ({s.function})" for s in here
        )
    distinct = {(s.file, s.line, s.kind) for s in sites}
    by_kind = {k: sum(1 for d in distinct if d[2] == k) for k in KINDS}
    lines.append(
        f"\n{len(distinct)} distinct sites "
        f"({', '.join(f'{v} {k}' for k, v in by_kind.items())}); "
        f"{len(sites)} placements over {len(ENTRY_POINTS)} entry points. "
        "Reach is by name: a site can be listed under a phase that does not run it."
    )
    return "\n".join(lines).lstrip("\n")


def main(argv: list[str] | None = None, *, root: Path = REPO_ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the sites as JSON")
    args = parser.parse_args(argv)
    sites = inventory(root)
    print(
        json.dumps([asdict(s) for s in sites], indent=1) if args.json else render(sites)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
