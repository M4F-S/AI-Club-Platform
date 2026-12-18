"""VPS telemetry, 4-layer cron center, briefing inbox, VAPID push, and internal alert routes."""

from __future__ import annotations

import secrets
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.adapters.ops_copilot import (
    ALLOWED_CRON_ACTIONS,
    ALLOWED_HERMES_CRON_AGENTS,
    ALLOWED_RESTART_AGENTS,
)
from app.auth import (
    Principal,
    extract_client_ip,
    record_audit,
    require_principal,
    require_step_up,
)
from app.config import Settings
from app.db import Database
from app.routers import raise_http_for_hub_error
from app.scrubber import scrub_secrets
from app.services.cron_collector import CronCollector, serialize_cron_job
from app.services.inbox_push import InboxPushService
from app.services.vps_metrics import VpsMetricsService, serialize_snapshot

router = APIRouter(prefix="/api", tags=["ops"])

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})
_PROXY_FORWARD_HEADERS: tuple[str, ...] = ("x-forwarded-for", "x-real-ip", "forwarded")


class PushKeysPayload(BaseModel):
    p256dh: str = Field(min_length=1, max_length=512)
    auth: str = Field(min_length=1, max_length=256)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)
    keys: PushKeysPayload | None = None
    p256dh: str | None = Field(default=None, max_length=512)
    auth: str | None = Field(default=None, max_length=256)


class InternalAlertRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=16_000)
    severity: Literal["info", "warning", "critical"] = "warning"
    source_layer: str = Field(default="internal", max_length=64)
    owner: str = Field(default="system", max_length=64)
    dedup_key: str | None = Field(default=None, max_length=256)
    link_url: str = Field(default="", max_length=512)


@router.get("/ops/metrics")
async def get_vps_metrics(
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return current non-blocking VPS telemetry and Docker/systemd unit health."""
    del principal
    service: VpsMetricsService = request.app.state.vps_metrics_service
    snapshot = await service.sample_current()
    return serialize_snapshot(snapshot)


@router.get("/ops/metrics/history")
async def get_vps_metrics_history(
    request: Request,
    hours: int = Query(default=24, ge=1, le=168),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return persisted metrics history points for sparklines and charts."""
    del principal
    service: VpsMetricsService = request.app.state.vps_metrics_service
    points = await service.get_history(hours=hours)
    return {"hours": hours, "points": points}


@router.post("/ops/agents/{agent_id}/restart")
async def restart_fleet_agent(
    agent_id: str,
    request: Request,
    principal: Principal = Depends(require_step_up),
) -> dict[str, Any]:
    """Restart one enum-locked fleet agent (`toy..pencil`, `belya`, `almaz`) with step-up MFA."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    service: VpsMetricsService = request.app.state.vps_metrics_service
    client_ip = extract_client_ip(request, settings)

    if agent_id not in ALLOWED_RESTART_AGENTS:
        async with db.connect() as conn:
            await record_audit(
                conn,
                "ops.restart_agent",
                user_id=principal.user_id,
                username=principal.username,
                target=agent_id[:128],
                ip_address=client_ip,
                status_label="rejected",
                detail={"reason": "agent_not_in_allowlist"},
            )
            await conn.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid agent_id {agent_id!r}; allowed: {list(ALLOWED_RESTART_AGENTS)}",
        )

    try:
        result = await service.restart_agent(agent_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=scrub_secrets(str(exc), extra_secrets=settings.configured_secrets()),
        ) from exc
    except Exception as exc:
        safe_err = scrub_secrets(str(exc), extra_secrets=settings.configured_secrets())
        async with db.connect() as conn:
            await record_audit(
                conn,
                "ops.restart_agent",
                user_id=principal.user_id,
                username=principal.username,
                target=agent_id,
                ip_address=client_ip,
                status_label="error",
                detail={"error": safe_err},
            )
            await conn.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=safe_err
        ) from exc

    async with db.connect() as conn:
        await record_audit(
            conn,
            "ops.restart_agent",
            user_id=principal.user_id,
            username=principal.username,
            target=agent_id,
            ip_address=client_ip,
            status_label="ok",
            detail=result,
        )
        await conn.commit()
    return result


@router.get("/crons")
async def list_crons(
    request: Request,
    layer: Literal["hermes", "c99", "systemd", "host_cron"] | None = Query(default=None),
    owner: str | None = Query(default=None, max_length=128),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """List normalized scheduled jobs across all 4 VPS cron layers."""
    del principal
    collector: CronCollector = request.app.state.cron_collector
    all_jobs = await collector.list_all_jobs()
    counts = {
        "total": len(all_jobs),
        "hermes": sum(1 for j in all_jobs if j.layer == "hermes"),
        "c99": sum(1 for j in all_jobs if j.layer == "c99"),
        "systemd": sum(1 for j in all_jobs if j.layer == "systemd"),
        "host_cron": sum(1 for j in all_jobs if j.layer == "host_cron"),
    }
    filtered = all_jobs
    if layer is not None:
        filtered = [j for j in filtered if j.layer == layer]
    if owner is not None and owner.strip():
        clean_owner = owner.strip()
        filtered = [j for j in filtered if j.owner == clean_owner]
    return {
        "jobs": [serialize_cron_job(j) for j in filtered],
        "counts": counts,
    }


@router.get("/crons/{job_uid}/output")
async def get_cron_job_output(
    job_uid: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return full scrubbed latest output report and execution history for a cron job."""
    del principal
    settings: Settings = request.app.state.settings
    collector: CronCollector = request.app.state.cron_collector
    try:
        return await collector.get_job_output(job_uid)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=scrub_secrets(str(exc), extra_secrets=settings.configured_secrets()),
        ) from exc
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)


@router.post("/crons/hermes/{agent_id}/{job_id}/{action}")
async def control_hermes_cron(
    agent_id: str,
    job_id: str,
    action: str,
    request: Request,
    principal: Principal = Depends(require_step_up),
) -> dict[str, Any]:
    """Pause, resume, or trigger a Hermes cron job (step-up MFA required + audited)."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    collector: CronCollector = request.app.state.cron_collector
    client_ip = extract_client_ip(request, settings)

    if agent_id not in ALLOWED_HERMES_CRON_AGENTS or action not in ALLOWED_CRON_ACTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Invalid Hermes cron control target agent={agent_id!r}, action={action!r}"
            ),
        )

    try:
        result = await collector.control_hermes_job(agent_id, job_id, action)
    except Exception as exc:
        safe_err = scrub_secrets(str(exc), extra_secrets=settings.configured_secrets())
        async with db.connect() as conn:
            await record_audit(
                conn,
                f"cron.hermes.{action}",
                user_id=principal.user_id,
                username=principal.username,
                target=f"{agent_id}:{job_id[:128]}",
                ip_address=client_ip,
                status_label="error",
                detail={"error": safe_err},
            )
            await conn.commit()
        raise_http_for_hub_error(exc, settings)

    async with db.connect() as conn:
        await record_audit(
            conn,
            f"cron.hermes.{action}",
            user_id=principal.user_id,
            username=principal.username,
            target=f"{agent_id}:{job_id}",
            ip_address=client_ip,
            status_label="ok",
            detail=result,
        )
        await conn.commit()
    return result


@router.get("/inbox")
async def list_inbox(
    request: Request,
    unread_only: bool = Query(default=False),
    severity: Literal["info", "warning", "critical"] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """List proactive briefing and incident inbox items newest-first."""
    del principal
    service: InboxPushService = request.app.state.inbox_push_service
    return await service.list_items(
        unread_only=unread_only,
        severity=severity,
        limit=limit,
        offset=offset,
    )


@router.post("/inbox/{item_id}/read")
async def mark_inbox_item_read(
    item_id: int,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Mark a single briefing inbox item as read."""
    del principal
    service: InboxPushService = request.app.state.inbox_push_service
    item = await service.mark_read(item_id, is_read=True)
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Inbox item {item_id} not found",
        )
    return item


@router.get("/push/vapid-public-key")
async def get_vapid_public_key(
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return configured VAPID public key for authenticated PWA push subscription."""
    del principal
    settings: Settings = request.app.state.settings
    pub = settings.vapid_public_key.strip()
    priv = settings.vapid_private_key.strip()
    return {
        "public_key": pub,
        "configured": bool(pub and priv),
    }


@router.post("/push/subscribe", status_code=status.HTTP_201_CREATED)
async def subscribe_web_push(
    body: PushSubscribeRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Persist a browser VAPID Web Push subscription for the authenticated user."""
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    service: InboxPushService = request.app.state.inbox_push_service
    client_ip = extract_client_ip(request, settings)

    p256dh = body.keys.p256dh if body.keys is not None else (body.p256dh or "")
    auth_key = body.keys.auth if body.keys is not None else (body.auth or "")
    user_agent = request.headers.get("user-agent", "")

    try:
        sub = await service.subscribe(
            user_id=principal.user_id,
            endpoint=body.endpoint,
            p256dh=p256dh,
            auth=auth_key,
            user_agent=user_agent,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    async with db.connect() as conn:
        await record_audit(
            conn,
            "push.subscribe",
            user_id=principal.user_id,
            username=principal.username,
            target=sub["endpoint"][:128],
            ip_address=client_ip,
            status_label="ok",
        )
        await conn.commit()
    return sub


@router.post("/internal/alerts")
async def ingest_internal_alert(
    body: InternalAlertRequest,
    request: Request,
) -> JSONResponse:
    """Loopback-only internal alert webhook protected by `127.0.0.1`/`::1` + `X-Internal-Token`."""
    peer_host = request.client.host if request.client else ""
    if peer_host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Internal alert endpoint accepts loopback connections only",
        )
    if any(request.headers.get(h) for h in _PROXY_FORWARD_HEADERS):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Internal alert endpoint rejects reverse-proxied requests",
        )

    settings: Settings = request.app.state.settings
    expected_token = settings.internal_alert_token.strip()
    if not expected_token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal alert token is not configured",
        )

    supplied_token = request.headers.get("x-internal-token", "").strip()
    if not supplied_token or not secrets.compare_digest(supplied_token, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Internal-Token",
        )

    service: InboxPushService = request.app.state.inbox_push_service
    try:
        item, created = await service.ingest_internal_alert(
            title=body.title,
            body=body.body,
            severity=body.severity,
            source_layer=body.source_layer,
            owner=body.owner,
            dedup_key=body.dedup_key,
            link_url=body.link_url,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content={"item": item, "created": created},
    )
