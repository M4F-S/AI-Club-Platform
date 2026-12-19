from __future__ import annotations

import hashlib
import json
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
from app.services.handoff import (
    REQUIRED_HEADINGS,
    HandoffRecord,
    HandoffService,
    HandoffSynthesisError,
    HandoffValidationError,
    estimate_tokens,
)
from app.services.run_manager import RunManager

VALID_HANDOFF_MARKDOWN = """# 1. Active Objective
Finish migrating the Caddy reverse proxy to strict TLS 1.3 and verify health checks for all 8 fleet agents.

# 2. Verified Completed Work & Current State
- Updated `/etc/caddy/Caddyfile` with strict HSTS and CSP headers.
- Verified `toy`, `old`, and `coin` respond 200 on `/health`.

# 3. Key Decisions & Rejected Approaches
- Chose atomic `os.replace` writes instead of in-place truncation to prevent partial handoffs.
- Rejected disabling SQLite WAL mode because concurrent SSE readers need non-blocking reads.

# 4. Known Pitfalls, Credentials/Paths & Open Blockers
- Container `hermes-toy` requires UID 10000 ownership for staged files.
- Open blocker: `belya` restart window is scheduled after 22:00 UTC.

# 5. Immediate Next Actions
1. Run `caddy validate --config /etc/caddy/Caddyfile`.
2. Reload Caddy after step-up MFA approval and confirm zero 502 responses.
"""


class _FakeHandoffAdapter(AgentAdapter):
    """Deterministic in-memory adapter for testing HandoffService & routes."""

    def __init__(
        self,
        spec: AgentSpec,
        *,
        sessions: list[SessionSummary] | None = None,
        transcript: list[TranscriptTurn] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        self.spec = spec
        self.sessions: list[SessionSummary] = list(sessions or [])
        self.transcript: list[TranscriptTurn] = list(transcript or [])
        self.usage = usage or TokenUsage(context_limit=spec.context_limit)
        self.archived_calls: list[tuple[str, bool]] = []
        self.created_sessions: list[SessionSummary] = []
        self.started_prompts: list[tuple[str, str]] = []

    async def get_status(self) -> AgentStatus:
        return AgentStatus(
            agent_id=self.spec.id,
            online=True,
            runtime_type=self.spec.runtime_type,
            model="fake-model",
            detail="ok",
        )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        if include_archived:
            return list(self.sessions)
        return [s for s in self.sessions if not s.archived]

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        sess = SessionSummary(
            id=f"sess-child-{len(self.sessions) + 1}",
            agent_id=self.spec.id,
            title=title,
            parent_session_id=parent_session_id,
            updated_at=time.time(),
            message_count=0,
            usage=TokenUsage(context_limit=self.spec.context_limit),
            archived=False,
        )
        self.sessions.append(sess)
        self.created_sessions.append(sess)
        return sess

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        self.archived_calls.append((session_id, archived))
        for sess in self.sessions:
            if sess.id == session_id:
                sess.archived = archived
                return
        raise RuntimeError(f"Session {session_id} not found")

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
        del attachments, run_id
        self.started_prompts.append((session_id, prompt))
        yield RunStreamEvent(
            "text.delta",
            {
                "delta": (
                    "- Objective understood: finish Caddy TLS migration.\n"
                    "- State verified: toy/old/coin healthy.\n"
                    "- Ready next action: validate Caddyfile."
                )
            },
        )
        yield RunStreamEvent("run.completed", {"status": "completed"})

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        del run_id, request_id, choice

    async def stop_run(self, run_id: str) -> None:
        del run_id

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        return self.spec.host_home / "uploads" / filename, f"{self.spec.container_mount}/uploads/{filename}"


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "db_path": tmp_path / "hub.db",
        "upload_dir": tmp_path / "uploads",
        "opencode_base_url": "https://opencode.example/v1",
        "opencode_api_key": "oc_sk_" + "a" * 30,
        "openrouter_base_url": "https://openrouter.example/v1",
        "openrouter_api_key": "sk-or-v1-" + "b" * 52,
        "secure_cookies": False,
        "rp_id": "localhost",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_adapter(
    tmp_path: Path,
    *,
    agent_id: str = "toy",
    session_id: str = "sess-12345678-abcd",
    transcript: list[TranscriptTurn] | None = None,
    usage: TokenUsage | None = None,
    host_home: Path | None = None,
) -> _FakeHandoffAdapter:
    home = host_home if host_home is not None else (tmp_path / f"home-{agent_id}")
    spec = AgentSpec(
        id=agent_id,
        name=f"Agent {agent_id}",
        role="Test agent",
        runtime_type="hermes",
        host_home=home,
        context_limit=128_000,
    )
    sess = SessionSummary(
        id=session_id,
        agent_id=agent_id,
        title="Active work",
        updated_at=time.time(),
        message_count=len(transcript or []),
        usage=usage or TokenUsage(context_tokens=4200, context_limit=128_000),
        archived=False,
    )
    return _FakeHandoffAdapter(
        spec,
        sessions=[sess],
        transcript=transcript
        or [
            TranscriptTurn(role="user", content="Migrate Caddy reverse proxy to TLS 1.3.", token_count=12),
            TranscriptTurn(role="assistant", content="I updated /etc/caddy/Caddyfile and verified toy/old/coin.", token_count=20),
        ],
        usage=usage or TokenUsage(context_tokens=4200, context_limit=128_000),
    )


def _parse_sse_events(raw_body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_body.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev_name = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                data_lines.append(line.partition(":")[2].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


async def test_manual_handoff_writes_5_section_file_without_archiving_session(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    source_sid = "sess-alpha-987654"
    adapter = _make_adapter(tmp_path, session_id=source_sid)
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    async def fake_synth(messages: list[dict[str, str]]) -> str:
        assert len(messages) >= 2
        return VALID_HANDOFF_MARKDOWN

    service = HandoffService(db, registry, run_manager, settings, synthesizer=fake_synth)
    try:
        record = await service.create_handoff("toy", source_sid)

        assert isinstance(record, HandoffRecord)
        assert record.agent_id == "toy"
        assert record.source_session_id == source_sid
        assert record.target_session_id == ""

        # Verify all 5 mandatory headings are present in the returned and persisted markdown
        for heading in REQUIRED_HEADINGS:
            assert heading in record.markdown

        # Verify atomic file write under <agent_home>/handoffs/HANDOFF_*.md
        file_path = Path(record.file_path)
        expected_dir = (adapter.spec.host_home / "handoffs").resolve()
        assert file_path.is_file()
        assert file_path.parent.resolve() == expected_dir
        assert file_path.name.startswith("HANDOFF_")
        assert file_path.name.endswith(".md")
        assert "sess-alp" in file_path.name

        disk_bytes = file_path.read_bytes()
        assert disk_bytes.decode("utf-8") == record.markdown
        assert hashlib.sha256(disk_bytes).hexdigest() == record.sha256

        # Verify indexed in SQLite handoffs table
        async with db.connect() as conn:
            row = await (
                await conn.execute("SELECT * FROM handoffs WHERE id = ?", (record.id,))
            ).fetchone()
        assert row is not None
        assert str(row["agent_id"]) == "toy"
        assert str(row["source_session_id"]) == source_sid
        assert str(row["mode"]) == "manual"
        assert str(row["sha256"]) == record.sha256
        assert str(row["file_path"]) == str(file_path)

        # Source session MUST remain untouched (not archived, no child session, no run started)
        assert adapter.sessions[0].archived is False
        assert adapter.archived_calls == []
        assert adapter.created_sessions == []
        assert adapter.started_prompts == []
    finally:
        await service.aclose()
        await run_manager.aclose()


async def test_overflow_transcript_compacts_and_scrubs_secrets_before_egress(
    tmp_path: Path,
) -> None:
    """Review Focus #4a: 115k-token transcript compacts < 96k tokens, keeps first 2 + last 6 turns, scrubs secrets."""
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    raw_anthropic_secret = "sk-ant-api03-SecretOverflowToken1234567890ABCDEF"
    raw_extra_secret = settings.opencode_api_key

    first_user_marker = "FIRST_TURN_OBJECTIVE_ALPHA: Deploy zero-downtime DB migration."
    first_assistant_marker = "SECOND_TURN_PLAN_BETA: Will snapshot Postgres and verify replicas."
    last_six_markers = [
        f"RECENT_VERBATIM_TURN_{idx}: critical state detail #{idx} with key {raw_anthropic_secret}"
        if idx == 3
        else f"RECENT_VERBATIM_TURN_{idx}: critical state detail #{idx}"
        for idx in range(1, 7)
    ]

    turns: list[TranscriptTurn] = [
        TranscriptTurn(role="user", content=first_user_marker, token_count=20),
        TranscriptTurn(role="assistant", content=first_assistant_marker, token_count=20),
    ]
    # Add bulky middle tool outputs totaling ~115,000+ tokens (~460,000+ chars) with leaked secrets
    bulky_chunk = (
        f"VERBOSE_TOOL_LOG_LINE status=200 key={raw_anthropic_secret} opencode={raw_extra_secret} "
        + ("logdata " * 400)
    )
    for idx in range(150):
        turns.append(
            TranscriptTurn(
                role="tool",
                tool_name=f"run_diagnostic_{idx % 5}",
                content=f"[tool #{idx}] {bulky_chunk}",
                token_count=800,
            )
        )
    # Add verbatim last 6 turns
    for idx, marker in enumerate(last_six_markers):
        turns.append(
            TranscriptTurn(
                role="user" if idx % 2 == 0 else "assistant",
                content=marker,
                token_count=30,
            )
        )

    raw_total_tokens = sum(estimate_tokens(t.content) for t in turns)
    assert raw_total_tokens >= 115_000, f"Expected >= 115k tokens in test input, got {raw_total_tokens}"

    adapter = _make_adapter(
        tmp_path,
        session_id="sess-overflow-01",
        transcript=turns,
        usage=TokenUsage(context_tokens=raw_total_tokens, context_limit=128_000),
    )
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    captured_payloads: list[str] = []

    async def capture_synth(messages: list[dict[str, str]]) -> str:
        combined = "\n".join(m["content"] for m in messages)
        captured_payloads.append(combined)
        # Also simulate LLM accidentally echoing a secret to verify pre-disk scrubbing
        return VALID_HANDOFF_MARKDOWN + f"\nRef: {raw_anthropic_secret}\n"

    service = HandoffService(db, registry, run_manager, settings, synthesizer=capture_synth)
    try:
        record = await service.create_handoff("toy", "sess-overflow-01")
        assert len(captured_payloads) == 1
        sent_payload = captured_payloads[0]

        # Payload sent to synthesizer LLM MUST be strictly below 75% threshold (96,000 tokens)
        sent_tokens = estimate_tokens(sent_payload)
        assert sent_tokens < 96_000, f"Expected compacted payload < 96,000 tokens, got {sent_tokens}"
        assert len(sent_payload) // 4 < 96_000

        # Preserves first 2 user/assistant turns
        assert first_user_marker in sent_payload
        assert first_assistant_marker in sent_payload

        # Preserves verbatim last 6 turns (with any secret redacted)
        for idx, marker in enumerate(last_six_markers, start=1):
            expected = marker.replace(raw_anthropic_secret, "[REDACTED]")
            assert expected in sent_payload, f"Missing recent verbatim turn {idx}"

        # Scrubbed pre-egress: raw secret NEVER leaves host, [REDACTED] present
        assert raw_anthropic_secret not in sent_payload
        assert raw_extra_secret not in sent_payload
        assert "[REDACTED]" in sent_payload

        # Scrubbed pre-disk as well: written handoff file & record contain no raw secrets
        assert raw_anthropic_secret not in record.markdown
        assert raw_anthropic_secret not in Path(record.file_path).read_text(encoding="utf-8")
    finally:
        await service.aclose()
        await run_manager.aclose()


async def test_auto_resume_handoff_aborts_without_archiving_on_synthesis_failure(
    tmp_path: Path,
) -> None:
    """Review Focus #4b: 502 or missing headings MUST abort before archiving or creating files."""
    # Case A: Both OpenCode Go and OpenRouter return HTTP 502
    settings_a = _make_settings(tmp_path / "case_a")
    db_a = Database(settings_a.db_path)
    await db_a.init()

    adapter_a = _make_adapter(tmp_path / "case_a", session_id="sess-abort-502")
    registry_a = {adapter_a.spec.id: adapter_a}
    run_manager_a = RunManager(db_a, registry_a, settings_a)

    def fail_502_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(502, json={"error": "upstream bad gateway"})

    http_a = httpx.AsyncClient(transport=httpx.MockTransport(fail_502_handler))
    service_a = HandoffService(db_a, registry_a, run_manager_a, settings_a, http_client=http_a)
    try:
        seen_events_a: list[dict[str, Any]] = []
        with pytest.raises(HandoffSynthesisError):
            async for ev in service_a.auto_resume_with_handoff("toy", "sess-abort-502"):
                seen_events_a.append(ev)

        # Must fail during Phase 1 before Phase 2/3/4
        assert [ev["phase"] for ev in seen_events_a] == [1]
        assert adapter_a.sessions[0].archived is False
        assert adapter_a.archived_calls == []
        assert adapter_a.created_sessions == []
        assert adapter_a.started_prompts == []

        handoffs_dir_a = adapter_a.spec.host_home / "handoffs"
        if handoffs_dir_a.exists():
            assert list(handoffs_dir_a.iterdir()) == []

        async with db_a.connect() as conn:
            count_row = await (await conn.execute("SELECT COUNT(*) FROM handoffs")).fetchone()
        assert int(count_row[0]) == 0
    finally:
        await http_a.aclose()
        await service_a.aclose()
        await run_manager_a.aclose()

    # Case B: Synthesizer returns markdown missing required headings (e.g. missing # 4 and # 5)
    settings_b = _make_settings(tmp_path / "case_b")
    db_b = Database(settings_b.db_path)
    await db_b.init()

    adapter_b = _make_adapter(tmp_path / "case_b", session_id="sess-abort-headings")
    registry_b = {adapter_b.spec.id: adapter_b}
    run_manager_b = RunManager(db_b, registry_b, settings_b)

    async def broken_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return (
            "# 1. Active Objective\nDo something.\n\n"
            "# 2. Verified Completed Work & Current State\nHalfway there.\n\n"
            "# 3. Key Decisions & Rejected Approaches\nNone.\n"
        )

    service_b = HandoffService(db_b, registry_b, run_manager_b, settings_b, synthesizer=broken_synth)
    try:
        seen_events_b: list[dict[str, Any]] = []
        with pytest.raises(HandoffValidationError):
            async for ev in service_b.auto_resume_with_handoff("toy", "sess-abort-headings"):
                seen_events_b.append(ev)

        assert [ev["phase"] for ev in seen_events_b] == [1]
        assert adapter_b.sessions[0].archived is False
        assert adapter_b.archived_calls == []
        assert adapter_b.created_sessions == []
        assert adapter_b.started_prompts == []

        handoffs_dir_b = adapter_b.spec.host_home / "handoffs"
        if handoffs_dir_b.exists():
            assert list(handoffs_dir_b.iterdir()) == []

        async with db_b.connect() as conn:
            count_row = await (await conn.execute("SELECT COUNT(*) FROM handoffs")).fetchone()
        assert int(count_row[0]) == 0
    finally:
        await service_b.aclose()
        await run_manager_b.aclose()


async def test_auto_resume_handoff_archives_creates_linked_session_and_starts_seed_run(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    source_sid = "sess-parent-001"
    adapter = _make_adapter(tmp_path, session_id=source_sid)
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    async def good_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return VALID_HANDOFF_MARKDOWN

    service = HandoffService(db, registry, run_manager, settings, synthesizer=good_synth)
    try:
        events: list[dict[str, Any]] = []
        async for ev in service.auto_resume_with_handoff("toy", source_sid):
            events.append(ev)

        # Must stream 4 phases in strict order 1 -> 2 -> 3 -> 4 plus final completion payload
        phase_events = [ev for ev in events if ev.get("event") == "handoff.phase"]
        assert [ev["phase"] for ev in phase_events] == [1, 2, 3, 4]

        final_ev = events[-1]
        assert final_ev["event"] == "handoff.completed"
        handoff_id = final_ev["handoff_id"]
        new_session_id = final_ev["new_session_id"]
        seed_run_id = final_ev["seed_run_id"]
        assert handoff_id
        assert new_session_id and new_session_id != source_sid
        assert seed_run_id

        # Old session is archived=True (never deleted!)
        all_sessions = await adapter.list_sessions(include_archived=True)
        old_sess = next((s for s in all_sessions if s.id == source_sid), None)
        new_sess = next((s for s in all_sessions if s.id == new_session_id), None)
        assert old_sess is not None
        assert old_sess.archived is True
        assert new_sess is not None
        assert new_sess.archived is False
        assert new_sess.parent_session_id == source_sid

        # Wait briefly for seed run background task to finish
        run_events = [ev async for ev in run_manager.subscribe(seed_run_id)]
        assert any(ev_type == "run.completed" for _, ev_type, _ in run_events)

        # Turn 1 seed prompt started on new_session_id asking for concise 3-bullet readiness confirmation
        assert len(adapter.started_prompts) == 1
        prompt_sid, seed_prompt = adapter.started_prompts[0]
        assert prompt_sid == new_session_id
        assert "3-bullet" in seed_prompt.lower() or "3 bullet" in seed_prompt.lower()
        assert "# 1. Active Objective" in seed_prompt
        assert "# 5. Immediate Next Actions" in seed_prompt

        # DB handoff row linked to target_session_id
        async with db.connect() as conn:
            row = await (
                await conn.execute("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            ).fetchone()
        assert row is not None
        assert str(row["mode"]) == "auto_resume"
        assert str(row["source_session_id"]) == source_sid
        assert str(row["target_session_id"]) == new_session_id
        assert Path(str(row["file_path"])).is_file()
    finally:
        await service.aclose()
        await run_manager.aclose()


async def test_synthesizer_falls_back_from_opencode_to_openrouter(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    adapter = _make_adapter(tmp_path, session_id="sess-fallback-01")
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    seen_requests: list[tuple[str, str]] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), str(body.get("model", ""))))
        if "opencode.example" in str(request.url):
            return httpx.Response(502, text="opencode temporarily unavailable")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": VALID_HANDOFF_MARKDOWN}}
                ]
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(fallback_handler))
    service = HandoffService(db, registry, run_manager, settings, http_client=http_client)
    try:
        record = await service.create_handoff("toy", "sess-fallback-01")
        assert len(seen_requests) == 2
        assert seen_requests[0] == (
            "https://opencode.example/v1/chat/completions",
            "deepseek-v4.1-flash",
        )
        assert seen_requests[1] == (
            "https://openrouter.example/v1/chat/completions",
            "google/gemini-3.8-flash",
        )
        assert Path(record.file_path).is_file()
    finally:
        await http_client.aclose()
        await service.aclose()
        await run_manager.aclose()


async def test_handoff_falls_back_to_upload_dir_when_agent_home_unwritable(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    # Point host_home to a regular file so host_home/handoffs cannot be created (OSError/NotADirectoryError)
    blocker_file = tmp_path / "not-a-directory"
    blocker_file.write_text("file-blocking-dir", encoding="utf-8")

    adapter = _make_adapter(tmp_path, session_id="sess-fallback-dir", host_home=blocker_file)
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    async def good_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return VALID_HANDOFF_MARKDOWN

    service = HandoffService(db, registry, run_manager, settings, synthesizer=good_synth)
    try:
        record = await service.create_handoff("toy", "sess-fallback-dir")
        file_path = Path(record.file_path)
        expected_fallback = (settings.upload_dir / "handoffs" / "toy").resolve()
        assert file_path.is_file()
        assert file_path.parent.resolve() == expected_fallback
    finally:
        await service.aclose()
        await run_manager.aclose()


async def test_handoff_routes_manual_auto_resume_list_get_and_put(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(db, "admin", "StrongPassphrase!123", totp_secret=secret)

    adapter = _make_adapter(tmp_path, session_id="sess-route-01")
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    async def good_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return VALID_HANDOFF_MARKDOWN

    handoff_service = HandoffService(db, registry, run_manager, settings, synthesizer=good_synth)
    app = create_app(settings, agent_registry=registry, handoff_service=handoff_service)
    # Reuse the same run_manager so seed runs use the fake adapter consistently
    app.state.run_manager = run_manager

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        # Authenticate via bearer token
        totp_code = pyotp.TOTP(secret).now()
        login_resp = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "StrongPassphrase!123",
                "totp_code": totp_code,
                "client_type": "native",
                "device_name": "pytest",
            },
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 0. Unauthenticated request is rejected with 401
        unauth_resp = await client.get("/api/agents/toy/handoffs")
        assert unauth_resp.status_code == 401

        # 1. Manual handoff (Button 1)
        manual_resp = await client.post(
            "/api/agents/toy/sessions/sess-route-01/handoff",
            json={"mode": "manual"},
            headers=headers,
        )
        assert manual_resp.status_code == 200, manual_resp.text
        manual_data = manual_resp.json()
        handoff_id = manual_data["id"]
        assert manual_data["handoff_id"] == handoff_id
        assert manual_data["mode"] == "manual"
        assert adapter.sessions[0].archived is False

        # 2. List agent handoffs
        list_resp = await client.get("/api/agents/toy/handoffs", headers=headers)
        assert list_resp.status_code == 200
        items = list_resp.json()["handoffs"]
        assert len(items) == 1
        assert items[0]["id"] == handoff_id

        # 3. Get single handoff
        get_resp = await client.get(f"/api/handoffs/{handoff_id}", headers=headers)
        assert get_resp.status_code == 200
        assert get_resp.json()["markdown"] == manual_data["markdown"]

        # 4. PUT handoff rejects invalid markdown missing headings (400)
        bad_put = await client.put(
            f"/api/handoffs/{handoff_id}",
            json={"markdown": "# 1. Active Objective\nMissing the other 4 sections."},
            headers=headers,
        )
        assert bad_put.status_code == 400

        # 5. PUT handoff updates markdown atomically on disk + SHA-256 + DB
        edited_md = VALID_HANDOFF_MARKDOWN.replace("22:00 UTC", "23:30 UTC")
        put_resp = await client.put(
            f"/api/handoffs/{handoff_id}",
            json={"markdown": edited_md},
            headers=headers,
        )
        assert put_resp.status_code == 200
        updated = put_resp.json()
        assert "23:30 UTC" in updated["markdown"]
        assert updated["sha256"] != manual_data["sha256"]
        assert Path(updated["file_path"]).read_text(encoding="utf-8") == updated["markdown"]

        # 6. Auto-resume SSE handoff (Button 2)
        sse_resp = await client.post(
            "/api/agents/toy/sessions/sess-route-01/handoff",
            json={"mode": "auto_resume"},
            headers=headers,
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers.get("content-type", "")
        parsed_events = _parse_sse_events(sse_resp.text)
        phase_nums = [data["phase"] for name, data in parsed_events if name == "handoff.phase"]
        assert phase_nums == [1, 2, 3, 4]
        done_name, done_data = parsed_events[-1]
        assert done_name == "handoff.completed"
        assert done_data["handoff_id"]
        assert done_data["new_session_id"]
        assert done_data["seed_run_id"]
        assert adapter.sessions[0].archived is True

        # 7. Auto-resume SSE failure emits handoff.failed without archiving source session
        second_sid = done_data["new_session_id"]

        async def exploding_synth(messages: list[dict[str, str]]) -> str:
            del messages
            raise RuntimeError(f"upstream error leaking {settings.opencode_api_key}")

        handoff_service._synthesizer = exploding_synth
        fail_sse = await client.post(
            f"/api/agents/toy/sessions/{second_sid}/handoff",
            json={"mode": "auto_resume"},
            headers=headers,
        )
        assert fail_sse.status_code == 200
        fail_events = _parse_sse_events(fail_sse.text)
        assert fail_events[0][0] == "handoff.phase"
        assert fail_events[0][1]["phase"] == 1
        assert fail_events[-1][0] == "handoff.failed"
        assert settings.opencode_api_key not in fail_events[-1][1]["error"]
        assert "[REDACTED]" in fail_events[-1][1]["error"]
        second_sess = next(s for s in adapter.sessions if s.id == second_sid)
        assert second_sess.archived is False

    await app.state.media_service.aclose()
    await handoff_service.aclose()
    await run_manager.aclose()


async def test_crlf_fenced_synthesis_and_put_update_normalize_and_validate(
    tmp_path: Path,
) -> None:
    """CRLF/CR line endings in fenced LLM output or PUT updates must normalize and validate cleanly."""
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    adapter = _make_adapter(tmp_path, session_id="sess-crlf-01")
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    crlf_fenced = (
        "```markdown\r\n"
        + VALID_HANDOFF_MARKDOWN.replace("\n", "\r\n")
        + "\r\n```"
    )

    async def crlf_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return crlf_fenced

    service = HandoffService(db, registry, run_manager, settings, synthesizer=crlf_synth)
    try:
        record = await service.create_handoff("toy", "sess-crlf-01")
        assert "\r" not in record.markdown
        assert record.markdown.startswith("# 1. Active Objective\n")
        disk_bytes = Path(record.file_path).read_bytes()
        assert b"\r" not in disk_bytes
        assert hashlib.sha256(disk_bytes).hexdigest() == record.sha256

        # Also verify CRLF edits via update_handoff normalize cleanly before validation & hashing
        crlf_edited = VALID_HANDOFF_MARKDOWN.replace("22:00 UTC", "23:45 UTC").replace("\n", "\r\n")
        updated = await service.update_handoff(record.id, crlf_edited)
        assert "\r" not in updated.markdown
        assert "23:45 UTC" in updated.markdown
        updated_bytes = Path(updated.file_path).read_bytes()
        assert b"\r" not in updated_bytes
        assert hashlib.sha256(updated_bytes).hexdigest() == updated.sha256
    finally:
        await service.aclose()
        await run_manager.aclose()


async def test_auto_resume_keeps_source_unarchived_if_create_session_fails(
    tmp_path: Path,
) -> None:
    """If create_session raises during Phase 3, source session MUST remain unarchived."""
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.init()

    source_sid = "sess-create-fail-01"
    adapter = _make_adapter(tmp_path, session_id=source_sid)

    async def failing_create_session(
        title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        del title, parent_session_id
        raise RuntimeError("upstream create_session failed")

    adapter.create_session = failing_create_session  # type: ignore[method-assign]
    registry = {adapter.spec.id: adapter}
    run_manager = RunManager(db, registry, settings)

    async def good_synth(messages: list[dict[str, str]]) -> str:
        del messages
        return VALID_HANDOFF_MARKDOWN

    service = HandoffService(db, registry, run_manager, settings, synthesizer=good_synth)
    try:
        seen_phases: list[int] = []
        with pytest.raises(RuntimeError, match="upstream create_session failed"):
            async for ev in service.auto_resume_with_handoff("toy", source_sid):
                if ev.get("event") == "handoff.phase":
                    seen_phases.append(int(ev["phase"]))

        assert seen_phases == [1, 2, 3]
        assert adapter.sessions[0].archived is False
        assert adapter.archived_calls == []
        assert adapter.started_prompts == []
    finally:
        await service.aclose()
        await run_manager.aclose()


def test_atomic_write_verified_chmods_and_chowns_handoff_dir_as_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When running as root under UMask=0027, created handoffs/ dir must get 0750 + agent uid:gid."""
    import os
    import stat

    from app.services.handoff import _atomic_write_verified

    agent_home = tmp_path / "toy-home"
    agent_home.mkdir()
    handoffs_dir = agent_home / "handoffs"
    target_file = handoffs_dir / "HANDOFF_test.md"
    expected_sha = hashlib.sha256(VALID_HANDOFF_MARKDOWN.encode("utf-8")).hexdigest()

    chown_calls: list[tuple[Path, int, int]] = []

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        os,
        "chown",
        lambda path, uid, gid: chown_calls.append((Path(path), uid, gid)),
    )

    _atomic_write_verified(
        target_file,
        VALID_HANDOFF_MARKDOWN,
        expected_sha,
        uid=10000,
        gid=10000,
    )

    assert handoffs_dir.is_dir()
    assert stat.S_IMODE(handoffs_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o640

    # Both the created handoffs directory and the written file must be chowned to agent uid:gid
    assert (handoffs_dir, 10000, 10000) in chown_calls
    file_chowns = [c for c in chown_calls if c[0].parent == handoffs_dir]
    assert len(file_chowns) == 1
    assert file_chowns[0][1:] == (10000, 10000)




def test_extract_objective_title_strips_inline_markdown() -> None:
    from app.services.handoff import _extract_objective_title

    md = (
        "# 1. Active Objective\n"
        "- Confirm session liveness for **Toy** (`toy`, [docs](https://example.com)) cleanly.\n"
    )
    title = _extract_objective_title(md, "api_123456")
    assert "**" not in title
    assert "`" not in title
    assert "https://example.com" not in title
    assert title.startswith("Resumed: Confirm session liveness for Toy")
