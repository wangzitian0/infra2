"""Check each App pin that a pull request moves, with the checks of the train ``pre`` phase (#1644 Q2).

The ``pre`` phase of a Staging train refuses a release tag in two cases: an App release tag is
not on the ``main`` of its App, or it locks an infra2-sdk version that the Canary did not pass
in Staging. Both facts exist when a pull request moves the pin in ``harness/repos.yaml``. This
check calls the same two functions at that time, so the refusal comes before the merge. It also
calls the Preview record check of the train, and it reads the ``runtime-hooks.manifest.json``
of the release commit, which ``staging.operation`` reads first: the ``schema_check`` block,
and the parse, the slot cells and the ``required_env`` names that ``audit_app_hooks`` checks.
These are file facts, found here by file alone and not on the first deploy of the release.

Exit code 1: a check refuses a pin, ``harness/repos.yaml`` is not readable, a moved pin
needs the proof scan and the checkout holds no release tag (#2276), or a remote source
remains unreadable after bounded retries. Exit code 0 with ``ok``: each moved pin passes,
or the pull request moves no pin.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from common.core.constants import REPO_ROOT

MAX_READ_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0

#: What to do about a pin that locks an infra2-sdk version without a Canary pass.
CANARY_FIRST = (
    "Advance the Canary App pin in harness/repos.yaml to that infra2-sdk version, "
    "pass one Staging train, then move the App pin."
)
#: The start of a line for a pin that the ``pre`` phase of a Staging train refuses.
TRAIN_REFUSES = "the Staging train refuses this pin"


def moved_pins(root: Path, base: str) -> dict[str, str]:
    """``{App service: release tag}`` of each pin that differs from the commit ``base``.

    Raises ``ValueError`` when one side holds no pin: an unreadable side is not "no pin moved".
    """
    from common.deploy.reconcile_iac_inputs import load_app_release_tags

    head = load_app_release_tags(root)
    if not head:
        raise ValueError("harness/repos.yaml pins no App release tag on this checkout")
    old = load_app_release_tags(root, rev=base) if base else {}
    if not old:
        raise ValueError(f"harness/repos.yaml is not readable at {base!r}")
    return {svc: tag for svc, tag in sorted(head.items()) if old.get(svc) != tag}


def schema_check_problem(service: str, tag: str) -> str:
    """Why the schema gate cannot run for ``service`` at the commit of ``tag``, or ``""``.

    Raises ``SchemaManifestUnreadable`` (or the error of the tag lookup) when the file is not
    readable: that is no verdict on the release."""
    from common.core.constants import APP_SOURCES
    from common.deploy.app_contract import git_url
    from common.deploy.git_refs import resolve_to_sha
    from common.deploy.schema_gate import declared_schema_check_problem

    repository = APP_SOURCES.get(service)
    if not repository:
        raise ValueError(f"no source repository is registered for {service!r}")
    sha = resolve_to_sha(tag, repo=git_url(repository))
    return declared_schema_check_problem(service, sha)


def hooks_manifest_problem(service: str, tag: str) -> str:
    """Why ``audit_app_hooks`` (names mode, the check of ``staging.operation``) refuses the hooks
    manifest of ``service`` at ``tag``, or ``""``.

    Raises ``RuntimeError`` when the manifest or the tag is not readable: that is no verdict on
    the release."""
    from common.deploy.reconcile_iac_inputs import audit_app_hooks

    audit = audit_app_hooks(services=[service], pinned_tags={service: tag})
    services = audit.get("services") or {}
    info = services.get(service) or {}
    if info.get("ok") is True:
        return ""
    errors = [str(e) for e in audit.get("errors") or ()]
    if not errors:
        raise RuntimeError(f"the hooks audit of {service}@{tag} gave no verdict")
    # A fetch that failed, a ref that the remote did not answer for ("not found in") or a
    # failed ``git ls-remote`` is not a verdict on the release.
    if any(
        m in e
        for e in errors
        for m in ("failed to fetch", "not found in", "ls-remote failed")
    ):
        raise RuntimeError("; ".join(errors))
    return "; ".join(errors)


def check_pins(
    pins: Mapping[str, str],
    *,
    root: Path = REPO_ROOT,
    base: str = "",
    on_main: Callable[..., None] | None = None,
    sdk_verified: Callable[..., object] | None = None,
    preview_verified: Callable[..., object] | None = None,
    schema_problem: Callable[[str, str], str] | None = None,
    hooks_problem: Callable[[str, str], str] | None = None,
) -> tuple[list[str], list[str]]:
    """``(refusals, unread)``: one line for each cause of exit code 1 and for each unreadable source."""
    from common.deploy.canary_lines import NoReleaseTagError
    from common.deploy.preflight import assert_app_version_ref_on_main
    from common.deploy.reconcile_iac_inputs import (
        UnverifiedPreviewError,
        UnverifiedSdkError,
        assert_app_preview_verified,
        assert_app_sdk_versions_verified,
    )

    on_main = on_main or assert_app_version_ref_on_main
    sdk_verified = sdk_verified or assert_app_sdk_versions_verified
    preview_verified = preview_verified or assert_app_preview_verified
    schema_problem = schema_problem or schema_check_problem
    hooks_problem = hooks_problem or hooks_manifest_problem
    refusals: list[str] = []
    unread: list[str] = []
    for svc, tag in pins.items():
        try:
            on_main(tag, "staging", service=svc)
        except ValueError as exc:
            refusals.append(f"{TRAIN_REFUSES}: {svc}@{tag}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - the compare API did not answer
            unread.append(f"{svc}@{tag}: {type(exc).__name__}: {exc}")
            continue
        try:
            problem = schema_problem(svc, tag)
        except Exception as exc:  # noqa: BLE001 - the manifest or the tag is unread
            unread.append(f"{svc}@{tag} manifest: {type(exc).__name__}: {exc}")
        else:
            if problem:
                refusals.append(f"{TRAIN_REFUSES}: {svc}@{tag}: {problem}")
        try:
            hooks = hooks_problem(svc, tag)
        except Exception as exc:  # noqa: BLE001 - the manifest or the tag is unread
            unread.append(f"{svc}@{tag} hooks manifest: {type(exc).__name__}: {exc}")
        else:
            if hooks:
                refusals.append(f"{TRAIN_REFUSES}: {svc}@{tag}: {hooks}")
    try:
        sdk_verified(list(pins.items()), repo_root=root)
    except UnverifiedSdkError as exc:
        refusals.append(f"{TRAIN_REFUSES}: {exc}. {CANARY_FIRST}")
    except NoReleaseTagError as exc:
        # The cause is the checkout of this step, not a pin or a remote source: fail, do not
        # skip, and do not say that the train refuses the pin.
        refusals.append(f"this step cannot check the infra2-sdk versions: {exc}")
    except Exception as exc:  # noqa: BLE001 - a lock or the stage records are unread
        unread.append(f"infra2-sdk versions: {type(exc).__name__}: {exc}")
    try:
        preview_kwargs: dict[str, object] = {"repo_root": root}
        if base:
            preview_kwargs["base"] = base
        preview_verified(list(pins.items()), **preview_kwargs)
    except UnverifiedPreviewError as exc:
        refusals.append(f"{TRAIN_REFUSES}: {exc}")
    except Exception as exc:  # noqa: BLE001 - preview compare/artifacts are unread
        unread.append(f"preview.runtime records: {type(exc).__name__}: {exc}")
    return refusals, unread


def main(
    argv: list[str] | None = None,
    *,
    root: Path = REPO_ROOT,
    max_attempts: int = MAX_READ_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the commit before the change")
    args = parser.parse_args(argv)
    try:
        pins = moved_pins(root, args.base)
    except ValueError as exc:
        print(f"::error::app pin check: {exc}")
        return 1
    if not pins:
        print("app pin check: ok, no App pin moves")
        return 0
    attempts = max(max_attempts, 1)
    refusals: list[str] = []
    unread: list[str] = []
    for attempt in range(1, attempts + 1):
        refusals, unread = check_pins(pins, root=root, base=args.base)
        if refusals or not unread:
            break
        if attempt < attempts:
            sleep(RETRY_BACKOFF_SECONDS * attempt)
    for line in refusals:
        print(f"::error::app pin check: {line}")
    for line in unread:
        print(f"::error::app pin check: failed, a source is not readable: {line}")
    if refusals or unread:
        return 1
    moved = ", ".join(f"{svc}@{tag}" for svc, tag in pins.items())
    print(f"app pin check: ok ({moved})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
