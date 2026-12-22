"""Proactive briefing inbox poller, noise filter, internal alerts, and VAPID Web Push."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiosqlite
from pywebpush import WebPushException, webpush

from app.adapters.base import AgentAdapter, coerce_timestamp
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets
from app.services.cron_collector import DEFAULT_C99_DB_PATHS

ALLOWED_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "critical"})
_FAILURE_STATUSES: frozenset[str] = frozenset({"failed", "error", "timeout", "crashed"})
_COMPLETED_STATUSES: frozenset[str] = frozenset({"completed", "ok", "success", "succeeded"})
_TIMELINE_ALERT_SEVERITIES: frozenset[str] = frozenset({"critical", "error", "warning", "warn"})
_TIMELINE_ALERT_EVENTS: frozenset[str] = frozenset(
    {
        "error",
        "failure",
        "failed",
        "alert",
        "briefing",
        "report",
        "cron_failed",
        "cron_briefing",
        "incident",
    }
)
_MAX_BODY_CHARS = 16_000
_PUSH_BODY_PREVIEW_CHARS = 280

logger = logging.getLogger(__name__)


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


def _normalize_severity(raw: str | None, default: str = "info") -> str:
    val = (raw or "").strip().lower()
    if val in {"critical", "error", "fatal", "err"}:
        return "critical"
    if val in {"warning", "warn"}:
        return "warning"
    if val in {"info", "ok", "notice"}:
        return "info"
    return default


def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading[:160]
        break
    return fallback[:160]


def _read_bounded_text_file(path: Path, max_chars: int = _MAX_BODY_CHARS) -> str:
    """Read at most `max_chars` UTF-8 characters from a file without loading unbounded blobs."""
    with path.open("rb") as fh:
        raw = fh.read((max_chars * 4) + 64)
    return raw.decode("utf-8", errors="replace").strip()[:max_chars]


def _extract_entry_failure_ts(entry: Mapping[str, Any]) -> str:
    """Extract an optional failure/transition timestamp directly from a systemd JSON entry."""
    for key in (
        "state_change_ts",
        "StateChangeTimestampMonotonic",
        "active_enter_ts",
        "ActiveEnterTimestampMonotonic",
        "inactive_enter_ts",
        "StateChangeTimestamp",
        "ActiveEnterTimestamp",
    ):
        val = entry.get(key)
        if val is None:
            continue
        text = str(val).strip()
        if text and text != "0" and text.lower() not in {"n/a", "none"}:
            return text
    return ""


def _parse_systemd_show_timestamps(stdout: str) -> dict[str, str]:
    """Parse `systemctl show` blocks into `{unit: transition_timestamp_token}`."""
    result: dict[str, str] = {}
    for block in stdout.strip().split("\n\n"):
        props: dict[str, str] = {}
        for line in block.splitlines():
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            props[key.strip()] = val.strip()
        unit = props.get("Id", "").strip()
        if not unit:
            continue
        ts_token = ""
        for prop_key in (
            "StateChangeTimestampMonotonic",
            "ActiveEnterTimestampMonotonic",
            "StateChangeTimestamp",
            "ActiveEnterTimestamp",
        ):
            candidate = props.get(prop_key, "").strip()
            if candidate and candidate != "0" and candidate.lower() not in {"n/a", "none"}:
                ts_token = candidate
                break
        if ts_token:
            result[unit] = ts_token
    return result


def _serialize_inbox_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "source_dedup_key": str(row["source_dedup_key"]),
        "source_layer": str(row["source_layer"]),
        "owner": str(row["owner"] or ""),
        "severity": str(row["severity"] or "info"),
        "title": str(row["title"] or ""),
        "body": str(row["body"] or ""),
        "link_url": str(row["link_url"] or ""),
        "is_read": bool(row["is_read"]),
        "pushed_at": float(row["pushed_at"]) if row["pushed_at"] is not None else None,
        "created_at": float(row["created_at"]),
    }


class InboxPushService:
    """Polls proactive briefings & alerts with strict silence filtering and VAPID Web Push."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        *,
        agent_registry: Mapping[str, AgentAdapter] | None = None,
        hermes_homes: Mapping[str, Path | str] | None = None,
        c99_dbs: Mapping[str, Path | str] | None = None,
        command_runner: Callable[[Sequence[str]], Awaitable[dict[str, Any]] | dict[str, Any]]
        | None = None,
        webpush_fn: Callable[..., Any] | None = None,
        poll_interval_seconds: float = 30.0,
        initial_delay_seconds: float = 0.5,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._db = db
        self._settings = settings
        self._registry: dict[str, AgentAdapter] = dict(agent_registry or {})
        self._explicit_hermes_homes: dict[str, Path] | None = (
            {k: Path(v) for k, v in hermes_homes.items()}
            if hermes_homes is not None
            else None
        )
        self._explicit_c99_dbs: dict[str, Path] | None = (
            {k: Path(v) for k, v in c99_dbs.items()} if c99_dbs is not None else None
        )
        self._command_runner = command_runner
        self._webpush_fn = webpush_fn
        self.poll_interval_seconds = poll_interval_seconds
        self.initial_delay_seconds = initial_delay_seconds
        self._time_fn = time_fn
        self._push_lock = asyncio.Lock()

    def bind_registry(self, agent_registry: Mapping[str, AgentAdapter]) -> None:
        """Bind or replace the active fleet agent registry."""
        self._registry = dict(agent_registry)

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self._settings.configured_secrets())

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

    async def _insert_if_new(
        self,
        *,
        source_dedup_key: str,
        source_layer: str,
        owner: str,
        severity: str,
        title: str,
        body: str,
        link_url: str = "",
        created_at: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        ts = float(created_at if created_at and created_at > 0 else self._time_fn())
        safe_title = self._scrub(title).strip()[:200] or "Hub Notification"
        safe_body = self._scrub(body).strip()[:_MAX_BODY_CHARS]
        safe_severity = _normalize_severity(severity, default="info")
        safe_link = link_url.strip()[:512]

        async with self._db.connect() as conn:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO inbox_items (
                    source_dedup_key, source_layer, owner, severity,
                    title, body, link_url, is_read, pushed_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                """,
                (
                    source_dedup_key,
                    source_layer,
                    owner,
                    safe_severity,
                    safe_title,
                    safe_body,
                    safe_link,
                    ts,
                ),
            )
            created = cursor.rowcount == 1
            await conn.commit()
            row = await (
                await conn.execute(
                    "SELECT * FROM inbox_items WHERE source_dedup_key = ?",
                    (source_dedup_key,),
                )
            ).fetchone()

        assert row is not None
        item = _serialize_inbox_row(row)
        if created:
            sent = await self.dispatch_push(item)
            if sent > 0:
                pushed_ts = float(self._time_fn())
                async with self._db.connect() as conn:
                    await conn.execute(
                        "UPDATE inbox_items SET pushed_at = ? WHERE id = ?",
                        (pushed_ts, item["id"]),
                    )
                    await conn.commit()
                item["pushed_at"] = pushed_ts
            event_bus = getattr(self, "_event_bus", None)
            if event_bus is not None:
                try:
                    await event_bus.publish(
                        "inbox",
                        "inbox.item",
                        {
                            "id": item.get("id"),
                            "owner": item.get("owner", ""),
                            "severity": item.get("severity", "info"),
                            "title": item.get("title", ""),
                            "link_url": item.get("link_url", ""),
                        },
                        agent_id=str(item.get("owner") or ""),
                    )
                except Exception:
                    pass
        return item, created

    def bind_event_bus(self, event_bus: Any) -> None:
        self._event_bus = event_bus

    async def subscribe(
        self,
        *,
        user_id: int,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_agent: str = "",
    ) -> dict[str, Any]:
        """Register or update a browser VAPID Web Push subscription."""
        clean_ep = endpoint.strip()
        clean_p256dh = p256dh.strip()
        clean_auth = auth.strip()
        parsed_ep = urlparse(clean_ep)
        ep_host = (parsed_ep.hostname or "").lower()
        valid_ep = bool(parsed_ep.netloc and ep_host) and (
            parsed_ep.scheme == "https"
            or (parsed_ep.scheme == "http" and ep_host in {"localhost", "127.0.0.1"})
        )
        if not clean_ep or not valid_ep:
            raise ValueError("Push subscription endpoint must be an https:// URL")
        if not clean_p256dh or not clean_auth:
            raise ValueError("Push subscription keys p256dh and auth are required")

        now = float(self._time_fn())
        async with self._db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO push_subscriptions (
                    user_id, endpoint, p256dh, auth, user_agent, created_at, last_sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(endpoint) DO UPDATE SET
                    user_id = excluded.user_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent
                """,
                (user_id, clean_ep, clean_p256dh, clean_auth, user_agent[:256], now),
            )
            await conn.commit()
            row = await (
                await conn.execute(
                    "SELECT id, user_id, endpoint, user_agent, created_at, last_sent_at "
                    "FROM push_subscriptions WHERE endpoint = ?",
                    (clean_ep,),
                )
            ).fetchone()

        assert row is not None
        return dict(row)

    async def dispatch_push(self, item: Mapping[str, Any]) -> int:
        """Dispatch encrypted VAPID Web Push notification to all active subscriptions."""
        push_fn = self._webpush_fn if self._webpush_fn is not None else webpush
        vapid_key = self._settings.vapid_private_key.strip()
        if self._webpush_fn is None and not vapid_key:
            return 0

        async with self._push_lock:
            return await self._dispatch_push_locked(item, push_fn, vapid_key)

    async def _dispatch_push_locked(
        self,
        item: Mapping[str, Any],
        push_fn: Callable[..., Any],
        vapid_key: str,
    ) -> int:
        async with self._db.connect() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id, endpoint, p256dh, auth FROM push_subscriptions"
                )
            ).fetchall()

        if not rows:
            return 0

        payload_json = json.dumps(
            {
                "id": item.get("id"),
                "title": str(item.get("title") or ""),
                "body": str(item.get("body") or "")[:_PUSH_BODY_PREVIEW_CHARS],
                "severity": str(item.get("severity") or "info"),
                "owner": str(item.get("owner") or ""),
                "source_layer": str(item.get("source_layer") or ""),
                "link_url": str(item.get("link_url") or ""),
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        claims = {"sub": self._settings.vapid_subject or "mailto:admin@localhost"}

        sent_count = 0
        expired_ids: list[int] = []
        succeeded_ids: list[int] = []

        for row in rows:
            sub_id = int(row["id"])
            sub_info = {
                "endpoint": str(row["endpoint"]),
                "keys": {
                    "p256dh": str(row["p256dh"]),
                    "auth": str(row["auth"]),
                },
            }
            try:
                await asyncio.to_thread(
                    push_fn,
                    subscription_info=sub_info,
                    data=payload_json,
                    vapid_private_key=vapid_key,
                    vapid_claims=claims,
                )
                sent_count += 1
                succeeded_ids.append(sub_id)
            except WebPushException as exc:
                resp = getattr(exc, "response", None)
                status_code = getattr(resp, "status_code", None)
                if status_code in {404, 410}:
                    expired_ids.append(sub_id)
            except Exception:
                continue

        if expired_ids or succeeded_ids:
            now = float(self._time_fn())
            async with self._db.connect() as conn:
                if expired_ids:
                    placeholders = ",".join("?" for _ in expired_ids)
                    await conn.execute(
                        f"DELETE FROM push_subscriptions WHERE id IN ({placeholders})",
                        tuple(expired_ids),
                    )
                if succeeded_ids:
                    placeholders = ",".join("?" for _ in succeeded_ids)
                    await conn.execute(
                        f"UPDATE push_subscriptions SET last_sent_at = ? WHERE id IN ({placeholders})",
                        (now, *succeeded_ids),
                    )
                await conn.commit()

        return sent_count

    async def ingest_internal_alert(
        self,
        *,
        title: str,
        body: str,
        severity: str = "warning",
        source_layer: str = "internal",
        owner: str = "system",
        dedup_key: str | None = None,
        link_url: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Ingest an alert from localhost `/api/internal/alerts` with idempotent dedup & push."""
        clean_title = title.strip()
        clean_body = body.strip()
        if not clean_title:
            raise ValueError("Alert title is required")
        key_suffix = (dedup_key or "").strip() or uuid.uuid4().hex
        full_key = f"internal:{key_suffix}"
        return await self._insert_if_new(
            source_dedup_key=full_key,
            source_layer=source_layer.strip() or "internal",
            owner=owner.strip() or "system",
            severity=_normalize_severity(severity, default="warning"),
            title=clean_title,
            body=clean_body or clean_title,
            link_url=link_url,
        )

    async def _poll_hermes(self) -> int:
        created_total = 0
        for agent_id, host_home in sorted(self._hermes_homes().items()):
            host_home_resolved = host_home.resolve()
            cron_dir = host_home / "cron"
            output_dir = cron_dir / "output"
            output_root = output_dir.resolve()
            exec_db = cron_dir / "executions.db"
            seen_output_paths: set[Path] = set()

            if exec_db.is_file():
                uri = f"{exec_db.resolve().as_uri()}?mode=ro"
                exec_rows: list[dict[str, Any]] = []
                incident_rows: list[dict[str, Any]] = []
                try:
                    async with aiosqlite.connect(uri, uri=True, timeout=5.0) as conn:
                        conn.row_factory = aiosqlite.Row
                        t_cur = await conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                        tables = {str(r["name"]) for r in await t_cur.fetchall()}

                        if "executions" in tables:
                            cur = await conn.execute(
                                "SELECT rowid AS _rowid, * FROM executions ORDER BY rowid DESC LIMIT 200"
                            )
                            exec_rows = [dict(r) for r in await cur.fetchall()]

                        if "cron_incidents" in tables:
                            cur = await conn.execute(
                                "SELECT rowid AS _rowid, * FROM cron_incidents ORDER BY rowid DESC LIMIT 100"
                            )
                            incident_rows = [dict(r) for r in await cur.fetchall()]
                except (aiosqlite.Error, OSError):
                    exec_rows = []
                    incident_rows = []

                for row in exec_rows:
                    exec_id = row.get("id") if row.get("id") is not None else row.get("_rowid")
                    job_id = str(row.get("job_id") or "unknown").strip()
                    status_str = str(row.get("status") or "").strip().lower()
                    output_text = str(row.get("output") or row.get("summary") or "").strip()
                    error_text = str(row.get("error") or "").strip()
                    raw_out_path = str(row.get("output_path") or "").strip()
                    file_text = ""
                    resolved_output_file: Path | None = None
                    if raw_out_path:
                        def _read_exec_output_file(
                            raw_path: str = raw_out_path,
                            home_root: Path = host_home_resolved,
                        ) -> tuple[Path | None, str]:
                            try:
                                if raw_path.startswith("/opt/data/"):
                                    rel_container = raw_path.removeprefix("/opt/data/").lstrip("/")
                                    candidate = (home_root / rel_container).resolve()
                                else:
                                    candidate = Path(raw_path).resolve()
                                if not candidate.is_relative_to(home_root):
                                    return None, ""
                                if candidate.is_file() and candidate.stat().st_size > 0:
                                    return candidate, _read_bounded_text_file(
                                        candidate, _MAX_BODY_CHARS
                                    )
                                return candidate, ""
                            except OSError:
                                return None, ""

                        resolved_output_file, file_text = await asyncio.to_thread(
                            _read_exec_output_file
                        )
                        if resolved_output_file is not None:
                            seen_output_paths.add(resolved_output_file)

                    combined_output = file_text or output_text
                    ts = coerce_timestamp(
                        row.get("finished_at")
                        or row.get("completed_at")
                        or row.get("started_at")
                    )

                    if status_str in _FAILURE_STATUSES:
                        body = error_text or combined_output or f"Hermes cron job '{job_id}' failed."
                        _, created = await self._insert_if_new(
                            source_dedup_key=f"hermes:exec:{agent_id}:{exec_id}",
                            source_layer="hermes",
                            owner=agent_id,
                            severity="critical",
                            title=f"{agent_id}: cron '{job_id}' failed",
                            body=body,
                            link_url=f"/crons?agent={agent_id}&job={job_id}",
                            created_at=ts,
                        )
                        if created:
                            created_total += 1
                    elif status_str in _COMPLETED_STATUSES:
                        # Strict Noise Filter: silent completed ticks with 0-byte/empty output produce 0 items.
                        if not combined_output:
                            continue
                        if (
                            file_text
                            and resolved_output_file is not None
                            and resolved_output_file.is_relative_to(output_root)
                        ):
                            rel_out = resolved_output_file.relative_to(output_root).as_posix()
                            dedup_key = f"hermes:output:{agent_id}:{rel_out}"
                        else:
                            dedup_key = f"hermes:exec:{agent_id}:{exec_id}"
                        title = _extract_markdown_title(
                            combined_output, f"{agent_id}: {job_id} briefing"
                        )
                        _, created = await self._insert_if_new(
                            source_dedup_key=dedup_key,
                            source_layer="hermes",
                            owner=agent_id,
                            severity="info",
                            title=title,
                            body=combined_output,
                            link_url=f"/crons?agent={agent_id}&job={job_id}",
                            created_at=ts,
                        )
                        if created:
                            created_total += 1

                for inc in incident_rows:
                    inc_id = inc.get("id") if inc.get("id") is not None else inc.get("_rowid")
                    job_id = str(inc.get("job_id") or "unknown").strip()
                    msg = str(
                        inc.get("message")
                        or inc.get("error")
                        or inc.get("detail")
                        or f"Cron incident on {job_id}"
                    ).strip()
                    sev = _normalize_severity(str(inc.get("severity") or "critical"), default="critical")
                    ts = coerce_timestamp(inc.get("created_at"))
                    _, created = await self._insert_if_new(
                        source_dedup_key=f"hermes:incident:{agent_id}:{inc_id}",
                        source_layer="hermes",
                        owner=agent_id,
                        severity=sev,
                        title=f"{agent_id}: cron incident ({job_id})",
                        body=msg,
                        link_url=f"/crons?agent={agent_id}&job={job_id}",
                        created_at=ts,
                    )
                    if created:
                        created_total += 1

            # Scan standalone report files in `<home>/cron/output/`
            if output_dir.is_dir():
                def _scan_output_files() -> list[tuple[str, str, float]]:
                    found: list[tuple[str, str, float]] = []
                    try:
                        for fpath in sorted(output_dir.rglob("*")):
                            if fpath.name.startswith("."):
                                continue
                            try:
                                resolved = fpath.resolve()
                                if not resolved.is_relative_to(output_root):
                                    continue
                                if not resolved.is_file() or resolved in seen_output_paths:
                                    continue
                                st = resolved.stat()
                                # Strict Noise Filter: skip 0-byte files immediately.
                                if st.st_size <= 0:
                                    continue
                                text = _read_bounded_text_file(resolved, _MAX_BODY_CHARS)
                                if not text:
                                    continue
                                rel_posix = resolved.relative_to(output_root).as_posix()
                                found.append((rel_posix, text, st.st_mtime))
                            except OSError:
                                continue
                    except OSError:
                        pass
                    return found

                for rel, content, mtime in await asyncio.to_thread(_scan_output_files):
                    job_id = rel.split("/", 1)[0] if "/" in rel else Path(rel).stem
                    title = _extract_markdown_title(
                        content, f"{agent_id}: {job_id} briefing"
                    )
                    _, created = await self._insert_if_new(
                        source_dedup_key=f"hermes:output:{agent_id}:{rel}",
                        source_layer="hermes",
                        owner=agent_id,
                        severity="info",
                        title=title,
                        body=content,
                        link_url=f"/crons?agent={agent_id}&job={job_id}",
                        created_at=mtime,
                    )
                    if created:
                        created_total += 1

        return created_total

    async def _poll_c99_timelines(self) -> int:
        created_total = 0
        for owner, db_path in sorted(self._c99_dbs().items()):
            if not db_path.is_file():
                continue
            uri = f"{db_path.resolve().as_uri()}?mode=ro"
            rows: list[dict[str, Any]] = []
            try:
                async with aiosqlite.connect(uri, uri=True, timeout=5.0) as conn:
                    conn.row_factory = aiosqlite.Row
                    t_cur = await conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_timeline'"
                    )
                    if await t_cur.fetchone() is None:
                        continue
                    cur = await conn.execute(
                        "SELECT rowid AS _rowid, * FROM agent_timeline ORDER BY rowid DESC LIMIT 100"
                    )
                    rows = [dict(r) for r in await cur.fetchall()]
            except (aiosqlite.Error, OSError):
                continue

            for row in rows:
                row_id = row.get("id") if row.get("id") is not None else row.get("_rowid")
                event_type = str(
                    row.get("event_type") or row.get("kind") or row.get("type") or ""
                ).strip().lower()
                raw_sev = str(row.get("severity") or row.get("level") or "").strip().lower()
                title = str(row.get("title") or "").strip()
                body = str(
                    row.get("message")
                    or row.get("content")
                    or row.get("detail")
                    or row.get("body")
                    or ""
                ).strip()

                is_alert_sev = raw_sev in _TIMELINE_ALERT_SEVERITIES
                is_alert_event = event_type in _TIMELINE_ALERT_EVENTS
                if not is_alert_sev and not is_alert_event:
                    continue
                # Noise filter: ignore empty non-critical timeline rows
                if not is_alert_sev and not body:
                    continue

                sev = _normalize_severity(
                    raw_sev or ("critical" if event_type in {"error", "failure", "failed", "cron_failed"} else "info"),
                    default="info",
                )
                ts = coerce_timestamp(row.get("created_at") or row.get("timestamp"))
                final_title = title or f"{owner}: {event_type or 'event'}"
                final_body = body or final_title
                _, created = await self._insert_if_new(
                    source_dedup_key=f"c99:timeline:{owner}:{row_id}",
                    source_layer="c99",
                    owner=owner,
                    severity=sev,
                    title=final_title,
                    body=final_body,
                    link_url=f"/chat/{owner}",
                    created_at=ts,
                )
                if created:
                    created_total += 1
        return created_total

    async def _poll_failed_systemd_units(self) -> int:
        res = await self._run_cmd(["systemctl", "--failed", "--output=json"])
        if int(res.get("returncode", 1)) != 0:
            return 0
        stdout = str(res.get("stdout") or "").strip()
        if not stdout:
            return 0
        try:
            entries = json.loads(stdout)
        except ValueError:
            return 0
        if not isinstance(entries, list):
            return 0

        valid_entries: list[tuple[str, Mapping[str, Any], str]] = []
        units_needing_show: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            unit = str(entry.get("unit") or "").strip()
            if not unit:
                continue
            inline_ts = _extract_entry_failure_ts(entry)
            valid_entries.append((unit, entry, inline_ts))
            if not inline_ts:
                units_needing_show.append(unit)

        show_timestamps: dict[str, str] = {}
        if units_needing_show:
            show_res = await self._run_cmd(
                [
                    "systemctl",
                    "show",
                    "--property=Id,StateChangeTimestampMonotonic,ActiveEnterTimestampMonotonic,StateChangeTimestamp,ActiveEnterTimestamp",
                    *units_needing_show,
                ]
            )
            if int(show_res.get("returncode", 1)) == 0:
                show_timestamps = _parse_systemd_show_timestamps(str(show_res.get("stdout") or ""))

        created_total = 0
        for unit, entry, inline_ts in valid_entries:
            desc = str(entry.get("description") or "").strip()
            sub = str(entry.get("sub") or "failed").strip()
            body = f"Unit {unit} is in state '{sub}'." + (f" {desc}" if desc else "")
            ts_token = inline_ts or show_timestamps.get(unit, "")
            dedup_key = f"systemd:failed:{unit}:{ts_token}" if ts_token else f"systemd:failed:{unit}"
            _, created = await self._insert_if_new(
                source_dedup_key=dedup_key,
                source_layer="systemd",
                owner="systemd",
                severity="critical",
                title=f"Systemd unit failed: {unit}",
                body=body,
                link_url="/ops",
            )
            if created:
                created_total += 1
        return created_total

    async def poll_once(self) -> int:
        """Poll all proactive sources once and return count of newly created inbox items."""
        counts = await asyncio.gather(
            self._poll_hermes(),
            self._poll_c99_timelines(),
            self._poll_failed_systemd_units(),
        )
        return sum(counts)

    async def list_items(
        self,
        *,
        unread_only: bool = False,
        severity: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List briefing inbox items newest-first alongside total unread count."""
        clamped_limit = max(1, min(200, int(limit)))
        clamped_offset = max(0, int(offset))

        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("is_read = 0")
        if severity:
            clean_sev = severity.strip().lower()
            if clean_sev not in ALLOWED_SEVERITIES:
                raise ValueError(f"Invalid severity filter: {severity!r}")
            clauses.append("severity = ?")
            params.append(clean_sev)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._db.connect() as conn:
            unread_row = await (
                await conn.execute("SELECT COUNT(*) FROM inbox_items WHERE is_read = 0")
            ).fetchone()
            unread_count = int(unread_row[0]) if unread_row else 0

            rows = await (
                await conn.execute(
                    f"SELECT * FROM inbox_items {where_sql} "
                    f"ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*params, clamped_limit, clamped_offset),
                )
            ).fetchall()

        return {
            "items": [_serialize_inbox_row(r) for r in rows],
            "unread_count": unread_count,
        }

    async def mark_read(self, item_id: int, *, is_read: bool = True) -> dict[str, Any] | None:
        """Mark an inbox item read (or unread) and return the updated row, or None if missing."""
        async with self._db.connect() as conn:
            cursor = await conn.execute(
                "UPDATE inbox_items SET is_read = ? WHERE id = ?",
                (1 if is_read else 0, int(item_id)),
            )
            if cursor.rowcount == 0:
                return None
            await conn.commit()
            row = await (
                await conn.execute("SELECT * FROM inbox_items WHERE id = ?", (int(item_id),))
            ).fetchone()
        return _serialize_inbox_row(row) if row is not None else None

    async def poll_loop(self) -> None:
        """Periodic 30s briefing & incident poller background task for FastAPI lifespan."""
        if self.initial_delay_seconds > 0:
            await asyncio.sleep(self.initial_delay_seconds)
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Inbox briefing poll iteration failed: %s",
                    self._scrub(str(exc)) or type(exc).__name__,
                )
            await asyncio.sleep(max(0.05, self.poll_interval_seconds))
