"""TDD tests for dual-socket runner (`app.serve`) and static SPA serving (`app.main`)."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import STRICT_CSP, create_app
from app.serve import (
    build_uvicorn_config,
    close_sockets,
    create_bind_sockets,
    parse_bind_hosts,
    parse_bind_port,
    validate_bind_hosts,
)


def test_parse_and_validate_bind_hosts_and_ports() -> None:
    assert parse_bind_hosts(None) == ("127.0.0.1", "172.16.2.1")
    assert parse_bind_hosts("127.0.0.1, 172.16.2.1") == ("127.0.0.1", "172.16.2.1")
    assert parse_bind_port(None) == 8645
    assert parse_bind_port("9000") == 9000
    assert parse_bind_port("0") == 0

    for bad_hosts in (
        "0.0.0.0",
        "::",
        "127.0.0.1,0.0.0.0",
        "127.0.0.1,::",
        "0:0:0:0:0:0:0:0",
        "*",
        "",
        "   ",
        "localhost",
        "not-an-ip",
    ):
        with pytest.raises(ValueError):
            parse_bind_hosts(bad_hosts)

    with pytest.raises(ValueError):
        validate_bind_hosts(())

    for bad_port in ("-1", "65536", "abc"):
        with pytest.raises(ValueError):
            parse_bind_port(bad_port)


def test_settings_from_env_parses_bind_and_static_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_HUB_BIND_HOSTS", "127.0.0.1,172.16.2.1")
    monkeypatch.setenv("AGENT_HUB_PORT", "8650")
    monkeypatch.setenv("AGENT_HUB_STATIC_DIR", str(tmp_path))

    cfg = Settings.from_env()
    assert cfg.bind_hosts == ("127.0.0.1", "172.16.2.1")
    assert cfg.bind_port == 8650
    assert cfg.static_dir == tmp_path


def test_create_bind_sockets_two_ephemeral_and_cleanup_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets = create_bind_sockets(("127.0.0.1", "127.0.0.1"), 0)
    try:
        assert len(sockets) == 2
        ports = []
        for sock in sockets:
            assert sock.family == socket.AF_INET
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0
            host, port = sock.getsockname()
            assert host == "127.0.0.1"
            assert port > 0
            ports.append(port)
        assert ports[0] != ports[1]
    finally:
        close_sockets(sockets)

    assert all(sock.fileno() == -1 for sock in sockets)

    created: list[socket.socket] = []
    real_socket = socket.socket

    class FailingSecondSocket(real_socket):
        def bind(self, address: tuple[str, int]) -> None:  # type: ignore[override]
            if len(created) >= 2:
                raise OSError("simulated bind failure on second interface")
            super().bind(address)

    def fake_socket(*args: object, **kwargs: object) -> socket.socket:
        s = FailingSecondSocket(*args, **kwargs)  # type: ignore[arg-type]
        created.append(s)
        return s

    monkeypatch.setattr("app.serve.socket.socket", fake_socket)
    with pytest.raises(OSError, match="simulated bind failure"):
        create_bind_sockets(("127.0.0.1", "127.0.0.1"), 0)

    assert len(created) == 2
    assert all(s.fileno() == -1 for s in created)


async def test_serve_dual_ephemeral_sockets_health_and_spa_routing(
    tmp_path: Path,
) -> None:
    static_dir = tmp_path / "dist"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)

    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    (static_dir / "index.html").write_text(
        "<!doctype html><html><body><div id='app'>SPA_OK</div></body></html>",
        encoding="utf-8",
    )
    (assets_dir / "app-hash.js").write_text("console.log('hub');", encoding="utf-8")
    (static_dir / "manifest.webmanifest").write_text(
        '{"name":"Sovereign Agent Hub"}', encoding="utf-8"
    )
    (static_dir / "sw.js").write_text("self.addEventListener('fetch',()=>{});", encoding="utf-8")
    (static_dir / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    cfg = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        static_dir=static_dir,
        bind_hosts=("127.0.0.1", "127.0.0.1"),
        bind_port=0,
        secure_cookies=False,
    )
    app = create_app(cfg)

    sockets = create_bind_sockets(cfg.bind_hosts, cfg.bind_port)
    ports = [s.getsockname()[1] for s in sockets]
    config = build_uvicorn_config(app, cfg, log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    serve_task = asyncio.create_task(server.serve(sockets=sockets))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        async with httpx.AsyncClient(timeout=5.0) as client:
            for port in ports:
                base = f"http://127.0.0.1:{port}"
                health = await client.get(f"{base}/api/health")
                assert health.status_code == 200
                assert health.json() == {"status": "ok"}
                assert health.headers["content-security-policy"] == STRICT_CSP
                assert health.headers["x-frame-options"] == "DENY"
                assert health.headers["x-content-type-options"] == "nosniff"

            base = f"http://127.0.0.1:{ports[0]}"

            head_root = await client.head(f"{base}/")
            assert head_root.status_code == 200
            assert "text/html" in head_root.headers["content-type"]

            root = await client.get(f"{base}/")
            assert root.status_code == 200
            assert "SPA_OK" in root.text
            assert root.headers["content-security-policy"] == STRICT_CSP

            asset = await client.get(f"{base}/assets/app-hash.js")
            assert asset.status_code == 200
            assert "console.log('hub')" in asset.text

            manifest = await client.get(f"{base}/manifest.webmanifest")
            assert manifest.status_code == 200
            assert "application/manifest+json" in manifest.headers["content-type"]

            sw = await client.get(f"{base}/sw.js")
            assert sw.status_code == 200
            assert "no-cache" in sw.headers.get("cache-control", "")

            icon = await client.get(f"{base}/icon.svg")
            assert icon.status_code == 200
            assert "<svg" in icon.text

            for spa_route in ("/vps", "/crons", "/inbox", "/settings", "/agents/toy"):
                resp = await client.get(f"{base}{spa_route}")
                assert resp.status_code == 200, f"SPA route {spa_route} failed"
                assert "SPA_OK" in resp.text

            missing_api = await client.get(f"{base}/api/does-not-exist")
            assert missing_api.status_code == 404
            assert "SPA_OK" not in missing_api.text

            missing_asset = await client.get(f"{base}/assets/missing.js")
            assert missing_asset.status_code == 404
            assert "SPA_OK" not in missing_asset.text

            traversal = await client.get(f"{base}/%2e%2e/secret.txt")
            assert "TOP_SECRET_OUTSIDE" not in traversal.text
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        close_sockets(sockets)


async def test_real_frontend_dist_served_without_shadowing_api(tmp_path: Path) -> None:
    repo_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    assert (repo_dist / "index.html").is_file(), "Compiled frontend/dist must exist"

    cfg = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        static_dir=repo_dist,
        secure_cookies=False,
    )
    app = create_app(cfg)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "Sovereign Agent Hub" in root.text
        assert root.headers["content-security-policy"] == STRICT_CSP

        for asset_path in ("/manifest.webmanifest", "/sw.js", "/icon.svg", "/vps", "/crons"):
            resp = await client.get(asset_path)
            assert resp.status_code == 200, f"Failed for {asset_path}"

        health = await client.get("/api/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        missing_api = await client.get("/api/nonexistent-endpoint")
        assert missing_api.status_code == 404


async def test_smoke_verify_script_against_live_ephemeral_server(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    from app.adapters.registry import build_agent_registry
    from app.db import Database
    from app.seed_admin import seed_admin_user
    from app.services.cron_collector import CronCollector
    from app.services.inbox_push import InboxPushService
    from app.services.media import MediaService
    from app.services.vps_metrics import VpsMetricsService

    db_path = tmp_path / "hub.db"
    upload_dir = tmp_path / "uploads"
    repo_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    smoke_script = Path(__file__).resolve().parents[2] / "deploy" / "smoke_verify.py"

    db = Database(db_path)
    _, totp_secret, _ = await seed_admin_user(
        db,
        username="admin",
        password="SmokeTestPassword123!",
    )

    cfg = Settings(
        db_path=db_path,
        upload_dir=upload_dir,
        static_dir=repo_dist,
        bind_hosts=("127.0.0.1",),
        bind_port=0,
        secure_cookies=False,
    )

    async def _empty_cmd(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"returncode": 1, "stdout": "", "stderr": ""}

    async def _fake_ffmpeg(argv: list[str]) -> tuple[int, bytes, bytes]:
        out_path = Path(argv[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00FAKE_MP3_BYTES")
        return 0, b"", b""

    async def _fake_ffprobe(_argv: list[str]) -> tuple[int, bytes, bytes]:
        return 0, b"0.25\n", b""

    vps_metrics = VpsMetricsService(
        db,
        cfg,
        docker_inspector=lambda: [],
        command_runner=_empty_cmd,
    )
    cron_collector = CronCollector(settings=cfg, command_runner=_empty_cmd)
    inbox_push = InboxPushService(db, cfg)
    registry = build_agent_registry(
        db,
        cfg,
        metrics_provider=vps_metrics,
        cron_provider=cron_collector,
        inbox_provider=inbox_push,
        pid_resolver=lambda _name: 0,
        socket_dir=tmp_path / "socks",
        host_homes={"ops": tmp_path / "ops-home"},
    )
    cron_collector.bind_registry(registry)
    inbox_push.bind_registry(registry)
    media_service = MediaService(
        db,
        registry,
        cfg,
        ffmpeg_runner=_fake_ffmpeg,
        ffprobe_runner=_fake_ffprobe,
    )

    app = create_app(
        cfg,
        agent_registry=registry,
        media_service=media_service,
        vps_metrics_service=vps_metrics,
        cron_collector=cron_collector,
        inbox_push_service=inbox_push,
    )
    sockets = create_bind_sockets(cfg.bind_hosts, cfg.bind_port)
    port = sockets[0].getsockname()[1]
    config = build_uvicorn_config(app, cfg, log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    serve_task = asyncio.create_task(server.serve(sockets=sockets))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        env = {
            **os.environ,
            "AGENT_HUB_USERNAME": "admin",
            "AGENT_HUB_PASSWORD": "SmokeTestPassword123!",
            "AGENT_HUB_TOTP_SECRET": totp_secret,
        }
        # 1. Local mode without OPENROUTER_API_KEY: PNG inline preview passes, STT 503 tolerated as SKIP
        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(smoke_script),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--agent",
                "ops",
                "--skip-handoff",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert "[PASS] health_and_csp:" in proc.stdout
        assert "[PASS] auth_2fa_login:" in proc.stdout
        assert "[PASS] agents_roster: 8/8 registered" in proc.stdout
        assert "[PASS] ops_metrics:" in proc.stdout
        assert "[PASS] crons_4_layers:" in proc.stdout
        assert "[PASS] chunked_upload_preview:" in proc.stdout
        assert "inline image/png" in proc.stdout
        assert "[SKIP] voice_stt:" in proc.stdout

        # 2. --skip-stt flag explicitly skips /api/voice/transcribe
        proc_skip = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(smoke_script),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--agent",
                "ops",
                "--skip-handoff",
                "--skip-stt",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_skip.returncode == 0, f"stdout:\n{proc_skip.stdout}\nstderr:\n{proc_skip.stderr}"
        assert "[SKIP] voice_stt: Skipped via --skip-stt" in proc_skip.stdout

        # 3. --require-rss MUST fail when agent-hub.service memory_bytes is absent/0
        proc_rss_fail = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(smoke_script),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--agent",
                "ops",
                "--skip-handoff",
                "--skip-stt",
                "--require-rss",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_rss_fail.returncode == 1
        assert "memory_bytes" in proc_rss_fail.stderr or "agent-hub.service" in proc_rss_fail.stderr
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        close_sockets(sockets)


async def test_smoke_verify_stt_and_strict_rss_pass_when_configured(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    from app.adapters.registry import build_agent_registry
    from app.db import Database
    from app.seed_admin import seed_admin_user
    from app.services.cron_collector import CronCollector
    from app.services.inbox_push import InboxPushService
    from app.services.media import MediaService
    from app.services.vps_metrics import VpsMetricsService

    db_path = tmp_path / "hub.db"
    upload_dir = tmp_path / "uploads"
    repo_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    smoke_script = Path(__file__).resolve().parents[2] / "deploy" / "smoke_verify.py"

    db = Database(db_path)
    _, totp_secret, _ = await seed_admin_user(
        db,
        username="admin",
        password="SmokeTestPassword123!",
    )

    cfg = Settings(
        db_path=db_path,
        upload_dir=upload_dir,
        static_dir=repo_dist,
        openrouter_api_key="or-test-key",
        bind_hosts=("127.0.0.1",),
        bind_port=0,
        secure_cookies=False,
    )

    async def _systemctl_with_rss(argv: list[str], *_args: object, **_kwargs: object) -> dict[str, object]:
        if argv and argv[0] == "systemctl" and "show" in argv:
            units = [a for a in argv[2:] if not a.startswith("--")]
            blocks = []
            for unit in units:
                mem = 42 * 1024 * 1024 if unit == "agent-hub.service" else 16 * 1024 * 1024
                blocks.append(
                    f"Id={unit}\n"
                    "ActiveState=active\n"
                    "SubState=running\n"
                    f"MemoryCurrent={mem}\n"
                    "MainPID=1234"
                )
            return {
                "returncode": 0,
                "stdout": "\n\n".join(blocks) + "\n",
                "stderr": "",
            }
        return {"returncode": 1, "stdout": "", "stderr": ""}

    async def _fake_ffmpeg(argv: list[str]) -> tuple[int, bytes, bytes]:
        out_path = Path(argv[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00FAKE_MP3_BYTES")
        return 0, b"", b""

    async def _fake_ffprobe(_argv: list[str]) -> tuple[int, bytes, bytes]:
        return 0, b"0.25\n", b""

    def _or_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "silence verified"}}]},
        )

    or_client = httpx.AsyncClient(transport=httpx.MockTransport(_or_handler))

    vps_metrics = VpsMetricsService(
        db,
        cfg,
        docker_inspector=lambda: [],
        command_runner=_systemctl_with_rss,
    )
    cron_collector = CronCollector(settings=cfg, command_runner=_systemctl_with_rss)
    inbox_push = InboxPushService(db, cfg)
    registry = build_agent_registry(
        db,
        cfg,
        metrics_provider=vps_metrics,
        cron_provider=cron_collector,
        inbox_provider=inbox_push,
        pid_resolver=lambda _name: 0,
        socket_dir=tmp_path / "socks",
        host_homes={"ops": tmp_path / "ops-home"},
    )
    cron_collector.bind_registry(registry)
    inbox_push.bind_registry(registry)
    media_service = MediaService(
        db,
        registry,
        cfg,
        http_client=or_client,
        ffmpeg_runner=_fake_ffmpeg,
        ffprobe_runner=_fake_ffprobe,
    )

    app = create_app(
        cfg,
        agent_registry=registry,
        media_service=media_service,
        vps_metrics_service=vps_metrics,
        cron_collector=cron_collector,
        inbox_push_service=inbox_push,
    )
    sockets = create_bind_sockets(cfg.bind_hosts, cfg.bind_port)
    port = sockets[0].getsockname()[1]
    config = build_uvicorn_config(app, cfg, log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    serve_task = asyncio.create_task(server.serve(sockets=sockets))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        env = {
            **os.environ,
            "AGENT_HUB_USERNAME": "admin",
            "AGENT_HUB_PASSWORD": "SmokeTestPassword123!",
            "AGENT_HUB_TOTP_SECRET": totp_secret,
        }
        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(smoke_script),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--agent",
                "ops",
                "--skip-handoff",
                "--require-rss",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert "[PASS] ops_metrics:" in proc.stdout
        assert "agent-hub.service RSS=42.0 MiB" in proc.stdout
        assert "[PASS] chunked_upload_preview:" in proc.stdout
        assert "[PASS] voice_stt:" in proc.stdout
        assert "transcript_len=16" in proc.stdout
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        close_sockets(sockets)
        await or_client.aclose()


def test_extract_client_ip_supports_cidr_and_caddy_container_ip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from starlette.requests import Request

    from app.auth import extract_client_ip

    monkeypatch.delenv("AGENT_HUB_TRUSTED_PROXIES", raising=False)
    default_cfg = Settings.from_env()
    assert "172.16.2.0/24" in default_cfg.trusted_proxy_ips

    def _make_req(peer_ip: str, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/auth/login",
                "headers": headers,
                "client": (peer_ip, 44321),
            }
        )

    # Default CIDR trusts sophia-caddy container IP (e.g. 172.16.2.4)
    from_caddy = _make_req("172.16.2.4", [(b"x-real-ip", b"198.51.100.42")])
    assert extract_client_ip(from_caddy, default_cfg) == "198.51.100.42"

    from_caddy_xff = _make_req(
        "172.16.2.4",
        [(b"x-forwarded-for", b"203.0.113.9, 172.16.2.4")],
    )
    assert extract_client_ip(from_caddy_xff, default_cfg) == "203.0.113.9"

    # Untrusted peer cannot spoof X-Real-IP
    untrusted = _make_req("203.0.113.50", [(b"x-real-ip", b"127.0.0.1")])
    assert extract_client_ip(untrusted, default_cfg) == "203.0.113.50"

    # Exact container IP allowlist trusts only that specific container IP
    pinned_cfg = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        trusted_proxy_ips=("127.0.0.1", "::1", "172.16.2.4"),
    )
    assert extract_client_ip(from_caddy, pinned_cfg) == "198.51.100.42"
    other_container = _make_req("172.16.2.99", [(b"x-real-ip", b"198.51.100.42")])
    assert extract_client_ip(other_container, pinned_cfg) == "172.16.2.99"


def test_cutover_script_rewrite_and_rollback_isolated(tmp_path: Path) -> None:
    import json
    import os
    import subprocess

    cutover_script = Path(__file__).resolve().parents[2] / "deploy" / "cutover.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    # Mock curl, docker, systemctl strictly inside temp PATH
    (fake_bin / "curl").write_text(
        '#!/usr/bin/env bash\nprintf \'{"status":"ok"}\'\n',
        encoding="utf-8",
    )
    (fake_bin / "docker").write_text(
        '#!/usr/bin/env bash\nif [[ "$1" == "ps" ]]; then printf "hermes-ops-srv\\n"; fi\nexit 0\n',
        encoding="utf-8",
    )
    (fake_bin / "systemctl").write_text(
        '#!/usr/bin/env bash\nif [[ "$1" == "list-unit-files" ]]; then printf "nexus-bot.service enabled\\n"; fi\nexit 0\n',
        encoding="utf-8",
    )
    for tool in ("curl", "docker", "systemctl"):
        (fake_bin / tool).chmod(0o755)

    caddyfile = tmp_path / "Caddyfile"
    original_caddy = (
        "mysophia.tech {\n    reverse_proxy ai-club-api:5000\n}\n\n"
        "ops.42berlinaiclub.de {\n    reverse_proxy hermes-ops-srv:8080\n}\n"
    )
    caddyfile.write_text(original_caddy, encoding="utf-8")

    watchdog = tmp_path / "hermes-watchdog.sh"
    original_watchdog = (
        '#!/usr/bin/env bash\nHERMES_CONTAINERS=("hermes-toy" "hermes-old" "hermes-ops-srv")\n'
        'echo "checked ${#HERMES_CONTAINERS[@]}"\n'
    )
    watchdog.write_text(original_watchdog, encoding="utf-8")
    watchdog.chmod(0o755)

    sentinel = tmp_path / "config.json"
    original_sentinel = json.dumps(
        {"monitors": ["hermes-toy", "hermes-ops-srv", "nexus-bot.service"]},
        indent=2,
    )
    sentinel.write_text(original_sentinel, encoding="utf-8")

    ops_src = tmp_path / "hermes-ops-src"
    ops_src.mkdir()
    (ops_src / "README.txt").write_text("legacy nexus", encoding="utf-8")
    backup_root = tmp_path / "backups"

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "CADDYFILE": str(caddyfile),
        "WATCHDOG_SCRIPT": str(watchdog),
        "SENTINEL_CONFIG": str(sentinel),
        "HERMES_OPS_SRC": str(ops_src),
        "BACKUP_ROOT": str(backup_root),
    }

    proc = subprocess.run(
        ["bash", str(cutover_script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    updated_caddy = caddyfile.read_text(encoding="utf-8")
    assert "mysophia.tech {" in updated_caddy
    assert "reverse_proxy ai-club-api:5000" in updated_caddy
    assert "reverse_proxy 172.16.2.1:8645" in updated_caddy
    assert "flush_interval -1" in updated_caddy
    assert "header_up X-Real-IP {remote_host}" in updated_caddy
    assert "hermes-ops-srv" not in updated_caddy

    updated_watchdog = watchdog.read_text(encoding="utf-8")
    assert "hermes-ops-srv" not in updated_watchdog
    assert "systemctl is-active --quiet agent-hub.service" in updated_watchdog

    # Execute/source rewritten watchdog in bash and verify array elements are separate (not concatenated)
    arr_check = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" >/dev/null; printf "%s\\n" "${HERMES_CONTAINERS[@]}"',
            "_",
            str(watchdog),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert arr_check.returncode == 0, arr_check.stderr
    assert arr_check.stdout.splitlines() == ["hermes-toy", "hermes-old"]

    updated_sentinel = json.loads(sentinel.read_text(encoding="utf-8"))
    assert updated_sentinel["monitors"] == ["hermes-toy", "agent-hub.service"]

    backup_dirs = list(backup_root.glob("nexus-retired-*"))
    assert len(backup_dirs) == 1
    assert (backup_dirs[0] / "hermes-ops-src.tar.gz").is_file()

    # Verify --rollback restores original files cleanly
    rb = subprocess.run(
        ["bash", str(cutover_script), "--rollback", str(backup_dirs[0])],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rb.returncode == 0, f"stdout:\n{rb.stdout}\nstderr:\n{rb.stderr}"
    assert caddyfile.read_text(encoding="utf-8") == original_caddy
    assert watchdog.read_text(encoding="utf-8") == original_watchdog
    assert sentinel.read_text(encoding="utf-8") == original_sentinel


def test_cutover_watchdog_string_format_and_key_aware_sentinel(tmp_path: Path) -> None:
    import json
    import os
    import subprocess

    cutover_script = Path(__file__).resolve().parents[2] / "deploy" / "cutover.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    (fake_bin / "curl").write_text('#!/usr/bin/env bash\nprintf \'{"status":"ok"}\'\n', encoding="utf-8")
    (fake_bin / "docker").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (fake_bin / "systemctl").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    for tool in ("curl", "docker", "systemctl"):
        (fake_bin / tool).chmod(0o755)

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text("ops.42berlinaiclub.de {\n    reverse_proxy hermes-ops-srv:8080\n}\n", encoding="utf-8")

    # Space-separated string format in hermes-watchdog.sh
    watchdog = tmp_path / "hermes-watchdog.sh"
    watchdog.write_text(
        '#!/usr/bin/env bash\nHERMES_CONTAINERS="hermes-toy hermes-old hermes-ops-srv"\n',
        encoding="utf-8",
    )
    watchdog.chmod(0o755)

    # Key-aware Sentinel config with containers (no sibling systemd list) + nested dict with services + monitor objects
    sentinel = tmp_path / "config.json"
    sentinel.write_text(
        json.dumps(
            {
                "containers": ["hermes-toy", "hermes-old", "hermes-ops-srv"],
                "fleet": {
                    "docker_containers": ["hermes-coin", "hermes-ops-srv"],
                    "services": ["belya.service", "nexus-bot.service"],
                },
                "monitors": [
                    {"name": "nexus", "type": "docker", "container": "hermes-ops-srv"},
                    {"name": "nexus-bot", "type": "systemd", "unit": "nexus-bot.service"},
                    {"name": "toy", "type": "docker", "container": "hermes-toy"},
                ],
                "named_monitors": {
                    "nexus": {"type": "docker", "container": "hermes-ops-srv"},
                    "belya": {"type": "systemd", "unit": "belya.service"},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "CADDYFILE": str(caddyfile),
        "WATCHDOG_SCRIPT": str(watchdog),
        "SENTINEL_CONFIG": str(sentinel),
        "HERMES_OPS_SRC": str(tmp_path / "missing-src"),
        "BACKUP_ROOT": str(tmp_path / "backups"),
    }

    proc = subprocess.run(
        ["bash", str(cutover_script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    # Source space-separated watchdog in bash and verify exact separate elements and no trailing space
    str_check = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" >/dev/null; printf "RAW=<%s>\\n" "$HERMES_CONTAINERS"; read -r -a arr <<< "$HERMES_CONTAINERS"; printf "%s\\n" "${arr[@]}"',
            "_",
            str(watchdog),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert str_check.returncode == 0, str_check.stderr
    assert str_check.stdout.splitlines() == [
        "RAW=<hermes-toy hermes-old>",
        "hermes-toy",
        "hermes-old",
    ]

    updated = json.loads(sentinel.read_text(encoding="utf-8"))
    # Container list must have hermes-ops-srv removed (NOT replaced with agent-hub.service)
    assert updated["containers"] == ["hermes-toy", "hermes-old"]
    # Sibling systemd_units created when absent alongside containers
    assert updated["systemd_units"] == ["agent-hub.service"]
    # Nested docker_containers / services updated key-aware
    assert updated["fleet"]["docker_containers"] == ["hermes-coin"]
    assert updated["fleet"]["services"] == ["belya.service", "agent-hub.service"]
    # Nexus monitor objects updated cleanly and deduplicated
    assert updated["monitors"] == [
        {"name": "agent-hub", "type": "systemd", "unit": "agent-hub.service"},
        {"name": "toy", "type": "docker", "container": "hermes-toy"},
    ]
    assert "nexus" not in updated["named_monitors"]
    assert updated["named_monitors"]["agent-hub"] == {
        "type": "systemd",
        "unit": "agent-hub.service",
    }
    assert updated["named_monitors"]["belya"] == {
        "type": "systemd",
        "unit": "belya.service",
    }


def test_cutover_aborts_before_reload_when_caddy_validate_fails(tmp_path: Path) -> None:
    import os
    import subprocess

    cutover_script = Path(__file__).resolve().parents[2] / "deploy" / "cutover.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_log = tmp_path / "docker.log"

    (fake_bin / "curl").write_text('#!/usr/bin/env bash\nprintf \'{"status":"ok"}\'\n', encoding="utf-8")
    (fake_bin / "docker").write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{docker_log}"\n'
        'if [[ "$*" == *"caddy validate"* ]]; then echo "syntax error" >&2; exit 1; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    (fake_bin / "systemctl").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    for tool in ("curl", "docker", "systemctl"):
        (fake_bin / tool).chmod(0o755)

    caddyfile = tmp_path / "Caddyfile"
    original_caddy = "ops.42berlinaiclub.de {\n    reverse_proxy hermes-ops-srv:8080\n}\n"
    caddyfile.write_text(original_caddy, encoding="utf-8")

    watchdog = tmp_path / "hermes-watchdog.sh"
    original_watchdog = '#!/usr/bin/env bash\nHERMES_CONTAINERS=("hermes-toy" "hermes-ops-srv")\n'
    watchdog.write_text(original_watchdog, encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "CADDYFILE": str(caddyfile),
        "WATCHDOG_SCRIPT": str(watchdog),
        "SENTINEL_CONFIG": str(tmp_path / "missing-sentinel.json"),
        "HERMES_OPS_SRC": str(tmp_path / "missing-src"),
        "BACKUP_ROOT": str(tmp_path / "backups"),
    }

    proc = subprocess.run(
        ["bash", str(cutover_script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    invocations = docker_log.read_text(encoding="utf-8")
    assert "caddy validate" in invocations
    assert "caddy reload" not in invocations
    assert caddyfile.read_text(encoding="utf-8") == original_caddy
    assert watchdog.read_text(encoding="utf-8") == original_watchdog


def test_install_c99_bridge_clean_build_and_rejects_asan_binary(tmp_path: Path) -> None:
    import os
    import subprocess

    install_script = Path(__file__).resolve().parents[2] / "deploy" / "install_c99_bridge.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    call_log = tmp_path / "calls.log"

    # Mock chattr, lsattr, systemctl, and ldd/nm/strings behavior via controlled binaries
    (fake_bin / "chattr").write_text(
        f'#!/usr/bin/env bash\nprintf "chattr %s\\n" "$*" >> "{call_log}"\nexit 0\n',
        encoding="utf-8",
    )
    (fake_bin / "lsattr").write_text(
        '#!/usr/bin/env bash\nprintf -- "----i---------e------- %s\\n" "$1"\n',
        encoding="utf-8",
    )
    (fake_bin / "systemctl").write_text(
        f'#!/usr/bin/env bash\nprintf "systemctl %s\\n" "$*" >> "{call_log}"\nexit 0\n',
        encoding="utf-8",
    )
    for tool in ("chattr", "lsattr", "systemctl"):
        (fake_bin / tool).chmod(0o755)

    bridge_src = tmp_path / "bridge"
    bridge_src.mkdir()
    (bridge_src / "chat_socket.h").write_text("/* header */\n", encoding="utf-8")
    (bridge_src / "chat_socket.c").write_text("/* source */\n", encoding="utf-8")

    def _make_daemon_tree(name: str, emit_asan: bool) -> Path:
        tree = tmp_path / f"{name}_src_{'asan' if emit_asan else 'clean'}"
        tree.mkdir()
        (tree / "telegram_adapter.c").write_text("/* chat_socket_poll_once(); */\n", encoding="utf-8")
        payload = "ASAN_LEAK __asan_init AddressSanitizer" if emit_asan else "CLEAN_PROD_BINARY"
        (tree / "Makefile").write_text(
            f"SRCS = telegram_adapter.c chat_socket.c\n"
            f".PHONY: all test test_asan clean\n"
            f"all:\n"
            f"\t@printf 'make:{name}:all\\n' >> '{call_log}'\n"
            f"\t@printf '#!/usr/bin/env bash\\n# {payload}\\n' > '{name}'\n"
            f"\t@chmod +x '{name}'\n"
            f"test:\n"
            f"\t@printf 'make:{name}:test\\n' >> '{call_log}'\n"
            f"test_asan:\n"
            f"\t@printf 'make:{name}:test_asan\\n' >> '{call_log}'\n"
            f"\t@printf '#!/usr/bin/env bash\\n# __asan_init\\n' > '{name}'\n"
            f"\t@chmod +x '{name}'\n"
            f"clean:\n"
            f"\t@printf 'make:{name}:clean\\n' >> '{call_log}'\n"
            f"\t@rm -f '{name}'\n",
            encoding="utf-8",
        )
        return tree

    # Case 1: Production binary polluted with ASan symbol -> MUST abort BEFORE chattr -i
    belya_asan = _make_daemon_tree("belya", emit_asan=True)
    almaz_clean = _make_daemon_tree("almaz", emit_asan=False)
    belya_target = tmp_path / "opt_belya" / "belya"
    almaz_target = tmp_path / "opt_almaz" / "almaz"
    belya_target.parent.mkdir()
    almaz_target.parent.mkdir()
    belya_target.write_text("old belya\n", encoding="utf-8")
    almaz_target.write_text("old almaz\n", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "BRIDGE_SRC_DIR": str(bridge_src),
        "BELYA_SRC_DIR": str(belya_asan),
        "ALMAZ_SRC_DIR": str(almaz_clean),
        "BELYA_BIN_PATH": str(belya_target),
        "ALMAZ_BIN_PATH": str(almaz_target),
        "BACKUP_ROOT": str(tmp_path / "backups"),
    }

    proc_asan = subprocess.run(
        ["bash", str(install_script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_asan.returncode != 0
    assert "ASan" in proc_asan.stderr
    calls = call_log.read_text(encoding="utf-8").splitlines()
    assert calls[:4] == [
        "make:belya:test",
        "make:belya:test_asan",
        "make:belya:clean",
        "make:belya:all",
    ]
    assert not any("chattr -i" in line for line in calls)
    assert belya_target.read_text(encoding="utf-8") == "old belya\n"


async def test_cors_middleware_enabled_only_for_allowed_origins(tmp_path: Path) -> None:
    # 1. Default empty allowed_origins -> no CORS headers emitted
    cfg_no_cors = Settings(
        db_path=tmp_path / "no_cors.db",
        upload_dir=tmp_path / "uploads_no_cors",
        static_dir=None,
        secure_cookies=False,
        allowed_origins=(),
    )
    app_no_cors = create_app(cfg_no_cors)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_cors), base_url="http://testserver"
    ) as client:
        resp = await client.get("/api/health", headers={"Origin": "tauri://localhost"})
        assert resp.status_code == 200
        assert "access-control-allow-origin" not in resp.headers

    # 2. Configured allowed_origins -> preflight + exposed headers + allow_credentials=False
    cfg_cors = Settings(
        db_path=tmp_path / "cors.db",
        upload_dir=tmp_path / "uploads_cors",
        static_dir=None,
        secure_cookies=False,
        allowed_origins=("tauri://localhost", "capacitor://localhost"),
    )
    app_cors = create_app(cfg_cors)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_cors), base_url="http://testserver"
    ) as client:
        preflight = await client.options(
            "/api/uploads/init",
            headers={
                "Origin": "tauri://localhost",
                "Access-Control-Request-Method": "PATCH",
                "Access-Control-Request-Headers": (
                    "Authorization, Content-Type, X-CSRF-Token, Upload-Offset, Last-Event-ID, Idempotency-Key"
                ),
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "tauri://localhost"
        assert "access-control-allow-credentials" not in preflight.headers
        allow_methods = preflight.headers.get("access-control-allow-methods", "")
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            assert method in allow_methods
        allow_headers = preflight.headers.get("access-control-allow-headers", "").lower()
        for hdr in (
            "authorization",
            "content-type",
            "x-csrf-token",
            "upload-offset",
            "last-event-id",
            "idempotency-key",
        ):
            assert hdr in allow_headers

        allowed_get = await client.get(
            "/api/health", headers={"Origin": "capacitor://localhost"}
        )
        assert allowed_get.status_code == 200
        assert allowed_get.headers.get("access-control-allow-origin") == "capacitor://localhost"
        expose = allowed_get.headers.get("access-control-expose-headers", "")
        assert "Upload-Offset" in expose
        assert "Retry-After" in expose
        assert allowed_get.headers.get("content-security-policy") == STRICT_CSP

        disallowed = await client.get(
            "/api/health", headers={"Origin": "https://evil.example"}
        )
        assert disallowed.status_code == 200
        assert "access-control-allow-origin" not in disallowed.headers


async def test_smoke_verify_secure_cookies_full_turn_and_handoff(
    tmp_path: Path,
) -> None:
    """Verify smoke_verify.py passes without --skip-handoff (and with --full-turn) under secure_cookies=True."""
    import os
    import subprocess
    import sys

    from app.adapters.registry import build_agent_registry
    from app.db import Database
    from app.seed_admin import seed_admin_user
    from app.services.cron_collector import CronCollector
    from app.services.handoff import HandoffService
    from app.services.inbox_push import InboxPushService
    from app.services.media import MediaService
    from app.services.run_manager import RunManager
    from app.services.vps_metrics import VpsMetricsService

    db_path = tmp_path / "hub.db"
    upload_dir = tmp_path / "uploads"
    repo_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    smoke_script = Path(__file__).resolve().parents[2] / "deploy" / "smoke_verify.py"

    db = Database(db_path)
    _, totp_secret, _ = await seed_admin_user(
        db,
        username="admin",
        password="SmokeTestPassword123!",
    )

    cfg = Settings(
        db_path=db_path,
        upload_dir=upload_dir,
        static_dir=repo_dist,
        bind_hosts=("127.0.0.1",),
        bind_port=0,
        secure_cookies=True,
    )

    async def _empty_cmd(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"returncode": 1, "stdout": "", "stderr": ""}

    async def _fake_ops_llm(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "choices": [{"message": {"role": "assistant", "content": "SMOKE_OK"}}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 8},
        }

    valid_5_section_handoff = (
        "# 1. Active Objective\n"
        "- Complete end-to-end smoke verification under secure_cookies=True.\n\n"
        "# 2. Verified Completed Work & Current State\n"
        "- Authenticated over http://127.0.0.1 with native Bearer token.\n\n"
        "# 3. Key Decisions & Rejected Approaches\n"
        "- Used native Bearer auth on plain HTTP while preserving web cookie+CSRF on HTTPS.\n\n"
        "# 4. Known Pitfalls, Credentials/Paths & Open Blockers\n"
        "- No open blockers; secrets scrubbed cleanly.\n\n"
        "# 5. Immediate Next Actions\n"
        "- Proceed with readiness confirmation in the resumed child session.\n"
    )

    async def _fake_synthesizer(_messages: list[dict[str, str]]) -> str:
        return valid_5_section_handoff

    vps_metrics = VpsMetricsService(
        db,
        cfg,
        docker_inspector=lambda: [],
        command_runner=_empty_cmd,
    )
    cron_collector = CronCollector(settings=cfg, command_runner=_empty_cmd)
    inbox_push = InboxPushService(db, cfg)
    registry = build_agent_registry(
        db,
        cfg,
        metrics_provider=vps_metrics,
        cron_provider=cron_collector,
        inbox_provider=inbox_push,
        pid_resolver=lambda _name: 0,
        socket_dir=tmp_path / "socks",
        host_homes={"ops": tmp_path / "ops-home"},
        ops_kwargs={"llm_client": _fake_ops_llm},
    )
    cron_collector.bind_registry(registry)
    inbox_push.bind_registry(registry)
    media_service = MediaService(db, registry, cfg)
    run_manager = RunManager(db, registry, cfg)
    handoff_service = HandoffService(
        db,
        registry,
        run_manager,
        cfg,
        synthesizer=_fake_synthesizer,
    )

    app = create_app(
        cfg,
        agent_registry=registry,
        media_service=media_service,
        handoff_service=handoff_service,
        vps_metrics_service=vps_metrics,
        cron_collector=cron_collector,
        inbox_push_service=inbox_push,
    )
    # Bind the app's run_manager to handoff_service so Button 2 auto-resume streams on the same manager
    handoff_service.run_manager = app.state.run_manager

    sockets = create_bind_sockets(cfg.bind_hosts, cfg.bind_port)
    port = sockets[0].getsockname()[1]
    config = build_uvicorn_config(app, cfg, log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    serve_task = asyncio.create_task(server.serve(sockets=sockets))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        env = {
            **os.environ,
            "AGENT_HUB_USERNAME": "admin",
            "AGENT_HUB_PASSWORD": "SmokeTestPassword123!",
            "AGENT_HUB_TOTP_SECRET": totp_secret,
        }
        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                str(smoke_script),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--agent",
                "ops",
                "--skip-stt",
                "--full-turn",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert "[PASS] auth_2fa_login:" in proc.stdout
        assert "native Bearer token" in proc.stdout
        assert "[PASS] live_turn_and_usage:" in proc.stdout
        assert "[PASS] button1_create_handoff:" in proc.stdout
        assert "verified 5 sections" in proc.stdout
        assert "[PASS] button2_handoff_auto_resume:" in proc.stdout
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        close_sockets(sockets)
        await run_manager.aclose()


