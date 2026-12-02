"""Internal SigNoz to Feishu alert bridge."""

from __future__ import annotations

import base64
import json
import os
import secrets
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from infra2_sdk.service import ProbeResult, init_service, serve
from pydantic import BaseModel, ConfigDict, Field

from common.alerting import (
    AlertingError,
    build_feishu_alert_card,
    deliver_feishu_app_card,
    deliver_feishu_card,
    feishu_host_reachable,
    is_report_payload,
    redacted_app_config,
    redacted_url,
    validate_feishu_api_base,
    validate_feishu_webhook_url,
)

HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "8080"))
MAX_BODY_BYTES = 512 * 1024
# The container healthcheck waits 3 s for /health (compose.yaml). The SDK default of 10 s is
# above that. The delivery config check is local, so 2 s is long enough.
READINESS_TIMEOUT_SECONDS = 2.0


class RequestBodyError(ValueError):
    def __init__(self, status_code: int, payload: dict[str, Any]):
        super().__init__(payload["status"])
        self.status_code = status_code
        self.payload = payload


def _is_basic_auth_valid(header: str | None) -> bool:
    username = os.getenv("BRIDGE_BASIC_AUTH_USERNAME", "")
    password = os.getenv("BRIDGE_BASIC_AUTH_PASSWORD", "")
    if not username and not password:
        return True
    if not header:
        return False
    expected = "Basic " + base64.b64encode(
        f"{username}:{password}".encode("utf-8")
    ).decode("ascii")
    return secrets.compare_digest(header, expected)


def _alerting_readiness_checker() -> ProbeResult:
    try:
        _ = _validate_delivery_config()
        return ProbeResult(name="delivery", ok=True, detail="delivery config valid")
    except Exception as exc:
        return ProbeResult(name="delivery", ok=False, detail=str(exc))


class FeishuHealthResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str
    reachable: bool
    mode: str


class FeishuHealthErrorResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str
    detail: str | None = None
    error: str | None = None
    mode: str | None = None


class SigNozAlertPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: str | None = None
    commonLabels: dict[str, Any] = Field(default_factory=dict)
    alerts: list[dict[str, Any]] = Field(default_factory=list)


class WebhookAcceptedResponse(BaseModel):
    status: str = "accepted"
    feishu: dict[str, Any]


class WebhookErrorResponse(BaseModel):
    status: str
    error: str | None = None


for _schema_model in (
    FeishuHealthResponse,
    FeishuHealthErrorResponse,
    SigNozAlertPayload,
    WebhookAcceptedResponse,
    WebhookErrorResponse,
):
    _schema_model.model_rebuild(_types_namespace=globals())


_basic_security = HTTPBasic(auto_error=False)


# FastAPI service with the infra2_sdk standard runtime.
# init_service mounts /livez and /health. /health is the SDK report.
# _alerting_readiness_checker is its one check: a bad delivery config gives 503.
# init_service starts OpenTelemetry when the deploy issued the endpoint (#1209).
# The bridge pages people. A bad OTEL_* value is logged and never stops it.
# For that reason the call passes strict_otel=False.
# The SDK default is strict from 3.4.0, so the call must not rely on the default.
fastapi_app = FastAPI(title="platform-alerting")
init_service(
    fastapi_app,
    name="platform-alerting",
    checks={"delivery": _alerting_readiness_checker},
    strict_otel=False,
    check_timeout_seconds=READINESS_TIMEOUT_SECONDS,
    cache_seconds=0.0,
)


def _custom_openapi() -> dict[str, Any]:
    if fastapi_app.openapi_schema:
        return fastapi_app.openapi_schema
    schema = get_openapi(
        title=fastapi_app.title,
        version=fastapi_app.version,
        routes=fastapi_app.routes,
    )
    schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    schemas.setdefault("SigNozAlertPayload", SigNozAlertPayload.model_json_schema())
    fastapi_app.openapi_schema = schema
    return schema


fastapi_app.openapi = _custom_openapi  # type: ignore[method-assign]


@fastapi_app.get(
    "/health/feishu",
    include_in_schema=True,
    tags=["Observability"],
    response_model=FeishuHealthResponse,
    responses={
        200: {"model": FeishuHealthResponse},
        503: {"model": FeishuHealthErrorResponse},
    },
)
def health_feishu() -> JSONResponse:
    try:
        metadata = _validate_delivery_config()
    except AlertingError as exc:
        return JSONResponse(
            status_code=503, content={"status": "degraded", "error": str(exc)}
        )
    if not _feishu_reachable():
        return JSONResponse(
            status_code=503,
            content={
                "status": "unreachable",
                "detail": "feishu host TCP 443",
                **metadata,
            },
        )
    return JSONResponse(
        status_code=200, content={"status": "ok", "reachable": True, **metadata}
    )


@fastapi_app.post(
    "/signoz/webhook",
    include_in_schema=True,
    status_code=202,
    tags=["Webhook"],
    response_model=WebhookAcceptedResponse,
    responses={
        202: {"model": WebhookAcceptedResponse},
        400: {"model": WebhookErrorResponse},
        401: {"model": WebhookErrorResponse},
        411: {"model": WebhookErrorResponse},
        413: {"model": WebhookErrorResponse},
        502: {"model": WebhookErrorResponse},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/SigNozAlertPayload"}
                }
            },
        }
    },
)
async def signoz_webhook(
    request: Request,
    _credentials: HTTPBasicCredentials | None = Depends(_basic_security),
) -> JSONResponse:
    if not _is_basic_auth_valid(request.headers.get("authorization")):
        return JSONResponse(status_code=401, content={"status": "unauthorized"})

    cl_header = request.headers.get("content-length")
    try:
        _ = _parse_content_length(cl_header)
    except RequestBodyError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.payload)

    raw_body = await request.body()
    if not raw_body:
        return JSONResponse(status_code=400, content={"status": "empty_payload"})
    if len(raw_body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"status": "payload_too_large"})

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(status_code=400, content={"status": "invalid_json"})

    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"status": "invalid_payload"})

    report = is_report_payload(payload)
    try:
        card = build_feishu_alert_card(payload, delivery_mode=_delivery_mode())
        # _deliver blocks on the Feishu HTTP call (10 s timeout). Run it in a worker
        # thread: a blocked event loop would hold /health and the container
        # healthcheck could restart the bridge while it sends a page (#1222).
        response = await run_in_threadpool(_deliver, card, report=report)
    except AlertingError as exc:
        return JSONResponse(
            status_code=502,
            content={"status": "delivery_failed", "error": str(exc)},
        )

    labels = payload.get("commonLabels")
    labels = labels if isinstance(labels, dict) else {}
    alerts = payload.get("alerts")
    alert_count = len(alerts) if isinstance(alerts, list) else 0
    print(
        f"alert-bridge delivered status={payload.get('status', '?')} "
        f"alertname={labels.get('alertname', '?')} "
        f"severity={labels.get('severity', '?')} "
        f"alerts={alert_count} "
        f"delivery={_route(report)}",
        flush=True,
    )
    return JSONResponse(
        status_code=202, content={"status": "accepted", "feishu": response}
    )


# Standard ASGI entrypoint
app = fastapi_app


def main() -> None:
    print(
        f"alert bridge starting on {HOST}:{PORT} with FastAPI and infra2_sdk",
        flush=True,
    )
    serve(fastapi_app, host=HOST, port=PORT, log_level="info")


def _delivery_mode() -> str:
    return (os.getenv("ALERT_DELIVERY_MODE") or "feishu_webhook").strip()


def _feishu_reachable() -> bool:
    """TCP-reachability of the configured Feishu host (no message sent)."""
    mode = _delivery_mode()
    if mode == "feishu_webhook":
        return feishu_host_reachable(os.getenv("FEISHU_WEBHOOK_URL", ""))
    if mode == "feishu_app":
        return feishu_host_reachable(
            os.getenv("FEISHU_API_BASE", "https://open.feishu.cn")
        )
    return False


def _validate_delivery_config() -> dict[str, Any]:
    mode = _delivery_mode()
    if mode == "feishu_webhook":
        webhook_url = os.getenv("FEISHU_WEBHOOK_URL", "")
        validate_feishu_webhook_url(webhook_url)
        return {"mode": mode, "webhook": redacted_url(webhook_url)}
    if mode == "feishu_app":
        app_id = os.getenv("FEISHU_APP_ID", "")
        chat_id = os.getenv("FEISHU_CHAT_ID", "")
        api_base = os.getenv("FEISHU_API_BASE", "https://open.feishu.cn")
        validate_feishu_api_base(api_base)
        if not app_id or not os.getenv("FEISHU_APP_SECRET") or not chat_id:
            raise AlertingError(
                "FEISHU_APP_ID, FEISHU_APP_SECRET, and FEISHU_CHAT_ID are required"
            )
        return {
            "mode": mode,
            "app": redacted_app_config(app_id, chat_id, api_base),
            "report_route": "report-chat" if _report_chat_id() else "pager-fallback",
        }
    raise AlertingError(f"Unsupported ALERT_DELIVERY_MODE: {mode}")


def _parse_content_length(raw_value: str | None) -> int:
    if raw_value is None:
        raise RequestBodyError(411, {"status": "length_required"})
    try:
        content_length = int(raw_value)
    except ValueError as exc:
        raise RequestBodyError(400, {"status": "invalid_content_length"}) from exc
    if content_length <= 0:
        raise RequestBodyError(400, {"status": "empty_payload"})
    if content_length > MAX_BODY_BYTES:
        raise RequestBodyError(413, {"status": "payload_too_large"})
    return content_length


def _report_chat_id() -> str:
    """The optional report chat (#903); app mode only — a webhook is bound to one chat."""
    if _delivery_mode() != "feishu_app":
        return ""
    return os.getenv("FEISHU_REPORT_CHAT_ID", "").strip()


def _route(report: bool) -> str:
    if not report:
        return "page"
    return "report-chat" if _report_chat_id() else "report-pager-fallback"


def _deliver(card: dict[str, Any], *, report: bool = False) -> dict[str, Any]:
    """Send ``card``; a report goes to the report chat when there is one.

    Nothing is dropped: without FEISHU_REPORT_CHAT_ID a report still reaches the pager
    chat. Its card is titled ``[报告]`` either way (``build_feishu_alert_card``, #905),
    so it does not read as a page.
    """
    mode = _delivery_mode()
    report_chat_id = _report_chat_id() if report else ""
    if mode == "feishu_webhook":
        return deliver_feishu_card(os.getenv("FEISHU_WEBHOOK_URL", ""), card)
    if mode == "feishu_app":
        return deliver_feishu_app_card(
            app_id=os.getenv("FEISHU_APP_ID", ""),
            app_secret=os.getenv("FEISHU_APP_SECRET", ""),
            chat_id=report_chat_id or os.getenv("FEISHU_CHAT_ID", ""),
            card=card,
            api_base=os.getenv("FEISHU_API_BASE", "https://open.feishu.cn"),
        )
    raise AlertingError(f"Unsupported ALERT_DELIVERY_MODE: {mode}")


if __name__ == "__main__":
    main()
