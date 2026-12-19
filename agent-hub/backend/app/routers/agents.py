"""Agent roster, session listing/creation, transcript, and run-launch routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.adapters.base import (
    AgentAdapter,
    AgentOfflineError,
    AgentStatus,
    AgentUpstreamError,
    AttachmentRef,
    SessionSummary,
    TokenUsage,
    resolve_model_context_limit,
)
from app.auth import Principal, require_principal
from app.config import Settings
from app.db import Database
from app.routers import raise_http_for_hub_error
from app.scrubber import scrub_secrets
from app.services.run_manager import RunManager, UnknownAgentError, validate_session_id

router = APIRouter(prefix="/api/agents", tags=["agents"])


class CreateSessionRequest(BaseModel):
    title: str = Field(default="", max_length=256)
    parent_session_id: str | None = Field(default=None, max_length=128)


class AttachmentPayload(BaseModel):
    upload_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(default="file", max_length=32)
    filename: str = Field(min_length=1, max_length=256)
    mime_type: str = Field(default="application/octet-stream", max_length=128)
    agent_visible_path: str = Field(min_length=1, max_length=512)
    transcript: str = ""
    extracted_text: str = ""
    image_data_urls: list[str] = Field(default_factory=list)
    thumbnail_url: str = ""


class StartRunRequest(BaseModel):
    prompt: str = Field(default="", max_length=100_000)
    attachments: list[AttachmentPayload] = Field(default_factory=list)
    upload_ids: list[str] = Field(default_factory=list)


def _get_adapter(request: Request, agent_id: str) -> AgentAdapter:
    registry: dict[str, AgentAdapter] = request.app.state.agent_registry
    adapter = registry.get(agent_id)
    if adapter is None:
        raise UnknownAgentError(f"Unknown agent: {agent_id!r}")
    return adapter


def _serialize_usage(usage: TokenUsage) -> dict[str, Any]:
    return {
        "context_tokens": usage.context_tokens,
        "context_limit": usage.context_limit,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_tokens": usage.cached_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "estimated_cost_usd": usage.estimated_cost_usd,
    }


def _serialize_session(session: SessionSummary) -> dict[str, Any]:
    return {
        "id": session.id,
        "agent_id": session.agent_id,
        "title": session.title,
        "parent_session_id": session.parent_session_id,
        "updated_at": session.updated_at,
        "message_count": session.message_count,
        "archived": session.archived,
        "source": session.source,
        "is_telegram_active": session.is_telegram_active,
        "usage": _serialize_usage(session.usage),
    }


async def _poll_agent_entry(
    adapter: AgentAdapter, settings: Settings | None = None
) -> dict[str, Any]:
    try:
        st = await adapter.get_status()
    except (AgentOfflineError, AgentUpstreamError, OSError) as exc:
        extra = settings.configured_secrets() if settings is not None else ()
        st = AgentStatus(
            agent_id=adapter.spec.id,
            online=False,
            runtime_type=adapter.spec.runtime_type,
            detail=scrub_secrets(str(exc), extra_secrets=extra),
        )
    effective_limit = adapter.spec.context_limit
    if st.model and adapter.spec.runtime_type != "c99":
        effective_limit = max(
            effective_limit, resolve_model_context_limit(st.model, default=effective_limit)
        )
    return {
        "id": adapter.spec.id,
        "name": adapter.spec.name,
        "role": adapter.spec.role,
        "runtime_type": adapter.spec.runtime_type,
        "context_limit": effective_limit,
        "online": st.online,
        "pid": st.pid,
        "model": st.model,
        "version": st.version,
        "active_session_id": st.active_session_id,
        "detail": st.detail,
    }


def _attachment_from_upload_row(row: Any) -> AttachmentRef:
    try:
        meta = json.loads(str(row["metadata_json"] or "{}"))
        if not isinstance(meta, dict):
            meta = {}
    except ValueError:
        meta = {}
    image_urls = meta.get("image_data_urls")
    if not isinstance(image_urls, list):
        image_urls = []
    return AttachmentRef(
        upload_id=str(row["id"]),
        kind=str(row["kind"] or "file"),
        filename=str(row["filename"]),
        mime_type=str(row["mime_type"]),
        agent_visible_path=str(row["agent_visible_path"]),
        transcript=str(row["transcript"] or ""),
        extracted_text=str(row["extracted_text"] or ""),
        image_data_urls=[str(u) for u in image_urls if isinstance(u, str)],
        thumbnail_url=str(meta.get("thumbnail_url") or ""),
    )


async def _resolve_attachments(
    db: Database,
    adapter: AgentAdapter,
    agent_id: str,
    body: StartRunRequest,
) -> list[AttachmentRef]:
    resolved: list[AttachmentRef] = []
    seen_ids: set[str] = set()
    allowed_visible_dir: PurePosixPath | None = None

    if body.upload_ids:
        async with db.connect() as conn:
            for raw_uid in body.upload_ids:
                uid = raw_uid.strip()
                if not uid or uid in seen_ids:
                    continue
                row = await (
                    await conn.execute(
                        "SELECT * FROM uploads WHERE id = ? AND agent_id = ?",
                        (uid, agent_id),
                    )
                ).fetchone()
                if row is None or str(row["status"]) != "ready":
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Upload {uid!r} is not ready for agent {agent_id!r}",
                    )
                resolved.append(_attachment_from_upload_row(row))
                seen_ids.add(uid)

    if body.attachments:
        async with db.connect() as conn:
            for item in body.attachments:
                if item.upload_id in seen_ids:
                    continue
                vis_path = PurePosixPath(item.agent_visible_path)
                if "\x00" in item.agent_visible_path or ".." in vis_path.parts:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Invalid attachment path",
                    )
                row = await (
                    await conn.execute(
                        "SELECT * FROM uploads WHERE id = ?",
                        (item.upload_id,),
                    )
                ).fetchone()
                if row is not None:
                    if str(row["agent_id"]) != agent_id or str(row["status"]) != "ready":
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Upload {item.upload_id!r} is not ready for agent {agent_id!r}",
                        )
                    resolved.append(_attachment_from_upload_row(row))
                else:
                    if allowed_visible_dir is None:
                        _, probe_visible = adapter.stage_upload_path("probe.bin")
                        allowed_visible_dir = PurePosixPath(probe_visible).parent
                    if vis_path == allowed_visible_dir or not vis_path.is_relative_to(
                        allowed_visible_dir
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Attachment path must point to agent upload staging directory",
                        )
                    resolved.append(
                        AttachmentRef(
                            upload_id=item.upload_id,
                            kind=item.kind,
                            filename=item.filename,
                            mime_type=item.mime_type,
                            agent_visible_path=item.agent_visible_path,
                            transcript=item.transcript,
                            extracted_text=item.extracted_text,
                            image_data_urls=list(item.image_data_urls),
                            thumbnail_url=item.thumbnail_url,
                        )
                    )
                seen_ids.add(item.upload_id)

    return resolved


@router.get("")
async def list_agents(
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, list[dict[str, Any]]]:
    """List all configured agents with live status metadata."""
    del principal
    settings: Settings = request.app.state.settings
    registry: dict[str, AgentAdapter] = request.app.state.agent_registry
    entries = await asyncio.gather(
        *(_poll_agent_entry(a, settings) for a in registry.values())
    )
    return {"agents": list(entries)}


async def _handoff_parent_map(db: Database, agent_id: str) -> dict[str, str]:
    """Map resumed child session_id -> source_session_id from durable hub.db handoffs."""
    async with db.connect() as conn:
        cursor = await conn.execute(
            """
            SELECT target_session_id, source_session_id
            FROM handoffs
            WHERE agent_id = ? AND target_session_id != ''
            """,
            (agent_id,),
        )
        rows = await cursor.fetchall()
    return {str(r["target_session_id"]): str(r["source_session_id"]) for r in rows}


@router.get("/{agent_id}/sessions")
async def list_agent_sessions(
    agent_id: str,
    request: Request,
    include_archived: bool = Query(default=False),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """List normalized sessions for the specified agent."""
    del principal
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    try:
        adapter = _get_adapter(request, agent_id)
        sessions = await adapter.list_sessions(include_archived=include_archived)
        parent_map = await _handoff_parent_map(db, agent_id)
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)
    serialized: list[dict[str, Any]] = []
    for s in sessions:
        entry = _serialize_session(s)
        if not entry["parent_session_id"] and s.id in parent_map:
            entry["parent_session_id"] = parent_map[s.id]
        serialized.append(entry)
    return {
        "agent_id": agent_id,
        "sessions": serialized,
    }


@router.post("/{agent_id}/sessions", status_code=status.HTTP_201_CREATED)
async def create_agent_session(
    agent_id: str,
    body: CreateSessionRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Create a new session for `agent_id`, optionally linked to `parent_session_id`."""
    del principal
    settings: Settings = request.app.state.settings
    try:
        adapter = _get_adapter(request, agent_id)
        if body.parent_session_id is not None:
            validate_session_id(body.parent_session_id)
        session = await adapter.create_session(
            title=body.title,
            parent_session_id=body.parent_session_id,
        )
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)
    return _serialize_session(session)


@router.get("/{agent_id}/sessions/{session_id}")
async def get_agent_session_detail(
    agent_id: str,
    session_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Return out-of-band transcript turns and token usage for a session."""
    del principal
    settings: Settings = request.app.state.settings
    try:
        adapter = _get_adapter(request, agent_id)
        clean_sid = validate_session_id(session_id)
        transcript, usage = await asyncio.gather(
            adapter.get_transcript(clean_sid),
            adapter.get_session_usage(clean_sid),
        )
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    session_meta: dict[str, Any] | None = None
    db: Database = request.app.state.db
    try:
        sessions = await adapter.list_sessions(include_archived=True)
        match = next((s for s in sessions if s.id == clean_sid), None)
        if match is not None:
            session_meta = _serialize_session(match)
            if not session_meta["parent_session_id"]:
                parent_map = await _handoff_parent_map(db, agent_id)
                if clean_sid in parent_map:
                    session_meta["parent_session_id"] = parent_map[clean_sid]
    except (AgentOfflineError, AgentUpstreamError):
        session_meta = None

    return {
        "agent_id": agent_id,
        "session_id": clean_sid,
        "session": session_meta,
        "usage": _serialize_usage(usage),
        "transcript": [
            {
                "role": turn.role,
                "content": turn.content,
                "tool_name": turn.tool_name,
                "token_count": turn.token_count,
                "timestamp": turn.timestamp,
            }
            for turn in transcript
        ],
    }


@router.post(
    "/{agent_id}/sessions/{session_id}/runs",
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_session_run(
    agent_id: str,
    session_id: str,
    body: StartRunRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Start a disconnect-resilient background run and return its `run_id` immediately."""
    del principal
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    run_manager: RunManager = request.app.state.run_manager

    try:
        adapter = _get_adapter(request, agent_id)
        clean_sid = validate_session_id(session_id)
        attachments = await _resolve_attachments(db, adapter, agent_id, body)
        if not body.prompt.strip() and not attachments:
            raise ValueError("Either prompt or attachments must be non-empty")
        run_id = await run_manager.start_run(
            agent_id,
            clean_sid,
            body.prompt,
            attachments,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise_http_for_hub_error(exc, settings)

    return {
        "run_id": run_id,
        "agent_id": agent_id,
        "session_id": clean_sid,
        "status": "running",
    }
