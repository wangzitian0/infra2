"""Platform images that CI builds from this repository and publishes to GHCR (#1822).

A raw Dokploy compose (``sourceType="raw"``) has no checkout, so a stack cannot `build:`
its image at deploy time. CI builds each image in ``PLATFORM_IMAGES`` from its Dockerfile
and pushes ``<repository>:<tag>`` (``.github/workflows/platform-images.yml``).

The tag is the first ``TAG_LENGTH`` hex characters of the input hash: the sha256 over
``<repo-relative path>:<sha256 of bytes>`` of the Dockerfile and of each file that it
copies (the file set of the config hash, ``config_hash._dockerfile_copy_sources``).

An image has one of three tag kinds (``PlatformImage.tag_kind``):

- ``inputs``: the compose pins ``<repository>:<tag>@sha256:<digest>``. ``pin_problems`` fails
  when the pinned tag is not the tag of the files in this checkout, so a Dockerfile edit
  without a new pin cannot merge. The CI job compares the pinned digest with the GHCR digest
  of the tag. Use it for an image whose inputs seldom change.
- ``commit``: the tag is the full infra2 commit SHA. The compose names
  ``<repository>:${INFRA_IAC_REF:?}``; the deploy issues ``INFRA_IAC_REF``, the commit that it
  deploys (``common/deploy/sync_pipeline.py``). CI builds the tag on each push to ``main``.
  No PR edits a pin.
- ``input_auto``: the tag is the 32-hex input-file hash (same formula as ``inputs``), without
  requiring a manual digest pin in compose. The compose names
  ``<repository>:${<env_var>:?}``; the deploy issues ``<env_var>=<expected_tag>`` and waits
  for ``<expected_tag>``. CI skips rebuild+push whenever GHCR already has that input tag,
  avoiding unnecessary image pulls on unrelated commits.

CI pushes a tag only when GHCR does not have it, so a tag holds one image.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from common.deploy.yaml_text import safe_load_text

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = "ghcr.io/wangzitian0"
TAG_LENGTH = 32
TAG_KINDS = ("inputs", "commit", "input_auto")
# The compose tag of a ``commit`` image. ``:?`` stops `docker compose` when the deploy
# issues no INFRA_IAC_REF, so the stack never pulls another tag.
COMMIT_TAG = "${INFRA_IAC_REF:?}"
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class PlatformImage:
    """One image that CI builds from this repository, and the compose that pins it."""

    key: str
    repository: str
    dockerfile: str  # repo-relative path
    context: str  # repo-relative build context
    compose: str  # repo-relative compose file that pins the image
    services: tuple[str, ...]  # compose services that run the image
    tag_kind: str = "inputs"  # one of TAG_KINDS
    env_var: str = ""  # required when tag_kind == "input_auto"

    def __post_init__(self) -> None:
        if self.tag_kind not in TAG_KINDS:
            raise ValueError(
                f"{self.key}: tag_kind {self.tag_kind!r} is not in {TAG_KINDS}"
            )
        if self.tag_kind == "input_auto" and not self.env_var:
            raise ValueError(f"{self.key}: tag_kind 'input_auto' requires env_var")

    @property
    def commit_ref(self) -> str:
        """The exact compose image value of a ``commit`` image."""
        return f"{self.repository}:{COMMIT_TAG}"

    @property
    def auto_ref(self) -> str:
        """The exact compose image value of an ``input_auto`` image."""
        return f"{self.repository}:${{{self.env_var}:?}}"

    @property
    def pin_re(self) -> re.Pattern[str]:
        return re.compile(
            rf"^{re.escape(self.repository)}:(?P<tag>[0-9a-f]{{{TAG_LENGTH}}})"
            r"@(?P<digest>sha256:[0-9a-f]{64})$"
        )


PLATFORM_IMAGES: dict[str, PlatformImage] = {
    image.key: image
    for image in (
        PlatformImage(
            key="s3",
            repository=f"{REGISTRY}/infra2-s3",
            dockerfile="platform/03.s3/Dockerfile",
            context=".",
            compose="platform/03.s3/compose.yaml",
            services=("s3",),
        ),
        # The image copies only the runtime alerting/core/observability/security packages,
        # runtime deploy helpers, and probe-runner tools (excluding common/tests and
        # rollout/reconcile tooling). input_auto uses the 32-hex input hash so unrelated
        # commits reuse the existing GHCR image without rebuilding or pulling (#1822, #2193).
        PlatformImage(
            key="alerting",
            repository=f"{REGISTRY}/infra2-alerting",
            dockerfile="platform/12.alerting/Dockerfile",
            context=".",
            compose="platform/12.alerting/compose.yaml",
            services=("feishu-alert-bridge", "infra-probe-runner"),
            tag_kind="input_auto",
            env_var="INFRA_ALERTING_IMAGE_TAG",
        ),
    )
}


def commit_image_repositories(service_id: str) -> tuple[str, ...]:
    """GHCR repositories of dynamic-tag images (``commit`` / ``input_auto``) run by ``service_id``.

    The deploy waits until each repository exposes the resolved deploy tag
    (``ServiceSpec.image_repositories``, ``preflight._wait_for_image_dependencies``).
    """
    from common.deploy.dependencies import service_key_from_path

    return tuple(
        image.repository
        for image in PLATFORM_IMAGES.values()
        if image.tag_kind in ("commit", "input_auto")
        and service_key_from_path(image.compose) == service_id
    )


def input_files(image: PlatformImage, root: Path = REPO_ROOT) -> list[Path]:
    """The Dockerfile and each file that it copies, sorted. Raises when a file is missing."""
    from common.deploy.config_hash import _dockerfile_copy_sources

    root = root.resolve()
    dockerfile = (root / image.dockerfile).resolve()
    if not dockerfile.is_file():
        raise FileNotFoundError(
            f"{image.key}: Dockerfile {image.dockerfile} does not exist"
        )
    context = (root / image.context).resolve()
    return sorted({dockerfile, *_dockerfile_copy_sources(dockerfile, context)})


def input_hash(image: PlatformImage, root: Path = REPO_ROOT) -> str:
    """sha256 over ``<repo-relative path>:<sha256 of bytes>`` of each input file."""
    root = root.resolve()
    lines = [
        f"{path.relative_to(root).as_posix()}:{hashlib.sha256(path.read_bytes()).hexdigest()}"
        for path in input_files(image, root)
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def expected_tag(image: PlatformImage, root: Path = REPO_ROOT) -> str:
    return input_hash(image, root)[:TAG_LENGTH]


def expected_tag_for_ref(
    image: PlatformImage, git_ref: str, root: Path = REPO_ROOT
) -> str:
    """Compute ``expected_tag`` from the tree at ``git_ref``, falling back to ``root``."""
    resolved_root = root.resolve()
    ref_clean = str(git_ref or "").strip()
    if not ref_clean or not (resolved_root / ".git").exists():
        return expected_tag(image, resolved_root)
    ref_proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref_clean}^{{commit}}"],
        cwd=resolved_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if ref_proc.returncode != 0:
        return expected_tag(image, resolved_root)
    target_sha = ref_proc.stdout.strip().lower()
    head_proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        cwd=resolved_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if head_proc.returncode == 0 and head_proc.stdout.strip().lower() == target_sha:
        return expected_tag(image, resolved_root)
    archive = subprocess.run(
        ["git", "archive", "--format=tar", target_sha],
        cwd=resolved_root,
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:
        return expected_tag(image, resolved_root)
    with tempfile.TemporaryDirectory(prefix="platform-image-ref-") as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
            tf.extractall(tmp_path, filter="fully_trusted")
        return expected_tag(image, tmp_path)


def auto_image_env(
    service_id: str | None = None, root: Path = REPO_ROOT
) -> dict[str, str]:
    """Environment variables carrying 32-hex input tags for ``input_auto`` images."""
    from common.deploy.dependencies import service_key_from_path

    return {
        image.env_var: expected_tag(image, root)
        for image in PLATFORM_IMAGES.values()
        if image.tag_kind == "input_auto"
        and image.env_var
        and (service_id is None or service_key_from_path(image.compose) == service_id)
    }


def wait_tag_for_service(service_id: str, iac_sha: str, root: Path = REPO_ROOT) -> str:
    """Return the image tag ``deploy_v2`` waits on for ``service_id`` at ``iac_sha``."""
    from common.deploy.dependencies import service_key_from_path

    for image in PLATFORM_IMAGES.values():
        if (
            image.tag_kind == "input_auto"
            and service_key_from_path(image.compose) == service_id
        ):
            return expected_tag_for_ref(image, iac_sha, root)
    return iac_sha


def pinned_refs(image: PlatformImage, root: Path = REPO_ROOT) -> dict[str, str]:
    """``{service: image value}`` of each service that runs the image. Raises when unreadable."""
    text = (root / image.compose).read_text(encoding="utf-8")
    services = (safe_load_text(yaml, text) or {}).get("services") or {}
    return {
        name: str((services.get(name) or {}).get("image") or "")
        for name in image.services
    }


def pin_problems(root: Path = REPO_ROOT) -> list[str]:
    """Each pin that is malformed, builds, or names a tag that is not its tag kind."""
    problems: list[str] = []
    for image in PLATFORM_IMAGES.values():
        tag = expected_tag(image, root) if image.tag_kind == "inputs" else ""
        text = (root / image.compose).read_text(encoding="utf-8")
        services = (safe_load_text(yaml, text) or {}).get("services") or {}
        for name in image.services:
            where = f"{image.compose} service {name!r}"
            spec = services.get(name)
            if not isinstance(spec, dict):
                problems.append(f"{where} does not exist")
                continue
            if "build" in spec:
                problems.append(
                    f"{where} has `build:`; CI publishes {image.repository}"
                )
            ref = str(spec.get("image") or "")
            if image.tag_kind == "commit":
                if ref != image.commit_ref:
                    problems.append(f"{where} image {ref!r} is not {image.commit_ref}")
                continue
            if image.tag_kind == "input_auto":
                if ref != image.auto_ref:
                    problems.append(f"{where} image {ref!r} is not {image.auto_ref}")
                continue
            match = image.pin_re.match(ref)
            if not match:
                problems.append(
                    f"{where} image {ref!r} is not {image.repository}:<tag>@sha256:<digest>"
                )
            elif match["tag"] != tag:
                problems.append(
                    f"{where} pins tag {match['tag']}; the input files give {tag}. "
                    f"Push the branch; the platform-images job prints the new pin."
                )
    return problems


def _sha(value: str, name: str) -> str:
    value = value.strip().lower()
    if value and not _COMMIT_RE.match(value):
        raise ValueError(f"{name} must be a full 40-hex SHA, got {value!r}")
    return value


def build_matrix(
    root: Path = REPO_ROOT,
    commit: str = "",
    *,
    commit_only: bool = False,
    check: str = "",
    changed: frozenset[str] | None = None,
) -> list[dict[str, str]]:
    """One row per image for the CI publish job.

    - ``commit``: the full SHA to publish. Each ``commit`` image gets kind ``commit`` and
      the tag ``<commit>``. A push to ``main`` and a manual run pass it.
    - ``commit_only``: no ``inputs`` row. A manual run for an older commit passes it: this
      table describes the images, and the old tree is only the build source.
    - ``check`` and ``changed`` (a pull request, without ``commit``): each ``commit`` image
      with an input file in ``changed`` (repo-relative paths) gets kind ``check`` and the
      tag ``check-<check>``. CI builds that row and pushes nothing.
    """
    commit = _sha(commit, "commit")
    check = _sha(check, "check")
    if commit and check:
        raise ValueError("pass commit or check, not both")
    if commit_only and not commit:
        raise ValueError("commit_only needs commit")
    rows = []
    for image in PLATFORM_IMAGES.values():
        row = {
            "key": image.key,
            "dockerfile": image.dockerfile,
            "context": image.context,
            "compose": image.compose,
            "pinned_digest": "",
        }
        if image.tag_kind in ("commit", "input_auto"):
            if commit:
                if image.tag_kind == "input_auto":
                    tag = expected_tag_for_ref(image, commit, root)
                    rows.append(
                        {
                            **row,
                            "kind": "input_auto",
                            "image": f"{image.repository}:{tag}",
                        }
                    )
                else:
                    rows.append(
                        {
                            **row,
                            "kind": "commit",
                            "image": f"{image.repository}:{commit}",
                        }
                    )
            elif check and changed is not None:
                inputs = {
                    path.relative_to(root.resolve()).as_posix()
                    for path in input_files(image, root)
                }
                if inputs & changed:
                    rows.append(
                        {
                            **row,
                            "kind": "check",
                            "image": f"{image.repository}:check-{check}",
                        }
                    )
            continue
        if commit_only:
            continue
        digests = sorted(
            {
                m["digest"]
                for ref in pinned_refs(image, root).values()
                if (m := image.pin_re.match(ref))
            }
        )
        rows.append(
            {
                **row,
                "kind": "inputs",
                "image": f"{image.repository}:{expected_tag(image, root)}",
                "pinned_digest": digests[0] if len(digests) == 1 else "",
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    matrix = sub.add_parser(
        "matrix", help="print the CI publish matrix as one JSON line"
    )
    matrix.add_argument(
        "--commit",
        default="",
        help="full SHA to publish as the tag of each commit image",
    )
    matrix.add_argument(
        "--commit-only",
        action="store_true",
        help="no inputs-tagged row (a manual run for an older commit)",
    )
    matrix.add_argument(
        "--check",
        default="",
        help="full SHA of a pull request run: build, not push, a changed commit image",
    )
    matrix.add_argument(
        "--changed",
        default="",
        help="file that lists the changed repo-relative paths, one per line",
    )
    sub.add_parser(
        "check", help="exit 1 when a compose pin does not match its input files"
    )
    args = parser.parse_args(argv)
    if args.command == "matrix":
        changed = None
        if args.changed:
            text = Path(args.changed).read_text(encoding="utf-8")
            changed = frozenset(
                line.strip() for line in text.splitlines() if line.strip()
            )
        rows = build_matrix(
            commit=args.commit,
            commit_only=args.commit_only,
            check=args.check,
            changed=changed,
        )
        print(json.dumps(rows, separators=(",", ":")))
        return 0
    problems = pin_problems()
    for problem in problems:
        print(f"platform image pin: {problem}", file=sys.stderr)
    print(f"platform images: {len(PLATFORM_IMAGES)}; problems: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
