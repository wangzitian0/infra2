# Alerting Bridge

Internal bridge that receives SigNoz Alertmanager webhook payloads and sends
them to Feishu as interactive cards, in the one pager layout every alert source
shares ([Reading an alert](#reading-an-alert)).

## Why This Exists

SigNoz webhook channels send Alertmanager-style JSON. Feishu has two supported
delivery modes:

- `feishu_webhook`: Feishu custom bot webhook.
- `feishu_app`: Feishu Open Platform app bot via `/open-apis/im/v1/messages`.

This service keeps Feishu secrets in Vault and exposes only an internal
Docker-network endpoint to SigNoz.

## Deployment

```bash
uv run invoke env.set FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/<token> --project=platform --env=<env> --service=alerting --type=root_vars
DEPLOY_ENV=<env> uv run invoke vault.setup-approle --project=platform --service=alerting
# Deploy Staging via deploy_v2; Production promotes via reconcile-iac-inputs.yml promote_prod=true
uv run python -m tools.deploy_v2 --service platform/alerting --type staging --iac-ref vX.Y.Z --domain zitian.party
uv run invoke alerting.status
```

For Feishu Open Platform app bot mode:

```bash
uv run invoke env.set ALERT_DELIVERY_MODE=feishu_app --project=platform --env=production --service=alerting --credential-type=root_vars
uv run invoke env.set FEISHU_APP_ID=cli_xxx --project=platform --env=production --service=alerting --credential-type=root_vars
uv run invoke env.set FEISHU_APP_SECRET=<secret> --project=platform --env=production --service=alerting --credential-type=root_vars
uv run invoke env.set FEISHU_CHAT_ID=<chat_id> --project=platform --env=<env> --service=alerting --credential-type=root_vars
DEPLOY_ENV=<env> uv run invoke vault.setup-approle --project=platform --service=alerting
uv run python -m tools.deploy_v2 --service platform/alerting --type staging --iac-ref vX.Y.Z --domain zitian.party
uv run invoke alerting.status
```

The image: CI builds `Dockerfile` on each push to `main` and pushes
`ghcr.io/wangzitian0/infra2-alerting:<full commit SHA>`. The bridge and the probe runner run
`infra2-alerting:${INFRA_IAC_REF:?}`, the commit that the deploy issues. `deploy_v2` waits for
that tag and stops when it does not come. If the push run of a commit failed, run
`gh workflow run platform-images.yml --ref main -f ref=<tag, branch or SHA>`.

Rollback limit: a release before #2061 has no commit tag, so a deploy of alerting at that
release (alone or in a batch) waits and fails until that manual run publishes its tag.
Seeded on 2026-11-26: `production/v3.2.12` and `v3.2.34`. At these releases the compose
still builds its image on the VPS (`build:`), so the seeded tag only clears the deploy
wait; the stack does not run it. Rules: `docs/ssot/ops.pipeline.md` §5.4.

1Password root vars are the long-lived source of truth. During
`alerting.pre-compose`, the deployer mirrors those fields into
`secret/platform/{env}/alerting` so the vault-agent can render runtime secrets.

The probe heartbeat URL/token are runtime-only config inputs: they participate in
`CONFIGURATION_SHA256` so rotation reconciles the service, but are excluded from the
secret-independent `IAC_SOURCE_CONFIG_HASH`. The drift workflow therefore does not
need 1Password access and cannot mistake a missing CI secret for production drift.

The bridge is internal only:

```text
http://platform-alerting${ENV_SUFFIX}:8080/signoz/webhook
```

## Files

| File | Purpose |
|------|---------|
| `compose.yaml` | x-infra2 source; the compiler adds the vault-agent sidecar (#1822 step B) |
| `Dockerfile` | Bridge and probe-runner image; CI publishes it as `ghcr.io/wangzitian0/infra2-alerting:<commit>` (`common/deploy/platform_images.py`) |
| `app.py` | Feishu alert bridge |
| `deploy.py` | Alerting deployer: probe facets, secret supply, runtime check |
| `env.manifest.json` | Secret keys; the vault-agent template renders from it |
| `shared_tasks.py` | `status`, SigNoz channel and rule tasks, `test_feishu` |
| `vault-policy.hcl` | Read-only policy for the alerting secret |
| `dashboard.json` | SigNoz dashboard |

The compiled text has no `vault-agent.hcl` or `secrets.ctmpl` file in git. Read it with
`python -m tools.compose_compile print platform/12.alerting/compose.yaml`.

## SigNoz Channel

Create the SigNoz API key first if needed:

```bash
uv run invoke signoz.shared.create-api-key
```

Then create the notification channel:

```bash
uv run invoke alerting.create-signoz-channel
```

If `BRIDGE_BASIC_AUTH_USERNAME` and `BRIDGE_BASIC_AUTH_PASSWORD` are present in
Vault, `create-signoz-channel` automatically includes them in the SigNoz webhook
channel.

To inspect the payload without mutating SigNoz:

```bash
uv run invoke alerting.print-channel-payload
```

## SigNoz Rule Automation

`platform/12.alerting` owns shared SigNoz alert automation only. Application
names are parameters; do not add app-specific tasks here.

Inspect the rule payload without mutating SigNoz:

```bash
uv run python -m invoke alerting.shared.print-log-error-rule-payload \
  --alert-name=ExampleBackendErrorLogs \
  --service-name=example-backend
```

Create or verify the internal channel and a reusable OTEL log error rule:

```bash
uv run python -m invoke alerting.shared.ensure-log-error-rule \
  --alert-name=ExampleBackendErrorLogs \
  --service-name=example-backend
```

## Secrets

Long-lived source: 1Password item `platform/{env}/alerting` (`root_vars`).
Runtime mirror: Vault path `secret/platform/{env}/alerting`.

| Key | Required | Purpose |
|---|---:|---|
| `ALERT_DELIVERY_MODE` | no | `feishu_webhook` (default) or `feishu_app` |
| `FEISHU_WEBHOOK_URL` | webhook mode | Feishu custom bot webhook URL |
| `FEISHU_APP_ID` | app mode | Feishu Open Platform app ID |
| `FEISHU_APP_SECRET` | app mode | Feishu Open Platform app secret |
| `FEISHU_CHAT_ID` | app mode | Target chat ID for app bot messages |
| `FEISHU_REPORT_CHAT_ID` | optional, app mode | Chat for `delivery=report` payloads (#903); unset = the pager chat. A report's card is titled `[报告]` either way (#905) |
| `FEISHU_API_BASE` | no | Defaults to `https://open.feishu.cn` |
| `BRIDGE_BASIC_AUTH_USERNAME` | no | Optional SigNoz webhook basic auth username |
| `BRIDGE_BASIC_AUTH_PASSWORD` | no | Optional SigNoz webhook basic auth password |

## Verification

```bash
uv run invoke alerting.status
uv run invoke alerting.test-feishu --message="Infra2 alert test"
uv run python -m invoke alerting.shared.ensure-log-error-rule \
  --alert-name=ExampleBackendErrorLogs \
  --service-name=example-backend \
  --dry-run
```

`test-feishu` sends a synthetic SigNoz-style alert through the bridge and should
result in a Feishu group message.

### Health and telemetry (#1209)

`init_service` of `infra2-sdk` serves one health route, `/health`. The bridge adds
no `/health` of its own. `/health` answers with the SDK report
(`{"status": "healthy", "checks": {...}, "reasons": [], "service": "platform-alerting"}`)
and 200 when the delivery config is valid. On invalid config, `/health` answers 200 with
`"status": "degraded"` and sanitized `"failed"` details, while `/health/feishu` answers
503 with the delivery error. Readers of `/health` are the container
healthcheck, the probe runner (`alert-bridge-http`), `invoke alerting.status` and the
out-of-band watchdog. `/health/feishu` (probed by `lark-delivery-http`) keeps
the delivery mode and the Feishu reachability.

`AlertingDeployer.telemetry_service_name = "platform-alerting"` makes the deploy issue
`OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES`. The compose passes them to the bridge
with `OTEL_EXPORTER_OTLP_ENDPOINT` and `ENV`, and the image installs the OpenTelemetry
packages. The bridge pages people, so a bad `OTEL_*` value never stops it. A bad endpoint
logs a warning and turns the export off.

## Reading an alert

Every page on the three converted surfaces — this bridge's card, the Cloudflare
Worker's text and the GitHub watchdog's text — shows the same fields in the same
order ([ops.observability.md §3.1](../../docs/ssot/ops.observability.md#31-推送格式905)):

| Field | What it says |
|---|---|
| 级别 | P0 / P1 / P2, from the `severity` label (`critical` / `error` / `warning`; unknown = P0) |
| 环境 | `environment` label |
| 对象 | full `service_id` + the probe, container, compose or check name |
| 现象 | a probe's target, expected and observed; else the source's `symptom`; else its summary with the evidence |
| 开始于 | when the failure started, shown in UTC+8 (`2026-09-24 15:48（UTC+8）`), and how long it has lasted |
| 影响 | the failure domain and what it means |
| 下一步 | the first thing to check |
| Runbook | the most specific runbook anchor for the alert or its failure domain |
| 日志 | container breakdowns only: the log line the reason came from and the last lines, redacted |

Labels, impacts, next steps and the causes and summaries the sources write are in
Chinese; commands, paths and identifiers stay verbatim, in backticks, and evidence
(probe readings, error text, HTTP bodies, log lines, GitHub check details) is shown
as captured. The title carries the highest level, the alert name, the environment
and the item count. The first 5 items are shown in full, the rest one line each (at
most 20, the others counted); when that does not fit, fewer are shown in full, then
recoveries become summary lines, then summary lines are cut from the end, so the
✅ 已恢复 section never goes first. The card is sized for the delivery mode that
sends it, on the UTF-8 body Feishu receives: a webhook takes 20 KB, the app bot
(production and staging) 30 KB; text stays within 3,500 characters. Every value is
plain text on the card, so an `<at>` tag or a markdown link in it is shown, not
followed; log tails and evidence are redacted (DSN passwords, bearer tokens, values
of secret/token/password names). A payload the renderer cannot handle — a malformed
time, a bug — still pages, as a minimal plain card (level, environment, object, raw
summary), and the error is logged. A RESOLVED card
(green) names each recovered object with its start, end and duration. A report
(`delivery=report`) is blue, titled `[报告]` and one line per item; the reports sent
through `deliver_infra2_report` get the same title.

Sources fill the fields from the Alertmanager payload: `labels` (`severity`,
`environment`, `service_id`, `component`, `failure_domain`, `probe_kind`),
`startsAt`/`endsAt`, and the annotations `symptom`, `target`/`expected`/`observed`,
`description`/`summary`, `container`/`compose`, `impact`, `next_step`,
`runbook_url` and `log_tail`. A SigNoz rule gets a specific runbook by adding a
`runbook_url` annotation.

## Out-of-band Watchdog

The bridge remains internal only. Whole-host and bridge-down detection is handled
primarily by `cloudflare/infra-watchdog`, which runs every 30 minutes from
Cloudflare Workers Cron and sends Feishu directly when infra2, public routing,
or the in-band probe runner cannot be trusted. `.github/workflows/ops-checks.yml`
is retained as a daily Worker/VPS audit and manual diagnostic path. It pages only
the failure classes the GitHub layer owns and reports the rest (#908, see
[ops.observability.md SOP-005B](../../docs/ssot/ops.observability.md)).

The bridge waits up to 300 seconds for `/secrets/.env` at startup, but it does
not require the vault-agent sidecar to stay Docker-healthy after the file is
rendered. This keeps alert delivery available even when vault-agent's own
stale-secret health check needs separate remediation.

Required Cloudflare Worker secrets:

- `FEISHU_WEBHOOK_URL` for webhook mode, or `FEISHU_APP_SECRET` for app bot mode
- `HEARTBEAT_TOKEN`
- `WATCHDOG_STATUS_TOKEN`

`WATCHDOG_STATUS_TOKEN` is stored in 1Password item
`Infra2/bootstrap/cloudflare-worker` and is synced to both Cloudflare Worker
secrets and GitHub Actions secrets:

```bash
status_token="$(
  env -u OP_SERVICE_ACCOUNT_TOKEN op item get \
    'bootstrap/cloudflare-worker' \
    --vault="$OP_VAULT_ID" \
    --fields label=WATCHDOG_STATUS_TOKEN \
    --reveal
)"
worker_api_token="$(
  env -u OP_SERVICE_ACCOUNT_TOKEN op item get \
    'bootstrap/cloudflare-worker' \
    --vault="$OP_VAULT_ID" \
    --fields label=CLOUDFLARE_WORKER_API_TOKEN \
    --reveal
)"

printf '%s' "$status_token" | \
  (cd ../../cloudflare/infra-watchdog && \
    CLOUDFLARE_API_TOKEN="$worker_api_token" \
    wrangler secret put WATCHDOG_STATUS_TOKEN)

printf '%s' "$status_token" | \
  gh secret set INFRA2_WATCHDOG_WORKER_STATUS_TOKEN --repo wangzitian0/infra2

unset status_token worker_api_token
```

For app bot mode, configure Worker vars:

- `ALERT_DELIVERY_MODE=feishu_app`
- `FEISHU_APP_ID`
- `FEISHU_CHAT_ID`
- `FEISHU_API_BASE`: optional, defaults to `https://open.feishu.cn`

Required Cloudflare Worker KV binding:

- `WATCHDOG_STATE`

The in-band probe runner publishes heartbeat to the Worker when these alerting
environment variables are configured:

- `INFRA_PROBE_HEARTBEAT_URL`
- `INFRA_PROBE_HEARTBEAT_TOKEN`
- `ENV`: the compose file passes it without a fallback default (#1208, #1236). See "Probe environment" below.
- `INFRA_PROBE_HEARTBEAT_NAME`: defaults to
  `platform-alerting-probes${ENV_SUFFIX}`

Each loop posts a liveness ping (`"liveness": true`) before the probes and the
loop verdict (`ok`) after them. Since contract v2 (#903, `"schema": 2`) `ok` is the
probe loop's own health — false only when a group run raised, the state save failed,
or a send that is still pending failed its bridge delivery (cleared once the retry
lands or the stream has nothing left to send), with `detail` naming which — and a failing
probe no longer flips it. Every post also carries `last_delivery_ok_at` (epoch
seconds of the last bridge 2xx, 0 if none) and `failing_public_routes`: the sorted
public-route probes that are failing in that loop AND whose page the runner delivered
and has not resolved. The Worker stands down its own entrypoint page for exactly these,
so the list is empty before the debounce threshold, while a page is undelivered, and
during maintenance. The Worker never lets the liveness
ping change the stored verdict, and it budgets its KV writes per heartbeat key (see
[`cloudflare/infra-watchdog/README.md`](../../cloudflare/infra-watchdog/README.md#free-quota-safety)).
The `(env, name)` pair must be listed in the Worker's `WATCHDOG_HEARTBEATS_JSON`;
any other name is refused with HTTP 404.

The same runner also owns synthetic closure probes:

- `signoz-roundtrip`: writes an OTLP log and queries SigNoz ClickHouse for the
  nonce.
- `openpanel-roundtrip`: writes an OpenPanel `/track` event and queries
  OpenPanel ClickHouse for the nonce.

The 6h real-send `alert-delivery-canary` was retired (#425 T3) — proving the
bridge→Feishu path with a periodic *alert* is the anti-pattern #425 forbids. The
path is now covered without channel noise by `lark-delivery-http` (bridge config
valid + Feishu reachable, no real post), the Cloudflare Worker paging on an
unhealthy probe-runner heartbeat, the daily GitHub audit's bridge `/health` report
line, the daily reports' own Feishu delivery, and real alerts.

Optional tuning:

- `OBS_ROUNDTRIP_INTERVAL_SECONDS`: defaults to `300`
- `OBS_ROUNDTRIP_QUERY_WAIT_SECONDS`: defaults to `30`
- `INFRA_IAC_REF`: the deploy issues it (full infra2 SHA). The `signoz-roundtrip` probe reports it as `service.version` and `infra.iac.ref` on its canary log. Without it, `service.version` is `unknown` (#1452)
- `ALERT_DELIVERY_CANARY_INTERVAL_SECONDS`: defaults to `21600`

Required GitHub repository secrets for fallback SSH diagnostics:

- `INFRA2_OUT_OF_BAND_ALERT_DELIVERY_MODE`: `feishu_webhook` or `feishu_app`
- `INFRA2_WATCHDOG_WORKER_STATUS_TOKEN`
- `INFRA2_WATCHDOG_SSH_HOST`
- `INFRA2_WATCHDOG_SSH_USER`
- `INFRA2_WATCHDOG_SSH_PRIVATE_KEY`

For `feishu_webhook` mode:

- `INFRA2_OUT_OF_BAND_FEISHU_WEBHOOK_URL`

For `feishu_app` mode:

- `INFRA2_OUT_OF_BAND_FEISHU_APP_ID`
- `INFRA2_OUT_OF_BAND_FEISHU_APP_SECRET`
- `INFRA2_OUT_OF_BAND_FEISHU_CHAT_ID`
- `INFRA2_OUT_OF_BAND_FEISHU_API_BASE`: optional, defaults to `https://open.feishu.cn`

For the daily report of checks it does not page (the same app bot and reports chat
as the other daily reports; passed to the "Run watchdog" step only):

- `INFRA2_REPORTS_FEISHU_APP_ID`
- `INFRA2_REPORTS_FEISHU_APP_SECRET`
- `INFRA2_REPORTS_FEISHU_CHAT_ID`

A missing report secret pages as a watchdog configuration failure: the
report-only findings would otherwise reach no one.

Optional repository variables:

- `INFRA2_WATCHDOG_HTTP_TARGETS`: newline-separated `name|url|status_csv`
  (replaces the defaults; a target the registry does not mark `type: report` pages)
- `INFRA2_WATCHDOG_WORKER_STATUS_URL`: defaults to the deployed Worker
  `/status` endpoint.
- `INFRA2_WATCHDOG_SSH_TARGETS`: newline-separated `name|command|expected_text`
- `INFRA2_WATCHDOG_SSH_PORT`: defaults to `22`
- `INFRA2_WATCHDOG_ENABLE_FALLBACK_ISSUE`: defaults to `1`; when Feishu delivery fails, create a fallback GitHub issue
- `INFRA2_WATCHDOG_FALLBACK_ISSUE_LABEL`: defaults to `watchdog-alert-fallback`

When `.github/workflows/ops-checks.yml` cannot deliver to Feishu, it records
`watchdog.delivery.failure` and creates a GitHub issue fallback (label:
`watchdog-alert-fallback`) so alert loss is observable and actionable.

Independently of delivery, the watchdog job's last step
(`tools/watchdog_issue_trail.py`, truealpha#876) keeps one GitHub issue per red
paging check (report-only checks never open one, and an issue whose check no
longer reports is closed once every step recorded completely, #908), titled exactly
`ops-checks watchdog is red: <check>` (label `incident`):
a red run opens it or comments on the open one, and the next green scheduled run
(or a plain `workflow_dispatch` on `main`) comments and closes it. A step that
recorded no verdict is itself red. Drills and branch dispatches open/comment but
never close; `dry_run` and `ssh_targets_override` runs write nothing.

The job also checks every scheduled workflow of the estate repositories
(`estate-scheduler-liveness`, #1432; truealpha's own `scheduler-liveness` workflow
no longer exists): red when one is disabled, its newest scheduled
run is older than 2 x its own largest cron gap + 1 h, it never ran and its
file is older than that, or a read fails. Drill it with `workflow_dispatch`
`task=out-of-band-watchdog`, `peer_liveness_bound_cap_hours=0`: the check goes red,
Feishu is paged and the issue is opened; the next scheduled run, or a dispatch
on `main` without the cap, closes it.

Weekly summary is generated by `.github/workflows/ops-checks.yml`
(Monday UTC), but it targets only runs that include the out-of-band watchdog job
(`Check infra2 host and alert bridge`). It excludes the deploy guard audit and
other ops-checks tasks before reviewing structured watchdog logs. The digest reviews alert recall evidence (`watchdog.delivery.success`,
`watchdog.delivery.failure`, fallback issue URLs, missing evidence) and reports
failure-domain distribution before delivering through the same Feishu mode. Use
`workflow_dispatch` + `dry_run=true` for safe preview.

Cloudflare checks only what the VPS cannot report about itself (#904): the
production probe-runner heartbeat (stale, or `ok=false`) and one external
entrypoint per product; every other public route is probed in-band here, and the
staging heartbeat is shown on the Worker's `/status` without paging. The daily
GitHub audit pages on: Cloudflare Worker liveness via `/status` (last run within the
Worker's own `WATCHDOG_STATUS_MAX_AGE_SECONDS` and delivered), the production
off-host backup, the restore rehearsal, the estate scheduler liveness
(every scheduled workflow still ticking), failures of its own configuration, and any check the signal
registry does not mark `type: report`. It reports, without paging: the public
Dokploy entrypoint, SSH reachability, Docker daemon reachability, container
health, the `platform-alerting` in-container `/health` endpoint, the staging
backup, Dokploy compose/application status (an `error` is listed as stale only
when that unit's own containers run healthy on the current `CONFIGURATION_SHA256`),
and the findings the Worker already delivered.
The closed-loop boundary is explicit: host/route/alert-delivery failures
are machine-audited. SigNoz/OpenPanel now also have synthetic write-then-query
round-trips, while app-specific post-deploy telemetry proof remains an
operator/runbook query.
Worker config-preflight failures are surfaced separately so malformed JSON or
other config-parse errors cannot look like a public route outage.
Cloudflare alert dedupe keys on stable failure identity plus failure domain, so
heartbeat age or other volatile details do not turn the same incident into a
fresh alert every cron tick.
Every internal probe, Cloudflare target, SigNoz rule, deploy-queue alert and
container-breakdown alert uses `ServiceIdentity v1` labels. The stable routing
coordinate is `(environment, service_id, component, failure_domain)`; volatile
container IDs and error details stay in annotations. Legacy containers are
resolved from Compose labels through the service registry and surface as
`infra/unregistered` when no unique match exists.
IaC Runner, S3 (Object Storage), Postgres, Redis, and application dependency health remain
service-level signals handled in-band through SigNoz and this bridge.

A container breakdown pages **once**. While the incident continues unchanged it is not
re-paged: it accrues into the chronic digest (`ContainerBreakdownChronic`, warning, once
per digest window). It pages again only when the cause changes — `unhealthy` becoming
`restarting`, or a different reason read out of the logs — or when it resolves. A
container that breaks again *within* the stay-resolved floor after that RESOLVED does not
page either: it is chronic, and the digest is where it appears.
`BREAKDOWN_RENOTIFY_SECONDS` defaults to `0` for exactly that; a positive value restores
periodic re-notification. The old 1800s default put 31 identical critical pages on the
pager in 24 hours for one broken preview container, which stayed broken throughout.

## Infra Service Probes

`infra-probe-runner` runs beside the bridge and checks core infra dependencies
from inside the Dokploy network. Failures are converted into SigNoz-compatible
payloads and posted to the bridge.

Default internal probe coverage:

- Dokploy internal HTTP endpoint
- Vault internal health endpoint
- S3 (Object Storage) internal live endpoint
- Authentik internal health endpoint
- SigNoz internal frontend/query path
- Alert bridge `/health`
- platform Postgres TCP readiness
- platform Redis TCP readiness
- ClickHouse `/ping`

Probe spec format:

```text
name|kind|target|expected|severity|timeout_seconds
```

Dry-run:

```bash
ENV=staging INFRA_PROBE_DRY_RUN=1 uv run python tools/infra_probe_runner.py --once --json
```

### Probe environment

Every probe module takes its environment from `resolve_probe_environment()` in
`common/observability/probe_environment.py` (#1208). There is no default. The first
variable with a value decides, in this order:

`OBS_ROUNDTRIP_ENV` (round-trip probe only), `INFRA_ENVIRONMENT`, `ENV`, `DEPLOY_ENV`.

The value must name `production`, `staging`, `preview` or a preview slot such as
`branch-main`. `prod` means `production`. When no variable has a value, or the value is
unknown, the runner exits with `EX_CONFIG` and the round-trip probe reports
`roundtrip-misconfigured`. Neither one pages as production.

Heartbeat dry-run is intentionally disabled: `INFRA_PROBE_DRY_RUN=1` does not
write alert state or post heartbeat.

### Public-route probes

`PUBLIC_ROUTE_PROBE_SPECS` (rendered from each service's `PublicRouteFacet`) probes
every public route in-band and pages `InfraPublicRouteProbeFailed`. The health route
of an App is a `health` probe: HTTP 200 with a body `status` other than healthy fails
it, and the card shows the observed status (for example `200:degraded`). The Cloudflare
Worker also GETs one external entrypoint per product and pages it only when the VPS
has not (see `cloudflare/infra-watchdog/README.md`). Read the card's 影响 line first:

- `[service-or-route]`: the route or the service behind it is failing. Reproduce with
  `curl -sS -m 10 -o /dev/null -w '%{http_code}' <url>` from the VPS and from outside,
  then read the service's container logs and compare with the latest deployment.
- `[probe-client-blocked]`: the edge refused the probe itself (`error code: 1010`).
  The service may be fine; find the Cloudflare security rule that blocked the probe
  and allow the probe's User-Agent. Until then the route is not watched.

### Host resource probes

The production runner probes the shared host itself: `host-cpu`, `host-mem` (both
`warning`, P2) and `host-disk` (`critical`, P0), each paging above its percentage
ceiling with its own failure domain (`host-cpu`, `host-mem`, `host-disk`), so the card
says what the host is short of rather than pointing at a service.

- `host-disk`: follow [Disk full](../../docs/runbooks/infra022-p0.md#disk-full):
  `du -xhd1 /data | sort -h`, `docker system df`, and the disk guardian's timer.
- `host-mem`: `free -h` and `docker stats --no-stream` for the largest consumers; a
  container killed for memory follows
  [Container killed](../../docs/runbooks/infra022-p0.md#container-killed).
- `host-cpu`: `top -o %CPU` and `docker stats --no-stream`; a busy-looping `dockerd`
  is a known cause.

The same runner round also sends host and Postgres-container pressure to SigNoz as facts
(never as an alert): `docs/ssot/ops.observability.md` §4.5b. Its log line shows
`pressure sent, <n> points, postgres <k>/6`; a `postgres` count below 6 names what it could not read.

### Failing round-trips: two lanes (#726)

`command` probes (the `signoz-roundtrip` / `openpanel-roundtrip` round-trips) fail
into one of two streams per probe group:

- `InfraServiceProbeFailed`, at the probe's declared severity, like every other
  probe. `signoz-roundtrip` is declared `critical` (P0) and `openpanel-roundtrip`
  `error` (P1), as is its cascade root `openpanel-api-http`: those failures lose
  data (`docs/ssot/ops.observability.md` §3/§5). A payload that covers several
  failing probes carries the most severe of their severities
  (`common.observability.probes.group_severity`), not the first one's. A round-trip that
  has passed at least once since the runner started goes here as soon as it fails. One that has **never** passed goes here after
  `INFRA_PROBE_NEVER_GREEN_ESCALATION_FAILURES` (3) consecutive failed runs spanning
  `INFRA_PROBE_NEVER_GREEN_ESCALATION_SECONDS` (900). A failing round-trip re-runs
  on every 60 s loop, so both limits apply. The probe runner logs
  `probe-runner escalated probe=<name> ...` once when that happens.
- `InfraProbeMisconfigured` (`<group>:misconfigured`, always `warning`):
  - A round-trip that exited `EX_CONFIG` (78) because its own configuration is
    missing (no OpenPanel client id for the environment, an invalid URL) stays
    here for as long as the problem lasts, even if it passed before.
  - A never-passed failure also waits here during the 15-minute grace period.
    Its description starts with `自 probe runner 启动以来从未通过` (it has not
    passed since the probe runner started) and names the stream it will move to.

The grace period used to be permanent. A runner recreated during the 2026-09-15/16
OpenPanel `NOSCRIPT` outage reported `openpanel-roundtrip` as "misconfigured" while
every `/track` failed. `openpanel-api-http` stayed green because OpenPanel's
`/healthcheck` does not use Redis scripts.

The round-trip state (`OBS_ROUNDTRIP_STATE_FILE`) only throttles successes (a pass
suppresses the next runs for `OBS_ROUNDTRIP_INTERVAL_SECONDS`, reported as
`mode=suppressed`). Failures are never throttled. The runner's own state file
(`INFRA_PROBE_STATE_FILE`) holds `ever_succeeded` and the per-probe `never_green`
failure streaks. Both files live on the `probe-state` named volume
(`/var/lib/infra-probe-state`), not in the container's `/tmp` (#960): a recreated
runner keeps what the old one had paged (`paged` / `failing_since`, so it can send
the RESOLVED), its debounce counters, `last_delivery_ok_at` and `ever_succeeded`.
"Never passed since the runner started" therefore means since the state began
(first deploy, a new probe, or a wiped volume), not since the container started.
