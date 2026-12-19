"""Run SSE replay stream, HITL approval callback, and cooperative stop routes."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.adapters.base import validate_approval_choice
from app.auth import Principal, extract_client_ip, require_principal, require_step_up
from app.config import Settings
from app.routers import raise_http_for_hub_error
from app.services.run_manager import RunManager

router = APIRouter(prefix="/api/runs", tags=["runs"])

_NON_NEG_INT_RE = re.compile(r"^\d+$")


class ApprovalDecisionRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=128)
    choice: str = Field(min_length=1, max_length=32)


def _parse_seq_cursor(raw: str | None, label: str) -> int | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _NON_NEG_INT_RE.fullmatch(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}: expected non-negative integer",
        )
    return int(cleaned)


def _resolve_after_seq(
    after_seq: str | None, last_event_id: str | None
) -> int:
    parsed_query = _parse_seq_cursor(after_seq, "after_seq")
    parsed_header = _parse_seq_cursor(last_event_id, "Last-Event-ID")
    candidates = [val for val in (parsed_query, parsed_header) if val is not None]
    return max(candidates) if candidates else 0


@router.get("/{run_id}")
async def get_run_status(
    run_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return current run status and last persisted sequence ID."""
    del principal
    settings: Settings = request.app.state.settings
    run_manager: RunManager = request.app.state.run_manager
    try:
        return await run_manager.get_run(run_id)
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)


@router.get("/{run_id}/events")
async def stream_run_events(
    run_id: str,
    request: Request,
    after_seq: str | None = Query(default=None),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    principal: Principal = Depends(require_principal),
) -> StreamingResponse:
    """Stream SSE run events with `after_seq` / `Last-Event-ID` replay and keepalives."""
    del principal
    settings: Settings = request.app.state.settings
    run_manager: RunManager = request.app.state.run_manager
    effective_after = _resolve_after_seq(after_seq, last_event_id)

    try:
        await run_manager.get_run(run_id)
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    async def event_generator() -> AsyncIterator[str]:
        async for item in run_manager.stream_sse(run_id, after_seq=effective_after):
            if item is None:
                yield ": keepalive\n\n"
                continue
            seq, event_type, data = item
            payload = json.dumps(
                data, separators=(",", ":"), default=str, ensure_ascii=False
            )
            yield f"id: {seq}\nevent: {event_type}\ndata: {payload}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{run_id}/approval")
async def submit_run_approval(
    run_id: str,
    body: ApprovalDecisionRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Deliver an operator HITL approval or denial, enforcing step-up MFA where required."""
    settings: Settings = request.app.state.settings
    run_manager: RunManager = request.app.state.run_manager

    try:
        clean_req_id = body.request_id.strip()
        if not clean_req_id:
            raise ValueError("Missing approval request_id")
        choice = validate_approval_choice(body.choice)
        needs_step_up = await run_manager.requires_step_up_for_approval(
            run_id, clean_req_id
        )
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    if needs_step_up and choice != "deny":
        require_step_up(principal)

    client_ip = extract_client_ip(request, settings)
    try:
        resolved_choice = await run_manager.submit_approval(
            run_id,
            clean_req_id,
            choice,
            user_id=principal.user_id,
            username=principal.username,
            client_ip=client_ip,
        )
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    return {
        "ok": True,
        "run_id": run_id,
        "request_id": clean_req_id,
        "choice": resolved_choice,
    }


@router.post("/{run_id}/stop")
async def stop_run(
    run_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Request cooperative cancellation of an active run."""
    settings: Settings = request.app.state.settings
    run_manager: RunManager = request.app.state.run_manager
    client_ip = extract_client_ip(request, settings)

    try:
        run_status = await run_manager.stop_run(
            run_id,
            user_id=principal.user_id,
            username=principal.username,
            client_ip=client_ip,
        )
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    return {
        "ok": True,
        "run_id": run_id,
        "status": run_status,
    }
