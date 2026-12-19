from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp import web

from app.adapters.base import (
    AgentAdapter,
    AgentOfflineError,
    AgentSpec,
    AgentUpstreamError,
    AttachmentRef,
    RunStreamEvent,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
)
from app.adapters.hermes import HermesAdapter, NetnsLoopbackDialer, load_hermes_api_key


def _create_state_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                title TEXT,
                model TEXT,
                parent_session_id TEXT,
                started_at REAL,
                last_activity_at REAL,
                message_count INTEGER DEFAULT 0,
                tool_call_count INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_write_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                estimated_cost_usd REAL DEFAULT 0.0,
                actual_cost_usd REAL DEFAULT 0.0,
                archived INTEGER DEFAULT 0
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                tool_call_id TEXT,
                tool_calls TEXT,
                tool_name TEXT,
                timestamp REAL NOT NULL,
                token_count INTEGER DEFAULT 0,
                reasoning TEXT,
                active INTEGER DEFAULT 1
            );
            """
        )
        conn.execute(
            """
            INSERT INTO sessions (
                id, title, model, parent_session_id, started_at, last_activity_at,
                message_count, tool_call_count, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, reasoning_tokens,
                estimated_cost_usd, actual_cost_usd, archived
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sess-1",
                "VPS Audit",
                "claude-opus-4-6",
                "sess-0",
                1734500000.0,
                1734500120.5,
                3,
                1,
                4200,
                850,
                19500,
                600,
                320,
                0.0475,
                0.0470,
                0,
            ),
        )
        conn.execute(
            """
            INSERT INTO sessions (
                id, title, model, parent_session_id, started_at, last_activity_at,
                message_count, tool_call_count, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, reasoning_tokens,
                estimated_cost_usd, actual_cost_usd, archived
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sess-old",
                "Archived Run",
                "claude-opus-4-6",
                None,
                1734400000.0,
                1734400050.0,
                1,
                0,
                100,
                20,
                0,
                0,
                0,
                0.001,
                0.001,
                1,
            ),
        )
        # Insert out-of-order + inactive messages to verify active=1 filter and ordering.
        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, tool_name, timestamp, token_count, active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("sess-1", "assistant", "Done checking Caddy.", None, 1734500030.0, 22, 1),
        )
        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, tool_name, timestamp, token_count, active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("sess-1", "user", "Check Caddy status", None, 1734500010.0, 12, 1),
        )
        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, tool_name, timestamp, token_count, active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("sess-1", "tool", "caddy active", "bash", 1734500020.0, 18, 1),
        )
        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, tool_name, timestamp, token_count, active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("sess-1", "user", "Compacted stale turn", None, 1734500005.0, 999, 0),
        )
        conn.commit()
    finally:
        conn.close()


class _MockHermesServer:
    def __init__(self, expected_key: str = "test-hermes-key") -> None:
        self.expected_key = expected_key
        self.requests: list[dict[str, Any]] = []
        self.sessions: dict[str, dict[str, Any]] = {
            "sess-1": {
                "id": "sess-1",
                "title": "VPS Audit",
                "parent_session_id": "sess-0",
                "updated_at": 1734500120.5,
                "message_count": 3,
                "archived": False,
            },
            "sess-old": {
                "id": "sess-old",
                "title": "Archived Run",
                "parent_session_id": None,
                "updated_at": 1734400050.0,
                "message_count": 1,
                "archived": True,
            },
        }
        self.jobs: list[dict[str, Any]] = [
            {"id": "job-daily", "name": "Daily Audit", "enabled": True, "schedule": "0 8 * * *"}
        ]
        self.approvals: list[dict[str, Any]] = []
        self.stops: list[str] = []
        self.runner: web.AppRunner | None = None
        self.port: int = 0

    def _check_auth(self, request: web.Request) -> None:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {self.expected_key}":
            raise web.HTTPUnauthorized(text="missing or invalid bearer token")

    async def start(self) -> int:
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/api/sessions", self._handle_list_sessions)
        app.router.add_post("/api/sessions", self._handle_create_session)
        app.router.add_patch("/api/sessions/{session_id}", self._handle_patch_session)
        app.router.add_post("/v1/runs", self._handle_start_run)
        app.router.add_get("/v1/runs/{run_id}/events", self._handle_run_events)
        app.router.add_post("/v1/runs/{run_id}/approval", self._handle_approval)
        app.router.add_post("/v1/runs/{run_id}/stop", self._handle_stop)
        app.router.add_get("/api/jobs", self._handle_list_jobs)
        app.router.add_post("/api/jobs/{job_id}/{action}", self._handle_job_action)

        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = int(site._server.sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    async def _handle_health(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        return web.json_response({"status": "ok", "model": "claude-opus-4-6", "version": "0.21.6"})

    async def _handle_list_sessions(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        return web.json_response({"sessions": list(self.sessions.values())})

    async def _handle_create_session(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        body = await request.json()
        sid = f"sess-{len(self.sessions) + 1}"
        sess = {
            "id": sid,
            "title": body.get("title", ""),
            "parent_session_id": body.get("parent_session_id"),
            "updated_at": 1734500200.0,
            "message_count": 0,
            "archived": False,
        }
        self.sessions[sid] = sess
        return web.json_response(sess, status=201)

    async def _handle_patch_session(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        sid = request.match_info["session_id"]
        body = await request.json()
        if sid not in self.sessions:
            raise web.HTTPNotFound()
        self.sessions[sid].update(body)
        return web.json_response(self.sessions[sid])

    async def _handle_start_run(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        body = await request.json()
        self.requests.append(
            {
                "path": "/v1/runs",
                "idempotency_key": request.headers.get("Idempotency-Key"),
                "session_header": request.headers.get("X-Hermes-Session-Id"),
                "body": body,
            }
        )
        return web.json_response({"run_id": "upstream-run-42"}, status=202)

    async def _handle_run_events(self, request: web.Request) -> web.StreamResponse:
        self._check_auth(request)
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
        )
        await resp.prepare(request)
        chunks = [
            b": keepalive\n\n",
            b'event: thinking.delta\ndata: {"delta": "Inspecting PDF..."}\n\n',
            b'event: tool.started\ndata: {"tool": "read_file", "call_id": "c1"}\n\n',
            b'event: tool.completed\ndata: {"tool": "read_file", "call_id": "c1", "ok": true}\n\n',
            b'event: approval.requested\ndata: {"request_id": "req-9", "tool": "bash", "command": "rm -rf /tmp/x"}\n\n',
            b'event: text.delta\ndata: {"delta": "Report summary "}\n\n',
            b'event: text.delta\ndata: {"delta": "complete."}\n\n',
            b'event: usage.updated\ndata: {"input_tokens": 500, "output_tokens": 80, "cached_tokens": 200}\n\n',
            b'event: run.completed\ndata: {"status": "completed"}\n\n',
        ]
        for chunk in chunks:
            await resp.write(chunk)
        await resp.write_eof()
        return resp

    async def _handle_approval(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        run_id = request.match_info["run_id"]
        body = await request.json()
        self.approvals.append({"run_id": run_id, **body})
        return web.json_response({"ok": True})

    async def _handle_stop(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        run_id = request.match_info["run_id"]
        self.stops.append(run_id)
        return web.json_response({"ok": True})

    async def _handle_list_jobs(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        return web.json_response({"jobs": self.jobs})

    async def _handle_job_action(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        job_id = request.match_info["job_id"]
        action = request.match_info["action"]
        if action not in {"pause", "resume", "run"}:
            raise web.HTTPBadRequest()
        return web.json_response({"job_id": job_id, "action": action, "ok": True})


def _make_spec(host_home: Path) -> AgentSpec:
    return AgentSpec(
        id="toy",
        name="Toy",
        role="Main VPS Ops",
        runtime_type="hermes",
        host_home=host_home,
        container_mount="/opt/data",
        uid=10000,
        gid=10000,
        context_limit=128_000,
    )


def _write_env(host_home: Path, key: str = "test-hermes-key") -> None:
    (host_home / ".env").write_text(
        f"# Hermes API config\nexport API_SERVER_KEY='{key}'\nOTHER_VAR=ignored\n",
        encoding="utf-8",
    )


def _connect_local(port: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
    sock.setblocking(False)
    return sock


@pytest.mark.asyncio
async def test_hermes_state_db_usage_and_transcript(tmp_path: Path) -> None:
    _create_state_db(tmp_path / "state.db")
    _write_env(tmp_path)
    spec = _make_spec(tmp_path)
    adapter = HermesAdapter(spec=spec, pid_resolver=lambda _name: 2222)
    assert isinstance(adapter, AgentAdapter)

    try:
        usage = await adapter.get_session_usage("sess-1")
        assert isinstance(usage, TokenUsage)
        assert usage.input_tokens == 4200
        assert usage.output_tokens == 850
        assert usage.cached_tokens == 19500
        assert usage.cache_read_tokens == 19500
        assert usage.reasoning_tokens == 320
        assert usage.estimated_cost_usd == pytest.approx(0.0475)
        assert usage.context_limit == 128_000

        turns = await adapter.get_transcript("sess-1")
        assert [t.role for t in turns] == ["user", "tool", "assistant"]
        assert [t.content for t in turns] == [
            "Check Caddy status",
            "caddy active",
            "Done checking Caddy.",
        ]
        assert turns[1].tool_name == "bash"
        assert turns[1].token_count == 18
        assert all(isinstance(t, TranscriptTurn) for t in turns)
    finally:
        await adapter.aclose()


def test_hermes_stage_upload_path_and_traversal_defense(tmp_path: Path) -> None:
    spec = _make_spec(tmp_path)
    adapter = HermesAdapter(spec=spec, pid_resolver=lambda _name: 2222)

    host_path, container_path = adapter.stage_upload_path("report.pdf")
    assert host_path == (tmp_path / "cache" / "web_uploads" / "report.pdf").resolve()
    assert container_path == "/opt/data/cache/web_uploads/report.pdf"

    trav_host, trav_container = adapter.stage_upload_path("../../.ssh/authorized_keys")
    assert trav_host.parent == (tmp_path / "cache" / "web_uploads").resolve()
    assert trav_host.name == "authorized_keys"
    assert trav_container == "/opt/data/cache/web_uploads/authorized_keys"

    win_host, win_container = adapter.stage_upload_path("..\\..\\etc\\passwd")
    assert win_host.parent == (tmp_path / "cache" / "web_uploads").resolve()
    assert win_host.name == "passwd"
    assert win_container == "/opt/data/cache/web_uploads/passwd"

    with pytest.raises(ValueError):
        adapter.stage_upload_path("..")


@pytest.mark.asyncio
async def test_hermes_adapter_refreshes_stale_pid_on_restart(tmp_path: Path) -> None:
    _create_state_db(tmp_path / "state.db")
    _write_env(tmp_path)
    server_one = _MockHermesServer()
    port_one = await server_one.start()
    server_two = _MockHermesServer()
    port_two: int = 0

    pids = [1111, 2222, 3333, 0, 0]
    resolved_calls: list[str] = []
    dialed_pids: list[int] = []

    def pid_resolver(name: str) -> int:
        resolved_calls.append(name)
        return pids.pop(0) if pids else 0

    def dialer(pid: int, port: int) -> socket.socket:
        dialed_pids.append(pid)
        assert port == 8642
        if pid == 1111:
            raise ConnectionRefusedError("stale container pid 1111")
        if pid == 2222:
            return _connect_local(port_one)
        if pid == 3333:
            if port_two == 0:
                raise FileNotFoundError("/proc/3333/ns/net")
            return _connect_local(port_two)
        raise AssertionError(f"unexpected dial for pid {pid}")

    adapter = HermesAdapter(spec=_make_spec(tmp_path), pid_resolver=pid_resolver, dialer=dialer)
    try:
        # 1) First dial hits stale PID 1111 -> ConnectionRefusedError -> refreshes to 2222 -> succeeds
        sessions = await adapter.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].id == "sess-1"
        assert sessions[0].usage.cached_tokens == 19500
        assert dialed_pids == [1111, 2222]
        assert len(resolved_calls) == 2

        # 2) Subsequent call uses cached PID 2222 without re-querying pid_resolver
        status = await adapter.get_status()
        assert status.online is True
        assert status.pid == 2222
        assert status.model == "claude-opus-4-6"
        assert len(resolved_calls) == 2

        # 3) Container restarts: old container PID 2222 stops, new container PID 3333 starts
        await server_one.stop()
        port_two = await server_two.start()
        restarted_sessions = await adapter.list_sessions()
        assert len(restarted_sessions) == 1
        assert restarted_sessions[0].id == "sess-1"
        assert len(resolved_calls) == 3

        # 4) Container stops permanently -> pid_resolver returns 0 -> AgentOfflineError
        await server_two.stop()
        with pytest.raises(AgentOfflineError):
            await adapter.list_sessions()

        # 5) get_status reports offline cleanly instead of raising
        offline_status = await adapter.get_status()
        assert offline_status.online is False
        assert offline_status.pid is None
    finally:
        await adapter.aclose()
        await server_one.stop()
        await server_two.stop()


@pytest.mark.asyncio
async def test_hermes_concurrent_stale_pid_refresh_queries_once(tmp_path: Path) -> None:
    _create_state_db(tmp_path / "state.db")
    _write_env(tmp_path)
    server = _MockHermesServer()
    mock_port = await server.start()

    lock = threading.Lock()
    resolve_count = 0

    def pid_resolver(_name: str) -> int:
        nonlocal resolve_count
        with lock:
            resolve_count += 1
            return 1111 if resolve_count == 1 else 2222

    def dialer(pid: int, _port: int) -> socket.socket:
        if pid == 1111:
            raise ConnectionRefusedError("stale pid 1111")
        return _connect_local(mock_port)

    adapter = HermesAdapter(spec=_make_spec(tmp_path), pid_resolver=pid_resolver, dialer=dialer)
    try:
        results = await asyncio.gather(*(adapter.list_sessions() for _ in range(5)))
        assert all(len(r) == 1 and r[0].id == "sess-1" for r in results)
        # 1st resolve returned 1111, 2nd resolve refreshed to 2222; concurrent callers reused 2222
        assert resolve_count == 2
    finally:
        await adapter.aclose()
        await server.stop()


@pytest.mark.asyncio
async def test_hermes_sse_multiline_aliases_upstream_error_and_missing_db(tmp_path: Path) -> None:
    _write_env(tmp_path, key="secret-key")
    spec = _make_spec(tmp_path)

    app = web.Application()

    async def start_run(_req: web.Request) -> web.Response:
        return web.json_response({"id": "run-alias-1"}, status=200)

    async def stream_events(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'event: message\ndata: {"type": "reasoning.delta", "delta": "hmm"}\n\n')
        await resp.write(b'event: message.delta\ndata: {"delta":\ndata:  "hi"}\n\n')
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    async def fail_archive(_req: web.Request) -> web.Response:
        raise web.HTTPNotFound(text="session not found")

    app.router.add_post("/v1/runs", start_run)
    app.router.add_get("/v1/runs/{run_id}/events", stream_events)
    app.router.add_patch("/api/sessions/{session_id}", fail_archive)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = int(site._server.sockets[0].getsockname()[1])

    adapter = HermesAdapter(
        spec=spec,
        pid_resolver=lambda _name: 2222,
        dialer=lambda _pid, _port: _connect_local(port),
    )
    try:
        # Missing state.db returns empty transcript and zero TokenUsage cleanly
        assert await adapter.get_transcript("missing") == []
        empty_usage = await adapter.get_session_usage("missing")
        assert empty_usage.context_tokens == 0
        assert empty_usage.context_limit == 128_000

        events = [ev async for ev in adapter.stream_turn("s1", "hello")]
        assert [e.event_type for e in events] == ["thinking.delta", "text.delta", "run.completed"]
        assert events[0].data["delta"] == "hmm"
        assert events[1].data["delta"] == "hi"

        with pytest.raises(AgentUpstreamError) as exc_info:
            await adapter.archive_session("does-not-exist")
        assert exc_info.value.status_code == 404
    finally:
        await adapter.aclose()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_hermes_sessions_runs_sse_approval_stop_and_jobs(tmp_path: Path) -> None:
    _create_state_db(tmp_path / "state.db")
    _write_env(tmp_path)
    server = _MockHermesServer()
    mock_port = await server.start()

    adapter = HermesAdapter(
        spec=_make_spec(tmp_path),
        pid_resolver=lambda _name: 2222,
        dialer=lambda _pid, _port: _connect_local(mock_port),
    )
    try:
        all_sessions = await adapter.list_sessions(include_archived=True)
        assert {s.id for s in all_sessions} == {"sess-1", "sess-old"}
        assert all(isinstance(s, SessionSummary) for s in all_sessions)

        created = await adapter.create_session(title="Handoff Next", parent_session_id="sess-1")
        assert created.parent_session_id == "sess-1"
        assert created.title == "Handoff Next"

        await adapter.archive_session("sess-1")
        assert server.sessions["sess-1"]["archived"] is True

        att = AttachmentRef(
            upload_id="u1",
            kind="image",
            filename="screen.png",
            mime_type="image/png",
            agent_visible_path="/opt/data/cache/web_uploads/screen.png",
            extracted_text="error 502",
            image_data_urls=["data:image/png;base64,AAAA"],
        )
        events: list[RunStreamEvent] = [
            ev
            async for ev in adapter.stream_turn(
                "sess-1",
                "Inspect this error",
                attachments=[att],
                run_id="hub-run-1",
            )
        ]
        assert [e.event_type for e in events] == [
            "thinking.delta",
            "tool.started",
            "tool.completed",
            "approval.requested",
            "text.delta",
            "text.delta",
            "usage.updated",
            "run.completed",
        ]
        assert len(server.requests) == 1
        req = server.requests[0]
        assert req["idempotency_key"] == "hub-run-1"
        assert req["session_header"] == "sess-1"
        content = req["body"]["input"][0]["content"]
        assert isinstance(content, list)
        assert content[0]["type"] == "text"
        assert "/opt/data/cache/web_uploads/screen.png" in content[0]["text"]
        assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}

        # Hub run_id maps to upstream-run-42 automatically
        await adapter.submit_approval("hub-run-1", "req-9", "once")
        assert server.approvals == [{"run_id": "upstream-run-42", "choice": "once", "request_id": "req-9"}]

        await adapter.stop_run("hub-run-1")
        assert server.stops == ["upstream-run-42"]

        with pytest.raises(ValueError):
            await adapter.submit_approval("hub-run-1", "req-9", "invalid-choice")

        jobs = await adapter.list_jobs()
        assert len(jobs) == 1
        assert jobs[0]["id"] == "job-daily"
        assert (await adapter.pause_job("job-daily"))["action"] == "pause"
        assert (await adapter.resume_job("job-daily"))["action"] == "resume"
        assert (await adapter.run_job("job-daily"))["action"] == "run"
        assert (await adapter.control_job("job-daily", "pause"))["action"] == "pause"
        with pytest.raises(ValueError):
            await adapter.control_job("job-daily", "delete")
    finally:
        await adapter.aclose()
        await server.stop()


@pytest.mark.asyncio
async def test_netns_loopback_dialer_restores_host_ns_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []
    closed_fds: list[int] = []

    def fake_open(path: str, flags: int) -> int:
        if path == "/proc/self/ns/net":
            calls.append(("open_host", path))
            return 100
        if path == "/proc/3333/ns/net":
            calls.append(("open_target", path))
            return 200
        raise FileNotFoundError(path)

    def fake_close(fd: int) -> None:
        closed_fds.append(fd)

    def fake_setns(fd: int, nstype: int) -> None:
        calls.append(("setns", fd, nstype))

    class _FakeSocket:
        def __init__(self, family: int, stype: int) -> None:
            calls.append(("socket", family, stype))
            self.closed = False

        def settimeout(self, timeout: float | None) -> None:
            calls.append(("settimeout", timeout))

        def connect(self, addr: tuple[str, int]) -> None:
            calls.append(("connect", addr, threading.current_thread().name))
            raise ConnectionRefusedError("boom")

        def setblocking(self, flag: bool) -> None:
            calls.append(("setblocking", flag))

        def close(self) -> None:
            self.closed = True
            calls.append(("sock_close",))

    dialer = NetnsLoopbackDialer(
        open_fn=fake_open,
        close_fn=fake_close,
        setns_fn=fake_setns,
        socket_factory=_FakeSocket,  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(ConnectionRefusedError):
            await dialer.dial(3333, 8642, timeout=2.5)

        assert ("open_host", "/proc/self/ns/net") in calls
        assert ("open_target", "/proc/3333/ns/net") in calls
        setns_calls = [c for c in calls if c[0] == "setns"]
        assert len(setns_calls) == 2
        assert setns_calls[0][1] == 200
        assert setns_calls[1][1] == 100  # host netns restored in finally!
        assert sorted(closed_fds) == [100, 200]
        assert ("sock_close",) in calls
        connect_call = next(c for c in calls if c[0] == "connect")
        assert connect_call[1] == ("127.0.0.1", 8642)
        assert "netns-dialer" in connect_call[2]
    finally:
        dialer.close()


def test_load_hermes_api_key(tmp_path: Path) -> None:
    assert load_hermes_api_key(tmp_path) == ""
    (tmp_path / ".env").write_text(
        '# comment\nFOO=bar\nAPI_SERVER_KEY="my-secret-123"\n',
        encoding="utf-8",
    )
    assert load_hermes_api_key(tmp_path) == "my-secret-123"


@pytest.mark.asyncio
async def test_concurrent_poll_timeout_and_protocol_error_do_not_abort_active_sse(
    tmp_path: Path,
) -> None:
    _write_env(tmp_path, key="secret-key")
    sse_first_chunk_sent = asyncio.Event()
    release_sse = asyncio.Event()
    slow_handler_done = asyncio.Event()
    poll_attempt = 0

    app = web.Application()

    async def start_run(_req: web.Request) -> web.Response:
        return web.json_response({"run_id": "run-live-1"}, status=202)

    async def stream_events(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'event: thinking.delta\ndata: {"delta": "working"}\n\n')
        sse_first_chunk_sent.set()
        await asyncio.wait_for(release_sse.wait(), timeout=5.0)
        await resp.write(b'event: text.delta\ndata: {"delta": "all good"}\n\n')
        await resp.write(b'event: run.completed\ndata: {"status": "completed"}\n\n')
        await resp.write_eof()
        return resp

    async def list_sessions_flaky(req: web.Request) -> web.Response:
        nonlocal poll_attempt
        poll_attempt += 1
        if poll_attempt == 1:
            # Occupies the 2nd pool slot past read=0.15s & pool=0.05s -> triggers both ReadTimeout and PoolTimeout
            try:
                await asyncio.sleep(0.35)
            finally:
                slow_handler_done.set()
            return web.json_response({"sessions": []})
        if poll_attempt == 2:
            # Drop TCP connection before response headers -> real httpx.RemoteProtocolError
            assert req.transport is not None
            req.transport.close()
            await asyncio.sleep(0.05)
            return web.Response(status=200)
        return web.json_response({"sessions": [{"id": "sess-1", "title": "Recovered"}]})

    app.router.add_post("/v1/runs", start_run)
    app.router.add_get("/v1/runs/{run_id}/events", stream_events)
    app.router.add_get("/api/sessions", list_sessions_flaky)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = int(site._server.sockets[0].getsockname()[1])

    resolve_count = 0

    def pid_resolver(_name: str) -> int:
        nonlocal resolve_count
        resolve_count += 1
        return 2222

    adapter = HermesAdapter(
        spec=_make_spec(tmp_path),
        pid_resolver=pid_resolver,
        dialer=lambda _pid, _port: _connect_local(port),
        request_timeout=httpx.Timeout(connect=5.0, read=0.15, write=5.0, pool=0.05),
        limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
    )
    sse_task: asyncio.Task[list[RunStreamEvent]] | None = None
    try:
        async def consume_sse() -> list[RunStreamEvent]:
            return [ev async for ev in adapter.stream_turn("sess-1", "stream please")]

        sse_task = asyncio.create_task(consume_sse())
        await asyncio.wait_for(sse_first_chunk_sent.wait(), timeout=5.0)
        assert resolve_count == 1
        assert adapter._transport.cached_pid == 2222

        # 1) Concurrent ReadTimeout + PoolTimeout on polls must NOT invalidate PID or kill active SSE stream
        poll_1 = asyncio.create_task(adapter.list_sessions())
        await asyncio.sleep(0.01)
        poll_2 = asyncio.create_task(adapter.list_sessions())
        timeout_results = await asyncio.gather(poll_1, poll_2, return_exceptions=True)
        for res in timeout_results:
            assert isinstance(res, AgentUpstreamError)
            assert res.status_code == 504
        assert adapter._transport.cached_pid == 2222
        assert resolve_count == 1

        # Ensure the timed-out server handler finishes before testing RemoteProtocolError
        await asyncio.wait_for(slow_handler_done.wait(), timeout=5.0)

        # Verify compare-and-invalidate does not wipe a newer PID refreshed concurrently
        adapter._invalidate_observed_pid(1111)
        assert adapter._transport.cached_pid == 2222

        # 2) Concurrent RemoteProtocolError on poll retries once cleanly and does NOT kill active SSE
        recovered = await adapter.list_sessions()
        assert len(recovered) == 1
        assert recovered[0].title == "Recovered"
        assert resolve_count == 2

        # 3) Release active SSE stream and confirm it finishes completely intact
        release_sse.set()
        events = await asyncio.wait_for(sse_task, timeout=5.0)
        assert [e.event_type for e in events] == [
            "thinking.delta",
            "text.delta",
            "run.completed",
        ]
        assert events[1].data["delta"] == "all good"
    finally:
        release_sse.set()
        if sse_task is not None and not sse_task.done():
            sse_task.cancel()
            await asyncio.gather(sse_task, return_exceptions=True)
        await adapter.aclose()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_hermes_data_list_envelope_archived_merge_and_usage_fallback(tmp_path: Path) -> None:
    """Verify Hermes v0.21.6 {'object':'list','data':[...]} parsing, archived DB merge, and live usage emission."""
    from app.adapters.base import resolve_model_context_limit
    from app.adapters.hermes import load_hermes_configured_model

    home = tmp_path / "toy-home"
    home.mkdir()
    (home / ".env").write_text("API_SERVER_KEY=test-key-123\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        "model:\n  provider: opencode-go\nproviders:\n  opencode-go:\n    default_model: deepseek-v4.1-flash\n",
        encoding="utf-8",
    )
    assert load_hermes_configured_model(home) == "deepseek-v4.1-flash"
    assert resolve_model_context_limit("deepseek-v4.1-flash") == 1_000_000

    db_path = home / "state.db"
    _create_state_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO sessions (id, title, model, started_at, last_activity_at, message_count, input_tokens, output_tokens, archived)
            VALUES ('api_active_1', 'Active Session', 'deepseek-v4.1-flash', 1000.0, 1050.0, 2, 18000, 250, 0)
            """
        )
        conn.execute(
            """
            INSERT INTO sessions (id, title, model, started_at, last_activity_at, message_count, input_tokens, output_tokens, archived)
            VALUES ('api_arch_1', 'Archived Parent', 'deepseek-v4.1-flash', 900.0, 950.0, 4, 42000, 600, 1)
            """
        )
        conn.commit()
    finally:
        conn.close()

    async def handle_health(_req: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "version": "0.21.6"})

    async def handle_sessions(_req: web.Request) -> web.Response:
        return web.json_response(
            {
                "object": "list",
                "data": [
                    {
                        "id": "api_active_1",
                        "title": "Active Session",
                        "model": "deepseek-v4.1-flash",
                        "started_at": 1000.0,
                        "message_count": 2,
                    }
                ],
            }
        )

    async def handle_start_run(_req: web.Request) -> web.Response:
        return web.json_response({"run_id": "upstream-run-99"})

    async def handle_events(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'event: message.delta\ndata: {"delta": "Ready"}\n\n')
        await resp.write(b'event: run.completed\ndata: {"output": "Ready"}\n\n')
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/sessions", handle_sessions)
    app.router.add_post("/v1/runs", handle_start_run)
    app.router.add_get("/v1/runs/{run_id}/events", handle_events)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    spec = AgentSpec(
        id="toy",
        name="Toy",
        role="Main VPS Ops",
        runtime_type="hermes",
        host_home=home,
        container_mount="/opt/data",
        uid=10000,
        gid=10000,
        context_limit=128_000,
        container_name="hermes-agent",
    )
    adapter = HermesAdapter(
        spec=spec,
        pid_resolver=lambda _c: 1234,
        dialer=lambda _pid, p: socket.create_connection(("127.0.0.1", p), timeout=5.0),
        port=port,
    )
    try:
        st = await adapter.get_status()
        assert st.online is True
        assert st.model == "deepseek-v4.1-flash"
        assert adapter.spec.context_limit == 1_000_000

        active_sessions = await adapter.list_sessions(include_archived=False)
        assert [s.id for s in active_sessions] == ["api_active_1"]
        assert active_sessions[0].usage.context_limit == 1_000_000
        assert active_sessions[0].usage.context_tokens == 18250

        all_sessions = await adapter.list_sessions(include_archived=True)
        assert {"api_active_1", "api_arch_1"}.issubset({s.id for s in all_sessions})

        events = [ev async for ev in adapter.stream_turn("api_active_1", "ping")]
        ev_types = [e.event_type for e in events]
        assert ev_types == ["text.delta", "usage.updated", "run.completed"]
        assert events[1].data["context_tokens"] == 18250
        assert events[1].data["context_limit"] == 1_000_000
    finally:
        await adapter.aclose()
        await runner.cleanup()
