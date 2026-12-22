"""Non-blocking VPS telemetry sampler, Docker/systemd health inspector, and history store."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.hermes import HERMES_CONTAINER_NAMES
from app.adapters.ops_copilot import ALLOWED_RESTART_AGENTS
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets

DEFAULT_TRACKED_SYSTEMD_UNITS: tuple[str, ...] = (
    "belya.service",
    "almaz.service",
    "agent-hub.service",
)
AGENT_DOCKER_NAMES: frozenset[str] = frozenset(HERMES_CONTAINER_NAMES.values())
AGENT_SYSTEMD_UNITS: frozenset[str] = frozenset(
    {"belya.service", "almaz.service", "agent-hub.service"}
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class UnitHealth:
    """Health summary for a single systemd service or Docker container."""

    name: str
    kind: str  # "systemd" | "docker"
    active_state: str
    sub_state: str = ""
    pid: int = 0
    memory_bytes: int = 0
    cpu_pct: float = 0.0
    healthy: bool = False
    detail: str = ""


@dataclass(slots=True)
class VpsSnapshot:
    """Normalized point-in-time VPS telemetry snapshot."""

    recorded_at: float
    cpu_pct: float
    load1: float
    load5: float
    load15: float
    mem_used_bytes: int
    mem_total_bytes: int
    swap_used_bytes: int
    swap_total_bytes: int
    disk_used_bytes: int
    disk_free_bytes: int
    disk_pct: float
    agents_up: int
    containers_up: int
    units: list[UnitHealth] = field(default_factory=list)


def serialize_snapshot(snapshot: VpsSnapshot) -> dict[str, Any]:
    """Convert VpsSnapshot dataclass into a JSON-serializable dictionary."""
    return asdict(snapshot)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _default_command_runner(
    args: Sequence[str], *, timeout: float = 15.0
) -> dict[str, Any]:
    if not args or shutil.which(args[0]) is None:
        return {"returncode": 127, "stdout": "", "stderr": "command not found"}
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"returncode": 124, "stdout": "", "stderr": "command timed out"}
    return {
        "returncode": int(proc.returncode or 0),
        "stdout": stdout_b.decode("utf-8", errors="replace"),
        "stderr": stderr_b.decode("utf-8", errors="replace"),
    }


def _parse_proc_stat_totals(text: str) -> tuple[int, int] | None:
    """Extract aggregate (total_jiffies, idle_all_jiffies) from `/proc/stat` text."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        if parts[0] != "cpu" or len(parts) < 5:
            continue
        try:
            values = [int(tok) for tok in parts[1:]]
        except ValueError:
            return None
        idle = values[3]
        iowait = values[4] if len(values) > 4 else 0
        # Use standard Linux CPU fields (user..steal, first 8 counters if present).
        total = sum(values[:8])
        return total, idle + iowait
    return None


def _parse_proc_meminfo(text: str) -> tuple[int, int, int, int]:
    """Parse `/proc/meminfo` -> (mem_used_bytes, mem_total_bytes, swap_used_bytes, swap_total_bytes)."""
    values_kb: dict[str, int] = {}
    for raw_line in text.splitlines():
        if ":" not in raw_line:
            continue
        key, rest = raw_line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            values_kb[key.strip()] = int(tokens[0])
        except ValueError:
            continue

    mem_total_kb = values_kb.get("MemTotal", 0)
    if "MemAvailable" in values_kb:
        mem_avail_kb = values_kb["MemAvailable"]
    else:
        mem_avail_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
    mem_used_kb = max(0, mem_total_kb - mem_avail_kb)

    swap_total_kb = values_kb.get("SwapTotal", 0)
    swap_free_kb = values_kb.get("SwapFree", 0)
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)

    return (
        mem_used_kb * 1024,
        mem_total_kb * 1024,
        swap_used_kb * 1024,
        swap_total_kb * 1024,
    )


def _parse_proc_loadavg(text: str) -> tuple[float, float, float] | None:
    parts = text.strip().split()
    if len(parts) < 3:
        return None
    try:
        return float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        return None


def _read_proc_vmrss_bytes(pid: int) -> int | None:
    """Read true process VmRSS bytes from /proc/<pid>/status (excludes kernel page cache)."""
    if pid <= 0:
        return None
    status_path = Path(f"/proc/{pid}/status")
    try:
        text = status_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * 1024
    return None


def _parse_systemctl_show_output(stdout: str, requested_units: Sequence[str]) -> list[UnitHealth]:
    """Parse `systemctl show <units...>` key=value blocks into UnitHealth entries."""
    blocks = [b.strip() for b in stdout.strip().split("\n\n") if b.strip()]
    units: list[UnitHealth] = []
    for idx, block in enumerate(blocks):
        props: dict[str, str] = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        name = props.get("Id") or (
            requested_units[idx] if idx < len(requested_units) else f"unit-{idx}"
        )
        active_state = props.get("ActiveState", "unknown")
        sub_state = props.get("SubState", "")
        try:
            pid = int(props.get("MainPID", "0") or 0)
        except ValueError:
            pid = 0
        mem_raw = props.get("MemoryCurrent", "")
        try:
            mem_bytes = int(mem_raw) if mem_raw and mem_raw.isdigit() else 0
            # systemd uses UINT64_MAX when memory accounting is unset
            if mem_bytes >= (1 << 62):
                mem_bytes = 0
        except ValueError:
            mem_bytes = 0
        # Prefer actual process VmRSS when /proc/<pid>/status is available; cgroup
        # MemoryCurrent also counts kernel file-cache pages from read-only SQLite scans.
        proc_rss = _read_proc_vmrss_bytes(pid)
        if proc_rss is not None and proc_rss > 0:
            mem_bytes = proc_rss
        healthy = active_state == "active"
        units.append(
            UnitHealth(
                name=name,
                kind="systemd",
                active_state=active_state,
                sub_state=sub_state,
                pid=pid,
                memory_bytes=mem_bytes,
                healthy=healthy,
            )
        )
    return units


def _inspect_docker_containers_sync() -> list[UnitHealth]:
    """Query Docker Engine for container status/health (best-effort)."""
    if not Path("/var/run/docker.sock").exists() and not os.environ.get("DOCKER_HOST"):
        return []
    import docker
    from docker.errors import DockerException

    client = None
    try:
        client = docker.from_env(timeout=5)
        containers = client.containers.list(all=True)
        units: list[UnitHealth] = []
        for container in containers:
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            active_state = str(state.get("Status") or container.status or "unknown")
            health_obj = state.get("Health")
            health_status = (
                str(health_obj.get("Status") or "")
                if isinstance(health_obj, dict)
                else ""
            )
            try:
                pid = int(state.get("Pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            healthy = active_state == "running" and health_status != "unhealthy"
            units.append(
                UnitHealth(
                    name=str(container.name),
                    kind="docker",
                    active_state=active_state,
                    sub_state=health_status,
                    pid=pid,
                    healthy=healthy,
                )
            )
        units.sort(key=lambda u: u.name)
        return units
    except (DockerException, OSError):
        return []
    finally:
        if client is not None:
            client.close()


class VpsMetricsService:
    """Non-blocking VPS telemetry collector and 48h SQLite metrics history service."""

    def __init__(
        self,
        db: Database,
        settings: Settings | None = None,
        *,
        proc_stat_path: Path | str = Path("/proc/stat"),
        proc_meminfo_path: Path | str = Path("/proc/meminfo"),
        proc_loadavg_path: Path | str = Path("/proc/loadavg"),
        disk_path: str = "/",
        statvfs_fn: Callable[[str], Any] = os.statvfs,
        docker_inspector: Callable[[], Awaitable[list[UnitHealth]] | list[UnitHealth]]
        | None = None,
        systemd_inspector: Callable[
            [Sequence[str]], Awaitable[list[UnitHealth]] | list[UnitHealth]
        ]
        | None = None,
        command_runner: Callable[[Sequence[str]], Awaitable[dict[str, Any]] | dict[str, Any]]
        | None = None,
        restart_runner: Callable[[str], Awaitable[dict[str, Any]] | dict[str, Any]]
        | None = None,
        tracked_systemd_units: Sequence[str] = DEFAULT_TRACKED_SYSTEMD_UNITS,
        sample_interval_seconds: float = 30.0,
        initial_delay_seconds: float = 0.5,
        retention_hours: float = 48.0,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._db = db
        self._settings = settings
        self._proc_stat_path = Path(proc_stat_path)
        self._proc_meminfo_path = Path(proc_meminfo_path)
        self._proc_loadavg_path = Path(proc_loadavg_path)
        self._disk_path = disk_path
        self._statvfs_fn = statvfs_fn
        self._docker_inspector = docker_inspector
        self._systemd_inspector = systemd_inspector
        self._command_runner = command_runner
        self._restart_runner = restart_runner
        self._tracked_systemd_units = tuple(tracked_systemd_units)
        self.sample_interval_seconds = sample_interval_seconds
        self.initial_delay_seconds = initial_delay_seconds
        self.retention_hours = retention_hours
        self._time_fn = time_fn

        self._prev_cpu: tuple[int, int] | None = None
        self._last_cpu_pct: float = 0.0

    def _read_cpu_pct(self) -> float:
        """Compute delta CPU utilization from `/proc/stat` without sleeping."""
        if not self._proc_stat_path.is_file():
            return 0.0
        try:
            text = self._proc_stat_path.read_text(encoding="utf-8")
        except OSError:
            return self._last_cpu_pct

        sample = _parse_proc_stat_totals(text)
        if sample is None:
            return self._last_cpu_pct

        total, idle_all = sample
        if self._prev_cpu is None:
            self._prev_cpu = (total, idle_all)
            self._last_cpu_pct = 0.0
            return 0.0

        prev_total, prev_idle = self._prev_cpu
        self._prev_cpu = (total, idle_all)

        delta_total = total - prev_total
        delta_idle = idle_all - prev_idle
        if delta_total <= 0:
            return self._last_cpu_pct

        busy = max(0, delta_total - max(0, delta_idle))
        pct = round(max(0.0, min(100.0, (busy / delta_total) * 100.0)), 2)
        self._last_cpu_pct = pct
        return pct

    def _read_meminfo(self) -> tuple[int, int, int, int]:
        if not self._proc_meminfo_path.is_file():
            return 0, 0, 0, 0
        try:
            text = self._proc_meminfo_path.read_text(encoding="utf-8")
        except OSError:
            return 0, 0, 0, 0
        return _parse_proc_meminfo(text)

    def _read_loadavg(self) -> tuple[float, float, float]:
        if self._proc_loadavg_path.is_file():
            try:
                parsed = _parse_proc_loadavg(
                    self._proc_loadavg_path.read_text(encoding="utf-8")
                )
                if parsed is not None:
                    return parsed
            except OSError:
                pass
        if hasattr(os, "getloadavg"):
            try:
                l1, l5, l15 = os.getloadavg()
                return round(float(l1), 2), round(float(l5), 2), round(float(l15), 2)
            except OSError:
                pass
        return 0.0, 0.0, 0.0

    def _read_disk(self) -> tuple[int, int, float]:
        try:
            st = self._statvfs_fn(self._disk_path)
            frsize = int(st.f_frsize or st.f_bsize or 4096)
            total = int(st.f_blocks) * frsize
            used = max(0, (int(st.f_blocks) - int(st.f_bfree)) * frsize)
            free = max(0, int(st.f_bavail) * frsize)
            pct = round((used / total) * 100.0, 2) if total > 0 else 0.0
            return used, free, pct
        except OSError:
            return 0, 0, 0.0

    async def _inspect_docker(self) -> list[UnitHealth]:
        if self._docker_inspector is not None:
            result = await _maybe_await(self._docker_inspector())
            return list(result) if result else []
        return await asyncio.to_thread(_inspect_docker_containers_sync)

    async def _inspect_systemd(self) -> list[UnitHealth]:
        if self._systemd_inspector is not None:
            result = await _maybe_await(
                self._systemd_inspector(self._tracked_systemd_units)
            )
            return list(result) if result else []

        if not self._tracked_systemd_units:
            return []

        cmd = [
            "systemctl",
            "show",
            *self._tracked_systemd_units,
            "--property=Id,ActiveState,SubState,MainPID,MemoryCurrent",
        ]
        if self._command_runner is not None:
            res = await _maybe_await(self._command_runner(cmd))
        else:
            res = await _default_command_runner(cmd)
        if not isinstance(res, dict) or int(res.get("returncode", 1)) != 0:
            return []
        stdout = str(res.get("stdout") or "")
        if not stdout.strip():
            return []
        return _parse_systemctl_show_output(stdout, self._tracked_systemd_units)

    async def sample_current(self) -> VpsSnapshot:
        """Read current non-blocking VPS telemetry across `/proc`, disk, Docker, and systemd."""
        recorded_at = float(self._time_fn())
        cpu_pct = self._read_cpu_pct()
        mem_used, mem_total, swap_used, swap_total = self._read_meminfo()
        load1, load5, load15 = self._read_loadavg()
        disk_used, disk_free, disk_pct = self._read_disk()

        docker_units, systemd_units = await asyncio.gather(
            self._inspect_docker(),
            self._inspect_systemd(),
        )
        units = [*systemd_units, *docker_units]

        containers_up = sum(
            1
            for u in docker_units
            if u.active_state == "running" or u.healthy
        )
        agents_up = sum(
            1
            for u in docker_units
            if u.name in AGENT_DOCKER_NAMES and (u.active_state == "running" or u.healthy)
        ) + sum(
            1
            for u in systemd_units
            if u.name in AGENT_SYSTEMD_UNITS and (u.active_state == "active" or u.healthy)
        )

        return VpsSnapshot(
            recorded_at=recorded_at,
            cpu_pct=cpu_pct,
            load1=load1,
            load5=load5,
            load15=load15,
            mem_used_bytes=mem_used,
            mem_total_bytes=mem_total,
            swap_used_bytes=swap_used,
            swap_total_bytes=swap_total,
            disk_used_bytes=disk_used,
            disk_free_bytes=disk_free,
            disk_pct=disk_pct,
            agents_up=agents_up,
            containers_up=containers_up,
            units=units,
        )

    async def record_snapshot(self, snapshot: VpsSnapshot | None = None) -> VpsSnapshot:
        """Persist a telemetry snapshot to `metrics_history` and prune rows older than retention."""
        snap = snapshot if snapshot is not None else await self.sample_current()
        cutoff = snap.recorded_at - (self.retention_hours * 3600.0)
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO metrics_history (
                    recorded_at, cpu_pct, load1, load5, load15,
                    mem_used_bytes, mem_total_bytes, swap_used_bytes, swap_total_bytes,
                    disk_used_bytes, disk_free_bytes, disk_pct, agents_up, containers_up
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap.recorded_at,
                    snap.cpu_pct,
                    snap.load1,
                    snap.load5,
                    snap.load15,
                    snap.mem_used_bytes,
                    snap.mem_total_bytes,
                    snap.swap_used_bytes,
                    snap.swap_total_bytes,
                    snap.disk_used_bytes,
                    snap.disk_free_bytes,
                    snap.disk_pct,
                    snap.agents_up,
                    snap.containers_up,
                ),
            )
            await conn.execute(
                "DELETE FROM metrics_history WHERE recorded_at < ?",
                (cutoff,),
            )
            await conn.commit()
        event_bus = getattr(self, "_event_bus", None)
        if event_bus is not None:
            try:
                await event_bus.publish("vps", "metrics.updated", serialize_snapshot(snap))
            except Exception:
                pass
        return snap

    def bind_event_bus(self, event_bus: Any) -> None:
        self._event_bus = event_bus

    async def get_history(self, hours: int = 24) -> list[dict[str, Any]]:
        """Return chronological `metrics_history` points for the requested time window."""
        clamped = max(1, min(168, int(hours)))
        cutoff = float(self._time_fn()) - (clamped * 3600.0)
        async with self._db.connect() as conn:
            cursor = await conn.execute(
                """
                SELECT recorded_at, cpu_pct, load1, load5, load15,
                       mem_used_bytes, mem_total_bytes, swap_used_bytes, swap_total_bytes,
                       disk_used_bytes, disk_free_bytes, disk_pct, agents_up, containers_up
                FROM metrics_history
                WHERE recorded_at >= ?
                ORDER BY recorded_at ASC
                """,
                (cutoff,),
            )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def restart_agent(self, agent_id: str) -> dict[str, Any]:
        """Restart one enum-locked fleet agent (`toy..pencil` Docker or `belya`/`almaz` systemd)."""
        cleaned = agent_id.strip() if isinstance(agent_id, str) else ""
        if cleaned not in ALLOWED_RESTART_AGENTS:
            raise ValueError(
                f"Invalid agent_id {agent_id!r} for restart; allowed: {ALLOWED_RESTART_AGENTS}"
            )

        if self._restart_runner is not None:
            result = await _maybe_await(self._restart_runner(cleaned))
            return dict(result) if isinstance(result, dict) else {
                "agent_id": cleaned,
                "restarted": True,
                "result": result,
            }

        extra = self._settings.configured_secrets() if self._settings is not None else ()
        if cleaned in HERMES_CONTAINER_NAMES:
            container_name = HERMES_CONTAINER_NAMES[cleaned]

            def _restart_docker() -> dict[str, Any]:
                import docker

                client = docker.from_env(timeout=20)
                try:
                    container = client.containers.get(container_name)
                    container.restart(timeout=15)
                    return {
                        "agent_id": cleaned,
                        "target": container_name,
                        "runtime": "docker",
                        "restarted": True,
                    }
                finally:
                    client.close()

            try:
                return await asyncio.to_thread(_restart_docker)
            except Exception as exc:
                raise RuntimeError(
                    scrub_secrets(
                        f"Failed to restart container {container_name}: {exc}",
                        extra_secrets=extra,
                    )
                ) from exc

        unit = f"{cleaned}.service"
        cmd = ["systemctl", "restart", unit]
        res = (
            await _maybe_await(self._command_runner(cmd))
            if self._command_runner is not None
            else await _default_command_runner(cmd, timeout=30.0)
        )
        rc = int(res.get("returncode", 1)) if isinstance(res, dict) else 1
        if rc != 0:
            err = scrub_secrets(str(res.get("stderr") or ""), extra_secrets=extra)
            raise RuntimeError(f"systemctl restart {unit} failed (rc={rc}): {err}")
        return {
            "agent_id": cleaned,
            "target": unit,
            "runtime": "systemd",
            "restarted": True,
        }

    async def poll_loop(self) -> None:
        """Periodic 30s metrics sampler background task for FastAPI lifespan."""
        if self.initial_delay_seconds > 0:
            await asyncio.sleep(self.initial_delay_seconds)
        while True:
            try:
                await self.record_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                extra = (
                    self._settings.configured_secrets()
                    if self._settings is not None
                    else ()
                )
                logger.warning(
                    "VPS metrics poll iteration failed: %s",
                    scrub_secrets(str(exc), extra_secrets=extra) or type(exc).__name__,
                )
            await asyncio.sleep(max(0.05, self.sample_interval_seconds))
