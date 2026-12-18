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

    app = create_app(
        cfg,
        agent_registry=registry,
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
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        close_sockets(sockets)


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

