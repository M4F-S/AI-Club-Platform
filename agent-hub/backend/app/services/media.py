"""Chunked 5 MiB media uploads, ffmpeg + OpenRouter preprocessing, and 2.0 GiB quota reaper."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import shutil
import time
import uuid
import zipfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from pypdf import PdfReader

from app.adapters.base import (
    AgentAdapter,
    AttachmentRef,
    sanitize_upload_filename,
)
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets
from app.services.run_manager import UnknownAgentError

CHUNK_SIZE_BYTES = 5_242_880  # 5 MiB
MAX_VIDEO_BYTES = 262_144_000  # 250 MiB
MAX_AUDIO_BYTES = 52_428_800  # 50 MiB
MAX_FILE_BYTES = 52_428_800  # 50 MiB
MAX_IMAGE_BYTES = 26_214_400  # 25 MiB
DEFAULT_RAW_TTL_SECONDS = 72 * 3600.0
DEFAULT_MAX_EXTRACTED_TEXT_BYTES = 32 * 1024
DEFAULT_MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_REAPER_INTERVAL_SECONDS = 300.0
DEFAULT_OPENROUTER_MODEL = "google/gemini-3.8-flash"
KEYFRAME_COUNT = 6
MAX_ZIP_PREVIEW_ENTRIES = 500
FFMPEG_TIMEOUT_SECONDS = 120.0
FFPROBE_TIMEOUT_SECONDS = 15.0
WHISPER_TIMEOUT_SECONDS = 90.0
_WHISPER_BLANK_RE = re.compile(r"\[BLANK_AUDIO\]|\(blank audio\)", re.IGNORECASE)

_UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

INLINE_SAFE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "audio/mpeg",
        "audio/mp4",
        "audio/ogg",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
    }
)

INLINE_SAFE_VIDEO_MIME_TYPES: frozenset[str] = frozenset(
    {
        "video/mp4",
        "video/webm",
    }
)

_TEXT_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-javascript",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/csv",
        "application/sql",
    }
)

_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".py",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".rs",
        ".go",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".log",
        ".csv",
        ".tsv",
        ".sql",
        ".sh",
        ".bash",
        ".zsh",
        ".html",
        ".htm",
        ".css",
        ".xml",
        ".svg",
        ".env",
    }
)

CommandRunner = Callable[[Sequence[str]], Awaitable[tuple[int, bytes, bytes]]]


class UploadNotFoundError(LookupError):
    """Raised when an upload ID is missing or invalid."""


class UploadTooLargeError(ValueError):
    """Raised when a file or chunk exceeds hard size limits (HTTP 413)."""


class UploadOffsetMismatchError(RuntimeError):
    """Raised when PATCH Upload-Offset does not match current received bytes (HTTP 409)."""

    def __init__(self, current_offset: int, supplied_offset: int) -> None:
        super().__init__(
            f"Upload offset mismatch: expected {current_offset}, got {supplied_offset}"
        )
        self.current_offset = current_offset
        self.supplied_offset = supplied_offset


class UploadConflictError(RuntimeError):
    """Raised when an upload state prevents the requested operation (HTTP 409)."""


class UploadChecksumError(ValueError):
    """Raised when completed upload bytes fail SHA-256 verification (HTTP 400)."""


class MediaProcessingError(RuntimeError):
    """Raised when strict media preprocessing (e.g. voice transcription) fails."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class UploadSession:
    """Metadata returned by `MediaService.init_upload`."""

    upload_id: str
    agent_id: str
    filename: str
    safe_name: str
    mime_type: str
    kind: str
    size_bytes: int
    chunk_size: int
    offset: int
    staging_path: str
    agent_visible_path: str
    sha256: str = ""


@dataclass
class PreviewFile:
    """Safe file descriptor returned by `MediaService.get_preview`."""

    path: Path
    media_type: str
    filename: str
    inline: bool


def normalize_mime_type(mime_type: str) -> str:
    """Strip parameters and lowercase a MIME type header value."""
    base = (mime_type or "").split(";", 1)[0].strip().lower()
    return base or "application/octet-stream"


def classify_modality(mime_type: str) -> tuple[str, int]:
    """Map a MIME type to `(kind, max_size_bytes)` enforcing modality caps."""
    normalized = normalize_mime_type(mime_type)
    if normalized.startswith("video/"):
        return "video", MAX_VIDEO_BYTES
    if normalized.startswith("audio/"):
        return "audio", MAX_AUDIO_BYTES
    if normalized.startswith("image/"):
        return "image", MAX_IMAGE_BYTES
    return "file", MAX_FILE_BYTES


def validate_upload_id(upload_id: str) -> str:
    """Validate that an upload ID is a strict 32-char lowercase hex UUID."""
    clean = (upload_id or "").strip().lower()
    if not _UPLOAD_ID_RE.fullmatch(clean):
        raise UploadNotFoundError(f"Unknown upload: {upload_id!r}")
    return clean


def truncate_utf8_bytes(text: str, max_bytes: int = DEFAULT_MAX_EXTRACTED_TEXT_BYTES) -> str:
    """Truncate text cleanly on a UTF-8 codepoint boundary to at most `max_bytes`."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


async def _default_command_runner(
    argv: Sequence[str], *, timeout: float = FFMPEG_TIMEOUT_SECONDS
) -> tuple[int, bytes, bytes]:
    """Execute ffmpeg/ffprobe without a shell and reap cleanly on timeout."""
    if not argv:
        return 1, b"", b"empty command"
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        return 127, b"", str(exc).encode("utf-8", errors="replace")

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        return 124, b"", b"command timed out"
    except asyncio.CancelledError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    return int(proc.returncode or 0), stdout, stderr


def _compute_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _append_bytes_to_file(path: Path, offset: int, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+b") as fh:
        fh.seek(0, os.SEEK_END)
        actual_size = fh.tell()
        if actual_size != offset:
            raise UploadConflictError(
                f"Upload part file size ({actual_size}) drifted from offset ({offset})"
            )
        fh.write(data)
        fh.flush()


def _ensure_staging_dir(staging_dir: Path, uid: int, gid: int) -> None:
    created_dirs: list[Path] = []
    cur = staging_dir
    while not cur.exists():
        created_dirs.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    staging_dir.mkdir(parents=True, exist_ok=True)
    is_root = os.geteuid() == 0
    for d in reversed(created_dirs):
        try:
            os.chmod(d, 0o750)
        except OSError:
            pass
        if is_root and uid >= 0 and gid >= 0:
            try:
                os.chown(d, uid, gid)
            except OSError:
                pass


def _stage_file_atomically(src: Path, dst: Path, uid: int, gid: int) -> None:
    _ensure_staging_dir(dst.parent, uid, gid)
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        sibling = dst.parent / f".{dst.name}.{uuid.uuid4().hex}.tmp"
        try:
            shutil.copyfile(src, sibling)
            os.replace(sibling, dst)
        finally:
            if sibling.exists():
                try:
                    sibling.unlink()
                except OSError:
                    pass
        try:
            src.unlink()
        except OSError:
            pass
    try:
        os.chmod(dst, 0o640)
    except OSError:
        pass
    if os.geteuid() == 0 and uid >= 0 and gid >= 0:
        try:
            os.chown(dst, uid, gid)
        except OSError:
            pass


def _write_new_file_atomically(dst: Path, data: bytes, uid: int, gid: int) -> None:
    _ensure_staging_dir(dst.parent, uid, gid)
    sibling = dst.parent / f".{dst.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(sibling, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(sibling, dst)
    finally:
        if sibling.exists():
            try:
                sibling.unlink()
            except OSError:
                pass
    try:
        os.chmod(dst, 0o640)
    except OSError:
        pass
    if os.geteuid() == 0 and uid >= 0 and gid >= 0:
        try:
            os.chown(dst, uid, gid)
        except OSError:
            pass


def _extract_document_text(path: Path, mime_type: str, filename: str) -> tuple[str, list[str]]:
    """Extract safe bounded text preview (<= 32 KiB) for PDF, ZIP, and UTF-8 files."""
    warnings: list[str] = []
    norm_mime = normalize_mime_type(mime_type)
    suffix = Path(filename).suffix.lower()

    if norm_mime == "application/pdf" or suffix == ".pdf":
        try:
            reader = PdfReader(str(path))
            chunks: list[str] = []
            used = 0
            for page in reader.pages:
                page_text = (page.extract_text() or "").strip()
                if not page_text:
                    continue
                chunks.append(page_text)
                used += len(page_text.encode("utf-8")) + 2
                if used >= DEFAULT_MAX_EXTRACTED_TEXT_BYTES:
                    break
            return truncate_utf8_bytes("\n\n".join(chunks)), warnings
        except Exception as exc:
            warnings.append(f"pdf_extract_failed: {exc.__class__.__name__}")
            return "", warnings

    if norm_mime in {"application/zip", "application/x-zip-compressed"} or suffix == ".zip":
        try:
            lines: list[str] = []
            with zipfile.ZipFile(path, "r") as zf:
                infos = zf.infolist()
                for info in infos[:MAX_ZIP_PREVIEW_ENTRIES]:
                    clean_name = info.filename.replace("\r", "").replace("\n", "")
                    lines.append(f"{clean_name} ({info.file_size} bytes)")
                if len(infos) > MAX_ZIP_PREVIEW_ENTRIES:
                    lines.append(f"... ({len(infos) - MAX_ZIP_PREVIEW_ENTRIES} more entries)")
            return truncate_utf8_bytes("\n".join(lines)), warnings
        except Exception as exc:
            warnings.append(f"zip_preview_failed: {exc.__class__.__name__}")
            return "", warnings

    is_text = (
        norm_mime.startswith("text/")
        or norm_mime in _TEXT_MIME_TYPES
        or suffix in _TEXT_SUFFIXES
    )
    if is_text:
        try:
            with open(path, "rb") as fh:
                sample = fh.read(DEFAULT_MAX_EXTRACTED_TEXT_BYTES + 64)
            if b"\x00" in sample[:4096]:
                return "", warnings
            decoded = sample.decode("utf-8", errors="replace")
            return truncate_utf8_bytes(decoded), warnings
        except Exception as exc:
            warnings.append(f"text_preview_failed: {exc.__class__.__name__}")
            return "", warnings

    return "", warnings


def _encode_data_url(path: Path, mime_type: str) -> str:
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{normalize_mime_type(mime_type)};base64,{b64}"


def _parse_metadata(raw_json: str | None) -> dict[str, Any]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _unlink_file_size(path: Path) -> int:
    """Unlink a file or symlink and return its logical size in bytes (0 if absent)."""
    try:
        st = path.lstat()
    except OSError:
        return 0
    if not (os.path.isfile(path) or path.is_symlink()):
        return 0
    try:
        path.unlink()
        return int(st.st_size)
    except OSError:
        return 0


def _guess_preview_mime(preview_path: Path, stored_mime: str) -> str:
    suffix = preview_path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    if suffix == ".gif":
        return "image/gif"
    if suffix == ".mp3":
        return "audio/mpeg"
    norm = normalize_mime_type(stored_mime)
    if norm and norm != "application/octet-stream":
        return norm
    guessed, _ = mimetypes.guess_type(preview_path.name)
    return normalize_mime_type(guessed or "application/octet-stream")


class MediaService:
    """Manages chunked uploads, ffmpeg/OpenRouter preprocessing, previews, and quota reaping."""

    def __init__(
        self,
        db: Database,
        registry: Mapping[str, AgentAdapter],
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        ffmpeg_runner: CommandRunner | None = None,
        ffprobe_runner: CommandRunner | None = None,
        whisper_runner: CommandRunner | None = None,
        raw_ttl_seconds: float = DEFAULT_RAW_TTL_SECONDS,
        chunk_size_bytes: int = CHUNK_SIZE_BYTES,
        reaper_interval_seconds: float = DEFAULT_REAPER_INTERVAL_SECONDS,
        openrouter_model: str = DEFAULT_OPENROUTER_MODEL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.registry = registry
        self.settings = settings
        self.upload_dir = Path(settings.upload_dir)
        self._tmp_dir = self.upload_dir / "tmp"
        self._derived_dir = self.upload_dir / "derived"
        self._voice_dir = self.upload_dir / "voice"
        self.raw_ttl_seconds = float(raw_ttl_seconds)
        self.chunk_size_bytes = int(chunk_size_bytes)
        self.reaper_interval_seconds = float(reaper_interval_seconds)
        self.openrouter_model = openrouter_model
        self._clock = clock

        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=60.0)
        self._ffmpeg_runner = ffmpeg_runner
        self._ffprobe_runner = ffprobe_runner
        self._whisper_runner = whisper_runner
        self._quota_lock = asyncio.Lock()
        self._upload_locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def aclose(self) -> None:
        """Close the owned HTTP client if this service created one."""
        if self._owns_http_client:
            await self._http_client.aclose()

    def _acquire_upload_lock_pair(self, upload_id: str) -> asyncio.Lock:
        lock, refs = self._upload_locks.get(upload_id, (asyncio.Lock(), 0))
        self._upload_locks[upload_id] = (lock, refs + 1)
        return lock

    def _release_upload_lock_pair(self, upload_id: str) -> None:
        entry = self._upload_locks.get(upload_id)
        if entry is None:
            return
        lock, refs = entry
        if refs <= 1:
            self._upload_locks.pop(upload_id, None)
        else:
            self._upload_locks[upload_id] = (lock, refs - 1)

    def _tmp_part_path(self, upload_id: str) -> Path:
        return (self._tmp_dir / f"{upload_id}.part").resolve()

    def _upload_derived_dir(self, upload_id: str) -> Path:
        return (self._derived_dir / upload_id).resolve()

    def _get_adapter(self, agent_id: str) -> AgentAdapter:
        adapter = self.registry.get(agent_id)
        if adapter is None:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")
        return adapter

    async def _run_ffmpeg(self, argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        if self._ffmpeg_runner is not None:
            return await self._ffmpeg_runner(argv)
        return await _default_command_runner(argv, timeout=FFMPEG_TIMEOUT_SECONDS)

    async def _run_ffprobe(self, argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        if self._ffprobe_runner is not None:
            return await self._ffprobe_runner(argv)
        return await _default_command_runner(argv, timeout=FFPROBE_TIMEOUT_SECONDS)

    def _has_local_whisper(self) -> bool:
        if self._whisper_runner is not None:
            return True
        return (
            self.settings.whisper_cpp_bin.is_file()
            and self.settings.whisper_cpp_model.is_file()
        )

    async def _run_whisper(self, argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        if self._whisper_runner is not None:
            return await self._whisper_runner(argv)
        return await _default_command_runner(argv, timeout=WHISPER_TIMEOUT_SECONDS)

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self.settings.configured_secrets())

    def _allowed_roots(self) -> list[Path]:
        roots = [self.upload_dir.resolve()]
        for adapter in self.registry.values():
            try:
                probe_host, _ = adapter.stage_upload_path("probe.bin")
                roots.append(probe_host.parent.resolve())
            except Exception:
                continue
        return roots

    def _is_under_allowed_roots(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return any(
            resolved != root and resolved.is_relative_to(root)
            for root in self._allowed_roots()
        )

    def _attachment_from_row(self, row: Any) -> AttachmentRef:
        meta = _parse_metadata(row["metadata_json"])
        raw_urls = meta.get("image_data_urls")
        image_urls = (
            [str(u) for u in raw_urls if isinstance(u, str)]
            if isinstance(raw_urls, list)
            else []
        )
        return AttachmentRef(
            upload_id=str(row["id"]),
            kind=str(row["kind"] or "file"),
            filename=str(row["filename"]),
            mime_type=str(row["mime_type"]),
            agent_visible_path=str(row["agent_visible_path"]),
            transcript=str(row["transcript"] or ""),
            extracted_text=str(row["extracted_text"] or ""),
            image_data_urls=image_urls,
            thumbnail_url=str(meta.get("thumbnail_url") or ""),
        )

    async def init_upload(
        self,
        agent_id: str,
        filename: str,
        mime_type: str,
        size_bytes: int,
        *,
        sha256: str = "",
    ) -> UploadSession:
        """Validate limits, reclaim quota/TTL if needed, sanitize filename, and open a session."""
        clean_agent = (agent_id or "").strip()
        adapter = self._get_adapter(clean_agent)
        norm_mime = normalize_mime_type(mime_type)
        kind, max_bytes = classify_modality(norm_mime)

        if size_bytes <= 0:
            raise ValueError("size_bytes must be positive")
        if size_bytes > max_bytes:
            raise UploadTooLargeError(
                f"{kind} upload ({size_bytes} bytes) exceeds limit of {max_bytes} bytes"
            )

        clean_sha = (sha256 or "").strip().lower()
        if clean_sha and not _SHA256_RE.fullmatch(clean_sha):
            raise ValueError("sha256 must be a 64-character hex digest")

        safe_basename = sanitize_upload_filename(filename)
        upload_id = uuid.uuid4().hex
        safe_name = f"{upload_id[:8]}_{safe_basename}"
        host_staging_path, agent_visible_path = adapter.stage_upload_path(safe_name)
        staging_dir = host_staging_path.parent.resolve()
        if not host_staging_path.resolve().is_relative_to(staging_dir):
            raise ValueError(f"Unsafe upload path for {filename!r}")

        now = self._clock()
        await self.enforce_quota_and_ttl(now, reserve_bytes=size_bytes)

        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        part_path = self._tmp_part_path(upload_id)
        fd = os.open(part_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        os.close(fd)

        expires_at = now + self.raw_ttl_seconds
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, sha256, status,
                    staging_path, agent_visible_path, preview_path,
                    transcript, extracted_text, metadata_json,
                    raw_deleted, created_at, completed_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'uploading', ?, ?, '', '', '', '{}', 0, ?, NULL, ?)
                """,
                (
                    upload_id,
                    clean_agent,
                    safe_basename,
                    safe_name,
                    norm_mime,
                    kind,
                    int(size_bytes),
                    clean_sha,
                    str(host_staging_path),
                    agent_visible_path,
                    now,
                    expires_at,
                ),
            )
            await conn.commit()

        return UploadSession(
            upload_id=upload_id,
            agent_id=clean_agent,
            filename=safe_basename,
            safe_name=safe_name,
            mime_type=norm_mime,
            kind=kind,
            size_bytes=int(size_bytes),
            chunk_size=self.chunk_size_bytes,
            offset=0,
            staging_path=str(host_staging_path),
            agent_visible_path=agent_visible_path,
            sha256=clean_sha,
        )

    async def append_chunk(self, upload_id: str, offset: int, data: bytes) -> int:
        """Append an offset-verified chunk (<= 5 MiB) and return the new offset."""
        clean_id = validate_upload_id(upload_id)
        if offset < 0:
            raise ValueError("Upload-Offset must be non-negative")
        if len(data) > self.chunk_size_bytes:
            raise UploadTooLargeError(
                f"Chunk size ({len(data)} bytes) exceeds {self.chunk_size_bytes} bytes"
            )

        lock = self._acquire_upload_lock_pair(clean_id)
        try:
            async with lock:
                async with self.db.connect() as conn:
                    row = await (
                        await conn.execute(
                            "SELECT id, status, size_bytes, received_bytes FROM uploads WHERE id = ?",
                            (clean_id,),
                        )
                    ).fetchone()
                    if row is None:
                        raise UploadNotFoundError(f"Unknown upload: {clean_id}")
                    if str(row["status"]) != "uploading":
                        raise UploadConflictError(
                            f"Upload {clean_id} is not accepting chunks (status={row['status']})"
                        )
                    current_offset = int(row["received_bytes"])
                    total_size = int(row["size_bytes"])
                    if offset != current_offset:
                        raise UploadOffsetMismatchError(current_offset, offset)
                    new_offset = current_offset + len(data)
                    if new_offset > total_size:
                        raise UploadTooLargeError(
                            f"Chunk overflows declared size ({new_offset} > {total_size})"
                        )

                    part_path = self._tmp_part_path(clean_id)
                    if not part_path.is_file():
                        raise UploadConflictError(f"Upload part file missing for {clean_id}")

                    await asyncio.to_thread(_append_bytes_to_file, part_path, current_offset, data)
                    await conn.execute(
                        "UPDATE uploads SET received_bytes = ? WHERE id = ?",
                        (new_offset, clean_id),
                    )
                    await conn.commit()
                    return new_offset
        finally:
            self._release_upload_lock_pair(clean_id)

    async def complete_upload(self, upload_id: str) -> AttachmentRef:
        """Finalize upload, stage atomically, run modality preprocessing, and return AttachmentRef."""
        clean_id = validate_upload_id(upload_id)
        lock = self._acquire_upload_lock_pair(clean_id)
        try:
            async with lock:
                async with self.db.connect() as conn:
                    row = await (
                        await conn.execute("SELECT * FROM uploads WHERE id = ?", (clean_id,))
                    ).fetchone()
                    if row is None:
                        raise UploadNotFoundError(f"Unknown upload: {clean_id}")
                    row_status = str(row["status"])
                    if row_status == "ready":
                        return self._attachment_from_row(row)
                    if row_status != "uploading":
                        raise UploadConflictError(
                            f"Upload {clean_id} cannot be completed (status={row_status})"
                        )

                    received = int(row["received_bytes"])
                    expected_size = int(row["size_bytes"])
                    if received != expected_size:
                        raise UploadConflictError(
                            f"Upload {clean_id} incomplete ({received}/{expected_size} bytes)"
                        )

                    part_path = self._tmp_part_path(clean_id)
                    if not part_path.is_file() or part_path.stat().st_size != expected_size:
                        raise UploadConflictError(
                            f"Upload part file size mismatch for {clean_id}"
                        )

                    computed_sha = await asyncio.to_thread(_compute_sha256_file, part_path)
                    expected_sha = str(row["sha256"] or "").strip().lower()
                    if expected_sha and not hmac.compare_digest(computed_sha, expected_sha):
                        _unlink_file_size(part_path)
                        await conn.execute(
                            "UPDATE uploads SET status = 'failed', raw_deleted = 1 WHERE id = ?",
                            (clean_id,),
                        )
                        await conn.commit()
                        raise UploadChecksumError("SHA-256 verification failed")

                    agent_id = str(row["agent_id"])
                    adapter = self._get_adapter(agent_id)
                    staging_path = Path(str(row["staging_path"]))
                    filename = str(row["filename"])
                    mime_type = str(row["mime_type"])
                    kind = str(row["kind"])

                    await asyncio.to_thread(
                        _stage_file_atomically,
                        part_path,
                        staging_path,
                        adapter.spec.uid,
                        adapter.spec.gid,
                    )
                    await conn.execute(
                        "UPDATE uploads SET status = 'processing', sha256 = ? WHERE id = ?",
                        (computed_sha, clean_id),
                    )
                    await conn.commit()

                # Run modality preprocessing outside the DB write transaction.
                try:
                    transcript, extracted_text, preview_path, meta = await self._preprocess_media(
                        upload_id=clean_id,
                        adapter=adapter,
                        staged_path=staging_path,
                        filename=filename,
                        mime_type=mime_type,
                        kind=kind,
                    )
                except BaseException as exc:
                    err_detail = self._scrub(
                        f"preprocess_failed: {exc.__class__.__name__}: {exc}"
                    )[:300]
                    fail_meta = json.dumps({"warnings": [err_detail]}, separators=(",", ":"))
                    try:
                        async with self.db.connect() as conn:
                            await conn.execute(
                                "UPDATE uploads SET status = 'failed', metadata_json = ? WHERE id = ?",
                                (fail_meta, clean_id),
                            )
                            await conn.commit()
                    except Exception:
                        pass
                    raise

                now = self._clock()
                expires_at = now + self.raw_ttl_seconds
                meta_json = json.dumps(meta, separators=(",", ":"))
                async with self.db.connect() as conn:
                    await conn.execute(
                        """
                        UPDATE uploads
                        SET status = 'ready',
                            preview_path = ?,
                            transcript = ?,
                            extracted_text = ?,
                            metadata_json = ?,
                            completed_at = ?,
                            expires_at = ?
                        WHERE id = ?
                        """,
                        (
                            preview_path,
                            transcript,
                            extracted_text,
                            meta_json,
                            now,
                            expires_at,
                            clean_id,
                        ),
                    )
                    await conn.commit()
                    final_row = await (
                        await conn.execute("SELECT * FROM uploads WHERE id = ?", (clean_id,))
                    ).fetchone()
                assert final_row is not None
                return self._attachment_from_row(final_row)
        finally:
            self._release_upload_lock_pair(clean_id)

    async def _probe_duration(self, path: Path) -> float:
        argv = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
        rc, stdout, _ = await self._run_ffprobe(argv)
        if rc != 0:
            return 0.0
        text = stdout.decode("utf-8", errors="replace").strip()
        try:
            value = float(text)
        except ValueError:
            return 0.0
        if not math.isfinite(value) or value <= 0.0:
            return 0.0
        return value

    async def _normalize_audio_to_mp3(self, src_path: Path, mp3_path: Path) -> tuple[bool, str]:
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        argv = [
            "ffmpeg",
            "-y",
            "-i",
            str(src_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
            str(mp3_path),
        ]
        rc, _, stderr = await self._run_ffmpeg(argv)
        if rc != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
            detail = self._scrub(stderr.decode("utf-8", errors="replace").strip())
            return False, detail[:300] or f"ffmpeg exited {rc}"
        return True, ""

    async def _normalize_audio_to_wav16k(self, src_path: Path, wav_path: Path) -> tuple[bool, str]:
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        argv = [
            "ffmpeg",
            "-y",
            "-i",
            str(src_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ]
        rc, _, stderr = await self._run_ffmpeg(argv)
        if rc != 0 or not wav_path.is_file() or wav_path.stat().st_size == 0:
            detail = self._scrub(stderr.decode("utf-8", errors="replace").strip())
            return False, detail[:300] or f"ffmpeg wav exited {rc}"
        return True, ""

    async def _transcribe_with_whisper_cpp(self, wav_path: Path) -> str:
        argv = [
            str(self.settings.whisper_cpp_bin),
            "-m",
            str(self.settings.whisper_cpp_model),
            "-f",
            str(wav_path),
            "-nt",
            "-np",
            "-t",
            "2",
        ]
        rc, stdout, stderr = await self._run_whisper(argv)
        if rc != 0:
            detail = self._scrub(stderr.decode("utf-8", errors="replace").strip())
            raise MediaProcessingError(
                f"whisper.cpp exited {rc}: {detail[:300]}",
                status_code=502,
            )
        raw_text = stdout.decode("utf-8", errors="replace")
        cleaned = _WHISPER_BLANK_RE.sub("", raw_text)
        return " ".join(cleaned.split()).strip()

    async def _transcribe_audio(
        self,
        src_path: Path,
        mp3_path: Path,
        derived_dir: Path,
        stem: str,
    ) -> tuple[str, str, str]:
        """Transcribe audio via local whisper.cpp primary with OpenRouter fallback."""
        local_err: MediaProcessingError | None = None
        if self._has_local_whisper():
            wav_path = derived_dir / f"{stem}_16k.wav"
            try:
                wav_ok, wav_detail = await self._normalize_audio_to_wav16k(src_path, wav_path)
                if not wav_ok:
                    raise MediaProcessingError(
                        f"WAV normalization failed: {wav_detail}",
                        status_code=502,
                    )
                text = await self._transcribe_with_whisper_cpp(wav_path)
                return text, "whisper.cpp", self.settings.whisper_cpp_model.name
            except MediaProcessingError as exc:
                local_err = exc
            finally:
                _unlink_file_size(wav_path)

        if self.settings.openrouter_api_key:
            text = await self._transcribe_mp3(mp3_path)
            return text, "openrouter", self.openrouter_model

        if local_err is not None:
            raise local_err
        raise MediaProcessingError(
            "No STT provider configured (local whisper.cpp unavailable and OPENROUTER_API_KEY unset)",
            status_code=503,
        )

    async def _extract_video_keyframes(
        self, src_path: Path, derived_dir: Path, duration_s: float
    ) -> tuple[list[Path], str]:
        derived_dir.mkdir(parents=True, exist_ok=True)
        effective_duration = duration_s if duration_s > 0.0 else float(KEYFRAME_COUNT)
        fps = KEYFRAME_COUNT / max(effective_duration, 0.1)
        pattern = derived_dir / "frame_%02d.jpg"
        argv = [
            "ffmpeg",
            "-y",
            "-i",
            str(src_path),
            "-vf",
            f"fps={fps:.6f},scale='min(1024,iw)':-2",
            "-frames:v",
            str(KEYFRAME_COUNT),
            "-q:v",
            "4",
            str(pattern),
        ]
        rc, _, stderr = await self._run_ffmpeg(argv)
        frames = sorted(
            p for p in derived_dir.glob("frame_*.jpg") if p.is_file() and p.stat().st_size > 0
        )
        if rc != 0 and not frames:
            detail = self._scrub(stderr.decode("utf-8", errors="replace").strip())
            return [], detail[:300] or f"ffmpeg keyframes exited {rc}"
        return frames, ""

    def _extract_openrouter_text(self, payload: dict[str, Any]) -> str:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            return ""
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(item.get("text", "")).strip()
                for item in content
                if isinstance(item, dict) and item.get("text")
            ]
            return "\n".join(p for p in parts if p).strip()
        return ""

    async def _call_openrouter(self, content_parts: list[dict[str, Any]]) -> str:
        if not self.settings.openrouter_api_key:
            raise MediaProcessingError(
                "OPENROUTER_API_KEY is not configured",
                status_code=503,
            )
        url = f"{self.settings.openrouter_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openrouter_api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.openrouter_model,
            "messages": [{"role": "user", "content": content_parts}],
        }
        try:
            resp = await self._http_client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise MediaProcessingError(
                f"OpenRouter request failed: {self._scrub(str(exc))}",
                status_code=502,
            ) from exc

        if resp.status_code >= 400:
            err_text = self._scrub(resp.text[:400])
            raise MediaProcessingError(
                f"OpenRouter returned HTTP {resp.status_code}: {err_text}",
                status_code=502,
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise MediaProcessingError(
                "OpenRouter returned invalid JSON",
                status_code=502,
            ) from exc
        if not isinstance(payload, dict):
            raise MediaProcessingError("OpenRouter returned unexpected payload", status_code=502)
        return self._extract_openrouter_text(payload)

    async def _transcribe_mp3(self, mp3_path: Path) -> str:
        audio_b64 = await asyncio.to_thread(
            lambda: base64.b64encode(mp3_path.read_bytes()).decode("ascii")
        )
        return await self._call_openrouter(
            [
                {
                    "type": "text",
                    "text": "Transcribe this audio accurately. Return only the transcript text.",
                },
                {
                    "type": "input_audio",
                    "input_audio": {"data": audio_b64, "format": "mp3"},
                },
            ]
        )

    async def _caption_image(self, image_path: Path, mime_type: str) -> str:
        data_url = await asyncio.to_thread(_encode_data_url, image_path, mime_type)
        return await self._call_openrouter(
            [
                {
                    "type": "text",
                    "text": (
                        "Describe this image concisely and accurately for a text-only "
                        "technical agent, including any visible text, errors, metrics, or UI state."
                    ),
                },
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
        )

    async def _preprocess_media(
        self,
        *,
        upload_id: str,
        adapter: AgentAdapter,
        staged_path: Path,
        filename: str,
        mime_type: str,
        kind: str,
    ) -> tuple[str, str, str, dict[str, Any]]:
        transcript = ""
        extracted_text = ""
        preview_path = str(staged_path)
        meta: dict[str, Any] = {}
        warnings: list[str] = []
        derived_dir = self._upload_derived_dir(upload_id)
        stem = Path(filename).stem or "media"

        if kind == "audio":
            duration_s = await self._probe_duration(staged_path)
            if duration_s > 0.0:
                meta["duration_s"] = duration_s
            mp3_path = derived_dir / f"{stem}.mp3"
            ok, err = await self._normalize_audio_to_mp3(staged_path, mp3_path)
            if ok:
                meta["normalized_audio_path"] = str(mp3_path)
                preview_path = str(mp3_path)
                if self._has_local_whisper() or self.settings.openrouter_api_key:
                    try:
                        transcript, stt_provider, stt_model = await self._transcribe_audio(
                            staged_path, mp3_path, derived_dir, stem
                        )
                        meta["stt_provider"] = stt_provider
                        meta["stt_model"] = stt_model
                    except MediaProcessingError as exc:
                        warnings.append(self._scrub(str(exc)))
            else:
                warnings.append(f"audio_normalize_failed: {err}")
            meta["thumbnail_url"] = f"/api/uploads/{upload_id}/preview"

        elif kind == "video":
            duration_s = await self._probe_duration(staged_path)
            if duration_s > 0.0:
                meta["duration_s"] = duration_s

            mp3_path = derived_dir / f"{stem}.mp3"
            audio_ok, audio_err = await self._normalize_audio_to_mp3(staged_path, mp3_path)
            if audio_ok:
                meta["normalized_audio_path"] = str(mp3_path)
                if self._has_local_whisper() or self.settings.openrouter_api_key:
                    try:
                        transcript, stt_provider, stt_model = await self._transcribe_audio(
                            staged_path, mp3_path, derived_dir, stem
                        )
                        meta["stt_provider"] = stt_provider
                        meta["stt_model"] = stt_model
                    except MediaProcessingError as exc:
                        warnings.append(self._scrub(str(exc)))
            else:
                warnings.append(f"video_audio_skipped: {audio_err}")

            keyframes, frame_err = await self._extract_video_keyframes(
                staged_path, derived_dir, duration_s
            )
            if keyframes:
                meta["keyframe_paths"] = [str(p) for p in keyframes]
                preview_path = str(keyframes[0])
                meta["thumbnail_url"] = f"/api/uploads/{upload_id}/preview"
                if adapter.spec.runtime_type == "hermes":
                    inline_urls: list[str] = []
                    used_bytes = 0
                    for kf in keyframes:
                        try:
                            kf_size = kf.stat().st_size
                        except OSError:
                            continue
                        if used_bytes + kf_size > DEFAULT_MAX_INLINE_IMAGE_BYTES:
                            warnings.append("video_keyframes_inline_truncated")
                            break
                        try:
                            inline_urls.append(
                                await asyncio.to_thread(_encode_data_url, kf, "image/jpeg")
                            )
                            used_bytes += kf_size
                        except OSError as exc:
                            warnings.append(f"keyframe_encode_failed: {exc.__class__.__name__}")
                    if inline_urls:
                        meta["image_data_urls"] = inline_urls
                elif adapter.spec.runtime_type == "c99" and self.settings.openrouter_api_key:
                    try:
                        extracted_text = truncate_utf8_bytes(
                            await self._caption_image(keyframes[0], "image/jpeg")
                        )
                    except MediaProcessingError as exc:
                        warnings.append(self._scrub(str(exc)))
            else:
                warnings.append(f"video_keyframes_failed: {frame_err}")
                meta["thumbnail_url"] = ""

        elif kind == "image":
            preview_path = str(staged_path)
            meta["thumbnail_url"] = f"/api/uploads/{upload_id}/preview"
            if adapter.spec.runtime_type == "c99":
                if self.settings.openrouter_api_key:
                    try:
                        extracted_text = truncate_utf8_bytes(
                            await self._caption_image(staged_path, mime_type)
                        )
                    except MediaProcessingError as exc:
                        warnings.append(self._scrub(str(exc)))
            elif adapter.spec.runtime_type == "hermes":
                try:
                    if staged_path.stat().st_size <= DEFAULT_MAX_INLINE_IMAGE_BYTES:
                        data_url = await asyncio.to_thread(
                            _encode_data_url, staged_path, mime_type
                        )
                        meta["image_data_urls"] = [data_url]
                    else:
                        warnings.append("image_inline_skipped_size")
                except OSError as exc:
                    warnings.append(f"image_encode_failed: {exc.__class__.__name__}")

        else:
            preview_path = str(staged_path)
            meta["thumbnail_url"] = ""
            extracted_text, doc_warnings = await asyncio.to_thread(
                _extract_document_text, staged_path, mime_type, filename
            )
            warnings.extend(doc_warnings)

        if warnings:
            meta["warnings"] = [self._scrub(w) for w in warnings]
        return transcript, extracted_text, preview_path, meta

    async def transcribe_voice(
        self,
        filename: str,
        mime_type: str,
        data: bytes,
        *,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Normalize a small voice note with ffmpeg and transcribe via OpenRouter gemini-2.5-flash."""
        if not data:
            raise ValueError("Voice audio payload is empty")
        if len(data) > MAX_AUDIO_BYTES:
            raise UploadTooLargeError(
                f"Voice upload ({len(data)} bytes) exceeds limit of {MAX_AUDIO_BYTES} bytes"
            )

        norm_mime = normalize_mime_type(mime_type or "audio/webm")
        safe_basename = sanitize_upload_filename(filename or "voice.webm")
        upload_id = uuid.uuid4().hex
        safe_name = f"{upload_id[:8]}_{safe_basename}"

        clean_agent = (agent_id or "").strip()
        if clean_agent:
            adapter = self._get_adapter(clean_agent)
            staged_path, agent_visible_path = adapter.stage_upload_path(safe_name)
            uid, gid = adapter.spec.uid, adapter.spec.gid
        else:
            self._voice_dir.mkdir(parents=True, exist_ok=True)
            staged_path = (self._voice_dir / safe_name).resolve()
            agent_visible_path = str(staged_path)
            uid, gid = -1, -1

        now = self._clock()
        await self.enforce_quota_and_ttl(now, reserve_bytes=len(data))
        derived_dir = self._upload_derived_dir(upload_id)
        stem = Path(safe_basename).stem or "voice"
        mp3_path = derived_dir / f"{stem}.mp3"

        try:
            await asyncio.to_thread(_write_new_file_atomically, staged_path, data, uid, gid)
            sha = await asyncio.to_thread(_compute_sha256_file, staged_path)
            duration_s = await self._probe_duration(staged_path)

            ok, err = await self._normalize_audio_to_mp3(staged_path, mp3_path)
            if not ok:
                raise MediaProcessingError(
                    f"Audio normalization failed: {self._scrub(err)}",
                    status_code=502,
                )

            transcript, stt_provider, stt_model = await self._transcribe_audio(
                staged_path, mp3_path, derived_dir, stem
            )
            meta: dict[str, Any] = {
                "duration_s": duration_s,
                "normalized_audio_path": str(mp3_path),
                "thumbnail_url": f"/api/uploads/{upload_id}/preview",
                "stt_provider": stt_provider,
                "stt_model": stt_model,
            }
            expires_at = now + self.raw_ttl_seconds
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    INSERT INTO uploads (
                        id, agent_id, filename, safe_name, mime_type, kind,
                        size_bytes, received_bytes, sha256, status,
                        staging_path, agent_visible_path, preview_path,
                        transcript, extracted_text, metadata_json,
                        raw_deleted, created_at, completed_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, 'audio', ?, ?, ?, 'ready', ?, ?, ?, ?, '', ?, 0, ?, ?, ?)
                    """,
                    (
                        upload_id,
                        clean_agent or "voice",
                        safe_basename,
                        safe_name,
                        norm_mime,
                        len(data),
                        len(data),
                        sha,
                        str(staged_path),
                        agent_visible_path,
                        str(mp3_path),
                        transcript,
                        json.dumps(meta, separators=(",", ":")),
                        now,
                        now,
                        expires_at,
                    ),
                )
                await conn.commit()
        except BaseException:
            _unlink_file_size(staged_path)
            _unlink_file_size(mp3_path)
            shutil.rmtree(derived_dir, ignore_errors=True)
            raise

        return {
            "transcript": transcript,
            "duration_s": duration_s,
            "upload_id": upload_id,
            "provider": stt_provider,
            "model": stt_model,
        }

    async def get_preview(self, upload_id: str, *, raw: bool = False) -> PreviewFile:
        """Resolve a safe preview or raw media file descriptor with nosniff/inline policy."""
        clean_id = validate_upload_id(upload_id)
        async with self.db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT filename, mime_type, kind, preview_path, staging_path, raw_deleted "
                    "FROM uploads WHERE id = ?",
                    (clean_id,),
                )
            ).fetchone()
        if row is None:
            raise UploadNotFoundError(f"Unknown upload: {clean_id}")

        preview_str = str(row["preview_path"] or "").strip()
        staging_str = str(row["staging_path"] or "").strip()
        raw_deleted = int(row["raw_deleted"] or 0)

        candidates: list[str] = []
        if raw:
            if staging_str and raw_deleted == 0:
                candidates.append(staging_str)
        else:
            if preview_str:
                candidates.append(preview_str)
            if staging_str and raw_deleted == 0 and staging_str not in candidates:
                candidates.append(staging_str)

        target: Path | None = None
        for raw_p in candidates:
            candidate = Path(raw_p)
            if self._is_under_allowed_roots(candidate) and candidate.is_file():
                target = candidate.resolve()
                break

        if target is None:
            raise UploadNotFoundError(f"Preview unavailable for upload: {clean_id}")

        media_type = _guess_preview_mime(target, str(row["mime_type"]))
        allowed_inline = (
            INLINE_SAFE_MIME_TYPES | INLINE_SAFE_VIDEO_MIME_TYPES
            if raw
            else INLINE_SAFE_MIME_TYPES
        )
        inline = media_type in allowed_inline
        safe_filename = sanitize_upload_filename(str(row["filename"] or target.name))
        return PreviewFile(
            path=target,
            media_type=media_type,
            filename=safe_filename,
            inline=inline,
        )

    async def enforce_quota_and_ttl(
        self,
        now_ts: float | None = None,
        *,
        reserve_bytes: int = 0,
    ) -> int:
        """Evict expired (72h) and oldest raw blobs so cache stays <= max_upload_cache_bytes."""
        now = float(now_ts) if now_ts is not None else self._clock()
        reserve = max(0, int(reserve_bytes))
        freed = 0

        async with self._quota_lock:
            async with self.db.connect() as conn:
                rows = await (
                    await conn.execute(
                        """
                        SELECT id, status, staging_path, preview_path, metadata_json,
                               raw_deleted, created_at, completed_at, expires_at
                        FROM uploads
                        ORDER BY COALESCE(completed_at, created_at) ASC, created_at ASC
                        """
                    )
                ).fetchall()

                # Pass 1: evict expired raw blobs and stale uploading temp files (preserve transcripts).
                tracked_tmp: set[Path] = set()
                for row in rows:
                    uid = str(row["id"])
                    status_val = str(row["status"])
                    raw_deleted = int(row["raw_deleted"] or 0)
                    created_at = float(row["created_at"] or 0.0)
                    completed_at = (
                        float(row["completed_at"]) if row["completed_at"] is not None else None
                    )
                    expires_at = (
                        float(row["expires_at"]) if row["expires_at"] is not None else None
                    )
                    part_path = self._tmp_part_path(uid)
                    if status_val == "uploading":
                        tracked_tmp.add(part_path)

                    is_expired = (
                        (expires_at is not None and expires_at <= now)
                        or (
                            completed_at is not None
                            and (now - completed_at) >= self.raw_ttl_seconds
                        )
                        or (
                            status_val in {"uploading", "processing"}
                            and (now - created_at) >= self.raw_ttl_seconds
                        )
                    )
                    if raw_deleted == 0 and is_expired:
                        staging_str = str(row["staging_path"] or "")
                        if staging_str:
                            freed += _unlink_file_size(Path(staging_str))
                        freed += _unlink_file_size(part_path)
                        tracked_tmp.discard(part_path)

                        preview_str = str(row["preview_path"] or "")
                        new_preview = "" if preview_str == staging_str else preview_str
                        new_status = (
                            "expired"
                            if status_val in {"uploading", "processing"}
                            else status_val
                        )
                        await conn.execute(
                            """
                            UPDATE uploads
                            SET raw_deleted = 1, status = ?, preview_path = ?
                            WHERE id = ?
                            """,
                            (new_status, new_preview, uid),
                        )

                # Clean orphaned tmp files older than raw_ttl_seconds.
                if self._tmp_dir.is_dir():
                    for p in list(self._tmp_dir.iterdir()):
                        try:
                            rp = p.resolve()
                            st = p.lstat()
                        except OSError:
                            continue
                        if not p.is_file() or rp in tracked_tmp:
                            continue
                        if (now - st.st_mtime) >= self.raw_ttl_seconds:
                            freed += _unlink_file_size(p)

                # Refresh rows for Pass 2 quota calculation.
                rows = await (
                    await conn.execute(
                        """
                        SELECT id, status, staging_path, preview_path, metadata_json,
                               raw_deleted, created_at, completed_at
                        FROM uploads
                        ORDER BY COALESCE(completed_at, created_at) ASC, created_at ASC
                        """
                    )
                ).fetchall()

                # Compute total logical bytes across all active tracked files + untracked upload_dir files.
                seen_paths: dict[Path, int] = {}
                for row in rows:
                    uid = str(row["id"])
                    if int(row["raw_deleted"] or 0) == 0:
                        staging_str = str(row["staging_path"] or "")
                        if staging_str:
                            sp = Path(staging_str)
                            if sp.is_file():
                                seen_paths[sp.resolve()] = int(sp.stat().st_size)
                        pp = self._tmp_part_path(uid)
                        if pp.is_file():
                            seen_paths[pp.resolve()] = int(pp.stat().st_size)
                    ddir = self._upload_derived_dir(uid)
                    if ddir.is_dir():
                        for dp in ddir.rglob("*"):
                            if dp.is_file():
                                seen_paths[dp.resolve()] = int(dp.stat().st_size)

                untracked_files: list[tuple[float, Path, int]] = []
                if self.upload_dir.is_dir():
                    for up in self.upload_dir.rglob("*"):
                        if not up.is_file():
                            continue
                        try:
                            rup = up.resolve()
                            ust = up.stat()
                        except OSError:
                            continue
                        if rup not in seen_paths:
                            sz = int(ust.st_size)
                            seen_paths[rup] = sz
                            untracked_files.append((float(ust.st_mtime), rup, sz))

                total_bytes = sum(seen_paths.values())
                limit = int(self.settings.max_upload_cache_bytes)

                # Pass 2a: evict oldest completed/non-active raw staging blobs (keep transcripts).
                if total_bytes + reserve > limit:
                    for row in rows:
                        if total_bytes + reserve <= limit:
                            break
                        if int(row["raw_deleted"] or 0) != 0:
                            continue
                        if str(row["status"]) in {"uploading", "processing"}:
                            continue
                        uid = str(row["id"])
                        staging_str = str(row["staging_path"] or "")
                        if not staging_str:
                            continue
                        sp = Path(staging_str)
                        removed = _unlink_file_size(sp)
                        if removed > 0 or not sp.exists():
                            rsp = sp.resolve()
                            if rsp in seen_paths:
                                total_bytes -= seen_paths.pop(rsp)
                            elif removed > 0:
                                total_bytes = max(0, total_bytes - removed)
                            freed += removed
                            preview_str = str(row["preview_path"] or "")
                            new_preview = "" if preview_str == staging_str else preview_str
                            await conn.execute(
                                "UPDATE uploads SET raw_deleted = 1, preview_path = ? WHERE id = ?",
                                (new_preview, uid),
                            )

                # Pass 2b: evict oldest derived artifacts (keep DB transcripts & extracted_text).
                if total_bytes + reserve > limit:
                    for row in rows:
                        if total_bytes + reserve <= limit:
                            break
                        if str(row["status"]) in {"uploading", "processing"}:
                            continue
                        uid = str(row["id"])
                        ddir = self._upload_derived_dir(uid)
                        if not ddir.is_dir():
                            continue
                        removed_any = False
                        for dp in sorted(ddir.rglob("*")):
                            if not dp.is_file():
                                continue
                            rdp = dp.resolve()
                            rem = _unlink_file_size(dp)
                            if rem > 0:
                                freed += rem
                                removed_any = True
                                if rdp in seen_paths:
                                    total_bytes -= seen_paths.pop(rdp)
                                else:
                                    total_bytes = max(0, total_bytes - rem)
                        if removed_any:
                            try:
                                ddir.rmdir()
                            except OSError:
                                pass
                            meta = _parse_metadata(row["metadata_json"])
                            meta.pop("normalized_audio_path", None)
                            meta.pop("keyframe_paths", None)
                            meta["thumbnail_url"] = ""
                            preview_str = str(row["preview_path"] or "")
                            new_preview = (
                                "" if preview_str and Path(preview_str).resolve().is_relative_to(ddir) else preview_str
                            )
                            await conn.execute(
                                "UPDATE uploads SET preview_path = ?, metadata_json = ? WHERE id = ?",
                                (new_preview, json.dumps(meta, separators=(",", ":")), uid),
                            )

                # Pass 2c: evict oldest untracked files inside upload_dir.
                if total_bytes + reserve > limit:
                    untracked_files.sort(key=lambda item: item[0])
                    for _, rup, sz in untracked_files:
                        if total_bytes + reserve <= limit:
                            break
                        rem = _unlink_file_size(rup)
                        if rem > 0:
                            freed += rem
                            seen_paths.pop(rup, None)
                            total_bytes = max(0, total_bytes - max(rem, sz))

                # Pass 2d: evict oldest abandoned uploading part files as last resort.
                if total_bytes + reserve > limit:
                    for row in rows:
                        if total_bytes + reserve <= limit:
                            break
                        if str(row["status"]) != "uploading":
                            continue
                        uid = str(row["id"])
                        pp = self._tmp_part_path(uid)
                        rem = _unlink_file_size(pp)
                        if rem > 0:
                            freed += rem
                            rpp = pp.resolve()
                            if rpp in seen_paths:
                                total_bytes -= seen_paths.pop(rpp)
                            else:
                                total_bytes = max(0, total_bytes - rem)
                        await conn.execute(
                            "UPDATE uploads SET status = 'expired', raw_deleted = 1 WHERE id = ?",
                            (uid,),
                        )

                await conn.commit()

        return freed

    async def reap_loop(self) -> None:
        """Periodic background reaper task running in FastAPI lifespan."""
        while True:
            try:
                await self.enforce_quota_and_ttl()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(max(0.05, self.reaper_interval_seconds))


def serialize_attachment_ref(att: AttachmentRef) -> dict[str, Any]:
    """Serialize an AttachmentRef dataclass into JSON-compatible dict."""
    return asdict(att)
