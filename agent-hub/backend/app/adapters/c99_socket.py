"""Async Unix-socket NDJSON adapter and read-only SQLite reader for C99 daemons (Belya & Almaz)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from app.adapters.base import (
    RUN_EVENT_TYPES,
    AgentAdapter,
    AgentOfflineError,
    AgentSpec,
    AgentStatus,
    AgentUpstreamError,
    AttachmentRef,
    RunStreamEvent,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
    coerce_timestamp,
    format_attachments_text,
    sanitize_upload_filename,
    validate_approval_choice,
)
from app.db import Database

C99_MAX_IN_LINE_BYTES = 262_144
C99_MAX_OUT_LINE_BYTES = 16 * 1024 * 1024

_META_DDL = """
CREATE TABLE IF NOT EXISTS c99_session_meta (
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    parent_session_id TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (agent_id, session_id)
);
"""


def _validate_session_id(session_id: str) -> str:
    cleaned = session_id.strip() if isinstance(session_id, str) else ""
    if not cleaned or "\x00" in cleaned or len(cleaned) > 128:
        raise ValueError(f"Invalid C99 session_id: {session_id!r}")
    return cleaned


class C99SocketAdapter(AgentAdapter):
    """Adapter speaking Task 2 NDJSON over Unix domain sockets to Belya and Almaz."""

    def __init__(
        self,
        spec: AgentSpec,
        sock_path: Path | str,
        sqlite_path: Path | str,
        *,
        io_timeout: float = 10.0,
        stream_timeout: float | None = 300.0,
        max_line_bytes: int = C99_MAX_OUT_LINE_BYTES,
        db: Database | None = None,
    ) -> None:
        self.spec = spec
        self.sock_path = Path(sock_path)
        self.sqlite_path = Path(sqlite_path)
        self._io_timeout = io_timeout
        self._stream_timeout = stream_timeout
        self._max_line_bytes = max_line_bytes
        self._db = db
        self._active_writers: dict[str, asyncio.StreamWriter] = {}
        self._active_write_locks: dict[str, asyncio.Lock] = {}
        self._archived_sessions: dict[str, bool] = {}
        self._parent_sessions: dict[str, str] = {}
        self._meta_loaded = False

    def _sqlite_ro_uri(self) -> str:
        return f"{self.sqlite_path.resolve().as_uri()}?mode=ro"

    def _meta_sidecar_path(self) -> Path:
        return self.sqlite_path.parent / f".{self.spec.id}_session_meta.json"

    async def _load_session_meta(self) -> tuple[dict[str, bool], dict[str, str]]:
        if self._db is not None:
            async with self._db.connect() as conn:
                await conn.execute(_META_DDL)
                cursor = await conn.execute(
                    "SELECT session_id, archived, parent_session_id FROM c99_session_meta WHERE agent_id = ?",
                    (self.spec.id,),
                )
                rows = await cursor.fetchall()
                await conn.commit()
            for row in rows:
                sid = str(row["session_id"])
                self._archived_sessions[sid] = bool(row["archived"])
                if row["parent_session_id"]:
                    self._parent_sessions[sid] = str(row["parent_session_id"])
            self._meta_loaded = True
        elif not self._meta_loaded:
            sidecar = self._meta_sidecar_path()
            if sidecar.is_file():
                try:
                    raw = json.loads(sidecar.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        archived_map = raw.get("archived") or {}
                        parent_map = raw.get("parents") or {}
                        if isinstance(archived_map, dict):
                            for k, v in archived_map.items():
                                self._archived_sessions.setdefault(str(k), bool(v))
                        if isinstance(parent_map, dict):
                            for k, v in parent_map.items():
                                if v:
                                    self._parent_sessions.setdefault(str(k), str(v))
                except (OSError, ValueError):
                    pass
            self._meta_loaded = True
        return self._archived_sessions, self._parent_sessions

    async def _persist_session_meta(
        self,
        session_id: str,
        *,
        archived: bool | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        await self._load_session_meta()
        if archived is not None:
            self._archived_sessions[session_id] = archived
        if parent_session_id:
            self._parent_sessions[session_id] = parent_session_id

        if self._db is not None:
            eff_archived = 1 if self._archived_sessions.get(session_id, False) else 0
            eff_parent = self._parent_sessions.get(session_id)
            async with self._db.connect() as conn:
                await conn.execute(_META_DDL)
                await conn.execute(
                    """
                    INSERT INTO c99_session_meta (agent_id, session_id, archived, parent_session_id, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id, session_id) DO UPDATE SET
                        archived = excluded.archived,
                        parent_session_id = COALESCE(excluded.parent_session_id, c99_session_meta.parent_session_id),
                        updated_at = excluded.updated_at
                    """,
                    (self.spec.id, session_id, eff_archived, eff_parent, time.time()),
                )
                await conn.commit()
            return

        sidecar = self._meta_sidecar_path()
        if sidecar.parent.is_dir():
            payload = {
                "archived": self._archived_sessions,
                "parents": self._parent_sessions,
            }
            tmp_path = sidecar.with_name(f".{sidecar.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp_path, sidecar)

    async def _open_connection(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                asyncio.open_unix_connection(
                    str(self.sock_path),
                    limit=self._max_line_bytes,
                ),
                timeout=self._io_timeout,
            )
        except (OSError, TimeoutError) as exc:
            raise AgentOfflineError(
                f"Agent '{self.spec.id}' Unix socket {self.sock_path} unreachable: {exc}"
            ) from exc

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        if not writer.is_closing():
            writer.close()
        try:
            await writer.wait_closed()
        except (OSError, RuntimeError, ConnectionError):
            pass

    async def _send_line(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > C99_MAX_IN_LINE_BYTES:
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' command exceeds {C99_MAX_IN_LINE_BYTES} byte line limit",
                status_code=413,
            )
        try:
            writer.write(encoded)
            await asyncio.wait_for(writer.drain(), timeout=self._io_timeout)
        except TimeoutError as exc:
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' write timed out: {exc}",
                status_code=504,
            ) from exc
        except (OSError, ConnectionError, RuntimeError) as exc:
            raise AgentOfflineError(
                f"C99 '{self.spec.id}' socket write failed: {exc}"
            ) from exc

    async def _read_json_line(
        self, reader: asyncio.StreamReader, timeout: float | None
    ) -> dict[str, Any] | None:
        try:
            coro = reader.readline()
            raw = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
        except TimeoutError as exc:
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' socket read timed out: {exc}",
                status_code=504,
            ) from exc
        except (OSError, ConnectionError) as exc:
            raise AgentOfflineError(
                f"C99 '{self.spec.id}' socket read error: {exc}"
            ) from exc
        except ValueError as exc:
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' line exceeded reader buffer: {exc}",
                status_code=502,
            ) from exc

        if not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' returned malformed NDJSON: {exc}",
                status_code=502,
            ) from exc
        if not isinstance(parsed, dict):
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' returned non-object NDJSON frame",
                status_code=502,
            )
        return parsed

    async def _request_op(self, payload: dict[str, Any]) -> dict[str, Any]:
        reader, writer = await self._open_connection()
        try:
            await self._send_line(writer, payload)
            resp = await self._read_json_line(reader, self._io_timeout)
        finally:
            await self._close_writer(writer)

        if resp is None:
            raise AgentOfflineError(
                f"C99 '{self.spec.id}' closed socket before responding to {payload.get('op')!r}"
            )
        if resp.get("ok") is False:
            err = str(resp.get("error") or "command failed")
            raise AgentUpstreamError(
                f"C99 '{self.spec.id}' {payload.get('op')} error: {err}",
                status_code=502,
            )
        return resp

    async def _table_columns(self, conn: aiosqlite.Connection, table_name: str) -> set[str]:
        exists_cur = await conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        )
        if await exists_cur.fetchone() is None:
            return set()
        info_cur = await conn.execute(f"PRAGMA table_info({table_name})")
        rows = await info_cur.fetchall()
        return {str(r["name"]) for r in rows}

    def _row_to_token_usage(self, row: dict[str, Any], active_msg_tokens: int) -> TokenUsage:
        input_tokens = int(row.get("input_tokens") or row.get("prompt_tokens") or 0)
        output_tokens = int(row.get("output_tokens") or 0)
        cached_tokens = int(row.get("cached_tokens") or row.get("cache_read_tokens") or 0)
        reasoning_tokens = int(row.get("reasoning_tokens") or 0)
        est_cost = float(row.get("estimated_cost_usd") or row.get("actual_cost_usd") or 0.0)
        total_tokens = int(row.get("context_tokens") or row.get("total_tokens") or 0)
        context_tokens = (
            total_tokens
            if total_tokens > 0
            else (active_msg_tokens if active_msg_tokens > 0 else input_tokens + output_tokens + cached_tokens)
        )
        return TokenUsage(
            context_tokens=context_tokens,
            context_limit=self.spec.context_limit,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            reasoning_tokens=reasoning_tokens,
            estimated_cost_usd=est_cost,
        )

    async def _read_sessions_from_sqlite(
        self, session_id: str | None = None
    ) -> dict[str, tuple[dict[str, Any], int]]:
        if not self.sqlite_path.is_file():
            return {}

        async with aiosqlite.connect(self._sqlite_ro_uri(), uri=True, timeout=5.0) as conn:
            conn.row_factory = aiosqlite.Row
            sess_cols = await self._table_columns(conn, "sessions")
            if not sess_cols:
                return {}
            id_col = "id" if "id" in sess_cols else ("session_id" if "session_id" in sess_cols else "")
            if not id_col:
                return {}

            if session_id is not None:
                sess_cur = await conn.execute(
                    f"SELECT * FROM sessions WHERE {id_col} = ?",
                    (session_id,),
                )
            else:
                sess_cur = await conn.execute("SELECT * FROM sessions")
            sess_rows = await sess_cur.fetchall()

            msg_cols = await self._table_columns(conn, "session_messages")
            active_tokens: dict[str, int] = {}
            if msg_cols and "session_id" in msg_cols:
                tok_col = "token_count" if "token_count" in msg_cols else ("tokens" if "tokens" in msg_cols else "")
                if tok_col:
                    where_parts: list[str] = []
                    params: list[Any] = []
                    if session_id is not None:
                        where_parts.append("session_id = ?")
                        params.append(session_id)
                    if "active" in msg_cols:
                        where_parts.append("active = 1")
                    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
                    msg_cur = await conn.execute(
                        f"SELECT session_id, COALESCE(SUM({tok_col}), 0) AS total_tok "
                        f"FROM session_messages {where_sql} GROUP BY session_id",
                        tuple(params),
                    )
                    for mrow in await msg_cur.fetchall():
                        active_tokens[str(mrow["session_id"])] = int(mrow["total_tok"] or 0)

        out: dict[str, tuple[dict[str, Any], int]] = {}
        for row in sess_rows:
            d = dict(row)
            sid = str(d.get(id_col) or "")
            if sid:
                out[sid] = (d, active_tokens.get(sid, 0))
        return out

    async def get_status(self) -> AgentStatus:
        try:
            resp = await self._request_op({"op": "status"})
            rss_mb = float(resp.get("rss_mb") or 0.0)
            detail = f"ok (rss={rss_mb:.2f} MB)" if rss_mb > 0 else "ok"
            raw_pid = resp.get("pid")
            return AgentStatus(
                agent_id=self.spec.id,
                online=True,
                runtime_type=self.spec.runtime_type,
                pid=int(raw_pid) if raw_pid else None,
                model=str(resp.get("model") or ""),
                active_session_id=str(resp.get("session_id") or ""),
                detail=detail,
            )
        except (AgentOfflineError, AgentUpstreamError, OSError, ValueError) as exc:
            return AgentStatus(
                agent_id=self.spec.id,
                online=False,
                runtime_type=self.spec.runtime_type,
                pid=None,
                detail=str(exc),
            )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        archived_map, parent_map = await self._load_session_meta()
        db_rows = await self._read_sessions_from_sqlite()

        socket_items: list[dict[str, Any]] = []
        try:
            resp = await self._request_op({"op": "sessions"})
            raw_sessions = resp.get("sessions", [])
            if isinstance(raw_sessions, list):
                socket_items = [item for item in raw_sessions if isinstance(item, dict)]
        except AgentOfflineError:
            if not self.sqlite_path.is_file():
                raise

        merged: dict[str, SessionSummary] = {}
        for sid, (db_row, active_msg_tokens) in db_rows.items():
            is_archived = archived_map.get(sid, bool(db_row.get("archived", False)))
            parent_sid = parent_map.get(sid) or (
                str(db_row["parent_session_id"]) if db_row.get("parent_session_id") else None
            )
            updated_raw = (
                db_row.get("updated_at")
                or db_row.get("last_activity_at")
                or db_row.get("created_at")
                or db_row.get("started_at")
            )
            msg_count = db_row.get("message_count")
            if msg_count is None:
                msg_count = db_row.get("msg_count", 0)
            merged[sid] = SessionSummary(
                id=sid,
                agent_id=self.spec.id,
                title=str(db_row.get("title") or ""),
                parent_session_id=parent_sid,
                updated_at=coerce_timestamp(updated_raw),
                message_count=int(msg_count or 0),
                usage=self._row_to_token_usage(db_row, active_msg_tokens),
                archived=is_archived,
            )

        for item in socket_items:
            sid = str(item.get("session_id") or item.get("id") or "")
            if not sid:
                continue
            sock_updated = coerce_timestamp(item.get("updated_at"))
            sock_tokens = int(item.get("total_tokens") or item.get("context_tokens") or 0)
            sock_msgs = int(item.get("msg_count") or item.get("message_count") or 0)
            sock_title = str(item.get("title") or "")
            if sid in merged:
                existing = merged[sid]
                if sock_title and not existing.title:
                    existing.title = sock_title
                if sock_updated > existing.updated_at:
                    existing.updated_at = sock_updated
                if sock_msgs > existing.message_count:
                    existing.message_count = sock_msgs
                if sock_tokens > existing.usage.context_tokens:
                    existing.usage.context_tokens = sock_tokens
            else:
                merged[sid] = SessionSummary(
                    id=sid,
                    agent_id=self.spec.id,
                    title=sock_title,
                    parent_session_id=parent_map.get(sid),
                    updated_at=sock_updated,
                    message_count=sock_msgs,
                    usage=TokenUsage(
                        context_tokens=sock_tokens,
                        context_limit=self.spec.context_limit,
                    ),
                    archived=archived_map.get(sid, bool(item.get("archived", False))),
                )

        sessions = [s for s in merged.values() if include_archived or not s.archived]
        for s in sessions:
            if s.id == "telegram_active":
                s.source = "telegram"
                s.is_telegram_active = True
            elif s.id.startswith("web_"):
                s.source = "web"
            elif s.id.startswith("auto_"):
                s.source = "auto"
        sessions.sort(key=lambda s: (not s.is_telegram_active, -s.updated_at))
        return sessions

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        proposed_id = f"web_{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "op": "new_session",
            "session_id": proposed_id,
            "title": title,
        }
        if parent_session_id is not None:
            payload["parent_session_id"] = parent_session_id
        resp = await self._request_op(payload)
        resolved_id = str(resp.get("session_id") or proposed_id)
        await self._persist_session_meta(
            resolved_id,
            archived=False,
            parent_session_id=parent_session_id,
        )
        return SessionSummary(
            id=resolved_id,
            agent_id=self.spec.id,
            title=title,
            parent_session_id=parent_session_id,
            updated_at=time.time(),
            message_count=0,
            usage=TokenUsage(context_limit=self.spec.context_limit),
            archived=False,
        )

    async def load_session(self, session_id: str) -> None:
        """Ask the live C99 daemon to switch its active context to `session_id`."""
        cleaned = _validate_session_id(session_id)
        await self._request_op({"op": "load_session", "session_id": cleaned})

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        cleaned = _validate_session_id(session_id)
        await self._persist_session_meta(cleaned, archived=archived)

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        db_rows = await self._read_sessions_from_sqlite(session_id=session_id)
        if session_id not in db_rows:
            return TokenUsage(context_limit=self.spec.context_limit)
        row, active_msg_tokens = db_rows[session_id]
        return self._row_to_token_usage(row, active_msg_tokens)

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        if not self.sqlite_path.is_file():
            return []

        async with aiosqlite.connect(self._sqlite_ro_uri(), uri=True, timeout=5.0) as conn:
            conn.row_factory = aiosqlite.Row
            cols = await self._table_columns(conn, "session_messages")
            if not cols or "session_id" not in cols or "role" not in cols:
                return []

            content_col = (
                "content"
                if "content" in cols
                else ("text" if "text" in cols else ("message" if "message" in cols else ""))
            )
            if not content_col:
                return []

            ts_col = "timestamp" if "timestamp" in cols else ("created_at" if "created_at" in cols else "")
            id_col = "id" if "id" in cols else "rowid"
            select_cols = [f"{id_col} AS _row_id", "role", f"{content_col} AS _content"]
            if "tool_name" in cols:
                select_cols.append("tool_name")
            if "token_count" in cols:
                select_cols.append("token_count AS _tokens")
            elif "tokens" in cols:
                select_cols.append("tokens AS _tokens")
            if ts_col:
                select_cols.append(f"{ts_col} AS _ts")

            where_clause = "WHERE session_id = ?"
            if "active" in cols:
                where_clause += " AND active = 1"

            order_parts: list[str] = []
            if ts_col:
                order_parts.append(f"{ts_col} ASC")
            if "seq" in cols:
                order_parts.append("seq ASC")
            elif "msg_index" in cols:
                order_parts.append("msg_index ASC")
            order_parts.append(f"{id_col} ASC")

            sql = (
                f"SELECT {', '.join(select_cols)} FROM session_messages "
                f"{where_clause} ORDER BY {', '.join(order_parts)}"
            )
            cursor = await conn.execute(sql, (session_id,))
            rows = await cursor.fetchall()

        turns: list[TranscriptTurn] = []
        for row in rows:
            d = dict(row)
            content = d.get("_content")
            turns.append(
                TranscriptTurn(
                    role=str(d.get("role") or ""),
                    content=str(content) if content is not None else "",
                    tool_name=str(d["tool_name"]) if d.get("tool_name") is not None else None,
                    token_count=int(d.get("_tokens") or 0),
                    timestamp=coerce_timestamp(d.get("_ts")),
                )
            )
        return turns

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        cleaned_sid = _validate_session_id(session_id)
        effective_run_id = run_id or uuid.uuid4().hex
        full_prompt = format_attachments_text(prompt, attachments)

        reader, writer = await self._open_connection()
        self._active_writers[effective_run_id] = writer
        self._active_write_locks[effective_run_id] = asyncio.Lock()

        saw_terminal = False
        saw_text_delta = False
        try:
            await self._send_line(
                writer,
                {"op": "turn", "session_id": cleaned_sid, "prompt": full_prompt},
            )
            while True:
                frame = await self._read_json_line(reader, self._stream_timeout)
                if frame is None:
                    if not saw_terminal:
                        raise AgentOfflineError(
                            f"C99 '{self.spec.id}' disconnected mid-turn"
                        )
                    return

                if frame.get("ok") is False:
                    err_msg = str(frame.get("error") or "command rejected")
                    saw_terminal = True
                    yield RunStreamEvent(
                        "run.failed",
                        {"error": err_msg, "message": err_msg},
                    )
                    return

                ev_name = str(frame.get("event") or "").strip()
                if ev_name == "tool.started":
                    tool_name = str(frame.get("name") or frame.get("tool") or "")
                    yield RunStreamEvent(
                        "tool.started",
                        {"tool": tool_name, "name": tool_name, "args": frame.get("args", "")},
                    )
                elif ev_name == "tool.completed":
                    tool_name = str(frame.get("name") or frame.get("tool") or "")
                    yield RunStreamEvent(
                        "tool.completed",
                        {"tool": tool_name, "name": tool_name, "result": frame.get("result", "")},
                    )
                elif ev_name == "approval.requested":
                    yield RunStreamEvent(
                        "approval.requested",
                        {
                            "run_id": effective_run_id,
                            "request_id": str(frame.get("request_id") or ""),
                            "tool": str(frame.get("tool") or ""),
                            "args": frame.get("args", ""),
                            "timeout_s": int(frame.get("timeout_s") or 60),
                        },
                    )
                elif ev_name == "assistant.completed":
                    content = str(frame.get("content") or "")
                    if content and not saw_text_delta:
                        saw_text_delta = True
                        yield RunStreamEvent(
                            "text.delta",
                            {"delta": content, "content": content},
                        )
                elif ev_name == "done":
                    raw_usage = frame.get("usage")
                    usage = raw_usage if isinstance(raw_usage, dict) else {}
                    ctx_tokens = int(usage.get("context_tokens") or 0)
                    prompt_tokens = int(
                        usage.get("prompt_tokens") or usage.get("input_tokens") or 0
                    )
                    cached_tokens = int(usage.get("cached_tokens") or 0)
                    output_tokens = int(usage.get("output_tokens") or 0)
                    yield RunStreamEvent(
                        "usage.updated",
                        {
                            "context_tokens": ctx_tokens,
                            "context_limit": self.spec.context_limit,
                            "input_tokens": prompt_tokens,
                            "prompt_tokens": prompt_tokens,
                            "output_tokens": output_tokens,
                            "cached_tokens": cached_tokens,
                        },
                    )
                    saw_terminal = True
                    yield RunStreamEvent("run.completed", {"usage": usage})
                    return
                elif ev_name == "error":
                    err_msg = str(frame.get("message") or frame.get("error") or "turn failed")
                    saw_terminal = True
                    yield RunStreamEvent(
                        "run.failed",
                        {"error": err_msg, "message": err_msg},
                    )
                    return
                elif ev_name in RUN_EVENT_TYPES:
                    if ev_name == "text.delta":
                        saw_text_delta = True
                    elif ev_name in {"run.completed", "run.failed"}:
                        saw_terminal = True
                    yield RunStreamEvent(ev_name, frame)
        finally:
            self._active_writers.pop(effective_run_id, None)
            self._active_write_locks.pop(effective_run_id, None)
            await self._close_writer(writer)

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        normalized = validate_approval_choice(choice)
        # Task 2 chat_socket.c treats only "once" as CHAT_APPROVAL_APPROVED.
        c99_choice = "deny" if normalized == "deny" else "once"
        writer = self._active_writers.get(run_id)
        lock = self._active_write_locks.get(run_id)
        if writer is None or lock is None:
            raise AgentUpstreamError(
                f"No active C99 turn socket for run_id={run_id!r}",
                status_code=409,
            )
        async with lock:
            await self._send_line(
                writer,
                {"op": "approval", "request_id": request_id, "choice": c99_choice},
            )

    async def stop_run(self, run_id: str) -> None:
        writer = self._active_writers.get(run_id)
        lock = self._active_write_locks.get(run_id)
        if writer is None or lock is None:
            return
        async with lock:
            if self._active_writers.get(run_id) is not writer or writer.is_closing():
                return
            try:
                await self._send_line(writer, {"op": "cancel"})
            except AgentOfflineError:
                return

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        safe_name = sanitize_upload_filename(filename)
        staging_dir = (self.spec.host_home / "uploads").resolve()
        host_path = (staging_dir / safe_name).resolve()
        if not host_path.is_relative_to(staging_dir):
            raise ValueError(f"Unsafe upload path for {filename!r}")
        mount = (
            self.spec.container_mount.rstrip("/")
            if self.spec.container_mount and self.spec.container_mount != "/opt/data"
            else str(self.spec.host_home.resolve())
        )
        visible_path = f"{mount}/uploads/{safe_name}"
        return host_path, visible_path

    async def aclose(self) -> None:
        for writer in list(self._active_writers.values()):
            await self._close_writer(writer)
        self._active_writers.clear()
        self._active_write_locks.clear()
