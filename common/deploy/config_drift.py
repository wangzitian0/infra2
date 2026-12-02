#!/usr/bin/env python3
"""Dokploy config-drift detector — is prod running the exact release identity?

The runtime ``CONFIGURATION_SHA256`` remains the deploy idempotence signal and may include secrets.
Drift uses the separately persisted, versioned ``IAC_SOURCE_CONFIG_HASH`` plus
``IAC_DEPLOY_REF``. Both are reconstructible from an immutable release without granting CI
access to runtime secrets.

How the expected hash is computed: by the release's OWN code (#1071). ``scan`` runs this
module of each compared commit (the production marker and every deployed ref) in a
temporary detached worktree of that commit, without credentials, and removes it after.
Only a commit on main runs. Inside that run:
  1. Enumerate WHICH files feed a service's hash using the REAL deploy enumeration on disk
     (_compose_artifact_files + the declared dependency globs) — no re-implementation, so the
     file set can't diverge from the deploy.
  2. Read those files' CONTENT at the ref via ``git cat-file --batch`` (in memory).
  3. Feed (compose, env, items) to common.deploy.config_hash.config_hash_from_items — the SAME pure function
     compute_local_config_hash uses, now path-independent (so a ref's content reproduces the
     iac-runner's hash exactly).
Main's code gives a different hash whenever main changed the enumeration or the env plane
after the release. When a release run fails, the row falls back to this checkout's formula
and its note says so.

READ-ONLY (git object reads, temporary worktrees, Dokploy GETs; no deploy, no writes). REPORT-ONLY (exit 0;
``--strict`` exits 1 on real drift for opt-in CI). ``--self-check`` proves the git path matches
disk at HEAD before trusting any tag comparison.
"""
# alerts-as: facet-reconcile  (#542: scheduled delivery is the facet-reconcile's config-hash section)

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invoke import Context  # noqa: E402

from common.core.ref_worktree import run_at_ref  # noqa: E402
from common.deploy.config_hash import (  # noqa: E402
    _compose_artifact_files,
    _dependency_paths_from_globs,
    _repo_rel,
    config_hash_from_items,
)
from common.deploy.deployer import (  # noqa: E402
    Deployer,
    EXACT_COMMIT_RE,
    SOURCE_CONFIG_HASH_VERSION,
    load_deployer_class as _load_deployer,
)
from common.deploy.dependencies import (  # noqa: E402
    extra_dependency_globs,
    service_key_from_path,
)
from common.core import registry as service_registry  # noqa: E402

PRODUCTION_MARKER_RE = re.compile(r"production/v\d+\.\d+\.\d+")


def _hash_input_paths(
    dep: type[Deployer], c: Context
) -> tuple[str, list[str], list[str]]:
    """Repo-relative (compose_path, artifact_paths, dep_paths) for a service, enumerated on disk
    with the REAL deploy enumeration (so the file set matches what the deploy would hash).
    The deploy enumerates from the compiled text (infra2#1822); a plain file compiles to
    its own bytes."""
    compose_content = dep.stack_compose(c).compiled
    artifact_paths = [
        _repo_rel(p) for p in _compose_artifact_files(dep.compose_path, compose_content)
    ]
    key = service_key_from_path(dep.compose_path)
    globs = extra_dependency_globs(key) if key else ()
    dep_paths = [_repo_rel(p) for p in _dependency_paths_from_globs(globs, root=ROOT)]
    return dep.compose_path, artifact_paths, dep_paths


def contents_at_ref(
    ref: str, paths: list[str], *, root: Path | None = None
) -> dict[str, bytes]:
    """{repo-relative path: content bytes} at a git ref, via one ``git cat-file --batch`` (in
    memory; no checkout / worktree). A path absent at the ref is omitted (caller detects it)."""
    if not paths:
        return {}
    effective_root = ROOT if root is None else root
    stdin = "".join(f"{ref}:{p}\n" for p in paths).encode()
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        input=stdin,
        cwd=effective_root,
        capture_output=True,
    )
    proc.check_returncode()
    out: dict[str, bytes] = {}
    buf = proc.stdout
    pos = 0
    for path in paths:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].decode()
        pos = nl + 1
        if header.endswith(" missing"):
            continue  # path does not exist at this ref
        _sha, _type, size = header.split()
        size = int(size)
        out[path] = buf[pos : pos + size]
        pos += size + 1  # skip content + trailing newline
    return out


_SDK_LOCK_RE = re.compile(
    r'\[\[package\]\]\nname = "infra2-sdk"\nversion = "(?P<version>[^"]+)"\n'
    r'source = \{ url = "(?P<url>[^"]+)" \}'
    r'(?:\n(?!\[\[package\]\]).*)*?\n\s*\{ url = "(?P=url)", hash = "sha256:(?P<sha256>[0-9a-f]{64})"'
)
# How long the download of one release's SDK wheel may take.
SDK_DOWNLOAD_TIMEOUT_S = 60


def sdk_at_ref(ref: str, *, root: Path | None = None) -> tuple[str, str, str] | None:
    """``(version, wheel_url, sha256)`` of infra2-sdk in ``uv.lock`` at ``ref``.

    None when ``uv.lock`` is absent at ``ref`` or does not hold all three."""
    found = (
        contents_at_ref(ref, ["uv.lock"])
        if root is None
        else contents_at_ref(ref, ["uv.lock"], root=root)
    )
    lock = found.get("uv.lock")
    if lock is None:
        return None
    match = _SDK_LOCK_RE.search(lock.decode("utf-8", "replace"))
    return (match["version"], match["url"], match["sha256"]) if match else None


def installed_sdk_version() -> str:
    """The infra2-sdk version that this process imports."""
    from importlib.metadata import version

    return version("infra2-sdk")


_SDK_DIRS: dict[str, Path] = {}


def _fetch(url: str) -> bytes:
    import urllib.request

    with urllib.request.urlopen(url, timeout=SDK_DOWNLOAD_TIMEOUT_S) as response:
        return response.read()


def _sdk_dir_for(version: str, url: str, sha256: str) -> Path:
    """A directory that holds the infra2-sdk wheel ``url``; one download per version.

    The download must have the ``sha256`` that ``uv.lock`` records.

    The wheel is pure Python (``py3-none-any``), so its unpacked files are an install
    that ``import`` and ``importlib.metadata`` read. Its dependencies come from this
    process.
    """
    import io
    import zipfile

    if version not in _SDK_DIRS:
        if not url.endswith("-py3-none-any.whl"):
            raise RuntimeError(
                f"infra2-sdk {version}: {url} is not a pure-Python wheel"
            )
        import hashlib

        data = _fetch(url)
        got = hashlib.sha256(data).hexdigest()
        if got != sha256:
            raise RuntimeError(
                f"infra2-sdk {version}: {url} has sha256 {got}, uv.lock records {sha256}"
            )
        target = Path(tempfile.mkdtemp(prefix=f"infra2-sdk-{version}-"))
        with zipfile.ZipFile(io.BytesIO(data)) as wheel:
            wheel.extractall(target)
        _SDK_DIRS[version] = target
    return _SDK_DIRS[version]


def compiled_at_ref(
    compose_path: str, text: str, ref: str, *, root: Path | None = None
) -> str:
    """The compose text that the deploy at ``ref`` hashed (infra2#1822).

    A plain file returns ``text`` itself. An ``x-infra2`` file compiles with the Vault
    template rendered from the manifests at ``ref``, by the renderer that the deploy
    uses (``compose_compile.vault_template_for``). A manifest absent at ``ref`` stops
    the comparison: the template of that release cannot be rebuilt.
    """
    from common.deploy.compose_compile import (
        ComposeSourceError,
        compile_stack,
        has_x_infra2,
        vault_manifest_paths,
        vault_template_for,
    )

    if not has_x_infra2(text):
        return text
    # The compiled bytes depend on the SDK compiler. Another SDK than the one ``ref``
    # pins can give other bytes, and then a false DRIFT; stop the comparison instead.
    pinned = sdk_at_ref(ref) if root is None else sdk_at_ref(ref, root=root)
    installed = installed_sdk_version()
    if pinned is None or pinned[0] != installed:
        raise ComposeSourceError(
            f"config drift {compose_path}@{ref}: the release pins infra2-sdk "
            f"{pinned[0] if pinned else 'unknown'}, this process runs {installed}; "
            "the compiled compose of that release cannot be rebuilt here"
        )
    manifests = list(vault_manifest_paths(compose_path, text))
    if not manifests:
        return compile_stack(text)
    found = (
        contents_at_ref(ref, manifests)
        if root is None
        else contents_at_ref(ref, manifests, root=root)
    )
    absent = [p for p in manifests if p not in found]
    if absent:
        raise ComposeSourceError(
            f"config drift {compose_path}@{ref}: manifest(s) {absent} absent at {ref}; "
            "the Vault template of that release cannot be rendered"
        )
    with tempfile.TemporaryDirectory(prefix="infra2-drift-manifests-") as tmp:
        for path, data in found.items():
            target = Path(tmp) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        template = vault_template_for(compose_path, text, manifest_root=Path(tmp))
    return compile_stack(text, vault_template=template)


def _source_env_vars(dep: type[Deployer]) -> dict[str, str]:
    """Build the secret-independent env plane used for release identity."""
    e = dep.env()
    return dep.config_env_with_vault_addr(dep.source_config_env_base(e), e)


def expected_hash_at(
    dep: type[Deployer], c: Context, ref: str, env_vars: dict[str, str]
) -> tuple[str | None, list[str]]:
    """(hash, missing_paths) — the config hash recomputed from `ref`'s content.

    missing_paths is the *structural* shortfall only: the compose file itself absent at
    `ref`, or an input absent at `ref` that the checked-out tree does not have either. An
    input present here but absent at `ref` was added after that release and is left out
    of the comparison, not reported (see below)."""
    compose_path, artifact_paths, dep_paths = _hash_input_paths(dep, c)
    contents = contents_at_ref(ref, [compose_path, *artifact_paths, *dep_paths])
    absent = [
        p for p in (compose_path, *artifact_paths, *dep_paths) if p not in contents
    ]
    # The input set is enumerated on the checked-out tree (main), the content at `ref`.
    # A file that exists here but not at `ref` was added after the release: the deploy
    # at `ref` never hashed it, so it is not an input of that release — dropping it is
    # what makes the two hashes comparable. On 2026-09-15 a tool merged an hour after
    # the promote (tools/pr_merge_gate.py, under platform/alerting's `tools/**` dep)
    # turned the daily reconcile red as "4 input(s) absent at production/v1.1.82"
    # with nothing drifted. Structural stays reserved for what really cannot be
    # compared: the compose itself, or an input the tree no longer has either.
    missing = [p for p in absent if p == compose_path or not (ROOT / p).is_file()]
    if compose_path in missing:
        return None, missing
    compose_content = compiled_at_ref(
        compose_path, contents[compose_path].decode("utf-8", "replace"), ref
    )
    artifact_items = [(p, contents[p]) for p in artifact_paths if p in contents]
    dep_items = [(p, contents[p]) for p in dep_paths if p in contents]
    return config_hash_from_items(
        compose_content, env_vars, artifact_items, dep_items
    ), missing


# A release's identity is defined by that release's code: its input enumeration and its
# env plane. This checkout's code recomputes a different hash whenever main changes
# common/** or tools/** after a promote, and the daily reconcile then paged with nothing
# drifted (#1071: v1.2.17's own code gives the deployed 46bc5a334f71, main's gives
# 98f5136b6408).
_REF_HASH_SCRIPT = r"""
import json, sys
sys.path.insert(0, ".")
from invoke import Context
try:
    from common.deploy import config_drift as d
except ImportError:
    from tools import dokploy_config_drift as d
d._set_env("production")
out = {}
for sid in json.loads(sys.argv[1]):
    try:
        dep = d._load_deployer(sid)
        if dep is None:
            out[sid] = {"error": "no deployer at this ref"}
            continue
        h, missing = d.expected_hash_at(dep, Context(), "HEAD", d._source_env_vars(dep))
        out[sid] = {"hash": h, "missing": list(missing)}
    except Exception as exc:
        out[sid] = {"error": f"{type(exc).__name__}: {exc}"}
print("REF_HASHES " + json.dumps({"version": d.SOURCE_CONFIG_HASH_VERSION, "services": out}))
"""
# One release run must not use most of the job's 15 minutes (ops-checks.yml).
REF_RUN_TIMEOUT_S = 120
# The release run needs the config env plane, never a credential. The plane is
# secret-independent by design (``source_config_env_base``).
_SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSWORD|PRIVATE|WEBHOOK|API_KEY|_KEY$", re.I)


def _release_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env["DEPLOY_ENV"] = "production"
    return env


def _on_main(commit: str, root: Path) -> bool:
    """True when ``commit`` is on origin/main (or main). Only that code may run here."""
    for base in ("origin/main", "main"):
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, base],
            cwd=root,
            capture_output=True,
        )
        if proc.returncode == 0:
            return True
    return False


def hashes_with_ref_code(
    ref: str, service_ids: list[str], *, root: Path | None = None
) -> dict:
    """``{"version", "services": {id: {"hash", "missing"} | {"error"}}}`` by ``ref``'s own code.

    The code runs in a temporary detached worktree of ``ref``, which is removed after,
    without credentials in its environment. Raises when ``ref`` is not on main, or when
    the worktree or the run fails as a whole."""
    root = root or ROOT
    if not _on_main(ref, root):
        raise RuntimeError(f"{ref} is not on main; its code does not run here")
    env = _release_env()
    # The release's code runs with the release's SDK: the compiler of an x-infra2
    # stack is in the SDK, so another SDK can give other compiled bytes.
    pinned = sdk_at_ref(ref)
    if pinned is not None and pinned[0] != installed_sdk_version():
        try:
            first = str(_sdk_dir_for(*pinned))
        except Exception as exc:  # noqa: BLE001 - a plain stack does not need the SDK
            # The release run goes on with this process's SDK. A plain compose hashes
            # its own bytes; the code of a release with the compile guard reports an
            # x-infra2 stack as an error, not as DRIFT.
            print(
                f"config drift: {ref}: infra2-sdk {pinned[0]} is unavailable ({exc}); "
                "the release run uses this process's SDK",
                file=sys.stderr,
            )
        else:
            env["PYTHONPATH"] = os.pathsep.join(
                part for part in (first, env.get("PYTHONPATH", "")) if part
            )
    proc = run_at_ref(
        ref,
        [sys.executable, "-c", _REF_HASH_SCRIPT, json.dumps(service_ids)],
        root=root,
        timeout=REF_RUN_TIMEOUT_S,
        env=env,
    )
    line = next(
        (x for x in proc.stdout.splitlines() if x.startswith("REF_HASHES ")), None
    )
    if proc.returncode != 0 or line is None:
        raise RuntimeError(
            f"the code at {ref} could not compute hashes: {proc.stderr.strip()[-300:]}"
        )
    return json.loads(line.removeprefix("REF_HASHES "))


class _ReleaseHashes:
    """Expected identities by each release's own code (#1071), one checkout per commit.

    A service whose release run fails gets this checkout's formula instead, and
    ``fallbacks`` keeps the reason so the report shows it."""

    def __init__(self, service_ids: list[str]) -> None:
        self.service_ids = list(service_ids)
        self.by_commit: dict[str, dict | None] = {}
        self.fallbacks: dict[str, str] = {}
        self.disabled = ""

    def _run(self, ref: str) -> dict | None:
        try:
            commit = _commit_at_ref(ref)
        except Exception:  # noqa: BLE001 - an unresolvable ref fails below, loudly
            commit = ref
        if commit not in self.by_commit:
            if self.disabled:
                self.by_commit[commit] = None
            else:
                try:
                    self.by_commit[commit] = hashes_with_ref_code(
                        commit, self.service_ids
                    )
                except Exception as exc:  # noqa: BLE001 - fall back, and say so
                    reason = f"the code at {ref} is unavailable ({exc})"
                    print(f"config drift: {reason}", file=sys.stderr)
                    if isinstance(exc, subprocess.TimeoutExpired):
                        self.disabled = reason
                    self.by_commit[commit] = None
        return self.by_commit[commit]

    def version(self, ref: str) -> str:
        run = self._run(ref)
        return (run or {}).get("version") or SOURCE_CONFIG_HASH_VERSION

    def expected(
        self,
        dep: type[Deployer],
        c: Context,
        sid: str,
        ref: str,
        env_vars: dict[str, str],
    ) -> tuple[str | None, list[str]]:
        run = self._run(ref)
        result = ((run or {}).get("services") or {}).get(sid) or {}
        if result.get("hash"):
            return result["hash"], list(result.get("missing") or [])
        why = result.get("error") or (
            self.disabled or f"the code at {ref} gave no hash"
        )
        reason = f"this checkout's formula at {ref}: {why}"
        if sid not in self.fallbacks:
            print(f"config drift: {sid}: {reason}", file=sys.stderr)
        self.fallbacks[sid] = reason
        return expected_hash_at(dep, c, ref, env_vars)


def _set_env(env_name: str) -> None:
    # get_env() reads DEPLOY_ENV (not ENV) and memoizes: setting ENV here computed
    # production hashes for every non-production scan (review on #663).
    from common.core.environ import set_deploy_env

    set_deploy_env(env_name)


@dataclass
class Row:
    service: str
    verdict: str
    expected: str | None = None
    deployed: str | None = None
    note: str = ""
    expected_ref: str | None = None
    deployed_ref: str | None = None


@dataclass(frozen=True)
class DeployedIdentity:
    runtime_hash: str | None = None
    source_hash: str | None = None
    deploy_ref: str | None = None


def self_check() -> int:
    """Prove the git-content path reproduces the disk hash at HEAD (clean tree required), so a
    tag comparison can be trusted. Mismatch = the detector's enumeration drifted from deploy."""
    c = Context()
    _set_env("production")
    bad = []
    for sid in service_registry.all_services():
        dep = _load_deployer(sid)
        if dep is None:
            continue
        try:
            ev = _source_env_vars(dep)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{sid}: source env unavailable: {exc}")
            continue
        try:
            disk = dep.compute_local_config_hash(c, ev)
            via_git, missing = expected_hash_at(dep, c, "HEAD", ev)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{sid}: ERR {exc}")
            continue
        if missing:
            bad.append(f"{sid}: {len(missing)} input(s) missing at HEAD (dirty tree?)")
        elif disk != via_git:
            bad.append(f"{sid}: disk={disk} via_git={via_git}")
    if bad:
        print("❌ self-check FAILED (git path != disk at HEAD):")
        print("\n".join(f"  {b}" for b in bad))
        return 1
    print(
        "✅ self-check passed: git-content hash == disk hash for every service at HEAD."
    )
    return 0


def _tags(pattern: str) -> list[str]:
    tags = subprocess.run(
        ["git", "tag", "--list", pattern, "--sort=-version:refname"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    return [tag for tag in tags if tag]


def _production_target_tag() -> str:
    """Return the last explicitly promoted production release marker.

    Absence is unknown desired state, never permission to substitute the latest
    staging candidate and manufacture production drift.
    """
    markers = _tags("production/v*.*.*")
    if not markers:
        raise SystemExit(
            "no production/v* marker found; production desired state is unknown"
        )
    invalid = [
        marker for marker in markers if not PRODUCTION_MARKER_RE.fullmatch(marker)
    ]
    if invalid:
        raise SystemExit(f"invalid production marker(s): {', '.join(invalid)}")
    return markers[0]


def _commit_at_ref(ref: str) -> str:
    value = (
        subprocess.run(
            ["git", "rev-parse", f"{ref}^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .lower()
    )
    if not EXACT_COMMIT_RE.fullmatch(value):
        raise RuntimeError(f"{ref} did not resolve to an exact commit SHA")
    return value


def _deployed_identities() -> dict[str, DeployedIdentity]:
    from common.deploy.dokploy_client import DokployClient
    from common.core.registry import _LAYERS

    client = DokployClient()
    out: dict[str, DeployedIdentity] = {}
    for p in client.list_projects():
        if p.get("name") not in _LAYERS:
            continue
        for env in p.get("environments", []):
            if env.get("name") != "production":
                continue
            for cp in env.get("compose") or []:
                d = client._request("GET", f"compose.one?composeId={cp['composeId']}")
                env_str = d.get("env") or ""
                values = {}
                for line in env_str.splitlines():
                    key, separator, value = line.partition("=")
                    if separator and key in {
                        "CONFIGURATION_SHA256",
                        "IAC_SOURCE_CONFIG_HASH",
                        "IAC_DEPLOY_REF",
                    }:
                        values[key] = value.strip()
                if values:
                    out[f"{p['name']}/{cp['name']}"] = DeployedIdentity(
                        runtime_hash=values.get("CONFIGURATION_SHA256"),
                        source_hash=values.get("IAC_SOURCE_CONFIG_HASH"),
                        deploy_ref=values.get("IAC_DEPLOY_REF"),
                    )
    return out


def scan_iac_runner(
    tag: str,
    *,
    health_url: str | None = None,
    fetcher=None,
) -> Row:
    """Compare L1 iac-runner running GIT_SHA against latest commit touching bootstrap/06.iac_runner at tag."""
    domain = os.environ.get("INTERNAL_DOMAIN", "").strip()
    default_url = f"https://iac.{domain}/health" if domain else ""
    url = (
        health_url or os.environ.get("IAC_RUNNER_HEALTH_URL", "") or default_url
    ).strip()
    try:
        expected_commit = (
            subprocess.run(
                ["git", "rev-list", "-1", tag, "--", "bootstrap/06.iac_runner"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )
            .stdout.strip()
            .lower()
        ) or _commit_at_ref(tag)
    except Exception as exc:  # noqa: BLE001
        return Row(
            "bootstrap/iac_runner",
            "error",
            note=f"could not resolve expected commit at {tag}: {exc}",
        )
    if not url:
        return Row(
            "bootstrap/iac_runner",
            "env_unavailable",
            expected=expected_commit[:12],
            expected_ref=expected_commit,
            note="IAC_RUNNER_HEALTH_URL or INTERNAL_DOMAIN not set",
        )
    try:
        if fetcher is not None:
            payload = fetcher(url)
        else:
            import urllib.request

            req = urllib.request.Request(
                url, headers={"User-Agent": "infra2-config-drift/1.0"}
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        running_sha = (
            str(
                (payload or {}).get("git_sha")
                or ((payload or {}).get("checks") or {}).get("git_sha")
                or (payload or {}).get("version")
                or ""
            )
            .strip()
            .lower()
        )
    except Exception as exc:  # noqa: BLE001
        return Row(
            "bootstrap/iac_runner",
            "error",
            expected=expected_commit[:12],
            expected_ref=expected_commit,
            note=f"iac-runner health fetch failed: {exc}",
        )
    if not running_sha or running_sha == "unknown":
        return Row(
            "bootstrap/iac_runner",
            "legacy_identity",
            expected=expected_commit[:12],
            deployed=running_sha or None,
            expected_ref=expected_commit,
            note="iac-runner health missing git_sha",
        )
    if not re.fullmatch(r"[0-9a-f]{7,40}", running_sha):
        return Row(
            "bootstrap/iac_runner",
            "error",
            expected=expected_commit[:12],
            deployed=running_sha[:12],
            expected_ref=expected_commit,
            note=f"invalid running git_sha: {running_sha!r}",
        )
    try:
        anc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", expected_commit, running_sha],
            cwd=ROOT,
            capture_output=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return Row(
            "bootstrap/iac_runner",
            "error",
            expected=expected_commit[:12],
            deployed=running_sha[:12],
            expected_ref=expected_commit,
            deployed_ref=running_sha,
            note=f"git merge-base failed: {exc}",
        )
    if anc.returncode == 0 or running_sha.startswith(expected_commit[:12]):
        return Row(
            "bootstrap/iac_runner",
            "in_sync",
            expected=expected_commit[:12],
            deployed=running_sha[:12],
            expected_ref=expected_commit,
            deployed_ref=running_sha,
        )
    return Row(
        "bootstrap/iac_runner",
        "DRIFT",
        expected=expected_commit[:12],
        deployed=running_sha[:12],
        note="L1 iac-runner container behind bootstrap/06.iac_runner at release",
        expected_ref=expected_commit,
        deployed_ref=running_sha,
    )


def _is_fixed_app_service(sid: str) -> bool:
    """Return True for fixed-app services (iac_pinned=False) tracked via deploy_v2."""
    from common.deploy.contract import service_spec

    try:
        return not service_spec(sid).iac_pinned
    except ValueError:
        return False


def scan(tag: str) -> list[Row]:
    c = Context()
    _set_env("production")
    deployed = _deployed_identities()
    expected_ref = _commit_at_ref(tag)
    rows: list[Row] = []
    service_ids = list(service_registry.all_services())
    release = _ReleaseHashes(service_ids)
    for sid in service_ids:
        dep = _load_deployer(sid)
        if dep is None:
            continue
        identity = deployed.get(sid)
        if identity is None:
            rows.append(Row(sid, "not_deployed"))
            continue
        if _is_fixed_app_service(sid) or (identity.runtime_hash or "").startswith(
            "deploy-"
        ):
            rows.append(
                Row(
                    sid,
                    "cache_bust",
                    deployed=identity.runtime_hash,
                    note="app deploy_v2 path",
                )
            )
            continue
        try:
            env_vars = _source_env_vars(dep)
            exp, missing = release.expected(dep, c, sid, tag, env_vars)
        except Exception as exc:  # noqa: BLE001 — detector failure is not drift
            rows.append(
                Row(
                    sid,
                    "error",
                    deployed=identity.source_hash,
                    note=f"compute error: {exc}",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        versioned_expected = f"{release.version(tag)}:{exp}" if exp else None
        if missing:
            rows.append(
                Row(
                    sid,
                    "structural",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note=f"{len(missing)} input(s) absent at {tag}",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        if not identity.source_hash or not identity.deploy_ref:
            legacy_note = "source identity not deployed yet"
            if identity.runtime_hash == exp:
                legacy_note += "; legacy runtime hash matches release source"
            rows.append(
                Row(
                    sid,
                    "legacy_identity",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note=legacy_note,
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        deployed_version = release.version(identity.deploy_ref)
        if not identity.source_hash.startswith(f"{deployed_version}:"):
            rows.append(
                Row(
                    sid,
                    "error",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note="unsupported source config hash version",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        if not EXACT_COMMIT_RE.fullmatch(identity.deploy_ref):
            rows.append(
                Row(
                    sid,
                    "error",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note="deployed ref is not an exact commit SHA",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        try:
            provenance_hash, provenance_missing = release.expected(
                dep, c, sid, identity.deploy_ref, env_vars
            )
        except Exception as exc:  # noqa: BLE001
            rows.append(
                Row(
                    sid,
                    "error",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note=f"could not verify deployed ref provenance: {exc}",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        provenance_identity = (
            f"{deployed_version}:{provenance_hash}" if provenance_hash else None
        )
        if provenance_missing or provenance_identity != identity.source_hash:
            rows.append(
                Row(
                    sid,
                    "DRIFT",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    note="stored source identity does not match its deployed ref",
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        if identity.source_hash == versioned_expected:
            rows.append(
                Row(
                    sid,
                    "in_sync",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        compare_note = ""
        try:
            cur_dep_hash, cur_dep_missing = expected_hash_at(
                dep, c, identity.deploy_ref, env_vars
            )
            cur_tag_hash, cur_tag_missing = expected_hash_at(dep, c, tag, env_vars)
        except Exception as exc:  # noqa: BLE001
            compare_note = f"single-formula compare error: {exc}"
            cur_dep_hash, cur_dep_missing = None, ["error"]
            cur_tag_hash, cur_tag_missing = None, ["error"]
        if (
            cur_dep_hash
            and cur_tag_hash
            and not cur_dep_missing
            and not cur_tag_missing
            and cur_dep_hash == cur_tag_hash
        ):
            rows.append(
                Row(
                    sid,
                    "in_sync",
                    expected=versioned_expected,
                    deployed=identity.source_hash,
                    expected_ref=expected_ref,
                    deployed_ref=identity.deploy_ref,
                )
            )
            continue
        rows.append(
            Row(
                sid,
                "DRIFT",
                expected=versioned_expected,
                deployed=identity.source_hash,
                note=compare_note,
                expected_ref=expected_ref,
                deployed_ref=identity.deploy_ref,
            )
        )
    for row in rows:
        reason = release.fallbacks.get(row.service)
        if reason:
            row.note = f"{row.note}; {reason}" if row.note else reason
    has_health_url = bool(os.environ.get("IAC_RUNNER_HEALTH_URL", "").strip())
    has_live_dokploy = bool(os.environ.get("DOKPLOY_API_KEY", "").strip()) and bool(
        os.environ.get("INTERNAL_DOMAIN", "").strip()
    )
    if has_health_url or has_live_dokploy:
        rows.append(scan_iac_runner(tag))
    return rows


def format_report(tag: str, rows: list[Row]) -> str:
    drift = [r for r in rows if r.verdict == "DRIFT"]
    n = lambda v: sum(1 for r in rows if r.verdict == v)  # noqa: E731
    errors = [r for r in rows if r.verdict == "error"]
    structural = [r for r in rows if r.verdict == "structural"]
    lines = [
        f"📋 [Infra2] config-drift · production vs target {tag}",
        f"in sync {n('in_sync')} · DRIFT {len(drift)} · error {len(errors)} · "
        f"not deployed {n('not_deployed')} · structural {n('structural')} · "
        f"legacy {n('legacy_identity')} · n/a(app) {n('cache_bust')}",
    ]
    for r in drift:
        lines.append(
            f"🔴 DRIFT {r.service}: deployed≠release "
            f"(expected={r.expected}@{r.expected_ref} "
            f"deployed={r.deployed}@{r.deployed_ref})"
            + (f" — {r.note}" if r.note else "")
        )
    for r in errors:
        # Surface tool/runtime failures loudly — a silently-skipped service must not let the run
        # look healthy (a "0 drift" that actually never checked N services is the lie to avoid).
        lines.append(f"⚠️ ERROR {r.service}: could not compute expected hash ({r.note})")
    for r in rows:
        if r.verdict == "not_deployed":
            lines.append(f"  · not deployed: {r.service}")
        elif r.verdict == "structural":
            lines.append(f"  · structural: {r.service} ({r.note})")
        elif r.verdict == "env_unavailable":
            lines.append(f"  · env-skip: {r.service} (needs op to recompute)")
        elif r.verdict == "legacy_identity":
            lines.append(f"  · legacy identity: {r.service} ({r.note})")
    if n("in_sync") and not drift and not errors and not structural:
        lines.append(f"✅ every comparable service matches production target {tag}.")
    return "\n".join(lines)


def strict_blockers(rows: list[Row]) -> list[Row]:
    """Rows that make a strict drift run fail closed."""
    return [r for r in rows if r.verdict in {"DRIFT", "error", "structural"}]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-check", action="store_true", help="prove git path == disk at HEAD"
    )
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 if any real DRIFT"
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="post the report to the infra2 reports Lark group",
    )
    args = parser.parse_args()

    if args.self_check:
        return self_check()

    tag = _production_target_tag()
    rows = scan(tag)
    report = format_report(tag, rows)
    print(report)

    if args.report:
        from common.alerting import deliver_infra2_report

        # Post daily even when in-sync: the report's own delivery self-proves the path (#425),
        # so a broken reconciler is distinguishable from "no drift".
        delivered = deliver_infra2_report(report)
        print(f"\n[report delivered: {delivered}]", file=sys.stderr)

    return 1 if (args.strict and strict_blockers(rows)) else 0


if __name__ == "__main__":
    sys.exit(main())
