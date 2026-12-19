from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pyotp
import pytest
from pywebpush import WebPushException

from app.adapters.base import (
    AgentAdapter,
    AgentSpec,
    AgentStatus,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
)
from app.adapters.ops_copilot import OpsCopilotAdapter
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.seed_admin import seed_admin_user
from app.services.cron_collector import CronCollector, NormalizedCronJob
from app.services.inbox_push import InboxPushService
from app.services.vps_metrics import UnitHealth, VpsMetricsService, VpsSnapshot


class _FakeHermesJobAdapter(AgentAdapter):
    """Minimal Hermes-like adapter exposing spec.host_home and control_job."""

    def __init__(self, agent_id: str, host_home: Path) -> None:
        self.spec = AgentSpec(
            id=agent_id,
            name=agent_id.title(),
            role="Hermes",
            runtime_type="hermes",
            host_home=host_home,
            container_mount="/opt/data",
            container_name=f"hermes-{agent_id}",
        )
        self.control_calls: list[tuple[str, str]] = []

    async def get_status(self) -> AgentStatus:
        return AgentStatus(agent_id=self.spec.id, online=True, runtime_type="hermes")

    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        del include_archived
        return []

    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        del title, parent_session_id
        raise NotImplementedError

    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        del session_id, archived

    async def get_session_usage(self, session_id: str) -> TokenUsage:
        del session_id
        return TokenUsage()

    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        del session_id
        return []

    async def stream_turn(self, session_id: str, prompt: str, attachments=(), *, run_id=None):
        del session_id, prompt, attachments, run_id
        if False:
            yield  # pragma: no cover

    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        del run_id, request_id, choice

    async def stop_run(self, run_id: str) -> None:
        del run_id

    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        return self.spec.host_home / filename, f"/opt/data/{filename}"

    async def control_job(self, job_id: str, action: str) -> dict[str, Any]:
        self.control_calls.append((job_id, action))
        return {"agent_id": self.spec.id, "job_id": job_id, "action": action, "ok": True}


def _create_hermes_cron_fixture(home: Path) -> None:
    cron_dir = home / "cron"
    out_dir = cron_dir / "output" / "job-briefing"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "2026-12-18T08-00-00.md").write_text(
        "# Morning Ops Briefing\nAll clusters healthy. Secret sk-or-v1-" + "a" * 52 + " hidden.\n",
        encoding="utf-8",
    )

    jobs_payload = {
        "jobs": [
            {
                "id": "job-briefing",
                "name": "Morning Ops Briefing",
                "schedule": "0 8 * * *",
                "prompt": "Summarize VPS health and token sk-or-v1-" + "b" * 52,
                "enabled": True,
            },
            {
                "id": "job-paused",
                "name": "Paused Cleanup",
                "schedule": {"expr": "30 2 * * *"},
                "prompt": "Clean old temp files",
                "enabled": False,
            },
        ]
    }
    (cron_dir / "jobs.json").write_text(json.dumps(jobs_payload), encoding="utf-8")

    db_path = cron_dir / "executions.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL,
                output TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                error TEXT DEFAULT ''
            );
            CREATE TABLE cron_incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                severity TEXT DEFAULT 'critical',
                message TEXT NOT NULL,
                created_at REAL NOT NULL,
                resolved_at REAL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "job-briefing",
                "completed",
                1766044800.0,
                1766044812.0,
                "",
                str(out_dir / "2026-12-18T08-00-00.md"),
                "",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _create_c99_cron_db(db_path: Path, jobs: list[tuple[Any, ...]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE cron_jobs (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                schedule_cron TEXT NOT NULL,
                prompt TEXT NOT NULL,
                last_run_at REAL,
                next_run_at REAL,
                is_active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE agent_timeline (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'info',
                title TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            """
        )
        conn.executemany(
            """
            INSERT INTO cron_jobs (id, name, schedule_cron, prompt, last_run_at, next_run_at, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            jobs,
        )
        conn.commit()
    finally:
        conn.close()


async def _login_with_bearer(
    client: httpx.AsyncClient,
    *,
    username: str,
    password: str,
    totp_secret: str,
) -> dict[str, str]:
    totp_code = pyotp.TOTP(totp_secret).now()
    resp = await client.post(
        "/api/auth/login",
        json={
            "username": username,
            "password": password,
            "totp_code": totp_code,
            "client_type": "native",
            "device_name": "OpsTest",
        },
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def test_vps_metrics_non_blocking_delta_cpu_mem_load_disk_units_and_history_retention(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()

    proc_stat = tmp_path / "proc_stat"
    proc_meminfo = tmp_path / "proc_meminfo"
    proc_loadavg = tmp_path / "proc_loadavg"

    # Initial /proc/stat sample: user=100 nice=0 system=100 idle=800 iowait=0 => total=1000, idle=800
    proc_stat.write_text(
        "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n",
        encoding="utf-8",
    )
    proc_meminfo.write_text(
        "MemTotal:       16384000 kB\n"
        "MemFree:         2000000 kB\n"
        "MemAvailable:    6144000 kB\n"
        "SwapTotal:       4096000 kB\n"
        "SwapFree:        3072000 kB\n",
        encoding="utf-8",
    )
    proc_loadavg.write_text("0.42 0.35 0.28 2/312 4242\n", encoding="utf-8")

    fake_statvfs = SimpleNamespace(
        f_frsize=4096,
        f_blocks=100_000,
        f_bfree=40_000,
        f_bavail=35_000,
    )

    fake_docker_units = [
        UnitHealth(name="hermes-agent", kind="docker", active_state="running", healthy=True),
        UnitHealth(name="hermes-assistant", kind="docker", active_state="running", healthy=True),
        UnitHealth(name="sophia-caddy", kind="docker", active_state="running", healthy=True),
        UnitHealth(name="hermes-pentest", kind="docker", active_state="exited", healthy=False),
    ]
    fake_systemd_units = [
        UnitHealth(name="belya.service", kind="systemd", active_state="active", sub_state="running", healthy=True),
        UnitHealth(name="almaz.service", kind="systemd", active_state="active", sub_state="running", healthy=True),
        UnitHealth(name="agent-hub.service", kind="systemd", active_state="active", sub_state="running", healthy=True),
    ]

    now_box = [1_766_000_000.0]

    service = VpsMetricsService(
        db=db,
        proc_stat_path=proc_stat,
        proc_meminfo_path=proc_meminfo,
        proc_loadavg_path=proc_loadavg,
        statvfs_fn=lambda _path: fake_statvfs,
        docker_inspector=lambda: fake_docker_units,
        systemd_inspector=lambda _units: fake_systemd_units,
        time_fn=lambda: now_box[0],
    )

    t0 = time.monotonic()
    snap1 = await service.sample_current()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"sample_current must be non-blocking, took {elapsed:.2f}s"
    assert isinstance(snap1, VpsSnapshot)
    assert snap1.cpu_pct == 0.0  # first sample seeds delta baseline without sleeping
    assert snap1.load1 == pytest.approx(0.42)
    assert snap1.load5 == pytest.approx(0.35)
    assert snap1.load15 == pytest.approx(0.28)
    assert snap1.mem_total_bytes == 16_384_000 * 1024
    assert snap1.mem_used_bytes == (16_384_000 - 6_144_000) * 1024
    assert snap1.swap_total_bytes == 4_096_000 * 1024
    assert snap1.swap_used_bytes == (4_096_000 - 3_072_000) * 1024
    assert snap1.disk_used_bytes == 60_000 * 4096
    assert snap1.disk_free_bytes == 35_000 * 4096
    assert snap1.disk_pct == pytest.approx(60.0)
    assert snap1.containers_up == 3
    assert snap1.agents_up == 5  # 2 hermes running + belya + almaz + agent-hub
    assert len(snap1.units) == 7

    # Second /proc/stat sample: delta total = 400, delta idle = 300 => busy = 100 => 25.0%
    proc_stat.write_text(
        "cpu  160 0 140 1080 20 0 0 0 0 0\n",
        encoding="utf-8",
    )
    now_box[0] += 30.0
    snap2 = await service.record_snapshot()
    assert snap2.cpu_pct == pytest.approx(25.0)

    # Insert an ancient row (60h ago) and verify 48h pruning works on record_snapshot
    async with db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO metrics_history (
                recorded_at, cpu_pct, load1, load5, load15,
                mem_used_bytes, mem_total_bytes, swap_used_bytes, swap_total_bytes,
                disk_used_bytes, disk_free_bytes, disk_pct, agents_up, containers_up
            ) VALUES (?, 99.0, 1.0, 1.0, 1.0, 1, 2, 0, 0, 1, 1, 50.0, 1, 1)
            """,
            (now_box[0] - 60 * 3600,),
        )
        await conn.commit()

    now_box[0] += 30.0
    await service.record_snapshot()
    history = await service.get_history(hours=72)
    assert len(history) == 2
    assert all(pt["cpu_pct"] != 99.0 for pt in history)
    assert history[0]["recorded_at"] < history[1]["recorded_at"]


async def test_cron_collector_normalizes_all_4_layers_and_hermes_output_control(
    tmp_path: Path,
) -> None:
    toy_home = tmp_path / "toy-hermes"
    _create_hermes_cron_fixture(toy_home)
    toy_adapter = _FakeHermesJobAdapter("toy", toy_home)

    belya_db = tmp_path / "belya" / "belya_memory.sqlite"
    _create_c99_cron_db(
        belya_db,
        [
            (1, "Belya Daily Digest", "0 7 * * *", "Generate daily digest", 1766041200.0, None, 1),
            (2, "Belya Disabled Job", "0 3 * * *", "Paused job", None, None, 0),
        ],
    )
    almaz_db = tmp_path / "almaz" / "almaz_memory.sqlite"
    _create_c99_cron_db(
        almaz_db,
        [
            (10, "Almaz Health Watch", "*/10 * * * *", "Check sockets", 1766044200.0, 1766044800.0, 1),
        ],
    )

    cron_d_dir = tmp_path / "cron.d"
    cron_d_dir.mkdir(parents=True, exist_ok=True)
    (cron_d_dir / "gomaa-backup").write_text(
        "# Nightly encrypted backup\n"
        "SHELL=/bin/bash\n"
        "PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin\n"
        "15 3 * * * root /usr/local/bin/gomaa-backup.sh --token sk-or-v1-" + "c" * 52 + "\n",
        encoding="utf-8",
    )

    root_crontab = (
        "# Root system jobs\n"
        "MAILTO=\"\"\n"
        "*/15 * * * * /usr/local/bin/check-disk.sh\n"
        "@daily /usr/local/bin/rotate-logs.sh\n"
    )

    systemd_timers_json = json.dumps(
        [
            {
                "next": 1_766_100_000_000_000,
                "left": 12_000_000,
                "last": 1_766_013_600_000_000,
                "passed": 86_400_000_000,
                "unit": "certbot.timer",
                "activates": "certbot.service",
            },
            {
                "next": None,
                "left": None,
                "last": 1_765_900_000_000_000,
                "passed": None,
                "unit": "fstrim.timer",
                "activates": "fstrim.service",
            },
        ]
    )

    async def fake_cmd(args: list[str] | tuple[str, ...]) -> dict[str, Any]:
        if args[:2] == ["systemctl", "list-timers"]:
            return {"returncode": 0, "stdout": systemd_timers_json, "stderr": ""}
        if args[:2] == ["crontab", "-l"]:
            return {"returncode": 0, "stdout": root_crontab, "stderr": ""}
        return {"returncode": 1, "stdout": "", "stderr": "unsupported"}

    settings = Settings(db_path=tmp_path / "hub.db")
    collector = CronCollector(
        agent_registry={"toy": toy_adapter},
        settings=settings,
        c99_dbs={"belya": belya_db, "almaz": almaz_db},
        cron_d_dir=cron_d_dir,
        command_runner=fake_cmd,
        time_fn=lambda: 1_766_050_000.0,
    )

    jobs = await collector.list_all_jobs()
    assert all(isinstance(j, NormalizedCronJob) for j in jobs)

    by_layer: dict[str, list[NormalizedCronJob]] = {}
    for job in jobs:
        by_layer.setdefault(job.layer, []).append(job)

    assert set(by_layer.keys()) == {"hermes", "c99", "systemd", "host_cron"}
    assert len(by_layer["hermes"]) == 2
    assert len(by_layer["c99"]) == 3
    assert len(by_layer["systemd"]) == 2
    assert len(by_layer["host_cron"]) == 3  # 2 root crontab + 1 /etc/cron.d/gomaa-backup

    # Controllable MUST be True ONLY for hermes
    assert all(j.controllable is True for j in by_layer["hermes"])
    for readonly_layer in ("c99", "systemd", "host_cron"):
        assert all(j.controllable is False for j in by_layer[readonly_layer])

    # Every enabled scheduled job has valid future next_run_at
    briefing_job = next(j for j in by_layer["hermes"] if j.raw_job_id == "job-briefing")
    assert briefing_job.enabled is True
    assert briefing_job.next_run_at is not None and briefing_job.next_run_at > 1_766_050_000.0
    assert "sk-or-v1-" not in briefing_job.command_or_prompt
    assert "sk-or-v1-" not in briefing_job.last_output_preview
    assert "[REDACTED]" in briefing_job.last_output_preview

    belya_daily = next(j for j in by_layer["c99"] if j.name == "Belya Daily Digest")
    assert belya_daily.next_run_at is not None and belya_daily.next_run_at > 1_766_050_000.0

    certbot = next(j for j in by_layer["systemd"] if j.name == "certbot.timer")
    assert certbot.next_run_at == pytest.approx(1_766_100_000.0)
    assert certbot.enabled is True

    gomaa = next(j for j in by_layer["host_cron"] if "gomaa-backup" in j.name)
    assert gomaa.owner == "root"
    assert gomaa.next_run_at is not None and gomaa.next_run_at > 1_766_050_000.0
    assert "sk-or-v1-" not in gomaa.command_or_prompt
    assert "[REDACTED]" in gomaa.command_or_prompt

    # Full scrubbed output lookup for Hermes job
    output_payload = await collector.get_job_output(briefing_job.id)
    assert "Morning Ops Briefing" in output_payload["content"]
    assert "sk-or-v1-" not in output_payload["content"]
    assert "[REDACTED]" in output_payload["content"]

    # Hermes job control proxies through HermesAdapter
    res = await collector.control_hermes_job("toy", "job-briefing", "pause")
    assert res["ok"] is True
    assert toy_adapter.control_calls == [("job-briefing", "pause")]

    with pytest.raises(ValueError):
        await collector.control_hermes_job("belya", "1", "pause")
    with pytest.raises(ValueError):
        await collector.control_hermes_job("toy", "../etc/passwd", "run")
    with pytest.raises(ValueError):
        await collector.control_hermes_job("toy", "job-briefing", "delete")


async def test_inbox_push_noise_filter_idempotency_and_vapid_expiry_cleanup(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    await seed_admin_user(db, username="admin", password="SuperStrongPassword123!")

    settings = Settings(
        db_path=tmp_path / "hub.db",
        vapid_private_key="test-vapid-private-key",
        vapid_public_key="test-vapid-public-key",
        vapid_subject="mailto:ops@example.com",
    )

    toy_home = tmp_path / "toy-hermes"
    cron_dir = toy_home / "cron"
    silent_out_dir = cron_dir / "output" / "job-silent"
    briefing_out_dir = cron_dir / "output" / "job-briefing"
    silent_out_dir.mkdir(parents=True, exist_ok=True)
    briefing_out_dir.mkdir(parents=True, exist_ok=True)

    # 0-byte silent output file
    silent_file = silent_out_dir / "tick-1.md"
    silent_file.write_text("", encoding="utf-8")
    # Also standalone 0-byte file
    (silent_out_dir / "tick-2.md").write_text("   \n\t  ", encoding="utf-8")
    # Non-empty standalone briefing markdown file
    briefing_file = briefing_out_dir / "morning-briefing.md"
    briefing_file.write_text(
        "# Morning Briefing\nDisk usage is 60%. Key sk-or-v1-" + "d" * 52 + " masked.\n",
        encoding="utf-8",
    )

    exec_db = cron_dir / "executions.db"
    conn = sqlite3.connect(exec_db)
    try:
        conn.executescript(
            """
            CREATE TABLE executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL,
                output TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                error TEXT DEFAULT ''
            );
            CREATE TABLE cron_incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                severity TEXT DEFAULT 'critical',
                message TEXT NOT NULL,
                created_at REAL NOT NULL,
                resolved_at REAL
            );
            """
        )
        # Silent completed tick with 0-byte output -> MUST NOT produce inbox item or push!
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-silent", "completed", 1766040000.0, 1766040001.0, "", str(silent_file), ""),
        )
        # Silent completed tick with no file and empty output -> MUST NOT produce inbox item or push!
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-silent-2", "completed", 1766040100.0, 1766040101.0, "   ", "", ""),
        )
        # Failed execution -> MUST produce critical inbox item & push!
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-backup", "failed", 1766040200.0, 1766040205.0, "", "", "Backup failed with token sk-or-v1-" + "e" * 52),
        )
        # Cron incident -> MUST produce critical inbox item & push!
        conn.execute(
            "INSERT INTO cron_incidents (job_id, severity, message, created_at) VALUES (?, ?, ?, ?)",
            ("job-sync", "critical", "3 consecutive failures", 1766040300.0),
        )
        conn.commit()
    finally:
        conn.close()

    # C99 timeline with one silent heartbeat and one error
    belya_db = tmp_path / "belya" / "belya_memory.sqlite"
    _create_c99_cron_db(belya_db, [])
    bconn = sqlite3.connect(belya_db)
    try:
        bconn.execute(
            "INSERT INTO agent_timeline (event_type, severity, title, message, created_at) VALUES (?, ?, ?, ?, ?)",
            ("heartbeat", "info", "Heartbeat", "", 1766040400.0),
        )
        bconn.execute(
            "INSERT INTO agent_timeline (event_type, severity, title, message, created_at) VALUES (?, ?, ?, ?, ?)",
            ("error", "critical", "Socket stall", "Unix socket stall detected", 1766040500.0),
        )
        bconn.commit()
    finally:
        bconn.close()

    async def fake_cmd(args: list[str] | tuple[str, ...]) -> dict[str, Any]:
        if "--failed" in args:
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    [
                        {
                            "unit": "backup-sync.service",
                            "load": "loaded",
                            "active": "failed",
                            "sub": "failed",
                            "description": "Nightly backup sync",
                        }
                    ]
                ),
                "stderr": "",
            }
        return {"returncode": 0, "stdout": "[]", "stderr": ""}

    push_calls: list[dict[str, Any]] = []

    def fake_webpush(**kwargs: Any) -> SimpleNamespace:
        endpoint = kwargs["subscription_info"]["endpoint"]
        push_calls.append(kwargs)
        if endpoint.endswith("/expired"):
            exc = WebPushException("Gone")
            exc.response = SimpleNamespace(status_code=410)
            raise exc
        return SimpleNamespace(status_code=201)

    service = InboxPushService(
        db=db,
        settings=settings,
        hermes_homes={"toy": toy_home},
        c99_dbs={"belya": belya_db},
        command_runner=fake_cmd,
        webpush_fn=fake_webpush,
    )

    # Subscribe 2 endpoints (1 valid, 1 returning 410 Gone)
    await service.subscribe(
        user_id=1,
        endpoint="https://push.example.com/valid",
        p256dh="p256dh-valid",
        auth="auth-valid",
        user_agent="TestPWA/1.0",
    )
    await service.subscribe(
        user_id=1,
        endpoint="https://push.example.com/expired",
        p256dh="p256dh-expired",
        auth="auth-expired",
        user_agent="OldPWA/1.0",
    )

    # First poll: expects 5 items:
    # 1. failed hermes execution (job-backup)
    # 2. hermes cron_incident (job-sync)
    # 3. non-empty markdown briefing (morning-briefing.md)
    # 4. belya timeline error (Socket stall)
    # 5. failed systemd unit (backup-sync.service)
    # And 0 items for silent completed executions / 0-byte files / silent heartbeat!
    created_first = await service.poll_once()
    assert created_first == 5

    listing = await service.list_items(unread_only=True, limit=50)
    assert listing["unread_count"] == 5
    items = listing["items"]
    assert len(items) == 5

    # Verify silent jobs never entered inbox
    all_titles_and_bodies = " ".join(f"{i['title']} {i['body']}" for i in items)
    assert "job-silent" not in all_titles_and_bodies
    assert "Heartbeat" not in all_titles_and_bodies
    assert "sk-or-v1-" not in all_titles_and_bodies
    assert "[REDACTED]" in all_titles_and_bodies

    # Valid endpoint got all 5 pushes; expired endpoint was tried once, got 410, and removed!
    valid_pushes = [
        c for c in push_calls if c["subscription_info"]["endpoint"].endswith("/valid")
    ]
    expired_pushes = [
        c for c in push_calls if c["subscription_info"]["endpoint"].endswith("/expired")
    ]
    assert len(valid_pushes) == 5
    assert len(expired_pushes) == 1

    async with db.connect() as conn:
        sub_rows = await (await conn.execute("SELECT endpoint FROM push_subscriptions")).fetchall()
    assert [r["endpoint"] for r in sub_rows] == ["https://push.example.com/valid"]

    # Re-poll must be 100% idempotent (0 new items, 0 new pushes)
    push_count_before = len(push_calls)
    created_second = await service.poll_once()
    assert created_second == 0
    assert len(push_calls) == push_count_before


async def test_ops_crons_inbox_routes_auth_step_up_and_internal_alerts_security(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "hub.db"
    settings = Settings(
        db_path=db_path,
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        internal_alert_token="super-secret-internal-token-999",
        vapid_private_key="vapid-priv-test",
        vapid_public_key="BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8U",
        vapid_subject="mailto:ops@example.com",
    )

    toy_home = tmp_path / "toy-hermes"
    _create_hermes_cron_fixture(toy_home)
    toy_adapter = _FakeHermesJobAdapter("toy", toy_home)

    restarted_agents: list[str] = []

    async def fake_restart(agent_id: str) -> dict[str, Any]:
        restarted_agents.append(agent_id)
        return {"agent_id": agent_id, "target": f"hermes-{agent_id}", "restarted": True}

    proc_stat = tmp_path / "stat"
    proc_mem = tmp_path / "meminfo"
    proc_load = tmp_path / "loadavg"
    proc_stat.write_text("cpu 100 0 100 800 0 0 0 0\n", encoding="utf-8")
    proc_mem.write_text("MemTotal: 8000000 kB\nMemAvailable: 4000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n", encoding="utf-8")
    proc_load.write_text("0.10 0.20 0.30 1/100 1234\n", encoding="utf-8")

    db = Database(db_path)
    vps_service = VpsMetricsService(
        db=db,
        settings=settings,
        proc_stat_path=proc_stat,
        proc_meminfo_path=proc_mem,
        proc_loadavg_path=proc_load,
        statvfs_fn=lambda _p: SimpleNamespace(f_frsize=4096, f_blocks=1000, f_bfree=500, f_bavail=500),
        docker_inspector=lambda: [UnitHealth(name="hermes-agent", kind="docker", active_state="running", healthy=True)],
        systemd_inspector=lambda _u: [UnitHealth(name="belya.service", kind="systemd", active_state="active", healthy=True)],
        restart_runner=fake_restart,
    )
    cron_collector = CronCollector(
        agent_registry={"toy": toy_adapter},
        settings=settings,
        c99_dbs={},
        cron_d_dir=tmp_path / "empty_cron_d",
        command_runner=lambda _args: {"returncode": 0, "stdout": "[]", "stderr": ""},
    )

    push_dispatches: list[dict[str, Any]] = []
    inbox_service = InboxPushService(
        db=db,
        settings=settings,
        hermes_homes={"toy": toy_home},
        c99_dbs={},
        command_runner=lambda _args: {"returncode": 0, "stdout": "[]", "stderr": ""},
        webpush_fn=lambda **kw: push_dispatches.append(kw) or SimpleNamespace(status_code=201),
    )

    app = create_app(
        settings,
        agent_registry={"toy": toy_adapter},
        vps_metrics_service=vps_service,
        cron_collector=cron_collector,
        inbox_push_service=inbox_service,
    )

    async with app.router.lifespan_context(app):
        _, totp_secret, _ = await seed_admin_user(
            app.state.db, username="admin", password="SuperStrongPassword123!"
        )
        await vps_service.record_snapshot()

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unauthenticated access blocked
            assert (await client.get("/api/ops/metrics")).status_code == 401
            assert (await client.get("/api/crons")).status_code == 401
            assert (await client.get("/api/inbox")).status_code == 401
            assert (await client.get("/api/push/vapid-public-key")).status_code == 401

            headers = await _login_with_bearer(
                client,
                username="admin",
                password="SuperStrongPassword123!",
                totp_secret=totp_secret,
            )

            # Metrics + history
            m_resp = await client.get("/api/ops/metrics", headers=headers)
            assert m_resp.status_code == 200
            assert m_resp.json()["agents_up"] == 2
            h_resp = await client.get("/api/ops/metrics/history?hours=24", headers=headers)
            assert h_resp.status_code == 200
            assert len(h_resp.json()["points"]) >= 1

            # VAPID public key + subscribe
            vk_resp = await client.get("/api/push/vapid-public-key", headers=headers)
            assert vk_resp.status_code == 200
            assert vk_resp.json()["public_key"] == settings.vapid_public_key
            assert vk_resp.json()["configured"] is True

            sub_resp = await client.post(
                "/api/push/subscribe",
                headers=headers,
                json={
                    "endpoint": "https://push.example.com/device-1",
                    "keys": {"p256dh": "key-p256dh", "auth": "key-auth"},
                },
            )
            assert sub_resp.status_code == 201

            # Crons list + output
            c_resp = await client.get("/api/crons?layer=hermes&owner=toy", headers=headers)
            assert c_resp.status_code == 200
            jobs = c_resp.json()["jobs"]
            assert len(jobs) == 2
            briefing_uid = next(j["id"] for j in jobs if j["raw_job_id"] == "job-briefing")
            out_resp = await client.get(f"/api/crons/{briefing_uid}/output", headers=headers)
            assert out_resp.status_code == 200
            assert "Morning Ops Briefing" in out_resp.json()["content"]

            # Expire MFA step-up window to test step-up gates
            async with app.state.db.connect() as conn:
                await conn.execute(
                    "UPDATE auth_sessions SET last_mfa_at = ?", (time.time() - 3600,)
                )
                await conn.commit()

            stale_restart = await client.post("/api/ops/agents/toy/restart", headers=headers)
            assert stale_restart.status_code == 403
            assert stale_restart.headers.get("x-step-up-required") == "true"

            stale_cron = await client.post(
                "/api/crons/hermes/toy/job-briefing/pause", headers=headers
            )
            assert stale_cron.status_code == 403
            assert stale_cron.headers.get("x-step-up-required") == "true"

            # Refresh step-up MFA
            su_resp = await client.post(
                "/api/auth/step-up",
                headers=headers,
                json={"totp_code": pyotp.TOTP(totp_secret).now()},
            )
            assert su_resp.status_code == 200

            # Enum-lock enforcement on agent restart
            bad_restart = await client.post("/api/ops/agents/ops/restart", headers=headers)
            assert bad_restart.status_code == 400
            bad_restart2 = await client.post("/api/ops/agents/caddy/restart", headers=headers)
            assert bad_restart2.status_code == 400

            ok_restart = await client.post("/api/ops/agents/toy/restart", headers=headers)
            assert ok_restart.status_code == 200
            assert restarted_agents == ["toy"]

            # Hermes cron control with step-up + audit
            bad_cron = await client.post(
                "/api/crons/hermes/belya/job-1/pause", headers=headers
            )
            assert bad_cron.status_code == 400

            ok_cron = await client.post(
                "/api/crons/hermes/toy/job-briefing/run", headers=headers
            )
            assert ok_cron.status_code == 200
            assert toy_adapter.control_calls == [("job-briefing", "run")]

            # Internal alerts: missing/invalid token from 127.0.0.1 rejected
            no_tok = await client.post(
                "/api/internal/alerts",
                json={"title": "Disk full", "body": "95% used", "severity": "critical"},
            )
            assert no_tok.status_code == 401

            bad_tok = await client.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": "wrong-token"},
                json={"title": "Disk full", "body": "95% used", "severity": "critical"},
            )
            assert bad_tok.status_code == 401

            # Internal alerts: valid token from 127.0.0.1 creates inbox item + pushes once
            ok_alert = await client.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": settings.internal_alert_token},
                json={
                    "title": "Backup Alert",
                    "body": "Backup failed with key sk-or-v1-" + "f" * 52,
                    "severity": "critical",
                    "dedup_key": "backup-2026-12-18",
                },
            )
            assert ok_alert.status_code == 201
            alert_item = ok_alert.json()["item"]
            assert ok_alert.json()["created"] is True
            assert "sk-or-v1-" not in alert_item["body"]
            assert "[REDACTED]" in alert_item["body"]
            pushes_after_first = len(push_dispatches)
            assert pushes_after_first >= 1

            # Duplicate dedup_key is idempotent and does not re-push
            dup_alert = await client.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": settings.internal_alert_token},
                json={
                    "title": "Backup Alert",
                    "body": "Duplicate",
                    "severity": "critical",
                    "dedup_key": "backup-2026-12-18",
                },
            )
            assert dup_alert.status_code == 200
            assert dup_alert.json()["created"] is False
            assert len(push_dispatches) == pushes_after_first

            # Inbox list & mark read
            inbox_resp = await client.get("/api/inbox?unread_only=true", headers=headers)
            assert inbox_resp.status_code == 200
            assert any(i["id"] == alert_item["id"] for i in inbox_resp.json()["items"])

            read_resp = await client.post(
                f"/api/inbox/{alert_item['id']}/read", headers=headers
            )
            assert read_resp.status_code == 200
            assert read_resp.json()["is_read"] is True

            # Verify audit logs recorded restart and cron control
            async with app.state.db.connect() as conn:
                audit_rows = await (
                    await conn.execute("SELECT action, target FROM audit_log")
                ).fetchall()
            audit_pairs = {(r["action"], r["target"]) for r in audit_rows}
            assert ("ops.restart_agent", "toy") in audit_pairs
            assert ("cron.hermes.run", "toy:job-briefing") in audit_pairs

        # Internal alerts from non-loopback peer MUST be rejected with 403 even with valid token
        remote_transport = httpx.ASGITransport(app=app, client=("203.0.113.42", 50002))
        async with httpx.AsyncClient(
            transport=remote_transport, base_url="http://testserver"
        ) as remote_client:
            remote_resp = await remote_client.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": settings.internal_alert_token},
                json={"title": "Spoof", "body": "Nope", "severity": "critical"},
            )
            assert remote_resp.status_code == 403


async def test_lifespan_background_pollers_and_ops_copilot_wiring(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )
    app = create_app(settings)

    ops_adapter = app.state.agent_registry["ops"]
    assert isinstance(ops_adapter, OpsCopilotAdapter)
    assert ops_adapter._metrics_provider is app.state.vps_metrics_service
    assert ops_adapter._cron_provider is app.state.cron_collector
    assert ops_adapter._inbox_provider is app.state.inbox_push_service

    # Speed up polling intervals slightly just to confirm clean start & shutdown
    app.state.vps_metrics_service.sample_interval_seconds = 60.0
    app.state.inbox_push_service.poll_interval_seconds = 60.0

    async with app.router.lifespan_context(app):
        assert hasattr(app.state, "metrics_poller_task")
        assert hasattr(app.state, "inbox_poller_task")
        assert not app.state.metrics_poller_task.done()
        assert not app.state.inbox_poller_task.done()
        await asyncio.sleep(0.05)

    assert app.state.metrics_poller_task.done()
    assert app.state.inbox_poller_task.done()


async def test_vps_metrics_systemctl_show_parsing_c99_restart_and_poll_loop(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()

    systemctl_show_stdout = (
        "Id=belya.service\n"
        "ActiveState=active\n"
        "SubState=running\n"
        "MainPID=4101\n"
        "MemoryCurrent=67108864\n\n"
        "Id=almaz.service\n"
        "ActiveState=failed\n"
        "SubState=failed\n"
        "MainPID=0\n"
        "MemoryCurrent=18446744073709551615\n\n"
        "Id=agent-hub.service\n"
        "ActiveState=active\n"
        "SubState=running\n"
        "MainPID=4202\n"
        "MemoryCurrent=134217728\n"
    )
    commands_seen: list[list[str]] = []

    async def fake_cmd(args: list[str] | tuple[str, ...]) -> dict[str, Any]:
        commands_seen.append(list(args))
        if args[:2] == ["systemctl", "show"]:
            return {"returncode": 0, "stdout": systemctl_show_stdout, "stderr": ""}
        if args[:2] == ["systemctl", "restart"]:
            return {"returncode": 0, "stdout": "", "stderr": ""}
        return {"returncode": 1, "stdout": "", "stderr": "unsupported"}

    service = VpsMetricsService(
        db=db,
        proc_stat_path=tmp_path / "missing_stat",
        proc_meminfo_path=tmp_path / "missing_mem",
        proc_loadavg_path=tmp_path / "missing_load",
        docker_inspector=lambda: [],
        command_runner=fake_cmd,
        sample_interval_seconds=0.05,
        initial_delay_seconds=0.0,
    )

    snap = await service.sample_current()
    by_name = {u.name: u for u in snap.units}
    assert by_name["belya.service"].healthy is True
    assert by_name["belya.service"].pid == 4101
    assert by_name["belya.service"].memory_bytes == 67_108_864
    assert by_name["almaz.service"].healthy is False
    assert by_name["almaz.service"].memory_bytes == 0  # UINT64_MAX normalized to 0
    assert snap.agents_up == 2

    res = await service.restart_agent("belya")
    assert res["restarted"] is True
    assert res["target"] == "belya.service"
    assert ["systemctl", "restart", "belya.service"] in commands_seen

    # Verify poll_loop records snapshots and cancels cleanly
    task = asyncio.create_task(service.poll_loop())
    await asyncio.sleep(0.08)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hist = await service.get_history(hours=1)
    assert len(hist) >= 1


async def test_internal_alerts_edge_cases_and_ops_copilot_live_providers(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "hub.db"
    # 1. Unconfigured internal_alert_token -> 503 even from 127.0.0.1
    settings_no_tok = Settings(
        db_path=db_path,
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        internal_alert_token="",
    )
    app_no_tok = create_app(settings_no_tok)
    async with app_no_tok.router.lifespan_context(app_no_tok):
        t = httpx.ASGITransport(app=app_no_tok, client=("127.0.0.1", 51001))
        async with httpx.AsyncClient(transport=t, base_url="http://testserver") as c:
            r = await c.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": ""},
                json={"title": "Test", "body": "Body"},
            )
            assert r.status_code == 503

    # 2. IPv6 ::1 accepted, spoofed X-Forwarded-For from remote rejected, 404/400 checks, and OpsCopilot providers
    settings = Settings(
        db_path=tmp_path / "hub2.db",
        upload_dir=tmp_path / "uploads2",
        secure_cookies=False,
        internal_alert_token="ipv6-secret-token",
    )
    db2 = Database(settings.db_path)
    vps_svc = VpsMetricsService(
        db=db2,
        settings=settings,
        proc_stat_path=tmp_path / "missing_stat",
        proc_meminfo_path=tmp_path / "missing_mem",
        proc_loadavg_path=tmp_path / "missing_load",
        docker_inspector=lambda: [UnitHealth(name="hermes-agent", kind="docker", active_state="running", healthy=True)],
        systemd_inspector=lambda _u: [],
    )
    cron_svc = CronCollector(
        settings=settings,
        c99_dbs={},
        cron_d_dir=tmp_path / "no_cron_d",
        command_runner=lambda _a: {"returncode": 0, "stdout": "[]", "stderr": ""},
    )
    inbox_svc = InboxPushService(
        db=db2,
        settings=settings,
        hermes_homes={},
        c99_dbs={},
        command_runner=lambda _a: {"returncode": 0, "stdout": "[]", "stderr": ""},
    )
    app = create_app(
        settings,
        vps_metrics_service=vps_svc,
        cron_collector=cron_svc,
        inbox_push_service=inbox_svc,
    )

    async with app.router.lifespan_context(app):
        _, totp_secret, _ = await seed_admin_user(
            app.state.db, username="admin", password="SuperStrongPassword123!"
        )

        # IPv6 ::1 works
        t_v6 = httpx.ASGITransport(app=app, client=("::1", 51002))
        async with httpx.AsyncClient(transport=t_v6, base_url="http://testserver") as c_v6:
            r_v6 = await c_v6.post(
                "/api/internal/alerts",
                headers={"X-Internal-Token": "ipv6-secret-token"},
                json={"title": "IPv6 Alert", "body": "From ::1", "severity": "warning"},
            )
            assert r_v6.status_code == 201

        # Remote peer spoofing X-Forwarded-For: 127.0.0.1 MUST still be rejected with 403
        t_spoof = httpx.ASGITransport(app=app, client=("198.51.100.10", 51003))
        async with httpx.AsyncClient(transport=t_spoof, base_url="http://testserver") as c_spoof:
            r_spoof = await c_spoof.post(
                "/api/internal/alerts",
                headers={
                    "X-Internal-Token": "ipv6-secret-token",
                    "X-Forwarded-For": "127.0.0.1",
                    "X-Real-IP": "127.0.0.1",
                },
                json={"title": "Spoof", "body": "Blocked"},
            )
            assert r_spoof.status_code == 403

        # Authenticated 404 / 400 validation checks
        t_v4 = httpx.ASGITransport(app=app, client=("127.0.0.1", 51004))
        async with httpx.AsyncClient(transport=t_v4, base_url="http://testserver") as c_v4:
            headers = await _login_with_bearer(
                c_v4,
                username="admin",
                password="SuperStrongPassword123!",
                totp_secret=totp_secret,
            )
            assert (await c_v4.get("/api/crons/hermes:toy:does-not-exist/output", headers=headers)).status_code == 404
            assert (await c_v4.post("/api/inbox/999999/read", headers=headers)).status_code == 404
            bad_sub = await c_v4.post(
                "/api/push/subscribe",
                headers=headers,
                json={"endpoint": "http://insecure.example.com/push", "p256dh": "k", "auth": "a"},
            )
            assert bad_sub.status_code == 400

        # OpsCopilotAdapter read tools execute against live wired providers
        ops: OpsCopilotAdapter = app.state.agent_registry["ops"]  # type: ignore[assignment]
        metrics_res = await ops._invoke_read_tool("get_vps_metrics", {})
        assert metrics_res["containers_up"] == 1
        crons_res = await ops._invoke_read_tool("list_all_crons", {})
        assert isinstance(crons_res, list)
        inbox_res = await ops._invoke_read_tool("get_inbox_alerts", {"unread_only": True, "limit": 10})
        assert len(inbox_res) == 1
        assert inbox_res[0]["title"] == "IPv6 Alert"


async def test_security_untrusted_output_path_and_symlink_escapes_blocked(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    await seed_admin_user(db, username="admin", password="SuperStrongPassword123!")

    outside_secret = tmp_path / "outside_host_secret.txt"
    outside_secret.write_text("TOP_SECRET_HOST_FILE_CONTENT_DO_NOT_LEAK\n", encoding="utf-8")

    toy_home = tmp_path / "toy-hermes"
    cron_dir = toy_home / "cron"
    job_out_dir = cron_dir / "output" / "job-escape"
    job_out_dir.mkdir(parents=True, exist_ok=True)

    # Legitimate file (older) + symlink escaping output root (newer)
    safe_file = job_out_dir / "01-safe.md"
    safe_file.write_text("# Safe Report\nRoutine ok.\n", encoding="utf-8")
    symlink_escape = job_out_dir / "99-symlink-escape.md"
    symlink_escape.symlink_to(outside_secret)

    # Also symlink directly inside host_home pointing outside
    home_symlink = toy_home / "escaped.txt"
    home_symlink.symlink_to(outside_secret)

    (cron_dir / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "job-escape",
                        "name": "Escape Check",
                        "schedule": "0 8 * * *",
                        "prompt": "Check",
                        "enabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    exec_db = cron_dir / "executions.db"
    conn = sqlite3.connect(exec_db)
    try:
        conn.executescript(
            """
            CREATE TABLE executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL,
                output TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                error TEXT DEFAULT ''
            );
            """
        )
        # 1. Direct arbitrary host path outside host_home
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-arb", "completed", 1766040000.0, 1766040001.0, "", str(outside_secret), ""),
        )
        # 2. Container path traversal `/opt/data/../../...`
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-trav", "completed", 1766040010.0, 1766040011.0, "", f"/opt/data/../{outside_secret.name}", ""),
        )
        # 3. Symlink inside host_home pointing outside host_home
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-sym", "completed", 1766040020.0, 1766040021.0, "", str(home_symlink), ""),
        )
        conn.commit()
    finally:
        conn.close()

    settings = Settings(db_path=tmp_path / "hub.db", vapid_private_key="k")
    pushed_bodies: list[str] = []

    inbox_service = InboxPushService(
        db=db,
        settings=settings,
        hermes_homes={"toy": toy_home},
        c99_dbs={},
        command_runner=lambda _a: {"returncode": 0, "stdout": "[]", "stderr": ""},
        webpush_fn=lambda **kw: pushed_bodies.append(kw["data"]) or SimpleNamespace(status_code=201),
    )
    await inbox_service.subscribe(
        user_id=1,
        endpoint="https://push.example.com/sec",
        p256dh="p256dh",
        auth="auth",
    )

    # poll_once MUST NOT raise ValueError on symlink escape and MUST ONLY ingest 01-safe.md
    created = await inbox_service.poll_once()
    assert created == 1
    listing = await inbox_service.list_items(limit=20)
    assert len(listing["items"]) == 1
    assert "Safe Report" in listing["items"][0]["title"]
    combined = " ".join(f"{i['title']} {i['body']}" for i in listing["items"]) + " ".join(pushed_bodies)
    assert "TOP_SECRET_HOST_FILE_CONTENT_DO_NOT_LEAK" not in combined

    # CronCollector must also skip symlink escape in preview and get_job_output
    toy_adapter = _FakeHermesJobAdapter("toy", toy_home)
    collector = CronCollector(
        agent_registry={"toy": toy_adapter},
        settings=settings,
        c99_dbs={},
        cron_d_dir=tmp_path / "no_cron_d",
        command_runner=lambda _a: {"returncode": 0, "stdout": "[]", "stderr": ""},
    )
    jobs = await collector.list_all_jobs(layer="hermes")
    assert len(jobs) == 1
    assert "TOP_SECRET_HOST_FILE_CONTENT_DO_NOT_LEAK" not in jobs[0].last_output_preview
    assert "Safe Report" in jobs[0].last_output_preview

    out_payload = await collector.get_job_output(jobs[0].id)
    assert "TOP_SECRET_HOST_FILE_CONTENT_DO_NOT_LEAK" not in out_payload["content"]
    assert "Safe Report" in out_payload["content"]
    assert all(f["filename"] != "99-symlink-escape.md" for f in out_payload["files"])


async def test_hermes_briefing_not_duplicated_after_200_subsequent_executions(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "hub.db")
    await db.init()
    await seed_admin_user(db, username="admin", password="SuperStrongPassword123!")

    toy_home = tmp_path / "toy-hermes"
    out_dir = toy_home / "cron" / "output" / "job-daily"
    out_dir.mkdir(parents=True, exist_ok=True)
    briefing_file = out_dir / "2026-12-18.md"
    briefing_file.write_text("# Daily Summary\nEverything green.\n", encoding="utf-8")

    exec_db = toy_home / "cron" / "executions.db"
    conn = sqlite3.connect(exec_db)
    try:
        conn.executescript(
            """
            CREATE TABLE executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL,
                output TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                error TEXT DEFAULT ''
            );
            """
        )
        conn.execute(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("job-daily", "completed", 1766040000.0, 1766040005.0, "", "/opt/data/cron/output/job-daily/2026-12-18.md", ""),
        )
        conn.commit()
    finally:
        conn.close()

    settings = Settings(db_path=tmp_path / "hub.db", vapid_private_key="k")
    push_count = [0]
    service = InboxPushService(
        db=db,
        settings=settings,
        hermes_homes={"toy": toy_home},
        c99_dbs={},
        command_runner=lambda _a: {"returncode": 0, "stdout": "[]", "stderr": ""},
        webpush_fn=lambda **_kw: push_count.__setitem__(0, push_count[0] + 1) or SimpleNamespace(status_code=201),
    )
    await service.subscribe(
        user_id=1,
        endpoint="https://push.example.com/hist",
        p256dh="p256dh",
        auth="auth",
    )

    assert await service.poll_once() == 1
    assert push_count[0] == 1

    # Insert 205 silent ticks so the original briefing execution falls off the LIMIT 200 window
    conn = sqlite3.connect(exec_db)
    try:
        conn.executemany(
            "INSERT INTO executions (job_id, status, started_at, finished_at, output, output_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("job-tick", "completed", 1766041000.0 + i, 1766041001.0 + i, "", "", "")
                for i in range(205)
            ],
        )
        conn.commit()
    finally:
        conn.close()

    # Re-polling MUST NOT create a duplicate item or push!
    assert await service.poll_once() == 0
    assert push_count[0] == 1
    listing = await service.list_items(limit=20)
    assert len(listing["items"]) == 1
    assert listing["items"][0]["source_dedup_key"] == "hermes:output:toy:job-daily/2026-12-18.md"


async def test_internal_alerts_rejects_proxy_headers_from_loopback_and_poll_loops_log_scrubbed_warnings(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        internal_alert_token="loopback-direct-only-token",
    )
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 52001))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for header_name, header_val in (
                ("X-Forwarded-For", "198.51.100.5"),
                ("X-Real-IP", "198.51.100.5"),
                ("Forwarded", "for=198.51.100.5"),
            ):
                resp = await client.post(
                    "/api/internal/alerts",
                    headers={
                        "X-Internal-Token": settings.internal_alert_token,
                        header_name: header_val,
                    },
                    json={"title": "Proxied", "body": "Should fail"},
                )
                assert resp.status_code == 403, f"Expected 403 when {header_name} present"

    # Verify poll_loop() logs scrubbed warnings rather than silently swallowing exceptions
    db = Database(tmp_path / "poll_log.db")
    await db.init()
    secret_tok = "sk-or-v1-" + "z" * 52

    vps_svc = VpsMetricsService(
        db=db,
        settings=settings,
        sample_interval_seconds=0.05,
        initial_delay_seconds=0.0,
    )

    async def boom_vps(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError(f"metrics failure with {secret_tok}")

    vps_svc.record_snapshot = boom_vps  # type: ignore[method-assign]

    inbox_svc = InboxPushService(
        db=db,
        settings=settings,
        poll_interval_seconds=0.05,
        initial_delay_seconds=0.0,
    )

    async def boom_inbox() -> int:
        raise RuntimeError(f"inbox failure with {secret_tok}")

    inbox_svc.poll_once = boom_inbox  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        t1 = asyncio.create_task(vps_svc.poll_loop())
        t2 = asyncio.create_task(inbox_svc.poll_loop())
        await asyncio.sleep(0.06)
        t1.cancel()
        t2.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)

    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "VPS metrics poll iteration failed" in messages
    assert "Inbox briefing poll iteration failed" in messages
    assert secret_tok not in messages
    assert "[REDACTED]" in messages


async def test_inbox_push_urlparse_bounded_read_and_systemd_repeat_failure_dedup(
    tmp_path: Path,
) -> None:
    """Verify urlparse push validation, bounded async output_path read, and systemd timestamp dedup."""
    db = Database(tmp_path / "inbox_hardening.db")
    await db.init()
    user_id, _, _ = await seed_admin_user(
        db, username="admin", password="InboxHardeningPassword123!"
    )
    settings = Settings(
        db_path=tmp_path / "inbox_hardening.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )

    # Create a large output file (> 16,000 chars) referenced by Hermes executions.db
    toy_home = tmp_path / "toy-home"
    cron_dir = toy_home / "cron"
    out_dir = cron_dir / "output" / "job-big"
    out_dir.mkdir(parents=True, exist_ok=True)
    big_file = out_dir / "report.md"
    big_file.write_text("# Huge Briefing\n" + ("X" * 40_000), encoding="utf-8")

    exec_db = cron_dir / "executions.db"
    conn = sqlite3.connect(exec_db)
    try:
        conn.execute(
            "CREATE TABLE executions (id INTEGER PRIMARY KEY, job_id TEXT, status TEXT, output_path TEXT, finished_at REAL)"
        )
        conn.execute(
            "INSERT INTO executions (id, job_id, status, output_path, finished_at) VALUES (1, 'job-big', 'completed', ?, 1766095000.0)",
            (str(big_file),),
        )
        conn.commit()
    finally:
        conn.close()

    # Simulate systemd unit failing at monotonic ts 1000, staying failed at 1000, then re-failing at 2000
    current_fail_ts = ["1000"]

    async def fake_cmd(args: list[str] | tuple[str, ...]) -> dict[str, Any]:
        if "--failed" in args:
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    [
                        {
                            "unit": "nightly-sync.service",
                            "load": "loaded",
                            "active": "failed",
                            "sub": "failed",
                            "description": "Nightly sync",
                        }
                    ]
                ),
                "stderr": "",
            }
        if "show" in args:
            return {
                "returncode": 0,
                "stdout": (
                    "Id=nightly-sync.service\n"
                    f"StateChangeTimestampMonotonic={current_fail_ts[0]}\n"
                    f"ActiveEnterTimestampMonotonic={current_fail_ts[0]}\n"
                ),
                "stderr": "",
            }
        return {"returncode": 0, "stdout": "", "stderr": ""}

    service = InboxPushService(
        db=db,
        settings=settings,
        hermes_homes={"toy": toy_home},
        c99_dbs={},
        command_runner=fake_cmd,
    )

    # 1. urlparse endpoint validation: reject spoofed localhost prefix and insecure hosts
    for bad_ep in (
        "http://localhost.evil.com/push",
        "http://127.0.0.1.evil.com/push",
        "http://example.com/push",
        "https://",
        "javascript:alert(1)",
    ):
        with pytest.raises(ValueError, match="https://"):
            await service.subscribe(user_id=user_id, endpoint=bad_ep, p256dh="k1", auth="a1")

    for good_ep in (
        "https://fcm.googleapis.com/fcm/send/abc",
        "http://localhost:8080/push",
        "http://127.0.0.1:9000/push",
    ):
        row = await service.subscribe(user_id=user_id, endpoint=good_ep, p256dh="k1", auth="a1")
        assert row["endpoint"] == good_ep

    # 2. First poll ingests bounded big output + first systemd failure (ts=1000)
    created_1 = await service.poll_once()
    assert created_1 == 2
    items_1 = (await service.list_items(limit=20))["items"]
    big_item = next(i for i in items_1 if i["source_layer"] == "hermes")
    assert len(big_item["body"]) <= 16_000
    assert big_item["title"] == "Huge Briefing"
    sys_items_1 = [i for i in items_1 if i["source_layer"] == "systemd"]
    assert len(sys_items_1) == 1
    assert sys_items_1[0]["source_dedup_key"] == "systemd:failed:nightly-sync.service:1000"

    # 3. Second poll with unchanged failure timestamp produces 0 duplicates
    created_2 = await service.poll_once()
    assert created_2 == 0

    # 4. After recovery + new failure (ts=2000), repeat failure re-alerts cleanly!
    current_fail_ts[0] = "2000"
    created_3 = await service.poll_once()
    assert created_3 == 1
    items_3 = (await service.list_items(limit=20))["items"]
    sys_keys = sorted(i["source_dedup_key"] for i in items_3 if i["source_layer"] == "systemd")
    assert sys_keys == [
        "systemd:failed:nightly-sync.service:1000",
        "systemd:failed:nightly-sync.service:2000",
    ]



