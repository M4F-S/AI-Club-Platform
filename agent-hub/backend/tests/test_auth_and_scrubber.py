from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pyotp
import pytest
from fastapi import HTTPException

from app.auth import Principal, extract_client_ip, require_step_up
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.scrubber import scrub_secrets
from app.seed_admin import seed_admin_user


def test_scrub_secrets_redacts_provider_and_env_tokens():
    raw = (
        "keys: sk-ant-api03-ABCDEF1234567890abcdef1234567890 "
        "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwx "
        "123456789:AAHabcdefghijklmnopqrstuvwx12345678 "
        "custom_secret_val"
    )
    cleaned = scrub_secrets(raw, extra_secrets=["custom_secret_val", ""])
    assert "sk-ant-" not in cleaned
    assert "sk-proj-" not in cleaned
    assert "AAHabcdef" not in cleaned
    assert "custom_secret_val" not in cleaned
    assert "[REDACTED]" in cleaned

    more_raw = (
        "or=sk-or-v1-" + "a1b2c3d4" * 6 + " "
        "oc=oc_sk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 "
        "gh=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 "
        "aws=AKIAIOSFODNN7EXAMPLE"
    )
    more_cleaned = scrub_secrets(more_raw)
    assert "sk-or-v1-" not in more_cleaned
    assert "oc_sk_" not in more_cleaned
    assert "ghp_" not in more_cleaned
    assert "AKIAIOSFODNN7EXAMPLE" not in more_cleaned
    assert more_cleaned.count("[REDACTED]") == 4


def test_scrub_secrets_preserves_hyphenated_identifiers():
    slugs = [
        "task-manager-worker-service-configuration-v2",
        "disk-usage-monitoring-prometheus-exporter",
        "flask-session-persistence-middleware-extension",
        "mask-sensitive-configuration-values-correctly",
        "kiosk-terminal-authentication-daemon-service",
        "desk-booking-calendar-synchronization-worker",
        "risk-assessment-pipeline-aggregation-module",
        "ask-approval-prompt-confirmation-handler-v1",
        "service-sk-something-long-hyphenated-identifier-slug",
        "prefix-AKIAIOSFODNN7EXAMPLE-suffix",
    ]
    raw = " ".join(slugs)
    assert scrub_secrets(raw) == raw

    mixed = (
        "deploy task-manager-worker-service-configuration-v2 "
        "with key=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwx "
        "on disk-usage-monitoring-prometheus-exporter"
    )
    cleaned = scrub_secrets(mixed)
    assert "task-manager-worker-service-configuration-v2" in cleaned
    assert "disk-usage-monitoring-prometheus-exporter" in cleaned
    assert "sk-proj-" not in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.asyncio
async def test_database_init_enables_wal_and_creates_all_tables(tmp_path):
    db_path = tmp_path / "nested" / "hub.db"
    db = Database(db_path)
    await db.init()

    async with db.connect() as conn:
        mode_row = await (await conn.execute("PRAGMA journal_mode;")).fetchone()
        fk_row = await (await conn.execute("PRAGMA foreign_keys;")).fetchone()
        table_rows = await (
            await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            )
        ).fetchall()

    assert mode_row[0].lower() == "wal"
    assert fk_row[0] == 1
    tables = {row[0] for row in table_rows}
    expected_tables = {
        "users",
        "auth_sessions",
        "passkey_credentials",
        "webauthn_challenges",
        "login_attempts",
        "audit_log",
        "runs",
        "run_events",
        "uploads",
        "handoffs",
        "metrics_history",
        "inbox_items",
        "push_subscriptions",
        "copilot_approvals",
    }
    assert expected_tables.issubset(tables)


@pytest.mark.asyncio
async def test_login_requires_totp_enforces_csrf_on_cookie_and_allows_bearer_for_native(
    tmp_path,
):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    app = create_app(settings)
    await app.state.db.init()

    totp_secret = pyotp.random_base32()
    await seed_admin_user(
        app.state.db,
        username="admin",
        password="correct-horse-battery-staple!",
        totp_secret=totp_secret,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 0. Health check + strict CSP header check
        health = await client.get("/api/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        csp = health.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp

        # 1. Wrong TOTP -> 401
        bad_totp = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "correct-horse-battery-staple!",
                "totp_code": "000000",
                "client_type": "web",
            },
        )
        assert bad_totp.status_code == 401

        # Wrong password -> 401
        valid_code = pyotp.TOTP(totp_secret).now()
        bad_pw = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "wrong-password",
                "totp_code": valid_code,
                "client_type": "web",
            },
        )
        assert bad_pw.status_code == 401

        # 2. Valid password + TOTP with client_type="web" -> sets cookie + returns csrf_token
        web_login = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "correct-horse-battery-staple!",
                "totp_code": valid_code,
                "client_type": "web",
            },
        )
        assert web_login.status_code == 200
        web_data = web_login.json()
        assert web_data["authenticated"] is True
        assert web_data["auth_mode"] == "cookie"
        csrf_token = web_data["csrf_token"]
        assert isinstance(csrf_token, str) and len(csrf_token) >= 24
        assert len(web_login.cookies) >= 1

        me_resp = await client.get("/api/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["username"] == "admin"

        # 3. Mutating POST with cookie but missing/wrong X-CSRF-Token -> 403; with X-CSRF-Token -> 200
        no_csrf = await client.post(
            "/api/auth/step-up",
            json={"totp_code": valid_code},
        )
        assert no_csrf.status_code == 403

        wrong_csrf = await client.post(
            "/api/auth/step-up",
            headers={"X-CSRF-Token": "wrong-csrf-token"},
            json={"totp_code": valid_code},
        )
        assert wrong_csrf.status_code == 403

        with_csrf = await client.post(
            "/api/auth/step-up",
            headers={"X-CSRF-Token": csrf_token},
            json={"totp_code": valid_code},
        )
        assert with_csrf.status_code == 200
        assert with_csrf.json()["ok"] is True

        # 4. Native client_type -> opaque bearer token; works without cookie or CSRF
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as native_client:
            native_login = await native_client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "correct-horse-battery-staple!",
                    "totp_code": valid_code,
                    "client_type": "native",
                    "device_name": "MacBook Pro",
                },
            )
            assert native_login.status_code == 200
            native_data = native_login.json()
            assert native_data["auth_mode"] == "bearer"
            bearer_token = native_data["access_token"]
            native_session_id = native_data["session_id"]
            assert len(bearer_token) >= 32
            assert not native_login.cookies

            # Verify token is stored hashed (SHA-256) in auth_sessions, never raw
            async with app.state.db.connect() as conn:
                row = await (
                    await conn.execute(
                        "SELECT token_hash FROM auth_sessions WHERE id = ?",
                        (native_session_id,),
                    )
                ).fetchone()
            expected_hash = hashlib.sha256(bearer_token.encode("utf-8")).hexdigest()
            assert row["token_hash"] == expected_hash

            # Mutating POST with Bearer passes without cookie/CSRF
            bearer_step_up = await native_client.post(
                "/api/auth/step-up",
                headers={"Authorization": f"Bearer {bearer_token}"},
                json={"totp_code": valid_code},
            )
            assert bearer_step_up.status_code == 200

            # Devices listing + revocation
            devices = await native_client.get(
                "/api/auth/devices",
                headers={"Authorization": f"Bearer {bearer_token}"},
            )
            assert devices.status_code == 200
            device_ids = {d["session_id"] for d in devices.json()["devices"]}
            assert native_session_id in device_ids

            # Revoke native token via web cookie + CSRF
            revoke = await client.delete(
                f"/api/auth/devices/{native_session_id}",
                headers={"X-CSRF-Token": csrf_token},
            )
            assert revoke.status_code == 200

            # Revoked bearer token is now rejected
            revoked_me = await native_client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {bearer_token}"},
            )
            assert revoked_me.status_code == 401

        # 5. Logout revokes cookie session
        logout = await client.post(
            "/api/auth/logout",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert logout.status_code == 200
        after_logout = await client.get("/api/auth/me")
        assert after_logout.status_code == 401

        # 6. Lockout: 2 earlier failures + 3 more = 5 total -> next attempt returns 429 even with valid TOTP
        for _ in range(3):
            fail_resp = await client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "correct-horse-battery-staple!",
                    "totp_code": "000000",
                    "client_type": "web",
                },
            )
            assert fail_resp.status_code == 401

        locked_resp = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "correct-horse-battery-staple!",
                "totp_code": valid_code,
                "client_type": "web",
            },
        )
        assert locked_resp.status_code == 429

        async with app.state.db.connect() as conn:
            audit_rows = await (
                await conn.execute(
                    "SELECT action, status FROM audit_log WHERE action = 'auth.login_lockout'"
                )
            ).fetchall()
        assert len(audit_rows) >= 1


@pytest.mark.asyncio
async def test_login_lockout_triggers_after_five_failures(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )
    app = create_app(settings)
    await app.state.db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for _ in range(5):
            resp = await client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "super-secret-pw!",
                    "totp_code": "000000",
                    "client_type": "web",
                },
            )
            assert resp.status_code == 401

        blocked = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "super-secret-pw!",
                "totp_code": pyotp.TOTP(secret).now(),
                "client_type": "web",
            },
        )
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after") == "900"


@pytest.mark.asyncio
async def test_step_up_refreshes_expired_mfa_session(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
    )
    app = create_app(settings)
    secret = pyotp.random_base32()
    async with app.router.lifespan_context(app):
        await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            login = await client.post(
                "/api/auth/login",
                json={
                    "username": "admin",
                    "password": "super-secret-pw!",
                    "totp_code": pyotp.TOTP(secret).now(),
                    "client_type": "web",
                },
            )
            assert login.status_code == 200
            csrf = login.json()["csrf_token"]
            session_id = login.json()["session_id"]

            # Age last_mfa_at past 15-minute window
            async with app.state.db.connect() as conn:
                await conn.execute(
                    "UPDATE auth_sessions SET last_mfa_at = ? WHERE id = ?",
                    (time.time() - 1000, session_id),
                )
                await conn.commit()

            blocked = await client.post(
                "/api/auth/passkeys/register/options",
                headers={"X-CSRF-Token": csrf},
            )
            assert blocked.status_code == 403
            assert blocked.headers.get("x-step-up-required") == "true"

            refreshed = await client.post(
                "/api/auth/step-up",
                headers={"X-CSRF-Token": csrf},
                json={"totp_code": pyotp.TOTP(secret).now()},
            )
            assert refreshed.status_code == 200

            allowed = await client.post(
                "/api/auth/passkeys/register/options",
                headers={"X-CSRF-Token": csrf},
            )
            assert allowed.status_code == 200


def test_seed_admin_cli_creates_user_and_rejects_short_password(tmp_path, capsys):
    from app.seed_admin import main as seed_main

    db_file = tmp_path / "cli.db"
    bad_rc = seed_main(
        ["--username", "admin", "--password", "short", "--db-path", str(db_file)]
    )
    assert bad_rc == 2

    ok_rc = seed_main(
        [
            "--username",
            "admin",
            "--password",
            "strong-passphrase-123",
            "--db-path",
            str(db_file),
        ]
    )
    assert ok_rc == 0
    captured = capsys.readouterr()
    assert "otpauth://totp/" in captured.out
    assert db_file.exists()


@pytest.mark.asyncio
async def test_secure_cookies_use_host_prefix_and_strict_attributes(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=True,
        rp_id="ops.42berlinaiclub.de",
    )
    app = create_app(settings)
    await app.state.db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://ops.42berlinaiclub.de"
    ) as client:
        resp = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "super-secret-pw!",
                "totp_code": pyotp.TOTP(secret).now(),
                "client_type": "web",
            },
        )
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "")
        assert "__Host-ah_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=strict" in set_cookie
        assert "Path=/" in set_cookie

        me = await client.get("/api/auth/me")
        assert me.status_code == 200


@pytest.mark.asyncio
async def test_require_step_up_enforces_15_minute_window(tmp_path):
    now = time.time()
    fresh = Principal(
        user_id=1,
        username="admin",
        auth_mode="cookie",
        csrf_token="abc",
        last_mfa_at=now - 60,
        session_id="s1",
    )
    assert require_step_up(fresh) == fresh

    stale = Principal(
        user_id=1,
        username="admin",
        auth_mode="cookie",
        csrf_token="abc",
        last_mfa_at=now - 901,
        session_id="s1",
    )
    with pytest.raises(HTTPException) as exc:
        require_step_up(stale)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_webauthn_passkey_registration_and_login_flow(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        rp_id="localhost",
        allowed_origins=("http://localhost:5173",),
    )
    app = create_app(settings)
    await app.state.db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://localhost:5173",
        headers={"Origin": "http://localhost:5173"},
    ) as client:
        login = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "super-secret-pw!",
                "totp_code": pyotp.TOTP(secret).now(),
                "client_type": "web",
            },
        )
        csrf = login.json()["csrf_token"]

        reg_opts = await client.post(
            "/api/auth/passkeys/register/options",
            headers={"X-CSRF-Token": csrf},
        )
        assert reg_opts.status_code == 200
        reg_payload = reg_opts.json()
        challenge_id = reg_payload["challenge_id"]
        assert "challenge" in reg_payload["options"]

        fake_verified_reg = SimpleNamespace(
            credential_id=b"cred-id-bytes-1234",
            credential_public_key=b"pub-key-cose-bytes",
            sign_count=1,
        )
        with patch("app.routers.auth.verify_registration_response", return_value=fake_verified_reg):
            reg_verify = await client.post(
                "/api/auth/passkeys/register/verify",
                headers={"X-CSRF-Token": csrf},
                json={
                    "challenge_id": challenge_id,
                    "device_name": "TouchID",
                    "credential": {"id": "Y3JlZC1pZC1ieXRlcy0xMjM0", "response": {}},
                },
            )
        assert reg_verify.status_code == 200
        cred_id = reg_verify.json()["credential_id"]

        # Replay of consumed registration challenge must fail
        with patch("app.routers.auth.verify_registration_response", return_value=fake_verified_reg):
            replay_reg = await client.post(
                "/api/auth/passkeys/register/verify",
                headers={"X-CSRF-Token": csrf},
                json={
                    "challenge_id": challenge_id,
                    "device_name": "TouchID",
                    "credential": {"id": cred_id, "response": {}},
                },
            )
        assert replay_reg.status_code == 400

    # Passkey login in fresh client
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://localhost:5173",
        headers={"Origin": "http://localhost:5173"},
    ) as pk_client:
        auth_opts = await pk_client.post(
            "/api/auth/passkeys/login/options",
            json={"username": "admin"},
        )
        assert auth_opts.status_code == 200
        assert auth_opts.json()["options"]["userVerification"] == "required"
        login_challenge_id = auth_opts.json()["challenge_id"]

        fake_verified_auth = SimpleNamespace(new_sign_count=2)
        with patch(
            "app.routers.auth.verify_authentication_response",
            return_value=fake_verified_auth,
        ) as mock_verify_auth:
            auth_verify = await pk_client.post(
                "/api/auth/passkeys/login/verify",
                json={
                    "challenge_id": login_challenge_id,
                    "client_type": "native",
                    "device_name": "iPhone FaceID",
                    "credential": {"id": cred_id, "response": {}},
                },
            )
        assert auth_verify.status_code == 200
        assert mock_verify_auth.call_args.kwargs["require_user_verification"] is True
        token = auth_verify.json()["access_token"]
        me = await pk_client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert me.status_code == 200
        assert me.json()["username"] == "admin"


@pytest.mark.asyncio
async def test_step_up_lockout_triggers_after_five_failures(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
    )
    app = create_app(settings)
    await app.state.db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        login = await client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "super-secret-pw!",
                "totp_code": pyotp.TOTP(secret).now(),
                "client_type": "web",
            },
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]

        for _ in range(5):
            bad_step = await client.post(
                "/api/auth/step-up",
                headers={"X-CSRF-Token": csrf},
                json={"totp_code": "000000"},
            )
            assert bad_step.status_code == 401

        locked_step = await client.post(
            "/api/auth/step-up",
            headers={"X-CSRF-Token": csrf},
            json={"totp_code": pyotp.TOTP(secret).now()},
        )
        assert locked_step.status_code == 429
        assert locked_step.headers.get("retry-after") == "900"

        async with app.state.db.connect() as conn:
            audit_rows = await (
                await conn.execute(
                    "SELECT action, status FROM audit_log WHERE action = 'auth.step_up_lockout'"
                )
            ).fetchall()
        assert len(audit_rows) >= 1


@pytest.mark.asyncio
async def test_extract_client_ip_handles_trusted_proxies_and_spoofed_xff(tmp_path):
    settings = Settings(
        db_path=tmp_path / "hub.db",
        upload_dir=tmp_path / "uploads",
        secure_cookies=False,
        trusted_proxy_ips=("127.0.0.1", "172.16.2.1"),
    )

    def _fake_request(peer_ip: str, headers: dict[str, str]):
        return SimpleNamespace(
            client=SimpleNamespace(host=peer_ip),
            headers={k.lower(): v for k, v in headers.items()},
        )

    # Untrusted peer cannot spoof X-Real-IP or X-Forwarded-For
    untrusted = _fake_request(
        "203.0.113.50",
        {"X-Real-IP": "10.0.0.1", "X-Forwarded-For": "10.0.0.2, 10.0.0.3"},
    )
    assert extract_client_ip(untrusted, settings) == "203.0.113.50"

    # Trusted proxy prefers X-Real-IP over X-Forwarded-For
    with_real_ip = _fake_request(
        "172.16.2.1",
        {"X-Real-IP": "198.51.100.42", "X-Forwarded-For": "1.1.1.1, 2.2.2.2"},
    )
    assert extract_client_ip(with_real_ip, settings) == "198.51.100.42"

    # Trusted proxy without X-Real-IP selects rightmost untrusted hop from X-Forwarded-For
    with_xff = _fake_request(
        "172.16.2.1",
        {"X-Forwarded-For": "1.1.1.1, 198.51.100.77, 172.16.2.1"},
    )
    assert extract_client_ip(with_xff, settings) == "198.51.100.77"

    # End-to-end lockout cannot be bypassed by rotating spoofed leftmost XFF hops
    app = create_app(settings)
    await app.state.db.init()
    secret = pyotp.random_base32()
    await seed_admin_user(app.state.db, "admin", "super-secret-pw!", totp_secret=secret)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for idx in range(5):
            resp = await client.post(
                "/api/auth/login",
                headers={"X-Forwarded-For": f"10.0.0.{idx + 1}, 203.0.113.55"},
                json={
                    "username": f"attacker_{idx}",
                    "password": "wrong",
                    "totp_code": "000000",
                },
            )
            assert resp.status_code == 401

        blocked = await client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": "10.0.0.99, 203.0.113.55"},
            json={
                "username": "admin",
                "password": "super-secret-pw!",
                "totp_code": pyotp.TOTP(secret).now(),
            },
        )
        assert blocked.status_code == 429

    async with app.state.db.connect() as conn:
        rows = await (
            await conn.execute("SELECT DISTINCT ip_address FROM login_attempts")
        ).fetchall()
    assert {r["ip_address"] for r in rows} == {"203.0.113.55"}
