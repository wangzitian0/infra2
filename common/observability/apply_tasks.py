"""One factory for the SigNoz observability invoke tasks of an application (#1825).

``make_observability_tasks`` returns the task bodies (print, apply, verify, test). The
app's ``observability/shared_tasks.py`` wraps each body with ``invoke.task`` under its
own name. The bodies turn the checked-in JSON definitions into live SigNoz objects: the
alert rules, bound to the shared Feishu/Lark bridge channel, and the dashboards. They are
idempotent and reuse the SigNoz request and channel helpers of ``platform/12.alerting``.

``catalog`` is the definition loader ``common.observability_dashboards``. The caller
passes it in, because a domain package must not import a flat module
(``common/tests/test_import_boundaries.py``). Each body reads ``catalog`` when it runs.
"""

from __future__ import annotations

import hashlib
import json
import sys
from types import ModuleType
from typing import Callable
from urllib.parse import quote

from common.alerting import AlertingError
from common.core._sdk_wire import canonical_json_bytes

# Residue left by the alert-rule canary (tools/signoz_alert_rule_probe.py) is also ours.
_CANARY_RULE_PREFIX = "CanarySigNozPromqlPayload-"


def _alerting_shared():
    """Return the loaded platform/12.alerting shared-tasks module.

    The loader registers it as ``platform.12.alerting.shared``. We reuse its
    SigNoz request + channel-ensure helpers instead of re-implementing the
    application-agnostic bridge logic here.
    """
    module = sys.modules.get("platform.12.alerting.shared")
    if module is None:
        raise RuntimeError(
            "platform/12.alerting shared tasks are not loaded; run via "
            "`uv run python -m invoke ...` from the repo root."
        )
    return module


def _channel_name() -> str:
    """Name of the Feishu channel rules bind to: the one platform/12.alerting creates.

    Read from the alerting module's own ``_channel_name`` so the creator and the
    binder cannot disagree (#973); neither the apply nor the checks re-derive it.
    """
    alerting = _alerting_shared()
    return alerting._channel_name(alerting.get_env())


def _rule_collection(decoded) -> list | None:
    """The list of rules in a decoded SigNoz list answer, or None when it holds none.

    It looks where ``_iter_signoz_items`` looks, but accepts only a list. The real answer
    is ``{"status": "success", "data": {"rules": [...]}}``. An empty list is a valid
    proof of absence under ``rules`` or ``items``. A bare empty list is not: any
    endpoint could answer it.
    """
    data = decoded.get("data", decoded) if isinstance(decoded, dict) else decoded
    if isinstance(data, dict):
        for key in ("rules", "items"):
            if isinstance(data.get(key), list):
                return data[key]
        data = data.get("data")
    return data if isinstance(data, list) and data else None


def _signoz_rule_ids(rules_response, alert_name: str | None = None) -> set[str]:
    """Ids of the listed rules; only the rules named ``alert_name`` when it is given."""
    from common.alerting import _iter_signoz_items

    return {
        str(rule.get("id") or rule.get("ruleId"))
        for rule in _iter_signoz_items(
            rules_response, collection_keys=("rules", "items")
        )
        if isinstance(rule, dict)
        and (rule.get("id") or rule.get("ruleId"))
        and (alert_name is None or alert_name in (rule.get("alert"), rule.get("name")))
    }


def _delete_signoz_rule(alerting, c, rule_id: str) -> bool:
    """Delete a SigNoz rule and VERIFY it is gone by re-listing.

    SigNoz's DELETE is idempotent (200 even for a wrong/absent id), so trusting the
    status code is exactly how the canary leaked rules. Try both API versions, then
    confirm the id is actually absent.
    """
    from common.alerting import _iter_signoz_items

    # Guard against a missing/placeholder id: without it the absence-check below would
    # "verify" the deletion of a non-existent id and falsely report success.
    if not rule_id or rule_id == "None":
        return False
    rid = quote(rule_id, safe="")
    for path in (f"/api/v1/rules/{rid}", f"/api/v2/rules/{rid}"):
        alerting._signoz_request(c, method="DELETE", path=path)
    listed = alerting._signoz_request(c, method="GET", path="/api/v1/rules")
    if not listed.get("ok"):
        return False
    return not any(
        str(r.get("id") or r.get("ruleId")) == str(rule_id)
        for r in _iter_signoz_items(
            listed.get("data"), collection_keys=("rules", "items")
        )
    )


def _apply_dashboard_file(catalog, c, path, delete_duplicates):
    """Create/update one SigNoz dashboard from ``path``.

    Looks the dashboard up by exact title and updates that row in place; creates it
    only when none exists. A row stored by the pre-#934 apply (title nested under a
    ``data`` envelope) counts as the dashboard and is converted in place, not copied.

    Other rows with the exact title are duplicates: they are **reported, never
    deleted**, unless ``--delete-duplicates`` is passed. Deletion is limited to rows
    whose title equals ours exactly, only after the update succeeded, and is verified
    by re-listing.
    """
    from invoke.exceptions import Exit

    from common.alerting import _iter_signoz_items
    from common.console import error, info, success, warning

    alerting = _alerting_shared()
    payload = catalog.build_dashboard_import_payload(path)
    title = payload["title"]

    listed = alerting._signoz_request(c, method="GET", path="/api/v1/dashboards")
    if not listed["ok"]:
        error(
            "Failed to list SigNoz dashboards before apply",
            f"status={listed['status']} body={listed['body'][:500]}",
        )
        raise Exit("Failed to list SigNoz dashboards before apply", code=1)
    stored = catalog.find_stored_dashboards(listed.get("data"), title)
    target, duplicates = (stored[0], stored[1:]) if stored else (None, [])

    if target:
        stored_rows = [
            item
            for item in _iter_signoz_items(
                listed.get("data"), collection_keys=("dashboards",)
            )
            if isinstance(item, dict)
            and str(item.get("id") or item.get("uuid") or "") == target.id
        ]
        if (
            not duplicates
            and not target.legacy
            and stored_rows
            and stored_rows[0].get("data") == payload
        ):
            success(f"SigNoz dashboard unchanged: {title}")
            return True
        result = alerting._signoz_request(
            c,
            method="PUT",
            path=f"/api/v1/dashboards/{quote(target.id, safe='')}",
            payload=payload,
        )
        verb = "converted from the legacy envelope" if target.legacy else "updated"
    else:
        result = alerting._signoz_request(
            c, method="POST", path="/api/v1/dashboards", payload=payload
        )
        verb = "created"

    if not result["ok"]:
        error(
            f"Failed to apply SigNoz dashboard: {title}",
            f"status={result['status']} body={result['body'][:500]}",
        )
        raise Exit(f"Failed to apply SigNoz dashboard: {title}", code=1)
    success(f"SigNoz dashboard {verb}: {title}")

    if not duplicates:
        return True
    duplicate_ids = [entry.id for entry in duplicates]
    if not delete_duplicates:
        warning(
            f"{len(duplicates)} duplicate dashboard(s) titled {title!r} remain: "
            f"{duplicate_ids} (re-run with --delete-duplicates to remove them)"
        )
        return True

    for entry in duplicates:
        alerting._signoz_request(
            c, method="DELETE", path=f"/api/v1/dashboards/{quote(entry.id, safe='')}"
        )
    # SigNoz answers a delete it did not perform like one it did: trust the re-list.
    relisted = alerting._signoz_request(c, method="GET", path="/api/v1/dashboards")
    if not relisted["ok"]:
        error("Failed to re-list SigNoz dashboards after deleting duplicates")
        raise Exit(
            "Failed to re-list SigNoz dashboards after deleting duplicates", code=1
        )
    remaining = [
        entry.id
        for entry in catalog.find_stored_dashboards(relisted.get("data"), title)
        if entry.id in duplicate_ids
    ]
    if remaining:
        error(f"Duplicate dashboards still present after delete: {remaining}")
        raise Exit("Failed to delete duplicate SigNoz dashboards", code=1)
    info(f"deleted {len(duplicate_ids)} duplicate dashboard(s): {duplicate_ids}")
    return True


def make_observability_tasks(
    *, catalog: ModuleType, managed_alert_source: str, task_namespace: str
) -> dict[str, Callable]:
    """Return the SigNoz task bodies of one application, by task function name.

    ``managed_alert_source`` is the ``source`` label stamped on every rule the catalog
    owns, so ``apply_alerts`` can prune its own drift and never touch a hand-made rule.
    ``task_namespace`` is the invoke prefix of the tasks, for example
    ``fr-observability.shared``; error messages name the follow-up task with it.
    """

    def print_alerts(c):
        """Print the SigNoz alert-rule payloads from the checked-in definitions."""
        payloads = catalog.render_alert_payloads(_channel_name())
        print(json.dumps(payloads, indent=2, sort_keys=True))
        return payloads

    def print_dashboard(c):
        """Print the SigNoz dashboard import payloads from the checked-in definitions."""
        payloads = [
            catalog.build_dashboard_import_payload(path)
            for path in catalog.DASHBOARD_FILES
        ]
        print(json.dumps(payloads, indent=2, sort_keys=True))
        return payloads

    def print_openpanel_analytics(c):
        """Validate + print the OpenPanel analytics intent (funnels + events board).

        OpenPanel has no write API/MCP for funnels/dashboards, so there is no `apply`
        here — this validates the checked-in spec and prints it for the SOP-006 manual
        build runbook. Querying these views on-demand is via the OpenPanel MCP / CLI.
        """
        spec = catalog.load_openpanel_analytics()
        print(json.dumps(spec, indent=2, sort_keys=True))
        return spec

    def apply_alerts(c, dry_run=False, prune=False):
        """Reconcile SigNoz alert rules to the checked-in catalog (declarative IaC).

        Two fixes over the old create-if-absent behaviour, which silently skipped any
        existing rule (so an edited threshold never took effect) and never removed drift:

        - **upsert**: every catalog rule is re-applied (delete + create) so a changed
          definition actually lands. Binds each to the shared Feishu/Lark channel by name
          and refuses to send a rule that would end up with no channel.
        - **prune**: managed rules NOT in the catalog (our ``source`` label, or leftover
          ``Canary*`` residue) are removed. **LOG-ONLY by default** — pass ``--prune`` to
          actually delete (warn-before-fail; verify the would-prune list first). A rule
          with no managed marker (e.g. hand-made in the UI) is never touched.

        Every rule is rendered and validated before the first delete, so a bad definition
        stops the apply with the live catalog untouched.
        """
        from invoke.exceptions import Exit

        from common.console import error, info, success
        from common.alerting import (
            _iter_signoz_items,
            find_signoz_rule_id,
            signoz_rule_channel_problems,
        )

        alerting = _alerting_shared()
        definitions = catalog.load_alert_definitions()
        catalog_names = {d.alert_name for d in definitions}

        if dry_run:
            payloads = catalog.render_alert_payloads(_channel_name())
            print(json.dumps(payloads, indent=2, sort_keys=True))
            return payloads

        # The channel NAME, not its id: SigNoz routes a rule to a channel by name (#973).
        channel_name = alerting._ensure_signoz_channel(c)
        if not channel_name:
            error("Cannot apply alert rules without the SigNoz Feishu channel")
            raise Exit(
                "Cannot apply alert rules without the SigNoz Feishu channel", code=1
            )

        # Render and validate EVERY payload before the first DELETE: a rule that cannot
        # be rendered (or would end up without the channel) must stop the apply while the
        # live catalog is still whole, not after half of it has been re-created.
        rendered: list[tuple[str, dict]] = []
        try:
            for definition in definitions:
                payload = catalog.require_rule_channel(
                    definition.to_signoz_payload([channel_name]), channel_name
                )
                labels = payload.setdefault("labels", {})
                labels["source"] = managed_alert_source
                labels.pop("infra2_payload_sha256", None)
                labels["infra2_payload_sha256"] = hashlib.sha256(
                    canonical_json_bytes(payload)
                ).hexdigest()
                rendered.append((definition.alert_name, payload))
        except (AlertingError, catalog.ObservabilityDefinitionError) as exc:
            error("Cannot render the alert catalog; nothing was changed", str(exc))
            raise Exit(f"Cannot render the alert catalog: {exc}", code=1) from exc

        # List existing rules ONCE, then match locally — avoids an N+1 GET /api/v1/rules.
        listed = alerting._signoz_request(c, method="GET", path="/api/v1/rules")
        if not listed["ok"]:
            error(
                "Failed to list SigNoz alert rules before apply",
                f"status={listed['status']} body={listed['body'][:500]}",
            )
            raise Exit("Failed to list SigNoz alert rules before apply", code=1)
        existing_rules = listed.get("data")
        ids_before = _signoz_rule_ids(existing_rules)

        all_ok = True
        started = alerting._monotonic()
        # --- upsert: (re)write every catalog rule so a changed definition takes effect.
        # delete-then-create with verified deletion; a failed create fails the apply
        # loudly (CI non-zero) rather than silently leaving the old rule.
        for position, (alert_name, payload) in enumerate(rendered):
            # A job killed between a DELETE and its POST leaves a rule missing. Past the
            # deadline, stop BEFORE the next DELETE and leave the other rules as they are.
            if (
                alerting._monotonic() - started
                > alerting._APPLY_ALERTS_DEADLINE_SECONDS
            ):
                all_ok = False
                error(
                    f"Stopped after {alerting._APPLY_ALERTS_DEADLINE_SECONDS} s: not "
                    "applied, the live rule is unchanged: "
                    + ", ".join(name for name, _ in rendered[position:])
                )
                break
            matching = [
                rule
                for rule in _iter_signoz_items(
                    existing_rules, collection_keys=("rules", "items")
                )
                if isinstance(rule, dict)
                and alert_name in (rule.get("alert"), rule.get("name"))
            ]
            expected_sha = str(
                (payload.get("labels") or {}).get("infra2_payload_sha256") or ""
            )
            if (
                len(matching) == 1
                and not matching[0].get("disabled")
                and (matching[0].get("labels") or {}).get("source")
                == managed_alert_source
                and (matching[0].get("labels") or {}).get("infra2_payload_sha256")
                == expected_sha
                and not signoz_rule_channel_problems(matching[0], channel_name)
            ):
                success(f"SigNoz alert rule unchanged: {alert_name}")
                continue
            existing_id = find_signoz_rule_id(existing_rules, alert_name)
            if existing_id and not _delete_signoz_rule(alerting, c, str(existing_id)):
                all_ok = False
                error(f"Failed to remove existing rule before re-apply: {alert_name}")
                continue
            created = alerting._signoz_request(
                c, method="POST", path="/api/v1/rules", payload=payload
            )
            # A transient failure (edge 5xx, no status) can hide a rule SigNoz already
            # stored. Wait, list the rules, and POST again only when no NEW rule with this
            # name is listed: a second POST of a stored rule would duplicate it (#1550).
            retries, lost_response = 0, False
            while (
                not created["ok"]
                and created["status"] in alerting._SIGNOZ_TRANSIENT_STATUSES
                and retries < len(alerting._SIGNOZ_RETRY_DELAYS_SECONDS)
            ):
                delay = alerting._SIGNOZ_RETRY_DELAYS_SECONDS[retries]
                retries += 1
                info(
                    f"SigNoz create of {alert_name} got {created['status']}; "
                    f"wait {delay}s, check the rule list, then retry"
                )
                alerting._sleep(delay)
                relisted = alerting._signoz_request(
                    c, method="GET", path="/api/v1/rules"
                )
                listed_rules = _rule_collection(relisted.get("data"))
                if not relisted["ok"] or listed_rules is None:
                    # A list without a rule collection cannot prove absence: never risk
                    # a duplicate.
                    error(
                        f"SigNoz rule state unknown after a failed create: {alert_name}",
                        "the rule list is unreadable, so the task sends no second create",
                    )
                    break
                if _signoz_rule_ids(listed_rules, alert_name) - ids_before:
                    lost_response = True
                    break
                created = alerting._signoz_request(
                    c, method="POST", path="/api/v1/rules", payload=payload
                )
            verb = "updated" if existing_id else "created"
            if lost_response:
                success(f"SigNoz alert rule {verb} after a lost response: {alert_name}")
            elif created["ok"]:
                success(f"SigNoz alert rule {verb}: {alert_name}")
            else:
                all_ok = False
                error(
                    f"Failed to apply SigNoz alert rule: {alert_name}",
                    f"status={created['status']} body={created['body'][:500]}",
                )

        # --- prune: managed rules that are no longer in the catalog. Log-only unless
        # --prune.
        for rule in _iter_signoz_items(
            existing_rules, collection_keys=("rules", "items")
        ):
            name = rule.get("alert") or rule.get("name")
            if not name or name in catalog_names:
                continue
            labels = rule.get("labels") or {}
            managed = (
                labels.get("source") == managed_alert_source
                or labels.get("canary") == "true"
                or str(name).startswith(_CANARY_RULE_PREFIX)
            )
            if not managed:
                continue  # never touch a rule we do not own
            rule_id = rule.get("id") or rule.get("ruleId")
            if not prune:
                info(
                    f"would prune stale managed rule: {name} (run with --prune to delete)"
                )
                continue
            if not rule_id:
                all_ok = False
                error(f"Cannot prune stale managed rule (missing id): {name}")
                continue
            if _delete_signoz_rule(alerting, c, str(rule_id)):
                success(f"pruned stale managed rule: {name}")
            else:
                all_ok = False
                error(f"Failed to prune stale managed rule: {name}")

        if not all_ok:
            raise Exit("Failed to reconcile one or more SigNoz alert rules", code=1)
        return all_ok

    def apply_dashboard(c, delete_duplicates=False):
        """Create/update every checked-in SigNoz dashboard (``DASHBOARD_FILES``, #1464).

        Each file is applied by ``_apply_dashboard_file``; a failure stops the loop.
        """
        for path in catalog.DASHBOARD_FILES:
            _apply_dashboard_file(catalog, c, path, delete_duplicates)
        return True

    def verify_dashboard(c):
        """Read-only: SigNoz holds exactly one correct copy of each checked-in dashboard."""
        from invoke.exceptions import Exit

        from common.console import error, success

        alerting = _alerting_shared()
        dashboards = [catalog.load_dashboard(path) for path in catalog.DASHBOARD_FILES]
        listed = alerting._signoz_request(c, method="GET", path="/api/v1/dashboards")
        if not listed["ok"]:
            error(
                "Failed to list SigNoz dashboards",
                f"status={listed['status']} body={listed['body'][:500]}",
            )
            raise Exit("Failed to list SigNoz dashboards", code=1)
        problems = [
            f"{dashboard['title']}: {problem}"
            for dashboard in dashboards
            for problem in catalog.check_dashboard_state(listed.get("data"), dashboard)
        ]
        if problems:
            for problem in problems:
                error(f"dashboard: {problem}")
            raise Exit(
                "SigNoz dashboards do not match the checked-in definitions", code=1
            )
        titles = ", ".join(dashboard["title"] for dashboard in dashboards)
        success(f"SigNoz holds exactly one correct copy of each dashboard: {titles}")
        return True

    def verify_alert_routing(c):
        """Read-only: every managed rule is bound to the Feishu channel, by name.

        Reads ``GET /api/v1/rules`` and ``GET /api/v1/channels`` and fails (non-zero) unless
        the channel exists once, each catalog rule exists once, is enabled and lists the
        channel name in every threshold, and no managed rule is left that the catalog no
        longer has. Each failure is printed under its kind: ``unbound``/``missing`` are fixed
        by ``apply-alerts``, ``stale`` by ``apply-alerts --prune``. It changes nothing; it
        proves the binding is stored, not that a message arrives: for that, run
        ``test-alert-channel``.
        """
        from invoke.exceptions import Exit

        from common.console import error, success

        alerting = _alerting_shared()
        channel_name = _channel_name()
        rules = alerting._signoz_request(c, method="GET", path="/api/v1/rules")
        channels = alerting._signoz_request(c, method="GET", path="/api/v1/channels")
        for label, response in (("rules", rules), ("channels", channels)):
            if not response["ok"]:
                error(
                    f"Failed to list SigNoz {label}",
                    f"status={response['status']} body={response['body'][:500]}",
                )
                raise Exit(f"Failed to list SigNoz {label}", code=1)

        expected = [
            definition.alert_name for definition in catalog.load_alert_definitions()
        ]
        problems = catalog.check_alert_routing(
            rules.get("data"),
            channels.get("data"),
            expected_alerts=expected,
            channel_name=channel_name,
            managed_source=managed_alert_source,
        )
        if problems:
            counts = {
                kind: sum(1 for p in problems if p.kind == kind)
                for kind in catalog.ROUTING_PROBLEM_KINDS
            }
            error(
                "alert routing: "
                + ", ".join(f"{n} {kind}" for kind, n in counts.items() if n)
            )
            for kind in catalog.ROUTING_PROBLEM_KINDS:
                for problem in (p for p in problems if p.kind == kind):
                    error(f"alert routing [{kind}]: {problem}")
            if counts["stale"]:
                error(
                    "stale managed rules are removed by "
                    f"`{task_namespace}.apply-alerts --prune`; "
                    "missing/unbound rules by `apply-alerts`"
                )
            raise Exit(
                "SigNoz alert rules are not all bound to the Feishu channel", code=1
            )
        success(f"{len(expected)} SigNoz rules are bound to channel {channel_name}")
        return True

    def test_alert_channel(c):
        """Send ONE test notification through the live Feishu channel (visible in Feishu).

        Posts the channel's own stored receiver config to SigNoz's ``/api/v1/testChannel``
        (``TestReceiver`` in ``pkg/alertmanager/api.go``), which sends a test alert to that
        receiver. It reaches the bridge and the Feishu chat exactly like a real alert, so
        it is explicit and never part of an apply. Confirm the card in Feishu, or the
        bridge's ``/signoz/webhook`` log line.
        """
        from invoke.exceptions import Exit

        from common.alerting import _iter_signoz_items
        from common.console import error, success

        alerting = _alerting_shared()
        channel_name = _channel_name()
        listed = alerting._signoz_request(c, method="GET", path="/api/v1/channels")
        if not listed["ok"]:
            error(
                "Failed to list SigNoz channels",
                f"status={listed['status']} body={listed['body'][:500]}",
            )
            raise Exit("Failed to list SigNoz channels", code=1)
        named = [
            item
            for item in _iter_signoz_items(
                listed.get("data"), collection_keys=("channels",)
            )
            if isinstance(item, dict) and item.get("name") == channel_name
        ]
        if len(named) != 1:
            error(
                f"Expected exactly one SigNoz channel named {channel_name}, "
                f"found {len(named)}"
            )
            raise Exit(f"SigNoz channel {channel_name} not found exactly once", code=1)
        stored = named[0].get("data")
        try:
            receiver = json.loads(stored) if isinstance(stored, str) else stored
        except json.JSONDecodeError:
            receiver = None
        if not isinstance(receiver, dict):
            error(
                f"SigNoz channel {channel_name} has no readable stored receiver config"
            )
            raise Exit("SigNoz channel config is unreadable", code=1)

        result = alerting._signoz_request(
            c, method="POST", path="/api/v1/testChannel", payload=receiver
        )
        if not result["ok"]:
            error(
                f"SigNoz test notification failed for channel {channel_name}",
                f"status={result['status']} body={result['body'][:500]}",
            )
            raise Exit("SigNoz test notification failed", code=1)
        success(
            f"Test notification sent through channel {channel_name}; "
            "confirm it in Feishu / the bridge log"
        )
        return True

    bodies = (
        print_alerts,
        print_dashboard,
        print_openpanel_analytics,
        apply_alerts,
        apply_dashboard,
        verify_dashboard,
        verify_alert_routing,
        test_alert_channel,
    )
    return {body.__name__: body for body in bodies}
