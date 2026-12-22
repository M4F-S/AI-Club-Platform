"""Tests for Phase 1: Unified Event Bus, ChannelTailer, Mission Overview, and Global Search."""

from __future__ import annotations

import asyncio
import sqlite3
import time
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
)
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.seed_admin import seed_admin_user
from app.services.event_bus import ChannelTailer, EventBus, parse_topic_filters, topic_matches

ADMIN_USER = "admin"
ADMIN_PASS = "phase1-test-passphrase!"
ADMIN_TOTP = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


class _StubAdapter(AgentAdapter):
    def __init__(self, spec: AgentSpec, *, sqlite_path: Path | None = None) -> None:
        self.spec = spec
        self.sqlite_path = sqlite_path
        self._approval_gate = asyncio.Event()

    async def get_status(self) -> AgentStatus:
        return AgentStatus(
            agent_id=self.spec.id,
            online=True,
            runtime_type=self.spec.runtime_type,
            model="deepseek-v4.1-flash",
            active_session_id="sess-1",
        )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        del include_archived
        return [SessionSummary(id="sess-1", agent_id=self.spec.id, title="Main")]

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        return SessionSummary(
            id="sess-new", agent_id=self.spec.id, title=title, parent_session_id=parent_session_id
        )

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        del session_id, archived

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        del session_id
        return TokenUsage(context_tokens=12_000, context_limit=self.spec.context_limit)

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
        del session_id, prompt, attachments
        yield RunStreamEvent("tool.started", {"name": "bash", "args": {"cmd": "uptime"}})
        yield RunStreamEvent(
            "approval.requested",
            {
                "run_id": run_id or "",
                "request_id": "req-1",
                "tool": "bash",
                "args": {"cmd": "uptime"},
                "requires_step_up": False,
            },
        )
        await self._approval_gate.wait()
        yield RunStreamEvent("text.delta", {"delta": "done"})
        yield RunStreamEvent("run.completed", {"status": "completed"})

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        del run_id, request_id, choice
        self._approval_gate.set()

    async def stop_run(self, run_id: str) -> None:
        del run_id
        self._approval_gate.set()

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        p = self.spec.host_home / filename
        return p, str(p)


def _create_fake_hermes_db(home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT,
            source TEXT,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL DEFAULT 0.0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            timestamp REAL
        );
        INSERT INTO sessions VALUES ('tg-1', 'Telegram Main', 'telegram', 50000, 12000, 0.1234);
        INSERT INTO messages (session_id, role, content, timestamp)
        VALUES ('tg-1', 'user', 'Check nginx latency on production VPS', 1700000100.0);
        """
    )
    conn.commit()
    conn.close()
    return db_path


def _create_fake_c99_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, updated_at TEXT);
        CREATE TABLE session_messages (session_id TEXT, role TEXT, content TEXT);
        INSERT INTO sessions VALUES ('telegram_active', 'Active Telegram Session', '2026-12-22 22:00:00');
        INSERT INTO session_messages VALUES ('telegram_active', 'assistant', 'Belya inspected nginx config');
        """
    )
    conn.commit()
    conn.close()
    return path


def test_topic_matching() -> None:
    filters = parse_topic_filters("agent:*, approvals, vps")
    assert topic_matches("agent:toy", filters)
    assert topic_matches("agent:belya", filters)
    assert topic_matches("approvals", filters)
    assert topic_matches("vps", filters)
    assert not topic_matches("inbox", filters)
    assert topic_matches("anything", ())


@pytest.mark.asyncio
async def test_event_bus_publish_replay_and_channel_tailer(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    bus = EventBus(db, Settings(db_path=tmp_path / "hub.db", openrouter_api_key="sk-secret-xyz"))

    ev1 = await bus.publish("vps", "metrics.updated", {"cpu": 12.5, "leak": "sk-secret-xyz"})
    assert ev1.id >= 1
    assert "sk-secret-xyz" not in str(ev1.payload)

    ev2 = await bus.publish("agent:toy", "channel.message", {"preview": "hi"}, agent_id="toy")
    assert ev2.id > ev1.id

    recent_agent = await bus.list_recent(limit=10, topics=("agent:*",))
    assert len(recent_agent) == 1
    assert recent_agent[0].id == ev2.id

    # ChannelTailer baseline then new message detection
    hermes_home = tmp_path / "toy-home"
    hermes_db = _create_fake_hermes_db(hermes_home)
    c99_db = _create_fake_c99_db(tmp_path / "belya" / "belya_memory.sqlite")

    registry = {
        "toy": _StubAdapter(
            AgentSpec("toy", "Toy", "Ops", "hermes", hermes_home, "/opt/data", 1000, 1000, 1_000_000)
        ),
        "belya": _StubAdapter(
            AgentSpec("belya", "Belya", "C99", "c99", tmp_path / "belya", "/opt/charness", 1000, 1000, 1_000_000),
            sqlite_path=c99_db,
        ),
    }
    tailer = ChannelTailer(registry, bus)
    # First sweep only establishes baseline
    assert await tailer.poll_once() == 0

    # Insert a new Telegram message into Hermes state.db
    conn = sqlite3.connect(hermes_db)
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        ("tg-1", "user", "New telegram ping", time.time()),
    )
    conn.commit()
    conn.close()

    emitted = await tailer.poll_once()
    assert emitted == 1
    latest = await bus.list_recent(limit=1, topics=("agent:toy",))
    assert latest[0].kind == "channel.message"
    assert latest[0].payload["preview"] == "New telegram ping"

    # Retention pruner removes old rows
    pruned = await bus.prune_old_events(now=time.time() + 10 * 86_400)
    assert pruned >= 3
    await bus.aclose()


@pytest.mark.asyncio
async def test_mission_overview_and_global_search_endpoints(tmp_path: Path) -> None:
    hermes_home = tmp_path / "toy-home"
    _create_fake_hermes_db(hermes_home)
    c99_db = _create_fake_c99_db(tmp_path / "belya" / "belya_memory.sqlite")

    toy = _StubAdapter(
        AgentSpec("toy", "Toy", "Ops", "hermes", hermes_home, "/opt/data", 1000, 1000, 1_000_000)
    )
    belya = _StubAdapter(
        AgentSpec("belya", "Belya", "C99", "c99", tmp_path / "belya", "/opt/charness", 1000, 1000, 1_000_000),
        sqlite_path=c99_db,
    )
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
        allowed_origins=("http://testserver",),
        static_dir=None,
    )
    db = Database(settings.db_path)
    await db.init()
    await seed_admin_user(db, username=ADMIN_USER, password=ADMIN_PASS, totp_secret=ADMIN_TOTP)

    # Seed one handoff and one inbox item for search
    async with db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO handoffs (id, agent_id, source_session_id, target_session_id, mode, file_path, sha256, markdown, created_at)
            VALUES ('ho-1', 'toy', 'tg-1', 'sess-2', 'manual', '/tmp/ho.md', 'abc', 'Fix nginx proxy timeout', ?)
            """,
            (time.time(),),
        )
        await conn.execute(
            """
            INSERT INTO inbox_items (source_dedup_key, source_layer, owner, severity, title, body, link_url, created_at)
            VALUES ('k1', 'internal', 'toy', 'warning', 'Nginx alert', 'High nginx 502 rate', '/vps', ?)
            """,
            (time.time(),),
        )
        await conn.commit()

    app = create_app(settings, agent_registry={"toy": toy, "belya": belya})
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            login = await client.post(
                "/api/auth/login",
                json={
                    "username": ADMIN_USER,
                    "password": ADMIN_PASS,
                    "totp_code": pyotp.TOTP(ADMIN_TOTP).now(),
                    "client_type": "native",
                },
            )
            assert login.status_code == 200
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            # Start a run on toy so it appears in active_runs and pending_approvals
            run_resp = await client.post(
                "/api/agents/toy/sessions/sess-1/runs",
                json={"prompt": "check uptime"},
                headers=headers,
            )
            assert run_resp.status_code == 202
            run_id = run_resp.json()["run_id"]
            await asyncio.sleep(0.05)

            ov_resp = await client.get("/api/mission/overview", headers=headers)
            assert ov_resp.status_code == 200, ov_resp.text
            ov = ov_resp.json()
            assert len(ov["agents"]) == 2
            assert len(ov["active_runs"]) == 1
            assert ov["active_runs"][0]["run_id"] == run_id
            assert len(ov["pending_approvals"]) == 1
            assert ov["pending_approvals"][0]["request_id"] == "req-1"
            assert ov["spend"]["total_cost_usd"] == pytest.approx(0.1234)

            # Approve the pending tool call -> run completes & clears pending_approvals
            appr = await client.post(
                f"/api/runs/{run_id}/approval",
                json={"request_id": "req-1", "choice": "once"},
                headers=headers,
            )
            assert appr.status_code == 200
            await asyncio.sleep(0.05)

            ov_after = (await client.get("/api/mission/overview", headers=headers)).json()
            assert ov_after["pending_approvals"] == []
            assert ov_after["active_runs"] == []

            # Cross-fleet search for "nginx" should match Hermes, C99, Handoff, and Inbox!
            srch = await client.get("/api/search?q=nginx", headers=headers)
            assert srch.status_code == 200
            body = srch.json()
            kinds = {r["kind"] for r in body["results"]}
            agents_hit = {r["agent_id"] for r in body["results"]}
            assert {"message", "handoff", "inbox"}.issubset(kinds)
            assert {"toy", "belya"}.issubset(agents_hit)
    finally:
        await app.state.event_bus.aclose()
        await app.state.run_manager.aclose()
