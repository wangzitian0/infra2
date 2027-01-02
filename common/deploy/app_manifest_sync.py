"""Project the App stack manifest copies from the App release that infra2 pins (#1822, #1823).

Each App stack holds a copy of the App environment manifests: ``env.manifest.json``.
The copy feeds the committed Vault Agent template and policy (``secrets_render``), the
secret supply and reconcile (``registry.store_keys``) and the compose contract check of
``verify_app_manifests``. This module makes each copy a generated projection of the App
manifests at one App release: it fetches the manifests at that release, merges them with
``common.security.manifest_merge`` (as ``registry.merged_manifest`` does), and writes
the result in the ``EnvironmentManifest.to_dict`` form.

The copy also keeps a field that the pinned release dropped while the compose file of the
stack still sets it (#2779): production can run an older release than the pin, and a rollback
renders against this copy. A field that the Vault template renders leaves with the release. Remove the variable
from the compose file, then ``--write``, to drop such a field.

``--check`` compares each copy with the projection at the tag in ``harness/repos.yaml``.
``--write`` rewrites each copy and the Vault files that ``secrets_render`` derives from it.

Each stack also holds ``env.binding.json``: the supply facts of each variable (#2167).
It is the second output of the projection (``binding_of`` the merged manifest), and
``--check`` and ``--write`` treat it as they treat the copy. An App manifest of contract
version 2 states the supply facts itself: its entries follow the App. An App manifest
of contract version 3 states the application facts only: the projection joins it with
the binding file, so its entries stay as infra2 wrote them. ``--check`` and ``--write``
preserve declared lead-ahead entries in ``env.binding.json`` for variables not yet
declared at the pinned release.
``sync_app_releases`` calls ``write_copies`` when it advances a tag, so the train PR
carries the regenerated copy.
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import yaml

from common.security.default_bindings import effective_binding, minimal_binding
from common.security.manifest_merge import merge_manifests
from common.security.manifest_model import (
    BINDING_FILE_NAME,
    EnvironmentManifest,
    binding_of,
    is_application_manifest,
    load_binding,
    render_binding,
)

from common.core._sdk_wire import field_rendered
from common.core.constants import APP_SOURCES, REPO_ROOT
from common.core.http_transport import http_get
from common.deploy.app_contract import APP_UPSTREAM_MANIFESTS, parse_manifest
from common.deploy.compose_compile import stack_from_text
from common.deploy.yaml_text import safe_load_text
from common.security.registry import SERVICES, Service

ROOT = REPO_ROOT

Fetcher = Callable[[str], bytes]


def app_service_for(service_id: str) -> str:
    """The ``harness/repos.yaml`` App service that pins the release of ``service_id``."""
    return f"{service_id.split('/', 1)[0]}/app"


def upstream_paths(service_id: str) -> tuple[str, ...]:
    """The App repository paths that the copy of ``service_id`` projects, in merge order."""
    app_name = service_id.split("/", 1)[0]
    paths = tuple(
        path
        for owner, path in APP_UPSTREAM_MANIFESTS.get(app_name, ())
        if owner == service_id
    )
    if not paths:
        raise ValueError(f"no upstream manifests registered for {service_id!r}")
    return paths


def projected_services(services: Sequence[Service] = SERVICES) -> tuple[Service, ...]:
    """The fixed-environment stacks whose copy is an App projection."""
    owners = {
        owner for entries in APP_UPSTREAM_MANIFESTS.values() for owner, _ in entries
    }
    return tuple(s for s in services if not s.preview and s.id in owners)


def manifest_url(repo_slug: str, ref: str, path: str) -> str:
    """The raw URL of ``path`` at ``ref``; a ``v*`` tag reads as ``refs/tags/<tag>``."""
    git_ref = f"refs/tags/{ref}" if ref.startswith("v") else ref
    return f"https://raw.githubusercontent.com/{repo_slug}/{git_ref}/{path}"


def binding_path(service: Service) -> str:
    """The path of the binding file of ``service``."""
    return f"{service.directory}/{BINDING_FILE_NAME}"


def project(
    service: Service,
    ref: str,
    *,
    repo_slug: str | None = None,
    fetcher: Fetcher | None = None,
    root: Path = ROOT,
) -> EnvironmentManifest:
    """The projection of the App manifests of ``service`` at App release ``ref``.

    A manifest of contract version 3 is joined with the binding file of the stack
    under ``root``.
    """
    slug = repo_slug or APP_SOURCES.get(app_service_for(service.id), "")
    if not slug:
        raise ValueError(f"no source repository registered for {service.id!r}")
    fetch = fetcher or http_get
    parsed: list[tuple[str, EnvironmentManifest]] = []
    for path in upstream_paths(service.id):
        url = manifest_url(slug, ref, path)
        try:
            body = fetch(url)
        except SystemExit as exc:
            raise ValueError(
                f"failed to fetch manifest {path} from {url}: {exc}"
            ) from None
        label = f"{path} at {url}"
        binding = None
        if is_application_manifest(body):
            rel = binding_path(service)
            if not (root / rel).is_file():
                raise ValueError(
                    f"{rel} is missing: {label} is contract version 3 and needs "
                    "the binding of the stack"
                )
            binding = effective_binding(
                service.id,
                load_binding((root / rel).read_text(encoding="utf-8"), label=rel),
                manifest=body,
            )
        parsed.append(
            (label, parse_manifest(body, label=label, strict=True, binding=binding))
        )
    return merge_manifests(parsed, source=f"infra2/{service.id}")


def render(manifest: EnvironmentManifest) -> str:
    """The committed text of a copy: ``EnvironmentManifest.to_dict`` key order, indent 2."""
    return json.dumps(manifest.to_dict(), indent=2) + "\n"


def _copy_path(service: Service) -> str:
    return service.manifests[0]


def _composed_names(service: Service, *, root: Path) -> set[str]:
    """The variables that a service of the deployed compose text of the stack sets."""
    rel = f"{service.directory}/compose.yaml"
    compose = root / rel
    if not compose.is_file():
        return set()
    compiled = stack_from_text(rel, compose.read_text(encoding="utf-8")).compiled
    names: set[str] = set()
    for spec in safe_load_text(yaml, compiled)["services"].values():
        environment = spec.get("environment") or {}
        if isinstance(environment, list):
            environment = [str(item).partition("=")[0] for item in environment]
        names.update(environment)
    return names


def _expected_copy(
    service: Service, manifest: EnvironmentManifest, *, root: Path
) -> str:
    """The projection, then each committed field that infra2 still supplies (#2779)."""
    target = root / _copy_path(service)
    try:
        committed = EnvironmentManifest.from_dict(
            json.loads(target.read_text(encoding="utf-8"))
        )
    except (FileNotFoundError, ValueError):
        # No readable copy holds no field to keep; ``check`` still reports the difference.
        return render(manifest)
    declared = {name for f in manifest.fields for name in (f.env, *f.aliases)}
    composed = _composed_names(service, root=root)
    kept = tuple(
        f
        for f in committed.fields
        if f.env in composed
        and declared.isdisjoint((f.env, *f.aliases))
        and not field_rendered(f)
    )
    if not kept:
        return render(manifest)
    return render(
        EnvironmentManifest(
            source=manifest.source,
            fields=(*manifest.fields, *kept),
            contract_version=manifest.contract_version,
        )
    )


def _expected_binding(
    service: Service,
    manifest: EnvironmentManifest,
    *,
    root: Path,
) -> str:
    """Expected ``env.binding.json`` text, preserving declared lead-ahead entries."""
    manifest_envs = {field.env for field in manifest.fields}
    binding = minimal_binding(
        service.id,
        binding_of(manifest),
        manifest=manifest.to_dict(),
    )
    rel = binding_path(service)
    target = root / rel
    if target.is_file():
        existing = load_binding(target.read_text(encoding="utf-8"), label=rel)
        for env, facts in existing.items():
            if env not in manifest_envs:
                binding[env] = facts
    return render_binding(dict(sorted(binding.items())))


def check(
    tags: Mapping[str, str],
    *,
    root: Path = ROOT,
    services: Sequence[Service] = SERVICES,
    fetcher: Fetcher | None = None,
) -> list[str]:
    """One problem per copy that differs from its projection at the pinned App tag."""
    problems: list[str] = []
    for service in projected_services(services):
        tag = tags.get(app_service_for(service.id), "")
        if not tag:
            problems.append(f"{service.id}: harness/repos.yaml pins no release tag")
            continue
        manifest = project(service, tag, fetcher=fetcher, root=root)
        pairs = (
            (_copy_path(service), _expected_copy(service, manifest, root=root)),
            (binding_path(service), _expected_binding(service, manifest, root=root)),
        )
        for rel, expected in pairs:
            target = root / rel
            current = target.read_text(encoding="utf-8") if target.is_file() else ""
            if current != expected:
                diff = difflib.unified_diff(
                    current.splitlines(),
                    expected.splitlines(),
                    rel,
                    f"projection at {tag}",
                    lineterm="",
                )
                problems.append("\n".join(diff))
    return problems


def write_copies(
    refs: Mapping[str, str],
    *,
    root: Path = ROOT,
    services: Sequence[Service] = SERVICES,
    fetcher: Fetcher | None = None,
) -> list[str]:
    """Rewrite the copy of each stack whose App is in ``refs``, then its Vault files.

    ``refs`` maps an App service (``truealpha/app``) to a release tag or commit SHA.
    Returns the relative paths whose content changed. The Vault files are the
    ``secrets_render`` outputs of every registered stack that reads a rewritten copy,
    the preview stacks included.
    """
    from common.security import secrets_render

    changed: list[str] = []
    rewritten: set[str] = set()
    for service in projected_services(services):
        ref = refs.get(app_service_for(service.id), "")
        if not ref:
            continue
        rel = _copy_path(service)
        manifest = project(service, ref, fetcher=fetcher, root=root)
        outputs = (
            (rel, _expected_copy(service, manifest, root=root)),
            (binding_path(service), _expected_binding(service, manifest, root=root)),
        )
        for out_rel, text in outputs:
            target = root / out_rel
            if not target.is_file() or target.read_text(encoding="utf-8") != text:
                target.write_text(text, encoding="utf-8")
                changed.append(out_rel)
        rewritten.add(rel)
    for service in services:
        if not service.generated or not rewritten.intersection(service.manifests):
            continue
        for name, content in secrets_render.committed_files(service, root=root).items():
            rel = f"{service.directory}/{name}"
            target = root / rel
            if not target.is_file() or target.read_text(encoding="utf-8") != content:
                target.write_text(content, encoding="utf-8")
                changed.append(rel)
    return changed


def pinned_tags(root: Path = ROOT) -> dict[str, str]:
    """The App ``release_tag`` entries of ``harness/repos.yaml`` under ``root``."""
    from common.deploy.reconcile_iac_inputs import load_app_release_tags

    return load_app_release_tags(root)


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check", action="store_true", help="Compare each copy with its projection."
    )
    mode.add_argument(
        "--write", action="store_true", help="Rewrite each copy and its Vault files."
    )
    args = parser.parse_args(argv)
    tags = pinned_tags(root)
    if args.write:
        for rel in write_copies(tags, root=root):
            print(f"wrote {rel}")
        return 0
    problems = check(tags, root=root)
    for problem in problems:
        print(problem)
    print(
        "app manifest copies: ok"
        if not problems
        else f"app manifest copies: {len(problems)} problem(s)"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
