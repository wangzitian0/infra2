"""
Task loader for invoke automation
Discovers and loads tasks from bootstrap, platform, and tools directories.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Optional
from dotenv import load_dotenv
from invoke import Collection, Task
from common.console import success, error, warning
from common.deploy.instance_names import task_prefixes

# Load optional local overrides if present.
load_dotenv()
load_dotenv(".env.local", override=True)


def _load_module(file_path, module_name):
    """Load a Python file as a module"""
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec and spec.loader:
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    return None


def _add_tasks(module, collection):
    """Add all tasks and sub-collections from a module to a collection.

    A module-level Collection becomes a sub-collection with the attribute name:
    a stack preset deploy.py (#1825) exports `shared` with its `status` task.
    """
    for name in dir(module):
        obj = getattr(module, name)
        if isinstance(obj, Collection) and obj.tasks:
            collection.add_collection(obj, name=name)
        elif isinstance(obj, Task):
            try:
                collection.add_task(obj)
            except ValueError as e:
                if "already" not in str(e):
                    warning(f"Failed to add task {name}: {e}")


def _load_tasks_into_collection(
    file_path: Path,
    module_name: str,
    collection: Collection,
    sub_name: Optional[str] = None,
) -> bool:
    """Load tasks from a file into a collection (or sub-collection)."""
    if not file_path.exists():
        return False
    module = _load_module(file_path, module_name)
    if not module:
        return False
    if sub_name:
        sub = Collection()
        _add_tasks(module, sub)
        if sub.tasks:
            collection.add_collection(sub, name=sub_name)
            return True
        return False
    before = len(collection.tasks)
    _add_tasks(module, collection)
    return len(collection.tasks) > before


def _load_project(ns, root, project_name, prefix=""):
    """Load all services from a project directory

    Args:
        ns: Root namespace collection
        root: Root directory path
        project_name: Name of the project (e.g., 'platform', 'truealpha')
        prefix: Optional task-name prefix (e.g. 'ta-') to avoid conflicts with
            platform services. Must match discover_services() in common/deploy/deployer.py.
    """
    project_dir = root / project_name
    if not project_dir.exists():
        return

    for comp_dir in sorted(project_dir.iterdir()):
        if not comp_dir.is_dir():
            continue

        name = comp_dir.name.split(".")[-1]
        # Prefix service name if needed (e.g., ta-postgres)
        task_name = f"{prefix}{name}"
        coll = Collection()
        loaded = False

        loaded |= _load_tasks_into_collection(
            comp_dir / "shared_tasks.py",
            f"{project_name}.{comp_dir.name}.shared",
            coll,
            sub_name="shared",
        )
        loaded |= _load_tasks_into_collection(
            comp_dir / "deploy.py",
            f"{project_name}.{comp_dir.name}.deploy",
            coll,
        )
        loaded |= _load_tasks_into_collection(
            comp_dir / "tasks.py",
            f"{project_name}.{comp_dir.name}.tasks",
            coll,
        )

        if loaded:
            ns.add_collection(coll, name=task_name)


def _load_tools(ns, root):
    """Load tools as a special project"""
    tools_dir = root / "tools"
    if not tools_dir.exists():
        return

    # Tools are loaded into isolated namespaces to avoid task name collisions.
    coll = Collection()
    if _load_tasks_into_collection(tools_dir / "env_tool.py", "tools.env_tool", coll):
        ns.add_collection(coll, name="env")

    coll = Collection()
    if _load_tasks_into_collection(
        tools_dir / "dokploy_env.py", "tools.dokploy_env", coll
    ):
        ns.add_collection(coll, name="dokploy")

    coll = Collection()
    if _load_tasks_into_collection(
        root / "common/core/local_init.py", "common.core.local_init", coll
    ):
        ns.add_collection(coll, name="local")

    coll = Collection()
    if _load_tasks_into_collection(
        tools_dir / "vault_audit.py", "tools.vault_audit", coll
    ):
        ns.add_collection(coll, name="vault-audit")

    # The namespace the observability workflows call (tools/observability_tasks.py).
    coll = Collection()
    if _load_tasks_into_collection(
        tools_dir / "observability_tasks.py",
        "tools.observability_tasks",
        coll,
        sub_name="shared",
    ):
        ns.add_collection(coll, name="fr-observability")

    coll = Collection()
    _load_tasks_into_collection(
        root / "common/deploy/app_retire.py", "common.deploy.app_retire", coll
    )
    if coll.tasks:
        ns.add_collection(coll, name="service")


def load_all():
    """Load all modules from all projects"""
    from common.core.environ import validate_env
    from invoke import task

    @task
    def check_env(c):
        """Check required environment variables"""
        missing = validate_env()
        if missing:
            error(f"Missing: {', '.join(missing)}")
            exit(1)
        success("Environment OK")

    ns = Collection()
    ns.add_task(check_env)

    root = Path(__file__).parent.parent

    # Load projects
    for project in ["bootstrap", "platform"]:
        _load_project(ns, root, project)

    # Load app layers (nested structure: <app>/<app>/)
    # Prefixes avoid conflicts with platform/postgres, platform/redis
    for app, prefix in task_prefixes(root).items():
        _load_project(ns, root / app, app, prefix=prefix)

    # Load tools
    _load_tools(ns, root)

    return ns


ns = load_all()
