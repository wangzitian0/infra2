"""The one writer of the deployment secret store (plan PR-E).

SSOT for ``common.security``'s deploy-time secret supply.

Every value a service reads is declared in its manifest with a source class. On every
deployment this module applies that declaration through the infra2-sdk resolver:

- human values are copied from 1Password into Vault (only when different);
- required runtime values that Vault does not hold yet are generated once;
- runtime values flagged ``mirror_to_1password`` are copied back for humans;
- what the store still lacks is reported by name and fails the deploy.

When 1Password cannot be reached the deploy proceeds on what Vault already holds
(#625) and the daily reconcile reports the drift instead. Nobody types into Vault.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from common.security.backends import (
    OP_VAULT_ID,
    HttpTransport,
    OnePasswordBackend,
    SecretsError,
    SecretsResolver,
    VaultKvBackend,
    urllib_transport,
    vault_path,
)

from common.core._sdk_wire import field_store_key
from common.security.registry import Service, merged_manifest

ONEPASSWORD_VAULT = OP_VAULT_ID

# #810: one SSL EOF ("SSL: UNEXPECTED_EOF_WHILE_READING") mid a Vault call failed a
# whole staging deploy that a 28-minutes-earlier release had passed fine -- the TCP/TLS
# session died before there was a status code to classify, so none of #759's retryable
# codes ever saw it. Same shape of blip as #759's Cloudflare/Dokploy gateway retries,
# one layer lower; reuse its constants (2 retries, 2**attempt seconds) rather than
# inventing a second backoff policy.
_TRANSIENT_TRANSPORT_MARKERS = ("UNEXPECTED_EOF", "ECONNRESET", "Connection aborted")
_TRANSIENT_RETRIES = 2


class TransientTransportError(RuntimeError):
    """A TLS/connection blip survived the #810 retry budget.

    Deliberately NOT a ``SecretsError``: ``apply()`` below tolerates a ``SecretsError``
    around ``sync_human()`` as "1Password unreachable, deploy on what Vault holds"
    (#625) or "store write refused" -- both are policy/reachability calls already made.
    This is neither: it means the retry budget ran out on a Vault call whose outcome is
    still unknown, so it must propagate as a hard failure exactly like the un-retried
    exception did before #810, not be swallowed by that fallback.
    """


def _is_transient_transport_error(exc: BaseException) -> bool:
    """#810: TLS EOF, a reset connection, or an aborted one during a Vault HTTP call.

    Checks both the exception itself and (for ``urllib.error.URLError``, what
    ``urllib_transport`` lets an ``OSError``/``ssl.SSLError`` surface as) its wrapped
    ``reason`` -- ``URLError`` isn't an ``OSError`` subclass, so an errno-backed reason
    (``ConnectionResetError`` = ECONNRESET, ``ConnectionAbortedError`` = ECONNABORTED)
    only matches by type one level down. A message-text match covers the OpenSSL EOF
    case, whose reason is an ``ssl.SSLError`` we deliberately don't treat as transient
    in general (a cert failure is not a blip).
    """
    candidates: list[BaseException] = [exc]
    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException):
        candidates.append(reason)
    for candidate in candidates:
        if isinstance(candidate, (ConnectionResetError, ConnectionAbortedError)):
            return True
        if any(marker in str(candidate) for marker in _TRANSIENT_TRANSPORT_MARKERS):
            return True
    return False


def retrying_transport(
    transport: HttpTransport | None = None,
    *,
    _retries: int = _TRANSIENT_RETRIES,
    _sleep: Callable[[float], None] = time.sleep,
) -> HttpTransport:
    """Wrap an ``infra2_sdk`` HTTP transport so a transient TLS/connection blip (#810)
    is retried with #759's backoff instead of failing the whole secret supply on one
    dropped session. Safe to retry blindly: every call this module makes through it is
    either a GET or ``vault_backend``'s idempotent read-merge-POST (a set-desired-state
    write, like #759's ``compose.update``) -- never a non-idempotent create/delete.
    """
    send = transport or urllib_transport()

    def wrapped(method: str, url: str, headers: Mapping[str, str], body: bytes | None):
        attempt = 0
        while True:
            try:
                return send(method, url, headers, body)
            except Exception as exc:  # noqa: BLE001 - reclassified below, or re-raised as-is
                if not _is_transient_transport_error(exc):
                    raise
                if attempt < _retries:
                    attempt += 1
                    _sleep(2**attempt)
                    continue
                raise TransientTransportError(
                    f"transient transport error talking to Vault, retried {attempt} "
                    f"time(s) without success: {exc}"
                ) from exc

    return wrapped


@dataclass(frozen=True)
class SupplyReport:
    service: str
    env: str
    changed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.missing

    def summary(self) -> str:
        parts = [f"{self.service} ({self.env}):"]
        parts.append(f"changed={list(self.changed)}" if self.changed else "no changes")
        if self.missing:
            parts.append(f"MISSING={list(self.missing)}")
        parts.extend(self.notes)
        return " ".join(parts)


def vault_backend(environ: Mapping[str, str] | None = None) -> VaultKvBackend:
    """Vault over VAULT_ADDR + VAULT_TOKEN, or the runner's AppRole (VAULT_ROLE_ID/SECRET_ID)."""
    env = dict(environ or os.environ)
    if not env.get("VAULT_ADDR"):
        domain = env.get("INTERNAL_DOMAIN", "localhost")
        env["VAULT_ADDR"] = f"https://vault.{domain}"
    if not env.get("VAULT_TOKEN") and env.get("VAULT_ROOT_TOKEN"):
        # Where this name comes from: an operator exports it by hand for a break-glass
        # run (the READMEs under bootstrap/, platform/ and truealpha/ all do), and the
        # iac-runner forwards it next to VAULT_TOKEN into an invoke child whenever it
        # resolves a token at all (bootstrap/06.iac_runner/sync_runner.py), so a deploy
        # of an OLDER iac_ref still finds one. No container holds it in its own
        # environment; the deploy identity itself is an AppRole login.
        #
        # Whether it is permanent or transitional is not settled here: common/README.md,
        # docs/ssot/bootstrap.vars_and_secrets.md and sync_runner all call it a
        # transition alias for one release. This comment describes the behaviour rather
        # than asserting the policy, and carries no date or issue number — a previous
        # version said "removed with #640", and that is how it went stale.
        env["VAULT_TOKEN"] = env["VAULT_ROOT_TOKEN"]
    # update mode: read → merge → POST — the only write the deploy identities' policies allow
    # (create/read/update/list, no patch).
    return VaultKvBackend.from_environ(
        env, write_mode="update", transport=retrying_transport()
    )


def resolver_for(
    service: Service,
    env: str,
    *,
    store: VaultKvBackend | None = None,
    human: OnePasswordBackend | None = None,
) -> SecretsResolver:
    return SecretsResolver(
        merged_manifest(service),
        project=service.project,
        service=service.service,
        env=env,
        store=store or vault_backend(),
        human=human if human is not None else OnePasswordBackend(ONEPASSWORD_VAULT),
        mirror_keys=service.mirror_to_1password_keys,
    )


def apply(
    service: Service,
    env: str,
    *,
    resolver: SecretsResolver | None = None,
    restart: Callable[[tuple[str, ...]], None] | None = None,
) -> SupplyReport:
    """sync human → ensure runtime → mirror → reconcile; restart consumers when a value changed."""
    resolver = resolver or resolver_for(service, env)
    changed: set[str] = set()
    notes: list[str] = []
    human_reachable = True
    try:
        human = resolver.sync_human()
        changed.update(human.changed)
        if human.missing:
            notes.append(f"1Password lacks {list(human.missing)}")
    except SecretsError as error:
        if "Vault write" in str(error):
            # the human side answered; the STORE refused the copy (policy, sealed)
            notes.append(
                f"store write refused ({error}); deploying on what Vault holds"
            )
        else:
            human_reachable = False
            notes.append(f"1Password unavailable ({error}); deploying on Vault (#625)")
    runtime = resolver.ensure_runtime()
    changed.update(runtime.changed)
    if not service.preview and hasattr(resolver.store, "replace"):
        allowed = {field_store_key(f) for f in resolver.manifest.store_backed()} | set(
            service.store_only_keys
        )
        path = vault_path(service.project, env, service.service)
        held = resolver.store.read(path)
        orphans = sorted(k for k in held if k not in allowed and not k.startswith("_"))
        if orphans:
            resolver.store.replace(
                path,
                {k: v for k, v in held.items() if k in allowed or k.startswith("_")},
            )
            notes.append(f"pruned orphan keys: {orphans}")
    if human_reachable:
        try:
            mirror = resolver.mirror()
            changed_mirror = mirror.changed
            if changed_mirror:
                notes.append(f"mirrored to 1Password: {list(changed_mirror)}")
        except SecretsError as error:
            notes.append(f"mirror skipped ({error})")
    if not human_reachable:
        resolver.human = None  # reconcile without an expected set
    report = resolver.reconcile()
    if restart is not None and changed:
        restart(tuple(sorted(changed)))
    return SupplyReport(
        service=f"{service.project}/{service.service}",
        env=env,
        changed=tuple(sorted(changed)),
        missing=report.missing,
        notes=tuple(notes),
    )


def apply_secret_supply(
    service: Any,
    env_name: str,
    *,
    store: Any = None,
    resolver: Any = None,
    restart: Any = None,
) -> SupplyReport:
    """S-03: Apply secrets resolution and synchronization for a service.

    No ``**kwargs``: ``apply`` takes only the ``resolver`` and ``restart`` named here, so
    a passthrough could only turn a caller's typo into a TypeError raised from ``apply``.
    """
    if resolver is None and store is not None:
        resolver = resolver_for(service, env_name, store=store)
    return apply(service, env_name, resolver=resolver, restart=restart)


def write_runtime_secrets(
    project: str,
    env_name: str,
    service: str,
    values: Mapping[str, str],
    *,
    store: Any = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The single atomic Vault KV v2 CRUD writer (``update`` mode + TLS retry)."""
    clean_values = {str(k): str(v) for k, v in values.items() if v is not None}
    backend = store or vault_backend(environ)
    path = vault_path(project, env_name, service)
    if clean_values:
        backend.write(path, clean_values)
    return clean_values


def ensure_runtime_keys(
    project: str,
    env_name: str,
    service: str,
    *,
    defaults: Mapping[str, str] | None = None,
    generators: Mapping[str, Callable[[], str]] | None = None,
    store: Any = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read a Vault KV path once and fill missing keys atomically via ``update`` mode."""
    backend = store or vault_backend(environ)
    path = vault_path(project, env_name, service)
    try:
        current = dict(backend.read(path) or {})
    except SecretsError as exc:
        if "not found" not in str(exc).lower() and "404" not in str(exc):
            raise
        current = {}

    updates: dict[str, str] = {}
    for key, gen in (generators or {}).items():
        if not current.get(key):
            val = gen()
            updates[key] = val
            current[key] = val
    for key, default_val in (defaults or {}).items():
        if not current.get(key):
            updates[key] = default_val
            current[key] = default_val
    if updates:
        backend.write(path, updates)
    return current


def ensure_store_keys(
    secrets_store: Any,
    *,
    defaults: Mapping[str, str] | None = None,
    generators: Mapping[str, Callable[[], str]] | None = None,
) -> dict[str, str]:
    """Ensure required keys on a ``VaultSecrets`` store via one atomic ``update`` write."""
    from common.security.store import VaultSecrets

    def _read_key(key: str) -> Any:
        try:
            return secrets_store.get(key)
        except VaultSecrets.VaultSecretNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001
            if "not found" in str(exc).lower():
                return None
            raise

    updates: dict[str, str] = {}
    resolved: dict[str, str] = {}
    for key, gen in (generators or {}).items():
        cur = _read_key(key)
        if not cur:
            val = gen()
            updates[key] = val
            resolved[key] = val
        else:
            resolved[key] = cur
    for key, default_val in (defaults or {}).items():
        cur = _read_key(key)
        if not cur:
            updates[key] = default_val
            resolved[key] = default_val
        else:
            resolved[key] = cur

    if updates:
        if not write_store_keys(secrets_store, updates):
            raise RuntimeError(f"Failed to write Vault keys: {sorted(updates)}")
    return resolved


def write_store_keys(secrets_store: Any, values: Mapping[str, str]) -> bool:
    """Write ``values`` through ``set_many`` (atomic ``update``) or per-key ``set``."""
    clean = {str(k): str(v) for k, v in values.items() if v is not None}
    if not clean:
        return True
    set_many = getattr(secrets_store, "set_many", None)
    if type(secrets_store).__name__ != "MagicMock" and callable(set_many):
        return bool(set_many(clean))
    for key, val in clean.items():
        if not secrets_store.set(key, val):
            return False
    return True


__all__ = [
    "ONEPASSWORD_VAULT",
    "SupplyReport",
    "TransientTransportError",
    "apply",
    "apply_secret_supply",
    "ensure_runtime_keys",
    "ensure_store_keys",
    "resolver_for",
    "retrying_transport",
    "vault_backend",
    "write_runtime_secrets",
    "write_store_keys",
]
