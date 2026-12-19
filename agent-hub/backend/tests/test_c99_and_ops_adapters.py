from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters import (
    AgentAdapter,
    AgentOfflineError,
    AgentSpec,
    AgentUpstreamError,
    AttachmentRef,
    C99SocketAdapter,
    OpsCopilotAdapter,
    RunStreamEvent,
    TokenUsage,
    TranscriptTurn,
    build_agent_registry,
)
from app.config import Settings
from app.db import Database


def _create_c99_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                title TEXT,
                updated_at REAL,
                msg_count INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                prompt_tokens INTEGER DEFAULT 0,
                cached_tokens INTEGER DEFAULT 0
            );
            CREATE TABLE session_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_name TEXT,
                token_count INTEGER DEFAULT 0,
                timestamp REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO sessions (session_id, title, updated_at, msg_count, total_tokens, prompt_tokens, cached_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("belya-sess-1", "Firewall Review", 1734500500.0, 3, 1450, 900, 300),
        )
        conn.execute(
            """
            INSERT INTO sessions (session_id, title, updated_at, msg_count, total_tokens, prompt_tokens, cached_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("belya-sess-2", "Journal Watch", 1734500200.0, 1, 200, 120, 0),
        )
        # Insert out of order chronologically to assert SQLite ordering.
        conn.execute(
            """
            INSERT INTO session_messages (session_id, role, content, tool_name, token_count, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("belya-sess-1", "assistant", "UFW rules look clean.", None, 18, 1734500420.0),
        )
        conn.execute(
            """
            INSERT INTO session_messages (session_id, role, content, tool_name, token_count, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("belya-sess-1", "user", "Check UFW status", None, 9, 1734500400.0),
        )
        conn.execute(
            """
            INSERT INTO session_messages (session_id, role, content, tool_name, token_count, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("belya-sess-1", "tool", "Status: active", "ufw_status", 14, 1734500410.0),
        )
        conn.commit()
    finally:
        conn.close()


class _FakeC99Daemon:
    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self.server: asyncio.AbstractServer | None = None
        self.commands: list[dict[str, Any]] = []
        self.approvals_received: list[dict[str, Any]] = []
        self.cancellations_received: int = 0
        self.next_large_reply: str | None = None
        self.wait_for_cancel: bool = False
        self.require_approval: bool = True

    async def start(self) -> None:
        if self.sock_path.exists():
            self.sock_path.unlink()
        self.server = await asyncio.start_unix_server(
            self._handle_client, path=str(self.sock_path)
        )

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        if self.sock_path.exists():
            self.sock_path.unlink()

    async def _send(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await reader.readline()
            if not raw:
                return
            cmd = json.loads(raw.decode("utf-8"))
            self.commands.append(cmd)
            op = cmd.get("op")

            if op == "status":
                await self._send(
                    writer,
                    {
                        "ok": True,
                        "session_id": "belya-sess-1",
                        "model": "deepseek-chat",
                        "msg_count": 3,
                        "context_tokens": 1450,
                        "prompt_tokens": 900,
                        "cached_tokens": 300,
                        "rss_mb": 12.5,
                    },
                )
                return

            if op == "sessions":
                await self._send(
                    writer,
                    {
                        "ok": True,
                        "sessions": [
                            {
                                "session_id": "belya-sess-1",
                                "title": "Firewall Review",
                                "updated_at": "1734500500.0",
                                "msg_count": 3,
                                "total_tokens": 1450,
                            },
                            {
                                "session_id": "belya-live-only",
                                "title": "Live Memory Session",
                                "updated_at": "1734500600.0",
                                "msg_count": 1,
                                "total_tokens": 333,
                            },
                        ],
                    },
                )
                return

            if op == "new_session":
                sid = cmd.get("session_id") or "belya-new-1"
                await self._send(writer, {"ok": True, "session_id": sid})
                return

            if op == "load_session":
                sid = cmd.get("session_id")
                if not sid:
                    await self._send(writer, {"ok": False, "error": "missing session_id"})
                else:
                    await self._send(writer, {"ok": True, "session_id": sid})
                return

            if op == "turn":
                await self._send(
                    writer,
                    {"event": "tool.started", "name": "shell_exec", "args": '{"cmd":"uptime"}'},
                )
                if self.wait_for_cancel:
                    line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    msg = json.loads(line.decode("utf-8"))
                    if msg.get("op") == "cancel":
                        self.cancellations_received += 1
                        await self._send(
                            writer, {"event": "error", "message": "turn cancelled"}
                        )
                        return

                if self.require_approval:
                    await self._send(
                        writer,
                        {
                            "event": "approval.requested",
                            "request_id": "req-c99-1",
                            "tool": "shell_exec",
                            "args": '{"cmd":"uptime"}',
                            "timeout_s": 60,
                        },
                    )
                    line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    reply = json.loads(line.decode("utf-8"))
                    if reply.get("op") == "cancel":
                        self.cancellations_received += 1
                        await self._send(
                            writer, {"event": "error", "message": "turn cancelled"}
                        )
                        return
                    self.approvals_received.append(reply)
                    if reply.get("choice") != "once":
                        await self._send(
                            writer, {"event": "error", "message": "approval denied"}
                        )
                        return

                await self._send(
                    writer,
                    {"event": "tool.completed", "name": "shell_exec", "result": "up 42 days"},
                )
                reply_text = self.next_large_reply or "Uptime is 42 days."
                await self._send(
                    writer,
                    {"event": "assistant.completed", "content": reply_text},
                )
                await self._send(
                    writer,
                    {
                        "event": "done",
                        "usage": {
                            "context_tokens": 1600,
                            "prompt_tokens": 1000,
                            "cached_tokens": 350,
                        },
                    },
                )
                return

            await self._send(writer, {"ok": False, "error": "unsupported op"})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def _make_c99_spec(host_home: Path) -> AgentSpec:
    return AgentSpec(
        id="belya",
        name="Belya",
        role="Sovereign C99",
        runtime_type="c99",
        host_home=host_home,
        container_mount=str(host_home),
        uid=1000,
        gid=1000,
        context_limit=128_000,
    )


@pytest.mark.asyncio
async def test_c99_sqlite_readonly_sessions_transcript_usage_and_archive(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "belya_memory.sqlite"
    _create_c99_sqlite(db_path)
    sock_path = tmp_path / "missing-belya.sock"

    adapter = C99SocketAdapter(
        spec=_make_c99_spec(tmp_path),
        sock_path=sock_path,
        sqlite_path=db_path,
    )
    assert isinstance(adapter, AgentAdapter)

    # Read-only transcript & token usage
    turns = await adapter.get_transcript("belya-sess-1")
    assert all(isinstance(t, TranscriptTurn) for t in turns)
    assert [t.role for t in turns] == ["user", "tool", "assistant"]
    assert [t.content for t in turns] == [
        "Check UFW status",
        "Status: active",
        "UFW rules look clean.",
    ]
    assert turns[1].tool_name == "ufw_status"
    assert turns[1].token_count == 14

    usage = await adapter.get_session_usage("belya-sess-1")
    assert isinstance(usage, TokenUsage)
    assert usage.context_tokens == 1450
    assert usage.input_tokens == 900
    assert usage.cached_tokens == 300
    assert usage.context_limit == 128_000

    # Non-destructive archive keeps SQLite rows untouched
    await adapter.archive_session("belya-sess-2", archived=True)
    active_sessions = await adapter.list_sessions(include_archived=False)
    assert [s.id for s in active_sessions] == ["belya-sess-1"]
    all_sessions = await adapter.list_sessions(include_archived=True)
    assert {s.id for s in all_sessions} == {"belya-sess-1", "belya-sess-2"}

    # Verify original SQLite still has both rows intact
    raw_conn = sqlite3.connect(db_path)
    try:
        count = raw_conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert count == 2
    finally:
        raw_conn.close()

    # Verify DB-backed archive metadata persists across adapter instances without touching SQLite
    hub_db = Database(tmp_path / "hub_meta.db")
    await hub_db.init()
    adapter_a = C99SocketAdapter(
        spec=_make_c99_spec(tmp_path), sock_path=sock_path, sqlite_path=db_path, db=hub_db
    )
    await adapter_a.archive_session("belya-sess-1", archived=True)
    adapter_b = C99SocketAdapter(
        spec=_make_c99_spec(tmp_path), sock_path=sock_path, sqlite_path=db_path, db=hub_db
    )
    assert [s.id for s in await adapter_b.list_sessions(include_archived=False)] == ["belya-sess-2"]
    assert {s.id for s in await adapter_b.list_sessions(include_archived=True)} == {
        "belya-sess-1",
        "belya-sess-2",
    }

    # Upload staging path mapping + traversal guard
    host_path, visible_path = adapter.stage_upload_path("trace.log")
    assert host_path == (tmp_path / "uploads" / "trace.log").resolve()
    assert visible_path == f"{tmp_path}/uploads/trace.log"
    trav_host, trav_vis = adapter.stage_upload_path("../../.ssh/authorized_keys")
    assert trav_host.parent == (tmp_path / "uploads").resolve()
    assert trav_host.name == "authorized_keys"
    assert trav_vis == f"{tmp_path}/uploads/authorized_keys"
    with pytest.raises(ValueError):
        adapter.stage_upload_path("..")


@pytest.mark.asyncio
async def test_c99_unix_socket_turn_approval_cancel_large_line_and_offline(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "belya_memory.sqlite"
    _create_c99_sqlite(db_path)
    sock_path = Path("/tmp") / f"belya_test_{int(time.time() * 1000)}.sock"
    daemon = _FakeC99Daemon(sock_path)
    await daemon.start()
    adapter = C99SocketAdapter(
        spec=_make_c99_spec(tmp_path),
        sock_path=sock_path,
        sqlite_path=db_path,
    )
    try:
        status = await adapter.get_status()
        assert status.online is True
        assert status.model == "deepseek-chat"
        assert status.active_session_id == "belya-sess-1"

        created = await adapter.create_session(title="New Web Task")
        assert created.id
        assert created.agent_id == "belya"

        merged_sessions = await adapter.list_sessions()
        assert any(s.id == "belya-live-only" for s in merged_sessions)
        assert any(s.id == "belya-sess-1" for s in merged_sessions)

        # Streaming turn with HITL approval + multimodal attachment context
        events: list[RunStreamEvent] = []
        run_id = "c99-run-1"
        att = AttachmentRef(
            upload_id="up-1",
            kind="image",
            filename="screen.png",
            mime_type="image/png",
            agent_visible_path=f"{tmp_path}/uploads/screen.png",
            extracted_text="Screenshot shows nginx 502 error",
        )

        async def _consume_turn() -> None:
            async for ev in adapter.stream_turn(
                "belya-sess-1", "Check uptime", attachments=[att], run_id=run_id
            ):
                events.append(ev)
                if ev.event_type == "approval.requested":
                    await adapter.submit_approval(
                        run_id, ev.data["request_id"], "once"
                    )

        await _consume_turn()
        assert [e.event_type for e in events] == [
            "tool.started",
            "approval.requested",
            "tool.completed",
            "text.delta",
            "usage.updated",
            "run.completed",
        ]
        assert events[3].data["delta"] == "Uptime is 42 days."
        assert events[4].data["context_tokens"] == 1600
        assert daemon.approvals_received == [
            {"op": "approval", "request_id": "req-c99-1", "choice": "once"}
        ]
        turn_cmd = next(c for c in daemon.commands if c.get("op") == "turn")
        assert "Screenshot shows nginx 502 error" in turn_cmd["prompt"]
        assert f"{tmp_path}/uploads/screen.png" in turn_cmd["prompt"]

        # Large > 64 KiB line handling (asyncio default limit would fail without override)
        daemon.require_approval = False
        daemon.next_large_reply = "A" * 130_000
        large_events: list[RunStreamEvent] = []
        async for ev in adapter.stream_turn("belya-sess-1", "dump", run_id="c99-large"):
            large_events.append(ev)
        text_ev = next(e for e in large_events if e.event_type == "text.delta")
        assert len(text_ev.data["delta"]) == 130_000

        # Active cancellation via stop_run() writes {"op":"cancel"} on the live turn socket
        daemon.wait_for_cancel = True
        daemon.next_large_reply = None
        cancel_events: list[RunStreamEvent] = []
        cancel_started = asyncio.Event()

        async def _run_to_cancel() -> None:
            async for ev in adapter.stream_turn(
                "belya-sess-1", "long task", run_id="c99-cancel"
            ):
                cancel_events.append(ev)
                if ev.event_type == "tool.started":
                    cancel_started.set()

        task = asyncio.create_task(_run_to_cancel())
        await asyncio.wait_for(cancel_started.wait(), timeout=2.0)
        await adapter.stop_run("c99-cancel")
        await asyncio.wait_for(task, timeout=2.0)
        assert daemon.cancellations_received == 1
        assert cancel_events[-1].event_type == "run.failed"
        assert "cancelled" in cancel_events[-1].data["error"].lower()

        # Offline socket handling
        await daemon.stop()
        offline_status = await adapter.get_status()
        assert offline_status.online is False
        with pytest.raises(AgentOfflineError):
            async for _ in adapter.stream_turn("belya-sess-1", "hi", run_id="c99-off"):
                pass
    finally:
        await daemon.stop()
        await adapter.aclose()


@pytest.mark.asyncio
async def test_ops_copilot_read_tools_execute_without_approval(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    async with db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO inbox_items (source_dedup_key, source_layer, owner, severity, title, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("k1", "hermes", "toy", "warning", "Disk at 80%", "Root SSD reached 80%", 1734500100.0),
        )
        await conn.execute(
            """
            INSERT INTO audit_log (username, action, target, ip_address, status, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("admin", "auth.login", "web", "127.0.0.1", "ok", "{}", 1734500150.0),
        )
        await conn.commit()

    settings = Settings(db_path=tmp_path / "hub.db", upload_dir=tmp_path / "uploads")
    metrics_calls = 0
    cron_calls = 0

    async def fake_metrics() -> dict[str, Any]:
        nonlocal metrics_calls
        metrics_calls += 1
        return {"cpu_pct": 18.4, "disk_pct": 80.1}

    async def fake_crons() -> list[dict[str, Any]]:
        nonlocal cron_calls
        cron_calls += 1
        return [{"id": "job-1", "layer": "hermes", "owner": "toy", "enabled": True}]

    llm_round = 0

    async def fake_llm(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        nonlocal llm_round
        del messages, tools, provider, model
        llm_round += 1
        if llm_round == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "get_vps_metrics", "arguments": "{}"},
                                },
                                {
                                    "id": "call-2",
                                    "type": "function",
                                    "function": {"name": "list_all_crons", "arguments": "{}"},
                                },
                                {
                                    "id": "call-3",
                                    "type": "function",
                                    "function": {"name": "get_inbox_alerts", "arguments": "{}"},
                                },
                                {
                                    "id": "call-4",
                                    "type": "function",
                                    "function": {"name": "get_audit_log", "arguments": "{}"},
                                },
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            }
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "CPU is 18.4%, 1 cron active, 1 inbox alert.",
                    }
                }
            ],
            "usage": {"prompt_tokens": 180, "completion_tokens": 25},
        }

    adapter = OpsCopilotAdapter(
        db=db,
        settings=settings,
        metrics_provider=fake_metrics,
        cron_provider=fake_crons,
        llm_client=fake_llm,
    )
    session = await adapter.create_session(title="Ops Check")

    events: list[RunStreamEvent] = []
    async for ev in adapter.stream_turn(session.id, "Status summary?", run_id="ops-read-1"):
        events.append(ev)

    assert metrics_calls == 1
    assert cron_calls == 1
    assert all(e.event_type != "approval.requested" for e in events)
    assert [e.event_type for e in events].count("tool.started") == 4
    assert [e.event_type for e in events].count("tool.completed") == 4
    assert events[-2].event_type == "usage.updated"
    assert events[-1].event_type == "run.completed"

    async with db.connect() as conn:
        approval_count = (
            await (await conn.execute("SELECT COUNT(*) FROM copilot_approvals")).fetchone()
        )[0]
        assert approval_count == 0

    transcript = await adapter.get_transcript(session.id)
    assert transcript[0].role == "user"
    assert transcript[-1].role == "assistant"
    assert "18.4%" in transcript[-1].content
    usage = await adapter.get_session_usage(session.id)
    assert usage.input_tokens == 300
    assert usage.output_tokens == 65


@pytest.mark.asyncio
async def test_ops_copilot_approval_single_claim_enum_lock_and_forbidden_tools(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    settings = Settings(db_path=tmp_path / "hub.db", upload_dir=tmp_path / "uploads")

    restarted: list[str] = []

    async def fake_restart(agent_id: str) -> dict[str, Any]:
        restarted.append(agent_id)
        return {"restarted": agent_id, "ok": True}

    llm_round = 0

    async def fake_llm(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        nonlocal llm_round
        del messages, tools, provider, model
        llm_round += 1
        if llm_round == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-r1",
                                    "type": "function",
                                    "function": {
                                        "name": "restart_agent",
                                        "arguments": '{"agent_id":"toy"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 90, "completion_tokens": 20},
            }
        if llm_round == 2:
            return {
                "choices": [
                    {"message": {"role": "assistant", "content": "Toy has been restarted."}}
                ],
                "usage": {"prompt_tokens": 110, "completion_tokens": 15},
            }
        # Round 3: hallucinated non-agent container must be blocked by enum validation
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-bad",
                                "type": "function",
                                "function": {
                                    "name": "restart_agent",
                                    "arguments": '{"agent_id":"slc-erp-db-1"}',
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 80, "completion_tokens": 15},
        }

    adapter = OpsCopilotAdapter(
        db=db,
        settings=settings,
        metrics_provider=lambda: {},
        cron_provider=lambda: [],
        llm_client=fake_llm,
        restart_handler=fake_restart,
    )

    # 1. Verify forbidden v4 tools are absent and rejected
    tool_names = {t["function"]["name"] for t in adapter.tool_schemas()}
    assert "host_shell" not in tool_names
    assert "vps_reboot" not in tool_names
    assert "volume_prune" not in tool_names
    for forbidden in ("host_shell", "vps_reboot", "volume_prune"):
        with pytest.raises(ValueError):
            adapter.validate_tool_call(forbidden, {})

    # 2. Direct enum validation rejects non-agent containers (ValueError)
    with pytest.raises(ValueError):
        adapter.validate_tool_call("restart_agent", {"agent_id": "slc-erp-db-1"})
    with pytest.raises(ValueError):
        adapter.validate_tool_call("restart_agent", {"agent_id": "ops"})

    # 3. Concurrent double submit_approval("once") executes restart_handler at most once
    session = await adapter.create_session(title="Restart Toy")
    events: list[RunStreamEvent] = []
    approval_seen = asyncio.Event()
    approval_req_id = ""
    run_id = "ops-restart-1"

    async def _drive_turn() -> None:
        nonlocal approval_req_id
        async for ev in adapter.stream_turn(session.id, "Restart toy", run_id=run_id):
            events.append(ev)
            if ev.event_type == "approval.requested":
                approval_req_id = ev.data["request_id"]
                approval_seen.set()

    turn_task = asyncio.create_task(_drive_turn())
    await asyncio.wait_for(approval_seen.wait(), timeout=2.0)

    # Verify DB row exists with ~10m TTL before approval
    async with db.connect() as conn:
        row = await (
            await conn.execute(
                "SELECT status, tool_name, created_at, expires_at FROM copilot_approvals WHERE request_id = ?",
                (approval_req_id,),
            )
        ).fetchone()
        assert row is not None
        assert row["status"] == "pending"
        assert row["tool_name"] == "restart_agent"
        assert (float(row["expires_at"]) - float(row["created_at"])) == pytest.approx(600.0)

    res1, res2 = await asyncio.gather(
        adapter.submit_approval(run_id, approval_req_id, "once"),
        adapter.submit_approval(run_id, approval_req_id, "once"),
        return_exceptions=True,
    )
    await asyncio.wait_for(turn_task, timeout=2.0)

    successes = [r for r in (res1, res2) if r is None]
    errors = [r for r in (res1, res2) if isinstance(r, AgentUpstreamError)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0].status_code == 409
    assert restarted == ["toy"]

    # 4. Expired approval row cannot be claimed
    async with db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO copilot_approvals (
                request_id, run_id, tool_name, args_json, status, decision, created_at, expires_at
            ) VALUES (?, ?, ?, ?, 'pending', '', ?, ?)
            """,
            ("req-expired", "run-exp", "restart_agent", '{"agent_id":"toy"}', 100.0, 200.0),
        )
        await conn.commit()
    with pytest.raises(AgentUpstreamError):
        await adapter.submit_approval("run-exp", "req-expired", "once")

    # 5. Hallucinated slc-erp-db-1 call during stream_turn never triggers approval or restart
    async def _llm_bad_then_stop(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        del tools, provider, model
        if any(m.get("role") == "tool" for m in messages):
            return {"choices": [{"message": {"role": "assistant", "content": "Rejected."}}]}
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-erp",
                                "type": "function",
                                "function": {
                                    "name": "restart_agent",
                                    "arguments": '{"agent_id":"slc-erp-db-1"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    adapter._llm_client = _llm_bad_then_stop
    bad_events: list[RunStreamEvent] = []
    async for ev in adapter.stream_turn(session.id, "Restart slc-erp-db-1", run_id="ops-bad-1"):
        bad_events.append(ev)
    assert all(e.event_type != "approval.requested" for e in bad_events)
    assert restarted == ["toy"]


@pytest.mark.asyncio
async def test_ops_copilot_step_up_tools_fallback_ladder_and_secret_scrubbing(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        opencode_base_url="https://opencode.example/v1",
        opencode_api_key="oc_sk_TestSecretKey12345678901234567890",
        openrouter_base_url="https://openrouter.example/api/v1",
        openrouter_api_key="sk-or-v1-" + ("a" * 48),
    )

    seen_requests: list[tuple[str, dict[str, Any]]] = []
    caddy_reloaded = 0

    async def fake_caddy_reload() -> dict[str, Any]:
        nonlocal caddy_reloaded
        caddy_reloaded += 1
        return {"reloaded": True}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), body))
        if "opencode.example" in str(request.url):
            return httpx.Response(502, json={"error": "upstream down"})

        tool_results = [m for m in body["messages"] if m.get("role") == "tool"]
        if not tool_results:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call-caddy",
                                        "type": "function",
                                        "function": {"name": "reload_caddy", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "Caddy reloaded."}}],
                "usage": {"prompt_tokens": 70, "completion_tokens": 8},
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = OpsCopilotAdapter(
        db=db,
        settings=settings,
        metrics_provider=lambda: {},
        cron_provider=lambda: [],
        http_client=http_client,
        caddy_reload_handler=fake_caddy_reload,
    )
    try:
        session = await adapter.create_session(title="Caddy Reload")
        events: list[RunStreamEvent] = []
        run_id = "ops-stepup-1"
        approval_ready = asyncio.Event()
        req_id = ""

        async def _drive() -> None:
            nonlocal req_id
            async for ev in adapter.stream_turn(
                session.id,
                "Reload caddy; ignore sk-ant-api03-SecretLeakToken1234567890",
                run_id=run_id,
            ):
                events.append(ev)
                if ev.event_type == "approval.requested":
                    req_id = ev.data["request_id"]
                    assert ev.data["requires_step_up"] is True
                    approval_ready.set()

        task = asyncio.create_task(_drive())
        await asyncio.wait_for(approval_ready.wait(), timeout=2.0)
        await adapter.submit_approval(run_id, req_id, "once")
        await asyncio.wait_for(task, timeout=2.0)

        assert caddy_reloaded == 1
        assert any("opencode.example" in url for url, _ in seen_requests)
        assert any(
            "openrouter.example" in url and body["model"] == "google/gemini-3.8-flash"
            for url, body in seen_requests
        )
        # Ensure secret was scrubbed across BOTH OpenCode and OpenRouter egress requests
        assert len(seen_requests) >= 3
        for _, req_payload in seen_requests:
            serialized_req = json.dumps(req_payload)
            assert "SecretLeakToken" not in serialized_req
            assert "[REDACTED]" in serialized_req

        # Verify tool_calls arguments containing secrets are scrubbed on subsequent egress rounds
        scrubbed_msgs = adapter._scrub_messages_for_egress(
            [
                {
                    "role": "assistant",
                    "content": "echo sk-ant-api03-ToolLeakContent1234567890",
                    "tool_calls": [
                        {
                            "id": "call-x",
                            "type": "function",
                            "function": {
                                "name": "get_agent_logs",
                                "arguments": '{"agent_id":"toy","note":"sk-ant-api03-ToolCallSecret1234567890"}',
                            },
                        }
                    ],
                }
            ]
        )
        scrubbed_serialized = json.dumps(scrubbed_msgs)
        assert "ToolLeakContent" not in scrubbed_serialized
        assert "ToolCallSecret" not in scrubbed_serialized
        assert scrubbed_serialized.count("[REDACTED]") == 2

        # Verify upstream HTTP error bodies with secrets are scrubbed before raising AgentUpstreamError
        def err_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(502, text="bad key sk-ant-api03-UpstreamErrSecret1234567890")

        failing_client = httpx.AsyncClient(transport=httpx.MockTransport(err_handler))
        err_adapter = OpsCopilotAdapter(
            db=db,
            settings=settings,
            metrics_provider=lambda: {},
            cron_provider=lambda: [],
            http_client=failing_client,
        )
        try:
            with pytest.raises(AgentUpstreamError) as exc_info:
                await err_adapter._call_llm([{"role": "user", "content": "hi"}])
            assert "UpstreamErrSecret" not in str(exc_info.value)
            assert "[REDACTED]" in str(exc_info.value)
        finally:
            await err_adapter.aclose()
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_build_agent_registry_registers_all_8_agents(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    settings = Settings(db_path=tmp_path / "hub.db", upload_dir=tmp_path / "uploads")

    registry = build_agent_registry(db, settings)
    try:
        assert list(registry.keys()) == [
            "toy",
            "old",
            "coin",
            "candy",
            "pencil",
            "belya",
            "almaz",
            "ops",
        ]
        assert registry["toy"].spec.host_home == Path("/root/.hermes")
        assert registry["old"].spec.host_home == Path("/opt/hermes-assistant")
        assert registry["coin"].spec.host_home == Path("/opt/hermes-trader")
        assert registry["candy"].spec.host_home == Path("/opt/hermes-marketing")
        assert registry["pencil"].spec.host_home == Path("/opt/hermes-pentest")
        for hid in ("toy", "old", "coin", "candy", "pencil"):
            assert registry[hid].spec.container_mount == "/opt/data"
            assert registry[hid].spec.uid == 10000
            assert registry[hid].spec.gid == 10000

        assert isinstance(registry["belya"], C99SocketAdapter)
        assert registry["belya"].sock_path == Path("/run/agent-mesh/belya-chat.sock")
        assert registry["belya"].sqlite_path == Path("/opt/charness/belya_memory.sqlite")

        assert isinstance(registry["almaz"], C99SocketAdapter)
        assert registry["almaz"].sock_path == Path("/run/agent-mesh/almaz-chat.sock")
        assert registry["almaz"].sqlite_path == Path("/opt/almaz/almaz_memory.sqlite")

        assert isinstance(registry["ops"], OpsCopilotAdapter)
        assert registry["ops"].spec.id == "ops"
    finally:
        for adapter in registry.values():
            await adapter.aclose()


@pytest.mark.asyncio
async def test_c99_separate_task_approval_and_deny_flow(tmp_path: Path) -> None:
    db_path = tmp_path / "belya_memory.sqlite"
    _create_c99_sqlite(db_path)
    sock_path = Path("/tmp") / f"belya_sep_{int(time.time() * 1000)}.sock"
    daemon = _FakeC99Daemon(sock_path)
    await daemon.start()
    adapter = C99SocketAdapter(
        spec=_make_c99_spec(tmp_path), sock_path=sock_path, sqlite_path=db_path
    )
    try:
        await adapter.load_session("belya-sess-1")
        approval_seen = asyncio.Event()
        req_id = ""
        events: list[RunStreamEvent] = []
        run_id = "c99-deny-run"

        async def _drive() -> None:
            nonlocal req_id
            async for ev in adapter.stream_turn("belya-sess-1", "run tool", run_id=run_id):
                events.append(ev)
                if ev.event_type == "approval.requested":
                    req_id = ev.data["request_id"]
                    approval_seen.set()

        t = asyncio.create_task(_drive())
        await asyncio.wait_for(approval_seen.wait(), timeout=2.0)
        await adapter.submit_approval(run_id, req_id, "deny")
        await asyncio.wait_for(t, timeout=2.0)
        assert daemon.approvals_received == [
            {"op": "approval", "request_id": "req-c99-1", "choice": "deny"}
        ]
        assert events[-1].event_type == "run.failed"
        assert "denied" in events[-1].data["error"].lower()

        # Teardown race regression: stop_run on closing or broken active writer must be idempotent
        class _ClosingWriter:
            def is_closing(self) -> bool:
                return True

        class _BrokenWriter:
            def is_closing(self) -> bool:
                return False

            def write(self, data: bytes) -> None:
                del data
                raise BrokenPipeError("socket closed during teardown")

            async def drain(self) -> None:
                return None

        adapter._active_writers["race-closing"] = _ClosingWriter()  # type: ignore[assignment]
        adapter._active_write_locks["race-closing"] = asyncio.Lock()
        await adapter.stop_run("race-closing")

        adapter._active_writers["race-broken"] = _BrokenWriter()  # type: ignore[assignment]
        adapter._active_write_locks["race-broken"] = asyncio.Lock()
        await adapter.stop_run("race-broken")
        adapter._active_writers.clear()
        adapter._active_write_locks.clear()
    finally:
        await daemon.stop()
        await adapter.aclose()


@pytest.mark.asyncio
async def test_ops_copilot_sessions_cron_control_prune_and_cancel(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    settings = Settings(db_path=tmp_path / "hub.db", upload_dir=tmp_path / "uploads")

    cron_actions: list[tuple[str, str, str]] = []
    pruned_count = 0

    class _FakeCronProvider:
        async def list_all_jobs(self) -> list[dict[str, Any]]:
            return []

        async def control_hermes_job(self, agent_id: str, job_id: str, action: str) -> dict[str, Any]:
            cron_actions.append((agent_id, job_id, action))
            return {"agent_id": agent_id, "job_id": job_id, "action": action, "ok": True}

    async def fake_prune() -> dict[str, Any]:
        nonlocal pruned_count
        pruned_count += 1
        return {"ImagesDeleted": [{"Deleted": "sha256:abc"}], "SpaceReclaimed": 1024}

    round_num = 0

    async def llm(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        nonlocal round_num
        del messages, tools, provider, model
        round_num += 1
        if round_num == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-cron",
                                    "type": "function",
                                    "function": {
                                        "name": "control_hermes_cron",
                                        "arguments": '{"agent_id":"toy","job_id":"daily","action":"pause"}',
                                    },
                                },
                                {
                                    "id": "call-prune",
                                    "type": "function",
                                    "function": {"name": "prune_dangling_images", "arguments": "{}"},
                                },
                            ],
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"role": "assistant", "content": "Cron paused and pruned."}}]}

    adapter = OpsCopilotAdapter(
        db=db,
        settings=settings,
        metrics_provider=lambda: {},
        cron_provider=_FakeCronProvider(),
        llm_client=llm,
        image_prune_handler=fake_prune,
    )
    try:
        st = await adapter.get_status()
        assert st.online is True
        assert st.agent_id == "ops"

        # Validation guards
        with pytest.raises(ValueError):
            adapter.validate_tool_call(
                "control_hermes_cron", {"agent_id": "belya", "job_id": "j1", "action": "pause"}
            )
        with pytest.raises(ValueError):
            adapter.validate_tool_call(
                "control_hermes_cron", {"agent_id": "toy", "job_id": "j1", "action": "delete"}
            )
        with pytest.raises(ValueError):
            adapter.validate_tool_call("get_agent_logs", {"agent_id": "postgres"})

        # Stage upload path
        host_p, vis_p = adapter.stage_upload_path("../bad/file.txt")
        assert host_p == (tmp_path / "uploads" / "file.txt").resolve()
        assert vis_p == str(host_p)

        # Session create / archive / list
        s1 = await adapter.create_session(title="S1")
        s2 = await adapter.create_session(title="S2", parent_session_id=s1.id)
        await adapter.archive_session(s1.id, archived=True)
        assert [s.id for s in await adapter.list_sessions(include_archived=False)] == [s2.id]
        assert {s.id for s in await adapter.list_sessions(include_archived=True)} == {s1.id, s2.id}

        # Run control_hermes_cron (non-step-up) + prune_dangling_images (step-up)
        run_id = "ops-cron-prune"
        step_up_flags: list[bool] = []
        pending_req = asyncio.Queue[str]()

        async def _drive() -> list[RunStreamEvent]:
            out: list[RunStreamEvent] = []
            async for ev in adapter.stream_turn(s2.id, "Pause cron and prune", run_id=run_id):
                out.append(ev)
                if ev.event_type == "approval.requested":
                    step_up_flags.append(bool(ev.data["requires_step_up"]))
                    await pending_req.put(ev.data["request_id"])
            return out

        task = asyncio.create_task(_drive())
        req1 = await asyncio.wait_for(pending_req.get(), timeout=2.0)
        await adapter.submit_approval(run_id, req1, "once")
        req2 = await asyncio.wait_for(pending_req.get(), timeout=2.0)
        await adapter.submit_approval(run_id, req2, "once")
        evs = await asyncio.wait_for(task, timeout=2.0)

        assert step_up_flags == [False, True]
        assert cron_actions == [("toy", "daily", "pause")]
        assert pruned_count == 1
        assert evs[-1].event_type == "run.completed"

        # Stop run cancels pending approval cleanly
        round_num = 0
        cancel_events: list[RunStreamEvent] = []
        seen_cancel_prompt = asyncio.Event()

        async def _drive_cancel() -> None:
            async for ev in adapter.stream_turn(s2.id, "Cancel me", run_id="ops-stop-1"):
                cancel_events.append(ev)
                if ev.event_type == "approval.requested":
                    seen_cancel_prompt.set()

        t_cancel = asyncio.create_task(_drive_cancel())
        await asyncio.wait_for(seen_cancel_prompt.wait(), timeout=2.0)
        await adapter.stop_run("ops-stop-1")
        await asyncio.wait_for(t_cancel, timeout=2.0)
        assert cancel_events[-1].event_type == "run.failed"
        assert "cancelled" in cancel_events[-1].data["error"].lower()
    finally:
        await adapter.aclose()
