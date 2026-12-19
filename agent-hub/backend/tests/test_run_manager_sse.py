from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
import uvicorn

from app.adapters.base import (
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
)
from app.adapters.ops_copilot import OpsCopilotAdapter
from app.config import Settings
from app.main import create_app
from app.seed_admin import seed_admin_user
from app.services.run_manager import RunManager


class _FakeStreamingAdapter(AgentAdapter):
    """Deterministic fake adapter with gate hooks for disconnect/replay testing."""

    def __init__(
        self,
        spec: AgentSpec,
        *,
        sessions: list[SessionSummary] | None = None,
        transcript: list[TranscriptTurn] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        self.spec = spec
        self.online = True
        self.sessions: list[SessionSummary] = list(sessions or [])
        self.transcript: list[TranscriptTurn] = list(transcript or [])
        self.usage = usage or TokenUsage(context_limit=spec.context_limit)
        self.stream_fn: Any = None
        self.list_error: Exception | None = None
        self.create_error: Exception | None = None
        self.approvals: list[tuple[str, str, str]] = []
        self.stops: list[str] = []
        self.stage_upload_calls: list[str] = []
        self.closed = False

    async def get_status(self) -> AgentStatus:
        return AgentStatus(
            agent_id=self.spec.id,
            online=self.online,
            runtime_type=self.spec.runtime_type,
            model="fake-model",
            detail="ok" if self.online else "offline",
        )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        if self.list_error is not None:
            raise self.list_error
        if include_archived:
            return list(self.sessions)
        return [s for s in self.sessions if not s.archived]

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        if self.create_error is not None:
            raise self.create_error
        sess = SessionSummary(
            id=f"sess-{len(self.sessions) + 1}",
            agent_id=self.spec.id,
            title=title,
            parent_session_id=parent_session_id,
            updated_at=time.time(),
            message_count=0,
            usage=TokenUsage(context_limit=self.spec.context_limit),
        )
        self.sessions.append(sess)
        return sess

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        for s in self.sessions:
            if s.id == session_id:
                s.archived = archived

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        del session_id
        return self.usage

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        del session_id
        return list(self.transcript)

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        if self.stream_fn is not None:
            async for ev in self.stream_fn(
                session_id, prompt, attachments, run_id=run_id
            ):
                yield ev
            return
        yield RunStreamEvent("text.delta", {"delta": f"echo:{prompt}"})
        yield RunStreamEvent("run.completed", {"status": "completed"})

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        self.approvals.append((run_id, request_id, choice))

    async def stop_run(self, run_id: str) -> None:
        self.stops.append(run_id)

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        self.stage_upload_calls.append(filename)
        p = self.spec.host_home / "uploads" / filename
        return p, str(p)

    async def aclose(self) -> None:
        self.closed = True


def _build_fake_registry(tmp_path: Path) -> dict[str, _FakeStreamingAdapter]:
    specs = [
        ("toy", "Toy", "Main VPS Ops", "hermes"),
        ("old", "Old", "Personal Assistant", "hermes"),
        ("coin", "Coin / Moh", "Dev & Trading", "hermes"),
        ("candy", "Candy", "Marketing", "hermes"),
        ("pencil", "Pencil", "Pentest", "hermes"),
        ("belya", "Belya", "Sovereign C99", "c99"),
        ("almaz", "Almaz", "Sovereign C99", "c99"),
        ("ops", "Ops Copilot", "Infrastructure & Fleet Ops", "ops_copilot"),
    ]
    registry: dict[str, _FakeStreamingAdapter] = {}
    for aid, name, role, rtype in specs:
        home = tmp_path / aid
        home.mkdir(parents=True, exist_ok=True)
        registry[aid] = _FakeStreamingAdapter(
            AgentSpec(id=aid, name=name, role=role, runtime_type=rtype, host_home=home),
            sessions=[
                SessionSummary(
                    id=f"{aid}-s1",
                    agent_id=aid,
                    title=f"{name} Main",
                    updated_at=1734500100.0,
                    message_count=2,
                    usage=TokenUsage(context_tokens=420, input_tokens=300, output_tokens=120),
                )
            ],
            transcript=[
                TranscriptTurn(role="user", content="ping", token_count=10, timestamp=1734500000.0),
                TranscriptTurn(
                    role="assistant", content="pong", token_count=12, timestamp=1734500005.0
                ),
            ],
            usage=TokenUsage(context_tokens=420, input_tokens=300, output_tokens=120),
        )
    return registry


@asynccontextmanager
async def _live_uvicorn(app: Any) -> AsyncIterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await serve_task
        sock.close()


async def _login_bearer(client: httpx.AsyncClient, db: Any) -> str:
    secret = pyotp.random_base32()
    await seed_admin_user(db, "admin", "correct-horse-battery-staple!", totp_secret=secret)
    resp = await client.post(
        "/api/auth/login",
        json={
            "username": "admin",
            "password": "correct-horse-battery-staple!",
            "totp_code": pyotp.TOTP(secret).now(),
            "client_type": "native",
            "device_name": "pytest",
        },
    )
    assert resp.status_code == 200
    return str(resp.json()["access_token"])


async def _iter_sse_events(resp: httpx.Response) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
    ev_id: int | None = None
    ev_type = "message"
    data_lines: list[str] = []
    async for line in resp.aiter_lines():
        if line == "":
            if ev_id is not None:
                payload = json.loads("\n".join(data_lines)) if data_lines else {}
                yield ev_id, ev_type, payload
            ev_id = None
            ev_type = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            ev_id = int(value)
        elif field == "event":
            ev_type = value
        elif field == "data":
            data_lines.append(value)


@pytest.mark.asyncio
async def test_sse_reconnect_replays_from_last_event_id_without_gaps_or_duplicates(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)

    gate_before_4 = asyncio.Event()
    gate_before_6 = asyncio.Event()
    reached_gate_4 = asyncio.Event()
    reached_gate_6 = asyncio.Event()

    async def slow_8_events(
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, attachments, run_id
        events = [
            RunStreamEvent("run.started", {"step": 1}),
            RunStreamEvent("text.delta", {"delta": "chunk-2"}),
            RunStreamEvent("text.delta", {"delta": "chunk-3"}),
            RunStreamEvent("text.delta", {"delta": "chunk-4"}),
            RunStreamEvent("text.delta", {"delta": "chunk-5"}),
            RunStreamEvent("text.delta", {"delta": "chunk-6"}),
            RunStreamEvent("usage.updated", {"input_tokens": 100, "output_tokens": 42}),
            RunStreamEvent("run.completed", {"status": "completed"}),
        ]
        for idx, ev in enumerate(events, start=1):
            if idx == 4:
                reached_gate_4.set()
                await gate_before_4.wait()
            elif idx == 6:
                reached_gate_6.set()
                await gate_before_6.wait()
            yield ev

    registry["toy"].stream_fn = slow_8_events

    async with _live_uvicorn(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            token = await _login_bearer(client, app.state.db)
            auth_headers = {"Authorization": f"Bearer {token}"}

            start_resp = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=auth_headers,
                json={"prompt": "Stream 8 slow events"},
            )
            assert start_resp.status_code in (200, 202)
            run_id = start_resp.json()["run_id"]

            # Client 1 reads events 1, 2, 3, then closes connection while run is paused at event 4.
            client1_events: list[tuple[int, str, dict[str, Any]]] = []
            async with client.stream(
                "GET", f"/api/runs/{run_id}/events", headers=auth_headers
            ) as resp1:
                assert resp1.status_code == 200
                assert "no-cache" in resp1.headers.get("cache-control", "")
                assert resp1.headers.get("x-accel-buffering") == "no"
                async for ev in _iter_sse_events(resp1):
                    client1_events.append(ev)
                    if len(client1_events) == 3:
                        break

            assert [s for s, _, _ in client1_events] == [1, 2, 3]
            await asyncio.wait_for(reached_gate_4.wait(), timeout=2.0)

            # Client 2 connects mid-flight with Last-Event-ID: 3 while run advances through 4, 5
            # and pauses before 6, then disconnects after event 5 to verify mid-flight replay!
            gate_before_4.set()
            await asyncio.wait_for(reached_gate_6.wait(), timeout=2.0)

            client2_midflight: list[tuple[int, str, dict[str, Any]]] = []
            async with client.stream(
                "GET",
                f"/api/runs/{run_id}/events",
                headers={**auth_headers, "Last-Event-ID": "3"},
            ) as resp2:
                assert resp2.status_code == 200
                async for ev in _iter_sse_events(resp2):
                    client2_midflight.append(ev)
                    if ev[0] == 5:
                        break

            assert [s for s, _, _ in client2_midflight] == [4, 5]

            # Client 3 connects mid-flight with Last-Event-ID: 5 and transitions to live tail for 6..8
            client3_tail: list[tuple[int, str, dict[str, Any]]] = []

            async def _read_tail() -> None:
                async with client.stream(
                    "GET",
                    f"/api/runs/{run_id}/events",
                    headers={**auth_headers, "Last-Event-ID": "5"},
                ) as resp3:
                    assert resp3.status_code == 200
                    async for ev in _iter_sse_events(resp3):
                        client3_tail.append(ev)

            tail_task = asyncio.create_task(_read_tail())
            await asyncio.sleep(0.05)
            gate_before_6.set()
            await asyncio.wait_for(tail_task, timeout=2.0)

            assert [s for s, _, _ in client3_tail] == [6, 7, 8]
            combined_seqs = [s for s, _, _ in (client2_midflight + client3_tail)]
            assert combined_seqs == [4, 5, 6, 7, 8]

            # Verify SQLite run_events contains all 8 events in strict monotonic order.
            async with app.state.db.connect() as conn:
                rows = await (
                    await conn.execute(
                        "SELECT seq, event_type, data_json FROM run_events WHERE run_id = ? ORDER BY seq ASC",
                        (run_id,),
                    )
                ).fetchall()
                run_row = await (
                    await conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,))
                ).fetchone()
            assert [int(r["seq"]) for r in rows] == [1, 2, 3, 4, 5, 6, 7, 8]
            assert run_row is not None and run_row["status"] == "completed"

            # Client 4 replays from Last-Event-ID: 3 after run completion -> strictly [4, 5, 6, 7, 8].
            client4_replay: list[tuple[int, str, dict[str, Any]]] = []
            async with client.stream(
                "GET",
                f"/api/runs/{run_id}/events",
                headers={**auth_headers, "Last-Event-ID": "3"},
            ) as resp4:
                assert resp4.status_code == 200
                async for ev in _iter_sse_events(resp4):
                    client4_replay.append(ev)

            assert [s for s, _, _ in client4_replay] == [4, 5, 6, 7, 8]
            assert [d.get("delta") for _, t, d in client4_replay if t == "text.delta"] == [
                "chunk-4",
                "chunk-5",
                "chunk-6",
            ]


@pytest.mark.asyncio
async def test_sse_after_seq_query_precedence_keepalive_and_malformed_cursor_400(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)
    # Use a fast keepalive interval for deterministic testing without waiting 15s.
    app.state.run_manager = RunManager(
        app.state.db,
        app.state.agent_registry,
        settings,
        keepalive_interval_s=0.05,
    )

    release_last = asyncio.Event()

    async def slow_stream(
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, attachments, run_id
        for idx in range(1, 6):
            yield RunStreamEvent("text.delta", {"delta": f"p{idx}"})
        await release_last.wait()
        yield RunStreamEvent("run.completed", {"status": "completed"})

    registry["toy"].stream_fn = slow_stream

    async with _live_uvicorn(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            token = await _login_bearer(client, app.state.db)
            headers = {"Authorization": f"Bearer {token}"}

            # Malformed cursors -> HTTP 400
            start = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=headers,
                json={"prompt": "test cursors"},
            )
            run_id = start.json()["run_id"]

            for bad_url, bad_hdr in [
                (f"/api/runs/{run_id}/events?after_seq=abc", headers),
                (f"/api/runs/{run_id}/events?after_seq=-1", headers),
                (f"/api/runs/{run_id}/events", {**headers, "Last-Event-ID": "not-an-int"}),
                (f"/api/runs/{run_id}/events", {**headers, "Last-Event-ID": "-2"}),
            ]:
                bad_resp = await client.get(bad_url, headers=bad_hdr)
                assert bad_resp.status_code == 400

            # Unknown run_id -> HTTP 404
            missing_resp = await client.get("/api/runs/does-not-exist/events", headers=headers)
            assert missing_resp.status_code == 404

            # Verify : keepalive\n\n arrives while waiting on slow event 6, then release.
            raw_lines: list[str] = []
            seen_keepalive = False

            async with client.stream(
                "GET", f"/api/runs/{run_id}/events?after_seq=3", headers=headers
            ) as resp:
                async for line in resp.aiter_lines():
                    raw_lines.append(line)
                    if line == ": keepalive":
                        seen_keepalive = True
                        release_last.set()

            assert seen_keepalive is True
            # Verify after_seq=2 vs Last-Event-ID=4 chooses higher (4) -> receives 5, 6
            async with client.stream(
                "GET",
                f"/api/runs/{run_id}/events?after_seq=2",
                headers={**headers, "Last-Event-ID": "4"},
            ) as resp_higher_hdr:
                seqs = [s async for s, _, _ in _iter_sse_events(resp_higher_hdr)]
            assert seqs == [5, 6]

            # Verify after_seq=5 vs Last-Event-ID=2 chooses higher (5) -> receives 6
            async with client.stream(
                "GET",
                f"/api/runs/{run_id}/events?after_seq=5",
                headers={**headers, "Last-Event-ID": "2"},
            ) as resp_higher_qp:
                seqs2 = [s async for s, _, _ in _iter_sse_events(resp_higher_qp)]
            assert seqs2 == [6]


@pytest.mark.asyncio
async def test_agents_and_sessions_routes_auth_and_error_mapping(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unauthenticated -> 401
            assert (await client.get("/api/agents")).status_code == 401
            assert (await client.get("/api/agents/toy/sessions")).status_code == 401
            assert (await client.post("/api/agents/toy/sessions", json={})).status_code == 401
            assert (await client.get("/api/runs/r1/events")).status_code == 401
            assert (
                await client.post("/api/runs/r1/approval", json={"request_id": "x", "choice": "once"})
            ).status_code == 401
            assert (await client.post("/api/runs/r1/stop")).status_code == 401

            # Cookie login -> CSRF required on POST routes
            secret = pyotp.random_base32()
            await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)
            login = await client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "super-secret-pw!",
                    "totp_code": pyotp.TOTP(secret).now(),
                    "client_type": "web",
                },
            )
            csrf = login.json()["csrf_token"]

            assert (
                await client.post("/api/agents/toy/sessions", json={"title": "No CSRF"})
            ).status_code == 403

            # List all 8 agents
            agents_resp = await client.get("/api/agents")
            assert agents_resp.status_code == 200
            agent_ids = [a["id"] for a in agents_resp.json()["agents"]]
            assert agent_ids == ["toy", "old", "coin", "candy", "pencil", "belya", "almaz", "ops"]

            # Unknown agent -> 404
            assert (await client.get("/api/agents/unknown/sessions")).status_code == 404
            assert (
                await client.post(
                    "/api/agents/unknown/sessions",
                    headers={"X-CSRF-Token": csrf},
                    json={"title": "X"},
                )
            ).status_code == 404
            assert (
                await client.post(
                    "/api/agents/unknown/sessions/s1/runs",
                    headers={"X-CSRF-Token": csrf},
                    json={"prompt": "hi"},
                )
            ).status_code == 404

            # Sessions list / create / detail
            sess_list = await client.get("/api/agents/toy/sessions")
            assert sess_list.status_code == 200
            assert sess_list.json()["sessions"][0]["id"] == "toy-s1"

            created = await client.post(
                "/api/agents/toy/sessions",
                headers={"X-CSRF-Token": csrf},
                json={"title": "Follow-up", "parent_session_id": "toy-s1"},
            )
            assert created.status_code in (200, 201)
            assert created.json()["parent_session_id"] == "toy-s1"

            detail = await client.get("/api/agents/toy/sessions/toy-s1")
            assert detail.status_code == 200
            detail_json = detail.json()
            assert detail_json["usage"]["context_tokens"] == 420
            assert [t["content"] for t in detail_json["transcript"]] == ["ping", "pong"]

            # Error mappings: AgentOfflineError -> 503, AgentUpstreamError -> 502 / 504
            registry["toy"].list_error = AgentOfflineError("container stopped")
            assert (await client.get("/api/agents/toy/sessions")).status_code == 503

            registry["toy"].list_error = AgentUpstreamError("gateway error", status_code=502)
            assert (await client.get("/api/agents/toy/sessions")).status_code == 502

            registry["toy"].create_error = AgentUpstreamError("timed out", status_code=504)
            assert (
                await client.post(
                    "/api/agents/toy/sessions",
                    headers={"X-CSRF-Token": csrf},
                    json={"title": "Timeout"},
                )
            ).status_code == 504


@pytest.mark.asyncio
async def test_hitl_approval_step_up_enforcement_and_stop_run(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)

    reloaded_count = 0
    restarted: list[str] = []

    async def fake_caddy_reload() -> dict[str, Any]:
        nonlocal reloaded_count
        reloaded_count += 1
        return {"reloaded": True}

    async def fake_restart(agent_id: str) -> dict[str, Any]:
        restarted.append(agent_id)
        return {"restarted": agent_id}

    next_tool_name = "reload_caddy"
    next_tool_args = "{}"

    async def fake_llm(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider: str,
        model: str,
    ) -> dict[str, Any]:
        del tools, provider, model
        if any(m.get("role") == "tool" for m in messages):
            return {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}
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
                                "function": {
                                    "name": next_tool_name,
                                    "arguments": next_tool_args,
                                },
                            }
                        ],
                    }
                }
            ]
        }

    app = create_app(settings, agent_registry=registry)
    ops_adapter = OpsCopilotAdapter(
        db=app.state.db,
        settings=settings,
        metrics_provider=lambda: {},
        cron_provider=lambda: [],
        llm_client=fake_llm,
        caddy_reload_handler=fake_caddy_reload,
        restart_handler=fake_restart,
    )
    app.state.agent_registry["ops"] = ops_adapter

    async with _live_uvicorn(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            secret = pyotp.random_base32()
            await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)
            login = await client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "super-secret-pw!",
                    "totp_code": pyotp.TOTP(secret).now(),
                    "client_type": "native",
                    "device_name": "mac",
                },
            )
            token = login.json()["access_token"]
            session_id = login.json()["session_id"]
            headers = {"Authorization": f"Bearer {token}"}

            ops_sess = await client.post(
                "/api/agents/ops/sessions", headers=headers, json={"title": "Ops"}
            )
            ops_sid = ops_sess.json()["id"]

            # Unknown run_id -> 404 on approval & stop
            assert (
                await client.post(
                    "/api/runs/missing/approval",
                    headers=headers,
                    json={"request_id": "req-1", "choice": "once"},
                )
            ).status_code == 404
            assert (await client.post("/api/runs/missing/stop", headers=headers)).status_code == 404

            # Age MFA past 15-minute step-up window
            async with app.state.db.connect() as conn:
                await conn.execute(
                    "UPDATE auth_sessions SET last_mfa_at = ? WHERE id = ?",
                    (time.time() - 1000, session_id),
                )
                await conn.commit()

            # 1. Step-up tool (reload_caddy): stale MFA cannot approve (403), CAN deny (200),
            # and after /api/auth/step-up CAN approve (200).
            run1 = (
                await client.post(
                    f"/api/agents/ops/sessions/{ops_sid}/runs",
                    headers=headers,
                    json={"prompt": "Reload caddy"},
                )
            ).json()["run_id"]

            req1_id = ""
            async with client.stream(
                "GET", f"/api/runs/{run1}/events", headers=headers
            ) as stream1:
                async for _, ev_type, data in _iter_sse_events(stream1):
                    if ev_type == "approval.requested":
                        req1_id = data["request_id"]
                        assert data["requires_step_up"] is True
                        break

            blocked = await client.post(
                f"/api/runs/{run1}/approval",
                headers=headers,
                json={"request_id": req1_id, "choice": "once"},
            )
            assert blocked.status_code == 403
            assert blocked.headers.get("x-step-up-required") == "true"
            assert reloaded_count == 0

            # Refresh step-up MFA, then approve
            step_up = await client.post(
                "/api/auth/step-up",
                headers=headers,
                json={"totp_code": pyotp.TOTP(secret).now()},
            )
            assert step_up.status_code == 200

            approved = await client.post(
                f"/api/runs/{run1}/approval",
                headers=headers,
                json={"request_id": req1_id, "choice": "once"},
            )
            assert approved.status_code == 200

            async with client.stream(
                "GET", f"/api/runs/{run1}/events", headers=headers
            ) as stream1_end:
                end_events = [t async for _, t, _ in _iter_sse_events(stream1_end)]
            assert end_events[-1] == "run.completed"
            assert reloaded_count == 1

            # 2. Step-up tool with stale MFA + choice == "deny" IS allowed without step-up.
            async with app.state.db.connect() as conn:
                await conn.execute(
                    "UPDATE auth_sessions SET last_mfa_at = ? WHERE id = ?",
                    (time.time() - 1000, session_id),
                )
                await conn.commit()

            run2 = (
                await client.post(
                    f"/api/agents/ops/sessions/{ops_sid}/runs",
                    headers=headers,
                    json={"prompt": "Reload caddy again"},
                )
            ).json()["run_id"]

            req2_id = ""
            async with client.stream(
                "GET", f"/api/runs/{run2}/events", headers=headers
            ) as stream2:
                async for _, ev_type, data in _iter_sse_events(stream2):
                    if ev_type == "approval.requested":
                        req2_id = data["request_id"]
                        break

            denied = await client.post(
                f"/api/runs/{run2}/approval",
                headers=headers,
                json={"request_id": req2_id, "choice": "deny"},
            )
            assert denied.status_code == 200
            async with client.stream(
                "GET", f"/api/runs/{run2}/events", headers=headers
            ) as stream2_end:
                _ = [ev async for ev in _iter_sse_events(stream2_end)]
            assert reloaded_count == 1

            # 3. Non-step-up tool (restart_agent) is allowed even with stale MFA.
            next_tool_name = "restart_agent"
            next_tool_args = '{"agent_id":"toy"}'
            run3 = (
                await client.post(
                    f"/api/agents/ops/sessions/{ops_sid}/runs",
                    headers=headers,
                    json={"prompt": "Restart toy"},
                )
            ).json()["run_id"]

            req3_id = ""
            async with client.stream(
                "GET", f"/api/runs/{run3}/events", headers=headers
            ) as stream3:
                async for _, ev_type, data in _iter_sse_events(stream3):
                    if ev_type == "approval.requested":
                        req3_id = data["request_id"]
                        assert data["requires_step_up"] is False
                        break

            approve3 = await client.post(
                f"/api/runs/{run3}/approval",
                headers=headers,
                json={"request_id": req3_id, "choice": "once"},
            )
            assert approve3.status_code == 200
            async with client.stream(
                "GET", f"/api/runs/{run3}/events", headers=headers
            ) as stream3_end:
                _ = [ev async for ev in _iter_sse_events(stream3_end)]
            assert restarted == ["toy"]

            # 4. Stop run cancels waiting approval run cleanly.
            run4 = (
                await client.post(
                    f"/api/agents/ops/sessions/{ops_sid}/runs",
                    headers=headers,
                    json={"prompt": "Restart toy and cancel"},
                )
            ).json()["run_id"]

            async with client.stream(
                "GET", f"/api/runs/{run4}/events", headers=headers
            ) as stream4:
                async for _, ev_type, _ in _iter_sse_events(stream4):
                    if ev_type == "approval.requested":
                        break

            stop_resp = await client.post(f"/api/runs/{run4}/stop", headers=headers)
            assert stop_resp.status_code == 200
            async with client.stream(
                "GET", f"/api/runs/{run4}/events", headers=headers
            ) as stream4_end:
                tail = [(t, d) async for _, t, d in _iter_sse_events(stream4_end)]
            assert tail[-1][0] == "run.failed"
            assert "cancel" in tail[-1][1]["error"].lower()


@pytest.mark.asyncio
async def test_run_manager_scrubs_secrets_handles_errors_and_drains_on_shutdown(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        extra_secrets=("custom-hub-secret-999",),
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)

    async def secret_stream(
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, attachments, run_id
        yield RunStreamEvent(
            "text.delta",
            {
                "delta": "leak sk-ant-api03-SecretToken1234567890abcdef1234 and custom-hub-secret-999"
            },
        )
        raise AgentOfflineError("upstream vanished with sk-ant-api03-AnotherSecret1234567890abcdef")

    hang_started = asyncio.Event()

    async def infinite_stream(
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, attachments, run_id
        yield RunStreamEvent("run.started", {"ok": True})
        hang_started.set()
        await asyncio.sleep(60)
        yield RunStreamEvent("run.completed", {})

    async with app.router.lifespan_context(app):
        rm: RunManager = app.state.run_manager

        registry["toy"].stream_fn = secret_stream
        run_err_id = await rm.start_run("toy", "toy-s1", "hello", [])
        ev_list = [ev async for ev in rm.subscribe(run_err_id, after_seq=0)]
        assert [e[1] for e in ev_list] == ["text.delta", "run.failed"]
        serialized = json.dumps(ev_list)
        assert "SecretToken" not in serialized
        assert "AnotherSecret" not in serialized
        assert "custom-hub-secret-999" not in serialized
        assert "[REDACTED]" in serialized

        registry["old"].stream_fn = infinite_stream
        hang_run_id = await rm.start_run("old", "old-s1", "hang", [])
        await asyncio.wait_for(hang_started.wait(), timeout=2.0)

    # After lifespan exit, active task is drained and adapter closed.
    assert registry["old"].closed is True
    assert hang_run_id in registry["old"].stops


@pytest.mark.asyncio
async def test_ring_wraparound_post_restart_recovery_and_attachment_guards(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)
    app.state.run_manager = RunManager(
        app.state.db,
        app.state.agent_registry,
        settings,
        ring_limit=16,
    )

    gate_mid = asyncio.Event()
    reached_mid = asyncio.Event()

    async def many_events(
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        del session_id, prompt, attachments, run_id
        for idx in range(1, 40):
            if idx == 26:
                reached_mid.set()
                await gate_mid.wait()
            yield RunStreamEvent("text.delta", {"idx": idx})
        yield RunStreamEvent("run.completed", {"status": "completed"})

    async with app.router.lifespan_context(app):
        rm: RunManager = app.state.run_manager
        registry["toy"].stream_fn = many_events

        run_id = await rm.start_run("toy", "toy-s1", "40 events", [])
        await asyncio.wait_for(reached_mid.wait(), timeout=2.0)

        collected: list[int] = []

        async def _consume() -> None:
            async for seq, _, _ in rm.subscribe(run_id, after_seq=5):
                collected.append(seq)

        consumer_task = asyncio.create_task(_consume())
        await asyncio.sleep(0.02)
        gate_mid.set()
        await asyncio.wait_for(consumer_task, timeout=2.0)
        assert collected == list(range(6, 41))

        # Simulate stale 'running' row left by an earlier process crash -> recover_stale_runs()
        async with app.state.db.connect() as conn:
            now = time.time()
            await conn.execute(
                """
                INSERT INTO runs (id, agent_id, session_id, status, created_at, updated_at)
                VALUES ('crashed-run', 'toy', 'toy-s1', 'running', ?, ?)
                """,
                (now, now),
            )
            await conn.execute(
                """
                INSERT INTO run_events (run_id, seq, event_type, data_json, created_at)
                VALUES ('crashed-run', 1, 'text.delta', '{"delta":"partial"}', ?)
                """,
                (now,),
            )
            await conn.execute(
                """
                INSERT INTO uploads (
                    id, agent_id, filename, safe_name, mime_type, kind,
                    size_bytes, received_bytes, status, agent_visible_path,
                    transcript, extracted_text, metadata_json, created_at
                ) VALUES (
                    'up-ready-1', 'toy', 'voice.mp3', 'abc_voice.mp3', 'audio/mpeg', 'audio',
                    100, 100, 'ready', ?, 'hello world', '', '{}', ?
                )
                """,
                (str(tmp_path / "toy" / "uploads" / "abc_voice.mp3"), now),
            )
            await conn.commit()

        recovered = await rm.recover_stale_runs()
        assert recovered == 1
        replayed = [ev async for ev in rm.subscribe("crashed-run", after_seq=1)]
        assert len(replayed) == 1
        assert replayed[0][0] == 2
        assert replayed[0][1] == "run.failed"

        # Verify attachment guards & upload_ids resolution via HTTP API
        seen_attachments: list[AttachmentRef] = []

        async def capture_attachments(
            session_id: str,
            prompt: str,
            attachments: Sequence[AttachmentRef] = (),
            *,
            run_id: str | None = None,
        ) -> AsyncIterator[RunStreamEvent]:
            del session_id, prompt, run_id
            seen_attachments.extend(attachments)
            yield RunStreamEvent("run.completed", {"status": "completed"})

        registry["toy"].stream_fn = capture_attachments

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await _login_bearer(client, app.state.db)
            headers = {"Authorization": f"Bearer {token}"}

            # Text-only run and upload_ids run must NOT call adapter.stage_upload_path
            registry["toy"].stage_upload_calls.clear()
            text_only_req = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=headers,
                json={"prompt": "pure text prompt"},
            )
            assert text_only_req.status_code == 202
            _ = [ev async for ev in rm.subscribe(text_only_req.json()["run_id"], after_seq=0)]
            assert registry["toy"].stage_upload_calls == []

            # Empty prompt + no attachments -> 400
            empty_req = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=headers,
                json={"prompt": "   "},
            )
            assert empty_req.status_code == 400

            # Valid upload_id without text prompt -> 202, resolved from DB without stage_upload_path
            ok_req = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=headers,
                json={"prompt": "", "upload_ids": ["up-ready-1"]},
            )
            assert ok_req.status_code == 202
            ok_run_id = ok_req.json()["run_id"]
            _ = [ev async for ev in rm.subscribe(ok_run_id, after_seq=0)]
            assert registry["toy"].stage_upload_calls == []
            assert len(seen_attachments) == 1
            assert seen_attachments[0].upload_id == "up-ready-1"
            assert seen_attachments[0].transcript == "hello world"

            # Spoofed fallback attachment path outside staging dir -> 400 (lazily checks staging dir)
            spoof_req = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                headers=headers,
                json={
                    "prompt": "read secret",
                    "attachments": [
                        {
                            "upload_id": "forged-1",
                            "filename": "passwd",
                            "agent_visible_path": "/etc/passwd",
                        }
                    ],
                },
            )
            assert spoof_req.status_code == 400
            assert registry["toy"].stage_upload_calls == ["probe.bin"]


@pytest.mark.asyncio
async def test_stream_turn_async_generator_closed_deterministically_on_early_terminal(
    tmp_path: Path,
) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )
    registry = _build_fake_registry(tmp_path)
    finally_executed = asyncio.Event()
    retained_streams: list[AsyncIterator[RunStreamEvent]] = []

    class _RetainingStreamAdapter(_FakeStreamingAdapter):
        def stream_turn(
            self,
            session_id: str,
            prompt: str,
            attachments: Sequence[AttachmentRef] = (),
            *,
            run_id: str | None = None,
        ) -> AsyncIterator[RunStreamEvent]:
            del session_id, prompt, attachments, run_id

            async def _gen() -> AsyncIterator[RunStreamEvent]:
                try:
                    yield RunStreamEvent("text.delta", {"delta": "hi"})
                    yield RunStreamEvent("run.completed", {"status": "completed"})
                    # Unconsumed trailing yield keeps generator suspended unless aclose() is called.
                    yield RunStreamEvent("text.delta", {"delta": "trailing"})
                finally:
                    finally_executed.set()

            gen = _gen()
            # Retain strong reference so GC cannot finalize the generator implicitly.
            retained_streams.append(gen)
            return gen

    registry["toy"] = _RetainingStreamAdapter(registry["toy"].spec)
    app = create_app(settings, agent_registry=registry)

    async with app.router.lifespan_context(app):
        rm: RunManager = app.state.run_manager
        run_id = await rm.start_run("toy", "toy-s1", "early terminal", [])
        events = [ev async for ev in rm.subscribe(run_id, after_seq=0)]
        assert [e[1] for e in events] == ["text.delta", "run.completed"]
        await asyncio.wait_for(finally_executed.wait(), timeout=1.0)
        assert len(retained_streams) == 1


async def test_sse_empty_and_whitespace_last_event_id_ignored(tmp_path: Path) -> None:
    """Empty or whitespace-only Last-Event-ID header must be treated as None, not HTTP 400."""
    from app.routers.runs import _resolve_after_seq

    assert _resolve_after_seq(None, "") == 0
    assert _resolve_after_seq(None, "   ") == 0
    assert _resolve_after_seq("   ", "  ") == 0
    assert _resolve_after_seq("3", "   ") == 3

    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    registry = _build_fake_registry(tmp_path)
    app = create_app(settings, agent_registry=registry)

    async with _live_uvicorn(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            token = await _login_bearer(client, app.state.db)
            headers = {"Authorization": f"Bearer {token}"}

            start = await client.post(
                "/api/agents/toy/sessions/toy-s1/runs",
                json={"prompt": "hello"},
                headers=headers,
            )
            assert start.status_code == 202
            run_id = start.json()["run_id"]

            async with client.stream(
                "GET",
                f"/api/runs/{run_id}/events",
                headers={**headers, "Last-Event-ID": ""},
            ) as resp:
                assert resp.status_code == 200
                events = [ev_type async for _, ev_type, _ in _iter_sse_events(resp)]
            assert "run.completed" in events

            # Also verify whitespace-only Last-Event-ID directly over ASGI transport
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as asgi_client:
                async with asgi_client.stream(
                    "GET",
                    f"/api/runs/{run_id}/events",
                    headers={**headers, "Last-Event-ID": "   "},
                ) as resp_ws:
                    assert resp_ws.status_code == 200
                    events_ws = [ev_type async for _, ev_type, _ in _iter_sse_events(resp_ws)]
                assert "run.completed" in events_ws

