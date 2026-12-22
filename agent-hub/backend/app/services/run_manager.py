"""Disconnect-resilient background run engine with SQLite event persistence & replay."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.adapters.base import (
    AgentAdapter,
    AgentOfflineError,
    AgentUpstreamError,
    AttachmentRef,
    RunStreamEvent,
    validate_approval_choice,
)
from app.adapters.ops_copilot import STEP_UP_TOOLS
from app.auth import record_audit
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets

_TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed"})
_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})


class UnknownAgentError(LookupError):
    """Raised when an operation targets an unregistered agent_id."""


class UnknownRunError(LookupError):
    """Raised when an operation targets an unknown run_id."""


def validate_session_id(session_id: str) -> str:
    """Validate that a session_id is non-empty and free of path traversal characters."""
    if not isinstance(session_id, str):
        raise ValueError("Invalid session_id")
    cleaned = session_id.strip()
    if (
        not cleaned
        or len(cleaned) > 128
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned in {".", ".."}
    ):
        raise ValueError(f"Invalid session_id: {session_id!r}")
    return cleaned


@dataclass(frozen=True, slots=True)
class _RunEventRecord:
    seq: int
    event_type: str
    data: dict[str, Any]


class _RunState:
    def __init__(
        self,
        run_id: str,
        agent_id: str,
        session_id: str,
        *,
        ring_limit: int = 2048,
    ) -> None:
        self.run_id = run_id
        self.agent_id = agent_id
        self.session_id = session_id
        self.condition = asyncio.Condition()
        self.last_seq: int = 0
        self.terminal: bool = False
        self.status: str = "running"
        self.stop_requested: bool = False
        self.ring: deque[_RunEventRecord] = deque(maxlen=ring_limit)
        self.task: asyncio.Task[None] | None = None
        self.approval_requirements: dict[str, bool] = {}
        self.pending_approvals: dict[str, dict[str, Any]] = {}
        self.started_at: float = time.time()
        self.prompt_preview: str = ""
        self.current_tool: str = ""


class RunManager:
    """Coordinates background agent runs, sequential SQLite event logs, and SSE replay."""

    def __init__(
        self,
        db: Database,
        registry: Mapping[str, AgentAdapter],
        settings: Settings | None = None,
        *,
        keepalive_interval_s: float = 15.0,
        ring_limit: int = 2048,
        max_cached_runs: int = 256,
        event_bus: Any = None,
    ) -> None:
        self._db = db
        self._registry = registry
        self._settings = settings
        self.keepalive_interval_s = keepalive_interval_s
        self._ring_limit = max(16, ring_limit)
        self._max_cached_runs = max(16, max_cached_runs)
        self._runs: dict[str, _RunState] = {}
        self._event_bus = event_bus

    def bind_event_bus(self, event_bus: Any) -> None:
        self._event_bus = event_bus

    async def _emit_bus(
        self,
        topic: str,
        kind: str,
        payload: dict[str, Any],
        *,
        agent_id: str = "",
        session_id: str = "",
        run_id: str = "",
    ) -> None:
        if self._event_bus is None:
            return
        try:
            await self._event_bus.publish(
                topic,
                kind,
                payload,
                agent_id=agent_id,
                session_id=session_id,
                run_id=run_id,
            )
        except Exception:
            pass

    def list_active_runs(self) -> list[dict[str, Any]]:
        """Return currently running/in-flight runs across the entire fleet."""
        out: list[dict[str, Any]] = []
        for st in self._runs.values():
            if st.terminal:
                continue
            out.append(
                {
                    "run_id": st.run_id,
                    "agent_id": st.agent_id,
                    "session_id": st.session_id,
                    "status": "awaiting_approval" if st.pending_approvals else st.status,
                    "prompt_preview": st.prompt_preview,
                    "current_tool": st.current_tool,
                    "started_at": st.started_at,
                    "pending_approval_count": len(st.pending_approvals),
                }
            )
        out.sort(key=lambda item: float(item["started_at"]), reverse=True)
        return out

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        """Return all pending HITL tool approvals across Hermes, C99, and Ops."""
        out: list[dict[str, Any]] = []
        for st in self._runs.values():
            if st.terminal:
                continue
            for item in st.pending_approvals.values():
                out.append(dict(item))
        out.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        return out

    def _extra_secrets(self) -> tuple[str, ...]:
        if self._settings is None:
            return ()
        return self._settings.configured_secrets()

    def _scrub_str(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self._extra_secrets())

    def _scrub_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._scrub_str(value)
        if isinstance(value, dict):
            return {str(k): self._scrub_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub_value(v) for v in value]
        return value

    def _prune_finished_runs(self) -> None:
        if len(self._runs) <= self._max_cached_runs:
            return
        finished_ids = [
            rid for rid, st in self._runs.items() if st.terminal and (st.task is None or st.task.done())
        ]
        excess = len(self._runs) - self._max_cached_runs
        for rid in finished_ids[:excess]:
            self._runs.pop(rid, None)

    async def recover_stale_runs(self) -> int:
        """Mark any leftover 'running' DB rows from a prior process as failed with a terminal event."""
        now = time.time()
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id FROM runs WHERE status = 'running'"
                )
            ).fetchall()
            if not rows:
                return 0
            recovered = 0
            err_msg = "hub restarted before run completed"
            payload_json = json.dumps(
                {"error": err_msg, "message": err_msg}, separators=(",", ":")
            )
            for row in rows:
                rid = str(row["id"])
                if rid in self._runs and not self._runs[rid].terminal:
                    continue
                seq_row = await (
                    await conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_events WHERE run_id = ?",
                        (rid,),
                    )
                ).fetchone()
                next_seq = int(seq_row["max_seq"] if seq_row else 0) + 1
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO run_events (run_id, seq, event_type, data_json, created_at)
                    VALUES (?, ?, 'run.failed', ?, ?)
                    """,
                    (rid, next_seq, payload_json, now),
                )
                await conn.execute(
                    """
                    UPDATE runs
                    SET status = 'failed', error = ?, updated_at = ?, completed_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (err_msg, now, now, rid),
                )
                recovered += 1
            await conn.commit()
            return recovered

    async def start_run(
        self,
        agent_id: str,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> str:
        """Persist a new run record, launch background execution, and return `run_id`."""
        adapter = self._registry.get(agent_id)
        if adapter is None:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")
        clean_sid = validate_session_id(session_id)
        effective_run_id = run_id or uuid.uuid4().hex
        now = time.time()
        prompt_preview = self._scrub_str(prompt)[:200]

        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO runs (
                    id, agent_id, session_id, status, upstream_run_id,
                    prompt_preview, error, created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, 'running', '', ?, '', ?, ?, NULL)
                """,
                (effective_run_id, agent_id, clean_sid, prompt_preview, now, now),
            )
            await conn.commit()

        state = _RunState(
            run_id=effective_run_id,
            agent_id=agent_id,
            session_id=clean_sid,
            ring_limit=self._ring_limit,
        )
        state.started_at = now
        state.prompt_preview = prompt_preview
        self._runs[effective_run_id] = state
        self._prune_finished_runs()
        await self._emit_bus(
            "runs",
            "run.started",
            {
                "run_id": effective_run_id,
                "agent_id": agent_id,
                "session_id": clean_sid,
                "prompt_preview": prompt_preview,
                "started_at": now,
            },
            agent_id=agent_id,
            session_id=clean_sid,
            run_id=effective_run_id,
        )
        state.task = asyncio.create_task(
            self._execute_run(state, adapter, clean_sid, prompt, list(attachments)),
            name=f"run-{agent_id}-{effective_run_id[:8]}",
        )
        return effective_run_id

    async def _persist_and_publish(
        self,
        state: _RunState,
        event_type: str,
        data: dict[str, Any],
        *,
        terminal_status: str | None = None,
        error_text: str = "",
    ) -> None:
        clean_type = event_type.replace("\r", "").replace("\n", "").strip() or "text.delta"
        seq = state.last_seq + 1
        now = time.time()
        encoded_json = json.dumps(data, separators=(",", ":"), default=str, ensure_ascii=False)

        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO run_events (run_id, seq, event_type, data_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (state.run_id, seq, clean_type, encoded_json, now),
            )
            if terminal_status is not None:
                await conn.execute(
                    """
                    UPDATE runs
                    SET status = ?, error = ?, updated_at = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (terminal_status, error_text, now, now, state.run_id),
                )
            else:
                await conn.execute(
                    "UPDATE runs SET updated_at = ? WHERE id = ?",
                    (now, state.run_id),
                )
            await conn.commit()

        record = _RunEventRecord(seq=seq, event_type=clean_type, data=data)
        async with state.condition:
            state.ring.append(record)
            state.last_seq = seq
            if clean_type == "tool.started":
                state.current_tool = str(data.get("name") or data.get("tool") or "").strip()
            elif clean_type == "tool.completed":
                state.current_tool = ""
            elif clean_type == "approval.requested":
                req_id = str(data.get("request_id") or "").strip()
                if req_id:
                    needs_step_up = bool(data.get("requires_step_up", False))
                    if state.agent_id == "ops" and data.get("tool") in STEP_UP_TOOLS:
                        needs_step_up = True
                    state.approval_requirements[req_id] = needs_step_up
                    state.pending_approvals[req_id] = {
                        "run_id": state.run_id,
                        "agent_id": state.agent_id,
                        "session_id": state.session_id,
                        "request_id": req_id,
                        "tool": str(data.get("tool") or data.get("name") or "tool"),
                        "args": data.get("args", {}),
                        "requires_step_up": needs_step_up,
                        "created_at": now,
                    }
            if terminal_status is not None:
                state.terminal = True
                state.status = terminal_status
                state.current_tool = ""
                state.pending_approvals.clear()
            state.condition.notify_all()

        if clean_type == "approval.requested":
            await self._emit_bus(
                "approvals",
                "approval.requested",
                {
                    "run_id": state.run_id,
                    "agent_id": state.agent_id,
                    "session_id": state.session_id,
                    "request_id": str(data.get("request_id") or ""),
                    "tool": str(data.get("tool") or data.get("name") or "tool"),
                    "requires_step_up": bool(data.get("requires_step_up", False)),
                },
                agent_id=state.agent_id,
                session_id=state.session_id,
                run_id=state.run_id,
            )
        elif clean_type == "tool.started":
            await self._emit_bus(
                "runs",
                "tool.started",
                {
                    "run_id": state.run_id,
                    "agent_id": state.agent_id,
                    "session_id": state.session_id,
                    "tool": state.current_tool,
                },
                agent_id=state.agent_id,
                session_id=state.session_id,
                run_id=state.run_id,
            )
        elif terminal_status is not None:
            await self._emit_bus(
                "runs",
                clean_type,
                {
                    "run_id": state.run_id,
                    "agent_id": state.agent_id,
                    "session_id": state.session_id,
                    "status": terminal_status,
                    "error": error_text,
                },
                agent_id=state.agent_id,
                session_id=state.session_id,
                run_id=state.run_id,
            )

    async def _mark_cancelled_best_effort(self, state: _RunState) -> None:
        err_msg = "run cancelled on shutdown"
        try:
            await self._persist_and_publish(
                state,
                "run.failed",
                {"error": err_msg, "message": err_msg},
                terminal_status="cancelled",
                error_text=err_msg,
            )
        except Exception:
            async with state.condition:
                state.terminal = True
                state.status = "cancelled"
                state.condition.notify_all()

    async def _execute_run(
        self,
        state: _RunState,
        adapter: AgentAdapter,
        session_id: str,
        prompt: str,
        attachments: list[AttachmentRef],
    ) -> None:
        saw_terminal = False
        try:
            async with contextlib.aclosing(
                adapter.stream_turn(
                    session_id,
                    prompt,
                    attachments,
                    run_id=state.run_id,
                )
            ) as stream:
                async for raw_event in stream:
                    event_type = str(raw_event.event_type or "").strip() or "text.delta"
                    raw_data = (
                        raw_event.data
                        if isinstance(raw_event.data, dict)
                        else {"value": raw_event.data}
                    )
                    clean_data = self._scrub_value(raw_data)
                    if not isinstance(clean_data, dict):
                        clean_data = {"value": clean_data}

                    if event_type == "approval.requested":
                        clean_data.setdefault("run_id", state.run_id)
                        if state.agent_id == "ops" and clean_data.get("tool") in STEP_UP_TOOLS:
                            clean_data["requires_step_up"] = True

                    if event_type in _TERMINAL_EVENT_TYPES:
                        saw_terminal = True
                        if event_type == "run.completed":
                            await self._persist_and_publish(
                                state,
                                event_type,
                                clean_data,
                                terminal_status="completed",
                            )
                        else:
                            err_text = str(
                                clean_data.get("error")
                                or clean_data.get("message")
                                or "run failed"
                            )
                            await self._persist_and_publish(
                                state,
                                event_type,
                                clean_data,
                                terminal_status="failed",
                                error_text=err_text,
                            )
                        return

                    await self._persist_and_publish(state, event_type, clean_data)

            if not saw_terminal:
                if state.stop_requested:
                    err_msg = "run cancelled"
                    await self._persist_and_publish(
                        state,
                        "run.failed",
                        {"error": err_msg, "message": err_msg},
                        terminal_status="cancelled",
                        error_text=err_msg,
                    )
                else:
                    await self._persist_and_publish(
                        state,
                        "run.completed",
                        {"status": "completed"},
                        terminal_status="completed",
                    )
        except asyncio.CancelledError:
            if not saw_terminal:
                await self._mark_cancelled_best_effort(state)
            raise
        except (AgentOfflineError, AgentUpstreamError) as exc:
            if not saw_terminal:
                safe_err = self._scrub_str(str(exc)) or type(exc).__name__
                status_code = 503 if isinstance(exc, AgentOfflineError) else exc.status_code
                await self._persist_and_publish(
                    state,
                    "run.failed",
                    {"error": safe_err, "message": safe_err, "status_code": status_code},
                    terminal_status="failed",
                    error_text=safe_err,
                )
        except Exception as exc:
            if not saw_terminal:
                safe_err = self._scrub_str(str(exc)) or type(exc).__name__
                await self._persist_and_publish(
                    state,
                    "run.failed",
                    {"error": safe_err, "message": safe_err},
                    terminal_status="failed",
                    error_text=safe_err,
                )
        finally:
            if not state.terminal:
                async with state.condition:
                    state.terminal = True
                    if state.status == "running":
                        state.status = "failed"
                    state.condition.notify_all()

    async def get_run(self, run_id: str) -> dict[str, Any]:
        """Return run metadata or raise `UnknownRunError` if not found."""
        async with self._db.connect() as conn:
            row = await (
                await conn.execute(
                    """
                    SELECT id, agent_id, session_id, status, upstream_run_id,
                           prompt_preview, error, created_at, updated_at, completed_at
                    FROM runs
                    WHERE id = ?
                    """,
                    (run_id,),
                )
            ).fetchone()
            seq_row = await (
                await conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_events WHERE run_id = ?",
                    (run_id,),
                )
            ).fetchone()
        if row is None:
            raise UnknownRunError(f"Unknown run: {run_id!r}")
        return {
            "run_id": str(row["id"]),
            "agent_id": str(row["agent_id"]),
            "session_id": str(row["session_id"]),
            "status": str(row["status"]),
            "error": str(row["error"] or ""),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
            "last_seq": int(seq_row["max_seq"] if seq_row else 0),
        }

    async def _fetch_events_after(
        self, run_id: str, after_seq: int
    ) -> list[tuple[int, str, dict[str, Any]]]:
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT seq, event_type, data_json
                    FROM run_events
                    WHERE run_id = ? AND seq > ?
                    ORDER BY seq ASC
                    """,
                    (run_id, after_seq),
                )
            ).fetchall()
        events: list[tuple[int, str, dict[str, Any]]] = []
        for row in rows:
            try:
                parsed = json.loads(str(row["data_json"]))
                if not isinstance(parsed, dict):
                    parsed = {"value": parsed}
            except ValueError:
                parsed = {}
            events.append((int(row["seq"]), str(row["event_type"]), parsed))
        return events

    async def _subscribe_impl(
        self,
        run_id: str,
        after_seq: int = 0,
        *,
        emit_keepalives: bool = False,
    ) -> AsyncIterator[tuple[int, str, dict[str, Any]] | None]:
        state = self._runs.get(run_id)
        async with self._db.connect() as conn:
            run_row = await (
                await conn.execute(
                    "SELECT status FROM runs WHERE id = ?",
                    (run_id,),
                )
            ).fetchone()
        if run_row is None and state is None:
            raise UnknownRunError(f"Unknown run: {run_id!r}")

        cursor = max(0, int(after_seq))
        initial_events = await self._fetch_events_after(run_id, cursor)
        for seq, ev_type, payload in initial_events:
            if seq > cursor:
                yield (seq, ev_type, payload)
                cursor = seq

        if state is None:
            return

        while True:
            batch: list[_RunEventRecord] = []
            need_db_catchup = False
            timed_out = False

            async with state.condition:
                if state.last_seq > cursor and (
                    not state.ring or state.ring[0].seq > cursor + 1
                ):
                    need_db_catchup = True
                else:
                    batch = [ev for ev in state.ring if ev.seq > cursor]

                if not need_db_catchup and not batch:
                    if state.terminal and cursor >= state.last_seq:
                        return
                    if self.keepalive_interval_s > 0:
                        try:
                            await asyncio.wait_for(
                                state.condition.wait(),
                                timeout=self.keepalive_interval_s,
                            )
                        except TimeoutError:
                            timed_out = True
                    else:
                        await state.condition.wait()

            if need_db_catchup:
                catchup = await self._fetch_events_after(run_id, cursor)
                for seq, ev_type, payload in catchup:
                    if seq > cursor:
                        yield (seq, ev_type, payload)
                        cursor = seq
                continue

            if batch:
                for ev in batch:
                    if ev.seq > cursor:
                        yield (ev.seq, ev.event_type, ev.data)
                        cursor = ev.seq
                continue

            if timed_out and emit_keepalives:
                yield None

    async def subscribe(
        self, run_id: str, after_seq: int = 0
    ) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
        """Yield `(seq, event_type, data)` tuples for `seq > after_seq` until terminal event."""
        async for item in self._subscribe_impl(
            run_id, after_seq=after_seq, emit_keepalives=False
        ):
            if item is not None:
                yield item

    async def stream_sse(
        self, run_id: str, after_seq: int = 0
    ) -> AsyncIterator[tuple[int, str, dict[str, Any]] | None]:
        """Yield `(seq, event_type, data)` events and `None` keepalive ticks for SSE routes."""
        async for item in self._subscribe_impl(
            run_id, after_seq=after_seq, emit_keepalives=True
        ):
            yield item

    async def requires_step_up_for_approval(self, run_id: str, request_id: str) -> bool:
        """Return True if approving `request_id` on `run_id` requires recent step-up MFA."""
        state = self._runs.get(run_id)
        async with self._db.connect() as conn:
            run_row = await (
                await conn.execute("SELECT agent_id FROM runs WHERE id = ?", (run_id,))
            ).fetchone()
            if run_row is None and state is None:
                raise UnknownRunError(f"Unknown run: {run_id!r}")

            agent_id = state.agent_id if state is not None else str(run_row["agent_id"])

            if state is not None and request_id in state.approval_requirements:
                return state.approval_requirements[request_id]

            cop_row = await (
                await conn.execute(
                    "SELECT tool_name FROM copilot_approvals WHERE request_id = ? AND run_id = ?",
                    (request_id, run_id),
                )
            ).fetchone()
            if cop_row is not None:
                return str(cop_row["tool_name"]) in STEP_UP_TOOLS

            ev_rows = await (
                await conn.execute(
                    """
                    SELECT data_json FROM run_events
                    WHERE run_id = ? AND event_type = 'approval.requested'
                    ORDER BY seq DESC
                    """,
                    (run_id,),
                )
            ).fetchall()
            for ev_row in ev_rows:
                try:
                    data = json.loads(str(ev_row["data_json"]))
                except ValueError:
                    continue
                if isinstance(data, dict) and str(data.get("request_id") or "") == request_id:
                    return bool(data.get("requires_step_up", False)) or (
                        agent_id == "ops" and data.get("tool") in STEP_UP_TOOLS
                    )
        return False

    async def submit_approval(
        self,
        run_id: str,
        request_id: str,
        choice: str,
        *,
        user_id: int | None = None,
        username: str = "",
        client_ip: str = "",
    ) -> str:
        """Deliver an operator HITL decision to the owning adapter."""
        normalized_choice = validate_approval_choice(choice)
        clean_req_id = request_id.strip() if isinstance(request_id, str) else ""
        if not clean_req_id:
            raise ValueError("Missing approval request_id")

        run_info = await self.get_run(run_id)
        agent_id = run_info["agent_id"]
        adapter = self._registry.get(agent_id)
        if adapter is None:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")

        sig = inspect.signature(adapter.submit_approval)
        if "user_id" in sig.parameters:
            await adapter.submit_approval(
                run_id, clean_req_id, normalized_choice, user_id=user_id  # type: ignore[call-arg]
            )
        else:
            await adapter.submit_approval(run_id, clean_req_id, normalized_choice)

        async with self._db.connect() as conn:
            await record_audit(
                conn,
                "run.approval",
                user_id=user_id,
                username=username,
                target=run_id,
                ip_address=client_ip,
                detail={
                    "agent_id": agent_id,
                    "request_id": clean_req_id,
                    "choice": normalized_choice,
                },
            )
            await conn.commit()

        state = self._runs.get(run_id)
        if state is not None:
            state.pending_approvals.pop(clean_req_id, None)
        await self._emit_bus(
            "approvals",
            "approval.resolved",
            {
                "run_id": run_id,
                "agent_id": agent_id,
                "request_id": clean_req_id,
                "choice": normalized_choice,
            },
            agent_id=agent_id,
            session_id=str(run_info.get("session_id") or ""),
            run_id=run_id,
        )
        return normalized_choice

    async def stop_run(
        self,
        run_id: str,
        *,
        user_id: int | None = None,
        username: str = "",
        client_ip: str = "",
    ) -> str:
        """Request cooperative cancellation of a run via its owning adapter."""
        run_info = await self.get_run(run_id)
        state = self._runs.get(run_id)
        if run_info["status"] in _TERMINAL_RUN_STATUSES or (state is not None and state.terminal):
            return str(state.status if state is not None and state.terminal else run_info["status"])

        agent_id = run_info["agent_id"]
        adapter = self._registry.get(agent_id)
        if adapter is None:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")

        if state is not None:
            state.stop_requested = True

        await adapter.stop_run(run_id)

        async with self._db.connect() as conn:
            await record_audit(
                conn,
                "run.stop",
                user_id=user_id,
                username=username,
                target=run_id,
                ip_address=client_ip,
                detail={"agent_id": agent_id},
            )
            await conn.commit()
        return "stopping"

    async def aclose(self) -> None:
        """Cooperatively stop and drain all active background run tasks on shutdown."""
        active_states = [
            st for st in self._runs.values() if st.task is not None and not st.task.done()
        ]
        for state in active_states:
            state.stop_requested = True
            adapter = self._registry.get(state.agent_id)
            if adapter is not None:
                try:
                    await asyncio.wait_for(adapter.stop_run(state.run_id), timeout=1.0)
                except Exception:
                    pass

        active_tasks = [st.task for st in active_states if st.task is not None and not st.task.done()]
        if active_tasks:
            _, pending = await asyncio.wait(active_tasks, timeout=0.25)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
