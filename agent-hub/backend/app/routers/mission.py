"""Phase 1 Mission Control routes: multiplexed Event Bus SSE, overview, and cross-fleet search."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.adapters.base import AgentAdapter
from app.auth import Principal, require_principal
from app.services.event_bus import EventBus, parse_topic_filters
from app.services.run_manager import RunManager
from app.services.search_service import SearchService

router = APIRouter(prefix="/api", tags=["mission"])


def _read_hermes_spend_sync(db_path: Path) -> dict[str, Any]:
    """Read aggregate token & cost counters from a Hermes `state.db` (read-only)."""
    if not db_path.is_file():
        return {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        cost_expr = "COALESCE(SUM(estimated_cost_usd), 0.0)" if "estimated_cost_usd" in cols else "0.0"
        in_expr = "COALESCE(SUM(input_tokens), 0)" if "input_tokens" in cols else "0"
        out_expr = "COALESCE(SUM(output_tokens), 0)" if "output_tokens" in cols else "0"
        row = conn.execute(
            f"SELECT {in_expr} AS inp, {out_expr} AS outp, {cost_expr} AS cost FROM sessions"
        ).fetchone()
        if not row:
            return {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
        return {
            "input_tokens": int(row["inp"] or 0),
            "output_tokens": int(row["outp"] or 0),
            "estimated_cost_usd": round(float(row["cost"] or 0.0), 4),
        }
    except sqlite3.Error:
        return {"input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0}
    finally:
        if conn is not None:
            conn.close()


@router.get("/stream")
async def stream_events(
    request: Request,
    topics: str | None = Query(default=None),
    after_id: int = Query(default=0, ge=0),
    principal: Principal = Depends(require_principal),
) -> StreamingResponse:
    """Multiplexed Event Bus SSE stream with `Last-Event-ID` cursor resume and topic filters."""
    del principal
    event_bus: EventBus = request.app.state.event_bus
    topic_filters = parse_topic_filters(topics)

    cursor = int(after_id)
    last_event_hdr = request.headers.get("last-event-id", "").strip()
    if last_event_hdr.isdigit():
        cursor = max(cursor, int(last_event_hdr))

    async def _gen() -> AsyncIterator[str]:
        yield ": connected\n\n"
        async for ev in event_bus.subscribe(topics=topic_filters, after_id=cursor):
            if await request.is_disconnected():
                break
            if ev is None:
                yield ": keepalive\n\n"
                continue
            data_str = json.dumps(ev.to_dict(), separators=(",", ":"), ensure_ascii=False)
            yield f"id: {ev.id}\nevent: {ev.kind}\ndata: {data_str}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/mission/overview")
async def mission_overview(
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Single-shot Mission Control fleet snapshot: agents, live runs, approvals, timeline, spend."""
    del principal
    registry: Mapping[str, AgentAdapter] = request.app.state.agent_registry
    run_manager: RunManager = request.app.state.run_manager
    event_bus: EventBus = request.app.state.event_bus

    active_runs = run_manager.list_active_runs()
    pending_approvals = run_manager.list_pending_approvals()
    runs_by_agent: dict[str, dict[str, Any]] = {}
    for run in active_runs:
        runs_by_agent.setdefault(str(run["agent_id"]), run)

    async def _collect_agent(agent_id: str, adapter: AgentAdapter) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            st = await adapter.get_status()
            ctx_tokens = 0
            if st.online and st.active_session_id:
                try:
                    usage = await adapter.get_session_usage(st.active_session_id)
                    ctx_tokens = int(usage.context_tokens or 0)
                except Exception:
                    ctx_tokens = 0
            info: dict[str, Any] = {
                "id": adapter.spec.id,
                "name": adapter.spec.name,
                "role": adapter.spec.role,
                "runtime_type": adapter.spec.runtime_type,
                "context_limit": adapter.spec.context_limit,
                "online": bool(st.online),
                "pid": st.pid,
                "model": st.model,
                "version": st.version,
                "active_session_id": st.active_session_id,
                "context_tokens": ctx_tokens,
                "detail": st.detail,
            }
        except Exception:
            info = {
                "id": adapter.spec.id,
                "name": adapter.spec.name,
                "role": adapter.spec.role,
                "runtime_type": adapter.spec.runtime_type,
                "context_limit": adapter.spec.context_limit,
                "online": False,
                "model": "",
                "active_session_id": "",
                "context_tokens": 0,
            }

        spend_entry = {
            "agent_id": agent_id,
            "name": adapter.spec.name,
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
        if adapter.spec.runtime_type == "hermes":
            s = await asyncio.to_thread(_read_hermes_spend_sync, adapter.spec.host_home / "state.db")
            spend_entry.update(s)
        elif adapter.spec.runtime_type == "c99":
            spend_entry["input_tokens"] = int(info.get("context_tokens") or 0)

        active_run = runs_by_agent.get(agent_id)
        info["active_run"] = active_run
        info["estimated_cost_usd"] = spend_entry["estimated_cost_usd"]
        return info, spend_entry

    pairs = await asyncio.gather(
        *(_collect_agent(aid, ad) for aid, ad in registry.items())
    )
    agents_out = [p[0] for p in pairs]
    spend_by_agent = [p[1] for p in pairs]
    recent_events = [ev.to_dict() for ev in await event_bus.list_recent(limit=40)]

    total_cost = round(sum(float(s["estimated_cost_usd"]) for s in spend_by_agent), 4)
    total_input = sum(int(s["input_tokens"]) for s in spend_by_agent)
    total_output = sum(int(s["output_tokens"]) for s in spend_by_agent)

    return {
        "agents": agents_out,
        "active_runs": active_runs,
        "pending_approvals": pending_approvals,
        "recent_events": recent_events,
        "spend": {
            "total_cost_usd": total_cost,
            "total_input_tokens": total_input,
            "total_output_tokens": total_output,
            "by_agent": spend_by_agent,
        },
    }


@router.get("/search")
async def global_search(
    request: Request,
    q: str = Query(default="", max_length=256),
    agent_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=30, ge=1, le=100),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Cross-fleet search over Hermes FTS5, C99 SQLite messages, Handoffs, and Inbox."""
    del principal
    search_service: SearchService = request.app.state.search_service
    results = await search_service.search(q, agent_id=agent_id, limit=limit)
    return {"query": q.strip(), "results": results, "count": len(results)}
