"""Unified 8-agent fleet registry builder."""

from __future__ import annotations

import pwd
import socket
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.adapters.base import AgentAdapter, AgentSpec, resolve_model_context_limit
from app.adapters.c99_socket import C99SocketAdapter
from app.adapters.hermes import (
    HERMES_CONTAINER_NAMES,
    HermesAdapter,
    load_hermes_configured_model,
)
from app.adapters.ops_copilot import DEFAULT_OPENCODE_MODEL, OpsCopilotAdapter
from app.config import Settings
from app.db import Database

DEFAULT_HERMES_SPECS: tuple[tuple[str, str, str, Path], ...] = (
    ("toy", "Toy", "Main VPS Ops", Path("/root/.hermes")),
    ("old", "Old", "Personal Assistant", Path("/opt/hermes-assistant")),
    ("coin", "Coin / Moh", "Dev & Trading", Path("/opt/hermes-trader")),
    ("candy", "Candy", "Marketing", Path("/opt/hermes-marketing")),
    ("pencil", "Pencil", "Pentest", Path("/opt/hermes-pentest")),
)


def _resolve_user_ids(username: str, default: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    try:
        entry = pwd.getpwnam(username)
        return int(entry.pw_uid), int(entry.pw_gid)
    except KeyError:
        return default


def _read_env_value(paths: tuple[Path, ...], key: str) -> str:
    for path in paths:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    val = v.strip().strip("'\"")
                    if val:
                        return val
        except OSError:
            continue
    return ""


def _resolve_c99_context_limit(env_paths: tuple[Path, ...]) -> int:
    raw_max = _read_env_value(env_paths, "MAX_CONTEXT_TOKENS")
    if raw_max.isdigit() and int(raw_max) > 0:
        return int(raw_max)
    # Belya/Almaz C99 belya_agent.c defaults max_context_tokens to 128000 unless MAX_CONTEXT_TOKENS is set.
    return 128_000


def build_agent_registry(
    db: Database,
    settings: Settings,
    *,
    metrics_provider: Any = None,
    cron_provider: Any = None,
    inbox_provider: Any = None,
    pid_resolver: Callable[[str], int] | None = None,
    dialer: Callable[[int, int], socket.socket] | None = None,
    llm_client: Any = None,
    socket_dir: Path = Path("/run/agent-mesh"),
    host_homes: Mapping[str, Path] | None = None,
    ops_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, AgentAdapter]:
    """Build and return all 8 configured agent runtime adapters keyed by agent ID."""
    homes = host_homes or {}
    sock_base = Path(socket_dir)
    registry: dict[str, AgentAdapter] = {}

    for agent_id, display_name, role, default_home in DEFAULT_HERMES_SPECS:
        home = Path(homes.get(agent_id, default_home))
        configured_model = load_hermes_configured_model(home)
        hermes_ctx_limit = resolve_model_context_limit(configured_model, default=128_000)
        spec = AgentSpec(
            id=agent_id,
            name=display_name,
            role=role,
            runtime_type="hermes",
            host_home=home,
            container_mount="/opt/data",
            uid=10000,
            gid=10000,
            context_limit=hermes_ctx_limit,
            container_name=HERMES_CONTAINER_NAMES[agent_id],
        )
        registry[agent_id] = HermesAdapter(
            spec=spec,
            pid_resolver=pid_resolver,
            dialer=dialer,
        )

    belya_home = Path(homes.get("belya", "/opt/charness"))
    belya_uid, belya_gid = _resolve_user_ids("belya", default=(1000, 1000))
    belya_ctx_limit = _resolve_c99_context_limit((Path("/etc/belya/belya.env"), belya_home / ".env"))
    belya_spec = AgentSpec(
        id="belya",
        name="Belya",
        role="Sovereign C99",
        runtime_type="c99",
        host_home=belya_home,
        container_mount=str(belya_home),
        uid=belya_uid,
        gid=belya_gid,
        context_limit=belya_ctx_limit,
        container_name="belya",
    )
    registry["belya"] = C99SocketAdapter(
        spec=belya_spec,
        sock_path=sock_base / "belya-chat.sock",
        sqlite_path=belya_home / "belya_memory.sqlite",
        db=db,
    )

    almaz_home = Path(homes.get("almaz", "/opt/almaz"))
    almaz_ctx_limit = _resolve_c99_context_limit((almaz_home / ".env",))
    almaz_spec = AgentSpec(
        id="almaz",
        name="Almaz",
        role="Sovereign C99",
        runtime_type="c99",
        host_home=almaz_home,
        container_mount=str(almaz_home),
        uid=0,
        gid=0,
        context_limit=almaz_ctx_limit,
        container_name="almaz",
    )
    registry["almaz"] = C99SocketAdapter(
        spec=almaz_spec,
        sock_path=sock_base / "almaz-chat.sock",
        sqlite_path=almaz_home / "almaz_memory.sqlite",
        db=db,
    )

    ops_home = Path(homes.get("ops", settings.db_path.parent))
    ops_ctx_limit = resolve_model_context_limit(DEFAULT_OPENCODE_MODEL, default=1_000_000)
    ops_spec = AgentSpec(
        id="ops",
        name="Ops Copilot",
        role="Infrastructure & Fleet Ops",
        runtime_type="ops_copilot",
        host_home=ops_home,
        container_mount=str(ops_home),
        uid=0,
        gid=0,
        context_limit=ops_ctx_limit,
        container_name="agent-hub",
    )

    async def _fleet_status() -> list[dict[str, Any]]:
        statuses = []
        for adapter in registry.values():
            st = await adapter.get_status()
            statuses.append(asdict(st))
        return statuses

    extra_ops = dict(ops_kwargs or {})
    if llm_client is not None and "llm_client" not in extra_ops:
        extra_ops["llm_client"] = llm_client
    extra_ops.setdefault("fleet_status_provider", _fleet_status)

    registry["ops"] = OpsCopilotAdapter(
        db=db,
        settings=settings,
        metrics_provider=metrics_provider,
        cron_provider=cron_provider,
        inbox_provider=inbox_provider,
        spec=ops_spec,
        **extra_ops,
    )
    return registry
