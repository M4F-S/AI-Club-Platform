"""Handoff creation, atomic 4-phase auto-resume SSE, listing, reading, and editing routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.auth import Principal, extract_client_ip, require_principal
from app.config import Settings
from app.routers import raise_http_for_hub_error
from app.scrubber import scrub_secrets
from app.services.handoff import (
    HandoffError,
    HandoffNotFoundError,
    HandoffService,
    HandoffValidationError,
    serialize_handoff_record,
)
from app.services.run_manager import UnknownAgentError, validate_session_id

router = APIRouter(prefix="/api", tags=["handoffs"])


class CreateHandoffRequest(BaseModel):
    mode: Literal["manual", "auto_resume"] = "manual"


class UpdateHandoffRequest(BaseModel):
    markdown: str = Field(min_length=1, max_length=500_000)


def _raise_handoff_http_error(
    exc: Exception,
    settings: Settings | None = None,
    *,
    client_validation: bool = False,
) -> NoReturn:
    extra = settings.configured_secrets() if settings is not None else ()
    detail = scrub_secrets(str(exc), extra_secrets=extra)

    if isinstance(exc, HandoffNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail) from exc
    if isinstance(exc, HandoffValidationError):
        code = (
            status.HTTP_400_BAD_REQUEST
            if client_validation
            else status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(status_code=code, detail=detail) from exc
    if isinstance(exc, HandoffError):
        mapped = exc.status_code if exc.status_code in {400, 404, 409, 500, 502, 503} else 502
        raise HTTPException(status_code=mapped, detail=detail) from exc
    raise_http_for_hub_error(exc, settings)


@router.post(
    "/agents/{agent_id}/sessions/{session_id}/handoff",
    response_model=None,
)
async def create_or_auto_resume_handoff(
    agent_id: str,
    session_id: str,
    body: CreateHandoffRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> JSONResponse | StreamingResponse:
    """Trigger Button 1 (manual handoff) or Button 2 (atomic 4-phase auto-resume SSE)."""
    settings: Settings = request.app.state.settings
    handoff_service: HandoffService = request.app.state.handoff_service
    client_ip = extract_client_ip(request, settings)

    try:
        if agent_id not in request.app.state.agent_registry:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")
        clean_sid = validate_session_id(session_id)
    except Exception as exc:
        _raise_handoff_http_error(exc, settings)

    if body.mode == "manual":
        try:
            record = await handoff_service.create_handoff(
                agent_id,
                clean_sid,
                user_id=principal.user_id,
                username=principal.username,
                client_ip=client_ip,
            )
        except Exception as exc:
            _raise_handoff_http_error(exc, settings)
        return JSONResponse(content=serialize_handoff_record(record))

    async def event_generator() -> AsyncIterator[str]:
        extra = settings.configured_secrets()
        try:
            async for item in handoff_service.auto_resume_with_handoff(
                agent_id,
                clean_sid,
                user_id=principal.user_id,
                username=principal.username,
                client_ip=client_ip,
            ):
                ev_name = str(item.get("event") or "handoff.phase")
                payload = json.dumps(
                    item, separators=(",", ":"), default=str, ensure_ascii=False
                )
                yield f"event: {ev_name}\ndata: {payload}\n\n"
        except Exception as exc:
            safe_err = scrub_secrets(str(exc), extra_secrets=extra) or type(exc).__name__
            err_code = exc.status_code if isinstance(exc, HandoffError) else 502
            err_payload = json.dumps(
                {
                    "event": "handoff.failed",
                    "error": safe_err,
                    "status_code": err_code,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            )
            yield f"event: handoff.failed\ndata: {err_payload}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/agents/{agent_id}/handoffs")
async def list_agent_handoffs(
    agent_id: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """List persisted handoff documents for an agent newest-first."""
    del principal
    settings: Settings = request.app.state.settings
    handoff_service: HandoffService = request.app.state.handoff_service
    try:
        records = await handoff_service.list_handoffs(agent_id, limit=limit)
    except Exception as exc:
        _raise_handoff_http_error(exc, settings)
    return {
        "agent_id": agent_id,
        "handoffs": [serialize_handoff_record(r) for r in records],
    }


@router.get("/handoffs/{handoff_id}")
async def get_handoff(
    handoff_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Retrieve a single handoff document by ID."""
    del principal
    settings: Settings = request.app.state.settings
    handoff_service: HandoffService = request.app.state.handoff_service
    try:
        record = await handoff_service.get_handoff(handoff_id)
    except Exception as exc:
        _raise_handoff_http_error(exc, settings)
    return serialize_handoff_record(record)


@router.put("/handoffs/{handoff_id}")
async def update_handoff(
    handoff_id: str,
    body: UpdateHandoffRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Scrub, validate 5 headings, and atomically update a handoff document on disk & SQLite."""
    settings: Settings = request.app.state.settings
    handoff_service: HandoffService = request.app.state.handoff_service
    client_ip = extract_client_ip(request, settings)
    try:
        record = await handoff_service.update_handoff(
            handoff_id,
            body.markdown,
            user_id=principal.user_id,
            username=principal.username,
            client_ip=client_ip,
        )
    except Exception as exc:
        _raise_handoff_http_error(exc, settings, client_validation=True)
    return serialize_handoff_record(record)
