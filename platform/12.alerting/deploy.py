"""Alerting bridge deployment."""

import sys

from common.deploy.deployer import Deployer, make_tasks
from common.security.store import VaultSecrets, get_secrets
from common.console import success, warning
from common.core.facets import (
    PublicRouteFacet,
    BackupFacet,
    ProbeFacet,
    SecretsFacet,
    SignalFacet,
)

shared_tasks = sys.modules.get("platform.12.alerting.shared")


class AlertingDeployer(Deployer):
    service = "alerting"
    compose_path = "platform/12.alerting/compose.yaml"
    data_path = "/data/platform/alerting"

    # Backup facts (#542): the backup inventory derives from these
    # (formerly the ops.backup-inventory YAML, deleted).
    backups = (
        BackupFacet(
            method="config_archive",
            restore_command="restore alerting config artifacts; runtime secrets come from Vault.",
        ),
    )

    subdomain = None
    service_port = 8080
    service_name = "feishu-alert-bridge"

    # The deploy issues OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES under this name
    # (Deployer.sync). The compose passes them to the bridge. The name equals the name= of
    # init_service in app.py. common/tests/test_platform_otel_adoption.py keeps them equal.
    telemetry_service_name = "platform-alerting"
    runtime_only_config_keys = frozenset(
        {"INFRA_PROBE_HEARTBEAT_URL", "INFRA_PROBE_HEARTBEAT_TOKEN"}
    )

    # Infra probes (#541). Two groups:
    #
    # 1) This service's OWN probes (no explicit service_id — it derives).
    # 2) Probes for OUT-OF-REGISTRY components, declared here with an explicit
    #    `service_id`: the bootstrap plane (dokploy/vault/1password/iac-runner)
    #    and the host itself have no Deployer in the registry's layer scan
    #    (bootstrap is deployed by bootstrap tooling; `infra/host` is not a
    #    service at all), yet alerting owns the probe-runner that watches them.
    #    Declaring them on the runner's own Deployer keeps ONE declaration
    #    point + ONE derivation (service_attrs) with zero extra registries.
    #
    # NOTE: the 6h real-send `alert-delivery-canary` was retired (#425 T3): it
    # posted a synthetic *alert* every 6h purely to prove the bridge→Feishu
    # path — a periodic alert (the anti-pattern #425 forbids). The path is now
    # covered without channel noise by `lark-delivery-http` (config valid +
    # Feishu reachable, no real post), the out-of-band watchdog's independent
    # bridge /health check, the daily reports' own Feishu delivery, and real
    # alerts when they fire.
    # Public routes for the bootstrap plane (#543, on-behalf like the bootstrap
    # ProbeFacets above): vault + dokploy are single shared instances
    # (env_shared — never an env suffix), at their own hosts.
    public_routes = (
        PublicRouteFacet(
            name="vault-public-route",
            subdomain="vault",
            service_id="bootstrap/vault",
            path="/v1/sys/health",
            expected="200,429,472,473",
            env_shared=True,
        ),
        PublicRouteFacet(
            name="dokploy-public-route",
            subdomain="cloud",
            service_id="bootstrap/dokploy",
            expected="200,302",
            env_shared=True,
        ),
    )
    probes = (
        ProbeFacet(
            name="alert-bridge-http",
            kind="http",
            target="http://platform-alerting${ENV_SUFFIX}:8080/health",
            expected="200",
        ),
        # lark 畅通: bridge config valid AND Feishu host reachable (TCP 443),
        # checked without posting to the real channel (see app.py /health/feishu).
        ProbeFacet(
            name="lark-delivery-http",
            kind="http",
            target="http://platform-alerting${ENV_SUFFIX}:8080/health/feishu",
            expected="200",
        ),
        # --- bootstrap plane (out-of-registry service_ids) ---
        ProbeFacet(
            name="dokploy-internal-http",
            kind="http",
            target="http://dokploy:3000",
            expected="200,302",
            service_id="bootstrap/dokploy",
        ),
        ProbeFacet(
            name="vault-internal-http",
            kind="http",
            target="http://vault:8200/v1/sys/health",
            expected="200,429,472,473",
            service_id="bootstrap/vault",
        ),
        ProbeFacet(
            name="op-connect-http",
            kind="http",
            target="http://op-connect-api:8080/health",
            expected="200",
            service_id="bootstrap/1password",
        ),
        ProbeFacet(
            name="iac-runner-http",
            kind="http",
            target="http://iac-runner:8080/health",
            expected="200",
            severity="warning",
            service_id="bootstrap/iac-runner",
        ),
        # #1648: the public route of the runner health, in this group so the runner's
        # cascade suppression sees both. A failing iac-runner-http (a stopped runner or a
        # dead prerequisite) suppresses this probe; a healthy iac-runner-http with a dead
        # public route pages once, from this probe. expected stays 200: Traefik answers
        # 404 for a stopped container and for a lost route alike.
        ProbeFacet(
            name="iac-runner-public-http",
            kind="http",
            target="https://iac.zitian.party/health",
            expected="200",
            severity="warning",
            depends_on="iac-runner-http",
            service_id="bootstrap/iac-runner",
        ),
        # --- the path every deploy depends on (#658 recommendation 5) ---
        # 2026-09-04..08: the runner's git fetch timed out (120 s), the on-main compare
        # call got API 403, and Dokploy's clone of infra2 waited 136 s on github.com:443
        # ("Dokploy deployment record entered error", 04:36Z). No probe watched the VPS
        # -> GitHub path; every symptom surfaced as a failed deploy hours later.
        # TCP, not the unauthenticated REST API: at the runner's 60 s cadence an API call
        # would burn GitHub's 60 requests/hour per-IP allowance and page on its own 403s.
        ProbeFacet(
            name="github-api-tcp",
            kind="tcp",
            target="api.github.com:443",
            expected="connected",
            severity="warning",
            timeout_seconds=10,
            service_id="infra/github",
        ),
        # the smart-HTTP handshake Dokploy's `git clone` performs, without needing git
        # in the probe image; a 200 here is the clone path being open from this host.
        ProbeFacet(
            name="github-clone-http",
            kind="http",
            target="https://github.com/wangzitian0/infra2.git/info/refs?service=git-upload-pack",
            expected="200",
            severity="warning",
            timeout_seconds=30,
            depends_on="github-api-tcp",
            service_id="infra/github",
        ),
        # --- host resource backstop (out-of-band from SigNoz, so it still
        # fires when the host is starved — the dockerd-busy-loop class of
        # incident). `expected` is the % ceiling; reads host-global /proc and
        # the bind-mounted host root. Runs on the PRODUCTION runner only (the
        # host is shared) — see infra_probe_runner._host_specs_for_env.
        ProbeFacet(
            name="host-cpu",
            kind="resource",
            target="cpu",
            expected="80",
            severity="warning",
            service_id="infra/host",
        ),
        ProbeFacet(
            name="host-mem",
            kind="resource",
            target="mem",
            expected="80",
            severity="warning",
            service_id="infra/host",
        ),
        ProbeFacet(
            name="host-disk",
            kind="resource",
            target="disk:/hostfs",
            expected="80",
            service_id="infra/host",
        ),
    )
    # Signal classification (#425 T5 / #543): every probe above is a
    # minute-tier alert debounced by the probe runner's shared loop —
    # DEFAULT_FAILURE_THRESHOLD=3 / DEFAULT_RENOTIFY_SECONDS=0 (#903: no timer)
    # (tools/infra_probe_runner.py). watchdog-signals entries derive from this
    # (common/observability/signal_entries.py); the values here must state what the
    # runner actually does, not an aspiration.
    signals = (
        SignalFacet(
            tier="minute",
            type="alert",
            consecutive_failures=3,
            renotify_window_sec=0,
        ),
    )

    # Vault self-refresh facts (#542): the audit inventory derives from this
    # (AppRole auth per #257/#259).
    secrets = (
        SecretsFacet(
            vault_agent_container="platform-alerting-vault-agent${ENV_SUFFIX}",
            app_containers=("platform-alerting${ENV_SUFFIX}",),
            auth_method="approle",
        ),
    )

    @classmethod
    def _probe_specs_env_value(cls, e) -> str:
        """The registry-rendered INFRA_PROBE_SPECS as ONE dotenv-safe env value.

        Derivation chain (#541): every service's deploy.py ProbeFacets ->
        service_attrs() -> render_probe_spec_text(). ${ENV_SUFFIX} placeholders
        are resolved HERE from the deploy env (this used to be compose
        interpolation's job when the literal lived in compose.yaml), then the
        multi-line text is encoded for the Dokploy env transport (double
        quotes + \\n escapes, which compose's dotenv expands back).
        """
        from common.observability.probe_specs import (
            encode_specs_env_value,
            render_probe_spec_text,
            resolve_env_suffix,
        )

        text = resolve_env_suffix(
            render_probe_spec_text(env=e.get("ENV", "production")),
            e.get("ENV_SUFFIX") or "",
        )
        return encode_specs_env_value(text)

    @classmethod
    def _public_route_specs_env_value(cls, e) -> str:
        """Public-route probes as ONE dotenv-safe env value (#543, #209 reversed).

        Same derivation + transport as INFRA_PROBE_SPECS: PublicRouteFacets ->
        render_public_route_spec_text(env, domain) with the domain resolved at
        render time (the $-free transport rejects placeholders), then the ;;
        encoding. Empty only when no service declares a public route.
        """
        from common.observability.probe_specs import (
            encode_specs_env_value,
            render_public_route_spec_text,
        )

        env_name = e.get("ENV", "production")
        domain = e.get("INTERNAL_DOMAIN", "")
        if not domain:
            raise ValueError(
                "INTERNAL_DOMAIN is required to render PUBLIC_ROUTE_PROBE_SPECS"
            )
        text = render_public_route_spec_text(env_name, domain)
        return encode_specs_env_value(text) if text else ""

    @classmethod
    def compose_env_base(cls, env=None):
        """Rendered probe specs + probe heartbeat runtime env for Dokploy.

        MUST be compose_env_base, not pre_compose: the iac-runner's sync path
        builds the Dokploy env straight from compose_env_base, skipping
        pre_compose entirely (the v1.1.24 lesson — see
        truealpha/truealpha/01.postgres/deploy.py).
        """
        e = env or cls.env()
        result = super().compose_env_base(e)
        result["INFRA_PROBE_SPECS"] = cls._probe_specs_env_value(e)
        result["PUBLIC_ROUTE_PROBE_SPECS"] = cls._public_route_specs_env_value(e)
        # The heartbeat coordinates are human values the supply keeps in Vault (synced
        # from 1Password on deploy, #625 semantics preserved by common/secrets_supply.py);
        # read Vault only — no task reads 1Password directly any more.
        vault_secrets = get_secrets(
            project=cls.project_name(e),
            service=cls.service,
            env=e.get("ENV", "production"),
            credential_type="app_vars",
        )
        for key in ("INFRA_PROBE_HEARTBEAT_URL", "INFRA_PROBE_HEARTBEAT_TOKEN"):
            try:
                value = vault_secrets.get(key)
            except VaultSecrets.VaultSecretNotFoundError:
                # Only a genuinely absent path renders a heartbeat-less stack (a first
                # deploy before the supply filled it); auth and connectivity errors
                # surface and fail the deploy (review on #648).
                value = None
            if value:
                result[key] = value
        return result

    @classmethod
    def source_config_env_base(cls, env=None):
        """Build release identity without reading runtime heartbeat secrets.

        The rendered probe specs ARE part of the source identity: they derive
        purely from git (deploy.py facets), so a probe change must flip the
        source hash exactly as editing the old compose literal did.
        """
        e = env or cls.env()
        result = super().compose_env_base(e)
        result["INFRA_PROBE_SPECS"] = cls._probe_specs_env_value(e)
        result["PUBLIC_ROUTE_PROBE_SPECS"] = cls._public_route_specs_env_value(e)
        return result

    @classmethod
    def _sync_probe_redis_password(cls, env_name: str) -> None:
        from common.security.supply import write_runtime_secrets

        try:
            redis_secrets = get_secrets(
                service="redis", env=env_name, project="platform"
            )
            password = (redis_secrets.get("password") or "").strip()
        except VaultSecrets.VaultSecretNotFoundError:
            warning(
                f"platform/{env_name}/redis missing in Vault; skipping PROBE_REDIS_PASSWORD sync"
            )
            return

        if not password:
            return

        try:
            alerting_secrets = get_secrets(
                service="alerting", env=env_name, project="platform"
            )
            current = (alerting_secrets.get("PROBE_REDIS_PASSWORD") or "").strip()
        except VaultSecrets.VaultSecretNotFoundError:
            current = ""

        if password != current:
            write_runtime_secrets(
                "platform",
                env_name,
                "alerting",
                {"PROBE_REDIS_PASSWORD": password},
            )

    @classmethod
    def apply_secret_supply(cls, c, *, env: str | None = None) -> bool:
        """Apply base secret supply, then mirror platform/redis password for probes."""
        if not super().apply_secret_supply(c, env=env):
            return False
        e = cls._env_for(env)
        env_name = env or e.get("ENV", "production")
        cls._sync_probe_redis_password(env_name)
        return True

    @classmethod
    def pre_compose(cls, c):
        """Prepare the stack; the manifest-driven supply fills Vault from 1Password."""
        if not cls._prepare_dirs(c):
            return None
        # Deployer.apply_secret_supply (common/secrets_supply.py) copies the human-entered
        # alerting values from 1Password, refuses to deploy while Vault lacks a required
        # one, and deploys on Vault when 1Password cannot be reached (#625). It replaces
        # the bespoke sync that lived here.
        e = cls.env()
        if not cls.apply_secret_supply(c, env=e.get("ENV")):
            return None
        result = cls.compose_env_base(e)
        result["VAULT_ADDR"] = e.get("VAULT_ADDR", "http://vault:8200")
        success("pre_compose complete - Vault holds the alerting runtime secrets")
        return result

    @classmethod
    def verify_runtime_applied(cls, c, env_vars):
        """Confirm the running probe runner actually carries every probe the
        registry rendered into the deployed INFRA_PROBE_SPECS env value. Closes
        the gap where a deploy records the intended hash but Dokploy never
        recreated the container, leaving stale probe specs while the catalog
        claims the probes are 'Live'.

        Post-cutover (#541) this ALSO proves the env-value transport end to
        end: if Dokploy/compose ever failed to expand the encoded value back
        into per-line specs, the running container would miss every probe name
        and the deploy would fail loudly here instead of going silently blind.
        """
        import time

        from common.console import warning
        from common.observability.probe_specs import (
            missing_probe_names,
            normalize_specs_text,
        )

        e = cls.env()
        host = e.get("VPS_HOST")
        if not host:
            warning("verify_runtime_applied: VPS_HOST unset; skipping runtime check")
            return None

        # The source of truth is the value this very deploy shipped (rendered
        # from the ProbeFacet registry by compose_env_base) — the compose file
        # only carries the ${INFRA_PROBE_SPECS} reference now.
        source_specs = normalize_specs_text(env_vars.get("INFRA_PROBE_SPECS", ""))
        # #543: the public-route group rides the same transport — verify it with
        # the same raw-equality discipline (a stale container must not pass).
        source_public = normalize_specs_text(
            env_vars.get("PUBLIC_ROUTE_PROBE_SPECS", "")
        )
        if not source_specs:
            # Fail-closed (#541): the renderer always produces probes (it raises on
            # an empty walk), so an empty deployed value here means the transport
            # dropped it — the fleet would run blind on DEFAULT_PROBE_SPECS' single
            # bridge probe. Never treat that as "nothing to verify".
            return (
                "deployed INFRA_PROBE_SPECS is empty — the registry renderer's "
                "output never reached the deploy env; refusing to report a blind "
                "probe fleet as a successful deploy"
            )

        ssh_user = e.get("VPS_SSH_USER") or "root"
        suffix = e.get("ENV_SUFFIX", "")
        container = f"platform-alerting-probes{suffix}"

        # Poll against a deadline: Dokploy recreates the container asynchronously,
        # so the new specs can take up to ~a minute to appear (longer under load).
        # A fixed 3 tries (~10s) raced the recreate and failed deploys whenever it
        # lagged; poll until the container carries the new specs or the window
        # elapses.
        deadline = time.monotonic() + 90
        last_err = ""
        while True:
            result = c.run(
                f"ssh {ssh_user}@{host} "
                f"'docker exec {container} printenv INFRA_PROBE_SPECS'",
                warn=True,
                hide=True,
            )
            if not result.failed:
                running_raw = (result.stdout or "").strip()
                missing = missing_probe_names(source_specs, running_raw)
                # Name-set coverage alone is NOT enough: the v1.1.33 staging deploy
                # FAILED on the Dokploy side yet passed this check, because the
                # stale (never-recreated) container still carried an equivalent
                # 21-probe set from the old compose literal. Require the container's
                # raw env value to equal what THIS deploy shipped (normalized) —
                # a container that was not recreated with this deploy's exact
                # config can no longer masquerade as verified.
                value_matches = normalize_specs_text(running_raw) == source_specs
                if not missing and value_matches:
                    # #543: same raw-equality discipline for the public-route
                    # group riding the same transport — only when one is declared.
                    if source_public:
                        pub = c.run(
                            f"ssh {ssh_user}@{host} "
                            f"'docker exec {container} printenv PUBLIC_ROUTE_PROBE_SPECS'",
                            warn=True,
                            hide=True,
                        )
                        pub_raw = (pub.stdout or "").strip() if not pub.failed else ""
                        if normalize_specs_text(pub_raw) != source_public:
                            last_err = (
                                f"{container} does not carry this deploy's exact "
                                "PUBLIC_ROUTE_PROBE_SPECS value (stale or dropped)"
                            )
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                return last_err
                            time.sleep(min(5, max(1, remaining)))
                            continue
                    success(
                        f"Runtime verified: {container} carries this deploy's exact "
                        "probe specs"
                    )
                    return None
                if not missing and not value_matches:
                    last_err = (
                        f"{container} carries an equivalent probe set but NOT this "
                        "deploy's exact INFRA_PROBE_SPECS value — the container was "
                        "not recreated with the new config (stale deploy)"
                    )
                else:
                    last_err = (
                        f"{container} is missing {len(missing)} probe(s) from the "
                        f"deployed INFRA_PROBE_SPECS ({', '.join(missing)}) — container "
                        "did not pick up the new config (likely not recreated)"
                    )
            else:
                last_err = (
                    f"could not read INFRA_PROBE_SPECS from {container}: "
                    f"{(result.stderr or 'docker exec failed').strip()}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return last_err
            time.sleep(min(5.0, remaining))


if shared_tasks:
    _tasks = make_tasks(AlertingDeployer, shared_tasks)
    status = _tasks["status"]
    sync = _tasks["sync"]
