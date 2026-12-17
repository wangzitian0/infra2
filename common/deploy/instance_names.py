"""Every name of a deployed App instance, from one App row (core.environments §4.8, #2245).

The App table is ``apps:`` in ``harness/apps.yaml``. ``instance_names(row, env, alias)``
gives each name of the instance ``(app, env)``, or ``(app, alias)`` on preview. A live
name that differs from its formula is an exception (§4.8.3, ``EXCEPTIONS``).

These tables read the App table through this module: ``app_layers``,
``common.deploy.contract.SERVICES`` and ``common.deploy.env_config``. The secret registry
(``common/security/registry.py``) stays plain data, because a script with only the standard
library imports it; ``common/tests/test_instance_names.py`` fails when an owner of an App
row has no entry there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from common.deploy.yaml_text import safe_load_text

REPO_ROOT = Path(__file__).resolve().parents[2]
APPS_YAML = REPO_ROOT / "harness" / "apps.yaml"

ENVIRONMENTS = ("production", "staging", "preview")
STORES = ("postgres", "redis")
PLACES = ("own", "shared")
# The number of each stack directory of an App tree, ``{nn}.{service}``
# (docs/ssot/ops.standards.md): an own store, then ``app``, then each companion.
_STORE_STACK_NUMBERS: Mapping[str, int] = {"postgres": 1, "redis": 2}
_APP_STACK_NUMBER = 10
_COMPANION_STACK_STEP = 10
HOOKS_MANIFEST = "runtime-hooks.manifest.json"
ENV_MANIFEST = "env.manifest.json"

_ID = re.compile(r"[a-z][a-z0-9_]*\Z")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_RELEASE_LINE = re.compile(r"v(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?\Z")
_TASK_PREFIX = re.compile(r"[a-z][a-z0-9-]*-\Z")
# The canonical aliases of common.deploy.env_config.preview_alias().
_ALIAS = re.compile(r"branch-[a-z0-9_-]+\Z")
_RESERVED_IDS = ("platform", "bootstrap")
_RESERVED_COMPANIONS = frozenset({"app", "postgres", "redis", "preview"})
_RESERVED_COMPONENTS = frozenset({"postgres", "redis", "preview-db"})
_REQUIRED_KEYS = frozenset({"id", "repository", "path", "stores", "images"})
_OPTIONAL_KEYS = frozenset({"companions", "release_line", "host", "task_prefix"})
# The databases that each Postgres server has (rule 3 of §4.8.1).
_BUILT_IN_DATABASES = frozenset({"postgres", "template0", "template1"})

# core.environments §4.8.3. Key: (App id, name, qualifier); the qualifier is an
# environment, a component (a service of a compose file), a service of the App or "*"
# (each environment). Each value is the live value. A data path or Vault Agent value is
# the part before the suffix.
EXCEPTIONS: dict[tuple[str, str, str], str] = {
    ("finance_report", "bucket", "production"): "statements",
    # The identity of the service ``<id>/app`` is the telemetry name of component ``app``.
    ("finance_report", "telemetry", "app"): "finance-report-backend",
    ("finance_report", "telemetry", "prefect-worker"): "finance-report-worker",
    ("truealpha", "host", "production"): "truealpha.club",
    # The code default of truealpha/truealpha/10.app/deploy.py; S3_BUCKET in Vault wins.
    ("truealpha", "bucket", "*"): "truealpha-raw",
    ("truealpha", "telemetry", "llm"): "truealpha-app",
    ("truealpha", "telemetry", "dagster-daemon"): "truealpha-data-engine",
    ("truealpha", "telemetry", "dagster-code-server"): "truealpha-data-engine",
    ("truealpha", "data_path", "data_engine"): "/data/truealpha/dagster",
    ("truealpha", "vault_agent", "data_engine"): "truealpha-data-engine-vault-agent",
}


@dataclass(frozen=True)
class AppRow:
    """One row of the App table: the only inputs of ``instance_names``."""

    id: str
    repository: str
    path: str
    stores: Mapping[str, str]
    images: tuple[str, ...]
    companions: tuple[str, ...] = ()
    release_line: str | None = None
    host_label: str | None = None
    domain: str | None = None
    task_prefix: str | None = None

    @property
    def dash(self) -> str:
        return self.id.replace("_", "-")

    @property
    def preview_slug(self) -> str:
        """The Dokploy compose name of a Preview, before the alias."""
        return f"{self.dash}-preview"

    @property
    def tasks(self) -> str:
        """The prefix of the invoke tasks of the App layer, such as ``fr-``."""
        return self.task_prefix or f"{self.dash}-"

    @property
    def label(self) -> str:
        return self.host_label or self.dash

    @property
    def services(self) -> tuple[str, ...]:
        return ("app", *self.companions)

    @property
    def owners(self) -> tuple[str, ...]:
        """Each own store, then each service: the names that have a stack directory."""
        own = (store for store, place in self.stores.items() if place == "own")
        return (*own, *self.services)

    def stack_directory(self, owner: str) -> str:
        """The stack directory ``<id>/<id>/<nn>.<owner>`` of an own store or a service.

        The result is a rule of the App table and reads no file, so each file set gives
        the same directories. ``common/tests/test_instance_names.py`` compares them
        with the tree.
        """
        if owner in self.services:
            number = _APP_STACK_NUMBER + _COMPANION_STACK_STEP * self.services.index(
                owner
            )
        elif self.stores.get(owner) == "own" and owner in _STORE_STACK_NUMBERS:
            number = _STORE_STACK_NUMBERS[owner]
        else:
            raise ValueError(f"App {self.id!r} has no stack directory for {owner!r}")
        return f"{self.id}/{self.id}/{number:02d}.{owner}"


def _row(raw: Mapping[str, Any]) -> AppRow:
    """One App row. A row holds the inputs of §4.8.1 and nothing more."""
    keys = set(raw)
    missing = sorted(_REQUIRED_KEYS - keys)
    unknown = sorted(keys - _REQUIRED_KEYS - _OPTIONAL_KEYS)
    if missing or unknown:
        raise ValueError(
            f"App row {raw.get('id')!r}: missing inputs {missing}, unknown inputs {unknown}"
        )
    host = raw.get("host") or {}
    unknown_host = sorted(set(host) - {"label", "domain"})
    if unknown_host:
        raise ValueError(f"App row {raw['id']!r}: unknown host inputs {unknown_host}")
    return AppRow(
        id=str(raw["id"]),
        repository=str(raw["repository"]),
        path=str(raw["path"]),
        stores={str(k): str(v) for k, v in (raw.get("stores") or {}).items()},
        images=tuple(str(i) for i in raw["images"]),
        companions=tuple(str(c) for c in raw.get("companions") or ()),
        release_line=raw.get("release_line"),
        host_label=host.get("label"),
        domain=host.get("domain"),
        task_prefix=raw.get("task_prefix"),
    )


def load_app_rows(path: Path = APPS_YAML) -> tuple[AppRow, ...]:
    data = safe_load_text(yaml, path.read_text(encoding="utf-8")) or {}
    raws = data.get("apps") or ()
    if not raws:
        raise ValueError(f"{path} has no App row in the table 'apps'")
    return tuple(_row(raw) for raw in raws)


def app_row(app: str, path: Path = APPS_YAML) -> AppRow:
    """The row of App id ``app``, or of the service key ``<app>/<service>``."""
    app_id = app.split("/", 1)[0]
    for row in load_app_rows(path):
        if row.id == app_id:
            return row
    raise KeyError(f"no App row with id {app_id!r} in {path}")


def _ends_or_contains_env_suffix(label: str) -> bool:
    return (
        label.endswith(("-staging", "-branch"))
        or "-pr-" in label
        or "-branch-" in label
    )


def validate_rows(
    rows: Iterable[AppRow],
    *,
    repositories: Iterable[str],
    platform_labels: Iterable[str],
    platform_databases: Iterable[str],
) -> list[str]:
    """The problems of the App table: one line for each broken rule of §4.8.1."""
    rows = tuple(rows)
    repositories = set(repositories)
    platform_labels = set(platform_labels)
    platform_databases = set(platform_databases)
    problems: list[str] = []
    ids = [row.id for row in rows]
    labels: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    for row in rows:
        where = f"App row {row.id!r}"
        if not _ID.match(row.id):
            problems.append(f"{where}: rule 1: the id does not match [a-z][a-z0-9_]*")
        for other in ids:
            if other != row.id and other.startswith(row.id + "_"):
                problems.append(f"{where}: rule 2: the id is a prefix of {other!r}")
        if ids.count(row.id) > 1:
            problems.append(f"{where}: rule 2: the id is the id of another row")
        if row.id in _RESERVED_IDS or row.id.startswith(
            tuple(f"{r}_" for r in _RESERVED_IDS)
        ):
            problems.append(
                f"{where}: rule 3: the id is or starts with a project of infra2"
            )
        if row.id in platform_databases:
            problems.append(
                f"{where}: rule 3: the id is a database of a platform service"
            )
        label = row.label
        if not _LABEL.match(label) or _ends_or_contains_env_suffix(label):
            problems.append(
                f"{where}: rule 4: the host label {label!r} ends in -staging or -branch, "
                "contains -pr- or -branch-, or is not a DNS label"
            )
        if label in labels:
            problems.append(
                f"{where}: rule 4: the host label {label!r} is also the label of {labels[label]!r}"
            )
        labels[label] = row.id
        if label in platform_labels:
            problems.append(
                f"{where}: rule 4: a platform service routes the host label {label!r}"
            )
        for companion in row.companions:
            if companion in _RESERVED_COMPANIONS:
                problems.append(
                    f"{where}: rule 5: the companion {companion!r} is a reserved name"
                )
        if row.repository not in repositories:
            problems.append(
                f"{where}: the repository {row.repository!r} is not a row of repositories:"
            )
        for store, place in row.stores.items():
            if store not in STORES or place not in PLACES:
                problems.append(
                    f"{where}: the store {store}: {place} is not one of {STORES} x {PLACES}"
                )
        if row.release_line is not None and not _RELEASE_LINE.match(row.release_line):
            problems.append(
                f"{where}: the release line {row.release_line!r} is not vX or vX.Y"
            )
        if not row.images:
            problems.append(f"{where}: the row has no image")
        if not _TASK_PREFIX.match(row.tasks):
            problems.append(
                f"{where}: the task prefix {row.tasks!r} does not match [a-z][a-z0-9-]*-"
            )
        if row.tasks in prefixes:
            problems.append(
                f"{where}: the task prefix {row.tasks!r} is also the prefix of {prefixes[row.tasks]!r}"
            )
        prefixes[row.tasks] = row.id
    return problems


def _refuse_reserved(component: str) -> None:
    if component in _RESERVED_COMPONENTS or component.endswith("vault-agent"):
        raise ValueError(
            f"component {component!r} is reserved: use the store or Vault Agent names"
        )


@dataclass(frozen=True)
class InstanceNames:
    """The names of one instance. Use ``instance_names()`` to make one."""

    row: AppRow
    env: str
    alias: str | None
    platform_domain: str

    def _exception(self, name: str, qualifier: str) -> str | None:
        for key in ((self.row.id, name, qualifier), (self.row.id, name, "*")):
            if key in EXCEPTIONS:
                return EXCEPTIONS[key]
        return None

    def _fixed_env_only(self, what: str) -> None:
        if self.env == "preview":
            raise ValueError(f"{what} has no preview form (core.environments §4.8.2)")

    @property
    def suffix(self) -> str:
        if self.env == "production":
            return ""
        if self.env == "staging":
            return "-staging"
        return f"-{self.alias}"

    @property
    def vault_env(self) -> str:
        return "production" if self.env == "production" else "staging"

    def service_key(self, service: str = "app") -> str:
        return f"{self.row.id}/{service}"

    @property
    def dokploy_project(self) -> str:
        return self.row.id

    @property
    def dokploy_environment(self) -> str:
        return self.env

    def dokploy_compose(self, service: str = "app") -> str:
        if self.env == "preview":
            return f"{self.row.preview_slug}-{self.alias}"
        return service

    @property
    def host(self) -> str:
        live = self._exception("host", self.env)
        if live is not None:
            return live
        return (
            f"{self.row.label}{self.suffix}.{self.row.domain or self.platform_domain}"
        )

    def container(self, component: str) -> str:
        _refuse_reserved(component)
        base = self._exception("container", component) or f"{self.row.id}-{component}"
        return base + self.suffix

    def router(self, route: str) -> str:
        return f"{self.row.dash}-{route}{self.suffix}"

    def vault_agent_container(self, owner: str = "app") -> str:
        """``owner`` is a service of the App or an ``own`` store."""
        base = (
            self._exception("vault_agent", owner)
            or f"{self.row.id}-{owner}-vault-agent"
        )
        return base + self.suffix

    @property
    def preview_db_container(self) -> str:
        if self.env != "preview":
            raise ValueError("only a preview has a preview database")
        return f"{self.row.id}-preview-db{self.suffix}"

    @property
    def preview_secrets_id(self) -> str:
        return f"{self.row.id}/preview"

    def store_service_key(self, store: str) -> str:
        self._own(store)
        self._fixed_env_only("an own store")
        return f"{self.row.id}/{store}"

    def store_container(self, store: str) -> str:
        self._own(store)
        self._fixed_env_only("an own store")
        return f"{self.row.id}-{store}{self.suffix}"

    def store_probe(self, store: str) -> str:
        self._own(store)
        self._fixed_env_only("an own store")
        return f"{self.row.dash}-{store}-tcp"

    def _own(self, store: str) -> None:
        if self.row.stores.get(store) != "own":
            raise ValueError(f"App {self.row.id!r} has no own {store}")

    def data_path(self, owner: str) -> str:
        """``owner`` is an ``own`` store or a service with its own data."""
        self._fixed_env_only("a data path")
        base = self._exception("data_path", owner) or f"/data/{self.row.id}/{owner}"
        return base + self.suffix

    def vault_path(self, service: str = "app") -> str:
        from common.security.backends import vault_path

        return vault_path(self.row.id, self.vault_env, service)

    def vault_policy(self, service: str = "app") -> str:
        from common.security.backends import policy_name

        return policy_name(self.row.id, self.vault_env, service)

    @property
    def database(self) -> str:
        self._fixed_env_only("a database")
        return self.row.id

    @property
    def database_role(self) -> str:
        """The role of a ``shared`` Postgres; an own Postgres role is an App fact."""
        if self.row.stores.get("postgres") != "shared":
            raise ValueError(f"App {self.row.id!r} has no shared postgres")
        self._fixed_env_only("a database role")
        return f"{self.row.id}_app"

    @property
    def redis_prefix(self) -> str:
        if self.row.stores.get("redis") != "shared":
            raise ValueError(f"App {self.row.id!r} has no shared redis")
        self._fixed_env_only("a Redis key prefix")
        return f"{self.row.id}:"

    @property
    def bucket(self) -> str:
        env = "staging" if self.env == "preview" else self.env
        live = self._exception("bucket", env)
        if live is not None:
            return live
        return self.row.dash + ("" if env == "production" else "-staging")

    @property
    def telemetry_environment(self) -> str:
        """The value of ``deployment.environment.name``: ``<venv>`` or the alias."""
        return self.alias if self.env == "preview" else self.vault_env

    def telemetry_name(self, component: str) -> str:
        _refuse_reserved(component)
        return self._exception("telemetry", component) or f"{self.row.dash}-{component}"

    def probe(self, component: str, kind: str) -> str:
        _refuse_reserved(component)
        return f"{self.row.dash}-{component}-{kind}"

    def public_route_probe(self, route: str) -> str:
        return f"{self.row.dash}-{route}-public-route"

    def watchdog_signal(self, route: str) -> str:
        self._fixed_env_only("a watchdog signal")
        return f"{self.vault_env}.{self.row.dash}-{route}.public-route"

    def check_name(self, check: str, service: str = "app") -> str:
        return f"{self.service_key(service)}:{check}"

    @property
    def hooks_manifest_path(self) -> str:
        return (Path(self.row.path) / HOOKS_MANIFEST).as_posix()

    @property
    def env_manifest_path(self) -> str:
        return (Path(self.row.path) / ENV_MANIFEST).as_posix()


def instance_names(
    row: AppRow,
    env: str,
    alias: str | None = None,
    *,
    platform_domain: str | None = None,
) -> InstanceNames:
    """The names of the instance ``(row, env)``, or ``(row, alias)`` on preview."""
    env = "production" if env == "prod" else env
    if env not in ENVIRONMENTS:
        raise ValueError(f"unknown environment {env!r}: expected one of {ENVIRONMENTS}")
    if (env == "preview") != (alias is not None):
        raise ValueError("an alias is required on preview and refused elsewhere")
    if alias is not None and not _ALIAS.match(alias):
        raise ValueError(f"alias {alias!r} is not branch-<name>")
    if platform_domain is None:
        from common.core.environ import infra_domain

        platform_domain = infra_domain()
    return InstanceNames(row=row, env=env, alias=alias, platform_domain=platform_domain)


def telemetry_names(row: AppRow) -> tuple[str, ...]:
    """Each telemetry name of an App: component ``app``, then each telemetry exception.

    A name is the same in each environment. A component that follows the formula and is
    not ``app`` is not in the result.
    """
    names = [
        instance_names(row, "production", platform_domain="").telemetry_name("app")
    ]
    names += [
        live
        for (app, name, _qualifier), live in EXCEPTIONS.items()
        if app == row.id and name == "telemetry"
    ]
    return tuple(dict.fromkeys(names))


def app_layers(root: Path = REPO_ROOT, path: Path | None = None) -> dict[str, Path]:
    """The stack directory of each App: ``<root>/<id>/<id>``, in the order of the table."""
    rows = load_app_rows(path or root / "harness" / "apps.yaml")
    return {row.id: root / row.id / row.id for row in rows}


def task_prefixes(root: Path = REPO_ROOT, path: Path | None = None) -> dict[str, str]:
    """The prefix of the invoke tasks of each App layer (``AppRow.tasks``)."""
    rows = load_app_rows(path or root / "harness" / "apps.yaml")
    return {row.id: row.tasks for row in rows}


def platform_host_labels(root: Path = REPO_ROOT) -> frozenset[str]:
    """Each host label that a platform service routes (rule 4 of §4.8.1)."""
    from common.core.environ import OTEL_INGEST_SUBDOMAIN, SERVICE_SUBDOMAINS
    from common.core.registry import subdomains

    labels = {
        sub
        for service, sub in subdomains().items()
        if service.startswith(("platform/", "bootstrap/"))
    }
    labels |= set(SERVICE_SUBDOMAINS.values())
    labels.add(OTEL_INGEST_SUBDOMAIN)
    host = re.compile(r"Host\(`([a-z0-9-]+)(?:\$\{ENV_DOMAIN_SUFFIX\})?\.")
    for compose in sorted((root / "platform").glob("*/compose.yaml")):
        labels |= set(host.findall(compose.read_text(encoding="utf-8")))
    return frozenset(labels)


def platform_database_names(root: Path = REPO_ROOT) -> frozenset[str]:
    """Each database of a platform service (rule 3 of §4.8.1).

    Rule 3 refuses the prefix ``platform_`` and rule 2 refuses an App id that starts
    with another App id and ``_``.
    """
    literal = re.compile(r"CREATE DATABASE ([a-z_][a-z0-9_]*)")
    names: set[str] = set(_BUILT_IN_DATABASES)
    for source in sorted((root / "platform").glob("*/*.py")):
        names |= set(literal.findall(source.read_text(encoding="utf-8")))
    return frozenset(names)
