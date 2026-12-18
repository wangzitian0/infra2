"""GitHub API transport, data collection, and check query helpers."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Sequence
from urllib.parse import quote

from common.core.harness.prod_queue import read_production_queue
from common.gate.production_contract import workflow_contract_failures
from common.gate.production_lock import lock_failures, read_lock_facts
from common.gate.review import thread_weight
from common.gate.types import (
    DEFAULT_REPO,
    GH_TIMEOUT_S,
    MAX_PR_COMMENTS,
    MAX_REVIEW_THREADS,
    MAX_THREAD_COMMENTS,
    NO_CHECKS_REPORTED,
    WORKFLOW_PREFIX,
    HeadFacts,
    Runner,
    _epoch,
    _get_root,
    _get_subprocess,
    _is_local_root_repo,
    _repo_slug,
)


def _gh(
    argv: Sequence[str], *, max_retries: int = 3, initial_delay: float = 1.0
) -> str:
    subp = _get_subprocess()
    last_err: Exception | None = None
    delay = initial_delay
    for attempt in range(max_retries):
        try:
            result = subp.run(
                ["gh", *argv],
                capture_output=True,
                text=True,
                check=False,
                stdin=getattr(subp, "DEVNULL", subprocess.DEVNULL),
                timeout=GH_TIMEOUT_S,
            )
            if result.returncode == 0:
                return result.stdout
            err_msg = result.stderr.strip() or "failed"
            if any(
                term in err_msg.lower()
                for term in (
                    "rate limit",
                    "secondary rate",
                    "too many requests",
                    "timed out",
                    "connection reset",
                )
            ):
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    delay *= 2.0
                    continue
            raise RuntimeError(f"gh {' '.join(argv)}: {err_msg}")
        except subp.TimeoutExpired as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2.0
                continue
            raise RuntimeError(
                f"gh {' '.join(argv)}: no response in {GH_TIMEOUT_S}s"
            ) from exc
    if last_err:
        raise last_err
    raise RuntimeError(f"gh {' '.join(argv)}: failed after {max_retries} attempts")


def _contents_url(repo: str, path: str, ref: str) -> str:
    """The contents API path for `path` at `ref`. Both are quoted: a `?` or `#` in a
    file name must not end the path and drop the ref (#1138)."""
    return f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(ref, safe='')}"


def _file_at(repo: str, ref: str, path: str, *, gh: Runner | None = None) -> str | None:
    """A file's contents at a ref, or None if it cannot be read."""
    if gh is None:
        gh = _gh
    if not (repo and ref and path):
        return None
    try:
        return gh(
            [
                "api",
                "-H",
                "Accept: application/vnd.github.raw",
                _contents_url(repo, path, ref),
            ]
        )
    except RuntimeError:
        return None


def _workflow_names_at(
    repo: str, ref: str, *, gh: Runner | None = None
) -> tuple[str, ...] | None:
    """Names of the workflow files at a ref, or None if the list cannot be read."""
    if gh is None:
        gh = _gh
    try:
        entries = json.loads(
            gh(
                [
                    "api",
                    _contents_url(repo, WORKFLOW_PREFIX.rstrip("/"), ref),
                ]
            )
        )
        return tuple(
            sorted(
                str(entry["name"])
                for entry in entries
                if entry["type"] == "file"
                and str(entry["name"]).endswith((".yml", ".yaml"))
            )
        )
    except (RuntimeError, json.JSONDecodeError, KeyError, TypeError):
        return None


def _production_lock_failures(
    repo: str, head_sha: str, *, gh: Runner | None = None
) -> tuple[str, ...]:
    """Why the production lock does not cover this head; empty when it does (#1138).

    The lock facts come from GitHub. The production contract runs on the head's
    workflows. A list or a file that cannot be read is a failure.
    """
    if gh is None:
        gh = _gh
    try:
        return _read_production_lock(repo, head_sha, gh=gh)
    except Exception as exc:  # noqa: BLE001 - a lock read must not crash the verdict
        return (f"the lock check failed: {type(exc).__name__}: {exc}"[:200],)


def _read_production_lock(repo: str, head_sha: str, *, gh: Runner) -> tuple[str, ...]:
    failures = lock_failures(read_lock_facts(repo, gh=gh))
    names = _workflow_names_at(repo, head_sha, gh=gh)
    if not names:
        return (*failures, f"cannot list the workflow files at {head_sha[:7]}")
    texts: dict[str, str] = {}
    for name in names:
        text = _file_at(repo, head_sha, f"{WORKFLOW_PREFIX}{name}", gh=gh)
        if text is None:
            failures.append(f"cannot read {WORKFLOW_PREFIX}{name} at {head_sha[:7]}")
        else:
            texts[name] = text
    if len(texts) < len(names):
        return tuple(failures)
    return (*failures, *workflow_contract_failures(texts))


def _read_checks(number: int, *, repo: str, gh: Runner | None = None) -> str:
    """`gh pr checks --json`, with gh's 'nothing registered yet' read as zero checks."""
    if gh is None:
        gh = _gh
    try:
        return gh(
            [
                "pr",
                "checks",
                str(number),
                "--repo",
                repo,
                "--json",
                "name,state,bucket",
            ]
        )
    except RuntimeError as exc:
        if NO_CHECKS_REPORTED not in str(exc):
            raise
        return "[]"


def _compare_base(
    repo: str, head_sha: str, base: str, *, gh: Runner | None = None
) -> tuple[tuple[str, ...], float | None]:
    """Files and earliest commit epoch on `base` since `head_sha` diverged."""
    if gh is None:
        gh = _gh
    if not head_sha or not base:
        return (), None
    try:
        payload = json.loads(
            gh(
                [
                    "api",
                    f"repos/{repo}/compare/{head_sha}...{base}",
                    "--jq",
                    "{files:[.files[]?.filename], first_commit_date: .commits[0].commit.committer.date}",
                ]
            )
        )
    except (RuntimeError, json.JSONDecodeError):
        return (), None
    files = tuple(str(f) for f in payload.get("files") or [])
    raw_date = payload.get("first_commit_date")
    first_at: float | None = None
    if isinstance(raw_date, str) and raw_date.strip():
        try:
            first_at = _epoch(raw_date)
        except ValueError:
            first_at = None
    return files, first_at


def _base_changed_files(
    repo: str, head_sha: str, base: str, *, gh: Runner | None = None
) -> tuple[str, ...]:
    """Files the base branch has changed since this head diverged from it."""
    return _compare_base(repo, head_sha, base, gh=gh)[0]


def _field(view: dict, name: str) -> str:
    """A requested field's value, or ABSENT when it is missing OR empty."""
    from common.gate.types import ABSENT

    value = view.get(name)
    return str(value) if value else ABSENT


def _tree_sha_at(repo: str, ref: str, *, gh: Runner | None = None) -> str:
    """Git tree SHA of `ref`, or empty string when unreadable (#924)."""
    if gh is None:
        gh = _gh
    if not (repo and ref):
        return ""
    try:
        out = gh(
            [
                "api",
                f"repos/{repo}/commits/{quote(ref, safe='')}",
                "--jq",
                ".commit.tree.sha",
            ]
        ).strip()
        if out.startswith("{"):
            doc = json.loads(out)
            out = str(((doc.get("commit") or {}).get("tree") or {}).get("sha") or "")
        return out if len(out) == 40 else ""
    except (RuntimeError, json.JSONDecodeError, AttributeError, TypeError):
        return ""


def _pr_comments(block: object) -> tuple[tuple[str, float], ...]:
    """PR conversation comments as (body, epoch of the current text).

    The time is the last edit when there is one, else the creation: an edit that
    makes an old comment name a new head does not date the claim back (#1075).
    A missing or unreadable list, or an unreadable comment, reads as no comment.
    """
    nodes = block.get("nodes") if isinstance(block, dict) else None
    found: list[tuple[str, float]] = []
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict) or not isinstance(node.get("body"), str):
            continue
        try:
            created = _epoch(node["createdAt"])
            edited = _epoch(node["lastEditedAt"]) if node.get("lastEditedAt") else 0.0
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        found.append((node["body"], max(created, edited)))
    return tuple(found)


_FENCED_CODE_RE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$")
_INLINE_CODE_RE = re.compile(r"(`+)[^\n]+?\1")
_CLOSING_KEYWORD_RE = re.compile(
    r"\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)"
    r"(?:[ \t]*:[ \t]*|[ \t]+)"
    r"(?:"
    r"https?://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)"
    r"|"
    r"(?:([\w.-]+/[\w.-]+))?#(\d+)"
    r")\b",
    re.IGNORECASE,
)


def _strip_markdown_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans before scanning PR body."""
    cleaned = _FENCED_CODE_RE.sub("", text or "")
    return _INLINE_CODE_RE.sub("", cleaned)


def _closing_issues_from_graphql(
    block: object, *, present: bool = True
) -> tuple[dict[int, tuple[str, ...]], str]:
    """Extract {issue_number: (label, ...)} from GraphQL closingIssuesReferences."""
    if not present:
        return {}, ""
    if block is None:
        return {}, "closingIssuesReferences is null"
    if not isinstance(block, dict):
        return {}, "closingIssuesReferences is not an object"
    page_info = block.get("pageInfo")
    if page_info is not None and (
        not isinstance(page_info, dict) or bool(page_info.get("hasNextPage"))
    ):
        return {}, "closingIssuesReferences truncated (hasNextPage=true)"
    nodes = block.get("nodes")
    if not isinstance(nodes, list):
        return {}, "closingIssuesReferences.nodes is missing or not a list"
    found: dict[int, tuple[str, ...]] = {}
    for node in nodes:
        if not isinstance(node, dict):
            return {}, "closingIssuesReferences node is not an object"
        number = node.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return {}, "closingIssuesReferences node missing integer number"
        labels_block = node.get("labels")
        if not isinstance(labels_block, dict) or not isinstance(
            labels_block.get("nodes"), list
        ):
            return {}, f"closingIssuesReferences #{number} labels unreadable"
        labels_page_info = labels_block.get("pageInfo")
        if labels_page_info is not None and (
            not isinstance(labels_page_info, dict)
            or bool(labels_page_info.get("hasNextPage"))
        ):
            return (
                {},
                f"closingIssuesReferences #{number} labels truncated (hasNextPage=true)",
            )
        names: set[str] = set()
        for lbl in labels_block["nodes"]:
            if (
                not isinstance(lbl, dict)
                or not isinstance(lbl.get("name"), str)
                or not lbl["name"]
            ):
                return (
                    {},
                    f"closingIssuesReferences #{number} contains malformed label entry",
                )
            names.add(lbl["name"])
        found[number] = tuple(sorted(names))
    return found, ""


def _body_closing_issue_numbers(body_text: str, repo: str) -> tuple[int, ...]:
    """Same-repo issue numbers referenced with an explicit closing keyword in body."""
    target_slug = _repo_slug(repo).casefold()
    numbers: list[int] = []
    seen: set[int] = set()
    cleaned = _strip_markdown_code(body_text)
    for match in _CLOSING_KEYWORD_RE.finditer(cleaned):
        url_repo, url_num, short_repo, short_num = match.groups()
        ref_repo = url_repo or short_repo
        raw_num = url_num or short_num
        if ref_repo and _repo_slug(ref_repo).casefold() != target_slug:
            continue
        num = int(raw_num)
        if num not in seen:
            seen.add(num)
            numbers.append(num)
    return tuple(numbers)


def _issue_labels(
    repo: str, number: int, *, gh: Runner
) -> tuple[tuple[str, ...] | None, str]:
    """Fetch labels for one issue via REST API; return (labels, error)."""
    try:
        payload = json.loads(gh(["api", f"repos/{repo}/issues/{number}"]))
    except (RuntimeError, json.JSONDecodeError) as exc:
        return None, f"issue #{number}: {exc}"
    if not isinstance(payload, dict) or not isinstance(payload.get("labels"), list):
        return None, f"issue #{number}: unexpected response shape"
    names: set[str] = set()
    for lbl in payload["labels"]:
        if isinstance(lbl, dict) and isinstance(lbl.get("name"), str) and lbl["name"]:
            names.add(lbl["name"])
        elif isinstance(lbl, str) and lbl:
            names.add(lbl)
        else:
            return None, f"issue #{number}: malformed label entry"
    return tuple(sorted(names)), ""


def _production_runs(
    repo: str, *, gh: Runner
) -> tuple[tuple[tuple[int, str, str], ...] | None, str]:
    """Active production promotion runs as `(run id, tag, status)`, and a read error.

    The one reader of the promotion step (`prod_queue`), through this gate's `gh`. An
    unreadable queue is an error, never an empty list (#2566)."""

    def runner(argv, **_kwargs):
        endpoint = argv[2].replace("{owner}/{repo}", _repo_slug(repo))
        try:
            return subprocess.CompletedProcess(argv, 0, gh(["api", endpoint]), "")
        except RuntimeError as exc:
            return subprocess.CompletedProcess(argv, 1, "", str(exc))

    queue = read_production_queue(_get_root(), runner=runner)
    if queue.error:
        return None, queue.error
    return tuple((run.run_id, run.tag, run.status) for run in queue.runs), ""


def collect(
    number: int, *, repo: str = DEFAULT_REPO, gh: Runner | None = None
) -> HeadFacts:
    """Read the head's facts through `gh`; nothing here decides.

    One run of the gate makes at most 9 + N + 2k calls (+5 for a PR that edits a
    workflow or release code, #2566): N workflow files for the lock check, and two
    reads for each of k changed gate files with a direction proof (#1138).
    `--request-review` adds up to 2 and `--merge` adds 1. `_gh` tries each call up to
    3 times.
    """
    if gh is None:
        gh = _gh

    from common.gate.self_governance import (
        _cited_approved_shas,
        _proven_tighter,
        _working_tree_rule_drift,
        production_run_sensitive,
    )

    view = json.loads(
        gh(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,state,isDraft,baseRefName,headRefOid,files,changedFiles,commits,id,reviews,"
                "reviewDecision,"
                "mergeable,mergeStateStatus,body",
            ]
        )
    )
    checks = json.loads(_read_checks(number, repo=repo, gh=gh) or "[]")
    owner, name = repo.split("/", 1)
    threads = json.loads(
        gh(
            [
                "api",
                "graphql",
                "-f",
                "query=query{repository(owner:%s,name:%s){pullRequest(number:%d)"
                "{author{__typename login} "
                "comments(last:%d){nodes{body createdAt lastEditedAt}} "
                "closingIssuesReferences(first:20){pageInfo{hasNextPage} nodes{number labels(first:20){pageInfo{hasNextPage} nodes{name}}}} "
                "reviewThreads(first:%d){totalCount nodes{isResolved "
                "comments(first:%d){nodes{body}}}}}}}"
                % (
                    json.dumps(owner),
                    json.dumps(name),
                    number,
                    MAX_PR_COMMENTS,
                    MAX_REVIEW_THREADS,
                    MAX_THREAD_COMMENTS,
                ),
            ]
        )
    )
    pull = threads["data"]["repository"]["pullRequest"]
    review_threads = pull["reviewThreads"]
    nodes = review_threads["nodes"]
    # null for a deleted account: read as unknown, which keeps the user rule.
    author = pull.get("author") if isinstance(pull.get("author"), dict) else {}
    commits = view.get("commits") or []
    last_push = max((_epoch(c["committedDate"]) for c in commits), default=0.0)
    head_sha = str(view.get("headRefOid") or "")
    head_seen = any(str(c.get("oid") or "") == head_sha for c in commits)
    base_changed, first_behind_at = (
        _compare_base(
            repo,
            str(view.get("headRefOid") or ""),
            str(view.get("baseRefName") or ""),
            gh=gh,
        )
        if str(view.get("state") or "") == "OPEN"
        else ((), None)
    )
    changed = tuple(str(f["path"]) for f in view.get("files") or [])
    proven = (
        _proven_tighter(
            repo,
            str(view.get("baseRefName") or ""),
            str(view.get("headRefOid") or ""),
            changed,
            gh=gh,
        )
        if (str(view.get("state") or "") == "OPEN" and _is_local_root_repo(repo))
        else ()
    )
    drift = (
        _working_tree_rule_drift(repo, str(view.get("baseRefName") or ""), gh=gh)
        if (str(view.get("state") or "") == "OPEN" and _is_local_root_repo(repo))
        else ()
    )
    # Read on every run of an open PR (#1138): the agent decides from the verdict
    # whether the lock holds, also for a PR that changes no workflow or deploy path.
    lock = (
        _production_lock_failures(repo, head_sha, gh=gh)
        if (str(view.get("state") or "") == "OPEN" and _is_local_root_repo(repo))
        else None
    )
    # A production run is read only for a PR that a run could hold (#2566): five calls.
    production_runs, production_queue_error = (
        _production_runs(repo, gh=gh)
        if (
            str(view.get("state") or "") == "OPEN"
            and _is_local_root_repo(repo)
            and production_run_sensitive(changed)
        )
        else (None, "")
    )
    comments = _pr_comments(pull.get("comments"))
    body_text = str(view.get("body") or "")
    closing_map, closing_err = _closing_issues_from_graphql(
        pull.get("closingIssuesReferences"),
        present="closingIssuesReferences" in pull,
    )
    closing_errors: list[str] = []
    if threads.get("errors"):
        closing_errors.append(f"GraphQL errors: {threads['errors']}"[:200])
    if closing_err:
        closing_errors.append(closing_err)
    for issue_num in _body_closing_issue_numbers(body_text, repo):
        if issue_num in closing_map:
            continue
        labels, err = _issue_labels(repo, issue_num, gh=gh)
        if err:
            closing_errors.append(err)
        elif labels is not None:
            closing_map[issue_num] = labels
    closing_issue_labels = tuple((num, closing_map[num]) for num in sorted(closing_map))
    closing_issue_read_error = "; ".join(closing_errors)
    cited_shas = _cited_approved_shas(body_text, comments)
    owner_login = owner.casefold()
    owner_approved_oids = tuple(
        str((r.get("commit") or {}).get("oid") or "").lower()
        for r in (view.get("reviews") or [])
        if str(r.get("state") or "").upper() == "APPROVED"
        and str((r.get("author") or {}).get("login") or "").casefold() == owner_login
        and str((r.get("commit") or {}).get("oid") or "")
    )
    verified_cited_shas = tuple(
        full_oid
        for cited in cited_shas
        for full_oid in owner_approved_oids
        if full_oid.startswith(cited) and full_oid != head_sha.lower()
    )
    head_tree_sha = (
        _tree_sha_at(repo, head_sha, gh=gh)
        if (verified_cited_shas and str(view.get("state") or "") == "OPEN")
        else ""
    )
    approved_tree_shas = (
        tuple(t for sha in verified_cited_shas if (t := _tree_sha_at(repo, sha, gh=gh)))
        if head_tree_sha
        else ()
    )
    # A failure after the lock read is reported as such (#1138 round 3): the run
    # stopped before a verdict, and the lock was read, so "not read" is false.
    try:
        return HeadFacts(
            repo=repo,
            rule_drift=drift,
            lock_failures=lock,
            head_tree_sha=head_tree_sha,
            approved_tree_shas=approved_tree_shas,
            closing_issue_labels=closing_issue_labels,
            closing_issue_read_error=closing_issue_read_error,
            production_runs=production_runs,
            production_queue_error=production_queue_error,
            number=int(view["number"]),
            state=str(view.get("state") or ""),
            draft=bool(view.get("isDraft")),
            base=str(view.get("baseRefName") or ""),
            head_sha=str(view.get("headRefOid") or ""),
            files=changed,
            proven_tighter=proven,
            changed_files=int(view.get("changedFiles") or 0),
            review_decision=str(view.get("reviewDecision") or ""),
            absent_fields=tuple(
                name
                for name in (
                    "files",
                    "changedFiles",
                    "commits",
                    "mergeable",
                    "mergeStateStatus",
                )
                if not view.get(name)
            ),
            last_push_at=last_push if head_seen else 0.0,
            checks=tuple(
                (str(c["name"]), str(c.get("bucket") or c.get("state") or ""))
                for c in checks
            ),
            unresolved_threads=sum(1 for n in nodes if not n.get("isResolved")),
            unresolved_weight=sum(
                thread_weight(
                    [
                        c.get("body") or ""
                        for c in ((n.get("comments") or {}).get("nodes") or [])
                    ]
                )
                for n in nodes
                if not n.get("isResolved")
            ),
            review_threads_total=int(review_threads.get("totalCount") or len(nodes)),
            node_id=str(view.get("id") or ""),
            mergeable=_field(view, "mergeable"),
            merge_state=_field(view, "mergeStateStatus"),
            base_changed_files=base_changed,
            first_behind_at=first_behind_at,
            body=body_text,
            author=(
                str(author.get("__typename") or ""),
                str(author.get("login") or ""),
            ),
            comments=comments,
            reviews=tuple(
                (
                    str((r.get("author") or {}).get("login") or ""),
                    str((r.get("commit") or {}).get("oid") or ""),
                    _epoch(r["submittedAt"]) if r.get("submittedAt") else 0.0,
                )
                for r in view.get("reviews") or []
            ),
        )
    except Exception as exc:
        exc.lock_read = lock is not None  # type: ignore[attr-defined]
        # No lock read for a closed PR or another repository: skipped by design.
        exc.lock_skipped = lock is None  # type: ignore[attr-defined]
        raise
