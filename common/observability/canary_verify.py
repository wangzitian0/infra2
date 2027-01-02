#!/usr/bin/env python3
"""Canary Todo Multi-Pillar Touch Reality Physical Verification Tool.

Verifies the physical execution state of the Canary Todo Apps across:
  1. SDK Version & Endpoints: /api/health sdk_version and /api/canary/status
  2. Telemetry (Tracking): SigNoz ClickHouse traces and custom metrics, scoped to env
  3. Logs: SigNoz ClickHouse structured logs, scoped to the environment
  4. Monitoring: VPS availability ledger (availability-ledger.json)
  5. LLM Check: /api/todos/summary (with --deep / Staging SSO line)
  6. OpenPanel: UI HTML setGlobalProperties and ClickHouse event roundtrip

Usage:
  python -m tools.canary_verify [--env production|staging] [--json]

The trace and log queries come from `common.observability.signoz_queries`. They
filter on the service, on the environment and on the freshness window.

The monitoring pillar judges the ledger on recent failures (#1223). A deploy
restarts the service, and the ledger counts that failed run for the rest of the
UTC day. The pillar therefore passes with failures only when the last failed run
is older than the window and an ok run is inside it. A ledger without the times
(written before #1223) keeps the old rule: any failure fails the pillar.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from common.core.constants import (
    APP_HEALTH_PATH,
    APP_HEALTHY_STATUS,
    PUBLIC_PROBE_ATTEMPTS,
    PUBLIC_PROBE_PAUSE_SECONDS,
)
from common.deploy.vps_ssh import resolve_ssh_credentials as _resolve_ssh_credentials
from common.deploy.vps_ssh import ssh_cmd as _ssh_cmd
from common.deploy.yaml_text import safe_load_text
from common.observability.signoz_queries import (
    DEFAULT_WINDOW_SECONDS,
    SINCE_PARAM,
    canary_metrics_query,
    gen_ai_metrics_query,
    gen_ai_spans_query,
    logs_query,
    traces_query,
)

SSO_PROTECTED_STATUSES = frozenset({301, 302, 303, 307, 308, 401, 403})
# A timestamp may run ahead of the local clock by this much before it counts as skew.
CLOCK_SKEW_TOLERANCE_SECONDS = 60
# Startup grace after container State.StartedAt to absorb deploy restart probe ticks (#1720, #2306;
# v3.2.131 Staging probe: 70s x-vault + alembic boot + 60s probe interval + 15s probe timeout = 145s).
RESTART_GRACE_SECONDS = 150
# Staging-only clean steady-state soak to clear transient bystander probe ticks (#3347 / #2328-train):
# 5 consecutive clean 60s probe rounds after lastFailAt with fresh probe runner telemetry (<= 180s).
STAGING_RECOVERY_SOAK_SECONDS = 300
STAGING_RECOVERY_MAX_OK_AGE_SECONDS = 180


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class PillarResult:
    ok: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class CanaryRealityReport:
    environment: str
    all_ok: bool
    tracking: PillarResult
    logs: PillarResult
    monitoring: PillarResult
    installed_sdk: str
    expected_sdk: str = ""
    sdk: PillarResult = field(default_factory=lambda: PillarResult(ok=True, summary=""))
    llm: PillarResult = field(default_factory=lambda: PillarResult(ok=True, summary=""))
    openpanel: PillarResult = field(
        default_factory=lambda: PillarResult(
            ok=True, summary="OpenPanel check not sampled"
        )
    )
    #: The remote script stopped in this section, so no pillar has a result of its own.
    remote_stop: str = ""

    def red_pillars(self) -> dict[str, str]:
        """The name and the summary of each red part.

        A name is stable and is part of a page identity. A red dependency of the Canary
        has its own name. A remote script that stopped is one part, not five (#2181, #2280).
        """
        if self.remote_stop:
            detail = self.tracking.summary.splitlines()[-1]
            return {f"remote:{self.remote_stop}": detail}
        pillars = {
            "sdk": self.sdk,
            "tracking": self.tracking,
            "logs": self.logs,
            "monitoring": self.monitoring,
            "llm": self.llm,
            "openpanel": self.openpanel,
        }
        red = {name: item.summary for name, item in pillars.items() if not item.ok}
        status = (self.monitoring.details or {}).get("canary_status") or {}
        dependencies = {
            *(status.get("failed") or ()),
            *(status.get("unconfigured") or ()),
        }
        if "monitoring" in red and dependencies:
            summary = red.pop("monitoring")
            red |= {f"monitoring:{name}": summary for name in sorted(dependencies)}
        return red


def _probe_public_summary_sso(
    domain: str, timeout: float = 5.0
) -> tuple[bool, int | str]:
    """Verify unauthenticated POST /api/todos/summary stays protected by SSO.

    A release with accounts answers 401 itself to a request without a
    session, so that answer proves nothing about SSO.
    """
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(
        f"https://{domain}/api/todos/summary",
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "tools.canary_verify/1.0",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = int(resp.status)
            return code in SSO_PROTECTED_STATUSES, code
    except urllib.error.HTTPError as err:
        if err.code == 401 and _is_the_apps_refusal(err):
            return False, "401 from the app itself, not from SSO"
        return err.code in SSO_PROTECTED_STATUSES, int(err.code)
    except Exception as err:
        return False, str(err)


def _is_the_apps_refusal(err: urllib.error.HTTPError) -> bool:
    """True for the body that the app sends to a request without a session."""
    try:
        body = json.loads(err.read())
    except Exception:  # noqa: BLE001 - no body, or a body of the login wall
        return False
    return isinstance(body, dict) and body.get("detail") == "Unauthorized"


def _public_health_status(domain: str, timeout: float = 5.0) -> int | str:
    """The verdict of the public `GET /api/health` (the route that needs no login).

    200 means HTTP 200 and a JSON body whose `status` is `APP_HEALTHY_STATUS`. Any other
    answer comes back as its reason.
    """
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(
        f"https://{domain}{APP_HEALTH_PATH}",
        headers={"User-Agent": "tools.canary_verify/1.0"},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = int(resp.status)
            if code != 200:
                return code
            try:
                body = json.loads(resp.read().decode())
            except ValueError:
                return "200 with a body that is not JSON"
            status = body.get("status") if isinstance(body, dict) else None
            if status != APP_HEALTHY_STATUS:
                return f"200 with status {status!r}"
            return 200
    except urllib.error.HTTPError as err:
        return int(err.code)
    except Exception as err:
        return str(err)


def _public_edge_status(domain: str, timeout: float = 5.0) -> int | str:
    """The status of `GET /cdn-cgi/trace`: the Cloudflare edge answers it itself, and the
    request never reaches the origin."""
    req = urllib.request.Request(
        f"https://{domain}/cdn-cgi/trace",
        headers={"User-Agent": "tools.canary_verify/1.0"},
    )
    try:
        with urllib.request.build_opener(_NoRedirectHandler()).open(
            req, timeout=timeout
        ) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)
    except Exception as err:
        return str(err)


def probe_public_edge(
    domain: str,
    *,
    attempts: int = PUBLIC_PROBE_ATTEMPTS,
    pause_seconds: float = PUBLIC_PROBE_PAUSE_SECONDS,
    sleep=time.sleep,
) -> tuple[bool, str]:
    """Prove that the Cloudflare edge of the host `domain` answers (#2194). Code outside infra2.

    The edge answers `GET /cdn-cgi/trace` itself, so a broken or hung Canary cannot make
    this check red and stop the deploy that repairs it. Any HTTP status passes; no status
    (DNS, TLS, timeout) fails after `attempts` tries.
    """
    answer: int | str = ""
    for attempt in range(1, attempts + 1):
        answer = _public_edge_status(domain)
        if isinstance(answer, int):
            return (
                True,
                f"{domain}: edge answered {answer} (attempt {attempt} of {attempts})",
            )
        if attempt < attempts:
            sleep(pause_seconds)
    return (
        False,
        f"external: no HTTP answer from the edge of {domain}: {answer}; red after {attempts} attempts",
    )


def probe_public_ingress(
    domain: str,
    *,
    attempts: int = PUBLIC_PROBE_ATTEMPTS,
    pause_seconds: float = PUBLIC_PROBE_PAUSE_SECONDS,
    sleep=time.sleep,
) -> tuple[bool, str]:
    """Prove the result of a deploy on the public SSO host `domain` (#2194).

    Through Cloudflare, `GET /api/health` must answer 200 with a healthy body, and a
    `POST /api/todos/summary` with no login must get an SSO answer. A try that fails is made
    again after `pause_seconds`: on 2026-12-02 a hosted runner got no answer for a few
    minutes, then 302 again.
    """
    detail = ""
    for attempt in range(1, attempts + 1):
        health = _public_health_status(domain)
        sso_ok, sso = _probe_public_summary_sso(domain)
        detail = (
            f"{domain}: GET {APP_HEALTH_PATH} {health}, summary without login {sso}"
        )
        if health == 200 and sso_ok:
            return True, f"{detail} (attempt {attempt} of {attempts})"
        if attempt < attempts:
            sleep(pause_seconds)
    return False, f"{detail}; red after {attempts} attempts"


def _parse_int_tuple(raw: str, expected_len: int) -> list[int]:
    parts = (
        [p.strip() for p in raw.strip().splitlines()[-1].split("\t")]
        if raw.strip()
        else []
    )
    out: list[int] = []
    for idx in range(expected_len):
        val = parts[idx] if idx < len(parts) else "0"
        out.append(int(val) if val.isdigit() else 0)
    return out


def _parse_stream_summary(raw: str) -> dict[str, Any]:
    """Parse SSE output from ``POST /api/todos/summary``."""
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):  # no stream: the probe script printed why
        try:
            said = json.loads(text)
        except ValueError:
            said = None
        if isinstance(said, dict) and said.get("status") == "error":
            return said

    events: list[tuple[str, dict[str, Any]]] = []
    current_event = ""
    data_lines: list[str] = []

    def _flush() -> dict[str, Any] | None:
        nonlocal current_event, data_lines
        if not current_event and not data_lines:
            return None
        payload_text = "\n".join(data_lines).strip()
        if payload_text:
            try:
                payload = json.loads(payload_text)
            except ValueError:
                return {
                    "status": "error",
                    "format": "sse",
                    "error": "invalid SSE data JSON",
                    "raw": text,
                }
            if not isinstance(payload, dict):
                return {
                    "status": "error",
                    "format": "sse",
                    "error": "invalid SSE data JSON",
                    "raw": text,
                }
        else:
            payload = {}
        events.append((current_event or "message", payload))
        current_event = ""
        data_lines = []
        return None

    for line in text.splitlines():
        if not line.strip():
            if (err := _flush()) is not None:
                return err
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            if (err := _flush()) is not None:
                return err
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    if (err := _flush()) is not None:
        return err

    if not events:
        return {"raw": text, "error": "invalid JSON"}

    error_events = [data for name, data in events if name == "error"]
    if error_events:
        return {
            "status": "error",
            "format": "sse",
            "error": error_events[0],
            "raw": text,
        }

    meta_events = [data for name, data in events if name == "meta"]
    delta_texts = [
        str(data.get("text", ""))
        for name, data in events
        if name == "delta" and str(data.get("text", ""))
    ]
    done_events = [data for name, data in events if name == "done"]
    if not meta_events or not delta_texts or not done_events:
        return {
            "status": "incomplete",
            "format": "sse",
            "events": [name for name, _ in events],
            "delta_count": len(delta_texts),
            "raw": text,
        }

    done_data = done_events[-1]
    return {
        "status": "pass",
        "format": "sse",
        "meta": meta_events[0],
        "delta_count": len(delta_texts),
        "text_length": sum(len(chunk) for chunk in delta_texts),
        "input_tokens": int(done_data.get("input_tokens", 0) or 0),
        "output_tokens": int(done_data.get("output_tokens", 0) or 0),
    }


def _evaluate_llm_pillar(
    *,
    sections: dict[str, str],
    domain: str,
    require_llm: bool,
    sso_probe: tuple[bool, int | str] | None = None,
    llm_call: dict[str, Any] | None = None,
) -> PillarResult:
    """Judge the LLM call and its GenAI spans and metrics.

    ``llm_call`` is an earlier passed call (`llm_call_awaiting_evidence`): its answers
    are judged with the spans and metrics that this run read again.
    """
    if sso_probe is not None and not sso_probe[0]:
        return PillarResult(
            ok=False,
            summary=f"Public /api/todos/summary unprotected (status={sso_probe[1]})",
            details={"sso_ok": False, "sso_status": sso_probe[1]},
        )
    if "LLM_SUMMARY" not in sections and llm_call is None:
        if require_llm:
            return PillarResult(
                ok=False,
                summary="LLM summary section missing from verification output",
            )
        return PillarResult(ok=True, summary="LLM summary not sampled")

    sso_ok, sso_detail = (
        sso_probe if sso_probe is not None else _probe_public_summary_sso(domain)
    )

    def _load_json(name: str) -> dict[str, Any]:
        raw = sections.get(name, "").strip()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            return {"raw": raw, "error": "invalid JSON"}
        return (
            parsed
            if isinstance(parsed, dict)
            else {"raw": raw, "error": "non-object JSON"}
        )

    if llm_call is None:
        non_stream = _load_json("LLM_SUMMARY")
        stream_data = _parse_stream_summary(sections.get("LLM_SUMMARY_STREAM", ""))
    else:
        non_stream = dict(llm_call["non_stream"])
        stream_data = dict(llm_call["stream"])
    since_text = sections.get("LLM_SINCE", "").strip()
    invoke_cnt, chat_cnt, aligned_cnt, leak_cnt, cost_cnt = _parse_int_tuple(
        sections.get("GEN_AI_SPANS", ""), 5
    )
    tok_series, dur_series = _parse_int_tuple(sections.get("GEN_AI_METRICS", ""), 2)
    details: dict[str, Any] = {
        "sso_ok": sso_ok,
        "sso_status": sso_detail,
        # The host second before the call: the spans counted start at or after it.
        "since": int(since_text) if since_text.isdigit() else None,
        "non_stream": non_stream,
        "stream": stream_data,
        "spans": {
            "invoke_agent": invoke_cnt,
            "chat": chat_cnt,
            "aligned_attrs": aligned_cnt,
            "content_leaks": leak_cnt,
            "cost_spans": cost_cnt,
        },
        "metrics": {
            "token_usage_series": tok_series,
            "duration_series": dur_series,
        },
    }
    if not sso_ok:
        return PillarResult(
            ok=False,
            summary=f"Public /api/todos/summary unprotected (status={sso_detail})",
            details=details,
        )

    status = non_stream.get("status")
    if status == "unconfigured":
        if require_llm:
            return PillarResult(
                ok=False,
                summary="LLM summary unconfigured (--require-llm set)",
                details=details,
            )
        return PillarResult(
            ok=True,
            summary="LLM summary unconfigured (SSO protected)",
            details=details,
        )

    if status != "pass":
        return PillarResult(
            ok=False,
            summary=f"LLM summary failed: status={status!r}, detail={non_stream.get('detail') or non_stream.get('error') or 'unknown'}",
            details=details,
        )

    # (problem, True when it is evidence of the passed call that is not in yet)
    problems: list[tuple[str, bool]] = []
    if stream_data.get("status") != "pass":
        why = stream_data.get("detail")
        said = f"stream status={stream_data.get('status')!r}"
        problems.append((f"{said}: {why}" if why else said, False))
    if (
        int(stream_data.get("input_tokens", 0) or 0) <= 0
        or int(stream_data.get("output_tokens", 0) or 0) <= 0
    ):
        problems.append(("stream usage tokens missing/zero", False))
    if invoke_cnt < 1 or chat_cnt < 1:
        problems.append(
            (f"GenAI spans missing (invoke={invoke_cnt}, chat={chat_cnt})", True)
        )
    if aligned_cnt < 1:
        problems.append(("GenAI aligned dotted attributes missing", True))
    if leak_cnt > 0:
        problems.append((f"GenAI span privacy leak detected (leaks={leak_cnt})", False))
    if cost_cnt < 1:
        problems.append(("operation.cost missing on GenAI spans", True))
    if tok_series < 1 or dur_series < 1:
        problems.append(
            (
                f"GenAI metrics missing in SigNoz (token={tok_series}, duration={dur_series})",
                True,
            )
        )

    if problems:
        # Run 50265268485: the call of attempt 2 passed, but its cost spans were not
        # in ClickHouse yet. Only missing evidence of a passed call can still come in.
        details["evidence_pending"] = all(late for _, late in problems)
        return PillarResult(
            ok=False,
            summary="; ".join(text for text, _ in problems),
            details=details,
        )
    return PillarResult(
        ok=True,
        summary=(
            f"LLM summary passed (stream ok, spans={chat_cnt}, "
            f"cost_spans={cost_cnt}, metrics ok, SSO protected)"
        ),
        details=details,
    )


def llm_call_awaiting_evidence(pillar: PillarResult) -> dict[str, Any] | None:
    """The passed LLM call of a red LLM pillar whose spans or metrics are not in yet.

    The non-stream and the stream call passed, and only their evidence is missing
    (run 50265268485). ``verify_canary(llm_call=...)`` reads that evidence again and
    makes no new LLM call. Any other red LLM pillar returns None.
    """
    details = pillar.details or {}
    since = details.get("since")
    if pillar.ok or not details.get("evidence_pending") or not isinstance(since, int):
        return None
    return {
        "since": since,
        "non_stream": details["non_stream"],
        "stream": details["stream"],
    }


def _poll_block(var: str, read: str, ready: str, *, after_pass: bool) -> str:
    """Read ``read`` into ``$var``, read again until ``ready`` holds, then print it.

    With ``after_pass``, the reads repeat only when the non-stream call passed.
    """
    loop = (
        f"for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13; do set -- ${var}; {ready} && break; "
        f"sleep 5; {var}=$({read}); done"
    )
    if after_pass:
        loop = (
            f'case "$llm_out" in *\'"status":"pass"\'*|*\'"status": "pass"\'*) '
            f"{loop} ;; esac"
        )
    return f'{var}=$({read}) && {loop} && printf "%s\\n" "${var}" && '


def _container_python(container: str, script: str) -> str:
    """The shell command that runs a Python script in a container."""
    script_b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return (
        f"docker exec {container} python3 -c "
        f"\"import base64; exec(base64.b64decode('{script_b64}').decode())\""
    )


#: Python source for a probe script in the Canary container. A release with accounts
#: answers 401 to a write without a session. The script then registers
#: a throwaway account, signs in and deletes the account at the end. The password is made
#: in the container and is never printed.
_THROWAWAY_ACCOUNT_SOURCE = """
def throwaway_account(base):
    import json, secrets, urllib.parse, urllib.request

    def send(method, path, data, kind, cookie=''):
        headers = {'Content-Type': kind}
        if cookie:
            headers['Cookie'] = cookie
        request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        return urllib.request.urlopen(request, timeout=20)

    email = 'canary-verify-' + secrets.token_hex(8) + '@example.com'
    password = secrets.token_urlsafe(24)
    account = {'email': email, 'password': password, 'display_name': 'canary-verify'}
    send('POST', '/api/users/register', json.dumps(account).encode(), 'application/json').close()
    form = urllib.parse.urlencode({'username': email, 'password': password}).encode()
    with send('POST', '/api/users/login', form, 'application/x-www-form-urlencoded') as answer:
        cookies = answer.headers.get_all('Set-Cookie') or []
    cookie = '; '.join(value.split(';', 1)[0] for value in cookies)

    def delete():
        proof = json.dumps({'password': password}).encode()
        try:
            send('DELETE', '/api/users/me', proof, 'application/json', cookie).close()
        except Exception as exc:
            raise RuntimeError('the probe account was not deleted: ' + str(exc)) from None

    return cookie, delete
"""


def _summary_probe_command(container: str, *, stream: bool, may_register: bool) -> str:
    """Ask the Canary for its summary. With ``may_register``, sign in where it needs that."""
    payload_b64 = base64.b64encode(
        json.dumps({"limit": 5, "stream": stream}).encode("ascii")
    ).decode("ascii")
    script = _THROWAWAY_ACCOUNT_SOURCE + (
        "import base64, json, urllib.error, urllib.request\n"
        "def ask(cookie=''):\n"
        "    headers = {'Content-Type': 'application/json'}\n"
        "    if cookie:\n"
        "        headers['Cookie'] = cookie\n"
        f"    req = urllib.request.Request('http://localhost:8000/api/todos/summary', data=base64.b64decode('{payload_b64}'), headers=headers)\n"
        "    return urllib.request.urlopen(req, timeout=65).read().decode()\n"
        "def signed_in_if_needed():\n"
        "    try:\n"
        "        return ask()\n"
        "    except urllib.error.HTTPError as err:\n"
        f"        if err.code != 401 or not {may_register!r}:\n"
        "            raise\n"
        "    cookie, delete = throwaway_account('http://localhost:8000')\n"
        "    try:\n"
        "        return ask(cookie)\n"
        "    finally:\n"
        "        delete()\n"
        "try:\n"
        "    print(signed_in_if_needed())\n"
        "except urllib.error.HTTPError as err:\n"
        "    print(json.dumps({'status': 'error', 'http_status': err.code, 'detail': err.read().decode(errors='replace')[:300]}))\n"
        "except Exception as err:\n"
        "    print(json.dumps({'status': 'error', 'detail': str(err)}))\n"
    )
    return _container_python(container, script)


def _status_probe_command(container: str) -> str:
    """Print the Canary status. A red status has HTTP 503, and its body names the cause."""
    script = (
        "import json, urllib.error, urllib.request\n"
        "try:\n"
        "    resp = urllib.request.urlopen('http://localhost:8000/api/canary/status')\n"
        "except urllib.error.HTTPError as err:\n"
        "    resp = err\n"
        "print(json.dumps(json.loads(resp.read())))\n"
    )
    return _container_python(container, script)


def _lines_for_environment(lines: tuple[Any, ...], environment: str) -> tuple[Any, ...]:
    """Filter out ``not_yet_in_production`` Canary Apps when checking production."""
    if environment not in ("prod", "production"):
        return lines
    from common.core.registry import service_attrs

    attrs = service_attrs()
    return tuple(
        item
        for item in lines
        if not (
            (meta := attrs.get(item.service)) is not None and meta.not_yet_in_production
        )
    )


def _sdk_version_of_checkout(
    root: Path, slot: str | None = None, *, environment: str = "staging"
) -> str:
    """The Canary SDK of a checkout from ``canary_lines()``."""
    from common.deploy.canary_lines import canary_lines

    try:
        lines = _lines_for_environment(canary_lines(root), environment)
    except ValueError:
        lines = ()
    if not lines:
        return ""
    if slot:
        for item in lines:
            if item.instance == slot:
                return item.version
        return ""
    return lines[0].version


def _sdk_version_at_ref(
    root: Path,
    ref: str,
    runner,
    slot: str | None = None,
    *,
    environment: str = "staging",
) -> tuple[bool, str]:
    """``(found, version)`` of the Canary SDK at ``ref`` via ``canary_lines()``."""
    if not _git_commit_exists(root, ref, runner):
        return False, ""
    from common.deploy.canary_lines import canary_lines

    lines = _lines_for_environment(canary_lines(root, ref=ref), environment)
    if not lines:
        return False, ""
    if slot:
        for item in lines:
            if item.instance == slot:
                return True, item.version
        return False, ""
    return True, lines[0].version


def _git_commit_exists(root: Path, ref: str, runner) -> bool:
    """Return True when ``ref`` resolves to a commit in ``root``."""
    res = runner(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            "--quiet",
            f"{ref}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def _resolve_served_release_ref(
    *,
    environment: str = "production",
    repo_root: Path | None = None,
    runner=subprocess.run,
) -> str:
    """Resolve the release ref currently served by ``environment``."""
    root = repo_root or Path(__file__).resolve().parents[2]
    try:
        from common.deploy.release_markers import (
            PRODUCTION_MARKER_PREFIX,
            newest_release_tag,
            production_marker,
            remote_production_marker,
        )

        if environment == "production":
            remote_ver = remote_production_marker(repo_root=root, runner=runner)
            if remote_ver:
                marker_ref = f"{PRODUCTION_MARKER_PREFIX}{remote_ver}"
                if _git_commit_exists(root, marker_ref, runner):
                    return marker_ref
                fetched = runner(
                    [
                        "git",
                        "-C",
                        str(root),
                        "fetch",
                        "--no-tags",
                        "origin",
                        f"refs/tags/{marker_ref}:refs/tags/{marker_ref}",
                    ],
                    capture_output=True,
                    text=True,
                )
                if fetched.returncode == 0 and _git_commit_exists(
                    root, marker_ref, runner
                ):
                    return marker_ref
                if _git_commit_exists(root, remote_ver, runner):
                    return remote_ver
            return production_marker(repo_root=root, runner=runner)
        return newest_release_tag(repo_root=root, runner=runner)
    except Exception:
        return ""


def _resolve_locked_sdk_version(
    *,
    environment: str = "production",
    repo_root: Path | None = None,
    runner=subprocess.run,
    slot: str | None = None,
) -> str:
    """The SDK version the deployed Canary must run (#1289, infra2-sdk#247).

    It reads the release that the environment serves from ``harness/apps.yaml`` and
    ``harness/repos.yaml`` via ``canary_lines()``.
    """
    root = repo_root or Path(__file__).resolve().parents[2]
    ref = _resolve_served_release_ref(
        environment=environment, repo_root=root, runner=runner
    )
    if ref:
        found, version_str = _sdk_version_at_ref(
            root, ref, runner, slot=slot, environment=environment
        )
        if found and version_str:
            return version_str
    # Production never falls back to the checkout: its pin can be newer than the release
    # that production serves. An empty expected version fails the SDK check.
    if environment == "production":
        return ""
    version_str = _sdk_version_of_checkout(root, slot=slot, environment=environment)
    if version_str:
        return version_str
    try:
        from importlib.metadata import version

        return version("infra2-sdk")
    except Exception:
        return ""


def _as_utc(now: datetime | None) -> datetime:
    """The injected clock, or the real one, as an aware UTC datetime."""
    value = now if now is not None else datetime.now(timezone.utc)
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _evaluate_freshness(
    count: int,
    latest_str: str,
    pillar_name: str,
    max_age_seconds: int = DEFAULT_WINDOW_SECONDS,
    now: datetime | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Fail-closed freshness evaluator for Canary telemetry.

    Validates that:
    1. count > 0
    2. latest_str is non-empty and parses as UTC datetime
    3. age <= max_age_seconds
    4. clock skew is within tolerance (age >= -60s)
    """
    details: dict[str, Any] = {
        "count": count,
        "latest_timestamp": latest_str,
        "max_age_seconds": max_age_seconds,
    }
    if count is None or count <= 0:
        return (
            False,
            f"0 {pillar_name} recorded in the last {max_age_seconds}s",
            details,
        )

    if not latest_str or not str(latest_str).strip():
        return False, f"Missing timestamp for {pillar_name}", details

    raw_ts = str(latest_str).strip()
    clean_ts = raw_ts.split(".")[0]

    try:
        latest = datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except Exception as err:
        details["parse_error"] = str(err)
        return False, f"Malformed timestamp '{raw_ts}': {err}", details

    now_utc = _as_utc(now)

    age_seconds = (now_utc - latest).total_seconds()
    details["age_seconds"] = age_seconds

    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return (
            False,
            f"Clock skew detected for {pillar_name}: timestamp {raw_ts} is {int(-age_seconds)}s in future",
            details,
        )

    if age_seconds > max_age_seconds:
        return (
            False,
            f"Stale {pillar_name}: latest entry was at {raw_ts} (age: {int(age_seconds)}s > {max_age_seconds}s)",
            details,
        )

    fresh_label = f"{int(max(0.0, age_seconds))}s ago"
    return (
        True,
        f"{count} {pillar_name} recorded, latest: {raw_ts} (fresh: {fresh_label})",
        details,
    )


def _ledger_count(value: object) -> int | None:
    """A ledger counter or epoch time: a non-negative integer, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _parse_container_started_at(raw: str | None) -> int | None:
    """Parse Docker State.StartedAt RFC3339 timestamp into UTC epoch seconds (#1720)."""
    if not raw:
        return None
    text = raw.strip()
    if not text or text.startswith("0001-01-01"):
        return None
    # Docker emits up to 9 fractional second digits (e.g. .123456789Z); Python <3.11 or
    # strict ISO parsers expect <=6 digits, so drop sub-second fraction (seconds precision).
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, tail = text.split(".", 1)
        tz_pos = next((i for i, ch in enumerate(tail) if ch in "+-"), len(tail))
        text = head + tail[tz_pos:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _evaluate_ledger_day(
    ledger_day: object,
    now_utc: datetime,
    *,
    last_ok_epoch: int | None,
    window_seconds: int,
) -> tuple[bool, str]:
    """Require the ledger entry to match today's UTC date (or immediate UTC midnight rollover)."""
    expected_day = now_utc.strftime("%Y-%m-%d")
    day_str = str(ledger_day).strip() if isinstance(ledger_day, str) else ""
    if not day_str:
        return False, f"ledger day missing (expected {expected_day})"
    if day_str == expected_day:
        return True, ""
    yesterday = (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")
    if (
        day_str == yesterday
        and now_utc.hour == 0
        and now_utc.minute < 5
        and last_ok_epoch is not None
        and -CLOCK_SKEW_TOLERANCE_SECONDS
        <= (now_utc.timestamp() - last_ok_epoch)
        <= window_seconds
    ):
        return True, ""
    return False, f"stale ledger day {day_str!r} != {expected_day}"


def _evaluate_ledger_signal(
    signal: object,
    now: datetime,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
    container_started_at: int | None = None,
    *,
    ledger_day: object = None,
    allow_steady_recovery: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Fail-closed judgement of one ledger signal (#1223, #1720).

    The signal passes when it has at least one ok run and either:
    1. it has no failed run,
    2. the last failed run is older than the window and the last ok run is inside it,
    3. the last failed run occurred at or before the active container's startup grace
       (`container_started_at + RESTART_GRACE_SECONDS`) and a subsequent ok run is inside
       the window (`lastOkAt > lastFailAt`), or
    4. when ``allow_steady_recovery`` is enabled (Staging only), subsequent clean probes
       have run without interruption for at least ``STAGING_RECOVERY_SOAK_SECONDS`` and
       the latest ok probe is at most ``STAGING_RECOVERY_MAX_OK_AGE_SECONDS`` old.

    `lastFailAt` and `lastOkAt` are the epoch seconds that the probe runner writes
    (`common.observability.local_ledger`). A signal with failures and a missing or
    malformed time fails the check: the ledger then does not say how old they are.
    """
    details: dict[str, Any] = {"window_seconds": window_seconds}
    if container_started_at is not None:
        details["container_started_at"] = container_started_at
    if ledger_day is not None:
        details["ledger_day"] = ledger_day
        last_ok_for_day = (
            _ledger_count(signal.get("lastOkAt")) if isinstance(signal, dict) else None
        )
        day_ok, day_msg = _evaluate_ledger_day(
            ledger_day,
            _as_utc(now),
            last_ok_epoch=last_ok_for_day,
            window_seconds=window_seconds,
        )
        if not day_ok:
            return False, day_msg, details
    if not isinstance(signal, dict):
        return False, "entry missing for the signal today", details
    ok_count = _ledger_count(signal.get("ok"))
    fail_count = _ledger_count(signal.get("fail", 0))
    if ok_count is None or fail_count is None:
        return False, "counters are not non-negative integers", details
    counts = f"ok={ok_count} fail={fail_count}"
    if ok_count == 0:
        return False, f"{counts}: no ok run recorded", details
    if fail_count == 0:
        return True, counts, details

    last_fail = _ledger_count(signal.get("lastFailAt"))
    last_ok = _ledger_count(signal.get("lastOkAt"))
    if last_fail is None or last_ok is None:
        return (
            False,
            f"{counts}: no valid last fail and last ok time to age the failures",
            details,
        )
    now_ts = now.timestamp()
    fail_age = int(now_ts - last_fail)
    ok_age = int(now_ts - last_ok)
    details["last_fail_age_seconds"] = fail_age
    details["last_ok_age_seconds"] = ok_age
    ages = f"last fail {fail_age}s ago, last ok {ok_age}s ago"
    ok_in_window = -CLOCK_SKEW_TOLERANCE_SECONDS <= ok_age <= window_seconds
    if fail_age <= window_seconds:
        is_restart_failure = (
            container_started_at is not None
            and last_fail <= container_started_at + RESTART_GRACE_SECONDS
            and last_ok > last_fail
            and ok_in_window
        )
        if not is_restart_failure:
            clean_soak_seconds = last_ok - last_fail
            steady_recovered = (
                allow_steady_recovery
                and last_ok > last_fail
                and clean_soak_seconds >= STAGING_RECOVERY_SOAK_SECONDS
                and -CLOCK_SKEW_TOLERANCE_SECONDS
                <= ok_age
                <= STAGING_RECOVERY_MAX_OK_AGE_SECONDS
            )
            if steady_recovered:
                details["recovered_steady_state"] = True
                details["clean_soak_seconds"] = clean_soak_seconds
                return (
                    True,
                    f"{counts} ({ages}; recovered after {clean_soak_seconds}s clean probes)",
                    details,
                )
            return (
                False,
                f"{counts}: a run failed within the last {window_seconds}s ({ages})",
                details,
            )
        details["ignored_pre_startup_failure"] = True
        return True, f"{counts} ({ages}; ignored deploy-restart failure)", details
    if not ok_in_window:
        return (
            False,
            f"{counts}: no ok run within the last {window_seconds}s ({ages})",
            details,
        )
    return True, f"{counts} ({ages})", details


def _parse_telemetry_pillar(
    section_text: str,
    pillar_name: str,
    count_key: str,
    max_age_seconds: int,
    environment: str,
    now: datetime | None,
) -> PillarResult:
    out = section_text.strip().split("\t")
    count = int(out[0]) if out and out[0].isdigit() else 0
    latest = out[1] if len(out) > 1 else ""
    ok, summary, details = _evaluate_freshness(
        count, latest, pillar_name=pillar_name, max_age_seconds=max_age_seconds, now=now
    )
    details[count_key] = count
    details["environment"] = environment
    details["window_seconds"] = max_age_seconds
    return PillarResult(ok=ok, summary=summary, details=details)


def _evaluate_canary_metrics_pillar(
    section_text: str,
    max_age_seconds: int,
    now: datetime | None,
) -> tuple[bool, str, dict[str, Any]]:
    raw = section_text.strip()
    if not raw:
        return False, "canary metrics section missing", {}
    parts = [p.strip() for p in raw.splitlines()[-1].split("\t")]
    dur_cnt = int(parts[0]) if len(parts) > 0 and parts[0].isdigit() else 0
    out_cnt = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    latest = parts[2] if len(parts) > 2 else ""
    fresh_ok, fresh_summary, details = _evaluate_freshness(
        dur_cnt + out_cnt,
        latest,
        pillar_name="canary metrics",
        max_age_seconds=max_age_seconds,
        now=now,
    )
    details["duration_samples"] = dur_cnt
    details["outcomes_samples"] = out_cnt
    if dur_cnt < 1 or out_cnt < 1:
        return (
            False,
            f"canary metrics incomplete (duration={dur_cnt}, outcomes={out_cnt})",
            details,
        )
    if not fresh_ok:
        return False, fresh_summary, details
    return True, f"pass ({dur_cnt}+{out_cnt} samples)", details


_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CANARY_TODO_OPENPANEL_TITLE = "__canary_verify_openpanel__"
_OPENPANEL_COMPOSE = Path("platform") / "24.openpanel" / "compose.yaml"
_OPENPANEL_READ_GAP_SECONDS = 2


def _openpanel_event_reads() -> int:
    """The number of count reads, ``_OPENPANEL_READ_GAP_SECONDS`` apart, for one test event.

    The OpenPanel store gets events in one flush each ``BATCH_INTERVAL`` milliseconds (the
    compose file of the OpenPanel stack; measured, #2278), so a row can be one interval late.
    Counted from the first read: one read each gap until one interval is gone, then 2 more
    reads for a late flush.
    """
    path = Path(__file__).resolve().parents[2] / _OPENPANEL_COMPOSE
    compose = safe_load_text(yaml, path.read_text(encoding="utf-8"))
    intervals = {
        str(service["environment"]["BATCH_INTERVAL"])
        for service in (compose.get("services") or {}).values()
        if isinstance(service.get("environment"), dict)
        and "BATCH_INTERVAL" in service["environment"]
    }
    if len(intervals) != 1:
        raise ValueError(
            f"{_OPENPANEL_COMPOSE}: expected one BATCH_INTERVAL, found {sorted(intervals)}"
        )
    flush_seconds = -(-int(intervals.pop()) // 1000)
    return flush_seconds // _OPENPANEL_READ_GAP_SECONDS + 3


def _openpanel_probe_command(
    container: str, *, environment: str, service_name: str
) -> str:
    """Build remote shell block probing Canary HTML injection + OpenPanel ClickHouse."""
    py_script = (
        _THROWAWAY_ACCOUNT_SOURCE
        + f"""import json, os, shlex, urllib.error, urllib.request
out = {{
    "openpanel_disabled": False,
    "html_ok": False,
    "has_set_global": False,
    "has_op1": False,
    "has_client_id": False,
    "has_legacy_init_global": False,
    "has_legacy_args_push": False,
    "todo_post_status": None,
    "todo_delete_status": None,
    "error": "",
}}
try:
    cid = (os.environ.get("OPENPANEL_CLIENT_ID") or "").strip()
    # `docker exec` gets the Compose environment. A value from Vault is only in the file
    # that the entrypoint sources.
    if not cid and os.path.exists("/secrets/.env"):
        with open("/secrets/.env", encoding="utf-8") as env_file:
            for line in env_file:
                key, _, value = line.partition("=")
                if key == "OPENPANEL_CLIENT_ID":
                    cid = "".join(shlex.split(value))
    if not cid:
        out["openpanel_disabled"] = True
    else:
        html = urllib.request.urlopen("http://127.0.0.1:8000/", timeout=10).read().decode("utf-8", "replace")
        out["html_ok"] = True
        out["has_set_global"] = "window.op('setGlobalProperties'" in html or 'window.op("setGlobalProperties"' in html
        out["has_op1"] = "/op1.js" in html
        out["has_client_id"] = cid in html
        out["has_legacy_init_global"] = '"globalProperties"' in html
        out["has_legacy_args_push"] = "push(arguments)" in html
        if {environment == "staging"!r} and out["has_set_global"]:
            base = "http://127.0.0.1:8000"
            headers = {{
                "Content-Type": "application/json",
                "X-Authentik-Username": "canary-verify",
                "X-Authentik-Email": "canary-verify@zitian.party",
            }}

            def create():
                req = urllib.request.Request(
                    base + "/api/todos",
                    data=json.dumps({{"title": {_CANARY_TODO_OPENPANEL_TITLE!r}, "capability": "general"}}).encode(),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    out["todo_post_status"] = int(resp.status)
                    return json.loads(resp.read().decode())

            delete_account = None
            try:
                try:
                    body = create()
                except urllib.error.HTTPError as err:
                    if err.code != 401:
                        raise
                    headers["Cookie"], delete_account = throwaway_account(base)
                    body = create()
                tid = body.get("id")
                if tid is not None:
                    dreq = urllib.request.Request(
                        f"{{base}}/api/todos/{{tid}}", headers=headers, method="DELETE"
                    )
                    with urllib.request.urlopen(dreq, timeout=10) as dresp:
                        out["todo_delete_status"] = int(dresp.status)
            finally:
                if delete_account:
                    delete_account()
except Exception as exc:
    out["error"] = str(exc)
print(json.dumps(out))
"""
    )
    encoded = base64.b64encode(py_script.encode("utf-8")).decode("ascii")
    quoted_service = service_name.replace("'", "''")
    if environment == "staging":
        ch_sql = shlex.quote(
            "SELECT count() FROM openpanel.events "
            "WHERE name = 'canary_todo_created' "
            f"AND properties['service'] = '{quoted_service}' "
            "AND properties['deployment_environment'] = 'staging' "
            "AND created_at >= now() - INTERVAL 3 MINUTE"
        )
        ch_cmd = (
            f"op_ch=0; "
            f'case "$op_json" in *\'"todo_post_status": 201\'*|*\'"todo_post_status":201\'*) '
            f"for _i in {' '.join(map(str, range(1, _openpanel_event_reads() + 1)))}; do "
            f"op_ch=$(docker exec platform-openpanel-ch clickhouse-client --query {ch_sql} 2>/dev/null | tr -dc '0-9'); "
            f'[ "${{op_ch:-0}}" -ge 1 ] 2>/dev/null && break; sleep {_OPENPANEL_READ_GAP_SECONDS}; done ;; esac; '
            f'printf "CH_EVENT_COUNT=%s\\n" "${{op_ch:-0}}"'
        )
    else:
        rt_sql = shlex.quote(
            "SELECT count() FROM openpanel.events "
            "WHERE name = 'infra_observability_roundtrip_canary' "
            "AND properties['deployment_environment'] = 'production' "
            "AND created_at >= now() - INTERVAL 15 MINUTE"
        )
        ch_cmd = (
            f'case "$op_json" in *\'"openpanel_disabled": true\'*|*\'"openpanel_disabled":true\'*) '
            f'printf "CH_ROUNDTRIP_COUNT=0\\n" ;; *) '
            f"op_rt=$(docker exec platform-openpanel-ch clickhouse-client --query {rt_sql} 2>/dev/null | tr -dc '0-9'); "
            f'printf "CH_ROUNDTRIP_COUNT=%s\\n" "${{op_rt:-0}}" ;; esac'
        )
    return (
        f'op_json=$(docker exec {container} python3 -c "import base64; exec(base64.b64decode(\'{encoded}\').decode())" 2>&1 || printf \'{{"error":"exec failed"}}\'); '
        f'printf "%s\\n" "$op_json"; '
        f"{ch_cmd}"
    )


def _evaluate_openpanel_pillar(
    *,
    sections: dict[str, str],
    installed_sdk: str = "",
    environment: str,
    client_id: str | None = None,
) -> PillarResult:
    del installed_sdk
    raw = sections.get("OPENPANEL", "").strip()
    if not raw:
        return PillarResult(ok=False, summary="OpenPanel probe output missing")

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    data: dict[str, Any] = {}
    ch_event_count = 0
    ch_roundtrip_count = 0
    for line in lines:
        if line.startswith("CH_EVENT_COUNT="):
            ch_event_count = int(line.split("=", 1)[1] or "0")
        elif line.startswith("CH_ROUNDTRIP_COUNT="):
            ch_roundtrip_count = int(line.split("=", 1)[1] or "0")
        elif line.startswith("{"):
            try:
                loaded = json.loads(line)
                if isinstance(loaded, dict):
                    data = loaded
            except ValueError:
                pass

    details = {
        **data,
        "ch_event_count": ch_event_count,
        "ch_roundtrip_count": ch_roundtrip_count,
    }
    if not data:
        return PillarResult(
            ok=False,
            summary="OpenPanel probe returned invalid JSON",
            details=details,
        )
    if (
        not client_id
        and data.get("openpanel_disabled") is True
        and not data.get("error")
    ):
        return PillarResult(
            ok=True,
            summary="OpenPanel disabled (empty client_id)",
            details=details,
        )
    problems: list[str] = []
    if data.get("error"):
        problems.append(str(data["error"]))
    if data.get("html_ok") is not True:
        problems.append("UI HTML fetch failed")
    if data.get("has_client_id") is not True:
        problems.append("OPENPANEL_CLIENT_ID missing from UI HTML")
    if data.get("has_op1") is not True:
        problems.append("op1.js tag missing from UI HTML")
    if data.get("has_set_global") is not True:
        problems.append("setGlobalProperties missing from UI HTML")
    if data.get("has_legacy_init_global") is True:
        problems.append("legacy globalProperties in init detected")
    if data.get("has_legacy_args_push") is True:
        problems.append("legacy push(arguments) queue stub detected")
    if environment == "staging":
        if data.get("todo_post_status") != 201:
            problems.append(f"todo POST status={data.get('todo_post_status')}")
        if data.get("todo_delete_status") != 200:
            problems.append(f"todo DELETE status={data.get('todo_delete_status')}")
        if ch_event_count < 1:
            problems.append("0 canary_todo_created events in openpanel.events")
    else:
        if ch_roundtrip_count < 1:
            problems.append(
                "0 infra_observability_roundtrip_canary events in openpanel.events"
            )

    if problems:
        return PillarResult(ok=False, summary="; ".join(problems), details=details)
    if environment == "staging":
        return PillarResult(
            ok=True,
            summary=f"OpenPanel HTML setGlobalProperties ok, ClickHouse canary_todo_created={ch_event_count}",
            details=details,
        )
    return PillarResult(
        ok=True,
        summary=f"OpenPanel HTML setGlobalProperties ok, roundtrip_events={ch_roundtrip_count}",
        details=details,
    )


def _evaluate_platform_deps(
    canary_status: dict[str, Any], *, require_platform_deps: bool
) -> tuple[bool, str]:
    unconfigured = canary_status.get("unconfigured") or []
    failed = canary_status.get("failed") or []
    if canary_status.get("ok") is not True or len(failed) > 0:
        return False, "fail"
    if not require_platform_deps:
        return True, "pass"
    if unconfigured:
        return False, f"unconfigured={unconfigured!r}"
    checks = canary_status.get("checks")
    if not isinstance(checks, dict):
        return False, "checks missing"
    gating = canary_status.get("gating") or ("postgres", "redis", "s3")
    for dep in gating:
        entry = checks.get(dep)
        if not isinstance(entry, dict) or entry.get("status") != "pass":
            return False, f"gating {dep} not pass"
    for dep in canary_status.get("informational") or ():
        entry = checks.get(dep)
        status = entry.get("status") if isinstance(entry, dict) else None
        if status != "pass":
            return False, f"informational {dep} {status or 'missing'}"
    return True, "pass"


def _format_line_runtime_target(
    line: Any, environment: str
) -> tuple[str, str, str, str, str, str]:
    return (
        line.container(environment),
        line.telemetry_service,
        line.host(environment),
        f"{environment}:{line.signal}",
        f"{line.instance}_app",
        line.instance,
    )


def _select_line(lines: tuple[Any, ...], slot: str | None) -> Any:
    """The Canary line named ``slot``, else the line of the newest SDK (#2239)."""
    from common.deploy.canary_lines import version_key

    if slot:
        selected = next((item for item in lines if item.instance == slot), None)
    else:
        selected = max(lines, key=lambda item: version_key(item.version), default=None)
    if selected is None:
        raise ValueError(f"Unknown canary slot: {slot!r}")
    return selected


def _slot_runtime_target(
    environment: str,
    slot: str | None,
    repo_root: Path | None,
    *,
    release_ref: str | None = None,
) -> tuple[str, str, str, str, str, str]:
    """Return ``(container, telemetry_service_name, domain, signal_id, pg_role, pg_db)``."""
    root = repo_root or Path(__file__).resolve().parents[2]
    from common.deploy.canary_lines import canary_lines

    if release_ref:
        if not _git_commit_exists(root, release_ref, subprocess.run):
            raise ValueError(f"Cannot resolve canary release_ref {release_ref!r}")
        lines = _lines_for_environment(canary_lines(root, ref=release_ref), environment)
    else:
        lines = _lines_for_environment(canary_lines(root), environment)
    return _format_line_runtime_target(_select_line(lines, slot), environment)


def verify_canary(
    environment: str = "production",
    expected_sdk: str | None = None,
    check_sdk: bool = True,
    max_age_seconds: int = DEFAULT_WINDOW_SECONDS,
    now: datetime | None = None,
    repo_root: Path | None = None,
    require_llm: bool = False,
    require_platform_deps: bool = False,
    expected_version: str | None = None,
    expected_digest: str | None = None,
    slot: str | None = None,
    release_ref: str | None = None,
    llm_call: dict[str, Any] | None = None,
) -> CanaryRealityReport:
    """Verify the Canary of one environment and slot.

    With ``require_llm``, ``llm_call`` (from `llm_call_awaiting_evidence`) reads the
    GenAI spans and metrics of that earlier passed call again instead of a new call.
    """
    root = repo_root or Path(__file__).resolve().parents[2]
    effective_ref = (
        release_ref.strip()
        if isinstance(release_ref, str) and release_ref.strip()
        else None
    )
    if expected_sdk is None:
        if effective_ref is not None:
            found_sdk, ref_sdk = _sdk_version_at_ref(
                root, effective_ref, subprocess.run, slot=slot, environment=environment
            )
            if not found_sdk or not ref_sdk:
                raise ValueError(
                    f"Cannot resolve Canary SDK version at release_ref {effective_ref!r}"
                )
            expected_sdk = ref_sdk
        else:
            expected_sdk = _resolve_locked_sdk_version(
                environment=environment, repo_root=repo_root, slot=slot
            )

    host, user, key_path, port = _resolve_ssh_credentials()
    suffix = "" if environment == "production" else "-staging"
    container, telem_service, domain, signal_id, _, _ = _slot_runtime_target(
        environment, slot, repo_root, release_ref=effective_ref
    )
    ledger_path = (
        f"/var/lib/infra2-availability-ledger{suffix}/availability-ledger.json"
    )

    # 1. Public Health Check. It runs before the ClickHouse SQL: a green check gives the
    # observed `service.version` that scopes the telemetry queries.
    health_ok = False
    health_data: dict[str, Any] = {}
    # The summary names why the check is red: the train records only the summary (#2218).
    health_reason = ""
    try:
        req = urllib.request.Request(
            f"https://{domain}{APP_HEALTH_PATH}",
            headers={"User-Agent": "tools.canary_verify/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                parsed = json.loads(resp.read().decode())
                from common.deploy.canary_lines import canary_health_problem

                health_reason = canary_health_problem(parsed)
                health_ok = not health_reason
                # A body that is not a JSON object stays a red reason, not a crash.
                health_data = parsed if isinstance(parsed, dict) else {"body": parsed}
            else:
                health_reason = f"HTTP {resp.status}"
    except urllib.error.HTTPError as err:
        health_data = {"error": str(err)}
        health_reason = f"HTTP {err.code}"
    except Exception as err:
        health_data = {"error": str(err)}
        health_reason = f"{type(err).__name__}: {err}"[:160]

    observed_version = health_data.get("version")
    observed_git_sha = health_data.get("git_sha")
    if expected_version and health_ok:
        want = expected_version.strip()
        ver_matches = (
            isinstance(observed_version, str) and observed_version.strip() == want
        )
        sha_matches = (
            isinstance(observed_git_sha, str) and observed_git_sha.strip() == want
        )
        if not (ver_matches or sha_matches):
            health_ok = False
            health_reason = (
                f"version {observed_version!r} and git_sha {observed_git_sha!r} "
                f"are not {want!r}"
            )

    observed_digest = health_data.get("image_digest")
    if expected_digest and health_ok:
        want_digest = expected_digest.strip()
        observed_clean = (
            observed_digest.strip() if isinstance(observed_digest, str) else ""
        )
        if observed_clean != want_digest:
            health_ok = False
            health_reason = f"image_digest {observed_digest!r} is not {want_digest!r}"

    # Without an observed version, the first safe fallback scopes the queries. The slot of
    # `expected_sdk` writes `v<version>`; the commit SHA that the train gives as
    # `expected_version` is on no Canary metric or GenAI span (#2218).
    observed = observed_version.strip() if isinstance(observed_version, str) else ""
    candidates = ([observed] if health_ok and observed != "unknown" else []) + [
        f"v{expected_sdk}" if expected_sdk else "",
        (expected_version or "").strip(),
    ]
    telemetry_version: str | None = next(
        (c for c in candidates if c and _SAFE_VERSION_RE.fullmatch(c)), None
    )

    # The same environment, version and window scope the ClickHouse telemetry queries.
    # shlex.quote protects the SQL at the remote shell boundary.
    traces_sql = shlex.quote(
        traces_query(
            service_name=telem_service,
            environment=environment,
            window_seconds=max_age_seconds,
            version=telemetry_version,
        )
    )
    logs_sql = shlex.quote(
        logs_query(
            service_name=telem_service,
            environment=environment,
            window_seconds=max_age_seconds,
            version=telemetry_version,
        )
    )
    canary_metrics_sql = shlex.quote(
        canary_metrics_query(
            service_name=telem_service,
            environment=environment,
            window_seconds=max_age_seconds,
            version=telemetry_version,
        )
    )
    gen_ai_spans_sql = shlex.quote(
        gen_ai_spans_query(
            service_name=telem_service,
            environment=environment,
            window_seconds=max_age_seconds,
            version=telemetry_version,
            since_param=True,
        )
    )
    gen_ai_metrics_sql = shlex.quote(
        gen_ai_metrics_query(
            service_name=telem_service,
            environment=environment,
            window_seconds=max_age_seconds,
            version=telemetry_version,
        )
    )

    # 2. In-container Canary Status & ClickHouse Telemetry via SSH.
    # Run the zero-token public SSO pre-probe before any paid in-container LLM call (#2428).
    sso_probe: tuple[bool, int | str] | None = None
    if require_llm:
        sso_probe = _probe_public_summary_sso(domain)
    llm_block = ""
    if require_llm and (sso_probe is None or sso_probe[0]):
        if llm_call is None:
            # The span read counts only spans that start at or after the host second
            # before this call. Run 50265268485: the two error spans of the 429 call of
            # attempt 1 held invoke and chat, so the poll of attempt 2 stopped before
            # the cost spans of its own passed call were in.
            llm_non_stream_cmd = _summary_probe_command(
                container, stream=False, may_register=environment == "staging"
            )
            llm_stream_cmd = _summary_probe_command(
                container, stream=True, may_register=environment == "staging"
            )
            call_block = (
                f'echo "=== LLM_SINCE ===" && llm_since=$(date +%s) && '
                f'printf "%s\\n" "$llm_since" && '
                f'echo "=== LLM_SUMMARY ===" && '
                f"llm_out=$({llm_non_stream_cmd}) && "
                f'printf "%s\\n" "$llm_out" && '
                f'echo "=== LLM_SUMMARY_STREAM ===" && '
                f"{llm_stream_cmd} && "
            )
        else:
            # Read the evidence of the earlier passed call again: no new LLM call.
            call_block = (
                f'echo "=== LLM_SINCE ===" && llm_since={int(llm_call["since"])} && '
                f'printf "%s\\n" "$llm_since" && '
            )
        spans_read = (
            "docker exec platform-clickhouse clickhouse-client "
            f'--param_{SINCE_PARAM}="$llm_since" --query {gen_ai_spans_sql}'
        )
        metrics_read = f"docker exec platform-clickhouse clickhouse-client --query {gen_ai_metrics_sql}"
        two_counts = (
            '[ "${1:-0}" -ge 1 ] 2>/dev/null && [ "${2:-0}" -ge 1 ] 2>/dev/null'
        )
        llm_block = (
            call_block
            + 'echo "=== GEN_AI_SPANS ===" && '
            # Invoke, chat and cost spans of this one call (columns 1, 2 and 5).
            + _poll_block(
                "gen_ai_spans_out",
                spans_read,
                f'{two_counts} && [ "${{5:-0}}" -ge 1 ] 2>/dev/null',
                after_pass=llm_call is None,
            )
            + 'echo "=== GEN_AI_METRICS ===" && '
            + _poll_block(
                "gen_ai_metrics_out",
                metrics_read,
                two_counts,
                after_pass=llm_call is None,
            )
        )
    remote_script = (
        f'echo "=== STATUS ===" && '
        f"{_status_probe_command(container)} && "
        f'echo "=== TRACES ===" && '
        f"docker exec platform-clickhouse clickhouse-client --query {traces_sql} && "
        f'echo "=== LOGS ===" && '
        f"docker exec platform-clickhouse clickhouse-client --query {logs_sql} && "
        f'echo "=== LEDGER ===" && '
        f'jq -c ".days | to_entries | sort_by(.key) | last | {{day: .key, runs: .value.runs, signal: .value.signals[\\"{signal_id}\\"]}}" {ledger_path} && '
        f'echo "=== CANARY_METRICS ===" && '
        f"docker exec platform-clickhouse clickhouse-client --query {canary_metrics_sql} && "
        f'echo "=== CONTAINER_STARTED_AT ===" && '
        f"docker inspect -f '{{{{.State.StartedAt}}}}' {container} && "
        f"{llm_block}"
        f'echo "=== OPENPANEL ===" && '
        f"({_openpanel_probe_command(container, environment=environment, service_name=telem_service)})"
    )

    code, stdout, stderr = _ssh_cmd(remote_script, host, user, key_path, port)
    if code != 0:
        err_detail = stderr.strip() or stdout.strip()[-200:] or f"exit {code}"
        section = re.findall(r"^=== (\w+) ===$", stdout, re.MULTILINE)[-1:]
        fail = PillarResult(ok=False, summary=f"SSH execution failed: {err_detail}")
        return CanaryRealityReport(
            environment=environment,
            all_ok=False,
            tracking=fail,
            logs=fail,
            monitoring=fail,
            installed_sdk="unknown",
            expected_sdk=expected_sdk or "",
            sdk=fail,
            llm=fail,
            openpanel=fail,
            remote_stop=section[0] if section else "SSH",
        )

    sections: dict[str, str] = {}
    current_sec = ""
    for line in stdout.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            current_sec = line.strip("= ")
            sections[current_sec] = ""
        elif current_sec:
            sections[current_sec] = (sections[current_sec] + "\n" + line).strip()

    # Parse Status & Checks
    canary_status: dict[str, Any] = {}
    gating_ok = False
    gating_detail = "fail"
    try:
        parsed_status = json.loads(sections.get("STATUS", "{}"))
        if isinstance(parsed_status, dict):
            canary_status = parsed_status
            gating_ok, gating_detail = _evaluate_platform_deps(
                canary_status, require_platform_deps=require_platform_deps
            )
    except Exception:
        pass

    raw_sdk = health_data.get("sdk_version")
    installed_sdk = (
        raw_sdk.strip() if isinstance(raw_sdk, str) and raw_sdk.strip() else "unknown"
    )
    tracking_pillar = _parse_telemetry_pillar(
        sections.get("TRACES", ""),
        "spans",
        "span_count",
        max_age_seconds,
        environment,
        now,
    )
    logs_pillar = _parse_telemetry_pillar(
        sections.get("LOGS", ""),
        "log entries",
        "log_count",
        max_age_seconds,
        environment,
        now,
    )
    metrics_ok, metrics_summary, metrics_details = _evaluate_canary_metrics_pillar(
        sections.get("CANARY_METRICS", ""),
        max_age_seconds,
        now,
    )

    # Parse Monitoring (Ledger)
    ledger_data: dict[str, Any] = {}
    try:
        parsed_ledger = json.loads(sections.get("LEDGER", "{}"))
        if isinstance(parsed_ledger, dict):
            ledger_data = parsed_ledger
    except ValueError:
        pass
    container_started_at = _parse_container_started_at(
        sections.get("CONTAINER_STARTED_AT")
    )
    ledger_ok, ledger_summary, ledger_check = _evaluate_ledger_signal(
        ledger_data.get("signal"),
        _as_utc(now),
        window_seconds=max_age_seconds,
        container_started_at=container_started_at,
        ledger_day=ledger_data.get("day", ""),
        allow_steady_recovery=environment == "staging",
    )
    monitoring_ok = ledger_ok and gating_ok and health_ok and metrics_ok

    monitoring_pillar = PillarResult(
        ok=monitoring_ok,
        summary=(
            f"Ledger {ledger_summary}, "
            f"public_health={'pass' if health_ok else f'fail ({health_reason})'}, "
            f"internal_status={gating_detail}, "
            f"metrics={'pass' if metrics_ok else metrics_summary}"
        ),
        details={
            "ledger": ledger_data,
            "ledger_check": ledger_check,
            "health": health_data,
            "health_reason": health_reason,
            "canary_status": canary_status,
            "canary_metrics": metrics_details,
        },
    )

    # Parse SDK Version against locked requirement
    # Fail closed: without an expected version (no Canary pin found for the served
    # release) the check has nothing to compare and does not pass.
    sdk_ok = True
    if check_sdk:
        sdk_ok = bool(expected_sdk) and installed_sdk == expected_sdk
    if sdk_ok:
        sdk_summary = (
            f"Installed SDK {installed_sdk} matches locked release {expected_sdk}"
        )
    elif not expected_sdk:
        sdk_summary = (
            "Expected SDK unknown: no Canary image pin found for the served release"
        )
    else:
        sdk_summary = f"Installed SDK {installed_sdk} does not match locked release {expected_sdk}"
    sdk_pillar = PillarResult(
        ok=sdk_ok,
        summary=sdk_summary,
        details={"installed_sdk": installed_sdk, "expected_sdk": expected_sdk},
    )

    llm_pillar = _evaluate_llm_pillar(
        sections=sections,
        domain=domain,
        require_llm=require_llm,
        sso_probe=sso_probe,
        llm_call=llm_call if require_llm else None,
    )
    from common.observability.openpanel import openpanel_env

    openpanel_app = container.removesuffix("-app-staging").removesuffix("-app")
    openpanel_pillar = _evaluate_openpanel_pillar(
        sections=sections,
        installed_sdk=installed_sdk,
        environment=environment,
        client_id=openpanel_env(environment, app=openpanel_app).get(
            "OPENPANEL_CLIENT_ID", ""
        ),
    )

    all_ok = (
        tracking_pillar.ok
        and logs_pillar.ok
        and monitoring_pillar.ok
        and sdk_pillar.ok
        and llm_pillar.ok
        and openpanel_pillar.ok
    )

    return CanaryRealityReport(
        environment=environment,
        all_ok=all_ok,
        tracking=tracking_pillar,
        logs=logs_pillar,
        monitoring=monitoring_pillar,
        installed_sdk=installed_sdk,
        expected_sdk=expected_sdk or "",
        sdk=sdk_pillar,
        llm=llm_pillar,
        openpanel=openpanel_pillar,
    )


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {raw!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be greater than 0: {raw!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env", choices=("production", "staging"), default="production"
    )
    parser.add_argument(
        "--expected-sdk",
        default=None,
        help="Override the expected SDK version (default: the Canary image pin of the served release)",
    )
    parser.add_argument(
        "--skip-sdk-check",
        action="store_true",
        help="Do not fail verification on SDK version mismatch",
    )
    parser.add_argument(
        "--max-age-seconds",
        type=_positive_int,
        default=DEFAULT_WINDOW_SECONDS,
        help=(
            "Query window and maximum age of the latest traces and logs, in "
            f"seconds (default: {DEFAULT_WINDOW_SECONDS})"
        ),
    )
    parser.add_argument(
        "--slot",
        default=None,
        help="Canary App id (e.g. todo_v4_18; default: the Canary of the newest SDK line)",
    )
    parser.add_argument(
        "--all-slots",
        action="store_true",
        help="Verify the newest line with full flags and each other slot with non-LLM fast checks",
    )
    parser.add_argument(
        "--require-llm",
        "--deep",
        dest="require_llm",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Run metered LLM and SSE stream checks (--deep; default: false fast gate)",
    )
    parser.add_argument(
        "--require-platform-deps",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Fail verification if any gating dependency is unconfigured or not passing",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help=f"The version or git_sha that {APP_HEALTH_PATH} must report",
    )
    parser.add_argument(
        "--expected-digest",
        default=None,
        help=f"The image_digest that {APP_HEALTH_PATH} must report when exposed",
    )
    parser.add_argument(
        "--release-ref",
        default=None,
        help="Git ref whose harness/apps.yaml and harness/repos.yaml define expected Canary lines",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.all_slots and args.expected_sdk is not None:
        parser.error("--expected-sdk cannot be combined with --all-slots")

    def _emit_report(rep: CanaryRealityReport) -> None:
        if args.json:
            print(json.dumps(asdict(rep), indent=2))
            return
        print(f"=== Canary Todo Reality Verification [{rep.environment}] ===")
        print(f"Overall Status: {'PASS' if rep.all_ok else 'FAIL'}")
        print(
            f"Installed SDK:  {rep.installed_sdk} (expected: {rep.expected_sdk or 'any'})"
        )
        print(f"1. SDK:         {'[OK]' if rep.sdk.ok else '[FAIL]'} {rep.sdk.summary}")
        print(
            f"2. Tracking:    {'[OK]' if rep.tracking.ok else '[FAIL]'} {rep.tracking.summary}"
        )
        print(
            f"3. Logs:        {'[OK]' if rep.logs.ok else '[FAIL]'} {rep.logs.summary}"
        )
        print(
            f"4. Monitoring:  {'[OK]' if rep.monitoring.ok else '[FAIL]'} {rep.monitoring.summary}"
        )
        print(f"5. LLM:         {'[OK]' if rep.llm.ok else '[FAIL]'} {rep.llm.summary}")
        print(
            f"6. OpenPanel:   {'[OK]' if rep.openpanel.ok else '[FAIL]'} {rep.openpanel.summary}"
        )

    effective_cli_ref = (
        args.release_ref.strip()
        if isinstance(args.release_ref, str) and args.release_ref.strip()
        else None
    )
    if effective_cli_ref is None and args.env == "production":
        effective_cli_ref = (
            _resolve_served_release_ref(environment="production") or None
        )
        if effective_cli_ref is None:
            print(
                "ERROR: cannot resolve served production release marker",
                file=sys.stderr,
            )
            return 1

    try:
        report = verify_canary(
            args.env,
            expected_sdk=args.expected_sdk,
            check_sdk=not args.skip_sdk_check,
            max_age_seconds=args.max_age_seconds,
            require_llm=args.require_llm,
            require_platform_deps=args.require_platform_deps,
            expected_version=args.expected_version,
            expected_digest=args.expected_digest,
            slot=args.slot,
            release_ref=effective_cli_ref,
        )
        all_passed = report.all_ok
        reports = [report]
        labels = [args.slot or "newest"]

        if args.all_slots and args.slot is None:
            from common.deploy.canary_lines import canary_lines

            root = Path(__file__).resolve().parents[2]
            if effective_cli_ref is not None:
                if not _git_commit_exists(root, effective_cli_ref, subprocess.run):
                    print(
                        f"ERROR: cannot resolve release_ref {effective_cli_ref!r}",
                        file=sys.stderr,
                    )
                    return 1
                lines = _lines_for_environment(
                    canary_lines(root, ref=effective_cli_ref), args.env
                )
            else:
                lines = _lines_for_environment(canary_lines(root), args.env)

            default_line = _select_line(lines, None).instance
            for item in lines:
                if item.instance == default_line:
                    labels[0] = item.instance
                    continue
                slot_report = verify_canary(
                    args.env,
                    expected_sdk=None,
                    check_sdk=not args.skip_sdk_check,
                    max_age_seconds=args.max_age_seconds,
                    require_llm=False,
                    require_platform_deps=args.require_platform_deps,
                    expected_version=args.expected_version,
                    expected_digest=args.expected_digest,
                    slot=item.instance,
                    release_ref=effective_cli_ref,
                )
                reports.append(slot_report)
                labels.append(item.instance)
                all_passed = all_passed and slot_report.all_ok
    except ValueError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    from common.deploy.deploy_guard_audit import write_findings

    write_findings(
        {
            f"{label}:{name}": summary
            for label, rep in zip(labels, reports, strict=True)
            for name, summary in rep.red_pillars().items()
        }
    )
    if args.json and len(reports) > 1:
        print(json.dumps([asdict(r) for r in reports], indent=2))
    else:
        for rep in reports:
            _emit_report(rep)

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
