"""Chunked 5 MiB upload endpoints, voice transcription, and safe preview serving."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.auth import Principal, require_principal
from app.config import Settings
from app.routers import raise_http_for_hub_error
from app.scrubber import scrub_secrets
from app.services.media import (
    CHUNK_SIZE_BYTES,
    MAX_AUDIO_BYTES,
    MediaProcessingError,
    MediaService,
    UploadChecksumError,
    UploadConflictError,
    UploadNotFoundError,
    UploadOffsetMismatchError,
    UploadTooLargeError,
    serialize_attachment_ref,
)

router = APIRouter(prefix="/api", tags=["uploads"])


class InitUploadRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    filename: str = Field(min_length=1, max_length=512)
    mime_type: str = Field(default="application/octet-stream", max_length=128)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(default="", max_length=64)


def _raise_media_http_error(exc: Exception, settings: Settings | None = None) -> None:
    extra = settings.configured_secrets() if settings is not None else ()
    detail = scrub_secrets(str(exc), extra_secrets=extra)
    if isinstance(exc, UploadNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail) from exc
    if isinstance(exc, UploadOffsetMismatchError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
            headers={"Upload-Offset": str(exc.current_offset)},
        ) from exc
    if isinstance(exc, UploadConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
    if isinstance(exc, UploadTooLargeError):
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=detail
        ) from exc
    if isinstance(exc, UploadChecksumError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail) from exc
    if isinstance(exc, MediaProcessingError):
        code = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            else status.HTTP_502_BAD_GATEWAY
        )
        raise HTTPException(status_code=code, detail=detail) from exc
    raise_http_for_hub_error(exc, settings)


async def _read_bounded_request_body(request: Request, max_bytes: int) -> bytes:
    """Stream raw HTTP body enforcing `max_bytes` before buffering unbounded payloads."""
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise UploadTooLargeError(
                f"Chunk body exceeds maximum allowed size of {max_bytes} bytes"
            )
        buf.extend(chunk)
    return bytes(buf)


async def _read_bounded_upload_file(upload: UploadFile, max_bytes: int) -> bytes:
    """Stream multipart UploadFile enforcing `max_bytes`."""
    buf = bytearray()
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise UploadTooLargeError(
                f"Voice upload exceeds maximum allowed size of {max_bytes} bytes"
            )
        buf.extend(chunk)
    return bytes(buf)


@router.post("/uploads/init")
async def init_upload(
    body: InitUploadRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Initialize a resumable 5 MiB chunked upload session."""
    del principal
    settings: Settings = request.app.state.settings
    media: MediaService = request.app.state.media_service
    try:
        session = await media.init_upload(
            body.agent_id,
            body.filename,
            body.mime_type,
            body.size_bytes,
            sha256=body.sha256,
        )
    except Exception as exc:
        _raise_media_http_error(exc, settings)
    return {
        "upload_id": session.upload_id,
        "chunk_size": session.chunk_size,
        "offset": session.offset,
        "agent_id": session.agent_id,
        "safe_name": session.safe_name,
        "agent_visible_path": session.agent_visible_path,
    }


@router.patch("/uploads/{upload_id}")
async def upload_chunk(
    upload_id: str,
    request: Request,
    response: Response,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Append an offset-verified binary chunk (<= 5 MiB) to an active upload."""
    del principal
    settings: Settings = request.app.state.settings
    media: MediaService = request.app.state.media_service

    raw_offset = request.headers.get("upload-offset")
    if raw_offset is None or not raw_offset.strip().isdigit():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing or invalid Upload-Offset header",
        )
    offset = int(raw_offset.strip())

    try:
        data = await _read_bounded_request_body(request, CHUNK_SIZE_BYTES)
        new_offset = await media.append_chunk(upload_id, offset, data)
    except Exception as exc:
        _raise_media_http_error(exc, settings)

    response.headers["Upload-Offset"] = str(new_offset)
    return {"upload_id": upload_id, "offset": new_offset}


@router.post("/uploads/{upload_id}/complete")
async def complete_upload(
    upload_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Finalize upload, stage into agent workspace, preprocess media, and return AttachmentRef."""
    del principal
    settings: Settings = request.app.state.settings
    media: MediaService = request.app.state.media_service
    try:
        att = await media.complete_upload(upload_id)
    except Exception as exc:
        _raise_media_http_error(exc, settings)
    return serialize_attachment_ref(att)


@router.post("/voice/transcribe")
async def transcribe_voice(
    request: Request,
    file: UploadFile = File(...),
    agent_id: str | None = Form(default=None),
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Normalize a voice note with ffmpeg and transcribe via OpenRouter gemini-2.5-flash."""
    del principal
    settings: Settings = request.app.state.settings
    media: MediaService = request.app.state.media_service
    try:
        data = await _read_bounded_upload_file(file, MAX_AUDIO_BYTES)
        result = await media.transcribe_voice(
            file.filename or "voice.webm",
            file.content_type or "audio/webm",
            data,
            agent_id=agent_id,
        )
    except Exception as exc:
        _raise_media_http_error(exc, settings)
    finally:
        await file.close()
    return result


@router.get("/uploads/{upload_id}/preview")
async def preview_upload(
    upload_id: str,
    request: Request,
    raw: bool = Query(default=False),
    principal: Principal = Depends(require_principal),
) -> FileResponse:
    """Serve safe preview thumbnail/audio/video/file bytes with nosniff and forced attachment on active content."""
    del principal
    settings: Settings = request.app.state.settings
    media: MediaService = request.app.state.media_service
    try:
        preview = await media.get_preview(upload_id, raw=raw)
    except Exception as exc:
        _raise_media_http_error(exc, settings)

    headers = {"X-Content-Type-Options": "nosniff"}
    if not preview.inline:
        headers["Content-Disposition"] = f'attachment; filename="{preview.filename}"'
        return FileResponse(
            path=preview.path,
            media_type=preview.media_type,
            headers=headers,
            content_disposition_type="attachment",
        )
    return FileResponse(
        path=preview.path,
        media_type=preview.media_type,
        headers=headers,
        content_disposition_type="inline",
    )
