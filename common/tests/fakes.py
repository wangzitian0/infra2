"""Shared test fakes for secrets and Dokploy client doubles (#713 Batch B-6)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


class FakeSecrets:
    """In-memory SecretsResolver double shared across CLI and deployer tests."""

    def __init__(
        self, values: dict[str, Any] | None = None, set_result: bool = True
    ) -> None:
        self.values: dict[str, Any] = dict(values or {})
        self.set_result = set_result
        self.set_calls: list[tuple[str, Any]] = []

    def get(self, key: str) -> Any:
        return self.values.get(key)

    def set(self, key: str, value: Any) -> bool:
        self.values[key] = value
        self.set_calls.append((key, value))
        return self.set_result

    def get_all(self) -> dict[str, Any]:
        return self.values


def dokploy_projects(
    composes: Mapping[tuple[str, str], Iterable[tuple[str, str]]],
) -> list[dict[str, Any]]:
    """``project.all`` as Dokploy answers it.

    ``composes`` maps (project, environment) to the (name, id) of each compose.
    """
    projects: dict[str, dict[str, Any]] = {}
    for (project, environment), rows in composes.items():
        entry = projects.setdefault(project, {"name": project, "environments": []})
        entry["environments"].append(
            {
                "name": environment,
                "compose": [{"name": n, "composeId": i} for n, i in rows],
            }
        )
    return list(projects.values())


class FakeDokployProjects:
    """A Dokploy client double that answers ``list_projects`` from ``composes``."""

    def __init__(
        self, composes: Mapping[tuple[str, str], Iterable[tuple[str, str]]]
    ) -> None:
        self._composes = composes

    def list_projects(self) -> list[dict[str, Any]]:
        return dokploy_projects(self._composes)


class FakeDokployDeployments:
    """Scripted deployment snapshot double for compose rollout polling tests."""

    def __init__(
        self,
        deployment_snapshots: list[list[dict[str, Any]]],
        *,
        compose_id: str = "compose-1",
    ) -> None:
        self.compose_id = compose_id
        self.deployment_snapshots = list(deployment_snapshots)
        self.deploy_calls = 0
        self.redeploy_calls = 0

    def deploy_compose(self, compose_id: str) -> dict[str, Any]:
        assert compose_id == self.compose_id
        self.deploy_calls += 1
        return {"ok": True}

    def redeploy_compose(self, compose_id: str) -> dict[str, Any]:
        assert compose_id == self.compose_id
        self.redeploy_calls += 1
        return {"ok": True}

    def get_compose(self, compose_id: str) -> dict[str, Any]:
        assert compose_id == self.compose_id
        if self.deployment_snapshots:
            return {"deployments": self.deployment_snapshots.pop(0)}
        return {"deployments": []}
