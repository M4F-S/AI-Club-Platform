"""Cross-fleet FTS5 / SQLite search across Hermes, C99, Handoffs, and Inbox."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.adapters.base import AgentAdapter, coerce_timestamp
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets


def _make_snippet(text: str, query: str, max_len: int = 220) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    idx = clean.lower().find(query.lower())
    if idx < 0:
        return clean[: max_len - 1] + "…"
    start = max(0, idx - 60)
    end = min(len(clean), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _search_hermes_db_sync(
    db_path: Path, agent_id: str, query: str, limit: int
) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")

        rows: list[sqlite3.Row] = []
        # Prefer messages_fts if present (Hermes v0.21.6 ships FTS5), fallback to LIKE.
        has_fts = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
            ).fetchone()
            is not None
        )
        if has_fts:
            fts_query = '"' + query.replace('"', '""') + '"'
            try:
                rows = conn.execute(
                    """
                    SELECT m.session_id, m.role, m.content, m.timestamp,
                           COALESCE(s.title, m.session_id) AS title,
                           COALESCE(s.source, '') AS source
                    FROM messages_fts f
                    JOIN messages m ON m.id = f.rowid
                    LEFT JOIN sessions s ON s.id = m.session_id
                    WHERE messages_fts MATCH ?
                    ORDER BY m.timestamp DESC
                    LIMIT ?
                    """,
                    (fts_query, limit),
                ).fetchall()
            except sqlite3.Error:
                rows = []

        if not rows:
            like_pat = f"%{query}%"
            rows = conn.execute(
                """
                SELECT m.session_id, m.role, m.content, m.timestamp,
                       COALESCE(s.title, m.session_id) AS title,
                       COALESCE(s.source, '') AS source
                FROM messages m
                LEFT JOIN sessions s ON s.id = m.session_id
                WHERE m.content LIKE ?
                ORDER BY m.timestamp DESC
                LIMIT ?
                """,
                (like_pat, limit),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            content = str(r["content"] or "")
            results.append(
                {
                    "kind": "message",
                    "agent_id": agent_id,
                    "session_id": str(r["session_id"] or ""),
                    "role": str(r["role"] or "assistant"),
                    "source": str(r["source"] or "hermes"),
                    "title": str(r["title"] or r["session_id"] or ""),
                    "snippet": _make_snippet(content, query),
                    "timestamp": coerce_timestamp(r["timestamp"]),
                }
            )
        return results
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def _search_c99_db_sync(
    db_path: Path, agent_id: str, query: str, limit: int
) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        like_pat = f"%{query}%"
        rows = conn.execute(
            """
            SELECT m.session_id, m.role, m.content,
                   COALESCE(s.title, m.session_id) AS title,
                   COALESCE(s.updated_at, '') AS updated_at
            FROM session_messages m
            LEFT JOIN sessions s ON s.id = m.session_id
            WHERE m.content LIKE ?
            ORDER BY m.rowid DESC
            LIMIT ?
            """,
            (like_pat, limit),
        ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            content = str(r["content"] or "")
            results.append(
                {
                    "kind": "message",
                    "agent_id": agent_id,
                    "session_id": str(r["session_id"] or "telegram_active"),
                    "role": str(r["role"] or "assistant"),
                    "source": "c99",
                    "title": str(r["title"] or r["session_id"] or ""),
                    "snippet": _make_snippet(content, query),
                    "timestamp": coerce_timestamp(r["updated_at"]),
                }
            )
        return results
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


class SearchService:
    """Unified read-only search across Hermes FTS5, C99 SQLite, Handoffs, and Inbox."""

    def __init__(
        self,
        db: Database,
        registry: Mapping[str, AgentAdapter],
        settings: Settings | None = None,
    ) -> None:
        self._db = db
        self._registry = registry
        self._settings = settings

    def _scrub(self, text: str) -> str:
        extra = self._settings.configured_secrets() if self._settings is not None else ()
        return scrub_secrets(text, extra_secrets=extra)

    async def search(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clean_q = (query or "").strip()
        if not clean_q:
            return []
        capped = max(1, min(100, int(limit)))
        per_source = max(5, min(20, capped))
        filter_agent = (agent_id or "").strip().lower()

        results: list[dict[str, Any]] = []

        # 1. Hub handoffs + inbox_items
        like_pat = f"%{clean_q}%"
        async with self._db.connect() as conn:
            if filter_agent:
                h_rows = await (
                    await conn.execute(
                        """
                        SELECT id, agent_id, source_session_id, target_session_id, markdown, created_at
                        FROM handoffs
                        WHERE agent_id = ? AND (markdown LIKE ? OR id LIKE ?)
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (filter_agent, like_pat, like_pat, per_source),
                    )
                ).fetchall()
            else:
                h_rows = await (
                    await conn.execute(
                        """
                        SELECT id, agent_id, source_session_id, target_session_id, markdown, created_at
                        FROM handoffs
                        WHERE markdown LIKE ? OR id LIKE ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (like_pat, like_pat, per_source),
                    )
                ).fetchall()

            for r in h_rows:
                results.append(
                    {
                        "kind": "handoff",
                        "agent_id": str(r["agent_id"]),
                        "session_id": str(r["target_session_id"] or r["source_session_id"] or ""),
                        "handoff_id": str(r["id"]),
                        "role": "handoff",
                        "source": "hub",
                        "title": f"Handoff {r['id']}",
                        "snippet": self._scrub(_make_snippet(str(r["markdown"] or ""), clean_q)),
                        "timestamp": float(r["created_at"] or 0.0),
                    }
                )

            if not filter_agent:
                i_rows = await (
                    await conn.execute(
                        """
                        SELECT id, owner, severity, title, body, link_url, created_at
                        FROM inbox_items
                        WHERE title LIKE ? OR body LIKE ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (like_pat, like_pat, per_source),
                    )
                ).fetchall()
                for r in i_rows:
                    results.append(
                        {
                            "kind": "inbox",
                            "agent_id": str(r["owner"] or ""),
                            "session_id": "",
                            "inbox_id": int(r["id"]),
                            "severity": str(r["severity"] or "info"),
                            "role": "inbox",
                            "source": "inbox",
                            "title": self._scrub(str(r["title"] or "")),
                            "snippet": self._scrub(_make_snippet(str(r["body"] or ""), clean_q)),
                            "link_url": str(r["link_url"] or ""),
                            "timestamp": float(r["created_at"] or 0.0),
                        }
                    )

        # 2. Agent SQLite DBs in parallel
        tasks: list[asyncio.Task[list[dict[str, Any]]]] = []
        for aid, adapter in self._registry.items():
            if filter_agent and aid.lower() != filter_agent:
                continue
            rt = adapter.spec.runtime_type
            if rt == "hermes":
                db_path = adapter.spec.host_home / "state.db"
                tasks.append(
                    asyncio.create_task(
                        asyncio.to_thread(_search_hermes_db_sync, db_path, aid, clean_q, per_source)
                    )
                )
            elif rt == "c99":
                db_path = getattr(adapter, "sqlite_path", None)
                if isinstance(db_path, Path):
                    tasks.append(
                        asyncio.create_task(
                            asyncio.to_thread(
                                _search_c99_db_sync, db_path, aid, clean_q, per_source
                            )
                        )
                    )

        if tasks:
            batches = await asyncio.gather(*tasks, return_exceptions=True)
            for batch in batches:
                if isinstance(batch, list):
                    for item in batch:
                        item["snippet"] = self._scrub(str(item.get("snippet") or ""))
                        item["title"] = self._scrub(str(item.get("title") or ""))
                        results.append(item)

        results.sort(key=lambda item: float(item.get("timestamp") or 0.0), reverse=True)
        return results[:capped]
