"""Hermes v0.21.6 netns loopback HTTP/SSE adapter & read-only state.db reader."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import html
import json
import os
import select
import socket
import ssl
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiosqlite
import httpcore
import httpx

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
    resolve_model_context_limit,
    sanitize_upload_filename,
    validate_approval_choice,
)

HERMES_API_PORT = 8642
CLONE_NEWNET: int = int(getattr(os, "CLONE_NEWNET", 0x40000000))

HERMES_CONTAINER_NAMES: dict[str, str] = {
    "toy": "hermes-agent",
    "old": "hermes-assistant",
    "coin": "hermes-trader",
    "candy": "hermes-marketing",
    "pencil": "hermes-pentest",
}

_SSE_EVENT_ALIASES: dict[str, str] = {
    "text.delta": "text.delta",
    "message.delta": "text.delta",
    "content.delta": "text.delta",
    "response.output_text.delta": "text.delta",
    "thinking.delta": "thinking.delta",
    "reasoning.delta": "thinking.delta",
    "response.reasoning.delta": "thinking.delta",
    "tool.started": "tool.started",
    "tool.start": "tool.started",
    "tool_call.started": "tool.started",
    "tool.completed": "tool.completed",
    "tool.done": "tool.completed",
    "tool.result": "tool.completed",
    "tool_call.completed": "tool.completed",
    "approval.requested": "approval.requested",
    "approval": "approval.requested",
    "permission.requested": "approval.requested",
    "usage.updated": "usage.updated",
    "usage": "usage.updated",
    "run.completed": "run.completed",
    "completed": "run.completed",
    "done": "run.completed",
    "run.failed": "run.failed",
    "failed": "run.failed",
    "error": "run.failed",
    "run.started": "run.started",
    "started": "run.started",
}

_HTTPCORE_EXC_MAP: tuple[tuple[type[BaseException], type[httpx.HTTPError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
)

_LIBC_HANDLE: ctypes.CDLL | None = None


def _default_setns(fd: int, nstype: int) -> None:
    """Switch the current OS thread's namespace using os.setns or libc.setns."""
    if hasattr(os, "setns"):
        os.setns(fd, nstype)  # type: ignore[attr-defined]
        return

    global _LIBC_HANDLE
    if _LIBC_HANDLE is None:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        _LIBC_HANDLE = ctypes.CDLL(libc_name, use_errno=True)
    rc = _LIBC_HANDLE.setns(fd, nstype)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def docker_pid_resolver(container_name: str) -> int:
    """Resolve a Hermes container's host PID via Docker Engine, or 0 if stopped/missing."""
    import docker
    from docker.errors import DockerException, NotFound

    resolved_name = HERMES_CONTAINER_NAMES.get(container_name, container_name)
    client = None
    try:
        client = docker.from_env()
        container = client.containers.get(resolved_name)
        attrs = container.attrs or {}
        state = attrs.get("State") or {}
        if not state.get("Running", False):
            return 0
        pid = int(state.get("Pid") or 0)
        return pid if pid > 0 else 0
    except (NotFound, DockerException):
        return 0
    finally:
        if client is not None:
            client.close()


def load_hermes_configured_model(host_home: Path) -> str:
    """Best-effort read of the active Hermes model from config.yaml or state.db."""
    home = Path(host_home)
    cfg_path = home / "config.yaml"
    if cfg_path.is_file():
        try:
            lines = cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            in_model_block = False
            for raw in lines:
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if raw.startswith("model:"):
                    val = raw.split(":", 1)[1].strip().strip("'\"")
                    if val and not val.startswith("{"):
                        return val
                    in_model_block = True
                    continue
                if in_model_block:
                    if not raw[0].isspace():
                        in_model_block = False
                    elif stripped.startswith("default:"):
                        val = stripped.split(":", 1)[1].strip().strip("'\"")
                        if val:
                            return val
                if stripped.startswith("default_model:"):
                    val = stripped.split(":", 1)[1].strip().strip("'\"")
                    if val:
                        return val
        except OSError:
            pass

    db_path = home / "state.db"
    if db_path.is_file():
        import sqlite3

        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT model FROM sessions WHERE model IS NOT NULL AND model != '' "
                    "ORDER BY started_at DESC LIMIT 1"
                ).fetchone()
                if row and row[0]:
                    return str(row[0]).strip()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass
    return ""


def load_hermes_api_key(host_home: Path) -> str:
    """Read `API_SERVER_KEY` from `<host_home>/.env`, returning `""` if absent."""
    env_path = Path(host_home) / ".env"
    if not env_path.is_file():
        return ""

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() != "API_SERVER_KEY":
            continue
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
            cleaned = cleaned[1:-1]
        return cleaned
    return ""


def _coerce_timestamp(value: Any) -> float:
    """Convert numeric epoch or ISO-8601 timestamps into UTC epoch seconds."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _validate_path_segment(segment: str, label: str) -> str:
    """Ensure a single URL path segment is non-empty and encoded safely."""
    if not segment or "/" in segment or "\\" in segment or segment in {".", ".."}:
        raise ValueError(f"Invalid {label}: {segment!r}")
    return quote(segment, safe="")


def _is_socket_readable(sock: socket.socket | None) -> bool:
    """Check without consuming bytes whether an idle socket is readable/EOF."""
    if sock is None:
        return True
    try:
        fd = sock.fileno()
    except OSError:
        return True
    if fd < 0:
        return True
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        return bool(poller.poll(0))
    rready, _, _ = select.select([fd], [], [], 0)
    return bool(rready)


def _map_httpcore_exc(exc: BaseException) -> httpx.HTTPError | None:
    for src_cls, dst_cls in _HTTPCORE_EXC_MAP:
        if isinstance(exc, src_cls):
            return dst_cls(str(exc))
    return None


class NetnsLoopbackDialer:
    """Dials `127.0.0.1:<port>` inside `/proc/<pid>/ns/net` on a dedicated OS thread."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        custom_dialer: Callable[[int, int], socket.socket] | None = None,
        open_fn: Callable[[str, int], int] = os.open,
        close_fn: Callable[[int], None] = os.close,
        setns_fn: Callable[[int, int], None] | None = None,
        socket_factory: Callable[[int, int], socket.socket] = socket.socket,
    ) -> None:
        self._host = host
        self._custom_dialer = custom_dialer
        self._open_fn = open_fn
        self._close_fn = close_fn
        self._setns_fn = setns_fn or _default_setns
        self._socket_factory = socket_factory
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="netns-dialer")
        self._closed = False

    def _dial_in_netns_sync(
        self, pid: int, port: int, timeout: float | None
    ) -> socket.socket:
        host_fd = self._open_fn("/proc/self/ns/net", os.O_RDONLY)
        target_fd = -1
        sock: socket.socket | None = None
        entered_target = False
        try:
            target_fd = self._open_fn(f"/proc/{pid}/ns/net", os.O_RDONLY)
            self._setns_fn(target_fd, CLONE_NEWNET)
            entered_target = True

            sock = self._socket_factory(socket.AF_INET, socket.SOCK_STREAM)
            if timeout is not None:
                sock.settimeout(timeout)
            sock.connect((self._host, port))
            sock.setblocking(False)
        except BaseException:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            raise
        finally:
            restore_exc: BaseException | None = None
            if entered_target:
                try:
                    self._setns_fn(host_fd, CLONE_NEWNET)
                except BaseException as exc:
                    restore_exc = exc
            if target_fd >= 0:
                try:
                    self._close_fn(target_fd)
                finally:
                    self._close_fn(host_fd)
            else:
                self._close_fn(host_fd)
            if restore_exc is not None:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                raise restore_exc

        assert sock is not None
        return sock

    def _dial_sync(self, pid: int, port: int, timeout: float | None) -> socket.socket:
        if self._custom_dialer is not None:
            sock = self._custom_dialer(pid, port)
            if hasattr(sock, "setblocking"):
                sock.setblocking(False)
            return sock
        return self._dial_in_netns_sync(pid, port, timeout)

    async def dial(
        self, pid: int, port: int = HERMES_API_PORT, timeout: float | None = None
    ) -> socket.socket:
        """Connect a non-blocking TCP socket to `127.0.0.1:<port>` inside `pid`'s netns."""
        if pid <= 0:
            raise AgentOfflineError(f"Invalid target container PID {pid}")
        if self._closed:
            raise RuntimeError("NetnsLoopbackDialer is closed")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._dial_sync, pid, port, timeout)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)


class _AsyncioSocketNetworkStream(httpcore.AsyncNetworkStream):
    """Wraps `asyncio.open_connection(sock=...)` for `httpcore.AsyncConnectionPool`."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            coro = self._reader.read(max_bytes)
            if timeout is not None:
                return await asyncio.wait_for(coro, timeout=timeout)
            return await coro
        except TimeoutError as exc:
            raise httpcore.ReadTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ReadError(str(exc)) from exc

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        try:
            self._writer.write(buffer)
            coro = self._writer.drain()
            if timeout is not None:
                await asyncio.wait_for(coro, timeout=timeout)
            else:
                await coro
        except TimeoutError as exc:
            raise httpcore.WriteTimeout(str(exc)) from exc
        except (OSError, ConnectionError, RuntimeError) as exc:
            raise httpcore.WriteError(str(exc)) from exc

    async def aclose(self) -> None:
        if not self._writer.is_closing():
            self._writer.close()
        try:
            await self._writer.wait_closed()
        except (OSError, RuntimeError):
            pass

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("TLS is not used on Hermes netns loopback sockets")

    def get_extra_info(self, info: str) -> Any:
        if info == "socket":
            return self._writer.get_extra_info("socket")
        if info == "client_addr":
            return self._writer.get_extra_info("sockname")
        if info == "server_addr":
            return self._writer.get_extra_info("peername")
        if info == "is_readable":
            if self._reader.at_eof() or self._writer.is_closing():
                return True
            return _is_socket_readable(self._writer.get_extra_info("socket"))
        return self._writer.get_extra_info(info)


class _NetnsAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """`httpcore` backend that dials through `HermesNetnsTransport` with PID refresh."""

    def __init__(self, transport: HermesNetnsTransport) -> None:
        self._transport = transport

    async def _open_stream(
        self,
        pid: int,
        port: int,
        timeout: float | None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None,
    ) -> httpcore.AsyncNetworkStream:
        sock = await self._transport.dialer.dial(pid, port, timeout=timeout)
        try:
            if socket_options:
                for option in socket_options:
                    sock.setsockopt(*option)
            if hasattr(sock, "setblocking"):
                sock.setblocking(False)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(sock=sock),
                timeout=timeout,
            )
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        return _AsyncioSocketNetworkStream(reader, writer)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del host, local_address
        pid = await self._transport.resolve_pid()
        try:
            return await self._open_stream(pid, port, timeout, socket_options)
        except AgentOfflineError:
            raise
        except (OSError, FileNotFoundError, TimeoutError, httpcore.ConnectError, httpcore.ConnectTimeout):
            # Stale container PID: invalidate and re-query Docker Engine once under lock.
            new_pid = await self._transport.refresh_pid(stale_pid=pid)
            try:
                return await self._open_stream(new_pid, port, timeout, socket_options)
            except AgentOfflineError:
                raise
            except (
                OSError,
                FileNotFoundError,
                TimeoutError,
                httpcore.ConnectError,
                httpcore.ConnectTimeout,
            ) as retry_exc:
                self._transport.invalidate_pid(stale_pid=new_pid)
                raise AgentOfflineError(
                    f"Agent '{self._transport.agent_id}' unreachable on netns :{port} "
                    f"(pid={new_pid}): {retry_exc}"
                ) from retry_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix domain sockets are not supported by HermesNetnsTransport")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _TransportByteStream(httpx.AsyncByteStream):
    def __init__(self, httpcore_stream: AsyncIterator[bytes]) -> None:
        self._stream = httpcore_stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except Exception as exc:
            mapped = _map_httpcore_exc(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    async def aclose(self) -> None:
        aclose = getattr(self._stream, "aclose", None)
        if aclose is not None:
            await aclose()


class HermesNetnsTransport(httpx.AsyncBaseTransport):
    """Custom `httpx.AsyncBaseTransport` bridging into a Hermes container netns."""

    def __init__(
        self,
        *,
        agent_id: str,
        container_target: str,
        pid_resolver: Callable[[str], int],
        dialer: NetnsLoopbackDialer,
        limits: httpx.Limits = httpx.Limits(max_connections=20, max_keepalive_connections=4),
        keepalive_expiry: float = 15.0,
    ) -> None:
        self.agent_id = agent_id
        self.container_target = container_target
        self._pid_resolver = pid_resolver
        self.dialer = dialer
        self._cached_pid: int | None = None
        self._pid_lock = asyncio.Lock()
        self._backend = _NetnsAsyncNetworkBackend(self)
        self._pool = httpcore.AsyncConnectionPool(
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=self._backend,
        )

    @property
    def cached_pid(self) -> int | None:
        return self._cached_pid

    def invalidate_pid(self, stale_pid: int | None = None) -> None:
        """Clear cached PID unconditionally or only if it still matches `stale_pid`."""
        if stale_pid is None or self._cached_pid == stale_pid:
            self._cached_pid = None

    async def _query_and_cache_pid_locked(self) -> int:
        pid = int(await asyncio.to_thread(self._pid_resolver, self.container_target))
        if pid <= 0:
            self._cached_pid = None
            raise AgentOfflineError(
                f"Agent '{self.agent_id}' ({self.container_target}) is offline (pid={pid})"
            )
        self._cached_pid = pid
        return pid

    async def resolve_pid(self, force_refresh: bool = False) -> int:
        """Return cached running PID or query `pid_resolver`, raising `AgentOfflineError` if 0."""
        async with self._pid_lock:
            if not force_refresh and self._cached_pid is not None and self._cached_pid > 0:
                return self._cached_pid
            return await self._query_and_cache_pid_locked()

    async def refresh_pid(self, stale_pid: int) -> int:
        """Invalidate `stale_pid` if still cached and resolve the current PID once under lock."""
        async with self._pid_lock:
            if (
                self._cached_pid is not None
                and self._cached_pid != stale_pid
                and self._cached_pid > 0
            ):
                return self._cached_pid
            self._cached_pid = None
            return await self._query_and_cache_pid_locked()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            resp = await self._pool.handle_async_request(core_req)
        except Exception as exc:
            mapped = _map_httpcore_exc(exc)
            if mapped is not None:
                raise mapped from exc
            raise

        assert hasattr(resp.stream, "__aiter__")
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_TransportByteStream(resp.stream),  # type: ignore[arg-type]
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()
        self.dialer.close()


class HermesAdapter(AgentAdapter):
    """Adapter for the 5 Hermes v0.21.6 containers (`toy`, `old`, `coin`, `candy`, `pencil`)."""

    def __init__(
        self,
        spec: AgentSpec,
        pid_resolver: Callable[[str], int] | None = None,
        dialer: Callable[[int, int], socket.socket] | None = None,
        *,
        api_key: str | None = None,
        port: int = HERMES_API_PORT,
        request_timeout: httpx.Timeout | float | None = None,
        limits: httpx.Limits | None = None,
    ) -> None:
        self.spec = spec
        self._explicit_api_key = api_key
        self._port = port
        self._netns_dialer = NetnsLoopbackDialer(custom_dialer=dialer)
        self._transport = HermesNetnsTransport(
            agent_id=spec.id,
            container_target=spec.container_name or spec.id,
            pid_resolver=pid_resolver or docker_pid_resolver,
            dialer=self._netns_dialer,
            limits=limits
            if limits is not None
            else httpx.Limits(max_connections=20, max_keepalive_connections=4),
        )
        timeout = (
            request_timeout
            if request_timeout is not None
            else httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)
        )
        self._client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self._port}",
            transport=self._transport,
            timeout=timeout,
        )
        self._run_id_map: OrderedDict[str, str] = OrderedDict()

    def _auth_headers(self) -> dict[str, str]:
        key = (
            self._explicit_api_key
            if self._explicit_api_key is not None
            else load_hermes_api_key(self.spec.host_home)
        )
        if not key:
            return {}
        return {"Authorization": f"Bearer {key}"}

    def _state_db_path(self) -> Path:
        return self.spec.host_home / "state.db"

    def _state_db_uri(self) -> str:
        return f"{self._state_db_path().resolve().as_uri()}?mode=ro"

    def _invalidate_observed_pid(self, observed_pid: int | None) -> None:
        stale_pid = observed_pid if observed_pid is not None else self._transport.cached_pid
        if stale_pid is not None:
            self._transport.invalidate_pid(stale_pid=stale_pid)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        merged_headers = {**self._auth_headers(), **(headers or {})}
        for attempt in range(2):
            observed_pid = self._transport.cached_pid
            try:
                resp = await self._client.request(
                    method,
                    path,
                    json=json_body,
                    headers=merged_headers,
                )
                break
            except AgentOfflineError:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt == 0:
                    self._invalidate_observed_pid(observed_pid)
                    continue
                raise AgentOfflineError(
                    f"Agent '{self.spec.id}' connection failed: {exc}"
                ) from exc
            except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
                can_retry = attempt == 0 and (
                    method in {"GET", "HEAD", "PATCH", "DELETE"}
                    or "Idempotency-Key" in merged_headers
                )
                if can_retry:
                    self._invalidate_observed_pid(observed_pid)
                    continue
                raise AgentOfflineError(
                    f"Agent '{self.spec.id}' transport error: {exc}"
                ) from exc
            except httpx.TimeoutException as exc:
                # ReadTimeout / WriteTimeout / PoolTimeout do not imply a dead container
                # or changed PID; leave cached PID and active pooled streams untouched.
                raise AgentUpstreamError(
                    f"Hermes '{self.spec.id}' {method} {path} timed out: {exc}",
                    status_code=504,
                ) from exc

        if resp.status_code >= 400:
            detail = resp.text.strip() or f"HTTP {resp.status_code}"
            raise AgentUpstreamError(
                f"Hermes '{self.spec.id}' {method} {path} failed ({resp.status_code}): {detail}",
                status_code=resp.status_code,
            )
        return resp

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        resp = await self._request(method, path, json_body=json_body, headers=headers)
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    def _open_state_db(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self._state_db_uri(), uri=True, timeout=5.0)

    async def _read_active_telegram_session_id(self) -> str:
        """Read the active Telegram DM session_id from Hermes `gateway_routing` (read-only)."""
        db_path = self._state_db_path()
        if not db_path.is_file():
            return ""
        try:
            async with self._open_state_db() as conn:
                tbl = await (
                    await conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gateway_routing'"
                    )
                ).fetchone()
                if tbl is None:
                    return ""
                row = await (
                    await conn.execute(
                        """
                        SELECT entry_json
                        FROM gateway_routing
                        WHERE session_key LIKE '%:telegram:dm:%'
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """
                    )
                ).fetchone()
                if row is None:
                    row = await (
                        await conn.execute(
                            """
                            SELECT entry_json
                            FROM gateway_routing
                            WHERE session_key LIKE '%telegram%'
                            ORDER BY updated_at DESC
                            LIMIT 1
                            """
                        )
                    ).fetchone()
                if row is None or not row[0]:
                    return ""
                parsed = json.loads(str(row[0]))
                if isinstance(parsed, dict):
                    return str(parsed.get("session_id") or "").strip()
        except (aiosqlite.Error, OSError, ValueError):
            return ""
        return ""

    async def _read_session_rows_from_db(
        self, session_id: str | None = None
    ) -> dict[str, tuple[dict[str, Any], int]]:
        db_path = self._state_db_path()
        if not db_path.is_file():
            return {}

        async with self._open_state_db() as conn:
            conn.row_factory = aiosqlite.Row
            col_rows = await (await conn.execute("PRAGMA table_info(sessions)")).fetchall()
            cols = {str(r["name"]) for r in col_rows}
            source_col = "source" if "source" in cols else "'' AS source"
            if session_id is not None:
                sess_cursor = await conn.execute(
                    f"""
                    SELECT id, title, model, parent_session_id, started_at, last_activity_at,
                           message_count, tool_call_count, input_tokens, output_tokens,
                           cache_read_tokens, cache_write_tokens, reasoning_tokens,
                           estimated_cost_usd, actual_cost_usd, archived, {source_col}
                    FROM sessions
                    WHERE id = ?
                    """,
                    (session_id,),
                )
                msg_cursor = await conn.execute(
                    """
                    SELECT session_id,
                           COALESCE(SUM(
                               CASE WHEN COALESCE(token_count, 0) > 0 THEN token_count
                                    ELSE (LENGTH(COALESCE(content, '')) + LENGTH(COALESCE(tool_calls, '')) + 3) / 4
                               END
                           ), 0) AS active_tokens
                    FROM messages
                    WHERE session_id = ? AND active = 1
                    GROUP BY session_id
                    """,
                    (session_id,),
                )
            else:
                sess_cursor = await conn.execute(
                    f"""
                    SELECT id, title, model, parent_session_id, started_at, last_activity_at,
                           message_count, tool_call_count, input_tokens, output_tokens,
                           cache_read_tokens, cache_write_tokens, reasoning_tokens,
                           estimated_cost_usd, actual_cost_usd, archived, {source_col}
                    FROM sessions
                    """
                )
                msg_cursor = await conn.execute(
                    """
                    SELECT session_id,
                           COALESCE(SUM(
                               CASE WHEN COALESCE(token_count, 0) > 0 THEN token_count
                                    ELSE (LENGTH(COALESCE(content, '')) + LENGTH(COALESCE(tool_calls, '')) + 3) / 4
                               END
                           ), 0) AS active_tokens
                    FROM messages
                    WHERE active = 1
                    GROUP BY session_id
                    """
                )
            sess_rows = await sess_cursor.fetchall()
            msg_rows = await msg_cursor.fetchall()

        active_tokens_by_sid = {
            str(r["session_id"]): int(r["active_tokens"] or 0) for r in msg_rows
        }
        result: dict[str, tuple[dict[str, Any], int]] = {}
        for row in sess_rows:
            row_dict = dict(row)
            sid = str(row_dict["id"])
            result[sid] = (row_dict, active_tokens_by_sid.get(sid, 0))
        return result

    def _row_to_token_usage(self, row: dict[str, Any], active_msg_tokens: int) -> TokenUsage:
        input_tokens = int(row.get("input_tokens") or 0)
        output_tokens = int(row.get("output_tokens") or 0)
        cache_read = int(row.get("cache_read_tokens") or 0)
        cache_write = int(row.get("cache_write_tokens") or 0)
        reasoning_tokens = int(row.get("reasoning_tokens") or 0)
        est_cost = row.get("estimated_cost_usd")
        if est_cost is None:
            est_cost = row.get("actual_cost_usd") or 0.0
        context_tokens = (
            active_msg_tokens
            if active_msg_tokens > 0
            else (input_tokens + cache_read + cache_write + output_tokens)
        )
        return TokenUsage(
            context_tokens=context_tokens,
            context_limit=self.spec.context_limit,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cache_read,
            reasoning_tokens=reasoning_tokens,
            estimated_cost_usd=float(est_cost or 0.0),
        )

    async def get_status(self) -> AgentStatus:
        try:
            payload = await self._request_json("GET", "/health")
            pid = self._transport.cached_pid
            if not isinstance(payload, dict):
                payload = {}
            model = str(payload.get("model") or "").strip()
            if not model:
                model = load_hermes_configured_model(self.spec.host_home)
            if model:
                resolved_limit = resolve_model_context_limit(
                    model, default=self.spec.context_limit
                )
                if resolved_limit > self.spec.context_limit:
                    self.spec.context_limit = resolved_limit
            active_sid = str(payload.get("active_session_id") or "").strip()
            if not active_sid:
                active_sid = await self._read_active_telegram_session_id()
            return AgentStatus(
                agent_id=self.spec.id,
                online=True,
                runtime_type=self.spec.runtime_type,
                pid=pid,
                model=model,
                version=str(payload.get("version") or ""),
                active_session_id=active_sid,
                detail=str(payload.get("status") or "ok"),
            )
        except (AgentOfflineError, AgentUpstreamError, httpx.HTTPError) as exc:
            return AgentStatus(
                agent_id=self.spec.id,
                online=False,
                runtime_type=self.spec.runtime_type,
                pid=None,
                model=load_hermes_configured_model(self.spec.host_home),
                detail=str(exc),
            )

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        payload = await self._request_json("GET", "/api/sessions")
        if isinstance(payload, dict):
            if isinstance(payload.get("sessions"), list):
                raw_items = payload["sessions"]
            elif isinstance(payload.get("data"), list):
                raw_items = payload["data"]
            else:
                raw_items = []
        elif isinstance(payload, list):
            raw_items = payload
        else:
            raw_items = []

        db_rows = await self._read_session_rows_from_db()
        active_tg_sid = await self._read_active_telegram_session_id()
        hidden_noise_sources = {"cron", "subagent", "oneshot"}
        sessions: list[SessionSummary] = []
        seen_ids: set[str] = set()
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or item.get("session_id") or "")
            if not sid:
                continue
            seen_ids.add(sid)
            db_entry = db_rows.get(sid)
            db_row = db_entry[0] if db_entry else {}
            active_msg_tokens = db_entry[1] if db_entry else 0
            source = str(item.get("source") or db_row.get("source") or "").strip().lower()
            is_tg_active = bool(active_tg_sid and sid == active_tg_sid)
            if not is_tg_active and source in hidden_noise_sources:
                continue

            archived = bool(
                item.get("archived") if "archived" in item else db_row.get("archived", False)
            )
            if archived and not include_archived:
                continue

            usage = (
                self._row_to_token_usage(db_row, active_msg_tokens)
                if db_entry
                else TokenUsage(context_limit=self.spec.context_limit)
            )
            updated_raw = (
                item.get("updated_at")
                or item.get("last_activity_at")
                or db_row.get("last_activity_at")
                or db_row.get("started_at")
            )
            parent_sid = item.get("parent_session_id")
            if parent_sid is None:
                parent_sid = db_row.get("parent_session_id")
            msg_count = item.get("message_count")
            if msg_count is None:
                msg_count = db_row.get("message_count", 0)

            sessions.append(
                SessionSummary(
                    id=sid,
                    agent_id=self.spec.id,
                    title=str(item.get("title") or db_row.get("title") or ""),
                    parent_session_id=str(parent_sid) if parent_sid else None,
                    updated_at=_coerce_timestamp(updated_raw),
                    message_count=int(msg_count or 0),
                    usage=usage,
                    archived=archived,
                    source="web" if source == "api_server" else source,
                    is_telegram_active=is_tg_active,
                )
            )

        # Ensure the active Telegram DM session is always present even if outside GET /api/sessions limit.
        if active_tg_sid and active_tg_sid not in seen_ids and active_tg_sid in db_rows:
            db_row, active_msg_tokens = db_rows[active_tg_sid]
            seen_ids.add(active_tg_sid)
            sessions.append(
                SessionSummary(
                    id=active_tg_sid,
                    agent_id=self.spec.id,
                    title=str(db_row.get("title") or "Telegram DM"),
                    parent_session_id=(
                        str(db_row["parent_session_id"])
                        if db_row.get("parent_session_id")
                        else None
                    ),
                    updated_at=_coerce_timestamp(
                        db_row.get("last_activity_at") or db_row.get("started_at")
                    ),
                    message_count=int(db_row.get("message_count") or 0),
                    usage=self._row_to_token_usage(db_row, active_msg_tokens),
                    archived=False,
                    source="telegram",
                    is_telegram_active=True,
                )
            )

        # Hermes GET /api/sessions omits archived sessions; merge them from state.db when requested.
        if include_archived:
            for sid, (db_row, active_msg_tokens) in db_rows.items():
                if sid in seen_ids:
                    continue
                if not bool(db_row.get("archived", False)):
                    continue
                source = str(db_row.get("source") or "").strip().lower()
                if source in hidden_noise_sources:
                    continue
                sessions.append(
                    SessionSummary(
                        id=sid,
                        agent_id=self.spec.id,
                        title=str(db_row.get("title") or ""),
                        parent_session_id=(
                            str(db_row["parent_session_id"])
                            if db_row.get("parent_session_id")
                            else None
                        ),
                        updated_at=_coerce_timestamp(
                            db_row.get("last_activity_at") or db_row.get("started_at")
                        ),
                        message_count=int(db_row.get("message_count") or 0),
                        usage=self._row_to_token_usage(db_row, active_msg_tokens),
                        archived=True,
                        source="web" if source == "api_server" else source,
                        is_telegram_active=False,
                    )
                )

        sessions.sort(key=lambda s: (not s.is_telegram_active, -s.updated_at))
        return sessions

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        body: dict[str, Any] = {"title": title}
        if parent_session_id is not None:
            body["parent_session_id"] = parent_session_id

        payload = await self._request_json("POST", "/api/sessions", json_body=body)
        if isinstance(payload, dict) and isinstance(payload.get("session"), dict):
            sess = payload["session"]
        elif isinstance(payload, dict):
            sess = payload
        else:
            sess = {}

        sid = str(sess.get("id") or sess.get("session_id") or "")
        if not sid:
            raise AgentUpstreamError(
                f"Hermes '{self.spec.id}' POST /api/sessions returned no session id",
                status_code=502,
            )

        return SessionSummary(
            id=sid,
            agent_id=self.spec.id,
            title=str(sess.get("title") if sess.get("title") is not None else title),
            parent_session_id=(
                str(sess["parent_session_id"])
                if sess.get("parent_session_id")
                else parent_session_id
            ),
            updated_at=_coerce_timestamp(
                sess.get("updated_at") or sess.get("last_activity_at") or sess.get("started_at")
            ),
            message_count=int(sess.get("message_count") or 0),
            usage=TokenUsage(context_limit=self.spec.context_limit),
            archived=bool(sess.get("archived", False)),
        )

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        encoded_sid = _validate_path_segment(session_id, "session_id")
        await self._request_json(
            "PATCH",
            f"/api/sessions/{encoded_sid}",
            json_body={"archived": archived},
        )

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        db_rows = await self._read_session_rows_from_db(session_id=session_id)
        if session_id not in db_rows:
            return TokenUsage(context_limit=self.spec.context_limit)
        row, active_msg_tokens = db_rows[session_id]
        return self._row_to_token_usage(row, active_msg_tokens)

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        db_path = self._state_db_path()
        if not db_path.is_file():
            return []

        async with self._open_state_db() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """
                SELECT id, role, content, tool_call_id, tool_calls, tool_name, token_count, timestamp
                FROM messages
                WHERE session_id = ? AND active = 1
                ORDER BY timestamp ASC, id ASC
                """,
                (session_id,),
            )
            rows = await cursor.fetchall()

        turns: list[TranscriptTurn] = []
        for row in rows:
            content = row["content"]
            turns.append(
                TranscriptTurn(
                    role=str(row["role"] or ""),
                    content=str(content) if content is not None else "",
                    tool_name=str(row["tool_name"]) if row["tool_name"] is not None else None,
                    token_count=int(row["token_count"] or 0),
                    timestamp=_coerce_timestamp(row["timestamp"]),
                )
            )
        return turns

    def _build_turn_content(
        self, prompt: str, attachments: Sequence[AttachmentRef]
    ) -> str | list[dict[str, Any]]:
        if not attachments:
            return prompt

        text_sections: list[str] = [prompt] if prompt else []
        image_parts: list[dict[str, Any]] = []
        for att in attachments:
            safe_attr_name = html.escape(att.filename, quote=True)
            safe_attr_type = html.escape(att.mime_type, quote=True)
            safe_attr_path = html.escape(att.agent_visible_path, quote=True)
            lines = [
                f'<attachment name="{safe_attr_name}" type="{safe_attr_type}" '
                f'path="{safe_attr_path}">'
            ]
            if att.transcript:
                lines.append(f"<transcript>\n{att.transcript}\n</transcript>")
            if att.extracted_text:
                lines.append(f"<extracted_text>\n{att.extracted_text}\n</extracted_text>")
            lines.append("</attachment>")
            text_sections.append("\n".join(lines))
            for url in att.image_data_urls:
                image_parts.append({"type": "image_url", "image_url": {"url": url}})

        parts: list[dict[str, Any]] = []
        if text_sections:
            parts.append({"type": "text", "text": "\n\n".join(text_sections)})
        parts.extend(image_parts)
        return parts

    def _remember_run_mapping(self, hub_run_id: str, upstream_run_id: str) -> None:
        self._run_id_map[hub_run_id] = upstream_run_id
        self._run_id_map.move_to_end(hub_run_id)
        while len(self._run_id_map) > 256:
            self._run_id_map.popitem(last=False)

    def _resolve_upstream_run_id(self, run_id: str) -> str:
        return self._run_id_map.get(run_id, run_id)

    def _normalize_sse_event(
        self, raw_event_name: str, data_lines: list[str]
    ) -> tuple[RunStreamEvent | None, bool]:
        if not data_lines and not raw_event_name:
            return None, False

        raw_data = "\n".join(data_lines)
        if raw_data.strip() == "[DONE]":
            return None, True

        parsed_data: dict[str, Any]
        if not raw_data:
            parsed_data = {}
        else:
            try:
                loaded = json.loads(raw_data)
                parsed_data = loaded if isinstance(loaded, dict) else {"value": loaded}
            except ValueError:
                parsed_data = {"delta": raw_data}

        ev_key = raw_event_name.strip()
        if not ev_key or ev_key == "message":
            ev_key = str(parsed_data.get("type") or parsed_data.get("event") or "").strip()

        normalized = _SSE_EVENT_ALIASES.get(ev_key, ev_key)
        if not normalized and "choices" in parsed_data:
            choices = parsed_data.get("choices") or []
            delta = choices[0].get("delta", {}) if choices and isinstance(choices[0], dict) else {}
            reasoning = delta.get("reasoning") or delta.get("reasoning_content")
            if reasoning:
                normalized = "thinking.delta"
                parsed_data.setdefault("delta", reasoning)
            else:
                normalized = "text.delta"
                if isinstance(delta.get("content"), str):
                    parsed_data.setdefault("delta", delta["content"])
        if not normalized:
            normalized = "text.delta"

        return RunStreamEvent(event_type=normalized, data=parsed_data), False

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        idempotency_key = run_id or uuid.uuid4().hex
        content_payload = self._build_turn_content(prompt, attachments)
        start_payload = await self._request_json(
            "POST",
            "/v1/runs",
            json_body={
                "session_id": session_id,
                "input": [{"role": "user", "content": content_payload}],
            },
            headers={
                "Idempotency-Key": idempotency_key,
                "X-Hermes-Session-Id": session_id,
            },
        )
        upstream_run_id = ""
        if isinstance(start_payload, dict):
            upstream_run_id = str(
                start_payload.get("run_id") or start_payload.get("id") or ""
            )
        if not upstream_run_id:
            raise AgentUpstreamError(
                f"Hermes '{self.spec.id}' POST /v1/runs returned no run_id",
                status_code=502,
            )

        if run_id:
            self._remember_run_mapping(run_id, upstream_run_id)

        encoded_run_id = _validate_path_segment(upstream_run_id, "run_id")
        stream_timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
        stream_headers = {**self._auth_headers(), "Accept": "text/event-stream"}

        event_name = ""
        data_lines: list[str] = []
        saw_terminal = False
        saw_usage = False

        async def _emit_state_db_usage() -> RunStreamEvent | None:
            try:
                usage = await self.get_session_usage(session_id)
            except Exception:
                return None
            if (
                usage.context_tokens <= 0
                and usage.input_tokens <= 0
                and usage.output_tokens <= 0
            ):
                return None
            return RunStreamEvent(
                "usage.updated",
                {
                    "context_tokens": usage.context_tokens,
                    "context_limit": usage.context_limit,
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "cached_tokens": usage.cached_tokens,
                    "reasoning_tokens": usage.reasoning_tokens,
                    "estimated_cost_usd": usage.estimated_cost_usd,
                },
            )

        try:
            async with self._client.stream(
                "GET",
                f"/v1/runs/{encoded_run_id}/events",
                headers=stream_headers,
                timeout=stream_timeout,
            ) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace").strip()
                    raise AgentUpstreamError(
                        f"Hermes '{self.spec.id}' SSE stream failed ({resp.status_code}): {body}",
                        status_code=resp.status_code,
                    )

                async for line in resp.aiter_lines():
                    if line == "":
                        event, is_done = self._normalize_sse_event(event_name, data_lines)
                        event_name = ""
                        data_lines = []
                        if is_done:
                            if not saw_usage:
                                usage_ev = await _emit_state_db_usage()
                                if usage_ev is not None:
                                    saw_usage = True
                                    yield usage_ev
                            if not saw_terminal:
                                saw_terminal = True
                                yield RunStreamEvent("run.completed", {})
                            return
                        if event is not None:
                            if event.event_type == "usage.updated":
                                saw_usage = True
                            elif event.event_type == "run.completed":
                                if not saw_usage:
                                    usage_ev = await _emit_state_db_usage()
                                    if usage_ev is not None:
                                        saw_usage = True
                                        yield usage_ev
                                saw_terminal = True
                            elif event.event_type == "run.failed":
                                saw_terminal = True
                            yield event
                        continue

                    if line.startswith(":"):
                        continue

                    if ":" in line:
                        field, value = line.split(":", 1)
                        if value.startswith(" "):
                            value = value[1:]
                    else:
                        field, value = line, ""

                    if field == "event":
                        event_name = value
                    elif field == "data":
                        data_lines.append(value)
        except AgentOfflineError:
            raise
        except httpx.TimeoutException as exc:
            raise AgentUpstreamError(
                f"Hermes '{self.spec.id}' SSE stream timed out: {exc}",
                status_code=504,
            ) from exc
        except httpx.TransportError as exc:
            raise AgentOfflineError(
                f"Hermes '{self.spec.id}' SSE stream disconnected: {exc}"
            ) from exc

        if data_lines or event_name:
            event, is_done = self._normalize_sse_event(event_name, data_lines)
            if is_done and not saw_terminal:
                if not saw_usage:
                    usage_ev = await _emit_state_db_usage()
                    if usage_ev is not None:
                        yield usage_ev
                yield RunStreamEvent("run.completed", {})
            elif event is not None:
                if event.event_type == "run.completed" and not saw_usage:
                    usage_ev = await _emit_state_db_usage()
                    if usage_ev is not None:
                        yield usage_ev
                yield event

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        validated_choice = validate_approval_choice(choice)
        upstream_run_id = self._resolve_upstream_run_id(run_id)
        encoded_run_id = _validate_path_segment(upstream_run_id, "run_id")
        await self._request_json(
            "POST",
            f"/v1/runs/{encoded_run_id}/approval",
            json_body={"choice": validated_choice, "request_id": request_id},
        )

    async def stop_run(self, run_id: str) -> None:
        upstream_run_id = self._resolve_upstream_run_id(run_id)
        encoded_run_id = _validate_path_segment(upstream_run_id, "run_id")
        await self._request_json("POST", f"/v1/runs/{encoded_run_id}/stop")

    async def list_jobs(self) -> list[dict[str, Any]]:
        """Fetch Hermes cron jobs via `:8642/api/jobs` (for Task 8 CronCollector)."""
        payload = await self._request_json("GET", "/api/jobs")
        if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
            return [j for j in payload["jobs"] if isinstance(j, dict)]
        if isinstance(payload, list):
            return [j for j in payload if isinstance(j, dict)]
        return []

    async def control_job(self, job_id: str, action: str) -> dict[str, Any]:
        """Execute `pause`, `resume`, or `run` on a Hermes cron job via `:8642`."""
        normalized = action.strip().lower()
        if normalized not in {"pause", "resume", "run"}:
            raise ValueError(f"Unsupported Hermes job action: {action!r}")
        encoded_job_id = _validate_path_segment(job_id, "job_id")
        payload = await self._request_json("POST", f"/api/jobs/{encoded_job_id}/{normalized}")
        return payload if isinstance(payload, dict) else {"result": payload}

    async def pause_job(self, job_id: str) -> dict[str, Any]:
        return await self.control_job(job_id, "pause")

    async def resume_job(self, job_id: str) -> dict[str, Any]:
        return await self.control_job(job_id, "resume")

    async def run_job(self, job_id: str) -> dict[str, Any]:
        return await self.control_job(job_id, "run")

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        safe_name = sanitize_upload_filename(filename)
        staging_dir = (self.spec.host_home / "cache" / "web_uploads").resolve()
        host_path = (staging_dir / safe_name).resolve()
        if not host_path.is_relative_to(staging_dir):
            raise ValueError(f"Unsafe upload path for {filename!r}")
        mount = self.spec.container_mount.rstrip("/")
        container_path = f"{mount}/cache/web_uploads/{safe_name}"
        return host_path, container_path

    async def aclose(self) -> None:
        await self._client.aclose()
        self._netns_dialer.close()
