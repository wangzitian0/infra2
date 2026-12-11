"""Pull-based App release pin and Canary SDK pin PR sync bot (#1416, #1639, #2193).

Invoked by the ``sync-inputs`` job of ``.github/workflows/reconcile-iac-inputs.yml`` via
``python -m common.deploy.pin_sync_bot``. Kept separate from ``reconcile_iac_inputs`` so
PR-bot pin management and release-train execution stay decoupled.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from common.core._sdk_wire import read_locked_sdk_version
from common.core.constants import APP_SOURCES, REPO_ROOT
from common.core.environ import infra_domain
from common.deploy.app_contract import git_url, next_app_release_tag
from common.deploy.app_manifest_sync import write_copies as write_app_manifest_copies
from common.deploy.canary_lines import canary_lines, read_sdk_pin_verdicts
from common.deploy.canary_pin import (
    CanaryImageMissing,
    resolve_canary_digest,
    sync_canary_pin_files,
)
from common.deploy.git_refs import next_patch_tag
from common.deploy.preflight import assert_app_version_ref_on_main
from common.deploy.reconcile_iac_inputs import (
    HARNESS_REPOS_PATH,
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
    """Return remote App tags that were already pinned and reverted in ``harness/repos.yaml``."""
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
        for service, hist_tag in hist_tags.items():
            pinned = pinned_tags.get(service, "")
            if (
                pinned
                and RELEASE_TAG_RE.fullmatch(pinned)
                and RELEASE_TAG_RE.fullmatch(hist_tag)
                and version_key(hist_tag) > version_key(pinned)
            ):
                reverted.setdefault(service, set()).add(hist_tag)
    return reverted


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
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, object]:
    """Pull-based App version sync against remote App repositories (#1416, #1554)."""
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
            line_prefix = f"{release_line}."
            tag_shas = {
                t: sha for t, sha in tag_shas.items() if t.startswith(line_prefix)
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
        if drifted and target_tag in reverted_tags.get(service, set()):
            reverted_held_reason = (
                f"{service}={target_tag} was previously pinned and reverted to "
                f"{pinned_tag}; holding until a newer tag is released"
            )
            sys.stderr.write(f"::warning::{reverted_held_reason}\n")
            drifted = False
        if drifted:
            if not dry_run and release_line:
                lock_path = Path(repo_root) / "uv.lock"
                if lock_path.is_file():
                    locked_sdk = read_locked_sdk_version(lock_path)
                    if version_key(target_tag) > version_key(f"v{locked_sdk}"):
                        sdk_held_reason = (
                            f"{service}={target_tag} is newer than uv.lock "
                            f"infra2-sdk {locked_sdk}; holding until uv.lock advances"
                        )
                        sys.stderr.write(f"::warning::{sdk_held_reason}\n")
                        drifted = False
            if drifted and (apply_repos_yaml or create_pr) and not dry_run:
                assert_app_version_ref_on_main(
                    target_tag,
                    "staging",
                    service=service,
                    repo=repo_url,
                )
            if drifted and not dry_run and not release_line:
                try:
                    assert_app_sdk_version_verified(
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
            "needs_update": drifted,
        }

    repos_yaml_updated = False
    manifests_updated: list[str] = []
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

    if updates:
        try:
            current_infra = newest_release_tag(repo_root=repo_root, runner=runner)
            next_infra_tag = next_patch_tag([current_infra])
        except ValueError:
            next_infra_tag = "v0.1.0"
        commit_msg = (
            "chore(train): advance app release tags ("
            + ", ".join(f"{svc}={tag}" for svc, tag in sorted(updates.items()))
            + ")"
        )
        paths_to_add = [HARNESS_REPOS_PATH, *manifests_updated]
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
        "next_infra_tag": next_infra_tag,
        "pr_branch": pr_branch if create_pr else "",
        "pr_created": pr_created,
        "pr_updated": pr_updated,
        "pr_url": pr_url,
        "pr_number": pr_number,
        "dry_run": dry_run,
    }


def sync_sdk_pins(
    repo_root: Path = REPO_ROOT,
    *,
    create_pr: bool = False,
    pr_branch: str = "chore/canary-sdk-pin",
    latest_sdk: str | None = None,
    verified_versions: set[str] | None = None,
    digest_resolver: Callable[[str], str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, object]:
    """Move the Canary image pin to the newest infra2-sdk release; hold App bumps until verified."""
    if latest_sdk is not None:
        target_sdk = latest_sdk.strip().removeprefix("v")
    else:
        rel_proc = runner(
            [
                "gh",
                "release",
                "view",
                "--repo",
                "wangzitian0/infra2-sdk",
                "--json",
                "tagName",
                "--jq",
                ".tagName",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        target_sdk = (rel_proc.stdout or "").strip().removeprefix("v")

    # The bot moves the newest Canary line; App-path Canary lines advance via sync_app_releases (#2239).
    lines = canary_lines(repo_root)
    newest_line = lines[0]
    current_sdk = newest_line.version
    needs_canary_bump = bool(
        not newest_line.is_app_path
        and target_sdk
        and version_key(f"v{target_sdk}") > version_key(f"v{current_sdk}")
    )
    if verified_versions is not None:
        verified = set(verified_versions)
    elif needs_canary_bump or not target_sdk:
        verified = set()
    else:
        verified = {
            version
            for version, (ok, _) in read_sdk_pin_verdicts(
                [target_sdk], repo=default_github_repository(), repo_root=repo_root
            ).items()
            if ok
        }
    canary_verified = bool(target_sdk and target_sdk in verified)
    held_apps = [] if canary_verified else sorted(APP_SOURCES.keys())
    eligible_apps = sorted(APP_SOURCES.keys()) if canary_verified else []

    digest = ""
    pr_created = False
    pr_updated = False
    pr_url = ""
    pr_number: int | None = None
    image_published = True
    if needs_canary_bump and create_pr:
        try:
            digest = (digest_resolver or resolve_canary_digest)(target_sdk)
        except CanaryImageMissing:
            image_published = False
            print(
                f"::notice::infra2-canary-todo:v{target_sdk} is not on ghcr.io yet; no pin PR"
            )
    if needs_canary_bump and create_pr and image_published:
        updated_paths = sync_canary_pin_files(repo_root, target_sdk, digest)
        commit_msg = f"chore(todo): pin the Canary image to infra2-sdk v{target_sdk}"
        pr_body = (
            f"Move the Canary image pin from `v{current_sdk}` to `v{target_sdk}@{digest}` "
            "(infra2-sdk#247, #1823 Step 0).\n\n"
            "The next release tag deploys it to staging. Its staging gate requires the "
            f"running Canary to report `sdk_version == {target_sdk}`, and its record holds "
            f"the green check `platform/todo:staging_gate#{target_sdk}`. App SDK bumps wait "
            "for that check (#2239)."
        )
        pr_result = _open_or_update_pr(
            repo_root,
            pr_branch=pr_branch,
            commit_msg=commit_msg,
            pr_body=pr_body,
            paths_to_add=updated_paths,
            runner=runner,
        )
        pr_created = bool(pr_result["pr_created"])
        pr_updated = bool(pr_result["pr_updated"])
        pr_url = str(pr_result["pr_url"])
        raw_num = pr_result["pr_number"]
        pr_number = raw_num if isinstance(raw_num, int) else None

    return {
        "latest_sdk": target_sdk,
        "current_canary_sdk": current_sdk,
        "needs_canary_bump": needs_canary_bump,
        "canary_digest": digest,
        "canary_image_published": image_published,
        "canary_verified": canary_verified,
        "held_apps": held_apps,
        "eligible_apps": eligible_apps,
        "pr_branch": pr_branch if create_pr and needs_canary_bump else "",
        "pr_created": pr_created,
        "pr_updated": pr_updated,
        "pr_url": pr_url,
        "pr_number": pr_number,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="sync App release pins and Canary infra2-sdk pins via PR"
    )
    parser.add_argument("--repo-root", default=".", help="git repository root")
    parser.add_argument("--domain", default=infra_domain())
    parser.add_argument(
        "--sync-app-releases",
        action="store_true",
        help="query upstream App repositories and sync harness/repos.yaml release_tag pins (#1416)",
    )
    parser.add_argument(
        "--sync-sdk-pins",
        action="store_true",
        help="bump Canary infra2-sdk pin first and hold downstream App bumps until verified (#1639)",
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
    if not (args.sync_app_releases or args.sync_sdk_pins):
        parser.error("one of --sync-app-releases or --sync-sdk-pins is required")

    repo_root = Path(args.repo_root).resolve()
    if args.sync_sdk_pins:
        sdk_res = sync_sdk_pins(
            repo_root,
            create_pr=args.create_pr and not args.dry_run,
            pr_branch=(
                "chore/canary-sdk-pin"
                if args.pr_branch == "chore/sync-app-releases"
                else args.pr_branch
            ),
        )
        print(json.dumps(sdk_res, sort_keys=True))
        if args.output_json:
            Path(args.output_json).write_text(
                json.dumps(sdk_res, indent=2), encoding="utf-8"
            )
    if args.sync_app_releases:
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
    "sync_sdk_pins",
    "update_repos_yaml_release_tags",
]


if __name__ == "__main__":
    raise SystemExit(main())
