"""Fail-closed dual-socket Uvicorn runner for Sovereign Agent Hub.

Binds explicit non-wildcard listening sockets (default `127.0.0.1:8645` and
`172.16.2.1:8645`) and passes them directly to `uvicorn.Server.serve(sockets=...)`
so only loopback and `sophia-caddy` (`docker_sophia-net`) can connect.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import sys
from collections.abc import Iterable, Sequence
from typing import Any

import uvicorn

from app.config import DEFAULT_BIND_HOSTS, DEFAULT_BIND_PORT, Settings
from app.main import create_app

_FORBIDDEN_HOST_TOKENS: frozenset[str] = frozenset({"", "*", "0.0.0.0", "::", "[::]", "::0"})


def validate_bind_hosts(hosts: Sequence[str]) -> tuple[str, ...]:
    """Validate explicit IP bind hosts, failing closed on any wildcard or non-IP value."""
    if not hosts:
        raise ValueError("AGENT_HUB_BIND_HOSTS must specify at least one explicit bind address")

    validated: list[str] = []
    for raw in hosts:
        token = raw.strip()
        if token in _FORBIDDEN_HOST_TOKENS:
            raise ValueError(f"Refusing to bind wildcard or empty host: {raw!r}")
        try:
            addr = ipaddress.ip_address(token)
        except ValueError as exc:
            raise ValueError(
                f"Invalid bind host {raw!r}: must be an explicit IP address"
            ) from exc
        if addr.is_unspecified:
            raise ValueError(f"Refusing to bind unspecified wildcard address: {raw!r}")
        validated.append(str(addr))
    return tuple(validated)


def parse_bind_hosts(raw: str | None) -> tuple[str, ...]:
    """Parse `AGENT_HUB_BIND_HOSTS` CSV string and reject wildcard addresses."""
    if raw is None:
        return validate_bind_hosts(DEFAULT_BIND_HOSTS)
    if not raw.strip():
        raise ValueError("AGENT_HUB_BIND_HOSTS cannot be empty")
    parts = [item.strip() for item in raw.split(",")]
    if any(not item for item in parts):
        raise ValueError(f"AGENT_HUB_BIND_HOSTS contains an empty entry: {raw!r}")
    return validate_bind_hosts(parts)


def parse_bind_port(raw: str | None) -> int:
    """Parse `AGENT_HUB_PORT` (0..65535; default 8645)."""
    if raw is None or not raw.strip():
        return DEFAULT_BIND_PORT
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid AGENT_HUB_PORT: {raw!r}") from exc
    if port < 0 or port > 65535:
        raise ValueError(f"AGENT_HUB_PORT out of range (0..65535): {port}")
    return port


def close_sockets(sockets: Iterable[socket.socket]) -> None:
    """Close all listening sockets cleanly, suppressing already-closed errors."""
    for sock in sockets:
        try:
            sock.close()
        except OSError:
            pass


def create_bind_sockets(
    hosts: Sequence[str],
    port: int,
    *,
    backlog: int = 2048,
) -> list[socket.socket]:
    """Pre-bind explicit `SO_REUSEADDR` listening sockets; close all on partial failure."""
    validated_hosts = validate_bind_hosts(hosts)
    if port < 0 or port > 65535:
        raise ValueError(f"Port out of range (0..65535): {port}")

    sockets: list[socket.socket] = []
    try:
        for host in validated_hosts:
            addr = ipaddress.ip_address(host)
            family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind((str(addr), port))
                sock.listen(backlog)
                sock.set_inheritable(True)
            except Exception:
                sock.close()
                raise
            sockets.append(sock)
    except Exception:
        close_sockets(sockets)
        raise
    return sockets


def build_uvicorn_config(
    app_target: Any,
    settings: Settings,
    *,
    log_level: str = "info",
) -> uvicorn.Config:
    """Construct Uvicorn Config honoring trusted reverse-proxy IPs without wildcard binding."""
    return uvicorn.Config(
        app=app_target,
        loop="asyncio",
        http="auto",
        proxy_headers=True,
        forwarded_allow_ips=list(settings.trusted_proxy_ips),
        log_level=log_level,
        timeout_graceful_shutdown=10,
    )


async def serve_async(
    settings: Settings | None = None,
    *,
    log_level: str = "info",
) -> None:
    """Bind configured explicit sockets and serve Sovereign Agent Hub until stopped."""
    cfg = settings or Settings.from_env()
    hosts = validate_bind_hosts(cfg.bind_hosts)
    sockets = create_bind_sockets(hosts, cfg.bind_port)
    try:
        application = create_app(cfg)
        config = build_uvicorn_config(application, cfg, log_level=log_level)
        server = uvicorn.Server(config)
        await server.serve(sockets=sockets)
    finally:
        close_sockets(sockets)


def main() -> int:
    """CLI entrypoint invoked by `python -m app.serve` and `agent-hub.service`."""
    try:
        hosts = parse_bind_hosts(os.environ.get("AGENT_HUB_BIND_HOSTS"))
        port = parse_bind_port(os.environ.get("AGENT_HUB_PORT"))
        cfg = Settings.from_env()
        cfg.bind_hosts = hosts
        cfg.bind_port = port
        log_level = os.environ.get("AGENT_HUB_LOG_LEVEL", "info").strip().lower() or "info"
        asyncio.run(serve_async(cfg, log_level=log_level))
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
