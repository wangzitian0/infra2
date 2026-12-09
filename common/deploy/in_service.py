"""Is the stack in service after a deploy Dokploy reports done? (#629, #691, #698)

Dokploy's record reaching ``done`` proves ``docker compose up`` returned, not that the
services are up: ``truealpha/postgres`` reported a green deploy that created no container
(#691), and ``finance_report`` v0.1.50 left ``finance_report-frontend`` in ``Created``
for thirteen minutes because its dependency never became healthy (#698). This module is
the pure half of that check — what to expect from a compose file and what a ``docker ps``
listing says about it — so the verdict can be tested without a host.
"""

from __future__ import annotations

from common.deploy.yaml_text import safe_load_text

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

import yaml

DOCKER_PS_FORMAT = '{{.Label "com.docker.compose.service"}}\t{{.State}}\t{{.Status}}'

_HEALTH = re.compile(r"\((healthy|unhealthy|health: starting)\)")


@dataclass(frozen=True)
class ContainerObservation:
    service: str
    state: str  # docker's State: running, created, exited, restarting, paused, dead
    status: str  # docker's Status line: "Up 4 days (healthy)", "Created", ...

    @property
    def health(self) -> str | None:
        match = _HEALTH.search(self.status)
        return match.group(1) if match else None


@dataclass(frozen=True)
class InServiceVerdict:
    ok: bool
    settling: bool  # not ok yet, but every shortfall is a health check still starting
    message: str


def expected_running_services(compose_content: str) -> tuple[str, ...]:
    """The services a compose file expects to stay up: the ones with a healthcheck.

    Every long-running service in this repo declares one; the one-shots (authentik
    ``token-init``, clickhouse ``init-clickhouse``, signoz ``schema-migrator``) do not
    and exit by design, so the compose file itself says which containers must be found
    running.
    """
    doc = safe_load_text(yaml, compose_content) or {}
    services = doc.get("services") or {}
    return tuple(
        sorted(
            name
            for name, spec in services.items()
            if isinstance(spec, dict) and spec.get("healthcheck")
        )
    )


def parse_docker_ps(output: str) -> dict[str, ContainerObservation]:
    """One observation per compose service from ``docker ps -a --format DOCKER_PS_FORMAT``.

    ``docker ps`` lists newest first; the first line per service is the container the
    deploy just created, and a leftover from an earlier generation does not shadow it.
    """
    observed: dict[str, ContainerObservation] = {}
    for line in output.splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 3 or not parts[0]:
            continue
        service, state, status = (part.strip() for part in parts)
        observed.setdefault(service, ContainerObservation(service, state, status))
    return observed


def in_service_verdict(
    expected: tuple[str, ...], observed: dict[str, ContainerObservation]
) -> InServiceVerdict:
    """Every expected service has a running container whose health is not failing.

    ``settling`` is true only when the sole shortfall is ``health: starting`` — the
    caller may wait for that; a missing, ``Created``, exited, restarting or unhealthy
    container is a verdict, not a delay.
    """
    missing: list[str] = []
    down: list[str] = []
    created: list[str] = []
    starting: list[str] = []
    for name in expected:
        found = observed.get(name)
        if found is None:
            missing.append(name)
        elif found.state == "created":
            # #942: A container in "Created" state during initial deploy startup is
            # converging (waiting on docker engine to exec or dependency to start),
            # provided no peer container is explicitly unhealthy/down.
            created.append(f"{name} is created ({found.status})")
        elif found.state != "running":
            down.append(f"{name} is {found.state} ({found.status})")
        elif found.health == "unhealthy":
            down.append(f"{name} is unhealthy ({found.status})")
        elif found.health == "health: starting":
            starting.append(name)
    if not missing and not down and not created and not starting:
        return InServiceVerdict(
            True, False, f"{len(expected)} service(s) running and healthy"
        )
    parts: list[str] = []
    if missing:
        parts.append(f"no container for {', '.join(missing)}")
    if down:
        parts.append("; ".join(down))
    if created:
        parts.append("; ".join(created))
    if starting:
        parts.append(f"health still starting for {', '.join(starting)}")
    settling = not missing and not down and bool(starting or created)
    return InServiceVerdict(False, settling, "; ".join(parts))


_ENV_SUFFIX_REF = re.compile(r"\$\{ENV_SUFFIX(?::-[^}]*)?\}")


def container_names(compose_content: str, env_suffix: str) -> dict[str, str]:
    """service -> container name for every compose service that declares a
    ``container_name``, with ``${ENV_SUFFIX}`` resolved for this environment.

    Every service in this repo declares a fixed ``container_name``, so this is how a
    compose service key becomes the name ``docker`` knows it by in a given environment.
    """
    doc = safe_load_text(yaml, compose_content) or {}
    services = doc.get("services") or {}
    names: dict[str, str] = {}
    for service, spec in services.items():
        raw = str(spec.get("container_name") or "") if isinstance(spec, dict) else ""
        if raw:
            names[service] = _ENV_SUFFIX_REF.sub(lambda _ref: env_suffix, raw)
    return names


def expected_running_containers(
    compose_content: str, env_suffix: str
) -> dict[str, str]:
    """service -> container name for every service expected running, with the compose's
    ``${ENV_SUFFIX}`` resolved for this environment.

    The promote tier watches the stack through Dokploy's ``docker.getContainers``, which
    reports container names rather than compose labels.
    """
    names = container_names(compose_content, env_suffix)
    return {
        service: names[service]
        for service in expected_running_services(compose_content)
        if service in names
    }


def observe_containers(
    expected: dict[str, str], containers: Iterable[dict]
) -> dict[str, ContainerObservation]:
    """Observations keyed by service from a ``docker.getContainers`` listing
    (``{"name", "state", "status"}`` per container). A container Dokploy does not list
    (stopped, ``Created``) is simply absent, which the verdict reports as missing."""
    by_name = {}
    for container in containers:
        name = str(container.get("name") or "")
        if name:
            by_name.setdefault(name, container)
    observed: dict[str, ContainerObservation] = {}
    for service, name in expected.items():
        found = by_name.get(name)
        if found is not None:
            observed[service] = ContainerObservation(
                service, str(found.get("state") or ""), str(found.get("status") or "")
            )
    return observed


def format_health_log_tail(inspect_json: str, *, max_chars: int = 400) -> str:
    """Format the last `.State.Health` check entry from `docker inspect` JSON."""
    text = (inspect_json or "").strip()
    if not text or text == "null":
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    logs = payload.get("Log")
    if not isinstance(logs, list) or not logs:
        return ""
    last = logs[-1]
    if not isinstance(last, dict):
        return ""
    exit_code = last.get("ExitCode")
    output = " ".join(str(last.get("Output") or "").split())
    if len(output) > max_chars:
        output = output[: max_chars - 3] + "..."
    parts: list[str] = []
    if exit_code is not None:
        parts.append(f"exit={exit_code}")
    if output:
        parts.append(f"output={output}")
    return ", ".join(parts)
