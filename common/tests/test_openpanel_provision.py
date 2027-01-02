"""The OpenPanel provisioning keeps a client secret out of its output (#2783)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from common.observability.openpanel_provision import (
    ID_KEY,
    SECRET_KEY,
    Target,
    main,
    provision,
)
from common.security.backends import OnePasswordBackend

TARGET = Target("todo-canary", "todo_v4_19", "production", "todo-v4-19")


class _OpenPanel:
    def __init__(self) -> None:
        self.projects: list[dict[str, str]] = []
        self.clients: list[dict[str, str]] = []
        self.deleted: list[str] = []

    def __call__(self, method: str, path: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        if method == "DELETE":
            self.deleted.append(path)
            return None
        if (method, path) == ("GET", "projects"):
            return self.projects
        if (method, path) == ("GET", "clients"):
            return self.clients
        client = {"id": f"id-{len(self.clients)}", "type": "write"}
        self.clients.append(client)
        answer = {**client, "secret": f"sec_{len(self.clients)}"}
        if path == "projects":
            self.projects.append({"id": body["name"], "name": body["name"]})
            return {"client": answer}
        return answer


class _Store:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, str]] = {}

    def read(self, path: str) -> dict[str, str]:
        return self.items.get(path, {})

    def write(self, path: str, values: dict[str, str]) -> None:
        self.items.setdefault(path, {}).update(values)


def test_apply_makes_what_is_missing_once_and_prints_no_secret() -> None:
    api, store = _OpenPanel(), _Store()
    assert "is missing" in provision(TARGET, api=api, store=store, apply=False)
    assert not api.clients and not store.items

    first = provision(TARGET, api=api, store=store, apply=True)
    assert store.items["todo/production/app"] == {ID_KEY: "id-0", SECRET_KEY: "sec_1"}
    second = provision(TARGET, api=api, store=store, apply=True)
    assert len(api.clients) == 1
    assert "sec_" not in first + second


def test_a_project_whose_secret_was_lost_gets_a_new_client() -> None:
    api, store = _OpenPanel(), _Store()
    provision(TARGET, api=api, store=store, apply=True)
    store.items.clear()
    line = provision(TARGET, api=api, store=store, apply=True)
    assert "new client stored" in line and "sec_" not in line
    assert store.items["todo/production/app"] == {ID_KEY: "id-1", SECRET_KEY: "sec_2"}


def test_a_new_1password_item_states_its_category_once() -> None:
    created: list[tuple[list[str], dict[str, Any]]] = []

    def op(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[2] == "get":
            return subprocess.CompletedProcess(argv, 1, "", "x isn't an item")
        created.append((argv, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(argv, 0, "", "")

    OnePasswordBackend(runner=op).write("a/b/c", {"KEY": "value"})
    argv, template = created[0]
    assert "category" not in template
    assert any(a.startswith("--category=") for a in argv)


def test_a_client_that_cannot_be_stored_is_removed() -> None:
    class Refuses(_Store):
        def write(self, item: str, values: dict[str, str]) -> None:
            raise RuntimeError("the store refused")

    panel = _OpenPanel()
    with pytest.raises(RuntimeError):
        provision(TARGET, api=panel, store=Refuses(), apply=True)
    assert panel.deleted == ["clients/id-0"]


def test_apply_must_name_the_environment() -> None:
    with pytest.raises(SystemExit):
        main(["--apply"])
