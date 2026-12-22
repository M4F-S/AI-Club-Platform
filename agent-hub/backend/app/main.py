"""FastAPI application entrypoint, strict CSP middleware, and core routes."""

from __future__ import annotations

import asyncio
import mimetypes
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.adapters.base import AgentAdapter
from app.adapters.ops_copilot import OpsCopilotAdapter
from app.adapters.registry import build_agent_registry
from app.config import Settings
from app.db import Database
from app.routers.agents import router as agents_router
from app.routers.auth import router as auth_router
from app.routers.handoffs import router as handoffs_router
from app.routers.mission import router as mission_router
from app.routers.ops import router as ops_router
from app.routers.runs import router as runs_router
from app.routers.uploads import router as uploads_router
from app.services.cron_collector import CronCollector
from app.services.event_bus import ChannelTailer, EventBus
from app.services.handoff import HandoffService
from app.services.inbox_push import InboxPushService
from app.services.media import MediaService
from app.services.run_manager import RunManager
from app.services.search_service import SearchService
from app.services.vps_metrics import VpsMetricsService

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "object-src 'none'"
)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware applying strict CSP and framing protections without buffering SSE."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = STRICT_CSP
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(
    settings: Settings | None = None,
    *,
    agent_registry: Mapping[str, AgentAdapter] | None = None,
    media_service: MediaService | None = None,
    handoff_service: HandoffService | None = None,
    vps_metrics_service: VpsMetricsService | None = None,
    cron_collector: CronCollector | None = None,
    inbox_push_service: InboxPushService | None = None,
) -> FastAPI:
    """Construct configured FastAPI app instance."""
    cfg = settings or Settings.from_env()
    db = Database(cfg.db_path)

    vps_metrics = (
        vps_metrics_service
        if vps_metrics_service is not None
        else VpsMetricsService(db, cfg)
    )
    crons = (
        cron_collector
        if cron_collector is not None
        else CronCollector(settings=cfg)
    )
    inbox_push = (
        inbox_push_service
        if inbox_push_service is not None
        else InboxPushService(db, cfg)
    )

    registry: dict[str, AgentAdapter] = (
        dict(agent_registry)
        if agent_registry is not None
        else build_agent_registry(
            db,
            cfg,
            metrics_provider=vps_metrics,
            cron_provider=crons,
            inbox_provider=inbox_push,
            ops_kwargs={"restart_handler": vps_metrics.restart_agent},
        )
    )
    if cron_collector is None:
        crons.bind_registry(registry)
    if inbox_push_service is None:
        inbox_push.bind_registry(registry)

    ops_adapter = registry.get("ops")
    if isinstance(ops_adapter, OpsCopilotAdapter):
        if ops_adapter._metrics_provider is None:
            ops_adapter._metrics_provider = vps_metrics
        if ops_adapter._cron_provider is None:
            ops_adapter._cron_provider = crons
        if ops_adapter._inbox_provider is None:
            ops_adapter._inbox_provider = inbox_push
        if ops_adapter._restart_handler is None:
            ops_adapter._restart_handler = vps_metrics.restart_agent

    event_bus = EventBus(db, cfg)
    run_manager = RunManager(db, registry, cfg, event_bus=event_bus)
    vps_metrics.bind_event_bus(event_bus)
    inbox_push.bind_event_bus(event_bus)
    channel_tailer = ChannelTailer(registry, event_bus)
    search_service = SearchService(db, registry, cfg)
    media = (
        media_service
        if media_service is not None
        else MediaService(db, registry, cfg)
    )
    handoff = (
        handoff_service
        if handoff_service is not None
        else HandoffService(db, registry, run_manager, cfg)
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await application.state.db.init()
        await application.state.run_manager.recover_stale_runs()
        reaper_task = asyncio.create_task(
            application.state.media_service.reap_loop(),
            name="media-quota-reaper",
        )
        metrics_task = asyncio.create_task(
            application.state.vps_metrics_service.poll_loop(),
            name="vps-metrics-poller",
        )
        inbox_task = asyncio.create_task(
            application.state.inbox_push_service.poll_loop(),
            name="inbox-briefing-poller",
        )
        tailer_task = asyncio.create_task(
            application.state.channel_tailer.poll_loop(),
            name="channel-sqlite-tailer",
        )
        bus_prune_task = asyncio.create_task(
            application.state.event_bus.prune_loop(),
            name="event-bus-pruner",
        )
        application.state.media_reaper_task = reaper_task
        application.state.metrics_poller_task = metrics_task
        application.state.inbox_poller_task = inbox_task
        application.state.channel_tailer_task = tailer_task
        application.state.event_bus_pruner_task = bus_prune_task
        try:
            yield
        finally:
            bg_tasks = (reaper_task, metrics_task, inbox_task, tailer_task, bus_prune_task)
            for task in bg_tasks:
                task.cancel()
            await asyncio.gather(*bg_tasks, return_exceptions=True)
            await application.state.event_bus.aclose()
            await application.state.run_manager.aclose()
            await application.state.handoff_service.aclose()
            await application.state.media_service.aclose()
            await asyncio.gather(
                *(adapter.aclose() for adapter in application.state.agent_registry.values()),
                return_exceptions=True,
            )

    application = FastAPI(
        title="Sovereign Agent Hub",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.db = db
    application.state.agent_registry = registry
    application.state.run_manager = run_manager
    application.state.media_service = media
    application.state.handoff_service = handoff
    application.state.vps_metrics_service = vps_metrics
    application.state.cron_collector = crons
    application.state.inbox_push_service = inbox_push
    application.state.event_bus = event_bus
    application.state.channel_tailer = channel_tailer
    application.state.search_service = search_service

    if cfg.allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-CSRF-Token",
                "Upload-Offset",
                "Last-Event-ID",
                "Idempotency-Key",
            ],
            expose_headers=["Upload-Offset", "Retry-After"],
        )
    application.add_middleware(SecurityHeadersMiddleware)
    application.include_router(auth_router)
    application.include_router(agents_router)
    application.include_router(runs_router)
    application.include_router(uploads_router)
    application.include_router(handoffs_router)
    application.include_router(mission_router)
    application.include_router(ops_router)

    @application.api_route("/api/health", methods=["GET", "HEAD"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    if cfg.static_dir is not None:
        _mount_frontend_spa(application, cfg.static_dir)

    return application


def _mount_frontend_spa(application: FastAPI, static_dir: Path) -> None:
    """Serve compiled Svelte SPA static files and client-side fallback without shadowing `/api/*`."""
    static_root = static_dir.resolve()
    index_html = static_root / "index.html"
    if not index_html.is_file():
        return

    def _safe_static_file(rel_path: str) -> Path | None:
        cleaned = rel_path.lstrip("/")
        if not cleaned or "\x00" in cleaned:
            return None
        parts = Path(cleaned).parts
        if any(part in ("..", "") for part in parts):
            return None
        candidate = (static_root / cleaned).resolve()
        try:
            candidate.relative_to(static_root)
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        return None

    @application.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        normalized = full_path.lstrip("/")
        if normalized == "api" or normalized.startswith("api/"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        if normalized:
            candidate = _safe_static_file(normalized)
            if candidate is not None:
                media_type: str | None = None
                if candidate.suffix == ".webmanifest":
                    media_type = "application/manifest+json"
                else:
                    media_type, _ = mimetypes.guess_type(str(candidate))
                headers: dict[str, str] = {}
                if normalized == "sw.js" or normalized == "index.html":
                    headers["Cache-Control"] = "no-cache"
                elif normalized.startswith("assets/"):
                    headers["Cache-Control"] = "public, max-age=31536000, immutable"
                return FileResponse(candidate, media_type=media_type, headers=headers)
            if normalized.startswith("assets/"):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")

        return FileResponse(
            index_html,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )


app = create_app()
