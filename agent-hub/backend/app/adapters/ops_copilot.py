"""Hardened Ops Copilot v4 adapter with enum-locked tools, step-up HITL, and LLM ladder."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any

import httpx

from app.adapters.base import (
    AgentAdapter,
    AgentSpec,
    AgentStatus,
    AgentUpstreamError,
    AttachmentRef,
    RunStreamEvent,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
    format_attachments_text,
    sanitize_upload_filename,
    validate_approval_choice,
)
from app.adapters.hermes import HERMES_CONTAINER_NAMES
from app.auth import record_audit
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets

ALLOWED_RESTART_AGENTS: tuple[str, ...] = (
    "toy",
    "old",
    "coin",
    "candy",
    "pencil",
    "belya",
    "almaz",
)
ALLOWED_HERMES_CRON_AGENTS: tuple[str, ...] = ("toy", "old", "coin", "candy", "pencil")
ALL_OPS_AGENT_IDS: tuple[str, ...] = (*ALLOWED_RESTART_AGENTS, "ops")
ALLOWED_CRON_ACTIONS: tuple[str, ...] = ("pause", "resume", "run")

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_vps_metrics",
        "get_fleet_status",
        "get_agent_logs",
        "list_all_crons",
        "get_inbox_alerts",
        "get_caddy_tls_status",
        "get_audit_log",
    }
)
APPROVAL_TOOLS: frozenset[str] = frozenset({"restart_agent", "control_hermes_cron"})
STEP_UP_TOOLS: frozenset[str] = frozenset({"reload_caddy", "prune_dangling_images"})
FORBIDDEN_TOOLS: frozenset[str] = frozenset({"host_shell", "vps_reboot", "volume_prune"})

DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"
DEFAULT_OPENROUTER_MODEL = "google/gemini-3.8-flash"
DEFAULT_APPROVAL_TTL_SECONDS = 600.0

_SYSTEM_PROMPT = (
    "You are Ops Copilot v4 for Sovereign Agent Hub. "
    "You can inspect VPS metrics, fleet status, allowlisted agent logs, 4-layer crons, "
    "briefing inbox alerts, Caddy TLS status, and audit logs. "
    "Destructive or mutating actions (`restart_agent`, `control_hermes_cron`, "
    "`reload_caddy`, `prune_dangling_images`) strictly require operator approval via ApprovalCard. "
    "Arbitrary host shells, VPS reboots, and volume prunes do not exist."
)

_OPS_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS ops_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ops_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES ops_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_name TEXT,
    token_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_messages_session ON ops_messages(session_id, id);
"""

OP_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "get_vps_metrics",
            "description": "Read current VPS CPU, load, memory, swap, disk, and container telemetry.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fleet_status",
            "description": "Read live health and connectivity across the 8 fleet agents.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_agent_logs",
            "description": "Fetch recent tail logs for one allowlisted agent.",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string", "enum": list(ALL_OPS_AGENT_IDS)},
                    "lines": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                },
                "required": ["agent_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_all_crons",
            "description": "List normalized scheduled tasks across hermes, c99, systemd, and host_cron.",
            "parameters": {
                "type": "object",
                "properties": {
                    "layer": {"type": "string", "enum": ["hermes", "c99", "systemd", "host_cron"]},
                    "owner": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_inbox_alerts",
            "description": "Read recent proactive briefing and alert items from the hub inbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "unread_only": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_caddy_tls_status",
            "description": "Inspect sophia-caddy reverse proxy and TLS health.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_audit_log",
            "description": "Read recent security audit log events from the hub database.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restart_agent",
            "description": "Restart one allowlisted fleet agent (requires operator ApprovalCard).",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string", "enum": list(ALLOWED_RESTART_AGENTS)},
                },
                "required": ["agent_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_hermes_cron",
            "description": "Pause, resume, or trigger a Hermes scheduled job (requires operator ApprovalCard).",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string", "enum": list(ALLOWED_HERMES_CRON_AGENTS)},
                    "job_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "action": {"type": "string", "enum": list(ALLOWED_CRON_ACTIONS)},
                },
                "required": ["agent_id", "job_id", "action"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reload_caddy",
            "description": "Reload Caddy configuration safely (requires step-up ApprovalCard).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prune_dangling_images",
            "description": "Prune dangling Docker images only (requires step-up ApprovalCard).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
)


def _clamp_int(value: Any, *, default: int, minimum: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Invalid integer for {label}: {value!r}")
    return max(minimum, min(maximum, value))


def _validate_safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Invalid {label}: expected string")
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > 128
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
    ):
        raise ValueError(f"Unsafe or empty {label}: {value!r}")
    return cleaned


def validate_ops_tool_call(
    tool_name: str, args: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    """Strictly validate Ops Copilot v4 tool names and enum-locked arguments."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("Missing Ops Copilot tool name")
    name = tool_name.strip()
    if name in FORBIDDEN_TOOLS:
        raise ValueError(f"Tool {name!r} is permanently disabled in Ops Copilot v4")

    allowed_tools = READ_ONLY_TOOLS | APPROVAL_TOOLS | STEP_UP_TOOLS
    if name not in allowed_tools:
        raise ValueError(f"Unknown Ops Copilot tool: {name!r}")

    raw_args = {} if args is None else args
    if not isinstance(raw_args, dict):
        raise ValueError(f"Tool arguments for {name!r} must be a JSON object")

    if name == "restart_agent":
        agent_id = raw_args.get("agent_id")
        if not isinstance(agent_id, str) or agent_id not in ALLOWED_RESTART_AGENTS:
            raise ValueError(
                f"Invalid agent_id {agent_id!r} for restart_agent; "
                f"allowed: {ALLOWED_RESTART_AGENTS}"
            )
        return name, {"agent_id": agent_id}

    if name == "control_hermes_cron":
        agent_id = raw_args.get("agent_id")
        if not isinstance(agent_id, str) or agent_id not in ALLOWED_HERMES_CRON_AGENTS:
            raise ValueError(
                f"Invalid agent_id {agent_id!r} for control_hermes_cron; "
                f"allowed: {ALLOWED_HERMES_CRON_AGENTS}"
            )
        job_id = _validate_safe_id(raw_args.get("job_id"), "job_id")
        action = raw_args.get("action")
        if not isinstance(action, str) or action not in ALLOWED_CRON_ACTIONS:
            raise ValueError(
                f"Invalid action {action!r} for control_hermes_cron; "
                f"allowed: {ALLOWED_CRON_ACTIONS}"
            )
        return name, {"agent_id": agent_id, "job_id": job_id, "action": action}

    if name == "get_agent_logs":
        agent_id = raw_args.get("agent_id")
        if not isinstance(agent_id, str) or agent_id not in ALL_OPS_AGENT_IDS:
            raise ValueError(
                f"Invalid agent_id {agent_id!r} for get_agent_logs; "
                f"allowed: {ALL_OPS_AGENT_IDS}"
            )
        lines = _clamp_int(raw_args.get("lines"), default=50, minimum=1, maximum=500, label="lines")
        return name, {"agent_id": agent_id, "lines": lines}

    if name == "list_all_crons":
        clean: dict[str, Any] = {}
        layer = raw_args.get("layer")
        if layer is not None:
            if not isinstance(layer, str) or layer not in {"hermes", "c99", "systemd", "host_cron"}:
                raise ValueError(f"Invalid cron layer filter: {layer!r}")
            clean["layer"] = layer
        owner = raw_args.get("owner")
        if owner is not None:
            clean["owner"] = _validate_safe_id(owner, "owner")
        return name, clean

    if name == "get_inbox_alerts":
        unread_only = raw_args.get("unread_only", False)
        if not isinstance(unread_only, bool):
            raise ValueError("unread_only must be a boolean")
        limit = _clamp_int(raw_args.get("limit"), default=20, minimum=1, maximum=100, label="limit")
        return name, {"unread_only": unread_only, "limit": limit}

    if name == "get_audit_log":
        limit = _clamp_int(raw_args.get("limit"), default=30, minimum=1, maximum=100, label="limit")
        return name, {"limit": limit}

    return name, {}


def _to_jsonable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    return value


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _run_subprocess_exec(args: Sequence[str], *, timeout: float = 20.0) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise AgentUpstreamError(f"Command {args[0]!r} timed out", status_code=504) from exc
    return {
        "returncode": proc.returncode,
        "stdout": stdout_b.decode("utf-8", errors="replace").strip(),
        "stderr": stderr_b.decode("utf-8", errors="replace").strip(),
    }


@dataclass
class _ApprovalWaiter:
    event: asyncio.Event
    run_id: str
    approved: bool = False
    cancelled: bool = False
    decision: str = ""
    executed: bool = False


class OpsCopilotAdapter(AgentAdapter):
    """Built-in hardened Ops Copilot v4 adapter."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        metrics_provider: Any = None,
        cron_provider: Any = None,
        *,
        inbox_provider: Any = None,
        spec: AgentSpec | None = None,
        llm_client: Any = None,
        http_client: httpx.AsyncClient | None = None,
        restart_handler: Callable[[str], Awaitable[Any] | Any] | None = None,
        caddy_reload_handler: Callable[[], Awaitable[Any] | Any] | None = None,
        image_prune_handler: Callable[[], Awaitable[Any] | Any] | None = None,
        agent_logs_provider: Callable[[str, int], Awaitable[Any] | Any] | None = None,
        fleet_status_provider: Callable[[], Awaitable[Any] | Any] | None = None,
        caddy_tls_provider: Callable[[], Awaitable[Any] | Any] | None = None,
        opencode_model: str = DEFAULT_OPENCODE_MODEL,
        openrouter_model: str = DEFAULT_OPENROUTER_MODEL,
        approval_ttl_seconds: float = DEFAULT_APPROVAL_TTL_SECONDS,
        approval_wait_timeout: float = DEFAULT_APPROVAL_TTL_SECONDS,
        max_tool_rounds: int = 8,
    ) -> None:
        self._db = db
        self._settings = settings
        self._metrics_provider = metrics_provider
        self._cron_provider = cron_provider
        self._inbox_provider = inbox_provider
        host_home = settings.db_path.parent
        self.spec = spec or AgentSpec(
            id="ops",
            name="Ops Copilot",
            role="Infrastructure & Fleet Ops",
            runtime_type="ops_copilot",
            host_home=host_home,
            container_mount=str(host_home),
            uid=0,
            gid=0,
            context_limit=128_000,
            container_name="agent-hub",
        )
        self._llm_client = llm_client
        self._http_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
        )
        self._restart_handler = restart_handler
        self._caddy_reload_handler = caddy_reload_handler
        self._image_prune_handler = image_prune_handler
        self._agent_logs_provider = agent_logs_provider
        self._fleet_status_provider = fleet_status_provider
        self._caddy_tls_provider = caddy_tls_provider
        self._opencode_model = opencode_model
        self._openrouter_model = openrouter_model
        self._approval_ttl_seconds = approval_ttl_seconds
        self._approval_wait_timeout = approval_wait_timeout
        self._max_tool_rounds = max_tool_rounds

        self._approval_waiters: dict[str, _ApprovalWaiter] = {}
        self._run_cancellations: dict[str, asyncio.Event] = {}
        self._tables_ready = False

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI-compatible function schemas allowed for Ops Copilot v4."""
        return copy.deepcopy(list(OP_TOOL_SCHEMAS))

    def validate_tool_call(
        self, tool_name: str, args: dict[str, Any] | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Validate tool name and arguments against Ops Copilot v4 allowlists."""
        return validate_ops_tool_call(tool_name, args)

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self._settings.configured_secrets())

    def _scrub_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._scrub(value)
        if isinstance(value, dict):
            return {str(k): self._scrub_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub_value(v) for v in value]
        return value

    async def _ensure_tables(self) -> None:
        if self._tables_ready:
            return
        async with self._db.connect() as conn:
            await conn.executescript(_OPS_TABLES_DDL)
            await conn.commit()
        self._tables_ready = True

    def _provider_ladder(self) -> list[tuple[str, str, str, str]]:
        ladder: list[tuple[str, str, str, str]] = []
        if self._settings.opencode_api_key.strip():
            ladder.append(
                (
                    "opencode",
                    self._settings.opencode_base_url.rstrip("/"),
                    self._settings.opencode_api_key,
                    self._opencode_model,
                )
            )
        if self._settings.openrouter_api_key.strip():
            ladder.append(
                (
                    "openrouter",
                    self._settings.openrouter_base_url.rstrip("/"),
                    self._settings.openrouter_api_key,
                    self._openrouter_model,
                )
            )
        if not ladder and self._llm_client is not None:
            ladder.append(("injected", "", "", self._opencode_model))
        return ladder

    def _scrub_messages_for_egress(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return [self._scrub_value(msg) for msg in messages]

    async def _call_llm(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        ladder = self._provider_ladder()
        if not ladder:
            raise AgentUpstreamError(
                "Ops Copilot LLM API keys not configured (OPENCODE_GO_API_KEY / OPENROUTER_API_KEY)",
                status_code=503,
            )

        safe_messages = self._scrub_messages_for_egress(messages)
        tools = self.tool_schemas()
        last_error: Exception | None = None

        for provider_name, base_url, api_key, model in ladder:
            try:
                if self._llm_client is not None:
                    result = await _maybe_await(
                        self._llm_client(
                            safe_messages,
                            tools,
                            provider=provider_name,
                            model=model,
                        )
                    )
                else:
                    req_headers = {
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "SovereignAgentHub/1.0",
                    }
                    if provider_name == "opencode" or "opencode.ai" in base_url:
                        req_headers["x-opencode-session"] = "agent-hub-ops"
                    resp = await self._http_client.post(
                        f"{base_url}/chat/completions",
                        headers=req_headers,
                        json={
                            "model": model,
                            "messages": safe_messages,
                            "tools": tools,
                            "tool_choice": "auto",
                            "stream": False,
                        },
                    )
                    if resp.status_code >= 400:
                        detail = self._scrub(resp.text.strip()) or f"HTTP {resp.status_code}"
                        raise AgentUpstreamError(
                            f"LLM provider '{provider_name}' failed ({resp.status_code}): {detail}",
                            status_code=resp.status_code,
                        )
                    result = resp.json()

                if not isinstance(result, dict) or not result.get("choices"):
                    raise AgentUpstreamError(
                        f"LLM provider '{provider_name}' returned invalid completion payload",
                        status_code=502,
                    )
                return result
            except (httpx.HTTPError, AgentUpstreamError, ValueError) as exc:
                last_error = exc
                continue

        raise AgentUpstreamError(
            f"All Ops Copilot LLM providers failed: {self._scrub(str(last_error))}",
            status_code=502,
        ) from last_error

    async def _invoke_read_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "get_vps_metrics":
            if self._metrics_provider is not None:
                if hasattr(self._metrics_provider, "sample_current"):
                    return _to_jsonable(await _maybe_await(self._metrics_provider.sample_current()))
                if callable(self._metrics_provider):
                    return _to_jsonable(await _maybe_await(self._metrics_provider()))
            async with self._db.connect() as conn:
                row = await (
                    await conn.execute(
                        "SELECT * FROM metrics_history ORDER BY recorded_at DESC LIMIT 1"
                    )
                ).fetchone()
            if row is not None:
                return dict(row)
            stat = os.statvfs("/")
            return {
                "load1": os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0,
                "disk_free_bytes": stat.f_bavail * stat.f_frsize,
            }

        if name == "get_fleet_status":
            if self._fleet_status_provider is not None:
                return _to_jsonable(await _maybe_await(self._fleet_status_provider()))
            if self._metrics_provider is not None and hasattr(self._metrics_provider, "sample_current"):
                snap = _to_jsonable(await _maybe_await(self._metrics_provider.sample_current()))
                return {"units": snap.get("units", []), "agents_up": snap.get("agents_up", 0)}
            return {"agents": list(ALL_OPS_AGENT_IDS)}

        if name == "get_agent_logs":
            agent_id = args["agent_id"]
            lines = int(args["lines"])
            if self._agent_logs_provider is not None:
                return _to_jsonable(await _maybe_await(self._agent_logs_provider(agent_id, lines)))
            if agent_id in HERMES_CONTAINER_NAMES:
                return await _run_subprocess_exec(
                    ["docker", "logs", "--tail", str(lines), HERMES_CONTAINER_NAMES[agent_id]]
                )
            unit = "agent-hub.service" if agent_id == "ops" else f"{agent_id}.service"
            return await _run_subprocess_exec(
                ["journalctl", "-u", unit, "-n", str(lines), "--no-pager"]
            )

        if name == "list_all_crons":
            jobs: Any = []
            if self._cron_provider is not None:
                if hasattr(self._cron_provider, "list_all_jobs"):
                    jobs = await _maybe_await(self._cron_provider.list_all_jobs())
                elif callable(self._cron_provider):
                    jobs = await _maybe_await(self._cron_provider())
            normalized = _to_jsonable(jobs) if isinstance(jobs, list) else []
            layer = args.get("layer")
            owner = args.get("owner")
            if layer:
                normalized = [j for j in normalized if isinstance(j, dict) and j.get("layer") == layer]
            if owner:
                normalized = [j for j in normalized if isinstance(j, dict) and j.get("owner") == owner]
            return normalized

        if name == "get_inbox_alerts":
            unread_only = bool(args.get("unread_only", False))
            limit = int(args.get("limit", 20))
            if self._inbox_provider is not None:
                if hasattr(self._inbox_provider, "list_items"):
                    result = await _maybe_await(
                        self._inbox_provider.list_items(
                            unread_only=unread_only, limit=limit
                        )
                    )
                    if isinstance(result, dict) and isinstance(result.get("items"), list):
                        return _to_jsonable(result["items"])
                    return _to_jsonable(result)
                if callable(self._inbox_provider):
                    return _to_jsonable(
                        await _maybe_await(
                            self._inbox_provider(unread_only=unread_only, limit=limit)
                        )
                    )
            where = "WHERE is_read = 0" if unread_only else ""
            async with self._db.connect() as conn:
                rows = await (
                    await conn.execute(
                        f"SELECT id, source_layer, owner, severity, title, body, link_url, is_read, created_at "
                        f"FROM inbox_items {where} ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    )
                ).fetchall()
            return [dict(r) for r in rows]

        if name == "get_caddy_tls_status":
            if self._caddy_tls_provider is not None:
                return _to_jsonable(await _maybe_await(self._caddy_tls_provider()))
            return await _run_subprocess_exec(
                ["docker", "inspect", "sophia-caddy", "--format", "{{.State.Status}}"]
            )

        if name == "get_audit_log":
            limit = int(args.get("limit", 30))
            async with self._db.connect() as conn:
                rows = await (
                    await conn.execute(
                        "SELECT id, user_id, username, action, target, ip_address, status, detail_json, created_at "
                        "FROM audit_log ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    )
                ).fetchall()
            return [dict(r) for r in rows]

        raise ValueError(f"Unsupported read tool: {name!r}")

    async def _invoke_approved_tool(self, name: str, args: dict[str, Any]) -> Any:
        # Re-validate at execution boundary in case state drifted.
        clean_name, clean_args = validate_ops_tool_call(name, args)

        if clean_name == "restart_agent":
            agent_id = clean_args["agent_id"]
            if self._restart_handler is not None:
                return _to_jsonable(await _maybe_await(self._restart_handler(agent_id)))
            if agent_id in HERMES_CONTAINER_NAMES:
                import docker

                def _restart_docker() -> dict[str, Any]:
                    client = docker.from_env()
                    try:
                        container = client.containers.get(HERMES_CONTAINER_NAMES[agent_id])
                        container.restart(timeout=15)
                        return {"agent_id": agent_id, "container": container.name, "restarted": True}
                    finally:
                        client.close()

                return await asyncio.to_thread(_restart_docker)
            return await _run_subprocess_exec(["systemctl", "restart", f"{agent_id}.service"])

        if clean_name == "control_hermes_cron":
            agent_id = clean_args["agent_id"]
            job_id = clean_args["job_id"]
            action = clean_args["action"]
            if self._cron_provider is not None and hasattr(self._cron_provider, "control_hermes_job"):
                return _to_jsonable(
                    await _maybe_await(
                        self._cron_provider.control_hermes_job(agent_id, job_id, action)
                    )
                )
            raise AgentUpstreamError("Cron control provider is not configured", status_code=501)

        if clean_name == "reload_caddy":
            if self._caddy_reload_handler is not None:
                return _to_jsonable(await _maybe_await(self._caddy_reload_handler()))
            return await _run_subprocess_exec(
                ["docker", "exec", "sophia-caddy", "caddy", "reload", "--config", "/etc/caddy/Caddyfile"]
            )

        if clean_name == "prune_dangling_images":
            if self._image_prune_handler is not None:
                return _to_jsonable(await _maybe_await(self._image_prune_handler()))
            import docker

            def _prune_dangling() -> dict[str, Any]:
                client = docker.from_env()
                try:
                    return dict(client.images.prune(filters={"dangling": True}))
                finally:
                    client.close()

            return await asyncio.to_thread(_prune_dangling)

        raise ValueError(f"Unsupported action tool: {clean_name!r}")

    async def get_status(self) -> AgentStatus:
        ladder = self._provider_ladder()
        primary_model = ladder[0][3] if ladder else "unconfigured"
        detail = "ok" if ladder else "llm_key_missing"
        return AgentStatus(
            agent_id=self.spec.id,
            online=True,
            runtime_type=self.spec.runtime_type,
            pid=os.getpid(),
            model=primary_model,
            detail=detail,
        )

    def _row_to_session_summary(self, row: Any) -> SessionSummary:
        usage = TokenUsage(
            context_tokens=int(row["context_tokens"] or 0),
            context_limit=self.spec.context_limit,
            input_tokens=int(row["input_tokens"] or 0),
            output_tokens=int(row["output_tokens"] or 0),
            cached_tokens=int(row["cached_tokens"] or 0),
            reasoning_tokens=int(row["reasoning_tokens"] or 0),
            estimated_cost_usd=float(row["estimated_cost_usd"] or 0.0),
        )
        return SessionSummary(
            id=str(row["id"]),
            agent_id=self.spec.id,
            title=str(row["title"] or ""),
            parent_session_id=str(row["parent_session_id"]) if row["parent_session_id"] else None,
            updated_at=float(row["updated_at"] or 0.0),
            message_count=int(row["message_count"] or 0),
            usage=usage,
            archived=bool(row["archived"]),
        )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        await self._ensure_tables()
        where = "" if include_archived else "WHERE archived = 0"
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    f"SELECT * FROM ops_sessions {where} ORDER BY updated_at DESC"
                )
            ).fetchall()
        return [self._row_to_session_summary(row) for row in rows]

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        await self._ensure_tables()
        sid = f"ops_{uuid.uuid4().hex[:12]}"
        now = time.time()
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO ops_sessions (
                    id, title, parent_session_id, archived,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 0, ?, ?)
                """,
                (sid, title, parent_session_id, now, now),
            )
            await conn.commit()
        return SessionSummary(
            id=sid,
            agent_id=self.spec.id,
            title=title,
            parent_session_id=parent_session_id,
            updated_at=now,
            message_count=0,
            usage=TokenUsage(context_limit=self.spec.context_limit),
            archived=False,
        )

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        await self._ensure_tables()
        async with self._db.connect() as conn:
            cur = await conn.execute(
                "UPDATE ops_sessions SET archived = ?, updated_at = ? WHERE id = ?",
                (1 if archived else 0, time.time(), session_id),
            )
            await conn.commit()
            if cur.rowcount == 0:
                raise AgentUpstreamError(
                    f"Ops Copilot session {session_id!r} not found",
                    status_code=404,
                )

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        await self._ensure_tables()
        async with self._db.connect() as conn:
            row = await (
                await conn.execute("SELECT * FROM ops_sessions WHERE id = ?", (session_id,))
            ).fetchone()
        if row is None:
            return TokenUsage(context_limit=self.spec.context_limit)
        return self._row_to_session_summary(row).usage

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        await self._ensure_tables()
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT role, content, tool_name, token_count, created_at
                    FROM ops_messages
                    WHERE session_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (session_id,),
                )
            ).fetchall()
        return [
            TranscriptTurn(
                role=str(r["role"]),
                content=str(r["content"] or ""),
                tool_name=str(r["tool_name"]) if r["tool_name"] is not None else None,
                token_count=int(r["token_count"] or 0),
                timestamp=float(r["created_at"] or 0.0),
            )
            for r in rows
        ]

    async def _append_ops_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        tool_name: str | None = None,
        token_count: int = 0,
    ) -> None:
        now = time.time()
        clean_content = self._scrub(content)
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO ops_messages (session_id, role, content, tool_name, token_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, role, clean_content, tool_name, token_count, now),
            )
            await conn.execute(
                """
                UPDATE ops_sessions
                SET message_count = message_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, session_id),
            )
            await conn.commit()

    async def _ensure_session_row(self, session_id: str) -> None:
        now = time.time()
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO ops_sessions (id, title, created_at, updated_at)
                VALUES (?, '', ?, ?)
                """,
                (session_id, now, now),
            )
            await conn.commit()

    async def _record_session_usage(
        self,
        session_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int,
        reasoning_tokens: int,
        context_tokens: int,
    ) -> None:
        async with self._db.connect() as conn:
            await conn.execute(
                """
                UPDATE ops_sessions
                SET input_tokens = input_tokens + ?,
                    output_tokens = output_tokens + ?,
                    cached_tokens = cached_tokens + ?,
                    reasoning_tokens = reasoning_tokens + ?,
                    context_tokens = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    input_tokens,
                    output_tokens,
                    cached_tokens,
                    reasoning_tokens,
                    context_tokens,
                    time.time(),
                    session_id,
                ),
            )
            await conn.commit()

    async def _create_approval_row(
        self,
        *,
        request_id: str,
        run_id: str,
        tool_name: str,
        args: dict[str, Any],
    ) -> tuple[float, float]:
        now = time.time()
        expires_at = now + self._approval_ttl_seconds
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO copilot_approvals (
                    request_id, run_id, tool_name, args_json, status, decision,
                    claimed_by, created_at, expires_at, resolved_at
                ) VALUES (?, ?, ?, ?, 'pending', '', NULL, ?, ?, NULL)
                """,
                (
                    request_id,
                    run_id,
                    tool_name,
                    json.dumps(args, separators=(",", ":")),
                    now,
                    expires_at,
                ),
            )
            await conn.commit()
        return now, expires_at

    async def _call_llm_or_cancel(
        self, messages: list[dict[str, Any]], cancel_event: asyncio.Event
    ) -> dict[str, Any] | None:
        llm_task = asyncio.create_task(self._call_llm(messages))
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {llm_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if cancel_event.is_set() and llm_task not in done:
                return None
            return await llm_task
        finally:
            for task in (llm_task, cancel_task):
                if not task.done():
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

    async def _execute_and_record_tool(
        self,
        session_id: str,
        tool_name: str,
        clean_args: dict[str, Any],
        runner: Callable[[str, dict[str, Any]], Awaitable[Any]],
        out_events: list[RunStreamEvent],
    ) -> str:
        out_events.append(RunStreamEvent("tool.started", {"tool": tool_name, "args": clean_args}))
        try:
            raw_out = await runner(tool_name, clean_args)
            out = self._scrub_value(raw_out)
            serialized = self._scrub(json.dumps(out, default=str))
            out_events.append(
                RunStreamEvent("tool.completed", {"tool": tool_name, "ok": True, "result": out})
            )
        except Exception as exc:
            safe_err = self._scrub(str(exc))
            serialized = json.dumps({"error": safe_err})
            out_events.append(
                RunStreamEvent("tool.completed", {"tool": tool_name, "ok": False, "error": safe_err})
            )
        await self._append_ops_message(session_id, "tool", serialized, tool_name=tool_name)
        return serialized

    async def _wait_for_approval(
        self, waiter: _ApprovalWaiter, cancel_event: asyncio.Event
    ) -> str:
        wait_task = asyncio.create_task(waiter.event.wait())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {wait_task, cancel_task},
                timeout=self._approval_wait_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if not done:
                return "timeout"
            if cancel_event.is_set() or waiter.cancelled:
                return "cancelled"
            return "approved" if waiter.approved else "denied"
        finally:
            for task in (wait_task, cancel_task):
                if not task.done():
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        await self._ensure_tables()
        await self._ensure_session_row(session_id)

        effective_run_id = run_id or uuid.uuid4().hex
        cancel_event = asyncio.Event()
        self._run_cancellations[effective_run_id] = cancel_event

        raw_user_text = format_attachments_text(prompt, attachments)
        clean_user_text = self._scrub(raw_user_text)

        prior_turns = await self.get_transcript(session_id)
        messages: list[dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
        for turn in prior_turns:
            if turn.role in {"user", "assistant"} and turn.content:
                messages.append({"role": turn.role, "content": turn.content})
        messages.append({"role": "user", "content": clean_user_text})

        await self._append_ops_message(session_id, "user", clean_user_text)

        total_in = 0
        total_out = 0
        total_cached = 0
        total_reasoning = 0
        last_ctx = 0

        try:
            for _ in range(self._max_tool_rounds):
                if cancel_event.is_set():
                    yield RunStreamEvent(
                        "run.failed",
                        {"error": "turn cancelled", "message": "turn cancelled"},
                    )
                    return

                completion = await self._call_llm_or_cancel(messages, cancel_event)
                if completion is None:
                    yield RunStreamEvent(
                        "run.failed",
                        {"error": "turn cancelled", "message": "turn cancelled"},
                    )
                    return
                usage = completion.get("usage") if isinstance(completion.get("usage"), dict) else {}
                p_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                c_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                p_details = usage.get("prompt_tokens_details") or {}
                cached_tok = int(
                    usage.get("cached_tokens")
                    or (p_details.get("cached_tokens") if isinstance(p_details, dict) else 0)
                    or 0
                )
                c_details = usage.get("completion_tokens_details") or {}
                reason_tok = int(
                    usage.get("reasoning_tokens")
                    or (c_details.get("reasoning_tokens") if isinstance(c_details, dict) else 0)
                    or 0
                )
                total_in += p_tok
                total_out += c_tok
                total_cached += cached_tok
                total_reasoning += reason_tok
                last_ctx = p_tok + c_tok

                choice0 = completion["choices"][0]
                msg = choice0.get("message") or {}
                text_content = msg.get("content") or ""
                tool_calls = msg.get("tool_calls") or []

                if isinstance(text_content, str) and text_content:
                    safe_text = self._scrub(text_content)
                    yield RunStreamEvent(
                        "text.delta",
                        {"delta": safe_text, "content": safe_text},
                    )
                else:
                    safe_text = ""

                if not tool_calls:
                    if safe_text:
                        await self._append_ops_message(
                            session_id,
                            "assistant",
                            safe_text,
                            token_count=c_tok,
                        )
                    await self._record_session_usage(
                        session_id,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        cached_tokens=total_cached,
                        reasoning_tokens=total_reasoning,
                        context_tokens=last_ctx,
                    )
                    yield RunStreamEvent(
                        "usage.updated",
                        {
                            "context_tokens": last_ctx,
                            "context_limit": self.spec.context_limit,
                            "input_tokens": total_in,
                            "output_tokens": total_out,
                            "cached_tokens": total_cached,
                            "reasoning_tokens": total_reasoning,
                        },
                    )
                    yield RunStreamEvent("run.completed", {"status": "completed"})
                    return

                messages.append(
                    {
                        "role": "assistant",
                        "content": safe_text,
                        "tool_calls": tool_calls,
                    }
                )

                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    fn_block = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    raw_name = str(fn_block.get("name") or "")
                    raw_args_val = fn_block.get("arguments")
                    try:
                        if isinstance(raw_args_val, dict):
                            parsed_args = raw_args_val
                        elif isinstance(raw_args_val, str) and raw_args_val.strip():
                            parsed_args = json.loads(raw_args_val)
                        else:
                            parsed_args = {}
                        clean_name, clean_args = validate_ops_tool_call(raw_name, parsed_args)
                    except (ValueError, TypeError) as exc:
                        err_text = f"Tool validation rejected: {exc}"
                        async with self._db.connect() as conn:
                            await record_audit(
                                conn,
                                "copilot.tool.rejected",
                                target=raw_name,
                                status_label="rejected",
                                detail={"run_id": effective_run_id, "error": str(exc)},
                            )
                            await conn.commit()
                        yield RunStreamEvent(
                            "tool.completed",
                            {"tool": raw_name, "ok": False, "error": err_text},
                        )
                        messages.append(
                            {"role": "tool", "tool_call_id": tc_id, "content": err_text}
                        )
                        continue

                    if clean_name in READ_ONLY_TOOLS:
                        emitted: list[RunStreamEvent] = []
                        serialized = await self._execute_and_record_tool(
                            session_id,
                            clean_name,
                            clean_args,
                            self._invoke_read_tool,
                            emitted,
                        )
                        for ev in emitted:
                            yield ev
                        messages.append(
                            {"role": "tool", "tool_call_id": tc_id, "content": serialized}
                        )
                        continue

                    requires_step_up = clean_name in STEP_UP_TOOLS
                    request_id = f"cop_{uuid.uuid4().hex[:16]}"
                    _, expires_at = await self._create_approval_row(
                        request_id=request_id,
                        run_id=effective_run_id,
                        tool_name=clean_name,
                        args=clean_args,
                    )
                    waiter = _ApprovalWaiter(event=asyncio.Event(), run_id=effective_run_id)
                    self._approval_waiters[request_id] = waiter
                    try:
                        yield RunStreamEvent(
                            "approval.requested",
                            {
                                "run_id": effective_run_id,
                                "request_id": request_id,
                                "tool": clean_name,
                                "args": clean_args,
                                "requires_step_up": requires_step_up,
                                "expires_at": expires_at,
                                "timeout_s": int(self._approval_ttl_seconds),
                            },
                        )
                        outcome = await self._wait_for_approval(waiter, cancel_event)
                    finally:
                        self._approval_waiters.pop(request_id, None)

                    if outcome == "cancelled":
                        async with self._db.connect() as conn:
                            await conn.execute(
                                """
                                UPDATE copilot_approvals
                                SET status = 'cancelled', resolved_at = ?
                                WHERE request_id = ? AND status = 'pending'
                                """,
                                (time.time(), request_id),
                            )
                            await conn.commit()
                        yield RunStreamEvent(
                            "run.failed",
                            {"error": "turn cancelled", "message": "turn cancelled"},
                        )
                        return

                    if outcome == "timeout":
                        async with self._db.connect() as conn:
                            await conn.execute(
                                """
                                UPDATE copilot_approvals
                                SET status = 'expired', resolved_at = ?
                                WHERE request_id = ? AND status = 'pending'
                                """,
                                (time.time(), request_id),
                            )
                            await conn.commit()
                        err_msg = "approval timed out"
                        yield RunStreamEvent(
                            "tool.completed",
                            {"tool": clean_name, "ok": False, "error": err_msg},
                        )
                        messages.append(
                            {"role": "tool", "tool_call_id": tc_id, "content": err_msg}
                        )
                        continue

                    if outcome != "approved" or waiter.executed:
                        err_msg = "operator denied action"
                        yield RunStreamEvent(
                            "tool.completed",
                            {"tool": clean_name, "ok": False, "denied": True, "error": err_msg},
                        )
                        messages.append(
                            {"role": "tool", "tool_call_id": tc_id, "content": err_msg}
                        )
                        continue

                    # Verify DB row is single-claimed as 'approved' before executing.
                    async with self._db.connect() as conn:
                        db_row = await (
                            await conn.execute(
                                "SELECT status FROM copilot_approvals WHERE request_id = ?",
                                (request_id,),
                            )
                        ).fetchone()
                    if db_row is None or db_row["status"] != "approved":
                        err_msg = "approval claim invalid"
                        yield RunStreamEvent(
                            "tool.completed",
                            {"tool": clean_name, "ok": False, "error": err_msg},
                        )
                        messages.append(
                            {"role": "tool", "tool_call_id": tc_id, "content": err_msg}
                        )
                        continue

                    waiter.executed = True
                    emitted_approved: list[RunStreamEvent] = []
                    serialized = await self._execute_and_record_tool(
                        session_id,
                        clean_name,
                        clean_args,
                        self._invoke_approved_tool,
                        emitted_approved,
                    )
                    for ev in emitted_approved:
                        yield ev
                    messages.append(
                        {"role": "tool", "tool_call_id": tc_id, "content": serialized}
                    )

            yield RunStreamEvent(
                "run.failed",
                {
                    "error": "max tool rounds exceeded",
                    "message": "max tool rounds exceeded",
                },
            )
        finally:
            self._run_cancellations.pop(effective_run_id, None)

    async def submit_approval(
        self,
        run_id: str,
        request_id: str,
        choice: str,
        *,
        user_id: int | None = None,
    ) -> None:
        normalized = validate_approval_choice(choice)
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("Missing approval request_id")

        target_status = "denied" if normalized == "deny" else "approved"
        now = time.time()

        async with self._db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            existing = await (
                await conn.execute(
                    "SELECT tool_name, status, expires_at FROM copilot_approvals WHERE request_id = ?",
                    (request_id,),
                )
            ).fetchone()
            cursor = await conn.execute(
                """
                UPDATE copilot_approvals
                SET status = ?, decision = ?, claimed_by = ?, resolved_at = ?
                WHERE request_id = ?
                  AND run_id = ?
                  AND status = 'pending'
                  AND expires_at > ?
                """,
                (target_status, normalized, user_id, now, request_id, run_id, now),
            )
            if cursor.rowcount != 1:
                if (
                    existing is not None
                    and existing["status"] == "pending"
                    and float(existing["expires_at"]) <= now
                ):
                    await conn.execute(
                        """
                        UPDATE copilot_approvals
                        SET status = 'expired', resolved_at = ?
                        WHERE request_id = ? AND status = 'pending'
                        """,
                        (now, request_id),
                    )
                await conn.commit()
                raise AgentUpstreamError(
                    f"Approval request {request_id!r} already claimed, missing, or expired",
                    status_code=409,
                )

            await record_audit(
                conn,
                f"copilot.approval.{target_status}",
                user_id=user_id,
                target=str(existing["tool_name"]) if existing else "",
                detail={"request_id": request_id, "run_id": run_id, "decision": normalized},
                now=now,
            )
            await conn.commit()

        waiter = self._approval_waiters.get(request_id)
        if waiter is not None:
            waiter.approved = target_status == "approved"
            waiter.decision = normalized
            waiter.event.set()

    async def stop_run(self, run_id: str) -> None:
        cancel_event = self._run_cancellations.get(run_id)
        if cancel_event is not None:
            cancel_event.set()
        for waiter in list(self._approval_waiters.values()):
            if waiter.run_id == run_id:
                waiter.cancelled = True
                waiter.event.set()

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        safe_name = sanitize_upload_filename(filename)
        staging_dir = (self.spec.host_home / "uploads").resolve()
        host_path = (staging_dir / safe_name).resolve()
        if not host_path.is_relative_to(staging_dir):
            raise ValueError(f"Unsafe upload path for {filename!r}")
        return host_path, str(host_path)

    async def aclose(self) -> None:
        await self._http_client.aclose()
