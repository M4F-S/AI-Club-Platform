from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import stat
import sys
import time
import zipfile
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest

from app.adapters.base import (
    AgentAdapter,
    AgentSpec,
    AgentStatus,
    AttachmentRef,
    RunStreamEvent,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
    sanitize_upload_filename,
)
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.seed_admin import seed_admin_user
from app.services.media import (
    CHUNK_SIZE_BYTES,
    MAX_AUDIO_BYTES,
    MAX_FILE_BYTES,
    MAX_IMAGE_BYTES,
    MAX_VIDEO_BYTES,
    MediaService,
    _default_command_runner,
)

ADMIN_USER = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple!"
ADMIN_TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
FAKE_OPENROUTER_KEY = "sk-or-v1-super-secret-media-key-999"
GIB = 1024**3
MIB = 1024**2


class _FakeMediaAdapter(AgentAdapter):
    """Minimal adapter mirroring Hermes vs C99 staging path semantics."""

    def __init__(self, spec: AgentSpec, *, is_hermes: bool) -> None:
        self.spec = spec
        self.is_hermes = is_hermes
        self.received_attachments: list[AttachmentRef] = []
        self.sessions: list[SessionSummary] = [
            SessionSummary(id="sess-1", agent_id=spec.id, title="Main")
        ]

    async def get_status(self) -> AgentStatus:
        return AgentStatus(
            agent_id=self.spec.id,
            online=True,
            runtime_type=self.spec.runtime_type,
        )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        del include_archived
        return list(self.sessions)

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        sess = SessionSummary(
            id=f"sess-{len(self.sessions) + 1}",
            agent_id=self.spec.id,
            title=title,
            parent_session_id=parent_session_id,
        )
        self.sessions.append(sess)
        return sess

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        del session_id, archived

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        del session_id
        return TokenUsage(context_limit=self.spec.context_limit)

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        del session_id
        return []

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, run_id
        self.received_attachments.extend(attachments)
        yield RunStreamEvent("text.delta", {"delta": "ack"})
        yield RunStreamEvent("run.completed", {"status": "completed"})

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        del run_id, request_id, choice

    async def stop_run(self, run_id: str) -> None:
        del run_id

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        safe_name = sanitize_upload_filename(filename)
        if self.is_hermes:
            staging_dir = (self.spec.host_home / "cache" / "web_uploads").resolve()
            host_path = (staging_dir / safe_name).resolve()
            if not host_path.is_relative_to(staging_dir):
                raise ValueError(f"Unsafe upload path for {filename!r}")
            mount = self.spec.container_mount.rstrip("/")
            return host_path, f"{mount}/cache/web_uploads/{safe_name}"

        staging_dir = (self.spec.host_home / "uploads").resolve()
        host_path = (staging_dir / safe_name).resolve()
        if not host_path.is_relative_to(staging_dir):
            raise ValueError(f"Unsafe upload path for {filename!r}")
        mount = self.spec.container_mount.rstrip("/")
        return host_path, f"{mount}/uploads/{safe_name}"


def _build_registry(tmp_path: Path) -> dict[str, _FakeMediaAdapter]:
    toy_spec = AgentSpec(
        id="toy",
        name="Toy",
        role="Main VPS Ops",
        runtime_type="hermes",
        host_home=tmp_path / "hermes-toy",
        container_mount="/opt/data",
        uid=10000,
        gid=10000,
    )
    belya_spec = AgentSpec(
        id="belya",
        name="Belya",
        role="Sovereign C99",
        runtime_type="c99",
        host_home=tmp_path / "charness",
        container_mount="/opt/charness",
        uid=1000,
        gid=1000,
    )
    return {
        "toy": _FakeMediaAdapter(toy_spec, is_hermes=True),
        "belya": _FakeMediaAdapter(belya_spec, is_hermes=False),
    }


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "db_path": tmp_path / "hub.db",
        "upload_dir": tmp_path / "uploads",
        "max_upload_cache_bytes": 2 * GIB,
        "openrouter_base_url": "https://openrouter.test/api/v1",
        "openrouter_api_key": FAKE_OPENROUTER_KEY,
        "secure_cookies": False,
        "rp_id": "localhost",
        "allowed_origins": ("http://testserver",),
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_minimal_pdf(text: str) -> bytes:
    """Build a valid single-page PDF containing readable text for pypdf."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return buf.getvalue()


async def _login_bearer(client: httpx.AsyncClient) -> str:
    code = pyotp.TOTP(ADMIN_TOTP_SECRET).now()
    resp = await client.post(
        "/api/auth/login",
        json={
            "username": ADMIN_USER,
            "password": ADMIN_PASSWORD,
            "totp_code": code,
            "client_type": "native",
            "device_name": "pytest-media",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _seed_and_client(
    settings: Settings,
    registry: dict[str, _FakeMediaAdapter],
    media_service: MediaService,
) -> tuple[Any, httpx.AsyncClient, dict[str, str]]:
    db = Database(settings.db_path)
    await db.init()
    await seed_admin_user(
        db,
        username=ADMIN_USER,
        password=ADMIN_PASSWORD,
        totp_secret=ADMIN_TOTP_SECRET,
    )
    app = create_app(settings, agent_registry=registry, media_service=media_service)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    token = await _login_bearer(client)
    return app, client, {"Authorization": f"Bearer {token}"}


def _fake_ffmpeg_recorder(calls: list[list[str]]) -> Any:
    async def runner(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        cmd = list(argv)
        calls.append(cmd)
        out = cmd[-1]
        if out.endswith(".mp3"):
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_bytes(b"ID3-FAKE-MP3-16KHZ-MONO-32K")
        elif "frame_%02d.jpg" in out:
            out_dir = Path(out).parent
            out_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(1, 7):
                (out_dir / f"frame_{idx:02d}.jpg").write_bytes(
                    b"\xff\xd8\xff\xe0FAKEJPEG" + bytes([idx])
                )
        return 0, b"", b""

    return runner


def _fake_ffprobe(duration_str: str = "1.0") -> Any:
    async def runner(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        assert argv[0] == "ffprobe"
        return 0, f"{duration_str}\n".encode("ascii"), b""

    return runner


def _make_openrouter_mock(
    captured_requests: list[dict[str, Any]],
    *,
    response_text: str = "Hello from audio transcript",
    status_code: int = 200,
    error_body: str = "",
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            {
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if status_code >= 400:
            return httpx.Response(status_code, text=error_body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": response_text,
                        }
                    }
                ]
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_chunked_upload_offset_mismatch_traversal_and_quota_eviction(
    tmp_path: Path,
) -> None:
    """Review Focus #3: traversal sanitization, 409 offset mismatch, 413 caps, 73h/2GiB reaper."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    now_ts = 1_800_000_000.0
    media = MediaService(db, registry, settings, clock=lambda: now_ts)
    app, client, headers = await _seed_and_client(settings, registry, media)
    try:
        # 1. Path traversal filename sanitizes strictly inside staging dir
        init_resp = await client.post(
            "/api/uploads/init",
            headers=headers,
            json={
                "agent_id": "toy",
                "filename": "../../.ssh/authorized_keys",
                "mime_type": "text/plain",
                "size_bytes": 12,
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        init_data = init_resp.json()
        upload_id = init_data["upload_id"]
        assert init_data["chunk_size"] == CHUNK_SIZE_BYTES == 5_242_880
        assert init_data["offset"] == 0

        async with db.connect() as conn:
            row = await (
                await conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,))
            ).fetchone()
        assert row is not None
        assert row["safe_name"] == f"{upload_id[:8]}_authorized_keys"
        assert ".." not in row["safe_name"]
        staging_dir = (registry["toy"].spec.host_home / "cache" / "web_uploads").resolve()
        staged_path = Path(row["staging_path"]).resolve()
        assert staged_path.is_relative_to(staging_dir)
        assert staged_path.name == f"{upload_id[:8]}_authorized_keys"
        assert row["agent_visible_path"] == (
            f"/opt/data/cache/web_uploads/{upload_id[:8]}_authorized_keys"
        )

        # 2. Missing / non-numeric Upload-Offset returns 400
        bad_hdr = await client.patch(
            f"/api/uploads/{upload_id}",
            headers=headers,
            content=b"hello world!",
        )
        assert bad_hdr.status_code == 400

        # 3. Upload-Offset mismatch returns HTTP 409 with current offset header
        mismatch = await client.patch(
            f"/api/uploads/{upload_id}",
            headers={**headers, "Upload-Offset": "100"},
            content=b"hello world!",
        )
        assert mismatch.status_code == 409
        assert mismatch.headers.get("upload-offset") == "0"

        # 4. Chunk larger than 5 MiB returns HTTP 413
        oversize_chunk = await client.patch(
            f"/api/uploads/{upload_id}",
            headers={**headers, "Upload-Offset": "0"},
            content=b"x" * (CHUNK_SIZE_BYTES + 1),
        )
        assert oversize_chunk.status_code == 413

        # 5. Per-modality hard size caps return HTTP 413 on /init
        for mime, cap in (
            ("video/mp4", MAX_VIDEO_BYTES),
            ("audio/mpeg", MAX_AUDIO_BYTES),
            ("image/png", MAX_IMAGE_BYTES),
            ("application/pdf", MAX_FILE_BYTES),
        ):
            r = await client.post(
                "/api/uploads/init",
                headers=headers,
                json={
                    "agent_id": "toy",
                    "filename": "big.bin",
                    "mime_type": mime,
                    "size_bytes": cap + 1,
                },
            )
            assert r.status_code == 413, (mime, cap, r.status_code, r.text)

        # 6. Pre-seed 1.99 GiB of 73h-old raw media blobs with DB transcripts intact
        old_ts = now_ts - (73 * 3600)
        raw_dir = (registry["toy"].spec.host_home / "cache" / "web_uploads").resolve()
        raw_dir.mkdir(parents=True, exist_ok=True)
        seeded_size = int(1.99 * GIB)
        part_a = seeded_size // 2
        part_b = seeded_size - part_a
        blob_a = raw_dir / "old00001_clip_a.mp4"
        blob_b = raw_dir / "old00002_clip_b.mp4"
        with open(blob_a, "wb") as f:
            f.truncate(part_a)
        with open(blob_b, "wb") as f:
            f.truncate(part_b)

        async with db.connect() as conn:
            for idx, (blob, sz, tx) in enumerate(
                (
                    (blob_a, part_a, "Preserved transcript alpha"),
                    (blob_b, part_b, "Preserved transcript beta"),
                )
            ):
                uid = f"{idx + 1:032x}"
                await conn.execute(
                    """
                    INSERT INTO uploads (
                        id, agent_id, filename, safe_name, mime_type, kind,
                        size_bytes, received_bytes, status, staging_path,
                        agent_visible_path, transcript, raw_deleted,
                        created_at, completed_at, expires_at
                    ) VALUES (?, 'toy', ?, ?, 'video/mp4', 'video', ?, ?, 'ready', ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        uid,
                        blob.name,
                        blob.name,
                        sz,
                        sz,
                        str(blob),
                        f"/opt/data/cache/web_uploads/{blob.name}",
                        tx,
                        old_ts,
                        old_ts,
                        old_ts + (72 * 3600),
                    ),
                )
            await conn.commit()

        # Also seed a fresh (non-expired) blob to ensure 73h-old blobs are evicted first
        fresh_blob = raw_dir / "new00003_keep.mp4"
        fresh_size = 20 * MIB
        with open(fresh_blob, "wb") as f:
            f.truncate(fresh_size)
        fresh_uid = "f" * 32
        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, status, staging_path,
                    agent_visible_path, transcript, raw_deleted,
                    created_at, completed_at, expires_at
                ) VALUES (?, 'toy', 'keep.mp4', 'new00003_keep.mp4', 'video/mp4', 'video', ?, ?, 'ready', ?, '/opt/data/cache/web_uploads/new00003_keep.mp4', 'Fresh transcript', 0, ?, ?, ?)
                """,
                (
                    fresh_uid,
                    fresh_size,
                    fresh_size,
                    str(fresh_blob),
                    now_ts - 60,
                    now_ts - 60,
                    now_ts + 72 * 3600 - 60,
                ),
            )
            await conn.commit()

        # Initiate a 50 MiB upload -> triggers enforce_quota_and_ttl
        big_init = await client.post(
            "/api/uploads/init",
            headers=headers,
            json={
                "agent_id": "toy",
                "filename": "incoming.mp4",
                "mime_type": "video/mp4",
                "size_bytes": 50 * MIB,
            },
        )
        assert big_init.status_code == 200, big_init.text

        assert not blob_a.exists()
        assert not blob_b.exists()
        assert fresh_blob.exists()

        # Verify total remaining bytes <= 2.0 GiB (including incoming 50 MiB reservation)
        remaining_bytes = sum(
            p.stat().st_size for p in raw_dir.rglob("*") if p.is_file()
        )
        assert remaining_bytes + (50 * MIB) <= 2 * GIB

        # Verify DB transcripts remain intact and raw_deleted=1 on evicted rows
        async with db.connect() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, transcript, raw_deleted FROM uploads WHERE id IN (?, ?, ?) ORDER BY id",
                    (f"{1:032x}", f"{2:032x}", fresh_uid),
                )
            ).fetchall()
        by_id = {r["id"]: (r["transcript"], r["raw_deleted"]) for r in rows}
        assert by_id[f"{1:032x}"] == ("Preserved transcript alpha", 1)
        assert by_id[f"{2:032x}"] == ("Preserved transcript beta", 1)
        assert by_id[fresh_uid] == ("Fresh transcript", 0)

        # 7. Non-expired quota eviction: fill 1.98 GiB fresh, then enforce with 50 MiB reserve
        non_exp_blob = raw_dir / "oldfresh_fill.mp4"
        fill_size = int(1.98 * GIB)
        with open(non_exp_blob, "wb") as f:
            f.truncate(fill_size)
        fill_uid = "e" * 32
        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, status, staging_path,
                    agent_visible_path, transcript, raw_deleted,
                    created_at, completed_at, expires_at
                ) VALUES (?, 'toy', 'fill.mp4', 'oldfresh_fill.mp4', 'video/mp4', 'video', ?, ?, 'ready', ?, '/opt/data/cache/web_uploads/oldfresh_fill.mp4', 'Keep me too', 0, ?, ?, ?)
                """,
                (
                    fill_uid,
                    fill_size,
                    fill_size,
                    str(non_exp_blob),
                    now_ts - 3600,
                    now_ts - 3600,
                    now_ts + 71 * 3600,
                ),
            )
            await conn.commit()

        freed = await media.enforce_quota_and_ttl(now_ts, reserve_bytes=50 * MIB)
        assert freed >= fill_size
        assert not non_exp_blob.exists()
        assert fresh_blob.exists()
        async with db.connect() as conn:
            tx_row = await (
                await conn.execute(
                    "SELECT transcript, raw_deleted FROM uploads WHERE id = ?",
                    (fill_uid,),
                )
            ).fetchone()
        assert tx_row["transcript"] == "Keep me too"
        assert tx_row["raw_deleted"] == 1
    finally:
        await client.aclose()
        await media.aclose()
        del app


async def test_audio_and_video_preprocessing_with_ffmpeg_and_openrouter_mock(
    tmp_path: Path,
) -> None:
    """Verify exact ffmpeg argv, OpenRouter input_audio payload, keyframes, and Hermes vs Belya paths."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    ffmpeg_calls: list[list[str]] = []
    openrouter_calls: list[dict[str, Any]] = []
    or_client = _make_openrouter_mock(
        openrouter_calls, response_text="Transcribed synthetic tone"
    )
    media = MediaService(
        db,
        registry,
        settings,
        http_client=or_client,
        ffmpeg_runner=_fake_ffmpeg_recorder(ffmpeg_calls),
        ffprobe_runner=_fake_ffprobe("1.0"),
    )
    app, client, headers = await _seed_and_client(settings, registry, media)
    try:
        video_bytes = b"\x00\x00\x00\x18ftypmp42FAKEVIDEO" + (b"A" * (CHUNK_SIZE_BYTES + 123))
        video_sha = hashlib.sha256(video_bytes).hexdigest()

        # Multi-chunk upload (> 5 MiB) to Hermes agent 'toy'
        init_r = await client.post(
            "/api/uploads/init",
            headers=headers,
            json={
                "agent_id": "toy",
                "filename": "demo clip.mp4",
                "mime_type": "video/mp4",
                "size_bytes": len(video_bytes),
                "sha256": video_sha,
            },
        )
        assert init_r.status_code == 200, init_r.text
        uid = init_r.json()["upload_id"]

        # Complete before full upload returns 409
        early = await client.post(f"/api/uploads/{uid}/complete", headers=headers)
        assert early.status_code == 409

        c1 = await client.patch(
            f"/api/uploads/{uid}",
            headers={**headers, "Upload-Offset": "0"},
            content=video_bytes[:CHUNK_SIZE_BYTES],
        )
        assert c1.status_code == 200
        assert c1.json()["offset"] == CHUNK_SIZE_BYTES

        c2 = await client.patch(
            f"/api/uploads/{uid}",
            headers={**headers, "Upload-Offset": str(CHUNK_SIZE_BYTES)},
            content=video_bytes[CHUNK_SIZE_BYTES:],
        )
        assert c2.status_code == 200
        assert c2.json()["offset"] == len(video_bytes)

        done_r = await client.post(f"/api/uploads/{uid}/complete", headers=headers)
        assert done_r.status_code == 200, done_r.text
        att = done_r.json()
        assert att["upload_id"] == uid
        assert att["kind"] == "video"
        assert att["agent_visible_path"].startswith("/opt/data/cache/web_uploads/")
        assert att["agent_visible_path"].endswith("_demo_clip.mp4")
        assert att["transcript"] == "Transcribed synthetic tone"
        assert att["thumbnail_url"] == f"/api/uploads/{uid}/preview"
        assert len(att["image_data_urls"]) == 6
        assert all(
            url.startswith("data:image/jpeg;base64,") for url in att["image_data_urls"]
        )

        # Idempotent second complete returns the exact same AttachmentRef
        done_r2 = await client.post(f"/api/uploads/{uid}/complete", headers=headers)
        assert done_r2.status_code == 200
        assert done_r2.json()["transcript"] == "Transcribed synthetic tone"
        assert done_r2.json()["image_data_urls"] == att["image_data_urls"]

        # Verify exact ffmpeg argv for audio normalization + 6 keyframes
        assert len(ffmpeg_calls) == 2
        audio_cmd, frame_cmd = ffmpeg_calls
        assert audio_cmd[:3] == ["ffmpeg", "-y", "-i"]
        assert audio_cmd[4:-1] == [
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
        ]
        assert audio_cmd[-1].endswith(".mp3")
        assert Path(audio_cmd[-1]).is_file()

        assert frame_cmd[:3] == ["ffmpeg", "-y", "-i"]
        assert "-vf" in frame_cmd
        vf_arg = frame_cmd[frame_cmd.index("-vf") + 1]
        assert "fps=6.000000" in vf_arg
        assert "-frames:v" in frame_cmd
        assert frame_cmd[frame_cmd.index("-frames:v") + 1] == "6"
        frame_dir = Path(frame_cmd[-1]).parent
        assert len(sorted(frame_dir.glob("frame_*.jpg"))) == 6

        # Verify OpenRouter input_audio request payload
        assert len(openrouter_calls) == 1
        or_req = openrouter_calls[0]
        assert or_req["headers"].get("authorization") == f"Bearer {FAKE_OPENROUTER_KEY}"
        or_body = or_req["body"]
        assert or_body["model"] == "google/gemini-3.8-flash"
        parts = or_body["messages"][0]["content"]
        audio_part = next(p for p in parts if p["type"] == "input_audio")
        assert audio_part["input_audio"]["format"] == "mp3"
        expected_b64 = base64.b64encode(Path(audio_cmd[-1]).read_bytes()).decode("ascii")
        assert audio_part["input_audio"]["data"] == expected_b64

        # Verify routers/agents.py _resolve_attachments accepts this upload_id
        run_r = await client.post(
            "/api/agents/toy/sessions/sess-1/runs",
            headers=headers,
            json={"prompt": "Analyze clip", "upload_ids": [uid]},
        )
        assert run_r.status_code == 202, run_r.text
        await asyncio.sleep(0.05)
        assert len(registry["toy"].received_attachments) == 1
        assert registry["toy"].received_attachments[0].transcript == "Transcribed synthetic tone"
        assert len(registry["toy"].received_attachments[0].image_data_urls) == 6
        expected_frame_urls = [
            f"data:image/jpeg;base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
            for p in sorted(frame_dir.glob("frame_*.jpg"))
        ]
        assert registry["toy"].received_attachments[0].image_data_urls == expected_frame_urls

        # Now upload an audio file to Belya -> staged under /opt/charness/uploads/...
        ffmpeg_calls.clear()
        openrouter_calls.clear()
        audio_bytes = b"OggSFAKEAUDIO"
        b_init = await client.post(
            "/api/uploads/init",
            headers=headers,
            json={
                "agent_id": "belya",
                "filename": "note.ogg",
                "mime_type": "audio/ogg",
                "size_bytes": len(audio_bytes),
            },
        )
        assert b_init.status_code == 200
        b_uid = b_init.json()["upload_id"]
        b_patch = await client.patch(
            f"/api/uploads/{b_uid}",
            headers={**headers, "Upload-Offset": "0"},
            content=audio_bytes,
        )
        assert b_patch.status_code == 200
        b_done = await client.post(f"/api/uploads/{b_uid}/complete", headers=headers)
        assert b_done.status_code == 200
        b_att = b_done.json()
        assert b_att["agent_visible_path"].startswith("/opt/charness/uploads/")
        assert b_att["agent_visible_path"].endswith("_note.ogg")
        assert b_att["transcript"] == "Transcribed synthetic tone"
        assert len(ffmpeg_calls) == 1
        assert ffmpeg_calls[0][-1].endswith(".mp3")

        # SHA-256 mismatch rejects complete
        bad_init = await client.post(
            "/api/uploads/init",
            headers=headers,
            json={
                "agent_id": "toy",
                "filename": "bad.bin",
                "mime_type": "application/octet-stream",
                "size_bytes": 4,
                "sha256": "0" * 64,
            },
        )
        bad_uid = bad_init.json()["upload_id"]
        await client.patch(
            f"/api/uploads/{bad_uid}",
            headers={**headers, "Upload-Offset": "0"},
            content=b"test",
        )
        bad_done = await client.post(f"/api/uploads/{bad_uid}/complete", headers=headers)
        assert bad_done.status_code == 400
    finally:
        await client.aclose()
        await media.aclose()
        del app


async def test_image_handling_hermes_multimodal_vs_c99_captioning(
    tmp_path: Path,
) -> None:
    """Hermes receives inline image_data_urls; text-only C99 Belya gets OpenRouter caption."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    openrouter_calls: list[dict[str, Any]] = []
    or_client = _make_openrouter_mock(
        openrouter_calls, response_text="A crisp terminal screenshot showing htop."
    )
    media = MediaService(db, registry, settings, http_client=or_client)
    img_bytes = b"\x89PNG\r\n\x1a\nFAKEPNGDATA"

    # Hermes upload -> inline image_data_urls, no OpenRouter caption call
    h_sess = await media.init_upload("toy", "screen.png", "image/png", len(img_bytes))
    await media.append_chunk(h_sess.upload_id, 0, img_bytes)
    h_att = await media.complete_upload(h_sess.upload_id)
    expected_url = f"data:image/png;base64,{base64.b64encode(img_bytes).decode('ascii')}"
    assert h_att.image_data_urls == [expected_url]
    assert h_att.extracted_text == ""
    assert openrouter_calls == []

    # C99 Belya upload -> OpenRouter image_url caption into extracted_text
    b_sess = await media.init_upload("belya", "screen.png", "image/png", len(img_bytes))
    await media.append_chunk(b_sess.upload_id, 0, img_bytes)
    b_att = await media.complete_upload(b_sess.upload_id)
    assert b_att.image_data_urls == []
    assert b_att.extracted_text == "A crisp terminal screenshot showing htop."
    assert len(openrouter_calls) == 1
    parts = openrouter_calls[0]["body"]["messages"][0]["content"]
    img_part = next(p for p in parts if p["type"] == "image_url")
    assert img_part["image_url"]["url"] == expected_url

    await media.aclose()


async def test_document_text_extraction_pdf_utf8_zip_and_32kib_cap(
    tmp_path: Path,
) -> None:
    """Extract PDF text, UTF-8 capped at 32 KiB, ZIP tree listing without extraction, skip binary."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()
    media = MediaService(db, registry, settings)

    # 1. PDF
    pdf_bytes = _make_minimal_pdf("Hello Sovereign Hub PDF")
    ps = await media.init_upload("toy", "report.pdf", "application/pdf", len(pdf_bytes))
    await media.append_chunk(ps.upload_id, 0, pdf_bytes)
    pa = await media.complete_upload(ps.upload_id)
    assert "Hello Sovereign Hub PDF" in pa.extracted_text

    # 2. Large UTF-8 with multibyte emoji capped cleanly <= 32 KiB
    big_utf8 = ("é" * 20_000).encode("utf-8")
    assert len(big_utf8) == 40_000
    ts = await media.init_upload("toy", "notes.txt", "text/plain", len(big_utf8))
    await media.append_chunk(ts.upload_id, 0, big_utf8)
    ta = await media.complete_upload(ts.upload_id)
    assert len(ta.extracted_text.encode("utf-8")) <= 32 * 1024
    assert ta.extracted_text.startswith("ééé")

    # 3. ZIP tree preview (never extracts Zip Slip entry)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("src/app.py", "print(1)")
        zf.writestr("../../evil.sh", "echo nope")
    zip_bytes = zbuf.getvalue()
    zs = await media.init_upload("toy", "bundle.zip", "application/zip", len(zip_bytes))
    await media.append_chunk(zs.upload_id, 0, zip_bytes)
    za = await media.complete_upload(zs.upload_id)
    assert "src/app.py" in za.extracted_text
    assert not (tmp_path / "evil.sh").exists()

    # 4. Binary file with NUL bytes leaves extracted_text empty
    bin_bytes = b"\x00\x01\x02\x03BINARY"
    bs = await media.init_upload("toy", "blob.bin", "application/octet-stream", len(bin_bytes))
    await media.append_chunk(bs.upload_id, 0, bin_bytes)
    ba = await media.complete_upload(bs.upload_id)
    assert ba.extracted_text == ""

    await media.aclose()


async def test_voice_transcribe_endpoint_and_safe_preview_headers(
    tmp_path: Path,
) -> None:
    """Verify /api/voice/transcribe, secret scrubbing, and safe Content-Disposition on preview."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    ffmpeg_calls: list[list[str]] = []
    openrouter_calls: list[dict[str, Any]] = []
    or_client = _make_openrouter_mock(openrouter_calls, response_text="Deploy the canary now.")
    media = MediaService(
        db,
        registry,
        settings,
        http_client=or_client,
        ffmpeg_runner=_fake_ffmpeg_recorder(ffmpeg_calls),
        ffprobe_runner=_fake_ffprobe("3.4"),
    )
    app, client, headers = await _seed_and_client(settings, registry, media)
    try:
        # Unauthenticated preview returns 401
        unauth = await client.get(f"/api/uploads/{'a' * 32}/preview")
        assert unauth.status_code == 401

        # Voice transcribe endpoint
        resp = await client.post(
            "/api/voice/transcribe",
            headers=headers,
            files={"file": ("voice.webm", b"WEBMVOICE", "audio/webm")},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["transcript"] == "Deploy the canary now."
        assert data["duration_s"] == pytest.approx(3.4)
        assert len(data["upload_id"]) == 32
        assert len(ffmpeg_calls) == 1
        assert ffmpeg_calls[0][4:-1] == [
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
        ]
        # Normalized audio preview served inline with nosniff
        audio_prev = await client.get(
            f"/api/uploads/{data['upload_id']}/preview", headers=headers
        )
        assert audio_prev.status_code == 200
        assert audio_prev.headers["x-content-type-options"] == "nosniff"
        assert "attachment" not in audio_prev.headers.get("content-disposition", "")
        assert audio_prev.headers["content-type"].startswith("audio/mpeg")

        # HTML and SVG uploads must NEVER serve inline
        for fname, mime, payload in (
            ("xss.html", "text/html", b"<script>alert(1)</script>"),
            ("evil.svg", "image/svg+xml", b"<svg onload=alert(1)></svg>"),
        ):
            s = await media.init_upload("toy", fname, mime, len(payload))
            await media.append_chunk(s.upload_id, 0, payload)
            await media.complete_upload(s.upload_id)
            prev = await client.get(f"/api/uploads/{s.upload_id}/preview", headers=headers)
            assert prev.status_code == 200
            assert prev.headers["x-content-type-options"] == "nosniff"
            assert prev.headers.get("content-disposition", "").startswith("attachment")

        # Image PNG serves inline with nosniff
        png_bytes = b"\x89PNG\r\n\x1a\nOK"
        ps = await media.init_upload("toy", "ok.png", "image/png", len(png_bytes))
        await media.append_chunk(ps.upload_id, 0, png_bytes)
        await media.complete_upload(ps.upload_id)
        png_prev = await client.get(f"/api/uploads/{ps.upload_id}/preview", headers=headers)
        assert png_prev.status_code == 200
        assert png_prev.headers["x-content-type-options"] == "nosniff"
        assert "attachment" not in png_prev.headers.get("content-disposition", "")

        # Upstream OpenRouter failure returns 502 and scrubs API key
        bad_or = _make_openrouter_mock(
            [], status_code=500, error_body=f"Upstream rejected {FAKE_OPENROUTER_KEY}"
        )
        media._http_client = bad_or  # type: ignore[attr-defined]
        fail_r = await client.post(
            "/api/voice/transcribe",
            headers=headers,
            files={"file": ("voice2.webm", b"WEBM2", "audio/webm")},
        )
        assert fail_r.status_code == 502
        assert FAKE_OPENROUTER_KEY not in fail_r.text
        assert not any(
            p.name.endswith("_voice2.webm") or p.name == "voice2.mp3"
            for p in settings.upload_dir.rglob("*")
        )
        await bad_or.aclose()
        await or_client.aclose()
    finally:
        await client.aclose()
        await media.aclose()
        del app


async def test_staging_permissions_and_root_chown_best_effort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When running as root, staged files are chmod 0640 and chowned to agent UID/GID."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    chown_calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        os, "chown", lambda path, uid, gid: chown_calls.append((str(path), uid, gid))
    )

    media = MediaService(db, registry, settings)
    for agent_id, expected_uid, expected_gid in (("toy", 10000, 10000), ("belya", 1000, 1000)):
        payload = b"hello permissions"
        sess = await media.init_upload(agent_id, "perm.txt", "text/plain", len(payload))
        await media.append_chunk(sess.upload_id, 0, payload)
        await media.complete_upload(sess.upload_id)
        staged = Path(sess.staging_path)
        assert stat.S_IMODE(staged.stat().st_mode) == 0o640
        assert (str(staged), expected_uid, expected_gid) in chown_calls

    await media.aclose()


async def test_lifespan_reaper_runs_and_stops_cleanly(tmp_path: Path) -> None:
    """FastAPI lifespan starts the periodic quota reaper and cancels it cleanly on exit."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    reap_calls: list[float] = []

    class _SpyMediaService(MediaService):
        async def enforce_quota_and_ttl(
            self, now_ts: float | None = None, *, reserve_bytes: int = 0
        ) -> int:
            del reserve_bytes
            reap_calls.append(now_ts or time.time())
            return 0

    media = _SpyMediaService(db, registry, settings, reaper_interval_seconds=0.05)
    app = create_app(settings, agent_registry=registry, media_service=media)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.12)
        assert len(reap_calls) >= 2
    task = getattr(app.state, "media_reaper_task", None)
    assert task is None or task.done()


async def test_timeout_marks_failed_and_cleans_up_voice_files(tmp_path: Path) -> None:
    """Command timeout returns 124, marks complete_upload failed (never wedged), and cleans voice files."""
    # 1. _default_command_runner reaps subprocess and returns (124, b"", b"command timed out")
    rc, stdout, stderr = await _default_command_runner(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout=0.1,
    )
    assert rc == 124
    assert stdout == b""
    assert stderr == b"command timed out"

    # 2. complete_upload transitions to 'failed' instead of staying stuck in 'processing'
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    async def timeout_runner(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        del argv
        raise TimeoutError("simulated ffmpeg timeout")

    media = MediaService(db, registry, settings, ffmpeg_runner=timeout_runner)
    try:
        sess = await media.init_upload("toy", "clip.mp4", "video/mp4", 16)
        await media.append_chunk(sess.upload_id, 0, b"0123456789abcdef")
        with pytest.raises(TimeoutError):
            await media.complete_upload(sess.upload_id)

        async with db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT status, metadata_json FROM uploads WHERE id = ?",
                    (sess.upload_id,),
                )
            ).fetchone()
        assert row is not None
        assert row["status"] == "failed"
        assert "TimeoutError" in row["metadata_json"]

        # 3. transcribe_voice cleans up staged file and derived dir on timeout
        before_derived = set((settings.upload_dir / "derived").glob("*"))
        with pytest.raises(TimeoutError):
            await media.transcribe_voice("timeout.webm", "audio/webm", b"WEBM")
        assert not any(
            p.name.endswith("_timeout.webm") or p.name == "timeout.mp3"
            for p in settings.upload_dir.rglob("*")
        )
        assert set((settings.upload_dir / "derived").glob("*")) == before_derived
    finally:
        await media.aclose()


async def test_quota_reaper_skips_active_processing_rows_until_ttl(tmp_path: Path) -> None:
    """Pass 2a and 2b never delete active processing files; Pass 1 expires them only past TTL."""
    settings = _make_settings(tmp_path, max_upload_cache_bytes=1024)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    now_ts = 1_800_000_000.0
    media = MediaService(db, registry, settings, clock=lambda: now_ts)
    try:
        raw_dir = (registry["toy"].spec.host_home / "cache" / "web_uploads").resolve()
        raw_dir.mkdir(parents=True, exist_ok=True)

        # Fresh active processing row with raw blob + derived keyframe
        proc_uid = "a" * 32
        proc_blob = raw_dir / "aaaaaaaa_active.mp4"
        proc_blob.write_bytes(b"P" * 2048)
        proc_derived = settings.upload_dir / "derived" / proc_uid
        proc_derived.mkdir(parents=True, exist_ok=True)
        proc_frame = proc_derived / "frame_01.jpg"
        proc_frame.write_bytes(b"F" * 1024)

        # Fresh ready row competing for quota
        ready_uid = "b" * 32
        ready_blob = raw_dir / "bbbbbbbb_ready.mp4"
        ready_blob.write_bytes(b"R" * 2048)

        async with db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, status, staging_path,
                    agent_visible_path, preview_path, transcript, raw_deleted,
                    created_at, completed_at, expires_at
                ) VALUES (?, 'toy', 'active.mp4', 'aaaaaaaa_active.mp4', 'video/mp4', 'video',
                          2048, 2048, 'processing', ?, '/opt/data/cache/web_uploads/aaaaaaaa_active.mp4',
                          ?, '', 0, ?, NULL, ?)
                """,
                (proc_uid, str(proc_blob), str(proc_frame), now_ts - 10, now_ts + 72 * 3600),
            )
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, status, staging_path,
                    agent_visible_path, preview_path, transcript, raw_deleted,
                    created_at, completed_at, expires_at
                ) VALUES (?, 'toy', 'ready.mp4', 'bbbbbbbb_ready.mp4', 'video/mp4', 'video',
                          2048, 2048, 'ready', ?, '/opt/data/cache/web_uploads/bbbbbbbb_ready.mp4',
                          ?, 'Keep ready transcript', 0, ?, ?, ?)
                """,
                (
                    ready_uid,
                    str(ready_blob),
                    str(ready_blob),
                    now_ts - 5,
                    now_ts - 5,
                    now_ts + 72 * 3600,
                ),
            )
            await conn.commit()

        # Under extreme quota pressure, ready row is evicted while processing row stays intact
        await media.enforce_quota_and_ttl(now_ts, reserve_bytes=2048)
        assert not ready_blob.exists()
        assert proc_blob.exists()
        assert proc_frame.exists()

        # Once stale past 72h TTL, Pass 1 expires the processing row cleanly
        await media.enforce_quota_and_ttl(now_ts + 73 * 3600)
        assert not proc_blob.exists()
        async with db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT status, raw_deleted FROM uploads WHERE id = ?",
                    (proc_uid,),
                )
            ).fetchone()
        assert row is not None
        assert row["status"] == "expired"
        assert row["raw_deleted"] == 1
    finally:
        await media.aclose()


async def test_video_preview_raw_streaming_and_deleted_fallback(tmp_path: Path) -> None:
    """GET /preview serves JPEG poster; /preview?raw=1 streams inline mp4/webm while keeping HTML attachment."""
    settings = Settings(
        db_path=tmp_path / "video_raw.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )
    db = Database(settings.db_path)
    await db.init()
    await seed_admin_user(db, username=ADMIN_USER, password=ADMIN_PASSWORD, totp_secret=ADMIN_TOTP_SECRET)

    toy_home = tmp_path / "toy-home"
    toy_home.mkdir()
    toy_adapter = _FakeMediaAdapter(
        AgentSpec(
            id="toy",
            name="Toy",
            role="Main",
            runtime_type="hermes",
            host_home=toy_home,
            container_mount="/opt/data",
        ),
        is_hermes=True,
    )
    registry = {"toy": toy_adapter}

    async def _fake_ffmpeg(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        out_arg = str(argv[-1])
        if "%02d" in out_arg:
            frame = Path(out_arg.replace("%02d", "01"))
            frame.parent.mkdir(parents=True, exist_ok=True)
            frame.write_bytes(b"\xff\xd8\xff\xe0FAKE_JPEG_POSTER\xff\xd9")
            return 0, b"", b""
        out_path = Path(out_arg)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00FAKE_AUDIO")
        return 0, b"", b""

    async def _fake_ffprobe(_argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        return 0, b"5.0\n", b""

    media = MediaService(
        db,
        registry,
        settings,
        ffmpeg_runner=_fake_ffmpeg,
        ffprobe_runner=_fake_ffprobe,
    )
    app = create_app(settings, agent_registry=registry, media_service=media)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            login = await client.post(
                "/api/auth/login",
                json={
                    "username": ADMIN_USER,
                    "password": ADMIN_PASSWORD,
                    "totp_code": pyotp.TOTP(ADMIN_TOTP_SECRET).now(),
                    "client_type": "web",
                },
            )
            assert login.status_code == 200
            csrf = {"X-CSRF-Token": login.json()["csrf_token"]}

            async def _upload(filename: str, mime: str, data: bytes) -> str:
                init = await client.post(
                    "/api/uploads/init",
                    json={
                        "agent_id": "toy",
                        "filename": filename,
                        "mime_type": mime,
                        "size_bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    },
                    headers=csrf,
                )
                assert init.status_code == 200
                uid = str(init.json()["upload_id"])
                patch = await client.patch(
                    f"/api/uploads/{uid}",
                    content=data,
                    headers={**csrf, "Upload-Offset": "0"},
                )
                assert patch.status_code == 200
                done = await client.post(f"/api/uploads/{uid}/complete", headers=csrf)
                assert done.status_code == 200
                return uid

            mp4_bytes = b"\x00\x00\x00\x18ftypmp42FAKE_MP4_STREAM_PAYLOAD"
            mp4_id = await _upload("demo.mp4", "video/mp4", mp4_bytes)

            # Default /preview returns JPEG poster thumbnail
            poster_resp = await client.get(f"/api/uploads/{mp4_id}/preview")
            assert poster_resp.status_code == 200
            assert poster_resp.headers["content-type"].startswith("image/jpeg")
            assert poster_resp.headers["x-content-type-options"] == "nosniff"
            assert "attachment" not in poster_resp.headers.get("content-disposition", "").lower()
            assert poster_resp.content.startswith(b"\xff\xd8\xff")

            # /preview?raw=1 returns inline playable video/mp4
            raw_mp4 = await client.get(f"/api/uploads/{mp4_id}/preview?raw=1")
            assert raw_mp4.status_code == 200
            assert raw_mp4.headers["content-type"].startswith("video/mp4")
            assert raw_mp4.headers["x-content-type-options"] == "nosniff"
            assert "attachment" not in raw_mp4.headers.get("content-disposition", "").lower()
            assert raw_mp4.content == mp4_bytes

            # Also verify video/webm inline streaming
            webm_bytes = b"\x1a\x45\xdf\xa3FAKE_WEBM_STREAM_PAYLOAD"
            webm_id = await _upload("clip.webm", "video/webm", webm_bytes)
            raw_webm = await client.get(f"/api/uploads/{webm_id}/preview?raw=1")
            assert raw_webm.status_code == 200
            assert raw_webm.headers["content-type"].startswith("video/webm")
            assert "attachment" not in raw_webm.headers.get("content-disposition", "").lower()
            assert raw_webm.content == webm_bytes

            # Active HTML with ?raw=1 MUST still force Content-Disposition: attachment
            html_id = await _upload("evil.html", "text/html", b"<script>alert(1)</script>")
            raw_html = await client.get(f"/api/uploads/{html_id}/preview?raw=1")
            assert raw_html.status_code == 200
            assert "attachment" in raw_html.headers.get("content-disposition", "").lower()
            assert raw_html.headers["x-content-type-options"] == "nosniff"

            # Once raw_deleted=1, /preview?raw=1 returns 404 while /preview poster still works
            async with db.connect() as conn:
                await conn.execute("UPDATE uploads SET raw_deleted = 1 WHERE id = ?", (mp4_id,))
                await conn.commit()
            raw_gone = await client.get(f"/api/uploads/{mp4_id}/preview?raw=1")
            assert raw_gone.status_code == 404
            poster_still = await client.get(f"/api/uploads/{mp4_id}/preview")
            assert poster_still.status_code == 200
            assert poster_still.headers["content-type"].startswith("image/jpeg")


@pytest.mark.asyncio
async def test_voice_transcribe_uses_local_whisper_cpp_primary(tmp_path: Path) -> None:
    """When local whisper.cpp is available, transcribe_voice uses it without calling OpenRouter."""
    settings = _make_settings(tmp_path, openrouter_api_key="")
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)

    openrouter_called = False

    def _or_handler(request: httpx.Request) -> httpx.Response:
        nonlocal openrouter_called
        openrouter_called = True
        return httpx.Response(500, json={"error": "should not be called"})

    async def _fake_ffmpeg(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        out_path = Path(argv[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF_FAKE_AUDIO_BYTES")
        return 0, b"", b""

    async def _fake_ffprobe(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        del argv
        return 0, b"2.5\n", b""

    whisper_calls: list[list[str]] = []

    async def _fake_whisper(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        whisper_calls.append(list(argv))
        return 0, b"  Hello from local whisper [BLANK_AUDIO]  \n", b""

    async with httpx.AsyncClient(transport=httpx.MockTransport(_or_handler)) as or_client:
        media = MediaService(
            db,
            registry,
            settings,
            http_client=or_client,
            ffmpeg_runner=_fake_ffmpeg,
            ffprobe_runner=_fake_ffprobe,
            whisper_runner=_fake_whisper,
        )
        _, client, headers = await _seed_and_client(settings, registry, media)
        try:
            resp = await client.post(
                "/api/voice/transcribe",
                files={"file": ("note.webm", b"WEBM_VOICE_DATA", "audio/webm")},
                data={"agent_id": "toy"},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["transcript"] == "Hello from local whisper"
            assert body["provider"] == "whisper.cpp"
            assert body["model"] == "ggml-base.en.bin"
            assert body["duration_s"] == pytest.approx(2.5)
            assert not openrouter_called
            assert len(whisper_calls) == 1
            assert "-nt" in whisper_calls[0]
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_voice_transcribe_falls_back_to_openrouter_when_whisper_fails(tmp_path: Path) -> None:
    """When local whisper.cpp exits non-zero, transcribe_voice falls back to OpenRouter."""
    settings = _make_settings(tmp_path)
    registry = _build_registry(tmp_path)
    db = Database(settings.db_path)

    def _or_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Fallback transcript from OpenRouter"}}]},
        )

    async def _fake_ffmpeg(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        out_path = Path(argv[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"FAKE_AUDIO_BYTES")
        return 0, b"", b""

    async def _fake_ffprobe(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        del argv
        return 0, b"1.8\n", b""

    async def _failing_whisper(argv: Sequence[str]) -> tuple[int, bytes, bytes]:
        del argv
        return 1, b"", b"whisper model load error"

    async with httpx.AsyncClient(transport=httpx.MockTransport(_or_handler)) as or_client:
        media = MediaService(
            db,
            registry,
            settings,
            http_client=or_client,
            ffmpeg_runner=_fake_ffmpeg,
            ffprobe_runner=_fake_ffprobe,
            whisper_runner=_failing_whisper,
        )
        _, client, headers = await _seed_and_client(settings, registry, media)
        try:
            resp = await client.post(
                "/api/voice/transcribe",
                files={"file": ("note.webm", b"WEBM_VOICE_DATA", "audio/webm")},
                data={"agent_id": "toy"},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["transcript"] == "Fallback transcript from OpenRouter"
            assert body["provider"] == "openrouter"
            assert body["model"] == media.openrouter_model
        finally:
            await client.aclose()


