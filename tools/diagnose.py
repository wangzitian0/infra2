"""Diagnose one service or multi-component App: error logs, slow traces, 5xx rate and deploys.

Usage: python -m tools.diagnose <service-or-app> --env staging|production --since 30m [--fetch]

`<service-or-app>` is an OTEL `service.name` (e.g. `finance-report-backend`),
an App alias (`finance_report` / `truealpha`), or a `+`/`,`-separated service list.
The command reads ClickHouse over SSH and git tags. It writes no deployed state.
"""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.deploy.instance_names import (
    APPS_YAML,
    EXCEPTIONS,
    AppRow,
    instance_names,
    load_app_rows,
)
from common.deploy.vps_ssh import resolve_ssh_credentials, ssh_cmd
from common.deploy.release_markers import PRODUCTION_MARKER_PREFIX, RELEASE_TAG_RE
from common.observability.signoz_queries import (
    error_logs_query,
    slow_traces_query,
    status_5xx_query,
)

_SINCE_RE = re.compile(r"\A([0-9]+)([smhd])\Z")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_CLICKHOUSE = "platform-clickhouse"


def _telemetry_names(row: AppRow) -> tuple[str, ...]:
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


def app_service_components(apps_yaml: Path = APPS_YAML) -> dict[str, tuple[str, ...]]:
    """App alias -> OTEL service names, for each row of the App table.

    The aliases of a row are its id and the dash form of its id.
    """
    components: dict[str, tuple[str, ...]] = {}
    for row in load_app_rows(apps_yaml):
        names = _telemetry_names(row)
        components[row.id] = names
        components[row.dash] = names
    return components


APP_SERVICE_COMPONENTS: dict[str, tuple[str, ...]] = app_service_components()

Runner = Callable[[str], str]


def resolve_services(target: str) -> tuple[str, ...]:
    """Expand an App alias or `+`/`,`-separated target into unique OTEL service names."""
    raw = target.strip()
    if not raw:
        raise ValueError("service target must not be empty")
    if raw in APP_SERVICE_COMPONENTS:
        return APP_SERVICE_COMPONENTS[raw]
    parts = [part.strip() for part in re.split(r"[+,]", raw) if part.strip()]
    if not parts:
        raise ValueError(f"service target resolved to nothing: {target!r}")
    seen: list[str] = []
    for part in parts:
        expanded = APP_SERVICE_COMPONENTS.get(part, (part,))
        for name in expanded:
            if name not in seen:
                seen.append(name)
    return tuple(seen)


def parse_since(text: str) -> int:
    """Return the window in seconds for `30m`, `1h`, `45s` or `2d`."""
    match = _SINCE_RE.fullmatch(text)
    if not match or int(match.group(1)) == 0:
        raise ValueError(f"--since must look like 30m, 1h or 2d: {text!r}")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def ssh_runner() -> Runner:
    host, user, key_path, port = resolve_ssh_credentials()

    def run(query: str) -> str:
        command = (
            f"docker exec {_CLICKHOUSE} clickhouse-client --query {shlex.quote(query)}"
        )
        code, stdout, stderr = ssh_cmd(command, host, user, key_path, port)
        if code != 0:
            raise RuntimeError(f"ClickHouse query failed: {stderr.strip()[:300]}")
        return stdout

    return run


def _rows(output: str) -> list[list[str]]:
    return [line.split("\t") for line in output.splitlines() if line.strip()]


def deploys_in_window(
    *,
    window_seconds: int,
    repo_root: str | Path,
    now: datetime | None = None,
    fetch_remote: bool = False,
) -> list[tuple[str, str, str]]:
    """Return (tag, time, commit) for release tags and production markers in the window."""
    if fetch_remote:
        subprocess.run(
            ["git", "fetch", "--quiet", "--tags", "origin"],
            cwd=Path(repo_root),
            capture_output=True,
            text=True,
            check=True,
        )
    result = subprocess.run(
        [
            "git",
            "for-each-ref",
            "refs/tags",
            "--sort=-creatordate",
            "--format=%(refname:short)\t%(creatordate:iso-strict)\t"
            "%(objectname:short)\t%(*objectname:short)",
        ],
        cwd=Path(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=window_seconds)
    found: list[tuple[str, str, str]] = []
    for line in result.stdout.splitlines():
        tag, when, obj, commit = (line.split("\t") + [""] * 4)[:4]
        if not RELEASE_TAG_RE.fullmatch(tag.removeprefix(PRODUCTION_MARKER_PREFIX)):
            continue
        if datetime.fromisoformat(when) >= cutoff:
            found.append((tag, when, commit or obj))
    return found


def _service_sections(
    service_name: str, environment: str, window_seconds: int, *, run: Runner
) -> list[str]:
    args = {
        "service_name": service_name,
        "environment": environment,
        "window_seconds": window_seconds,
    }
    lines = [f"== Error logs ({service_name}, {environment}, last {window_seconds}s)"]
    logs = _rows(run(error_logs_query(**args)))
    lines += [
        f"{r[0]}  trace={r[1] or '-'}  {r[2] if len(r) > 2 else ''}" for r in logs
    ]
    if not logs:
        lines.append("none")

    lines.append("== Slowest traces")
    traces = _rows(run(slow_traces_query(**args)))
    lines += [
        f"trace={r[0]}  {r[1]} ms  {r[2]}  status={r[3] if len(r) > 3 else ''}"
        for r in traces
    ]
    if not traces:
        lines.append("none")

    lines.append("== 5xx rate")
    counts = _rows(run(status_5xx_query(**args)))
    total, errors = (int(counts[0][0]), int(counts[0][1])) if counts else (0, 0)
    rate = f"{100 * errors / total:.2f}%" if total else "n/a (no requests)"
    lines.append(f"{errors} of {total} root spans: {rate}")
    return lines


def diagnose(
    service: str,
    environment: str,
    window_seconds: int,
    *,
    run: Runner,
    repo_root: str | Path = ".",
    fetch_remote: bool = False,
) -> str:
    """Return telemetry sections per resolved service followed by shared deploys in window."""
    services = resolve_services(service)
    lines: list[str] = []
    for idx, svc in enumerate(services):
        if idx > 0:
            lines.append("")
        lines.extend(_service_sections(svc, environment, window_seconds, run=run))

    lines.append("== Deploys in window (tag, time, commit)")
    deploys = deploys_in_window(
        window_seconds=window_seconds,
        repo_root=repo_root,
        fetch_remote=fetch_remote,
    )
    lines += [f"{tag}  {when}  {commit}" for tag, when, commit in deploys]
    if not deploys:
        lines.append("none")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("service")
    parser.add_argument("--env", required=True, choices=("staging", "production"))
    parser.add_argument("--since", default="30m")
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="fetch remote git tags from origin before listing deploys in window",
    )
    args = parser.parse_args(argv)
    try:
        window = parse_since(args.since)
        print(
            diagnose(
                args.service,
                args.env,
                window,
                run=ssh_runner(),
                fetch_remote=args.fetch,
            )
        )
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"diagnose: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
