"""4-layer unified cron collector (Hermes, C99 SQLite, systemd timers, host crontabs)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from croniter import CroniterBadCronError, CroniterBadDateError, croniter

from app.adapters.base import AgentAdapter, AgentUpstreamError, coerce_timestamp
from app.adapters.ops_copilot import ALLOWED_CRON_ACTIONS, ALLOWED_HERMES_CRON_AGENTS
from app.config import Settings
from app.scrubber import scrub_secrets

CronLayer = Literal["hermes", "c99", "systemd", "host_cron"]

DEFAULT_C99_DB_PATHS: dict[str, Path] = {
    "belya": Path("/opt/charness/belya_memory.sqlite"),
    "almaz": Path("/opt/almaz/almaz_memory.sqlite"),
}

_CRON_SHORTHANDS: dict[str, tuple[str | None, str]] = {
    "@yearly": ("0 0 1 1 *", "Yearly on Jan 1 at 00:00 UTC"),
    "@annually": ("0 0 1 1 *", "Yearly on Jan 1 at 00:00 UTC"),
    "@monthly": ("0 0 1 * *", "Monthly on day 1 at 00:00 UTC"),
    "@weekly": ("0 0 * * 0", "Weekly on Sunday at 00:00 UTC"),
    "@daily": ("0 0 * * *", "Daily at 00:00 UTC"),
    "@midnight": ("0 0 * * *", "Daily at 00:00 UTC"),
    "@hourly": ("0 * * * *", "Hourly at :00"),
    "@reboot": (None, "On system reboot"),
}

_DAY_NAMES: dict[str, str] = {
    "0": "Sun",
    "7": "Sun",
    "1": "Mon",
    "2": "Tue",
    "3": "Wed",
    "4": "Thu",
    "5": "Fri",
    "6": "Sat",
}

_ENV_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=")
_PREVIEW_MAX_CHARS = 500
_FULL_OUTPUT_MAX_CHARS = 128_000


@dataclass(slots=True)
class NormalizedCronJob:
    """Normalized representation of a scheduled job across all 4 VPS cron layers."""

    id: str
    layer: CronLayer
    owner: str
    name: str
    schedule_expr: str
    human_schedule: str
    command_or_prompt: str
    enabled: bool
    last_run_at: float | None
    next_run_at: float | None
    last_status: str
    last_output_preview: str
    controllable: bool
    raw_job_id: str = ""


def serialize_cron_job(job: NormalizedCronJob) -> dict[str, Any]:
    """Convert a NormalizedCronJob dataclass to a JSON-serializable dict."""
    return asdict(job)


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


def _validate_safe_job_id(job_id: str) -> str:
    cleaned = job_id.strip() if isinstance(job_id, str) else ""
    if (
        not cleaned
        or len(cleaned) > 128
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
    ):
        raise ValueError(f"Unsafe or empty job_id: {job_id!r}")
    return cleaned


def humanize_cron_schedule(expr: str) -> str:
    """Return a concise human-readable description for a cron expression or shorthand."""
    cleaned = expr.strip()
    if not cleaned:
        return "Unscheduled"
    lowered = cleaned.lower()
    if lowered in _CRON_SHORTHANDS:
        return _CRON_SHORTHANDS[lowered][1]

    parts = cleaned.split()
    if len(parts) != 5:
        return cleaned

    minute, hour, dom, month, dow = parts
    if parts == ["*", "*", "*", "*", "*"]:
        return "Every minute"
    if minute.startswith("*/") and hour == dom == month == dow == "*":
        step = minute[2:]
        return f"Every {step} minutes" if step != "1" else "Every minute"
    if minute == "0" and hour == dom == month == dow == "*":
        return "Hourly at :00"
    if minute.isdigit() and hour.startswith("*/") and dom == month == dow == "*":
        step = hour[2:]
        return f"Every {step} hours at :{int(minute):02d}"
    if minute.isdigit() and hour.isdigit() and dom == month == "*":
        hhmm = f"{int(hour):02d}:{int(minute):02d} UTC"
        if dow == "*":
            return f"Daily at {hhmm}"
        if dow in _DAY_NAMES:
            return f"Weekly ({_DAY_NAMES[dow]}) at {hhmm}"
        return f"At {hhmm} (dow={dow})"
    return cleaned


def compute_next_run(expr: str, base_time: float) -> float | None:
    """Compute next UTC epoch timestamp for a cron expression using `croniter`."""
    cleaned = expr.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in _CRON_SHORTHANDS:
        mapped = _CRON_SHORTHANDS[lowered][0]
        if mapped is None:
            return None
        cleaned = mapped
    try:
        base_dt = datetime.fromtimestamp(base_time, tz=timezone.utc)
        nxt = croniter(cleaned, base_dt).get_next(float)
        return float(nxt)
    except (CroniterBadCronError, CroniterBadDateError, ValueError, KeyError, TypeError):
        return None


def _normalize_systemd_timestamp(raw: Any) -> float | None:
    if raw is None or raw == "" or raw == 0:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        # systemd JSON emits microseconds since epoch (~1.7e15)
        return val / 1_000_000.0 if val > 1e12 else val
    ts = coerce_timestamp(raw)
    return ts if ts > 0 else None


def _coerce_optional_ts(raw: Any) -> float | None:
    if raw is None or raw == "" or raw == 0:
        return None
    ts = coerce_timestamp(raw)
    return ts if ts > 0 else None


def _extract_hermes_schedule(raw_job: Mapping[str, Any]) -> tuple[str, str]:
    sched = raw_job.get("schedule")
    display = str(raw_job.get("schedule_display") or raw_job.get("human_schedule") or "").strip()
    if isinstance(sched, str):
        expr = sched.strip()
    elif isinstance(sched, Mapping):
        expr = str(
            sched.get("expr")
            or sched.get("cron")
            or sched.get("expression")
            or sched.get("every")
            or sched.get("at")
            or ""
        ).strip()
        if not display and sched.get("display"):
            display = str(sched["display"]).strip()
    else:
        expr = str(raw_job.get("cron") or raw_job.get("schedule_expr") or "").strip()
    human = display or humanize_cron_schedule(expr)
    return expr, human


def _derive_command_name(command: str, fallback: str) -> str:
    tokens = command.strip().split()
    for tok in tokens:
        if "=" in tok and not tok.startswith("/"):
            continue
        if tok in {"sudo", "env", "bash", "sh", "/bin/bash", "/bin/sh", "python3", "python"}:
            continue
        base = os.path.basename(tok.strip("'\""))
        if base:
            return base[:64]
    return fallback


def _parse_crontab_lines(
    text: str,
    *,
    has_user_field: bool,
    source_tag: str,
    default_owner: str,
    base_time: float,
    extra_secrets: Sequence[str],
) -> list[NormalizedCronJob]:
    jobs: list[NormalizedCronJob] = []
    entry_idx = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or _ENV_LINE_RE.match(line):
            continue

        if line.startswith("@"):
            if has_user_field:
                parts = line.split(None, 2)
                if len(parts) < 3:
                    continue
                schedule_expr, owner, command = parts[0], parts[1], parts[2].strip()
            else:
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                schedule_expr, command = parts[0], parts[1].strip()
                owner = default_owner
        else:
            if has_user_field:
                parts = line.split(None, 6)
                if len(parts) < 7:
                    continue
                schedule_expr = " ".join(parts[:5])
                owner = parts[5]
                command = parts[6].strip()
            else:
                parts = line.split(None, 5)
                if len(parts) < 6:
                    continue
                schedule_expr = " ".join(parts[:5])
                owner = default_owner
                command = parts[5].strip()

        if not command:
            continue

        entry_idx += 1
        scrubbed_cmd = scrub_secrets(command, extra_secrets=extra_secrets)
        digest = hashlib.sha256(
            f"{source_tag}:{owner}:{schedule_expr}:{command}".encode("utf-8")
        ).hexdigest()[:8]
        job_uid = f"host_cron:{source_tag}:{entry_idx}:{digest}"
        if has_user_field:
            name = f"{source_tag}" if entry_idx == 1 else f"{source_tag}#{entry_idx}"
        else:
            name = _derive_command_name(scrubbed_cmd, f"{source_tag}#{entry_idx}")

        next_run = compute_next_run(schedule_expr, base_time)
        jobs.append(
            NormalizedCronJob(
                id=job_uid,
                layer="host_cron",
                owner=owner,
                name=name,
                schedule_expr=schedule_expr,
                human_schedule=humanize_cron_schedule(schedule_expr),
                command_or_prompt=scrubbed_cmd,
                enabled=True,
                last_run_at=None,
                next_run_at=next_run,
                last_status="scheduled",
                last_output_preview="",
                controllable=False,
                raw_job_id=f"{source_tag}:{entry_idx}",
            )
        )
    return jobs


def _read_latest_output_file(
    output_job_dir: Path, *, max_chars: int
) -> tuple[str, list[dict[str, Any]]]:
    """Read newest regular file strictly contained inside `<home>/cron/output/<job_id>/`."""
    if not output_job_dir.is_dir():
        return "", []
    root_resolved = output_job_dir.resolve()
    files: list[tuple[float, str, Path, int]] = []
    try:
        for entry in output_job_dir.iterdir():
            if entry.name.startswith("."):
                continue
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
                    continue
                st = resolved.stat()
            except OSError:
                continue
            files.append((st.st_mtime, entry.name, resolved, st.st_size))
    except OSError:
        return "", []

    files.sort(key=lambda item: (item[0], item[1]), reverse=True)
    meta = [
        {"filename": name, "mtime": mtime, "size_bytes": size}
        for mtime, name, _, size in files[:20]
    ]
    if not files:
        return "", meta
    newest_path = files[0][2]
    try:
        text = newest_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", meta
    return text[:max_chars], meta


class CronCollector:
    """Normalizes and controls scheduled jobs across Hermes, C99, systemd, and host crontabs."""

    def __init__(
        self,
        agent_registry: Mapping[str, AgentAdapter] | None = None,
        *,
        settings: Settings | None = None,
        hermes_homes: Mapping[str, Path | str] | None = None,
        c99_dbs: Mapping[str, Path | str] | None = None,
        cron_d_dir: Path | str = Path("/etc/cron.d"),
        command_runner: Callable[[Sequence[str]], Awaitable[dict[str, Any]] | dict[str, Any]]
        | None = None,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._registry: dict[str, AgentAdapter] = dict(agent_registry or {})
        self._settings = settings
        self._explicit_hermes_homes: dict[str, Path] | None = (
            {k: Path(v) for k, v in hermes_homes.items()}
            if hermes_homes is not None
            else None
        )
        self._explicit_c99_dbs: dict[str, Path] | None = (
            {k: Path(v) for k, v in c99_dbs.items()} if c99_dbs is not None else None
        )
        self._cron_d_dir = Path(cron_d_dir)
        self._command_runner = command_runner
        self._time_fn = time_fn

    def bind_registry(self, agent_registry: Mapping[str, AgentAdapter]) -> None:
        """Bind or replace the active fleet agent registry."""
        self._registry = dict(agent_registry)

    def _extra_secrets(self) -> tuple[str, ...]:
        return self._settings.configured_secrets() if self._settings is not None else ()

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self._extra_secrets())

    def _hermes_homes(self) -> dict[str, Path]:
        if self._explicit_hermes_homes is not None:
            return dict(self._explicit_hermes_homes)
        homes: dict[str, Path] = {}
        for agent_id, adapter in self._registry.items():
            if adapter.spec.runtime_type == "hermes":
                homes[agent_id] = Path(adapter.spec.host_home)
        return homes

    def _c99_dbs(self) -> dict[str, Path]:
        if self._explicit_c99_dbs is not None:
            return dict(self._explicit_c99_dbs)
        dbs: dict[str, Path] = {}
        for agent_id, adapter in self._registry.items():
            if adapter.spec.runtime_type == "c99":
                sqlite_path = getattr(adapter, "sqlite_path", None)
                if sqlite_path is not None:
                    dbs[agent_id] = Path(sqlite_path)
                elif agent_id in DEFAULT_C99_DB_PATHS:
                    dbs[agent_id] = DEFAULT_C99_DB_PATHS[agent_id]
        if not dbs:
            return dict(DEFAULT_C99_DB_PATHS)
        return dbs

    async def _run_cmd(self, args: Sequence[str]) -> dict[str, Any]:
        if self._command_runner is not None:
            res = await _maybe_await(self._command_runner(args))
            return res if isinstance(res, dict) else {"returncode": 1, "stdout": "", "stderr": ""}
        return await _default_command_runner(args)

    async def _read_hermes_executions(
        self, exec_db_path: Path
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Read latest execution and latest incident per job_id from `<home>/cron/executions.db`."""
        if not exec_db_path.is_file():
            return {}, {}

        latest_exec: dict[str, dict[str, Any]] = {}
        latest_incident: dict[str, dict[str, Any]] = {}
        uri = f"{exec_db_path.resolve().as_uri()}?mode=ro"
        try:
            async with aiosqlite.connect(uri, uri=True, timeout=5.0) as conn:
                conn.row_factory = aiosqlite.Row
                tables_cur = await conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
                tables = {str(r["name"]) for r in await tables_cur.fetchall()}

                if "executions" in tables:
                    cols_cur = await conn.execute("PRAGMA table_info(executions)")
                    cols = {str(r["name"]) for r in await cols_cur.fetchall()}
                    order_col = (
                        "finished_at"
                        if "finished_at" in cols
                        else ("started_at" if "started_at" in cols else "rowid")
                    )
                    if "job_id" in cols:
                        cur = await conn.execute(
                            f"SELECT * FROM executions ORDER BY COALESCE({order_col}, 0) DESC, rowid DESC LIMIT 1000"
                        )
                        for row in await cur.fetchall():
                            row_d = dict(row)
                            jid = str(row_d.get("job_id") or "")
                            if jid and jid not in latest_exec:
                                latest_exec[jid] = row_d

                if "cron_incidents" in tables:
                    cols_cur = await conn.execute("PRAGMA table_info(cron_incidents)")
                    cols = {str(r["name"]) for r in await cols_cur.fetchall()}
                    order_col = "created_at" if "created_at" in cols else "rowid"
                    if "job_id" in cols:
                        cur = await conn.execute(
                            f"SELECT * FROM cron_incidents ORDER BY COALESCE({order_col}, 0) DESC, rowid DESC LIMIT 500"
                        )
                        for row in await cur.fetchall():
                            row_d = dict(row)
                            jid = str(row_d.get("job_id") or "")
                            if jid and jid not in latest_incident:
                                latest_incident[jid] = row_d
        except (aiosqlite.Error, OSError):
            return {}, {}

        return latest_exec, latest_incident

    async def _collect_hermes_jobs(self, base_time: float) -> list[NormalizedCronJob]:
        jobs: list[NormalizedCronJob] = []
        for agent_id, host_home in sorted(self._hermes_homes().items()):
            cron_dir = host_home / "cron"
            jobs_file = cron_dir / "jobs.json"
            if not jobs_file.is_file():
                continue
            try:
                raw_payload = json.loads(jobs_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue

            raw_items: list[dict[str, Any]] = []
            if isinstance(raw_payload, dict) and isinstance(raw_payload.get("jobs"), list):
                raw_items = [j for j in raw_payload["jobs"] if isinstance(j, dict)]
            elif isinstance(raw_payload, list):
                raw_items = [j for j in raw_payload if isinstance(j, dict)]
            elif isinstance(raw_payload, dict):
                for key, val in raw_payload.items():
                    if isinstance(val, dict):
                        merged = dict(val)
                        merged.setdefault("id", str(key))
                        raw_items.append(merged)

            latest_exec, latest_incident = await self._read_hermes_executions(
                cron_dir / "executions.db"
            )

            for item in raw_items:
                raw_job_id = str(item.get("id") or item.get("job_id") or "").strip()
                if not raw_job_id:
                    continue
                name = str(item.get("name") or raw_job_id)
                schedule_expr, human_schedule = _extract_hermes_schedule(item)
                prompt = str(
                    item.get("prompt")
                    or item.get("command")
                    or item.get("message")
                    or ""
                )
                if "enabled" in item:
                    enabled = bool(item["enabled"])
                elif "paused" in item:
                    enabled = not bool(item["paused"])
                elif isinstance(item.get("state"), str):
                    enabled = item["state"].lower() not in {"paused", "disabled"}
                else:
                    enabled = True

                ex = latest_exec.get(raw_job_id, {})
                inc = latest_incident.get(raw_job_id, {})

                last_run_at = _coerce_optional_ts(
                    ex.get("finished_at")
                    or ex.get("completed_at")
                    or ex.get("started_at")
                    or item.get("last_run_at")
                )
                next_run_at = _coerce_optional_ts(item.get("next_run_at"))
                if next_run_at is None and enabled and schedule_expr:
                    next_run_at = compute_next_run(schedule_expr, base_time)

                last_status = str(
                    ex.get("status")
                    or item.get("last_status")
                    or ("paused" if not enabled else "pending")
                )
                inc_ts = _coerce_optional_ts(inc.get("created_at")) or 0.0
                if inc and not inc.get("resolved_at") and inc_ts >= (last_run_at or 0.0):
                    last_status = "failed"

                preview_text = ""
                try:
                    safe_jid = _validate_safe_job_id(raw_job_id)
                    out_dir = (cron_dir / "output" / safe_jid).resolve()
                    if out_dir.is_relative_to((cron_dir / "output").resolve()):
                        preview_text, _ = await asyncio.to_thread(
                            _read_latest_output_file,
                            out_dir,
                            max_chars=_PREVIEW_MAX_CHARS,
                        )
                except ValueError:
                    preview_text = ""

                if not preview_text:
                    preview_text = str(
                        ex.get("error")
                        or ex.get("output")
                        or ex.get("summary")
                        or inc.get("message")
                        or ""
                    )[:_PREVIEW_MAX_CHARS]

                jobs.append(
                    NormalizedCronJob(
                        id=f"hermes:{agent_id}:{raw_job_id}",
                        layer="hermes",
                        owner=agent_id,
                        name=self._scrub(name),
                        schedule_expr=schedule_expr,
                        human_schedule=human_schedule,
                        command_or_prompt=self._scrub(prompt),
                        enabled=enabled,
                        last_run_at=last_run_at,
                        next_run_at=next_run_at,
                        last_status=last_status,
                        last_output_preview=self._scrub(preview_text.strip()),
                        controllable=True,
                        raw_job_id=raw_job_id,
                    )
                )
        return jobs

    async def _collect_c99_jobs(self, base_time: float) -> list[NormalizedCronJob]:
        jobs: list[NormalizedCronJob] = []
        for owner, db_path in sorted(self._c99_dbs().items()):
            if not db_path.is_file():
                continue
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            try:
                async with aiosqlite.connect(uri, uri=True, timeout=5.0) as conn:
                    conn.row_factory = aiosqlite.Row
                    t_cur = await conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='cron_jobs'"
                    )
                    if await t_cur.fetchone() is None:
                        continue
                    cur = await conn.execute(
                        """
                        SELECT id, name, schedule_cron, prompt, last_run_at, next_run_at, is_active
                        FROM cron_jobs
                        ORDER BY id ASC
                        """
                    )
                    rows = await cur.fetchall()
            except (aiosqlite.Error, OSError):
                continue

            for row in rows:
                row_id = str(row["id"])
                schedule_expr = str(row["schedule_cron"] or "").strip()
                enabled = bool(row["is_active"])
                last_run_at = _coerce_optional_ts(row["last_run_at"])
                next_run_at = _coerce_optional_ts(row["next_run_at"])
                if next_run_at is None and enabled and schedule_expr:
                    next_run_at = compute_next_run(schedule_expr, base_time)
                jobs.append(
                    NormalizedCronJob(
                        id=f"c99:{owner}:{row_id}",
                        layer="c99",
                        owner=owner,
                        name=self._scrub(str(row["name"] or f"{owner}-job-{row_id}")),
                        schedule_expr=schedule_expr,
                        human_schedule=humanize_cron_schedule(schedule_expr),
                        command_or_prompt=self._scrub(str(row["prompt"] or "")),
                        enabled=enabled,
                        last_run_at=last_run_at,
                        next_run_at=next_run_at,
                        last_status="active" if enabled else "disabled",
                        last_output_preview="",
                        controllable=False,
                        raw_job_id=row_id,
                    )
                )
        return jobs

    async def _collect_systemd_timers(self) -> list[NormalizedCronJob]:
        res = await self._run_cmd(["systemctl", "list-timers", "--all", "--output=json"])
        if int(res.get("returncode", 1)) != 0:
            return []
        stdout = str(res.get("stdout") or "").strip()
        if not stdout:
            return []
        try:
            entries = json.loads(stdout)
        except ValueError:
            return []
        if not isinstance(entries, list):
            return []

        jobs: list[NormalizedCronJob] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            unit = str(entry.get("unit") or "").strip()
            if not unit:
                continue
            activates = str(entry.get("activates") or "").strip()
            next_run_at = _normalize_systemd_timestamp(entry.get("next"))
            last_run_at = _normalize_systemd_timestamp(entry.get("last"))
            enabled = next_run_at is not None
            jobs.append(
                NormalizedCronJob(
                    id=f"systemd:{unit}",
                    layer="systemd",
                    owner="systemd",
                    name=unit,
                    schedule_expr="systemd-timer",
                    human_schedule=(
                        f"Triggers {activates}" if activates else "Systemd timer"
                    ),
                    command_or_prompt=activates or unit,
                    enabled=enabled,
                    last_run_at=last_run_at,
                    next_run_at=next_run_at,
                    last_status="active" if enabled else "inactive",
                    last_output_preview="",
                    controllable=False,
                    raw_job_id=unit,
                )
            )
        return jobs

    async def _collect_host_crons(self, base_time: float) -> list[NormalizedCronJob]:
        extra = self._extra_secrets()
        jobs: list[NormalizedCronJob] = []

        # 1. Root crontab (`crontab -l`)
        res = await self._run_cmd(["crontab", "-l"])
        if int(res.get("returncode", 1)) == 0:
            stdout = str(res.get("stdout") or "")
            jobs.extend(
                _parse_crontab_lines(
                    stdout,
                    has_user_field=False,
                    source_tag="root",
                    default_owner="root",
                    base_time=base_time,
                    extra_secrets=extra,
                )
            )

        # 2. `/etc/cron.d/*`
        if self._cron_d_dir.is_dir():
            def _read_cron_d() -> list[tuple[str, str]]:
                items: list[tuple[str, str]] = []
                try:
                    for path in sorted(self._cron_d_dir.iterdir()):
                        if (
                            not path.is_file()
                            or path.name.startswith(".")
                            or path.name.endswith("~")
                        ):
                            continue
                        try:
                            items.append(
                                (path.name, path.read_text(encoding="utf-8", errors="replace"))
                            )
                        except OSError:
                            continue
                except OSError:
                    pass
                return items

            for filename, content in await asyncio.to_thread(_read_cron_d):
                jobs.extend(
                    _parse_crontab_lines(
                        content,
                        has_user_field=True,
                        source_tag=filename,
                        default_owner="root",
                        base_time=base_time,
                        extra_secrets=extra,
                    )
                )

        return jobs

    async def list_all_jobs(
        self,
        *,
        layer: str | None = None,
        owner: str | None = None,
    ) -> list[NormalizedCronJob]:
        """Collect and normalize scheduled jobs across all 4 VPS cron layers."""
        base_time = float(self._time_fn())
        hermes_jobs, c99_jobs, systemd_jobs, host_jobs = await asyncio.gather(
            self._collect_hermes_jobs(base_time),
            self._collect_c99_jobs(base_time),
            self._collect_systemd_timers(),
            self._collect_host_crons(base_time),
        )
        all_jobs = [*hermes_jobs, *c99_jobs, *systemd_jobs, *host_jobs]
        if layer:
            all_jobs = [j for j in all_jobs if j.layer == layer]
        if owner:
            all_jobs = [j for j in all_jobs if j.owner == owner]
        return all_jobs

    async def get_job_output(self, job_uid: str) -> dict[str, Any]:
        """Return full scrubbed output & recent execution history for a job UID."""
        cleaned = job_uid.strip() if isinstance(job_uid, str) else ""
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(f"Invalid job_uid: {job_uid!r}")

        if cleaned.startswith("hermes:"):
            parts = cleaned.split(":", 2)
            if len(parts) != 3:
                raise ValueError(f"Malformed Hermes job_uid: {job_uid!r}")
            _, agent_id, raw_job_id = parts
            if agent_id not in ALLOWED_HERMES_CRON_AGENTS:
                raise KeyError(f"Unknown Hermes agent: {agent_id!r}")
            safe_jid = _validate_safe_job_id(raw_job_id)

            homes = self._hermes_homes()
            host_home = homes.get(agent_id)
            if host_home is None:
                raise KeyError(f"Hermes home not found for agent: {agent_id!r}")

            cron_dir = host_home / "cron"
            out_root = (cron_dir / "output").resolve()
            out_job_dir = (out_root / safe_jid).resolve()
            if not out_job_dir.is_relative_to(out_root):
                raise ValueError(f"Unsafe Hermes job_id path: {raw_job_id!r}")

            content, files = await asyncio.to_thread(
                _read_latest_output_file,
                out_job_dir,
                max_chars=_FULL_OUTPUT_MAX_CHARS,
            )

            executions: list[dict[str, Any]] = []
            exec_db = cron_dir / "executions.db"
            if exec_db.is_file():
                uri = f"{exec_db.resolve().as_uri()}?mode=ro"
                try:
                    async with aiosqlite.connect(uri, uri=True, timeout=5.0) as conn:
                        conn.row_factory = aiosqlite.Row
                        t_cur = await conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name='executions'"
                        )
                        if await t_cur.fetchone() is not None:
                            cur = await conn.execute(
                                "SELECT * FROM executions WHERE job_id = ? ORDER BY rowid DESC LIMIT 20",
                                (safe_jid,),
                            )
                            for row in await cur.fetchall():
                                row_d = dict(row)
                                for text_key in ("output", "error", "summary"):
                                    if isinstance(row_d.get(text_key), str):
                                        row_d[text_key] = self._scrub(row_d[text_key])
                                executions.append(row_d)
                except (aiosqlite.Error, OSError):
                    pass

            if not content and executions:
                latest = executions[0]
                content = str(
                    latest.get("output") or latest.get("error") or latest.get("summary") or ""
                )

            if not content and not files and not executions:
                # Verify whether the job even exists in jobs.json
                all_hermes = await self._collect_hermes_jobs(float(self._time_fn()))
                if not any(j.id == cleaned for j in all_hermes):
                    raise KeyError(f"Job not found: {cleaned}")

            return {
                "job_uid": cleaned,
                "layer": "hermes",
                "owner": agent_id,
                "job_id": safe_jid,
                "content": self._scrub(content),
                "files": files,
                "executions": executions,
            }

        # Non-Hermes job lookup fallback
        all_jobs = await self.list_all_jobs()
        match = next((j for j in all_jobs if j.id == cleaned), None)
        if match is None:
            raise KeyError(f"Job not found: {cleaned}")
        return {
            "job_uid": match.id,
            "layer": match.layer,
            "owner": match.owner,
            "job_id": match.raw_job_id,
            "content": match.last_output_preview,
            "files": [],
            "executions": [],
        }

    async def control_hermes_job(
        self, agent_id: str, job_id: str, action: str
    ) -> dict[str, Any]:
        """Proxy `pause`, `resume`, or `run` through the target HermesAdapter (`:8642`)."""
        clean_agent = agent_id.strip() if isinstance(agent_id, str) else ""
        if clean_agent not in ALLOWED_HERMES_CRON_AGENTS:
            raise ValueError(
                f"Invalid Hermes agent_id {agent_id!r}; allowed: {ALLOWED_HERMES_CRON_AGENTS}"
            )
        clean_job = _validate_safe_job_id(job_id)
        clean_action = action.strip().lower() if isinstance(action, str) else ""
        if clean_action not in ALLOWED_CRON_ACTIONS:
            raise ValueError(
                f"Invalid cron action {action!r}; allowed: {ALLOWED_CRON_ACTIONS}"
            )

        adapter = self._registry.get(clean_agent)
        if adapter is None or not hasattr(adapter, "control_job"):
            raise AgentUpstreamError(
                f"Hermes adapter '{clean_agent}' is unavailable for cron control",
                status_code=503,
            )

        result = await adapter.control_job(clean_job, clean_action)  # type: ignore[attr-defined]
        return result if isinstance(result, dict) else {"result": result}
