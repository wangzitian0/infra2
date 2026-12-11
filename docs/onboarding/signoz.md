# SigNoz Deployment Guide

> **Scope**: pointers for the SigNoz stack and its first checks. Architecture, OTLP intake and alert rules: [`ops.observability.md`](../ssot/ops.observability.md).

## Overview

- Storage (ClickHouse and ZooKeeper): [`platform/03.clickhouse/README.md`](../../platform/03.clickhouse/README.md) and [`db.clickhouse.md`](../ssot/db.clickhouse.md).
- Application (query service, frontend, OTLP collector): [`platform/11.signoz/README.md`](../../platform/11.signoz/README.md).
- Both stacks are `env_shared` (`platform/03.clickhouse/deploy.py`, `platform/11.signoz/deploy.py`). Deploy: `python -m tools.deploy_v2 --help`. A production deploy follows Root section `Production reservation`.
- URLs: `common.core.environ.SERVICE_SUBDOMAINS` (key `signoz`) and `common.core.environ.otel_ingest_endpoint`.

## Troubleshooting

Container names: `common.core.environ.CONTAINERS` (keys `clickhouse` and `signoz`). The collector container: `platform/11.signoz/compose.yaml`.

- ClickHouse does not start: read the log of the ClickHouse container (`docker logs`). Then run `DEPLOY_ENV=production invoke clickhouse.status`.
- SigNoz returns 502: read the log of the SigNoz container. Then run `DEPLOY_ENV=production invoke clickhouse.status`.
- No OTLP data: read the log of the collector container. Then send a test trace: `DEPLOY_ENV=<env> invoke signoz.shared.test-trace`.
