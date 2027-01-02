"""Give an App environment its OpenPanel project and write client (#2783).

A person makes the first Root client in the dashboard: OpenPanel has no other way to make
it. This module does the rest with the OpenPanel manage API. A run makes only what is
missing. The client id and secret go from the answer into the 1Password item that the
deploy-time supply copies into Vault. No id and no secret is in code, and no output holds
a secret.

The Root client comes from the environment. ``--apply`` makes what is missing in the
environments that ``--env`` names:

    OPENPANEL_ROOT_CLIENT_ID=op://<vault>/<item>/<field> \\
    OPENPANEL_ROOT_CLIENT_SECRET=op://<vault>/<item>/<field> \\
        op run -- uv run python tools/openpanel_provision.py [--apply --env staging]
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from common.core.environ import infra_domain
from common.security.backends import OP_VAULT_ID, OnePasswordBackend, op_item

ID_KEY = "OPENPANEL_CLIENT_ID"
SECRET_KEY = "OPENPANEL_CLIENT_SECRET"


@dataclass(frozen=True)
class Target:
    project: str  # the OpenPanel project name
    app: str  # the infra2 App project
    env: str
    host: str  # the public host label of the App in this environment


#: The Canary lines share one 1Password item per environment, so they share these clients.
TARGETS = (
    Target("todo-canary-staging", "todo_v4_19", "staging", "todo-v4-19-staging"),
    Target("todo-canary", "todo_v4_19", "production", "todo-v4-19"),
)

Api = Callable[..., Any]


class ProvisionError(RuntimeError):
    """OpenPanel or 1Password refused a step. The message holds no secret."""


def provision(target: Target, *, api: Api, store: Any, apply: bool) -> str:
    """Make what ``target`` misses, and say in one line what it has now."""
    item = op_item(target.app, target.env, "app")
    stored = store.read(item)
    project = next(
        (p for p in api("GET", "projects") if p["name"] == target.project), None
    )
    head = f"{target.env}: project {target.project}"
    writers = (
        []
        if project is None
        else [
            c["id"]
            for c in api("GET", "clients", params={"projectId": project["id"]})
            if c["type"] == "write"
        ]
    )
    if stored.get(ID_KEY) in writers and stored.get(SECRET_KEY):
        return f"{head}, client stored in {item}"
    if not apply:
        return f"{head} {'is missing' if project is None else 'misses a stored client'}"

    if project is None:
        url = f"https://{target.host}.{infra_domain()}"
        client = api(
            "POST",
            "projects",
            json={
                "name": target.project,
                "domain": url,
                "cors": [url],
                "types": ["website", "backend"],
            },
        )["client"]
    else:
        client = api(
            "POST",
            "clients",
            json={"name": "infra2", "projectId": project["id"], "type": "write"},
        )
    try:
        store.write(item, {ID_KEY: client["id"], SECRET_KEY: client["secret"]})
    except Exception:
        # The secret is shown once: a client that is not stored is of no use.
        api("DELETE", f"clients/{client['id']}")
        raise
    return f"{head}, new client stored in {item}"


def manage_api(http: httpx.Client) -> Api:
    def call(method: str, path: str, **kwargs: Any) -> Any:
        response = http.request(method, f"manage/{path}", **kwargs)
        if not response.is_success:
            raise ProvisionError(
                f"OpenPanel {method} manage/{path} answered HTTP {response.status_code}"
            )
        return None if method == "DELETE" else response.json()["data"]

    return call


def _from_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    # An HTTP library can print a header value that it refuses.
    if not value or value.startswith("op://") or not value.isprintable():
        raise ProvisionError(f"{name} is not set: run under `op run`")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="make what is missing")
    parser.add_argument(
        "--env", action="append", choices=[t.env for t in TARGETS], default=[]
    )
    args = parser.parse_args(argv)
    if args.apply and not args.env:
        parser.error("--apply needs --env: name the environment that it may change")
    targets = [t for t in TARGETS if not args.env or t.env in args.env]

    headers = {
        "openpanel-client-id": _from_env("OPENPANEL_ROOT_CLIENT_ID"),
        "openpanel-client-secret": _from_env("OPENPANEL_ROOT_CLIENT_SECRET"),
    }
    store = OnePasswordBackend(OP_VAULT_ID)
    base = f"https://openpanel.{infra_domain()}/api/"
    with httpx.Client(base_url=base, headers=headers, timeout=30) as http:
        api = manage_api(http)
        for target in targets:
            print(provision(target, api=api, store=store, apply=args.apply))
    return 0
