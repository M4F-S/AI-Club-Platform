"""FastAPI application entrypoint, strict CSP middleware, and core routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.adapters.base import AgentAdapter
from app.adapters.registry import build_agent_registry
from app.config import Settings
from app.db import Database
from app.routers.agents import router as agents_router
from app.routers.auth import router as auth_router
from app.routers.runs import router as runs_router
from app.services.run_manager import RunManager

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
) -> FastAPI:
    """Construct configured FastAPI app instance."""
    cfg = settings or Settings.from_env()
    db = Database(cfg.db_path)
    registry: dict[str, AgentAdapter] = (
        dict(agent_registry)
        if agent_registry is not None
        else build_agent_registry(db, cfg)
    )
    run_manager = RunManager(db, registry, cfg)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await application.state.db.init()
        await application.state.run_manager.recover_stale_runs()
        try:
            yield
        finally:
            await application.state.run_manager.aclose()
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

    application.add_middleware(SecurityHeadersMiddleware)
    application.include_router(auth_router)
    application.include_router(agents_router)
    application.include_router(runs_router)

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
