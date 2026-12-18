"""FastAPI routers package and shared HTTP error translation helpers."""

from __future__ import annotations

from typing import NoReturn

from fastapi import HTTPException, status

from app.adapters.base import AgentOfflineError, AgentUpstreamError
from app.config import Settings
from app.scrubber import scrub_secrets
from app.services.run_manager import UnknownAgentError, UnknownRunError

_UPSTREAM_STATUS_MAP: dict[int, int] = {
    status.HTTP_404_NOT_FOUND: status.HTTP_404_NOT_FOUND,
    status.HTTP_409_CONFLICT: status.HTTP_409_CONFLICT,
    status.HTTP_413_CONTENT_TOO_LARGE: status.HTTP_413_CONTENT_TOO_LARGE,
    status.HTTP_503_SERVICE_UNAVAILABLE: status.HTTP_503_SERVICE_UNAVAILABLE,
    status.HTTP_504_GATEWAY_TIMEOUT: status.HTTP_504_GATEWAY_TIMEOUT,
}


def raise_http_for_hub_error(
    exc: Exception, settings: Settings | None = None
) -> NoReturn:
    """Translate adapter and service exceptions into safe, scrubbed HTTPExceptions."""
    extra = settings.configured_secrets() if settings is not None else ()
    detail = scrub_secrets(str(exc), extra_secrets=extra)

    if isinstance(exc, (UnknownAgentError, UnknownRunError)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail) from exc
    if isinstance(exc, AgentOfflineError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail
        ) from exc
    if isinstance(exc, AgentUpstreamError):
        mapped = _UPSTREAM_STATUS_MAP.get(
            exc.status_code, status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(status_code=mapped, detail=detail) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail) from exc
    raise exc
