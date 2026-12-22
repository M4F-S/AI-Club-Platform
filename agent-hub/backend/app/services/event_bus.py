"""Unified SQLite-backed Event Bus and read-only channel tailer for real-time Mission Control."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.base import AgentAdapter
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets

DEFAULT_RETENTION_SECONDS = 7 * 86_400.0


@dataclass(frozen=True, slots=True)
class HubEvent:
    """Single immutable event stored in `hub_events` and streamed over `/api/stream`."""

    id: int
    ts: float
    topic: str
    agent_id: str
    session_id: str
    run_id: str
    kind: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "topic": self.topic,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "kind": self.kind,
            "payload": self.payload,
        }


def parse_topic_filters(raw_topics: str | None) -> tuple[str, ...]:
    """Parse a comma-separated topic filter string into normalized patterns."""
    if not raw_topics or not raw_topics.strip():
        return ()
    return tuple(tok.strip().lower() for tok in raw_topics.split(",") if tok.strip())


def topic_matches(topic: str, filters: Sequence[str]) -> bool:
    """Return True if `topic` matches any filter pattern (empty filter list matches all)."""
    if not filters:
        return True
    norm = topic.strip().lower()
    for pattern in filters:
        if pattern == "*" or pattern == norm:
            return True
        if pattern.endswith(":*") and norm.startswith(pattern[:-1]):
            return True
    return False


class EventBus:
    """Multiplexed SQLite-persisted event bus with Last-Event-ID replay and live SSE fan-out."""

    def __init__(
        self,
        db: Database,
        settings: Settings | None = None,
        *,
        ring_limit: int = 512,
        keepalive_interval_s: float = 15.0,
        retention_seconds: float = DEFAULT_RETENTION_SECONDS,
    ) -> None:
        self._db = db
        self._settings = settings
        self._keepalive_interval_s = max(1.0, float(keepalive_interval_s))
        self._retention_seconds = max(60.0, float(retention_seconds))
        self._ring: deque[HubEvent] = deque(maxlen=max(32, ring_limit))
        self._condition = asyncio.Condition()
        self._last_id: int = 0
        self._closed: bool = False

    def _extra_secrets(self) -> tuple[str, ...]:
        return self._settings.configured_secrets() if self._settings is not None else ()

    def _scrub_value(self, value: Any) -> Any:
        extra = self._extra_secrets()
        if isinstance(value, str):
            return scrub_secrets(value, extra_secrets=extra)
        if isinstance(value, dict):
            return {str(k): self._scrub_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub_value(v) for v in value]
        return value

    async def publish(
        self,
        topic: str,
        kind: str,
        payload: Mapping[str, Any] | None = None,
        *,
        agent_id: str = "",
        session_id: str = "",
        run_id: str = "",
    ) -> HubEvent:
        """Scrub, persist to `hub_events`, and wake all live subscribers."""
        now = time.time()
        clean_topic = topic.strip().lower() or "system"
        clean_kind = kind.strip() or "event"
        clean_payload = self._scrub_value(dict(payload or {}))
        if not isinstance(clean_payload, dict):
            clean_payload = {"value": clean_payload}
        encoded = json.dumps(clean_payload, separators=(",", ":"), default=str, ensure_ascii=False)

        async with self._db.connect() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO hub_events (ts, topic, agent_id, session_id, run_id, kind, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, clean_topic, agent_id, session_id, run_id, clean_kind, encoded),
            )
            event_id = int(cursor.lastrowid or 0)
            await conn.commit()

        ev = HubEvent(
            id=event_id,
            ts=now,
            topic=clean_topic,
            agent_id=agent_id,
            session_id=session_id,
            run_id=run_id,
            kind=clean_kind,
            payload=clean_payload,
        )
        async with self._condition:
            self._ring.append(ev)
            if event_id > self._last_id:
                self._last_id = event_id
            self._condition.notify_all()
        return ev

    async def list_recent(
        self,
        *,
        limit: int = 50,
        topics: Sequence[str] = (),
    ) -> list[HubEvent]:
        """Return up to `limit` most recent events matching `topics` (newest first)."""
        capped = max(1, min(200, int(limit)))
        fetch_limit = capped * 4 if topics else capped
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT id, ts, topic, agent_id, session_id, run_id, kind, payload_json
                    FROM hub_events
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (fetch_limit,),
                )
            ).fetchall()

        results: list[HubEvent] = []
        for row in rows:
            ev_topic = str(row["topic"])
            if not topic_matches(ev_topic, topics):
                continue
            try:
                parsed = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                parsed = {}
            results.append(
                HubEvent(
                    id=int(row["id"]),
                    ts=float(row["ts"]),
                    topic=ev_topic,
                    agent_id=str(row["agent_id"] or ""),
                    session_id=str(row["session_id"] or ""),
                    run_id=str(row["run_id"] or ""),
                    kind=str(row["kind"] or ""),
                    payload=parsed if isinstance(parsed, dict) else {"value": parsed},
                )
            )
            if len(results) >= capped:
                break
        return results

    async def _fetch_after(self, after_id: int, limit: int = 200) -> list[HubEvent]:
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT id, ts, topic, agent_id, session_id, run_id, kind, payload_json
                    FROM hub_events
                    WHERE id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (after_id, limit),
                )
            ).fetchall()
        out: list[HubEvent] = []
        for row in rows:
            try:
                parsed = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                parsed = {}
            out.append(
                HubEvent(
                    id=int(row["id"]),
                    ts=float(row["ts"]),
                    topic=str(row["topic"]),
                    agent_id=str(row["agent_id"] or ""),
                    session_id=str(row["session_id"] or ""),
                    run_id=str(row["run_id"] or ""),
                    kind=str(row["kind"] or ""),
                    payload=parsed if isinstance(parsed, dict) else {"value": parsed},
                )
            )
        return out

    async def subscribe(
        self,
        *,
        topics: Sequence[str] = (),
        after_id: int = 0,
    ) -> AsyncIterator[HubEvent | None]:
        """Yield matching `HubEvent`s starting after `after_id`, or `None` on keepalive tick."""
        cursor = max(0, int(after_id))
        if cursor == 0:
            # Start from current latest id so new live connections don't replay days of history.
            async with self._db.connect() as conn:
                row = await (
                    await conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM hub_events")
                ).fetchone()
                cursor = int(row["max_id"] if row else 0)
        else:
            # Replay missed events from SQLite in batches.
            while True:
                batch = await self._fetch_after(cursor, limit=200)
                if not batch:
                    break
                for ev in batch:
                    cursor = ev.id
                    if topic_matches(ev.topic, topics):
                        yield ev
                if len(batch) < 200:
                    break

        while not self._closed:
            pending: list[HubEvent] = []
            async with self._condition:
                if self._ring and self._ring[-1].id > cursor:
                    if self._ring[0].id <= cursor + 1:
                        pending = [ev for ev in self._ring if ev.id > cursor]
                    else:
                        pending = []
                else:
                    try:
                        await asyncio.wait_for(
                            self._condition.wait(),
                            timeout=self._keepalive_interval_s,
                        )
                    except TimeoutError:
                        yield None
                        continue
                    if self._closed:
                        break
                    if self._ring and self._ring[-1].id > cursor and self._ring[0].id <= cursor + 1:
                        pending = [ev for ev in self._ring if ev.id > cursor]

            if not pending:
                pending = await self._fetch_after(cursor, limit=200)

            for ev in pending:
                if ev.id <= cursor:
                    continue
                cursor = ev.id
                if topic_matches(ev.topic, topics):
                    yield ev

    async def prune_old_events(self, *, now: float | None = None) -> int:
        """Delete `hub_events` older than `retention_seconds`."""
        cutoff = (now if now is not None else time.time()) - self._retention_seconds
        async with self._db.connect() as conn:
            cur = await conn.execute("DELETE FROM hub_events WHERE ts < ?", (cutoff,))
            await conn.commit()
            return int(cur.rowcount or 0)

    async def prune_loop(self, interval_seconds: float = 3600.0) -> None:
        """Periodic retention pruner task."""
        while not self._closed:
            try:
                await self.prune_old_events()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(max(60.0, interval_seconds))

    async def aclose(self) -> None:
        self._closed = True
        async with self._condition:
            self._condition.notify_all()


def _poll_hermes_db_sync(db_path: Path, last_id: int) -> tuple[int, list[dict[str, Any]]]:
    """Read new messages from a Hermes `state.db` in strict read-only mode."""
    if not db_path.is_file():
        return last_id, []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        if last_id < 0:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
            return int(row["m"] if row else 0), []
        rows = conn.execute(
            """
            SELECT m.id, m.session_id, m.role, SUBSTR(COALESCE(m.content, ''), 1, 240) AS preview,
                   COALESCE(s.source, '') AS source
            FROM messages m
            LEFT JOIN sessions s ON s.id = m.session_id
            WHERE m.id > ?
            ORDER BY m.id ASC
            LIMIT 10
            """,
            (last_id,),
        ).fetchall()
        new_max = last_id
        events: list[dict[str, Any]] = []
        for r in rows:
            mid = int(r["id"])
            if mid > new_max:
                new_max = mid
            events.append(
                {
                    "message_id": mid,
                    "session_id": str(r["session_id"] or ""),
                    "role": str(r["role"] or "assistant"),
                    "preview": str(r["preview"] or "").strip(),
                    "source": str(r["source"] or ""),
                }
            )
        return new_max, events
    except sqlite3.Error:
        return last_id, []
    finally:
        if conn is not None:
            conn.close()


def _poll_c99_db_sync(db_path: Path, last_id: int) -> tuple[int, list[dict[str, Any]]]:
    """Read new messages from a C99 `*_memory.sqlite` in strict read-only mode."""
    if not db_path.is_file():
        return last_id, []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON;")
        if last_id < 0:
            row = conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) AS m FROM session_messages"
            ).fetchone()
            return int(row["m"] if row else 0), []
        rows = conn.execute(
            """
            SELECT rowid AS id, session_id, role, SUBSTR(COALESCE(content, ''), 1, 240) AS preview
            FROM session_messages
            WHERE rowid > ?
            ORDER BY rowid ASC
            LIMIT 10
            """,
            (last_id,),
        ).fetchall()
        new_max = last_id
        events: list[dict[str, Any]] = []
        for r in rows:
            mid = int(r["id"])
            if mid > new_max:
                new_max = mid
            events.append(
                {
                    "message_id": mid,
                    "session_id": str(r["session_id"] or "telegram_active"),
                    "role": str(r["role"] or "assistant"),
                    "preview": str(r["preview"] or "").strip(),
                    "source": "c99",
                }
            )
        return new_max, events
    except sqlite3.Error:
        return last_id, []
    finally:
        if conn is not None:
            conn.close()


class ChannelTailer:
    """Watches Hermes & C99 SQLite databases in read-only mode and emits `channel.message` events."""

    def __init__(
        self,
        registry: Mapping[str, AgentAdapter],
        event_bus: EventBus,
        *,
        interval_seconds: float = 2.5,
    ) -> None:
        self._registry = registry
        self._event_bus = event_bus
        self._interval_seconds = max(0.5, float(interval_seconds))
        self._cursors: dict[str, int] = {}

    async def poll_once(self) -> int:
        """Run one non-blocking read-only sweep across all Hermes & C99 SQLite DBs."""
        emitted = 0
        for agent_id, adapter in self._registry.items():
            rt = adapter.spec.runtime_type
            last_id = self._cursors.get(agent_id, -1)
            if rt == "hermes":
                db_path = adapter.spec.host_home / "state.db"
                new_max, rows = await asyncio.to_thread(_poll_hermes_db_sync, db_path, last_id)
            elif rt == "c99":
                db_path = getattr(adapter, "sqlite_path", None)
                if not isinstance(db_path, Path):
                    continue
                new_max, rows = await asyncio.to_thread(_poll_c99_db_sync, db_path, last_id)
            else:
                continue

            self._cursors[agent_id] = new_max
            for item in rows:
                await self._event_bus.publish(
                    topic=f"agent:{agent_id}",
                    kind="channel.message",
                    payload={
                        "agent_id": agent_id,
                        "session_id": item["session_id"],
                        "role": item["role"],
                        "preview": item["preview"],
                        "source": item["source"],
                    },
                    agent_id=agent_id,
                    session_id=item["session_id"],
                )
                emitted += 1
        return emitted

    async def poll_loop(self) -> None:
        """Background tailer loop delivering <3s Telegram-to-Web live sync."""
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self._interval_seconds)
