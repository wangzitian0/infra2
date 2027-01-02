"""Pull-based App release pin and Canary SDK pin PR sync bot (#1416, #1639, #2193).

Invoked by the ``sync-inputs`` job of ``.github/workflows/reconcile-iac-inputs.yml`` via
``python -m common.deploy.pin_sync_bot``. Kept separate from ``reconcile_iac_inputs`` so
PR-bot pin management and release-train execution stay decoupled.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from typing import Any

from common.core._sdk_wire import read_locked_sdk_version
from common.core.constants import APP_SOURCES, REPO_ROOT
from common.core.environ import infra_domain
from common.deploy.app_contract import git_url, next_app_release_tag
from common.deploy.app_manifest_sync import write_copies as write_app_manifest_copies
from common.deploy.canary_graduation import graduate_canary_line, is_staging_only
from common.deploy.canary_lines import (
    _line_matches,
    canary_line_for_version,
    canary_lines,
    line_of,
)
from common.deploy.dependencies import explain_fanout, load_dependency_manifest
from common.deploy.git_refs import next_patch_tag
from common.deploy.preflight import assert_app_version_ref_on_main
from common.deploy.preview_train import preview_apps
from common.deploy.reconcile_iac_inputs import (
    HARNESS_REPOS_PATH,
    MANIFEST_PATH,
    SERVICE_TO_APP_REPO_ID,
    UnverifiedSdkError,
    assert_app_sdk_version_verified,
    default_github_repository,
    load_app_release_tags,
)
from common.deploy.release_markers import (
    RELEASE_TAG_RE,
    newest_release_tag,
    version_key,
)
from common.deploy.schema_gate import declared_schema_check_problem
from common.deploy.stage_record_reader import open_url, read_preview_ancestor_record

PREVIEW_STAGE_ENV = "preview.runtime"

#: The sync pull request keeps its head while its own files are unchanged and its base is at
#: most this old behind ``main``. Every push replaces the head: its checks run again and the
#: merge gate's quiet period starts again, so a sync run every 15 minutes must not push only
#: because ``main`` moved. Half of ``PR_BEHIND_MAX_AGE_SECONDS`` of the gate
#: (``common/gate/evaluator.py``): the base is renewed before the gate would ask for it.
KEEP_HEAD_MAX_BASE_LAG_SECONDS = 12 * 60 * 60


#: The subject of a revert commit (``tools/revert_red_app.py``). A hold on a reverted release
#: reads each such commit, whatever its age.
REVERT_COMMIT_PREFIX = "fix(train): revert "

_TOP_LEVEL_KEY = re.compile(r"^[A-Za-z_][\w-]*:", re.MULTILINE)


def _repositories_block(text: str) -> tuple[int, int]:
    """Return the span of the top-level ``repositories:`` block of ``harness/repos.yaml``.

    Other top-level tables (for example ``apps:``) can hold an ``- id:`` line with the
    same id. The writer must not change them.
    """
    start = re.search(r"^repositories:[ \t]*$", text, re.MULTILINE)
    if start is None:
        raise ValueError(f"no top-level 'repositories:' block in {HARNESS_REPOS_PATH}")
    end = _TOP_LEVEL_KEY.search(text, start.end())
    return start.end(), end.start() if end else len(text)


def update_repos_yaml_release_tags(
    repo_root: Path,
    updates: Mapping[str, str],
) -> bool:
    """Update ``release_tag`` entries in ``harness/repos.yaml`` preserving comments."""
    if not updates:
        return False
    target = Path(repo_root) / HARNESS_REPOS_PATH
    text = target.read_text(encoding="utf-8")
    new_text = text
    for service, new_tag in sorted(updates.items()):
        if not RELEASE_TAG_RE.fullmatch(new_tag):
            raise ValueError(f"invalid release tag {new_tag!r} for {service}")
        repo_id = SERVICE_TO_APP_REPO_ID.get(service)
        lo, hi = _repositories_block(new_text)
        if repo_id:
            # One entry only: the match stops before the next `- id:` line.
            pattern = re.compile(
                rf"(^[ \t]*-[ \t]+id:[ \t]+{re.escape(repo_id)}[ \t]*$"
                rf"(?:(?!^[ \t]*-[ \t]+id:)[\s\S])*?^[ \t]*release_tag:[ \t]*)"
                rf"(v[0-9]+\.[0-9]+\.[0-9]+)",
                re.MULTILINE,
            )
            block, count = pattern.subn(rf"\g<1>{new_tag}", new_text[lo:hi], count=1)
        elif service in APP_SOURCES:
            pattern = re.compile(
                rf"(^[ \t]*app_releases:[ \t]*$"
                rf"(?:(?!^[ \t]*-[ \t]+id:)[\s\S])*?"
                rf"^[ \t]+{re.escape(service)}:[ \t]*$"
                rf"(?:(?!^[ \t]*-[ \t]+id:)(?!^[ \t]+release_tag:)[\s\S])*?"
                rf"^[ \t]+release_tag:[ \t]*)"
                rf"(v[0-9]+\.[0-9]+\.[0-9]+)",
                re.MULTILINE,
            )
            block, count = pattern.subn(rf"\g<1>{new_tag}", new_text[lo:hi], count=1)
        else:
            raise ValueError(f"unknown app service {service!r}")
        new_text = new_text[:lo] + block + new_text[hi:]
        if count != 1:
            raise ValueError(
                f"could not locate release_tag for {repo_id or service!r} in {HARNESS_REPOS_PATH}"
            )
    if new_text == text:
        return False
    target.write_text(new_text, encoding="utf-8")
    return True


def _reverted_app_tags(
    repo_root: Path,
    pinned_tags: Mapping[str, str],
    *,
    max_commits: int = 20,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, set[str]]:
    """Return remote App tags that were already pinned and reverted in ``harness/repos.yaml``.

    The newest ``max_commits`` commits of the file are read, and every revert commit
    (``REVERT_COMMIT_PREFIX``) of any age: the pin of its parent is the release that it
    moved back. The hold on a red release lasts until a newer App tag exists."""
    root_path = Path(repo_root)
    if not (root_path / ".git").exists():
        return {}
    try:
        logged = runner(
            [
                "git",
                "log",
                "--format=%H",
                "-n",
                str(max_commits),
                "--",
                HARNESS_REPOS_PATH,
            ],
            cwd=root_path,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if getattr(logged, "returncode", 1) != 0:
        return {}
    reverted: dict[str, set[str]] = {}
    for sha in (logged.stdout or "").splitlines():
        rev = sha.strip()
        if not rev:
            continue
        try:
            hist_tags = load_app_release_tags(root_path, rev=rev, runner=runner)
        except Exception:  # noqa: BLE001
            continue
        _collect_reverted(hist_tags, pinned_tags, reverted)
    for before, _after in revert_pins(root_path, runner=runner):
        _collect_reverted(before, pinned_tags, reverted)
    return reverted


def revert_pins(
    root_path: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[tuple[dict[str, str], dict[str, str]]]:
    """``(pins before, pins after)`` of each revert commit (``REVERT_COMMIT_PREFIX``) of
    ``harness/repos.yaml``, whatever its age: the releases that a revert moved back."""
    try:
        marked = runner(
            [
                "git",
                "log",
                "--format=%H",
                "--extended-regexp",
                f"--grep=^{re.escape(REVERT_COMMIT_PREFIX)}",
                "--",
                HARNESS_REPOS_PATH,
            ],
            cwd=root_path,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(marked, "returncode", 1) != 0:
        return []
    found: list[tuple[dict[str, str], dict[str, str]]] = []
    for sha in (marked.stdout or "").splitlines():
        if not sha.strip():
            continue
        try:
            found.append(
                (
                    load_app_release_tags(
                        root_path, rev=f"{sha.strip()}^", runner=runner
                    ),
                    load_app_release_tags(root_path, rev=sha.strip(), runner=runner),
                )
            )
        except Exception:  # noqa: BLE001
            continue
    return found


def _collect_reverted(
    hist_tags: Mapping[str, str],
    pinned_tags: Mapping[str, str],
    reverted: dict[str, set[str]],
) -> None:
    for service, hist_tag in hist_tags.items():
        pinned = pinned_tags.get(service, "")
        if (
            pinned
            and RELEASE_TAG_RE.fullmatch(pinned)
            and RELEASE_TAG_RE.fullmatch(hist_tag)
            and version_key(hist_tag) > version_key(pinned)
        ):
            reverted.setdefault(service, set()).add(hist_tag)


def _query_remote_app_refs(
    repo_url: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[str, dict[str, str]]:
    """Return ``(main_sha, {tag_name: commit_sha})`` for ``v*.*.*`` tags in ``repo_url``."""
    listed = runner(
        ["git", "ls-remote", "--refs", "--tags", "--heads", repo_url],
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        raise RuntimeError(
            f"git ls-remote failed for {repo_url}: {(listed.stderr or '').strip()}"
        )
    raw_refs: dict[str, str] = {}
    for line in (listed.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            raw_refs[parts[1]] = parts[0].strip().lower()
    main_sha = raw_refs.get("refs/heads/main", "")
    peeled = runner(
        ["git", "ls-remote", "--tags", repo_url],
        capture_output=True,
        text=True,
    )
    if peeled.returncode == 0:
        for line in (peeled.stdout or "").splitlines():
            parts = line.strip().split()
            if len(parts) == 2:
                raw_refs[parts[1]] = parts[0].strip().lower()
    tag_shas: dict[str, str] = {}
    for ref, sha in raw_refs.items():
        if not ref.startswith("refs/tags/") or ref.endswith("^{}"):
            continue
        tag = ref.removeprefix("refs/tags/")
        if RELEASE_TAG_RE.fullmatch(tag):
            tag_shas[tag] = raw_refs.get(f"{ref}^{{}}", sha)
    return main_sha, tag_shas


_PYPROJECT_SDK_WHEEL_RE = re.compile(
    r"(https://github\.com/wangzitian0/infra2-sdk/releases/download/)"
    r"v\d+\.\d+\.\d+/infra2_sdk-\d+\.\d+\.\d+(-py3-none-any\.whl)"
)


def _update_pyproject_sdk_pin(repo_root: Path, target_sdk: str) -> bool:
    """Update the ``infra2-sdk`` release wheel URL in ``pyproject.toml``."""
    pyproject_path = Path(repo_root) / "pyproject.toml"
    if not pyproject_path.is_file():
        return False
    text = pyproject_path.read_text(encoding="utf-8")
    updated, count = _PYPROJECT_SDK_WHEEL_RE.subn(
        rf"\g<1>v{target_sdk}/infra2_sdk-{target_sdk}\g<2>",
        text,
        count=1,
    )
    if count != 1 or updated == text:
        return False
    pyproject_path.write_text(updated, encoding="utf-8")
    return True


def _sdk_lock_section(
    repo_root: Path, old_sdk: str, new_sdk: str, changed_files: Sequence[str]
) -> list[str]:
    """Body lines for a train PR that also moves the SDK lock of this repository.

    A reviewer reads the title and this section, not the diff: the SDK move can make
    the merge gate ask for a review and selects services the App pins do not name.
    ``build_plan`` skips every ``bootstrap/*`` service, so the service list leaves them
    out. The runner is rebuilt by Wave 0 of ``reconcile-iac-inputs.yml`` instead: its
    input hash reads the SDK requirement of ``uv.lock``, so that line has its own bullet.
    """
    selected = {
        svc: why
        for svc, why in explain_fanout(
            changed_files,
            manifest=load_dependency_manifest(Path(repo_root) / MANIFEST_PATH),
            repo_root=Path(repo_root),
        ).selected.items()
        if not svc.startswith("bootstrap/")
    }
    lock_files = ", ".join(
        f"`{name}`" for name in ("pyproject.toml", "uv.lock") if name in changed_files
    )
    lines = [
        f"### Also moves this repository's own SDK lock ({lock_files})",
        f"- `infra2-sdk`: `{old_sdk}` -> `{new_sdk}`",
    ]
    if "pyproject.toml" in changed_files:
        lines.append(
            "- Review: `pyproject.toml` is part of what decides merges. "
            "`tools.pr_merge_gate` answers `review_required` (exit 3) until an "
            "independent review of the head SHA is recorded on this pull request."
        )
    lines.append(
        "- Next train redeploys these services (`explain_fanout` of the files of this "
        "pull request, `bootstrap/*` left out):"
    )
    lines.extend(f"  - `{svc}`: {why}" for svc, why in sorted(selected.items()))
    if not selected:
        lines.append("  - none")
    if "uv.lock" in changed_files:
        lines.append(
            "- Wave 0 of the train also rebuilds `bootstrap/iac-runner` when its input "
            "hash differs from the live runner's. The `infra2-sdk` requirement of "
            "`uv.lock` is part of that hash. The Staging runner is rebuilt in the next "
            "Staging train, the production runner when the train runs with `promote_prod`."
        )
    return lines


def _keeps_remote_head(
    repo_root: Path,
    *,
    pr_branch: str,
    paths_to_add: Sequence[str],
    main_head: str,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bool:
    """True when ``origin/<pr_branch>`` already holds the files of this sync and a fresh base.

    The tree of the local commit is ``main`` plus the sync files, so it differs from the
    remote tree whenever ``main`` moved. What the pull request must carry is the sync files:
    when they are equal and the remote base is at most ``KEEP_HEAD_MAX_BASE_LAG_SECONDS``
    older than ``main_head``, the push would only reset the checks and the quiet period of
    the gate. An unreadable fact keeps the old behavior: push.
    """

    def _git(*args: str) -> subprocess.CompletedProcess:
        return runner(["git", *args], cwd=repo_root, capture_output=True, text=True)

    same = _git("diff", "--quiet", f"origin/{pr_branch}", "HEAD", "--", *paths_to_add)
    if getattr(same, "returncode", 1) != 0:
        return False
    base = _git("merge-base", f"origin/{pr_branch}", main_head)
    base_sha = (getattr(base, "stdout", "") or "").strip()
    if getattr(base, "returncode", 1) != 0 or not base_sha:
        return False
    try:
        stamps = [
            int((_git("show", "-s", "--format=%ct", sha).stdout or "").strip())
            for sha in (main_head, base_sha)
        ]
    except ValueError:
        return False
    return 0 <= stamps[0] - stamps[1] <= KEEP_HEAD_MAX_BASE_LAG_SECONDS


def _open_or_update_pr(
    repo_root: Path,
    *,
    pr_branch: str,
    commit_msg: str,
    pr_body: str,
    paths_to_add: Sequence[str],
    base_branch: str = "main",
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, object]:
    """Commit ``paths_to_add``, push ``pr_branch``, reset HEAD, and open or update PR (#1639)."""
    pr_created = False
    pr_updated = False
    pr_url = ""
    pr_number: int | None = None

    orig_head = runner(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    runner(
        ["git", "add", *paths_to_add],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    runner(
        [
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            commit_msg,
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    local_tree = (
        runner(
            ["git", "rev-parse", "HEAD^{tree}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        or ""
    ).strip()
    fetch_proc = runner(
        [
            "git",
            "fetch",
            "origin",
            f"refs/heads/{pr_branch}:refs/remotes/origin/{pr_branch}",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    remote_tree = ""
    if getattr(fetch_proc, "returncode", 1) == 0:
        tree_proc = runner(
            ["git", "rev-parse", f"origin/{pr_branch}^{{tree}}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if getattr(tree_proc, "returncode", 1) == 0:
            remote_tree = (tree_proc.stdout or "").strip()
    pushed = not (local_tree and remote_tree and local_tree == remote_tree)
    if (
        pushed
        and remote_tree
        and _keeps_remote_head(
            repo_root,
            pr_branch=pr_branch,
            paths_to_add=paths_to_add,
            main_head=orig_head,
            runner=runner,
        )
    ):
        pushed = False
    if pushed:
        runner(
            [
                "git",
                "push",
                "--force-with-lease",
                "origin",
                f"HEAD:refs/heads/{pr_branch}",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
    runner(
        ["git", "reset", "--hard", orig_head],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    listed_prs = runner(
        [
            "gh",
            "pr",
            "list",
            "--head",
            pr_branch,
            "--base",
            base_branch,
            "--state",
            "open",
            "--json",
            "number,url",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    existing_prs: list[dict[str, object]] = []
    if listed_prs.returncode == 0 and (listed_prs.stdout or "").strip():
        try:
            parsed = json.loads(listed_prs.stdout)
            if isinstance(parsed, list):
                existing_prs = [p for p in parsed if isinstance(p, dict)]
        except ValueError:
            existing_prs = []
    if existing_prs:
        raw_num = existing_prs[0].get("number")
        if isinstance(raw_num, int):
            pr_number = raw_num
        pr_url = str(existing_prs[0].get("url") or "")
        if pushed:
            try:
                runner(
                    [
                        "gh",
                        "pr",
                        "edit",
                        str(pr_number or pr_branch),
                        "--title",
                        commit_msg,
                        "--body",
                        pr_body,
                    ],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except subprocess.CalledProcessError as exc:
                sys.stderr.write(
                    f"gh pr command failed (exit {exc.returncode}): {(exc.stderr or exc.stdout or '').strip()}\n"
                )
                raise
            pr_updated = True
    else:
        try:
            created_pr = runner(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    base_branch,
                    "--head",
                    pr_branch,
                    "--title",
                    commit_msg,
                    "--body",
                    pr_body,
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            sys.stderr.write(
                f"gh pr command failed (exit {exc.returncode}): {(exc.stderr or exc.stdout or '').strip()}\n"
            )
            raise
        pr_url = (created_pr.stdout or "").strip()
        m_num = re.search(r"/pull/([0-9]+)$", pr_url)
        if m_num:
            pr_number = int(m_num.group(1))
        pr_created = True

    return {
        "pr_created": pr_created,
        "pr_updated": pr_updated,
        "pr_url": pr_url,
        "pr_number": pr_number,
    }


def check_canary_sdk_ci_verified(
    service: str,
    target_tag: str,
    target_sha: str,
    *,
    repo_slug: str = "wangzitian0/infra2-sdk",
    repo_root: Path = REPO_ROOT,
    verdicts: Mapping[str, tuple[bool, str]] | None = None,
    opener: Any = open_url,
    resolve_digest: Callable[[str, str], str | None] | None = None,
) -> tuple[bool, str]:
    """Verify passing CI check-runs and GHCR image digest for a Canary ``infra2-sdk`` release."""
    sha_label = target_sha[:12] if target_sha else "<unknown>"
    if verdicts is not None:
        entry = verdicts.get(target_sha) or verdicts.get(service)
        if entry is None:
            return (
                False,
                f"{service}={target_tag} ({sha_label}) has no Canary CI verdict; holding",
            )
        ok, reason = entry
        if not ok:
            return (
                False,
                f"{service}={target_tag} ({sha_label}) failed Canary CI check: {reason}",
            )
        return True, reason

    if not target_sha:
        return (
            False,
            f"{service}={target_tag} has no commit SHA for Canary CI verification; holding",
        )
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        return (
            False,
            f"{service}={target_tag} ({sha_label}) Canary CI is unreadable: "
            "GITHUB_TOKEN is not set; holding",
        )
    url = f"https://api.github.com/repos/{repo_slug}/commits/{target_sha}/check-runs"
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with opener(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - fail closed by holding on API error
        return (
            False,
            f"{service}={target_tag} ({sha_label}) Canary CI check-runs unreadable "
            f"({type(exc).__name__}: {exc}); holding",
        )
    runs = payload.get("check_runs") if isinstance(payload, Mapping) else None
    if not isinstance(runs, list) or not runs:
        return (
            False,
            f"{service}={target_tag} ({sha_label}) has 0 CI check-runs on {repo_slug}; holding",
        )
    bad = [
        f"{r.get('name') or 'check'}:{r.get('status')}/{r.get('conclusion')}"
        for r in runs
        if isinstance(r, Mapping)
        and (
            r.get("status") != "completed"
            or r.get("conclusion") not in ("success", "neutral", "skipped")
        )
    ]
    if bad:
        return (
            False,
            f"{service}={target_tag} ({sha_label}) has incomplete/failing CI check-runs: "
            + ", ".join(bad[:5]),
        )
    if not any(
        isinstance(r, Mapping) and r.get("conclusion") == "success" for r in runs
    ):
        return (
            False,
            f"{service}={target_tag} ({sha_label}) has no successful CI check-run; holding",
        )

    from common.deploy.preflight import resolve_image_component_digest

    image_repos: tuple[str, ...] = ("ghcr.io/wangzitian0/infra2-canary-todo",)
    try:
        from common.deploy.contract import service_spec

        spec_repos = tuple(
            getattr(service_spec(service), "image_repositories", ()) or ()
        )
        if spec_repos:
            image_repos = spec_repos
    except KeyError:
        pass
    digest_fn = resolve_digest or resolve_image_component_digest
    for image in image_repos:
        try:
            digest = digest_fn(image, target_tag)
        except Exception as exc:  # noqa: BLE001 - fail closed on registry check failure
            return (
                False,
                f"{service}={target_tag} GHCR digest check failed for {image}: {exc}; holding",
            )
        if not digest:
            return (
                False,
                f"{service}={target_tag} GHCR image {image}:{target_tag} has no digest; holding",
            )
    return True, f"Canary CI ({len(runs)} runs) + GHCR digest verified"


def check_app_preview_verified(
    service: str,
    target_tag: str,
    target_sha: str,
    *,
    repo_root: Path = REPO_ROOT,
    artifacts_cache: list[dict[str, Any]] | None = None,
    verdicts: Mapping[str, tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    """Check that ``target_sha`` passed ``preview.runtime`` by its own record (#2321, #2464)."""
    sha_label = target_sha[:12] if target_sha else "<unknown>"
    if verdicts is not None:
        entry = verdicts.get(target_sha) or verdicts.get(service)
        if entry is None:
            return (
                False,
                f"{service}={target_tag} ({sha_label}) has no preview.runtime verdict; holding",
            )
        ok, reason = entry
        if not ok:
            return (
                False,
                f"{service}={target_tag} ({sha_label}) failed preview.runtime check: {reason}",
            )
        return True, reason

    apps_yaml = Path(repo_root) / "harness" / "apps.yaml"
    app_map = (
        preview_apps(apps_yaml)
        if apps_yaml.is_file()
        else {k: v for k, v in APP_SOURCES.items() if k == "truealpha/app"}
    )
    app_repo = app_map.get(service)
    if app_repo is None:
        return True, f"{service} has no preview.runtime stage"
    if not target_sha:
        return (
            False,
            f"{service}={target_tag} has no commit SHA for preview.runtime verification; holding",
        )
    repo = default_github_repository()
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if not token:
        return (
            False,
            f"{service}={target_tag} ({sha_label}) preview.runtime record is unreadable: "
            "GITHUB_TOKEN is not set; holding",
        )
    try:
        reading = read_preview_ancestor_record(
            repo,
            app_repo,
            target_sha,
            token,
            env=PREVIEW_STAGE_ENV,
            phase="post",
            event="workflow_dispatch",
            on_main=True,
            artifacts_cache=artifacts_cache,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed by holding on unreadable record
        return (
            False,
            f"{service}={target_tag} ({sha_label}) preview.runtime record unreadable "
            f"({type(exc).__name__}: {exc}); holding",
        )
    if not reading.ok:
        return (
            False,
            f"{service}={target_tag} ({sha_label}) preview.runtime check failed: "
            f"{reading.detail}; holding",
        )
    return True, reading.detail


def _schema_check_hold(
    service: str,
    target_tag: str,
    target_sha: str,
    problem_for: Callable[[str, str], str],
) -> str:
    """Why the sync holds ``target_tag`` for its ``schema_check`` file, or ``""``.

    The file is a fact of the release: a pin that the schema gate of ``staging.operation``
    would refuse is not opened as a pull request. An unreadable file holds the pin too, and the
    next run reads it again."""
    try:
        problem = problem_for(service, target_sha)
    except Exception as exc:  # noqa: BLE001 - fail closed by holding on an unread file
        return (
            f"{service}={target_tag} ({target_sha[:12]}) runtime-hooks.manifest.json is "
            f"unreadable ({type(exc).__name__}: {exc}); holding"
        )
    if problem:
        return f"{service}={target_tag} ({target_sha[:12]}) cannot pass the schema gate: {problem}; holding"
    return ""


def _graduate_lines_of(
    repo_root: Path, app_sdks: Mapping[str, str]
) -> dict[str, tuple[list[str], list[str]]]:
    """Graduate the Staging-only Canary line of each moved business App (``canary_graduation``).

    ``app_sdks`` maps each moved business App to the SDK version its new tag locks, whose
    Canary proof ``assert_app_sdk_version_verified`` has just read. Returns
    ``{canary service: ([locking Apps], [changed paths])}``. A line with no flag is left alone.
    """
    moved = {app: sdk for app, sdk in sorted(app_sdks.items()) if sdk}
    if not moved:
        return {}
    lines = canary_lines(repo_root)
    found: dict[str, list[str]] = {}
    for app, sdk in moved.items():
        governing = canary_line_for_version(sdk, lines)
        if governing is not None and is_staging_only(
            governing.service, repo_root=repo_root
        ):
            found.setdefault(governing.service, []).append(app)
    graduated: dict[str, tuple[list[str], list[str]]] = {}
    for service, apps in found.items():
        try:
            graduated[service] = (
                apps,
                graduate_canary_line(service, repo_root=repo_root),
            )
        except ValueError as exc:
            # The promotion guard still refuses these Apps: a file of the line in an
            # unexpected shape must not stop the sync of every other App.
            sys.stderr.write(
                f"::warning::{service} is not graduated, edit it by hand "
                f"(`python -m common.deploy.canary_graduation {service}`): {exc}\n"
            )
    return graduated


def _graduation_section(
    canary: str, apps: Sequence[str], paths: Sequence[str]
) -> list[str]:
    """Body lines of a train PR that also graduates a Canary line (``canary_graduation``)."""
    return [
        "",
        f"### Graduates Canary `{canary}` to production with the next release",
        f"- `{', '.join(apps)}` lock the SDK line of `{canary}`, which is Staging only. "
        "The promotion guard refuses such an App until the flag is gone at the promoted "
        "ref, so this pull request carries the edits "
        "(`common/deploy/canary_graduation.py`): "
        + ", ".join(f"`{path}`" for path in paths),
        "- Production change before the promotion, with the owner present: "
        f"`DEPLOY_ENV=production invoke vault.setup-approle "
        f"--project={canary.partition('/')[0]} --service=app`. Without it the production "
        "operation stops at `app_provisioned`.",
    ]


def sync_app_releases(
    repo_root: Path = REPO_ROOT,
    *,
    services: Sequence[str] = (),
    apply_repos_yaml: bool = False,
    create_pr: bool = False,
    pr_branch: str = "chore/sync-app-releases",
    dry_run: bool = False,
    domain: str = "zitian.party",
    manifest_fetcher: Callable[[str], bytes] | None = None,
    sdk_verdicts_override: Mapping[str, tuple[bool, str]] | None = None,
    preview_verdicts_override: Mapping[str, tuple[bool, str]] | None = None,
    canary_ci_verdicts_override: Mapping[str, tuple[bool, str]] | None = None,
    schema_problem: Callable[[str, str], str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, object]:
    """Pull-based App version sync against remote App repositories (#1416, #1554).

    ``schema_problem(service, source_sha)`` returns why the schema gate cannot run for the
    manifest of the release commit, or ``""``; the default reads the file (#2519)."""
    del domain
    pinned_tags = load_app_release_tags(repo_root, runner=runner)
    reverted_tags = _reverted_app_tags(repo_root, pinned_tags, runner=runner)
    if services:
        target_services = [str(s) for s in services if str(s)]
    else:
        known = sorted(APP_SOURCES.keys())
        target_services = (
            [s for s in known if s in pinned_tags] if pinned_tags else known
        )
    entries: dict[str, dict[str, object]] = {}
    updates: dict[str, str] = {}
    target_shas: dict[str, str] = {}
    sdk_lock_paths: list[str] = []
    sdk_lock_move: dict[str, str] = {}
    app_sdks: dict[str, str] = {}
    preview_artifacts_cache: list[dict[str, Any]] = []

    for service in target_services:
        repo_slug = APP_SOURCES.get(service)
        if not repo_slug:
            raise ValueError(f"unknown app service {service!r}")
        release_line = ""
        try:
            from common.deploy.instance_names import app_row

            release_line = (
                app_row(service, repo_root / "harness" / "apps.yaml").release_line or ""
            )
        except (FileNotFoundError, KeyError, ValueError):
            release_line = ""
        repo_url = git_url(repo_slug)
        main_sha, tag_shas = _query_remote_app_refs(repo_url, runner=runner)
        if release_line:
            expected_line = release_line.removeprefix("v")
            tag_shas = {
                t: sha
                for t, sha in tag_shas.items()
                if _line_matches(t.removeprefix("v"), expected_line)
            }
        sorted_tags = sorted(tag_shas, key=version_key)
        latest_tag = sorted_tags[-1] if sorted_tags else ""
        latest_tag_sha = tag_shas.get(latest_tag, "") if latest_tag else ""
        pinned_tag = pinned_tags.get(service, "")

        main_ahead = bool(
            main_sha and (not latest_tag_sha or main_sha != latest_tag_sha)
        )
        computed_next_tag = (
            next_app_release_tag(sorted_tags) if main_ahead else latest_tag
        )
        target_tag = latest_tag
        target_sha = latest_tag_sha

        drifted = bool(target_tag and target_tag != pinned_tag)
        reverted_held_reason = ""
        sdk_held_reason = ""
        preview_held_reason = ""
        schema_held_reason = ""
        needs_sdk_lock_bump = False
        locked_sdk = ""
        if drifted and target_tag in reverted_tags.get(service, set()):
            reverted_held_reason = (
                f"{service}={target_tag} was previously pinned and reverted to "
                f"{pinned_tag}; holding until a newer tag is released"
            )
            sys.stderr.write(f"::warning::{reverted_held_reason}\n")
            drifted = False
        if drifted:
            if release_line:
                lock_path = Path(repo_root) / "uv.lock"
                locked_sdk = (
                    read_locked_sdk_version(lock_path) if lock_path.is_file() else ""
                )
                # infra2's own pin follows a Canary inside its minor line only. A new
                # line removes names that infra2 imports (#2761), so that move is a
                # reviewed pull request of its own and does not hold the Canary.
                needs_sdk_lock_bump = bool(
                    locked_sdk
                    and version_key(target_tag) > version_key(f"v{locked_sdk}")
                    and _line_matches(target_tag.removeprefix("v"), line_of(locked_sdk))
                )
            if (apply_repos_yaml or create_pr) and not dry_run:
                assert_app_version_ref_on_main(
                    target_tag,
                    "staging",
                    service=service,
                    repo=repo_url,
                )
            # An off-main tag raised above; a tag on main is held here for a manifest that
            # the schema gate of ``staging.operation`` cannot run (#2519).
            if drifted and not dry_run and target_sha:
                schema_held_reason = _schema_check_hold(
                    service,
                    target_tag,
                    target_sha,
                    schema_problem
                    or (
                        lambda svc, sha: declared_schema_check_problem(
                            svc, sha, manifest_fetcher=manifest_fetcher
                        )
                    ),
                )
                if schema_held_reason:
                    sys.stderr.write(f"::warning::{schema_held_reason}\n")
                    drifted = False
            if drifted and not dry_run and release_line:
                canary_ok, canary_reason = check_canary_sdk_ci_verified(
                    service,
                    target_tag,
                    target_sha,
                    repo_slug=repo_slug,
                    repo_root=repo_root,
                    verdicts=canary_ci_verdicts_override,
                )
                if not canary_ok:
                    preview_held_reason = canary_reason
                    sys.stderr.write(f"::warning::{preview_held_reason}\n")
                    drifted = False
            if (
                drifted
                and release_line
                and needs_sdk_lock_bump
                and apply_repos_yaml
                and not dry_run
            ):
                target_sdk = target_tag.removeprefix("v")
                pyproject_path = Path(repo_root) / "pyproject.toml"
                orig_pyproject = (
                    pyproject_path.read_text(encoding="utf-8")
                    if pyproject_path.is_file()
                    else None
                )
                pyproject_changed = _update_pyproject_sdk_pin(repo_root, target_sdk)
                try:
                    runner(
                        [
                            "uv",
                            "lock",
                            "--upgrade-package",
                            f"infra2-sdk=={target_sdk}",
                        ],
                        cwd=repo_root,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                except subprocess.CalledProcessError as exc:
                    if pyproject_changed and orig_pyproject is not None:
                        pyproject_path.write_text(orig_pyproject, encoding="utf-8")
                    sdk_held_reason = (
                        f"{service}={target_tag} uv lock failed for "
                        f"infra2-sdk=={target_sdk} (exit {exc.returncode}); "
                        "holding until wheel resolves"
                    )
                    sys.stderr.write(f"::warning::{sdk_held_reason}\n")
                    drifted = False
                else:
                    if pyproject_changed and "pyproject.toml" not in sdk_lock_paths:
                        sdk_lock_paths.append("pyproject.toml")
                    if (
                        Path(repo_root) / "uv.lock"
                    ).is_file() and "uv.lock" not in sdk_lock_paths:
                        sdk_lock_paths.append("uv.lock")
                    # The first move starts at the lock of this run's base; a later
                    # Canary row only raises the end (it needs a newer tag to bump).
                    sdk_lock_move.setdefault("from", locked_sdk)
                    sdk_lock_move["to"] = target_sdk
            if drifted and not dry_run and not release_line:
                try:
                    app_sdks[service] = assert_app_sdk_version_verified(
                        service,
                        target_tag,
                        repo_root=repo_root,
                        verdicts=sdk_verdicts_override,
                        runner=runner,
                    )
                except UnverifiedSdkError as exc:
                    sdk_held_reason = str(exc)
                    sys.stderr.write(f"::warning::{sdk_held_reason}\n")
                    drifted = False
            if drifted and not dry_run and not release_line:
                preview_ok, preview_reason = check_app_preview_verified(
                    service,
                    target_tag,
                    target_sha,
                    repo_root=repo_root,
                    artifacts_cache=preview_artifacts_cache,
                    verdicts=preview_verdicts_override,
                )
                if not preview_ok:
                    preview_held_reason = preview_reason
                    sys.stderr.write(f"::warning::{preview_held_reason}\n")
                    drifted = False
        if drifted:
            updates[service] = target_tag
            if target_sha:
                target_shas[service] = target_sha

        entries[service] = {
            "service": service,
            "repository": repo_slug,
            "pinned_tag": pinned_tag,
            "latest_remote_tag": latest_tag,
            "latest_remote_tag_sha": latest_tag_sha,
            "main_sha": main_sha,
            "main_ahead_of_latest_tag": main_ahead,
            "next_app_tag": computed_next_tag,
            "target_tag": target_tag,
            "target_sha": target_sha,
            "reverted_held_reason": reverted_held_reason,
            "sdk_held_reason": sdk_held_reason,
            "needs_sdk_lock_bump": needs_sdk_lock_bump,
            "preview_held_reason": preview_held_reason,
            "schema_held_reason": schema_held_reason,
            "needs_update": drifted,
        }

    repos_yaml_updated = False
    manifests_updated: list[str] = []
    graduated: dict[str, tuple[list[str], list[str]]] = {}
    next_infra_tag = ""
    pr_created = False
    pr_updated = False
    pr_url = ""
    pr_number: int | None = None

    if updates and apply_repos_yaml and not dry_run:
        repos_yaml_updated = update_repos_yaml_release_tags(repo_root, updates)
        if repos_yaml_updated:
            # The App manifest copies are projections of the advanced release (#1822):
            # the train PR carries each regenerated copy and its derived Vault files.
            manifests_updated = write_app_manifest_copies(
                {svc: target_shas.get(svc) or tag for svc, tag in updates.items()},
                root=repo_root,
                fetcher=manifest_fetcher,
            )
            # The release that first carries an App on a Staging-only Canary line carries that
            # line to production too: the promotion guard reads the flag at the promoted ref.
            graduated = _graduate_lines_of(
                repo_root,
                {svc: sdk for svc, sdk in app_sdks.items() if svc in updates},
            )

    if updates:
        try:
            current_infra = newest_release_tag(repo_root=repo_root, runner=runner)
            next_infra_tag = next_patch_tag([current_infra])
        except ValueError:
            next_infra_tag = "v0.1.0"
        title_parts = [f"{svc}={tag}" for svc, tag in sorted(updates.items())]
        if sdk_lock_paths:
            title_parts.append(f"infra2-sdk lock=v{sdk_lock_move['to']}")
        commit_msg = (
            "chore(train): advance app release tags (" + ", ".join(title_parts) + ")"
        )
        paths_to_add = list(
            dict.fromkeys(
                [
                    *sdk_lock_paths,
                    HARNESS_REPOS_PATH,
                    *manifests_updated,
                    *(path for _, paths in graduated.values() for path in paths),
                ]
            )
        )
        if create_pr and repos_yaml_updated and not dry_run:
            body_lines = [
                "Automated pull-based App release train sync (#1416).",
                "",
                "### Updated App Release Pins (`harness/repos.yaml`)",
            ]
            for svc, new_tag in sorted(updates.items()):
                old_tag = pinned_tags.get(svc, "<none>")
                sha = target_shas.get(svc, "")
                body_lines.append(
                    f"- `{svc}`: `{old_tag}` -> `{new_tag}` (`{sha[:12]}`)"
                )
            if sdk_lock_paths:
                body_lines.append("")
                body_lines.extend(
                    _sdk_lock_section(
                        repo_root,
                        sdk_lock_move["from"],
                        sdk_lock_move["to"],
                        paths_to_add,
                    )
                )
            for canary, (apps, paths) in sorted(graduated.items()):
                body_lines.extend(_graduation_section(canary, apps, paths))
            body_lines.append("")
            body_lines.append(
                f"Next `infra2` release tag candidate: `{next_infra_tag}`"
            )
            pr_body = "\n".join(body_lines)
            pr_result = _open_or_update_pr(
                repo_root,
                pr_branch=pr_branch,
                commit_msg=commit_msg,
                pr_body=pr_body,
                paths_to_add=paths_to_add,
                runner=runner,
            )
            pr_created = bool(pr_result["pr_created"])
            pr_updated = bool(pr_result["pr_updated"])
            pr_url = str(pr_result["pr_url"])
            raw_num = pr_result["pr_number"]
            pr_number = raw_num if isinstance(raw_num, int) else None

    return {
        "apps": entries,
        "updates": updates,
        "needs_update": bool(updates),
        "repos_yaml_updated": repos_yaml_updated,
        "manifests_updated": manifests_updated,
        "graduated_canaries": {svc: paths for svc, (_, paths) in graduated.items()},
        "next_infra_tag": next_infra_tag,
        "pr_branch": pr_branch if create_pr else "",
        "pr_created": pr_created,
        "pr_updated": pr_updated,
        "pr_url": pr_url,
        "pr_number": pr_number,
        "dry_run": dry_run,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="sync App release pins in harness/repos.yaml via PR"
    )
    parser.add_argument("--repo-root", default=".", help="git repository root")
    parser.add_argument("--domain", default=infra_domain())
    parser.add_argument(
        "--sync-app-releases",
        action="store_true",
        help="query upstream App repositories and sync harness/repos.yaml release_tag pins (#1416)",
    )
    parser.add_argument(
        "--sync-service",
        action="append",
        default=[],
        help="limit --sync-app-releases to specific App service(s) (repeatable)",
    )
    parser.add_argument(
        "--apply-repos-yaml",
        action="store_true",
        help="write updated release_tag values to harness/repos.yaml during --sync-app-releases",
    )
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help="push updated pin files to a branch and open/update a PR",
    )
    parser.add_argument(
        "--pr-branch",
        default="chore/sync-app-releases",
        help="head branch name when --create-pr is enabled",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="plan only; do not write or open PRs"
    )
    parser.add_argument("--output-json", default="", help="optional output JSON path")
    args = parser.parse_args(argv)
    if not args.sync_app_releases:
        parser.error("--sync-app-releases is required")

    repo_root = Path(args.repo_root).resolve()
    sync_res = sync_app_releases(
        repo_root,
        services=args.sync_service,
        apply_repos_yaml=args.apply_repos_yaml,
        create_pr=args.create_pr,
        pr_branch=args.pr_branch,
        dry_run=args.dry_run,
        domain=args.domain,
    )
    print(json.dumps(sync_res, sort_keys=True))
    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(sync_res, indent=2), encoding="utf-8"
        )
    return 0


__all__ = [
    "_open_or_update_pr",
    "_query_remote_app_refs",
    "main",
    "sync_app_releases",
    "update_repos_yaml_release_tags",
]


if __name__ == "__main__":
    raise SystemExit(main())
